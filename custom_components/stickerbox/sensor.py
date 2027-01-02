"""Sensors: a printer's roll, labels left and battery; the print queue."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StickerboxConfigEntry
from .coordinator import StickerboxData, as_dict, as_int, as_text, last_checked
from .entity import PrinterEntity, ServerEntity, add_for_each_printer

PARALLEL_UPDATES = 0
BATTERY = ["ok", "low", "usb"]


def _details(printer: dict[str, Any]) -> dict[str, Any]:
    return as_dict(printer.get("details"))


def _roll(printer: dict[str, Any]) -> str | None:
    size = as_text(printer.get("size"), 20)
    return f"{size.replace('x', ' × ')} mm" if size else None


def _roll_attributes(printer: dict[str, Any]) -> dict[str, Any]:
    roll = as_dict(_details(printer).get("roll"))
    return {
        "confirmed_by_hand": printer.get("size_source") == "manual",
        "gap_mm": as_int(roll.get("gap_mm")),
        "product": as_int(roll.get("product")),
    }


def _battery(printer: dict[str, Any]) -> str | None:
    value = _details(printer).get("battery")
    return value if value in BATTERY else None


@dataclass(frozen=True, kw_only=True)
class PrinterSensorDescription(SensorEntityDescription):
    value: Callable[[dict[str, Any]], str | int | datetime | None]
    attributes: Callable[[dict[str, Any]], dict[str, Any]] | None = None


PRINTER_SENSORS = (
    PrinterSensorDescription(key="roll", translation_key="roll", value=_roll, attributes=_roll_attributes),
    PrinterSensorDescription(
        key="labels_left",
        translation_key="labels_left",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda p: as_int(_details(p).get("remaining")),
    ),
    PrinterSensorDescription(
        # The printer only tells whether its battery is low, not how full it is.
        key="battery",
        translation_key="battery",
        device_class=SensorDeviceClass.ENUM,
        options=BATTERY,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=_battery,
    ),
    PrinterSensorDescription(
        key="last_checked",
        translation_key="last_checked",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        value=last_checked,
    ),
)


def _current_attributes(data: StickerboxData) -> dict[str, Any]:
    item = data.current
    if item is None:
        return {}
    on = item.get("on")
    return {
        "id": item["id"],
        "status": as_text(item.get("state")),
        "message": as_text(item.get("message")),
        "labels": as_int(item.get("labels")),
        "printers": [p for p in on if isinstance(p, str)] if isinstance(on, list) else [],
    }


@dataclass(frozen=True, kw_only=True)
class QueueSensorDescription(SensorEntityDescription):
    value: Callable[[StickerboxData], str | int | None]
    attributes: Callable[[StickerboxData], dict[str, Any]] | None = None


QUEUE_SENSORS = (
    QueueSensorDescription(
        key="queued_prints",
        translation_key="queued_prints",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda d: d.prints,
    ),
    QueueSensorDescription(
        key="queued_labels",
        translation_key="queued_labels",
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda d: d.labels,
    ),
    QueueSensorDescription(
        key="current_print",
        translation_key="current_print",
        value=lambda d: as_text(d.current.get("name")) if d.current else None,
        attributes=_current_attributes,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: StickerboxConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(QueueSensor(coordinator, d) for d in QUEUE_SENSORS)
    add_for_each_printer(
        entry, async_add_entities, lambda n: [PrinterSensor(coordinator, d, n) for d in PRINTER_SENSORS]
    )


class PrinterSensor(PrinterEntity, SensorEntity):
    entity_description: PrinterSensorDescription

    @property
    def native_value(self) -> str | int | datetime | None:
        return self.entity_description.value(self.printer or {})

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = self.entity_description.attributes
        return attributes(self.printer or {}) if attributes else None


class QueueSensor(ServerEntity, SensorEntity):
    entity_description: QueueSensorDescription

    @property
    def native_value(self) -> str | int | None:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = self.entity_description.attributes
        return attributes(self.coordinator.data) if attributes else None
