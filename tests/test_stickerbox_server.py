"""The sensors and queue controls against the real Stickerbox, printing on
the printer service's simulated printer.

Needs SUPVAN_BIN (supvan-printer-app), STICKERBOX_APP (Stickerbox's app/
folder) and, if this Python lacks Stickerbox's packages, STICKERBOX_PYTHON.
Skipped without them.
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import socket
import subprocess
import urllib.request
from unittest.mock import patch

import pytest

from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stickerbox.api import StickerboxClient

from .conftest import ENTRY_DATA

SUP = os.environ.get("SUPVAN_BIN")
APP = os.environ.get("STICKERBOX_APP")
PYTHON = os.environ.get("STICKERBOX_PYTHON", "python3")

pytestmark = [
    pytest.mark.usefixtures("socket_enabled"),
    pytest.mark.skipif(not (SUP and APP), reason="SUPVAN_BIN and STICKERBOX_APP not set"),
]


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def server(tmp_path):
    """(address, key) of a Stickerbox with one simulated printer."""
    ipp, info, web = free_port(), free_port(), free_port()
    state = tmp_path / "state"
    state.mkdir()
    admin = [PYTHON, str(pathlib.Path(APP).parent / "tools" / "stickerbox-admin"), "--state", str(state)]
    subprocess.run([*admin, "setup", "--login", "off"], check=True, capture_output=True)
    key = subprocess.run(
        [*admin, "key", "create", "ha test"], check=True, capture_output=True, text=True
    ).stdout.split()[-1]
    log = (tmp_path / "log").open("w")
    procs = [
        subprocess.Popen(
            [SUP], cwd=tmp_path, stdout=log, stderr=log,
            env=dict(os.environ, SUPVAN_MOCK="1", SUPVAN_PORT=str(ipp), SUPVAN_INFO_PORT=str(info),
                     SUPVAN_HOST="127.0.0.1", SUPVAN_MOCK_DELAY_MS="6000", SUPVAN_MOCK_REMAINING="100",
                     SUPVAN_MOCK_BATTERY="low", IPP_PRINTER_APP_POLL_SECS="1",
                     XDG_STATE_HOME=str(tmp_path)),
        ),
        subprocess.Popen(
            [PYTHON, "stickerbox.py"], cwd=APP, stdout=log, stderr=log,
            env=dict(os.environ, STICKERBOX_STATE=str(state), STICKERBOX_PORT=str(web),
                     STICKERBOX_SUPVAN_URL=f"http://localhost:{ipp}",
                     STICKERBOX_SUPVAN_INFO_URL=f"http://127.0.0.1:{info}/status.json"),
        ),
    ]
    yield f"http://127.0.0.1:{web}", key
    for p in procs:
        p.kill()
        p.wait()


async def test_sensors_and_queue_controls(hass, mock_bluetooth, ble_world, server) -> None:
    url, key = server

    def call(path: str, body: dict | None = None) -> dict:
        req = urllib.request.Request(
            url + path, data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.load(resp)

    async def ask(path: str, body: dict | None = None) -> dict:
        return await hass.async_add_executor_job(call, path, body)

    for _ in range(60):
        try:
            status = await ask("/api/status")
            if status["online"] and (status["details"] or {}).get("roll"):
                break
        except OSError:
            pass
        await asyncio.sleep(0.5)

    entry = MockConfigEntry(
        domain="stickerbox", data={**ENTRY_DATA, "url": url, "api_key": key}, unique_id="stickerbox", version=2
    )
    entry.add_to_hass(hass)
    client = StickerboxClient(async_get_clientsession(hass), url, key)
    with patch("custom_components.stickerbox.StickerboxClient", return_value=client):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data

    def by_key(suffix: str):
        states = [s for s in hass.states.async_all() if s.domain != "button" and s.entity_id.endswith(suffix)]
        assert len(states) == 1, (suffix, hass.states.async_entity_ids())
        return states[0]

    async def service(domain: str, name: str, entity_id: str) -> None:
        await hass.services.async_call(domain, name, {"entity_id": entity_id}, blocking=True)

    assert by_key("_online").state == "on"
    assert by_key("_problem").state == "off"
    assert by_key("_roll").state == "40 × 30 mm"
    assert by_key("_labels_left").state == "100"
    assert by_key("_battery").state == "low"
    with pytest.raises(ServiceValidationError):
        await service("button", "press", "button.stickerbox_cancel_current_print")

    async def print_one() -> str:
        return (await ask("/api/test-print", {"size": "40x30"}))["queued"]["id"]

    # Paused: prints wait. Cancel all empties the queue.
    await service("switch", "turn_on", "switch.stickerbox_pause_queue")
    assert (await ask("/api/queue"))["paused"] is True
    await print_one()
    await print_one()
    await coordinator.async_refresh()
    assert by_key("_queued_prints").state == "2" and by_key("_queued_labels").state == "2"
    await service("button", "press", "button.stickerbox_cancel_all_prints")
    assert by_key("_queued_prints").state == "0"

    # Resumed: the next one prints, and can be cancelled while it does.
    await service("switch", "turn_off", "switch.stickerbox_pause_queue")
    running = await print_one()
    for _ in range(40):
        await coordinator.async_refresh()
        if by_key("_current_print").state != "unknown":
            break
        await asyncio.sleep(0.2)
    assert by_key("_current_print").attributes["id"] == running
    await service("button", "press", "button.stickerbox_cancel_current_print")
    queue = await ask("/api/queue")
    assert queue["pending"] == [] and {i["state"] for i in queue["finished"]} == {"canceled"}, queue

    await service("button", "press", "button.stickerbox_clear_finished_prints")
    assert (await ask("/api/queue"))["finished"] == []
