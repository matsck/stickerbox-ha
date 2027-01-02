"""Test helpers: a fake label printer behind a fake Bleak client."""

from __future__ import annotations

import pathlib

# Home Assistant's test config has its own custom_components package; add
# this repository's to it so the integration and its modules are found.
import custom_components

_OURS = str(pathlib.Path(__file__).resolve().parents[1] / "custom_components")
if _OURS not in custom_components.__path__:
    custom_components.__path__.append(_OURS)

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from bleak.exc import BleakError

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from pytest_homeassistant_custom_component.common import MockConfigEntry

E0FF = "0000e0ff-3c17-d293-8e48-14fe2e4da212"
SIG = "-0000-1000-8000-00805f9b34fb"
FFE1 = f"0000ffe1{SIG}"
FFE9 = f"0000ffe9{SIG}"
SERVICES = [
    {"service": f"0000fee7{SIG}", "notify": f"0000fec1{SIG}", "write": f"0000fec1{SIG}"},
    {"service": E0FF, "notify": FFE1, "write": FFE9},
    {"service": f"0000ff00{SIG}", "notify": f"0000ff01{SIG}", "write": f"0000ff02{SIG}"},
]
ADDRESS = "A4:93:40:8B:97:E1"

CMD_BUF_FULL = 0x10
CMD_INQUIRY_STA = 0x11
CMD_START_PRINT = 0x13
CMD_STOP_PRINT = 0x14


class FakeService:
    def __init__(self, uuid: str, chars: list[str]) -> None:
        self.uuid = uuid
        self.chars = {c: SimpleNamespace(uuid=c) for c in chars}

    def get_characteristic(self, uuid: str):
        return self.chars.get(uuid)


class FakeServices:
    def __init__(self, services: dict[str, FakeService]) -> None:
        self.services = services

    def get_service(self, uuid: str):
        return self.services.get(uuid)


class FakePrinter:
    """Answers command frames the way a T50 does over BLE.

    Every 16-byte command frame (7E 5A ...) gets a 20-byte notification that
    echoes the command at offset 7. START_PRINT raises the printing flag,
    which drops 0.4 s after the last BUF_FULL; BUF_FULL counts a label.
    Data frames (512 bytes, in pieces) get no answer, as over real BLE.
    """

    def __init__(self, mtu: int = 247, has_service: bool = True) -> None:
        self.mtu_size = mtu
        self.services = FakeServices(
            {E0FF: FakeService(E0FF, [FFE1, FFE9])} if has_service else {}
        )
        self.writes: list[tuple[str, bytes, bool]] = []
        self.notify_cb = None
        self.disconnected_callback = None
        self.disconnected = False
        self.disconnect_calls = 0
        self.printing = False
        self.last_activity = 0.0
        self.count = 7
        self.labels = 0
        self.buf_fulls = 0
        # Labels to give up on without feeding or counting them (the
        # printer still lowers its printing flag afterwards).
        self.drop_next = 0
        self.extra_notify: bytes | None = None

    @property
    def is_connected(self) -> bool:
        return not self.disconnected

    async def start_notify(self, char, callback) -> None:
        assert char.uuid == FFE1
        self.notify_cb = callback

    async def write_gatt_char(self, char, data, response: bool = False) -> None:
        if self.disconnected:
            raise BleakError("not connected")
        assert char.uuid == FFE9
        data = bytes(data)
        self.writes.append((char.uuid, data, response))
        await asyncio.sleep(0)
        if len(data) == 16 and data[:2] == b"\x7e\x5a":
            self._answer(data)

    def _answer(self, frame: bytes) -> None:
        cmd = frame[7]
        now = time.monotonic()
        if cmd == CMD_START_PRINT:
            self.printing, self.last_activity = True, now
        elif cmd == CMD_BUF_FULL:
            self.buf_fulls += 1
            if self.drop_next > 0:
                self.drop_next -= 1
            else:
                self.count += 1
                self.labels += 1
            self.last_activity = now
        elif cmd == CMD_STOP_PRINT:
            self.printing = False
        reply = bytearray(20)
        reply[0:2] = b"\x7e\x5a"
        reply[7] = cmd
        if cmd == CMD_INQUIRY_STA:
            if self.printing and now - self.last_activity < 0.4:
                reply[16] |= 0x40
            reply[18:20] = (self.count & 0xFFFF).to_bytes(2, "little")
        loop = asyncio.get_running_loop()
        if self.extra_notify is not None:
            loop.call_soon(self.notify_cb, None, bytearray(self.extra_notify))
        loop.call_soon(self.notify_cb, None, reply)

    async def disconnect(self) -> None:
        self.disconnect_calls += 1
        if not self.disconnected:
            self.disconnected = True
            if self.disconnected_callback:
                self.disconnected_callback(self)

    def drop(self) -> None:
        """The printer goes out of range."""
        self.disconnected = True
        if self.disconnected_callback:
            self.disconnected_callback(self)

    def data_writes(self) -> list[bytes]:
        return [d for _, d, _ in self.writes if not (len(d) == 16 and d[:2] == b"\x7e\x5a")]


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Load custom_components/ in every test."""
    yield


@pytest.fixture
def printer() -> FakePrinter:
    return FakePrinter()


@pytest.fixture
def ble_world(printer: FakePrinter):
    """What Home Assistant's Bluetooth sees, and connects to the fake printer."""
    seen = [
        SimpleNamespace(address=ADDRESS.lower(), name="T0178B2603097351", rssi=-80, source="hci0"),
        SimpleNamespace(address=ADDRESS, name="T0178B2603097351", rssi=-60, source="F0:24:F9:4E:22:AA"),
        SimpleNamespace(address="11:22:33:44:55:66", name="Kitchen sensor", rssi=-50, source="hci0"),
        SimpleNamespace(address="A4:93:40:00:00:09", name=None, rssi=-70, source="hci0"),
        SimpleNamespace(address="22:22:33:44:55:66", name="t0178bXYZ", rssi=-90, source="hci0"),
    ]
    state = SimpleNamespace(seen=seen, reachable={ADDRESS}, connect_error=None, connects=0)

    def device_from_address(hass, address, connectable=True):
        return SimpleNamespace(address=address) if address in state.reachable else None

    async def establish(client_class, device, name, disconnected_callback=None, **kwargs):
        state.connects += 1
        if state.connect_error is not None:
            raise state.connect_error
        printer.disconnected_callback = disconnected_callback
        printer.disconnected = False
        return printer

    base = "custom_components.stickerbox.bridge"
    with (
        patch(f"{base}.bluetooth.async_discovered_service_info", side_effect=lambda hass, connectable=True: state.seen),
        patch(f"{base}.bluetooth.async_ble_device_from_address", side_effect=device_from_address),
        patch(f"{base}.establish_connection", side_effect=establish),
    ):
        yield state


BRIDGE_KEY = "sbb_" + "K" * 43
ENTRY_DATA = {
    "url": "http://labelprinterservice.local",
    "api_key": "sb_testkey_0123456789",
    "bridge_key": BRIDGE_KEY,
    "handed_over": False,
}


PRINT_ID = "a" * 32


def queued(print_id: str, name: str, state: str = "queued", **extra) -> dict:
    """A print as Stickerbox's GET /api/queue lists it."""
    return {"id": print_id, "name": name, "state": state, "labels": 5, "message": "", "on": [], **extra}


def t50(**extra) -> dict:
    """A printer as Stickerbox's GET /api/status lists it."""
    return {
        "name": "t50_1", "label": "Workshop", "model": "Katasymbol T50M Pro", "online": True, "attention": [],
        "size": "40x30", "size_source": "roll",
        "details": {"remaining": 180, "battery": "ok", "firmware": 12, "roll": {"gap_mm": 2, "product": 77}},
        **extra,
    }


@pytest.fixture(autouse=True)
def api():
    """The Stickerbox the integration polls: one printer, an empty queue.
    Tests change `api.printers` and `api.pending`."""
    fake = AsyncMock()
    fake.printers, fake.pending, fake.paused = [t50()], [], False

    async def status():
        return {
            "online": True,
            "printers": fake.printers,
            "queue": {"pending": len(fake.pending), "labels": sum(i["labels"] for i in fake.pending),
                      "paused": fake.paused},
        }

    async def queue():
        return {"paused": fake.paused, "pending": list(fake.pending), "finished": [], "others": []}

    async def set_queue_paused(paused):
        fake.paused = paused

    async def cancel_print(print_id):
        fake.pending = [i for i in fake.pending if i["id"] != print_id]

    fake.status.side_effect = status
    fake.queue.side_effect = queue
    fake.set_queue_paused.side_effect = set_queue_paused
    fake.cancel_print.side_effect = cancel_print
    with patch("custom_components.stickerbox.StickerboxClient", return_value=fake):
        yield fake


@pytest.fixture
async def setup_stickerbox(hass: HomeAssistant, mock_bluetooth, ble_world, api):
    """The integration set up with one config entry."""
    entry = MockConfigEntry(domain="stickerbox", data=dict(ENTRY_DATA), unique_id="stickerbox", version=2)
    entry.add_to_hass(hass)
    assert await async_setup_component(hass, "stickerbox", {})
    await hass.async_block_till_done()
    return entry
