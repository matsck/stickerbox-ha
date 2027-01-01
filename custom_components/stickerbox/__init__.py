"""Stickerbox: label printing from Home Assistant.

Sets up the Bluetooth bridge (bridge.py), which lets Stickerbox reach its
printer through Home Assistant's Bluetooth, and talks to Stickerbox's API
(api.py).
"""

from __future__ import annotations

import secrets

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from . import bridge
from .api import StickerboxClient
from .const import BRIDGE_KEY_PREFIX, CONF_API_KEY, CONF_BRIDGE_KEY, CONF_URL, DOMAIN

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type StickerboxConfigEntry = ConfigEntry[StickerboxClient]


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
    entry.runtime_data = StickerboxClient(
        async_get_clientsession(hass), entry.data[CONF_URL], entry.data[CONF_API_KEY]
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: StickerboxConfigEntry) -> bool:
    """Unload a config entry. The bridge then refuses its key until the
    entry is loaded again; open links end with their connections."""
    return True
