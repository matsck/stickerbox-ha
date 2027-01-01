"""Whether a printer is online, and whether it needs attention."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StickerboxConfigEntry
from .entity import PrinterEntity, add_for_each_printer

PARALLEL_UPDATES = 0

ONLINE = BinarySensorEntityDescription(
    key="online", translation_key="online", device_class=BinarySensorDeviceClass.CONNECTIVITY
)
PROBLEM = BinarySensorEntityDescription(
    key="problem", translation_key="problem", device_class=BinarySensorDeviceClass.PROBLEM
)


async def async_setup_entry(
    hass: HomeAssistant, entry: StickerboxConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    add_for_each_printer(
        entry,
        async_add_entities,
        lambda n: [PrinterOnline(coordinator, ONLINE, n), PrinterProblem(coordinator, PROBLEM, n)],
    )


class PrinterOnline(PrinterEntity, BinarySensorEntity):
    @property
    def available(self) -> bool:
        """Known as long as Stickerbox answers: a printer it doesn't list
        (its printer service is down) isn't online."""
        return self.coordinator.last_update_success

    @property
    def is_on(self) -> bool:
        return (self.printer or {}).get("online") is True


class PrinterProblem(PrinterEntity, BinarySensorEntity):
    """Lid open, out of labels, printhead cooling down and so on."""

    def _reasons(self) -> list[str]:
        attention = (self.printer or {}).get("attention")
        return [a for a in attention if isinstance(a, str)] if isinstance(attention, list) else []

    @property
    def is_on(self) -> bool:
        return bool(self._reasons())

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"reasons": self._reasons()}
