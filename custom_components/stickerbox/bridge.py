"""Bluetooth bridge: lets Stickerbox reach a label printer through Home Assistant.

Home Assistant reaches BLE devices through its own adapter or through ESPHome
Bluetooth proxies. Stickerbox's printer service (supvan-cups) uses that
through three commands: find printers, open a GATT link to one, write to it
(and receive its notifications). Home Assistant picks the adapter or proxy
with the best signal.

Two ways in:

- ``/api/stickerbox/bridge``, with the integration's **bridge key**: a
  websocket that knows only these commands. The key opens nothing else in
  Home Assistant. Wrong keys count as failed logins (Home Assistant's IP ban
  and its "login attempt failed" notification).
- Home Assistant's own websocket API, for administrators (older setups that
  gave Stickerbox an access token).

Either way the bridge reaches **Supvan printers only** (recognised by address
prefix or name, see const.py) and opens links only on their known printer
services, so it can't be used to write to other Bluetooth devices.

Commands:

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
import hmac
import json
import logging
import re
import time
from typing import Any

import voluptuous as vol
from aiohttp import WSMsgType, web
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth, websocket_api
from homeassistant.components.http import HomeAssistantView
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback

from .const import CONF_BRIDGE_KEY, DOMAIN, KNOWN_SERVICES, is_printer

_LOGGER = logging.getLogger(__name__)

# Links open at once through this Home Assistant (each takes a slot on the
# adapter or proxy that carries it).
MAX_LINKS = 4
# Bridge websocket connections at once (supvan-cups opens one per link).
MAX_BRIDGE_CONNECTIONS = 8
# Connections that haven't shown the key yet, on top of those. One more
# pushes out the oldest, so silent ones can't keep Stickerbox out.
MAX_WAITING_CONNECTIONS = 8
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
AUTH_TIMEOUT = 10
# A bridge connection that sends nothing for this long is closed (and its
# link with it), so a client that vanished can't keep a proxy slot.
# supvan-cups is never silent that long while it holds a link: it releases
# idle links after 60 s, or checks the printer every 30 s.
IDLE_TIMEOUT = 120
BRIDGE_PATH = "/api/stickerbox/bridge"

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
PRINTERS = {
    vol.Optional("ouis", default=[]): vol.All([OUI], vol.Length(max=16)),
    vol.Optional("prefixes", default=[]): vol.All(
        [vol.All(str, vol.Length(min=1, max=32))], vol.Length(max=512)
    ),
}
CONNECT = {
    vol.Required("address"): MAC,
    vol.Required("services"): vol.All([SERVICE], vol.Length(min=1, max=8)),
}
WRITE = {
    vol.Required("link"): vol.All(int, vol.Range(min=1, max=2**31)),
    vol.Required("data"): HEX,
}


class Link:
    """One GATT link to a printer, owned by one websocket subscription."""

    def __init__(self, hass: HomeAssistant, connection, msg_id: int, address: str) -> None:
        self.hass = hass
        self.connection = connection
        self.msg_id = msg_id
        self.address = address
        self.client: BleakClientWithServiceCache | None = None
        self.write_char = None
        self.ready = False  # the connect was answered with success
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
        # Before there is a client, a connection attempt failed and the next
        # one may work: do_connect looks at how it ended.
        if self.closed or self.client is None:
            return
        _LOGGER.debug("%s disconnected", self.address)
        if not self.ready:  # do_connect answers with an error
            self.closed = True
            return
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


# ---------------------------------------------------------------- commands


async def do_printers(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Connectable BLE devices that are Supvan printers (and match the filter)."""
    ouis = tuple(o.upper() for o in msg["ouis"])
    prefixes = tuple(p.lower() for p in msg["prefixes"])
    found: dict[str, dict[str, Any]] = {}
    for info in bluetooth.async_discovered_service_info(hass, connectable=True):
        address = info.address.upper()
        name = info.name or ""
        if not is_printer(address, name):
            continue
        if not (ouis and address.startswith(ouis)) and not (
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


def _printer_known(hass: HomeAssistant, address: str) -> bool:
    return any(
        info.address.upper() == address and is_printer(address, info.name)
        for info in bluetooth.async_discovered_service_info(hass, connectable=True)
    )


async def do_connect(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Open a link to a printer and pass its notifications on."""
    msg_id = msg["id"]
    address = msg["address"].upper()
    links = _links(hass)
    # Only the known printer services, whatever the client asked for.
    wanted = [
        s
        for s in msg["services"]
        if (s["service"].lower(), s["notify"].lower(), s["write"].lower()) in KNOWN_SERVICES
    ]
    if not wanted:
        connection.send_error(msg_id, "no_service", "None of those are printer services")
        return
    if not _printer_known(hass, address):
        connection.send_error(
            msg_id,
            "not_found",
            f"Home Assistant doesn't see a label printer at {address} right now (turned off, "
            "out of range, or only seen by a passive proxy)",
        )
        return
    if len(links) >= MAX_LINKS:
        connection.send_error(msg_id, "too_many_links", f"At most {MAX_LINKS} printer links at once")
        return
    if any(link.address == address for link in links.values()):
        connection.send_error(msg_id, "busy", f"{address} is already linked")
        return
    ble_device = bluetooth.async_ble_device_from_address(hass, address, connectable=True)
    if ble_device is None:
        connection.send_error(msg_id, "not_found", f"Home Assistant can't reach {address} right now")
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

    link.client = client
    if link.closed or not client.is_connected:
        link.unsubscribe()
        connection.subscriptions.pop(msg_id, None)
        connection.send_error(msg_id, "connect_failed", f"{address} disconnected right after connecting")
        return

    chosen = None
    for spec in wanted:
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
        connection.send_error(msg_id, "no_service", f"{address} has none of the printer services")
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
        link.unsubscribe()
        connection.subscriptions.pop(msg_id, None)
        connection.send_error(msg_id, "connect_failed", f"{address} disconnected right after connecting")
        return
    link.write_char = write
    link.ready = True
    took = time.monotonic() - started
    (_LOGGER.warning if took > 10 else _LOGGER.debug)(
        "Linked to %s in %.1f s (service %s, mtu %s)", address, took, service_uuid, client.mtu_size
    )
    connection.send_result(msg_id, {"service": service_uuid, "mtu": client.mtu_size})


async def do_write(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    """Write data to one of this connection's links, in order."""
    link = _links(hass).get((connection, msg["link"]))
    if link is None or link.closed or link.client is None or link.write_char is None:
        connection.send_error(msg["id"], "not_connected", "That printer link is not open")
        return
    data = bytes.fromhex(msg["data"])
    queued = time.monotonic()
    started = queued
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


# --------------------------------- door 1: Home Assistant's websocket API (admins)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "stickerbox/printers", **PRINTERS})
@websocket_api.async_response
async def ws_printers(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    await do_printers(hass, connection, msg)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "stickerbox/connect", **CONNECT})
@websocket_api.async_response
async def ws_connect(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    await do_connect(hass, connection, msg)


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "stickerbox/write", **WRITE})
@websocket_api.async_response
async def ws_write(hass: HomeAssistant, connection, msg: dict[str, Any]) -> None:
    await do_write(hass, connection, msg)


# ------------------------------------------- door 2: the bridge key endpoint


class BridgeConnection:
    """One bridge websocket; offers what the commands use of Home
    Assistant's own connections (send_result, send_error, send_message,
    subscriptions)."""

    def __init__(self, ws: web.WebSocketResponse) -> None:
        self.ws = ws
        self.subscriptions: dict[int, Any] = {}
        self.queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=4096)
        self.overflowed = False

    def send_message(self, message: Any) -> None:
        if self.overflowed:
            return
        text = message if isinstance(message, str) else json.dumps(message)
        try:
            self.queue.put_nowait(text)
        except asyncio.QueueFull:
            # The client stopped reading: close the connection (which also
            # ends its links) instead of holding messages without limit.
            _LOGGER.warning("A bridge connection stopped reading; closing it")
            self.overflowed = True
            asyncio.get_running_loop().create_task(self.ws.close())

    def send_result(self, msg_id: int, result: Any = None) -> None:
        self.send_message(websocket_api.result_message(msg_id, result))

    def send_error(self, msg_id: int, code: str, message: str) -> None:
        self.send_message(websocket_api.error_message(msg_id, code, message))

    @callback
    def close_all(self) -> None:
        for unsub in list(self.subscriptions.values()):
            unsub()
        self.subscriptions.clear()


_SCHEMAS = {
    "stickerbox/printers": (vol.Schema(PRINTERS, extra=vol.REMOVE_EXTRA), do_printers),
    "stickerbox/connect": (vol.Schema(CONNECT, extra=vol.REMOVE_EXTRA), do_connect),
    "stickerbox/write": (vol.Schema(WRITE, extra=vol.REMOVE_EXTRA), do_write),
}


def _check_key(hass: HomeAssistant, given: Any) -> tuple[bool, bool]:
    """(right key, its integration entry is loaded)."""
    if not isinstance(given, str):
        return False, False
    for entry in hass.config_entries.async_entries(DOMAIN):
        key = entry.data.get(CONF_BRIDGE_KEY)
        if key and hmac.compare_digest(given.encode("utf-8", "surrogatepass"), key.encode()):
            return True, entry.state is ConfigEntryState.LOADED
    return False, False


class BridgeView(HomeAssistantView):
    """``/api/stickerbox/bridge``: the printer bridge, with the bridge key."""

    url = BRIDGE_PATH
    name = "api:stickerbox:bridge"
    requires_auth = False  # the bridge key is checked below; it opens only this

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.open = 0  # logged in
        self.waiting: dict[web.WebSocketResponse, web.Request] = {}  # not yet, oldest first

    async def get(self, request: web.Request) -> web.StreamResponse:
        from homeassistant.components.http.ban import process_success_login, process_wrong_login

        hass = self.hass
        if self.open >= MAX_BRIDGE_CONNECTIONS:
            return web.Response(status=503, text="too many bridge connections")
        ws = web.WebSocketResponse(max_msg_size=16 * 1024, timeout=2)
        await ws.prepare(request)
        if len(self.waiting) >= MAX_WAITING_CONNECTIONS:
            oldest = next(iter(self.waiting))
            transport = self.waiting.pop(oldest).transport
            if transport is not None:
                transport.abort()
        self.waiting[ws] = request
        logged_in = False
        conn = BridgeConnection(ws)
        sender = hass.async_create_background_task(_send_loop(conn), f"{DOMAIN} bridge sender")
        tasks: set[asyncio.Task] = set()
        try:
            await ws.send_json({"type": "auth_required"})
            try:
                first = await ws.receive_json(timeout=AUTH_TIMEOUT)
            except (TimeoutError, ValueError, TypeError):
                first = None
            if self.waiting.pop(ws, None) is None:
                return ws  # pushed out by newer connections
            auth = isinstance(first, dict) and first.get("type") == "auth"
            right, loaded = _check_key(hass, first.get("bridge_key") if auth else None)
            if not right:
                await process_wrong_login(request)
                await ws.send_json({"type": "auth_invalid", "message": "wrong bridge key"})
                return ws
            if not loaded:
                # Refused, but not a failed login: Home Assistant would ban
                # Stickerbox's address for the right key.
                await ws.send_json({"type": "auth_invalid", "message": "the integration isn't loaded"})
                return ws
            logged_in = True
            self.open += 1
            process_success_login(request)
            await ws.send_json({"type": "auth_ok"})
            while True:
                try:
                    raw = await ws.receive(timeout=IDLE_TIMEOUT)
                except TimeoutError:
                    _LOGGER.debug("Closing a bridge connection that went quiet")
                    break
                if raw.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
                if raw.type != WSMsgType.TEXT:
                    continue
                try:
                    msg = json.loads(raw.data)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                msg_id = msg.get("id")
                if not isinstance(msg_id, int) or isinstance(msg_id, bool) or not 0 < msg_id < 2**31:
                    continue
                kind = msg.get("type")
                if kind == "unsubscribe_events":
                    sub = msg.get("subscription")
                    unsub = conn.subscriptions.pop(sub, None) if isinstance(sub, int) else None
                    if unsub:
                        unsub()
                        conn.send_result(msg_id)
                    else:
                        conn.send_error(msg_id, "not_found", "Subscription not found.")
                    continue
                handler = _SCHEMAS.get(kind) if isinstance(kind, str) else None
                if handler is None:
                    conn.send_error(msg_id, "unknown_command", "Unknown command.")
                    continue
                schema, func = handler
                try:
                    body = schema({k: v for k, v in msg.items() if k not in ("id", "type")})
                except vol.Invalid as err:
                    conn.send_error(msg_id, "invalid_format", str(err)[:200])
                    continue
                task = hass.async_create_task(func(hass, conn, {**body, "id": msg_id, "type": kind}))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            # First, before any await: Home Assistant cancels this handler
            # once the client is gone, and then the rest may not run.
            self.waiting.pop(ws, None)
            if logged_in:
                self.open -= 1
            conn.close_all()
            for task in tasks:
                task.cancel()
            try:
                conn.queue.put_nowait(None)
            except asyncio.QueueFull:
                sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
            if not ws.closed:
                await ws.close()
        return ws


async def _send_loop(conn: BridgeConnection) -> None:
    while True:
        text = await conn.queue.get()
        if text is None or conn.ws.closed:
            if not conn.ws.closed:
                await conn.ws.close()
            return
        try:
            await conn.ws.send_str(text)
        except (ConnectionError, RuntimeError):
            return


@callback
def async_register(hass: HomeAssistant) -> None:
    """Register both ways in (once)."""
    data = hass.data.setdefault(DOMAIN, {})
    if data.get("bridge_registered"):
        return
    data["bridge_registered"] = True
    websocket_api.async_register_command(hass, ws_printers)
    websocket_api.async_register_command(hass, ws_connect)
    websocket_api.async_register_command(hass, ws_write)
    hass.http.register_view(BridgeView(hass))
