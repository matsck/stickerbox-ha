"""The bridge endpoint /api/stickerbox/bridge, opened with the bridge key."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.core import HomeAssistant

from .conftest import ADDRESS, BRIDGE_KEY, E0FF, SERVICES, FakePrinter

PATH = "/api/stickerbox/bridge"


@pytest.fixture
def wrong_logins():
    """Counts failed logins; Home Assistant's real functions still run."""
    from homeassistant.components.http import ban

    with patch.object(ban, "process_wrong_login", new=AsyncMock(wraps=ban.process_wrong_login)) as wrong:
        yield wrong


async def open_bridge(client, key=BRIDGE_KEY):
    ws = await client.ws_connect(PATH)
    hello = await ws.receive_json()
    assert hello == {"type": "auth_required"}
    await ws.send_json({"type": "auth", "bridge_key": key})
    return ws, await ws.receive_json()


async def test_wrong_keys_are_refused_and_counted(hass: HomeAssistant, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    for bad in (BRIDGE_KEY[:-1] + "x", "", BRIDGE_KEY + "x", None, 5, "eyJ-a-home-assistant-token", "\ud800"):
        ws = await client.ws_connect(PATH)
        await ws.receive_json()
        await ws.send_json({"type": "auth", "bridge_key": bad})
        assert (await ws.receive_json())["type"] == "auth_invalid"
        msg = await ws.receive()
        assert msg.type.name in ("CLOSE", "CLOSED", "CLOSING")
    # Wrong message types and a token instead of the key too.
    ws = await client.ws_connect(PATH)
    await ws.receive_json()
    await ws.send_json({"type": "auth", "access_token": BRIDGE_KEY})
    assert (await ws.receive_json())["type"] == "auth_invalid"
    assert wrong_logins.await_count == 8, "each counts as a failed login (Home Assistant's IP ban)"
    from homeassistant.components import persistent_notification

    notes = persistent_notification._async_get_or_create_notifications(hass)
    assert any("Login attempt" in n["title"] for n in notes.values()), "and shows Home Assistant's notification"


async def test_no_key_in_time_is_refused(hass, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    with patch("custom_components.stickerbox.bridge.AUTH_TIMEOUT", 0.2):
        ws = await client.ws_connect(PATH)
        await ws.receive_json()
        assert (await asyncio.wait_for(ws.receive_json(), 2))["type"] == "auth_invalid"
    assert wrong_logins.await_count == 1


async def test_the_key_opens_the_bridge(hass, setup_stickerbox, hass_client_no_auth, wrong_logins, printer: FakePrinter) -> None:
    client = await hass_client_no_auth()
    ws, answer = await open_bridge(client)
    assert answer == {"type": "auth_ok"}
    await ws.send_json({"id": 1, "type": "stickerbox/printers", "ouis": ["A4:93:40"]})
    msg = await ws.receive_json()
    assert msg["success"] and {p["address"] for p in msg["result"]["printers"]} >= {ADDRESS}

    await ws.send_json({"id": 2, "type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES})
    msg = await ws.receive_json()
    assert msg["success"] and msg["result"] == {"service": E0FF, "mtu": 247}
    frame = bytearray(16)
    frame[0:2] = b"\x7e\x5a"
    frame[7] = 0x12
    await ws.send_json({"id": 3, "type": "stickerbox/write", "link": 2, "data": frame.hex()})
    got = [await asyncio.wait_for(ws.receive_json(), 2) for _ in range(2)]
    assert any(m.get("type") == "result" and m["id"] == 3 and m["success"] for m in got)
    event = next(m for m in got if m.get("type") == "event")
    assert event["id"] == 2 and bytes.fromhex(event["event"]["notify"])[7] == 0x12

    await ws.send_json({"id": 4, "type": "unsubscribe_events", "subscription": 2})
    assert (await ws.receive_json())["success"]
    await hass.async_block_till_done()
    assert printer.disconnect_calls == 1
    assert wrong_logins.await_count == 0


async def test_the_key_opens_nothing_else(hass, setup_stickerbox, hass_client_no_auth, wrong_logins, ble_world) -> None:
    client = await hass_client_no_auth()
    ws, _ = await open_bridge(client)
    # Home Assistant's own commands don't exist here.
    for i, cmd in enumerate(("get_states", "call_service", "get_config", "auth/current_user", "config/auth/list"), 10):
        await ws.send_json({"id": i, "type": cmd, "domain": "light", "service": "turn_on"})
        msg = await ws.receive_json()
        assert msg["error"]["code"] == "unknown_command", cmd
    # Not a printer: refused, nothing connected.
    ble_world.seen.append(SimpleNamespace(address="11:22:33:44:55:77", name="Front door lock", rssi=-40, source="hci0"))
    ble_world.reachable.add("11:22:33:44:55:77")
    await ws.send_json({"id": 20, "type": "stickerbox/connect", "address": "11:22:33:44:55:77", "services": SERVICES})
    assert (await ws.receive_json())["error"]["code"] == "not_found"
    assert ble_world.connects == 0


async def test_junk_is_ignored_or_refused(hass, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    ws, _ = await open_bridge(client)
    for junk in ("not json", "[]", "5", json.dumps({"type": "stickerbox/printers"}),
                 json.dumps({"id": "1", "type": "stickerbox/printers"}), json.dumps({"id": True, "type": "x"}),
                 json.dumps({"id": -1, "type": "x"}), json.dumps({"id": 2**40, "type": "x"})):
        await ws.send_str(junk)
    await ws.send_bytes(b"\x00\x01")
    # Bad arguments get a clear error; the connection stays usable.
    await ws.send_json({"id": 5, "type": "stickerbox/write", "link": 1, "data": "zz"})
    assert (await ws.receive_json())["error"]["code"] == "invalid_format"
    await ws.send_json({"id": 6, "type": "stickerbox/write", "link": 1, "data": "00"})
    assert (await ws.receive_json())["error"]["code"] == "not_connected"
    await ws.send_json({"id": 7, "type": "unsubscribe_events", "subscription": 99})
    assert (await ws.receive_json())["error"]["code"] == "not_found"
    # A message over the size limit ends the connection.
    await ws.send_str(json.dumps({"id": 8, "type": "stickerbox/write", "link": 1, "data": "00" * 20000}))
    msg = await ws.receive()
    assert msg.type.name in ("CLOSE", "CLOSED", "CLOSING", "ERROR")


async def test_closing_the_bridge_frees_the_printer(hass, setup_stickerbox, hass_client_no_auth, wrong_logins, printer) -> None:
    client = await hass_client_no_auth()
    ws, _ = await open_bridge(client)
    await ws.send_json({"id": 1, "type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES})
    assert (await ws.receive_json())["success"]
    await ws.close()
    await hass.async_block_till_done()
    assert printer.disconnect_calls == 1
    ws, answer = await open_bridge(client)
    await ws.send_json({"id": 1, "type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES})
    assert (await ws.receive_json())["success"], "free for the next connection"


async def test_key_refused_while_the_integration_is_unloaded(hass, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    await hass.config_entries.async_unload(setup_stickerbox.entry_id)
    _, answer = await open_bridge(client)
    assert answer["type"] == "auth_invalid"
    assert wrong_logins.await_count == 0, "the right key is no failed login (it could ban Stickerbox)"
    _, answer = await open_bridge(client, BRIDGE_KEY[:-1] + "x")
    assert answer["type"] == "auth_invalid"
    assert wrong_logins.await_count == 1, "a wrong one still is"
    await hass.config_entries.async_setup(setup_stickerbox.entry_id)
    _, answer = await open_bridge(client)
    assert answer == {"type": "auth_ok"}


async def test_silent_connections_cant_keep_stickerbox_out(hass, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    silent = [await client.ws_connect(PATH) for _ in range(20)]
    ws, answer = await open_bridge(client)
    assert answer == {"type": "auth_ok"}
    # The oldest were dropped for the newer ones, and the one logged in stays.
    await silent[0].receive_json()  # auth_required
    assert (await asyncio.wait_for(silent[0].receive(), 3)).type.name in ("CLOSE", "CLOSED", "CLOSING", "ERROR")
    more = [await client.ws_connect(PATH) for _ in range(10)]
    await ws.send_json({"id": 1, "type": "stickerbox/printers"})
    assert (await ws.receive_json())["success"]
    assert wrong_logins.await_count == 0
    for conn in [*silent, *more]:
        await conn.close()


async def test_at_most_eight_logged_in_connections(hass, setup_stickerbox, hass_client_no_auth, wrong_logins) -> None:
    client = await hass_client_no_auth()
    conns = [(await open_bridge(client))[0] for _ in range(8)]
    assert (await client.get(PATH)).status == 503
    await conns[0].close()
    for _ in range(30):  # the server lets go of it a moment later
        if (await client.get(PATH)).status != 503:
            break
        await asyncio.sleep(0.1)
    _, answer = await open_bridge(client)
    assert answer == {"type": "auth_ok"}


async def test_a_quiet_connection_is_closed(hass, setup_stickerbox, hass_client_no_auth, wrong_logins, printer) -> None:
    """A client that vanished can't keep a proxy slot."""
    client = await hass_client_no_auth()
    with patch("custom_components.stickerbox.bridge.IDLE_TIMEOUT", 0.3):
        ws, _ = await open_bridge(client)
        await ws.send_json({"id": 1, "type": "stickerbox/connect", "address": ADDRESS, "services": SERVICES})
        assert (await ws.receive_json())["success"]
        msg = await asyncio.wait_for(ws.receive(), 3)
        assert msg.type.name in ("CLOSE", "CLOSED", "CLOSING")
    await hass.async_block_till_done()
    assert printer.disconnect_calls == 1
