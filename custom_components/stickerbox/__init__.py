"""Stickerbox: label printing from Home Assistant.

Sets up the Bluetooth bridge (bridge.py), which lets Stickerbox reach its
printer through Home Assistant's Bluetooth, and shows Stickerbox's printers
and print queue (coordinator.py polls its API, api.py).
"""

from __future__ import annotations

import logging
import secrets

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from . import bridge
from .api import StickerboxClient, StickerboxError
from .const import BRIDGE_KEY_PREFIX, CONF_API_KEY, CONF_BRIDGE_KEY, CONF_HANDED_OVER, CONF_URL, DOMAIN
from .coordinator import StickerboxCoordinator
from .entity import printer_identifier, server_device, server_identifier

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR, Platform.SWITCH]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type StickerboxConfigEntry = ConfigEntry[StickerboxCoordinator]


def new_bridge_key() -> str:
    """A fresh bridge key: 256 bits, URL-safe."""
    return BRIDGE_KEY_PREFIX + secrets.token_urlsafe(32)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the bridge, so it works whatever state the entry is in."""
    bridge.async_register(hass)
    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """0.1 entries had no data: give them a bridge key. They ask for
    Stickerbox's address and key when set up (reauthentication)."""
    if entry.version == 1:
        data = {**entry.data}
        data.setdefault(CONF_BRIDGE_KEY, new_bridge_key())
        hass.config_entries.async_update_entry(entry, data=data, version=2)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: StickerboxConfigEntry) -> bool:
    """Set up Stickerbox from a config entry.

    Doesn't need Stickerbox to be reachable: Stickerbox is the one that
    connects to the bridge, and may start later than Home Assistant.
    """
    bridge.async_register(hass)
    if not entry.data.get(CONF_URL) or not entry.data.get(CONF_API_KEY):
        raise ConfigEntryAuthFailed("Stickerbox's address and key are needed")
    client = StickerboxClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_API_KEY]
    )
    entry.runtime_data = coordinator = StickerboxCoordinator(hass, entry, client)
    # Not async_config_entry_first_refresh: that fails the setup when
    # Stickerbox is away, and the bridge needs the entry loaded.
    await coordinator.async_refresh()
    # Before the printers' devices, which point to it.
    dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **server_device(entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: StickerboxConfigEntry) -> bool:
    """Unload a config entry. The bridge then refuses its key until the
    entry is loaded again; open links end with their connections."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: StickerboxConfigEntry) -> None:
    """The integration is deleted: have Stickerbox forget the bridge key it
    was given, which opens nothing any more."""
    if not entry.data.get(CONF_HANDED_OVER):
        return
    client = StickerboxClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_API_KEY]
    )
    try:
        st = await client.bridge_status()
        # Not when it was set up anew by hand since, or on the server itself.
        if st.get("configured") and st.get("source") != "env" and st.get("set_by") != "settings":
            await client.remove_bridge()
    except StickerboxError as err:
        _LOGGER.warning(
            "Couldn't tell Stickerbox at %s that the integration was removed (%s). To stop it from "
            "trying Home Assistant, turn that off in Stickerbox: Settings → Home Assistant",
            entry.data[CONF_URL],
            str(err) or type(err).__name__,
        )


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: StickerboxConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Let printers be deleted that Stickerbox no longer lists."""
    if entry.state is not ConfigEntryState.LOADED or not entry.runtime_data.last_update_success:
        return False      # can't tell now
    present = {server_identifier(entry)} | {
        printer_identifier(entry, name) for name in entry.runtime_data.data.printers
    }
    return not device.identifiers & present
