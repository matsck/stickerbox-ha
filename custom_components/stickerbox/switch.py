"""A switch that pauses the print queue."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StickerboxConfigEntry
from .entity import ServerEntity

PARALLEL_UPDATES = 1

PAUSE = SwitchEntityDescription(key="pause_queue", translation_key="pause_queue")


async def async_setup_entry(
    hass: HomeAssistant, entry: StickerboxConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities([PauseSwitch(entry.runtime_data, PAUSE)])


class PauseSwitch(ServerEntity, SwitchEntity):
    """On: nothing new is sent to the printer. What is printing finishes."""

    @property
    def is_on(self) -> bool | None:
        return self.coordinator.data.paused

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_paused(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_paused(False)
