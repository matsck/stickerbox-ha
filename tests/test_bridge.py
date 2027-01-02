"""The Bluetooth bridge's websocket commands."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from bleak.exc import BleakError
import pytest

from .conftest import ADDRESS, E0FF, SERVICES, FakePrinter


def cmd_frame(cmd: int) -> str:
    frame = bytearray(16)
    frame[0:2] = b"\x7e\x5a"
    frame[7] = cmd
    return frame.hex()


async def next_event(ws, link_id: int) -> dict:
    msg = await asyncio.wait_for(ws.receive_json(), 2)
    assert msg["id"] == link_id and msg["type"] == "event", msg
    return msg["event"]


async def connect(ws, address: str = ADDRESS) -> tuple[int, dict]:
    await ws.send_json_auto_id({"type": "stickerbox/connect", "address": address, "services": SERVICES})
    msg = await ws.receive_json()
    return msg["id"], msg


async def test_printer_list_filters_and_keeps_the_best_signal(hass, setup_stickerbox, hass_ws_client) -> None:
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id({"type": "stickerbox/printers", "ouis": ["A4:93:40"], "prefixes": ["T0178B"]})
    msg = await ws.receive_json()
    assert msg["success"], msg
    printers = {p["address"]: p for p in msg["result"]["printers"]}
    # The kitchen sensor matches no printer rule: never listed.
    assert set(printers) == {ADDRESS, "A4:93:40:00:00:09", "22:22:33:44:55:66"}
    assert printers[ADDRESS]["source"] == "F0:24:F9:4E:22:AA", "the proxy hears it best"
    assert printers[ADDRESS]["rssi"] == -60
    assert printers["A4:93:40:00:00:09"]["name"] == ""

    await ws.send_json_auto_id({"type": "stickerbox/printers"})
    msg = await ws.receive_json()
    assert msg["result"]["printers"] == [], "no filter, no devices"


async def test_only_admins(hass, setup_stickerbox, hass_ws_client, hass_read_only_access_token) -> None:
    ws = await hass_ws_client(hass, hass_read_only_access_token)
    for cmd in (
        {"type": "stickerbox/printers", "ouis": ["A4:93:40"]},
        {"type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES},
        {"type": "stickerbox/write", "link": 1, "data": "00"},
    ):
        await ws.send_json_auto_id(cmd)
        msg = await ws.receive_json()
        assert not msg["success"] and msg["error"]["code"] == "unauthorized", msg


async def test_bad_input_is_refused(hass, setup_stickerbox, hass_ws_client) -> None:
    ws = await hass_ws_client(hass)
    bad = [
        {"type": "stickerbox/printers", "ouis": ["not hex"]},
        {"type": "stickerbox/printers", "prefixes": [""]},
        {"type": "stickerbox/printers", "prefixes": ["x" * 33]},
        {"type": "stickerbox/printers", "ouis": ["A4"] * 17},
        {"type": "stickerbox/connect", "address": "A4:93:40:8B:97", "services": SERVICES},
        {"type": "stickerbox/connect", "address": ADDRESS, "services": []},
        {"type": "stickerbox/connect", "address": ADDRESS, "services": [{"service": "x", "notify": "y", "write": "z"}]},
        {"type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES * 3},
        {"type": "stickerbox/write", "link": 1, "data": "abc"},
        {"type": "stickerbox/write", "link": 1, "data": "zz"},
        {"type": "stickerbox/write", "link": 1, "data": ""},
        {"type": "stickerbox/write", "link": 1, "data": "00" * 1025},
        {"type": "stickerbox/write", "link": 0, "data": "00"},
        {"type": "stickerbox/write", "link": "1", "data": "00"},
    ]
    for cmd in bad:
        await ws.send_json_auto_id(cmd)
        msg = await ws.receive_json()
        assert not msg["success"] and msg["error"]["code"] == "invalid_format", (cmd, msg)


async def test_link_passes_commands_and_answers(hass, setup_stickerbox, hass_ws_client, printer: FakePrinter) -> None:
    ws = await hass_ws_client(hass)
    link, msg = await connect(ws)
    assert msg["success"], msg
    assert msg["result"] == {"service": E0FF, "mtu": 247}

    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": cmd_frame(0x12)})
    # The notification can come before or after the write's result.
    got = [await asyncio.wait_for(ws.receive_json(), 2) for _ in range(2)]
    result = next(m for m in got if m["type"] == "result")
    event = next(m for m in got if m["type"] == "event")
    assert result["success"]
    assert event["id"] == link
    reply = bytes.fromhex(event["event"]["notify"])
    assert reply[:2] == b"\x7e\x5a" and reply[7] == 0x12

    # A 512-byte data frame goes out as 4 pieces of 128, write with response.
    before = len(printer.writes)
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": ("aabb" + "00" * 510)})
    msg = await ws.receive_json()
    assert msg["success"]
    pieces = printer.writes[before:]
    assert [len(d) for _, d, _ in pieces] == [128, 128, 128, 128]
    assert all(resp for _, _, resp in pieces)


async def test_small_mtu_means_smaller_pieces(hass, setup_stickerbox, hass_ws_client, printer: FakePrinter) -> None:
    printer.mtu_size = 23
    ws = await hass_ws_client(hass)
    link, _ = await connect(ws)
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": "aabb" + "00" * 98})
    assert (await ws.receive_json())["success"]
    assert [len(d) for _, d, _ in printer.writes] == [20, 20, 20, 20, 20]


async def test_writes_stay_in_order(hass, setup_stickerbox, hass_ws_client, printer: FakePrinter) -> None:
    ws = await hass_ws_client(hass)
    link, _ = await connect(ws)
    for i in range(6):
        await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": f"{i:02x}" * 300})
    results = [await ws.receive_json() for _ in range(6)]
    assert all(r["success"] for r in results)
    firsts = [d[0] for d in printer.data_writes()]
    assert firsts == sorted(firsts), "pieces of earlier writes come first"
    assert len(firsts) == 6 * 3


async def test_long_and_empty_notifications_are_dropped(hass, setup_stickerbox, hass_ws_client, printer) -> None:
    ws = await hass_ws_client(hass)
    link, _ = await connect(ws)
    printer.extra_notify = b"\x01" * 1025
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": cmd_frame(0x11)})
    got = [await asyncio.wait_for(ws.receive_json(), 2) for _ in range(2)]
    events = [m for m in got if m["type"] == "event"]
    assert len(events) == 1 and len(bytes.fromhex(events[0]["event"]["notify"])) == 20


async def test_a_link_belongs_to_its_connection(hass, setup_stickerbox, hass_ws_client) -> None:
    ws1 = await hass_ws_client(hass)
    ws2 = await hass_ws_client(hass)
    link, _ = await connect(ws1)
    await ws2.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": cmd_frame(0x12)})
    msg = await ws2.receive_json()
    assert msg["error"]["code"] == "not_connected"
    await ws1.send_json_auto_id({"type": "stickerbox/write", "link": link + 999, "data": "00"})
    msg = await ws1.receive_json()
    assert msg["error"]["code"] == "not_connected"


async def test_closing_the_websocket_frees_the_printer(hass, setup_stickerbox, hass_ws_client, printer) -> None:
    ws = await hass_ws_client(hass)
    await connect(ws)
    await ws.close()
    await hass.async_block_till_done()
    assert printer.disconnect_calls == 1
    ws2 = await hass_ws_client(hass)
    link, msg = await connect(ws2)
    assert msg["success"], "free again for the next link"


async def test_unsubscribing_frees_the_printer(hass, setup_stickerbox, hass_ws_client, printer) -> None:
    ws = await hass_ws_client(hass)
    link, _ = await connect(ws)
    await ws.send_json_auto_id({"type": "unsubscribe_events", "subscription": link})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    assert printer.disconnect_calls == 1
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": "00"})
    assert (await ws.receive_json())["error"]["code"] == "not_connected"


async def test_printer_dropping_out_is_reported(hass, setup_stickerbox, hass_ws_client, printer) -> None:
    ws = await hass_ws_client(hass)
    link, _ = await connect(ws)
    printer.drop()
    assert await next_event(ws, link) == {"disconnected": True}
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": "00"})
    assert (await ws.receive_json())["error"]["code"] == "not_connected"
    # And it can be linked again afterwards.
    _, msg = await connect(ws)
    assert msg["success"]


async def test_drop_during_connect_then_success(hass, setup_stickerbox, hass_ws_client, printer) -> None:
    """The first attempt drops, the connector's second one works: that link is used."""

    async def establish(client_class, device, name, disconnected_callback=None, **kwargs):
        printer.disconnected_callback = disconnected_callback
        printer.drop()
        printer.disconnected = False
        return printer

    ws = await hass_ws_client(hass)
    with patch("custom_components.stickerbox.bridge.establish_connection", side_effect=establish):
        link, msg = await connect(ws)
    assert msg["success"]
    assert printer.disconnect_calls == 0
    await ws.send_json_auto_id({"type": "stickerbox/write", "link": link, "data": "00"})
    assert (await ws.receive_json())["success"]


@pytest.mark.parametrize("when", ["connected", "notify"])
async def test_drop_right_after_connecting_is_answered(hass, setup_stickerbox, hass_ws_client, printer, when) -> None:
    """Stickerbox gets an error at once instead of waiting for an answer."""

    async def establish(client_class, device, name, disconnected_callback=None, **kwargs):
        printer.disconnected_callback = disconnected_callback
        printer.disconnected = False
        if when == "connected":
            printer.drop()
        return printer

    async def notify_drops(char, callback):
        printer.drop()

    ws = await hass_ws_client(hass)
    with (
        patch("custom_components.stickerbox.bridge.establish_connection", side_effect=establish),
        patch.object(printer, "start_notify", notify_drops if when == "notify" else printer.start_notify),
    ):
        _, msg = await connect(ws)
    assert msg["error"]["code"] == "connect_failed"
    _, msg = await connect(ws)
    assert msg["success"], "and the printer can be linked again"


async def test_connect_errors(hass, setup_stickerbox, hass_ws_client, ble_world, printer) -> None:
    ws = await hass_ws_client(hass)
    _, msg = await connect(ws, "A4:93:40:00:00:42")
    assert msg["error"]["code"] == "not_found"

    ble_world.connect_error = BleakError("out of slots")
    _, msg = await connect(ws)
    assert msg["error"]["code"] == "connect_failed" and "out of slots" in msg["error"]["message"]

    ble_world.connect_error = None
    printer.services.services.clear()
    _, msg = await connect(ws)
    assert msg["error"]["code"] == "no_service"
    assert printer.disconnect_calls == 1, "a useless link is closed at once"


async def test_one_link_per_printer_and_a_limit(hass, setup_stickerbox, hass_ws_client, ble_world) -> None:
    ws = await hass_ws_client(hass)
    _, msg = await connect(ws)
    assert msg["success"]
    _, msg = await connect(ws)
    assert msg["error"]["code"] == "busy"

    from types import SimpleNamespace

    others = [f"A4:93:40:00:00:0{i}" for i in range(1, 5)]
    ble_world.reachable.update(others)
    ble_world.seen.extend(SimpleNamespace(address=a, name="T0178B1", rssi=-70, source="hci0") for a in others)
    codes = []
    for address in others:
        _, msg = await connect(ws, address)
        codes.append("ok" if msg["success"] else msg["error"]["code"])
    assert codes == ["ok", "ok", "ok", "too_many_links"]


async def test_websocket_closing_while_connecting_cancels(hass, setup_stickerbox, hass_ws_client, ble_world, printer) -> None:
    gate = asyncio.Event()
    real = ble_world

    async def slow_establish(*args, **kwargs):
        await gate.wait()
        return printer

    from unittest.mock import patch

    with patch("custom_components.stickerbox.bridge.establish_connection", side_effect=slow_establish):
        ws = await hass_ws_client(hass)
        await ws.send_json_auto_id({"type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES})
        await asyncio.sleep(0.05)
        await ws.close()
        await hass.async_block_till_done()
        gate.set()
        await hass.async_block_till_done()
    assert real is ble_world
    ws2 = await hass_ws_client(hass)
    _, msg = await connect(ws2)
    assert msg["success"], "the slot was freed"


async def test_only_printers_and_printer_services(hass, setup_stickerbox, hass_ws_client, ble_world, printer) -> None:
    """The bridge can't be used to reach other Bluetooth devices."""
    from types import SimpleNamespace

    ws = await hass_ws_client(hass)
    # A device Home Assistant can reach, but not a printer.
    ble_world.seen.append(SimpleNamespace(address="11:22:33:44:55:77", name="Front door lock", rssi=-40, source="hci0"))
    ble_world.reachable.add("11:22:33:44:55:77")
    _, msg = await connect(ws, "11:22:33:44:55:77")
    assert msg["error"]["code"] == "not_found"
    assert ble_world.connects == 0
    # A printer, but services that aren't a printer's.
    other = [{"service": "0000180f-0000-1000-8000-00805f9b34fb", "notify": "00002a19-0000-1000-8000-00805f9b34fb",
              "write": "00002a19-0000-1000-8000-00805f9b34fb"}]
    await ws.send_json_auto_id({"type": "stickerbox/connect", "address": ADDRESS, "services": other})
    msg = await ws.receive_json()
    assert msg["error"]["code"] == "no_service"
    assert ble_world.connects == 0
