"""Data update coordinator for UniFi Site Manager Monitoring."""

from __future__ import annotations

from datetime import timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    SiteManagerClient,
    UnifiApiError,
    UnifiAuthError,
    UnifiRateLimitError,
)
from .const import (
    ACCOUNT_DEVICE_ID,
    CONF_CONFIRM_POLLS,
    CONF_IGNORE_PREFIXES,
    CONF_OUTAGE_DEVICES,
    CONF_OUTAGE_MINUTES,
    CONF_SCAN_INTERVAL,
    CONF_STALE_UPDATE_DAYS,
    DEFAULT_CONFIRM_POLLS,
    DEFAULT_IGNORE_PREFIXES,
    DEFAULT_OUTAGE_DEVICES,
    DEFAULT_OUTAGE_MINUTES,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STALE_UPDATE_DAYS,
    DOMAIN,
    STORAGE_SAVE_DELAY,
    STORAGE_VERSION,
)
from .processing import (
    ProcessingOptions,
    SiteManagerData,
    TrackerState,
    decode_state,
    diff_events,
    encode_state,
    parse_prefixes,
    process,
)

_LOGGER = logging.getLogger(__name__)


def storage_key(entry_id: str) -> str:
    """Storage file name for a config entry's offline timers."""
    return f"{DOMAIN}.{entry_id}"


def host_device_id(host_id: str) -> str:
    """Device registry identifier for a console."""
    return f"host_{host_id}"


def device_device_id(key: str) -> str:
    """Device registry identifier for a non-console device."""
    return f"device_{key}"


class UnifiSiteManagerCoordinator(DataUpdateCoordinator[SiteManagerData]):
    """Polls the Site Manager API and keeps offline counters between polls."""

    config_entry: ConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        client: SiteManagerClient,
    ) -> None:
        """Initialize the coordinator."""
        minutes = int(config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(minutes=minutes),
        )
        self._client = client
        self._tracker = TrackerState()
        # Last raw API payloads, kept only for the diagnostics download.
        self.raw_hosts: list[Any] = []
        self.raw_devices: list[Any] = []
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(config_entry.entry_id)
        )

    async def _async_setup(self) -> None:
        """Restore timers so restarts don't reset 'first seen offline' or update age."""
        self._tracker = decode_state(await self._store.async_load())

    @callback
    def _data_to_save(self) -> dict[str, Any]:
        return encode_state(self._tracker)

    def _options(self) -> ProcessingOptions:
        opts = self.config_entry.options
        return ProcessingOptions(
            ignore_prefixes=parse_prefixes(
                opts.get(CONF_IGNORE_PREFIXES, DEFAULT_IGNORE_PREFIXES)
            ),
            confirm_polls=int(opts.get(CONF_CONFIRM_POLLS, DEFAULT_CONFIRM_POLLS)),
            outage_devices=int(opts.get(CONF_OUTAGE_DEVICES, DEFAULT_OUTAGE_DEVICES)),
            outage_minutes=int(opts.get(CONF_OUTAGE_MINUTES, DEFAULT_OUTAGE_MINUTES)),
            stale_update_days=int(
                opts.get(CONF_STALE_UPDATE_DAYS, DEFAULT_STALE_UPDATE_DAYS)
            ),
        )

    async def _async_update_data(self) -> SiteManagerData:
        """Fetch hosts and devices, then work out what is offline."""
        try:
            raw_hosts = await self._client.get_hosts()
            raw_devices = await self._client.get_devices()
        except UnifiAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except UnifiRateLimitError as err:
            raise UpdateFailed(f"Rate limited by the Site Manager API: {err}") from err
        except UnifiApiError as err:
            raise UpdateFailed(str(err)) from err

        self.raw_hosts = raw_hosts
        self.raw_devices = raw_devices

        data, self._tracker = process(
            raw_hosts,
            raw_devices,
            self._tracker,
            self._options(),
            dt_util.utcnow(),
        )
        self._store.async_delay_save(self._data_to_save, STORAGE_SAVE_DELAY)

        # self.data is still the previous poll here (None on the first poll).
        for suffix, payload in diff_events(self.data, data):
            self.hass.bus.async_fire(f"{DOMAIN}_{suffix}", payload)
        return data

    @callback
    def async_sync_devices(self) -> None:
        """Keep the registry in step with UniFi.

        Creates the account and console devices and updates the name of
        per-device entries that were renamed in UniFi. Per-device entities
        reference their console with via_device, so the consoles must be
        registered first. Safe to call repeatedly.
        """
        registry = dr.async_get(self.hass)
        entry_id = self.config_entry.entry_id
        registry.async_get_or_create(
            config_entry_id=entry_id,
            identifiers={(DOMAIN, ACCOUNT_DEVICE_ID)},
            name="UniFi Site Manager",
            manufacturer="Ubiquiti",
            entry_type=dr.DeviceEntryType.SERVICE,
        )
        if self.data is None:
            return
        for host in self.data.hosts.values():
            if host.ignored:
                continue
            registry.async_get_or_create(
                config_entry_id=entry_id,
                identifiers={(DOMAIN, host_device_id(host.id))},
                name=host.name,
                manufacturer="Ubiquiti",
                model=host.model,
                sw_version=host.version,
            )

        # Entities only pass device info when first added, so a later rename
        # in UniFi has to be copied to the registry here. A name set by hand
        # in Home Assistant (name_by_user) is left alone and still wins.
        names = {
            (DOMAIN, device_device_id(key)): dev.name
            for key, dev in self.data.devices.items()
        }
        for entry in dr.async_entries_for_config_entry(registry, entry_id):
            for identifier in entry.identifiers:
                name = names.get(identifier)
                if name and name != entry.name:
                    registry.async_update_device(entry.id, name=name)


type UnifiConfigEntry = ConfigEntry[UnifiSiteManagerCoordinator]
