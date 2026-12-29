"""Bluetooth bridge: lets Stickerbox reach a label printer through Home Assistant.

Home Assistant reaches BLE devices through its own adapter or through ESPHome
Bluetooth proxies. These websocket commands let Stickerbox's printer service
(supvan-cups) use that: find printers, open a GATT link to one, write to it and
receive its notifications. Home Assistant picks the adapter or proxy with the
best signal.

Commands (admin users only, as everything that touches devices directly):

- ``stickerbox/printers`` -> ``{"printers": [{address, name, rssi, source}]}``
- ``stickerbox/connect`` -> a subscription: the result once the link is up,
  then ``{"notify": "<hex>"}`` events and ``{"disconnected": true}`` if the
  link drops. Ending the subscription or closing the websocket disconnects.
- ``stickerbox/write`` -> result once the data is written, in pieces of at
  most 128 bytes, 10 ms apart, write with response.

A link exists only while supvan-cups holds it (printing or checking), so a
proxy's few connection slots are not taken all the time.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

import voluptuous as vol
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth, websocket_api
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# Links open at once through this Home Assistant (each takes a slot on the
# adapter or proxy that carries it).
MAX_LINKS = 4
# Bytes per GATT write, like the vendor app; less if the link's MTU is smaller.
MAX_PIECE = 128
PIECE_GAP = 0.01
# Longest write request and notification passed through, in bytes.
MAX_DATA = 1024
WRITE_TIMEOUT = 15
# Below supvan-cups' own 60 s, so our error (with its reason) reaches it
# before it gives up waiting.
CONNECT_TIMEOUT = 45
# A write or connect slower than this is logged as a warning: the link stalled.
SLOW = 1.0

_MAC = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$")
_OUI = re.compile(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){0,5}$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


def _matching(pattern: re.Pattern[str], what: str):
    def check(value: Any) -> str:
        if not isinstance(value, str) or not pattern.match(value):
            raise vol.Invalid(f"not a valid {what}")
        return value

    return check


MAC = _matching(_MAC, "Bluetooth address")
OUI = _matching(_OUI, "address prefix")
UUID = _matching(_UUID, "UUID")
HEX = vol.All(vol.Length(min=2, max=2 * MAX_DATA), _matching(_HEX, "hex string"))

SERVICE = vol.Schema(
    {vol.Required("service"): UUID, vol.Required("notify"): UUID, vol.Required("write"): UUID}
)


class Link:
    """One GATT link to a printer, owned by one websocket subscription."""

    def __init__(self, hass: HomeAssistant, connection, msg_id: int, address: str) -> None:
        self.hass = hass
        self.connection = connection
        self.msg_id = msg_id
        self.address = address
        self.client: BleakClientWithServiceCache | None = None
        self.write_char = None
        self.lock = asyncio.Lock()
        self.closed = False
        self.task: asyncio.Task | None = None

    def send_event(self, event: dict[str, Any]) -> None:
        if not self.closed:
            self.connection.send_message(websocket_api.event_message(self.msg_id, event))

    @callback
    def on_notify(self, _char: Any, data: bytearray) -> None:
        if 0 < len(data) <= MAX_DATA:
            _LOGGER.debug("%s: reply %s", self.address, bytes(data[:16]).hex())
            self.send_event({"notify": bytes(data).hex()})

    @callback
    def on_disconnect(self, _client: Any) -> None:
        if self.closed:
            return
        _LOGGER.debug("%s disconnected", self.address)
        self.send_event({"disconnected": True})
        self.closed = True
        _links(self.hass).pop((self.connection, self.msg_id), None)
        self.connection.subscriptions.pop(self.msg_id, None)

    @callback
    def unsubscribe(self) -> None:
        """The subscription ended or the websocket closed: let go of the printer."""
        self.closed = True
        _links(self.hass).pop((self.connection, self.msg_id), None)
        if self.task and not self.task.done():
            self.task.cancel()
        if self.client is not None:
            client, self.client = self.client, None
            self.hass.async_create_background_task(
                _disconnect(client, self.address), f"{DOMAIN} disconnect {self.address}"
            )


async def _disconnect(client: BleakClientWithServiceCache, address: str) -> None:
    try:
        await client.disconnect()
    except (BleakError, TimeoutError, OSError) as err:
        _LOGGER.debug("Disconnecting %s: %s", address, err)


def _links(hass: HomeAssistant) -> dict[tuple[Any, int], Link]:
    return hass.data.setdefault(DOMAIN, {}).setdefault("links", {})


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register the bridge's websocket commands (once)."""
    if hass.data.setdefault(DOMAIN, {}).get("bridge_registered"):
        return
    hass.data[DOMAIN]["bridge_registered"] = True
    websocket_api.async_register_command(hass, ws_printers)
    websocket_api.async_register_command(hass, ws_connect)
    websocket_api.async_register_command(hass, ws_write)


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "stickerbox/printers",
        vol.Optional("ouis", default=[]): vol.All([OUI], vol.Length(max=16)),
        vol.Optional("prefixes", default=[]): vol.All(
            [vol.All(str, vol.Length(min=1, max=32))], vol.Length(max=512)
        ),
    }
)
@callback
def ws_printers(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Connectable BLE devices that may be label printers."""
    ouis = tuple(o.upper() for o in msg["ouis"])
    prefixes = tuple(p.lower() for p in msg["prefixes"])
    found: dict[str, dict[str, Any]] = {}
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        address = info.address.upper()
        name = info.name or ""
        if not (address.startswith(ouis) and ouis) and not (
            prefixes and name.lower().startswith(prefixes)
        ):
            continue
        best = found.get(address)
        if best is None or info.rssi > best["rssi"]:
            found[address] = {
                "address": address,
                "name": name,
                "rssi": info.rssi,
                "source": info.source,
            }
    connection.send_result(msg["id"], {"printers": list(found.values())[:256]})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "stickerbox/connect",
        vol.Required("address"): MAC,
        vol.Required("services"): vol.All([SERVICE], vol.Length(min=1, max=8)),
    }
)
@websocket_api.async_response
async def ws_connect(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Open a link to a printer and pass its notifications on."""
    msg_id = msg["id"]
    address = msg["address"].upper()
    links = _links(hass)
    if len(links) >= MAX_LINKS:
        connection.send_error(msg_id, "too_many_links", f"At most {MAX_LINKS} printer links at once")
        return
    if any(link.address == address for link in links.values()):
        connection.send_error(msg_id, "busy", f"{address} is already linked")
        return
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        connection.send_error(
            msg_id,
            "not_found",
            f"Home Assistant can't reach {address} right now (turned off, out of range, "
            "or only seen by a passive proxy)",
        )
        return

    link = Link(hass, connection, msg_id, address)
    links[(connection, msg_id)] = link
    # Registered before connecting, so a websocket that closes meanwhile
    # still cancels the connect and frees the slot.
    connection.subscriptions[msg_id] = link.unsubscribe
    link.task = asyncio.current_task()

    started = time.monotonic()
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            client = await establish_connection(
                BleakClientWithServiceCache,
                ble_device,
                address,
                disconnected_callback=link.on_disconnect,
                max_attempts=3,
            )
    except asyncio.CancelledError:
        link.closed = True
        links.pop((connection, msg_id), None)
        raise
    except (BleakError, TimeoutError, OSError) as err:
        link.closed = True
        links.pop((connection, msg_id), None)
        connection.subscriptions.pop(msg_id, None)
        connection.send_error(msg_id, "connect_failed", f"Connecting to {address} failed: {err}")
        return

    if link.closed:  # unsubscribed while connecting
        await _disconnect(client, address)
        return
    link.client = client

    chosen = None
    for spec in msg["services"]:
        service = client.services.get_service(spec["service"])
        if service is None:
            continue
        notify = service.get_characteristic(spec["notify"])
        write = service.get_characteristic(spec["write"])
        if notify is not None and write is not None:
            chosen = (spec["service"], notify, write)
            break
    if chosen is None:
        link.unsubscribe()
        connection.subscriptions.pop(msg_id, None)
        connection.send_error(msg_id, "no_service", f"{address} has none of the given services")
        return

    service_uuid, notify, write = chosen
    try:
        await client.start_notify(notify, link.on_notify)
    except (BleakError, TimeoutError, OSError) as err:
        link.unsubscribe()
        connection.subscriptions.pop(msg_id, None)
        connection.send_error(msg_id, "connect_failed", f"Notifications from {address} failed: {err}")
        return
    if link.closed:
        return
    link.write_char = write
    took = time.monotonic() - started
    (_LOGGER.warning if took > 10 else _LOGGER.debug)(
        "Linked to %s in %.1f s (service %s, mtu %s)", address, took, service_uuid, client.mtu_size
    )
    connection.send_result(msg_id, {"service": service_uuid, "mtu": client.mtu_size})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "stickerbox/write",
        vol.Required("link"): vol.All(int, vol.Range(min=1)),
        vol.Required("data"): HEX,
    }
)
@websocket_api.async_response
async def ws_write(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Write data to one of this connection's links, in order."""
    link = _links(hass).get((connection, msg["link"]))
    if link is None or link.closed or link.client is None or link.write_char is None:
        connection.send_error(msg["id"], "not_connected", "That printer link is not open")
        return
    data = bytes.fromhex(msg["data"])
    queued = time.monotonic()
    try:
        # One link's writes run one after another, in the order they came.
        async with link.lock, asyncio.timeout(WRITE_TIMEOUT):
            started = time.monotonic()
            client = link.client
            if client is None:
                raise BleakError("disconnected")
            piece = max(20, min(MAX_PIECE, (client.mtu_size or 23) - 3))
            for start in range(0, len(data), piece):
                if start:
                    await asyncio.sleep(PIECE_GAP)
                await client.write_gatt_char(link.write_char, data[start : start + piece], response=True)
    except (BleakError, TimeoutError, OSError) as err:
        connection.send_error(msg["id"], "write_failed", f"Writing to {link.address} failed: {err}")
        return
    done = time.monotonic()
    waited, wrote = started - queued, done - started
    (_LOGGER.warning if wrote > SLOW else _LOGGER.debug)(
        "%s: wrote %d bytes in %.0f ms (waited %.0f ms for earlier writes)",
        link.address,
        len(data),
        wrote * 1000,
        waited * 1000,
    )
    connection.send_result(msg["id"])
