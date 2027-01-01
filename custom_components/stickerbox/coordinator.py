"""Polls Stickerbox for its printers and its print queue."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError, ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import InvalidAuth, StickerboxClient, StickerboxError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

POLL_IDLE = timedelta(seconds=10)
POLL_PRINTING = timedelta(seconds=3)      # while prints are in the queue
MAX_PRINTERS = 16
STALE_AFTER = timedelta(seconds=150)      # printers are normally checked every 30 s


def as_int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def as_text(value: Any, limit: int = 255) -> str | None:
    """Text short enough for a state (Home Assistant allows 255)."""
    return value[:limit] if isinstance(value, str) and value else None


def as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def last_checked(printer: dict[str, Any]) -> datetime | None:
    """When Stickerbox's printer service last heard from (or missed) the
    printer. Through Home Assistant's Bluetooth that is only around prints."""
    updated = as_int(as_dict(printer.get("details")).get("updated"))
    if updated is None or not 0 < updated < 2**33:
        return None
    return datetime.fromtimestamp(updated, UTC)


@dataclass
class StickerboxData:
    """One look at Stickerbox."""

    printers: dict[str, dict[str, Any]] = field(default_factory=dict)
    prints: int | None = None
    labels: int | None = None
    paused: bool | None = None
    pending: list[dict[str, Any]] = field(default_factory=list)

    @property
    def current(self) -> dict[str, Any] | None:
        """The print that is coming out, or the one handed to the printer
        and waiting for it (lid open, printer off)."""
        for state in ("printing", "waiting"):
            for item in self.pending:
                if item.get("state") == state:
                    return item
        return None


def _pending(queue: dict[str, Any]) -> list[dict[str, Any]]:
    items = queue.get("pending")
    if not isinstance(items, list):
        return []
    return [i for i in items if isinstance(i, dict) and isinstance(i.get("id"), str)]


class StickerboxCoordinator(DataUpdateCoordinator[StickerboxData]):
    """Keeps the entities up to date, and runs the queue's actions."""

    config_entry: ConfigEntry

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: StickerboxClient) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name="Stickerbox", update_interval=POLL_IDLE
        )
        self.client = client

    async def _async_update_data(self) -> StickerboxData:
        try:
            status = await self.client.status()
            queue = await self.client.queue()
        except InvalidAuth as err:
            # Asks for a new key. Home Assistant stops polling until then, so
            # the old one isn't tried until Stickerbox blocks this address.
            raise ConfigEntryAuthFailed("Stickerbox refused the key") from err
        except StickerboxError as err:
            raise UpdateFailed(f"Stickerbox: {str(err) or type(err).__name__}") from err
        counts = as_dict(status.get("queue"))
        printers = status.get("printers")
        data = StickerboxData(
            printers={
                p["name"]: p
                for p in (printers if isinstance(printers, list) else [])[:MAX_PRINTERS]
                if isinstance(p, dict) and as_text(p.get("name"))
            },
            prints=as_int(counts.get("pending")),
            labels=as_int(counts.get("labels")),
            paused=counts.get("paused") if isinstance(counts.get("paused"), bool) else None,
            pending=_pending(queue),
        )
        self.update_interval = POLL_PRINTING if data.pending else POLL_IDLE
        return data

    # ---------------------------------------------------------------- actions

    @callback
    def _failed(self, err: StickerboxError) -> HomeAssistantError:
        if isinstance(err, InvalidAuth):
            self.config_entry.async_start_reauth(self.hass)
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="action_failed",
            translation_placeholders={"error": str(err) or type(err).__name__},
        )

    async def async_set_paused(self, paused: bool) -> None:
        try:
            await self.client.set_queue_paused(paused)
        except StickerboxError as err:
            raise self._failed(err) from err
        finally:
            await self.async_refresh()

    async def async_cancel_current(self) -> None:
        """Cancel the print coming out now. Asks Stickerbox which one that
        is: the last poll may be seconds old, and its print finished."""
        try:
            current = StickerboxData(pending=_pending(await self.client.queue())).current
            if current is None:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="nothing_printing"
                )
            await self.client.cancel_print(current["id"])
        except StickerboxError as err:
            raise self._failed(err) from err
        finally:
            await self.async_refresh()

    async def async_cancel_all(self) -> None:
        """Cancel every print, the last in line first, so that cancelling the
        running one doesn't start the next. One that can't be cancelled
        doesn't keep the others from it."""
        failed: StickerboxError | None = None
        try:
            for item in reversed(_pending(await self.client.queue())):
                try:
                    await self.client.cancel_print(item["id"])
                except StickerboxError as err:
                    failed = failed or err
        except StickerboxError as err:
            failed = err
        finally:
            await self.async_refresh()
        if failed is not None:
            raise self._failed(failed) from failed

    async def async_clear_finished(self) -> None:
        try:
            await self.client.clear_finished()
        except StickerboxError as err:
            raise self._failed(err) from err
