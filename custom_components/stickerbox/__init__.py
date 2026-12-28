"""Stickerbox: label printing from Home Assistant.

For now this sets up the Bluetooth bridge, which lets Stickerbox reach its
printer through Home Assistant's Bluetooth (an ESPHome Bluetooth proxy or a
local adapter). See bridge.py.
"""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from . import bridge
from .const import DOMAIN

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Nothing to do before a config entry exists."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Stickerbox from a config entry."""
    bridge.async_register(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry.

    The websocket commands stay registered until Home Assistant restarts
    (Home Assistant has no way to remove one); open links end with their
    websocket connections.
    """
    return True
