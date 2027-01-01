"""Buttons that cancel prints and tidy the queue."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from homeassistant.components.button import ButtonEntity, ButtonEntityDescription
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StickerboxConfigEntry
from .coordinator import StickerboxCoordinator
from .entity import ServerEntity

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class QueueButtonDescription(ButtonEntityDescription):
    press: Callable[[StickerboxCoordinator], Awaitable[None]]


BUTTONS = (
    QueueButtonDescription(
        key="cancel_current",
        translation_key="cancel_current",
        press=StickerboxCoordinator.async_cancel_current,
    ),
    QueueButtonDescription(
        key="cancel_all", translation_key="cancel_all", press=StickerboxCoordinator.async_cancel_all
    ),
    QueueButtonDescription(
        key="clear_finished",
        translation_key="clear_finished",
        press=StickerboxCoordinator.async_clear_finished,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: StickerboxConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    async_add_entities(QueueButton(entry.runtime_data, d) for d in BUTTONS)


class QueueButton(ServerEntity, ButtonEntity):
    entity_description: QueueButtonDescription

    async def async_press(self) -> None:
        await self.entity_description.press(self.coordinator)
