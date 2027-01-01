"""The devices Stickerbox's entities belong to: the server, and each printer."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_URL, DOMAIN
from .coordinator import StickerboxCoordinator, as_dict, as_int, as_text


def server_identifier(entry: ConfigEntry) -> tuple[str, str]:
    return (DOMAIN, entry.entry_id)


def server_device(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={server_identifier(entry)},
        name="Stickerbox",
        manufacturer="Stickerbox",
        entry_type=DeviceEntryType.SERVICE,
        configuration_url=entry.data[CONF_URL],
    )


def printer_identifier(entry: ConfigEntry, name: str) -> tuple[str, str]:
    return (DOMAIN, f"{entry.entry_id}_printer_{name}")


@callback
def add_for_each_printer(
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
    make: Callable[[str], Iterable[Entity]],
) -> None:
    """Add a printer's entities when it first shows up: at setup, or later
    (Stickerbox may start after Home Assistant, or find a new printer)."""
    coordinator: StickerboxCoordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def look() -> None:
        new = [n for n in (coordinator.data.printers if coordinator.data else ()) if n not in known]
        known.update(new)
        if new:
            async_add_entities(e for n in new for e in make(n))

    look()
    entry.async_on_unload(coordinator.async_add_listener(look))


class ServerEntity(CoordinatorEntity[StickerboxCoordinator]):
    """Something about Stickerbox itself: its queue."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: StickerboxCoordinator, description: EntityDescription) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = server_device(entry)


class PrinterEntity(CoordinatorEntity[StickerboxCoordinator]):
    """Something about one printer."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: StickerboxCoordinator, description: EntityDescription, printer: str
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._name = printer
        entry = coordinator.config_entry
        info = self.printer or {}
        firmware = as_int(as_dict(info.get("details")).get("firmware"))
        self._attr_unique_id = f"{entry.entry_id}_printer_{printer}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={printer_identifier(entry, printer)},
            name=as_text(info.get("label")) or printer,
            model=as_text(info.get("model")),
            sw_version=str(firmware) if firmware is not None else None,
            via_device=server_identifier(entry),
            configuration_url=entry.data[CONF_URL],
        )

    @property
    def printer(self) -> dict[str, Any] | None:
        """What Stickerbox last said about this printer."""
        data = self.coordinator.data
        return data.printers.get(self._name) if data else None

    @property
    def available(self) -> bool:
        return super().available and self.printer is not None
