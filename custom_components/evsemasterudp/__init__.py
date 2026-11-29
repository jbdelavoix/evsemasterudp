"""
EVSE Master UDP integration for Home Assistant.

Supports chargers using the EVSEMaster app UDP protocol, including Morec
and other OEM stations that speak EmProto on port 28376.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .evse_client import get_evse_client, EVSEClient
from .protocol.em_time import next_dst_transition

_LOGGER = logging.getLogger(__name__)

DOMAIN = "evsemasterudp"
PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.TEXT,
    Platform.TIME,
]

# Update interval for HA entities (UDP push also refreshes via callback)
UPDATE_INTERVAL = timedelta(seconds=2)


def evse_device_info(serial: str, base_name: str, evse: dict | None = None) -> DeviceInfo:
    """Shared DeviceInfo so brand/model/versions stay up to date."""
    data = evse or {}
    return DeviceInfo(
        identifiers={(DOMAIN, serial)},
        name=base_name,
        manufacturer=data.get("brand") or "EVSE",
        model=data.get("model") or None,
        sw_version=data.get("software_version") or None,
        hw_version=data.get("hardware_version") or None,
    )


class EVSEDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinator to update EVSE data"""

    def __init__(self, hass: HomeAssistant, client: EVSEClient, serial: str) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client
        self.serial = serial

    async def _async_update_data(self):
        """Fetch EVSE data"""
        try:
            evses = self.client.get_all_evses()
            if not evses:
                _LOGGER.debug("No EVSE found during update")
                return {}
            return evses
        except Exception as err:
            raise UpdateFailed(f"Error updating EVSE data: {err}") from err


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the EVSE integration from a config entry"""

    serial = entry.data.get("serial")
    password = entry.data.get("password")
    port = entry.data.get("port", 28376)

    _LOGGER.info(f"Configuring EVSE {serial} on port {port}")

    client = get_evse_client(port)
    client.set_time_zone(dt_util.get_default_time_zone())
    if serial:
        client.communicator.startup_clock_sync.add(serial)

    if not client.running:
        try:
            await client.start()
        except Exception as err:
            _LOGGER.error(f"Unable to start EVSE client: {err}")
            return False

    # Wait briefly for discovery broadcasts
    await asyncio.sleep(3)

    if serial and password:
        client.remember_password(serial, password)
        for attempt in range(3):
            success = await client.login(serial, password)

            if success:
                _LOGGER.info(f"Successfully connected to EVSE {serial}")
                break
            _LOGGER.warning(
                f"Connection attempt {attempt + 1}/3 to EVSE {serial} failed"
            )
            if attempt < 2:
                await asyncio.sleep(2)
        else:
            _LOGGER.warning(
                f"Unable to connect to EVSE {serial} after 3 attempts "
                f"(will keep retrying in the background)"
            )

    # Restore persisted fast-change protection
    protection = entry.options.get(
        "fast_change_protection",
        entry.data.get("fast_change_protection", 1),
    )
    await client.set_fast_change_protection(serial, int(protection))

    coordinator = EVSEDataUpdateCoordinator(hass, client, serial)
    await coordinator.async_config_entry_first_refresh()

    async def _on_evse_event(pushed_serial: str, data: dict) -> None:
        if pushed_serial != serial:
            return
        coordinator.async_set_updated_data(client.get_all_evses())

    callback_name = f"coordinator_{entry.entry_id}"
    client.add_callback(callback_name, _on_evse_event)

    clock_sync: dict[str, object] = {"unsub": None}

    def _cancel_clock() -> None:
        unsub = clock_sync["unsub"]
        clock_sync["unsub"] = None
        if callable(unsub):
            unsub()

    def _arm_dst_sync() -> None:
        """Write the charger clock once, a few seconds after the next DST change."""
        _cancel_clock()
        when = next_dst_transition(dt_util.get_default_time_zone(), dt_util.utcnow())
        if when is None:
            return

        async def _async_sync_after_dst(_now) -> None:
            clock_sync["unsub"] = None
            evse = client.communicator.get_evse(serial) if serial else None
            if evse is not None and evse.is_logged_in():
                await client.sync_time(serial)
            _arm_dst_sync()

        clock_sync["unsub"] = async_track_point_in_utc_time(
            hass, _async_sync_after_dst, when + timedelta(seconds=5)
        )

    _arm_dst_sync()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "client": client,
        "serial": serial,
        "password": password,
        "base_name": entry.data.get("name") or "EVSEMaster",
        "callback_name": callback_name,
        "entry": entry,
        "unsub_clock": _cancel_clock,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the EVSE integration"""

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id)
        unsub_clock = data.get("unsub_clock")
        if unsub_clock:
            unsub_clock()
        client = data["client"]
        client.remove_callback(data["callback_name"])

        if not hass.data[DOMAIN]:
            await client.stop()

    return unload_ok


async def async_reload_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the EVSE integration"""
    await async_unload_entry(hass, entry)
    await async_setup_entry(hass, entry)
