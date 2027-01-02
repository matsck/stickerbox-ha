"""supvan-cups through the real integration in a test Home Assistant.

The Rust side (supvan-cli, supvan-printer-app) connects to Home Assistant's
websocket API on a real local port and reaches the fake printer through the
bridge, exactly as on a real system with an ESPHome proxy in between.

Needs the binaries: SUPVAN_CLI (supvan-cli) and SUPVAN_BIN
(supvan-printer-app), both built with the `ha` feature; the printer service
test also needs STICKERBOX_APP (Stickerbox's app/ folder, for its IPP client
and raster encoder). Tests whose binaries aren't given are skipped.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
import urllib.request

import pytest

from homeassistant.core import HomeAssistant

from .conftest import ADDRESS, BRIDGE_KEY, FakePrinter

# A real local port for the Rust programs (Home Assistant's test plugin
# blocks sockets unless a test asks for them).
pytestmark = pytest.mark.usefixtures("socket_enabled")

CLI = os.environ.get("SUPVAN_CLI")
SUP = os.environ.get("SUPVAN_BIN")
APP = os.environ.get("STICKERBOX_APP")


async def ha_url(hass: HomeAssistant, aiohttp_client) -> str:
    client = await aiohttp_client(hass.http.app)
    return f"http://127.0.0.1:{client.server.port}"


async def run(*args: str, env: dict[str, str], timeout: float = 60) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *args, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    return proc.returncode, out.decode(errors="replace")


@pytest.mark.skipif(not CLI, reason="SUPVAN_CLI not set")
async def test_cli_probes_and_prints_through_home_assistant(
    hass, setup_stickerbox, aiohttp_client, hass_access_token, printer: FakePrinter
) -> None:
    env = dict(os.environ, SUPVAN_HA_URL=await ha_url(hass, aiohttp_client),
               SUPVAN_HA_TOKEN=hass_access_token, RUST_LOG="info")
    code, out = await run(CLI, "probe", f"ha://{ADDRESS}", env=env)
    assert code == 0, out
    assert "linked to A4:93:40:8B:97:E1 through Home Assistant" in out, out

    code, out = await run(CLI, "test-print", f"ha://{ADDRESS}", env=env)
    assert code == 0, out
    assert printer.labels >= 1, out
    data = printer.data_writes()
    assert data and len(data[0]) == 128 and data[0][6:8] == b"\xaa\xbb", "compressed print data went through"
    await hass.async_block_till_done()
    assert printer.disconnect_calls >= 2, "each run let go of the printer"


@pytest.mark.skipif(not CLI, reason="SUPVAN_CLI not set")
async def test_cli_with_the_bridge_key(hass, setup_stickerbox, aiohttp_client, printer: FakePrinter) -> None:
    env = dict(os.environ, SUPVAN_HA_URL=await ha_url(hass, aiohttp_client), SUPVAN_HA_TOKEN=BRIDGE_KEY, RUST_LOG="info")
    code, out = await run(CLI, "probe", f"ha://{ADDRESS}", env=env)
    assert code == 0, out
    assert "linked to A4:93:40:8B:97:E1 through Home Assistant" in out, out
    env["SUPVAN_HA_TOKEN"] = BRIDGE_KEY[:-1] + "x"
    code, out = await run(CLI, "probe", f"ha://{ADDRESS}", env=env)
    assert code != 0 and "refused the bridge key" in out, out


@pytest.mark.skipif(not CLI, reason="SUPVAN_CLI not set")
async def test_cli_wrong_token(hass, setup_stickerbox, aiohttp_client) -> None:
    env = dict(os.environ, SUPVAN_HA_URL=await ha_url(hass, aiohttp_client), SUPVAN_HA_TOKEN="nope")
    code, out = await run(CLI, "probe", f"ha://{ADDRESS}", env=env)
    assert code != 0 and "refused the access token" in out, out


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 - local test server
        return resp.read()


async def _until(check, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = await asyncio.get_running_loop().run_in_executor(None, check)
        except OSError:
            result = None
        if result:
            return result
        await asyncio.sleep(0.25)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.mark.skipif(not (SUP and APP), reason="SUPVAN_BIN or STICKERBOX_APP not set")
async def test_printer_service_prints_and_lets_go(
    hass, setup_stickerbox, aiohttp_client, hass_access_token, printer: FakePrinter, ble_world
) -> None:
    sys.path.insert(0, APP)
    import ipp  # noqa: PLC0415 - Stickerbox's own modules
    import raster  # noqa: PLC0415

    state = tempfile.mkdtemp(prefix="sb-ha-e2e-")
    log_path = os.path.join(state, "supvan.log")
    env = dict(
        os.environ,
        SUPVAN_TRANSPORT="ha",
        SUPVAN_HA_URL=await ha_url(hass, aiohttp_client),
        SUPVAN_HA_TOKEN=BRIDGE_KEY,
        SUPVAN_HA_IDLE="2",
        SUPVAN_HA_SETTLE="1",
        SUPVAN_HOST="127.0.0.1",
        SUPVAN_PORT="18731",
        SUPVAN_INFO_PORT="18732",
        XDG_STATE_HOME=state,
        IPP_PRINTER_APP_POLL_SECS="1",
        IPP_PRINTER_APP_RETRY_MS="300",
        RUST_LOG="info",
    )
    log = open(log_path, "w")
    proc = await asyncio.create_subprocess_exec(SUP, cwd=state, env=env, stdout=log, stderr=log)
    try:
        page = await _until(
            lambda: re.search(rb"/ipp/print/([a-z0-9_]+)", _get("http://127.0.0.1:18731/")),
            30,
            "the printer to be registered",
        )
        uri = f"ipp://127.0.0.1:18731/ipp/print/{page.group(1).decode()}"

        def status() -> dict:
            printers = json.loads(_get("http://127.0.0.1:18732/status.json"))["printers"]
            return next(iter(printers.values()), {})

        # A first check at start, then the link is let go after 2 s idle.
        await _until(lambda: status().get("online"), 30, "the first check")
        await _until(lambda: printer.disconnect_calls >= 1, 20, "the idle link to be released")
        await _until(lambda: status().get("parked"), 10, "the details to show as last known")

        # The 1-second status polls leave the printer alone meanwhile.
        connects = ble_world.connects
        await asyncio.sleep(4)
        assert ble_world.connects == connects, "no reconnect for status checks"

        # A print links again, prints, and the link goes after 2 s idle.
        doc = raster.pwg_document([raster.test_pattern("40x30", 0)])
        job = await asyncio.get_running_loop().run_in_executor(None, ipp.print_job, uri, doc, "e2e")
        await _until(
            lambda: ipp.get_job(uri, job).get("state") in ("completed", "aborted", "canceled"),
            60,
            "the job to finish",
        )
        assert ipp.get_job(uri, job).get("state") == "completed", open(log_path).read()[-3000:]
        assert printer.labels == 1
        assert ble_world.connects == connects + 1
        await _until(lambda: printer.disconnect_calls >= 2, 20, "the link to be released again")

        # A label the printer gives up on (not fed, not counted, flag drops
        # anyway) is printed again, not reported as printed.
        printer.drop_next = 1
        job = await asyncio.get_running_loop().run_in_executor(None, ipp.print_job, uri, doc, "dropped")
        await _until(
            lambda: ipp.get_job(uri, job).get("state") in ("completed", "aborted", "canceled"),
            60,
            "the dropped job to finish",
        )
        text = open(log_path).read()
        assert ipp.get_job(uri, job).get("state") == "completed", text[-3000:]
        assert printer.labels == 2, "the dropped label came out on the second try"
        assert printer.buf_fulls == 3
        assert "counter shows 0 of 1" in text
        assert "letting the new link settle for 1s" in text

        # Dropped twice in a row: not reported printed, not retried forever.
        printer.drop_next = 2
        before = printer.buf_fulls
        job = await asyncio.get_running_loop().run_in_executor(None, ipp.print_job, uri, doc, "stuck")
        await _until(
            lambda: ipp.get_job(uri, job).get("state") in ("completed", "aborted", "canceled"),
            60,
            "the stuck job to end",
        )
        ended = ipp.get_job(uri, job)
        assert ended.get("state") == "aborted"
        assert ended.get("message", "").startswith("the printer didn't confirm 1 of 1 label(s), twice in a row"), ended
        assert printer.buf_fulls == before + 2, "tried twice, then stopped"
        assert printer.labels == 2
        text = open(log_path).read()
        assert "twice in a row: check the printer" in text, text[-3000:]
        assert "closed: " in text, "the link summary is logged"
    finally:
        proc.terminate()
        await proc.wait()
        log.close()
        print(open(log_path).read()[-40000:])


@pytest.mark.skipif(not (SUP and APP), reason="SUPVAN_BIN or STICKERBOX_APP not set")
async def test_printer_off_at_start_prints_once_it_is_on(
    hass, setup_stickerbox, aiohttp_client, hass_access_token, printer: FakePrinter, ble_world
) -> None:
    """Registered earlier, off when the service starts, switched on later."""
    sys.path.insert(0, APP)
    import ipp  # noqa: PLC0415
    import raster  # noqa: PLC0415

    state = tempfile.mkdtemp(prefix="sb-ha-e2e-off-")
    log_path = os.path.join(state, "supvan.log")
    env = dict(
        os.environ,
        SUPVAN_TRANSPORT="ha",
        SUPVAN_HA_URL=await ha_url(hass, aiohttp_client),
        SUPVAN_HA_TOKEN=BRIDGE_KEY,
        SUPVAN_HA_IDLE="2",
        SUPVAN_HA_SETTLE="0",
        SUPVAN_HOST="127.0.0.1",
        SUPVAN_PORT="18741",
        SUPVAN_INFO_PORT="18742",
        XDG_STATE_HOME=state,
        IPP_PRINTER_APP_POLL_SECS="1",
        IPP_PRINTER_APP_RETRY_MS="300",
        RUST_LOG="info",
    )
    log = open(log_path, "w")

    async def start():
        return await asyncio.create_subprocess_exec(SUP, cwd=state, env=env, stdout=log, stderr=log)

    def registered():
        return re.search(rb"/ipp/print/([a-z0-9_]+)", _get("http://127.0.0.1:18741/"))

    proc = await start()
    try:
        # First run: the printer is on and gets registered.
        page = await _until(registered, 30, "the printer to be registered")
        uri = f"ipp://127.0.0.1:18741/ipp/print/{page.group(1).decode()}"
        proc.terminate()
        await proc.wait()

        # Second run: the printer is off, Home Assistant doesn't list it.
        everything = list(ble_world.seen)
        ble_world.seen[:] = [s for s in everything if s.address.upper() != ADDRESS]
        ble_world.reachable.discard(ADDRESS)
        proc = await start()
        await _until(registered, 30, "the registration to come back from the state file")
        await asyncio.sleep(2)

        # Switched on: a print finds it through Home Assistant again.
        ble_world.seen[:] = everything
        ble_world.reachable.add(ADDRESS)
        doc = raster.pwg_document([raster.test_pattern("40x30", 0)])
        job = await asyncio.get_running_loop().run_in_executor(None, ipp.print_job, uri, doc, "after power-on")
        await _until(
            lambda: ipp.get_job(uri, job).get("state") in ("completed", "aborted", "canceled"),
            90,
            "the job to finish",
        )
        assert ipp.get_job(uri, job).get("state") == "completed", open(log_path).read()[-3000:]
        assert printer.labels == 1
        assert "is back, through Home Assistant" in open(log_path).read()
    finally:
        proc.terminate()
        await proc.wait()
        log.close()
        print(open(log_path).read()[-40000:])


@pytest.mark.skipif(not (SUP and APP), reason="SUPVAN_BIN or STICKERBOX_APP not set")
async def test_printer_first_switched_on_after_the_start(
    hass, setup_stickerbox, aiohttp_client, printer: FakePrinter, ble_world
) -> None:
    """As in the Home Assistant app: the service starts without a bridge, the
    integration hands it over while the printer is off, then the printer is
    switched on, off and on again. Nothing is restarted."""
    sys.path.insert(0, APP)
    import ipp  # noqa: PLC0415
    import raster  # noqa: PLC0415

    state = tempfile.mkdtemp(prefix="sb-ha-e2e-new-")
    log_path = os.path.join(state, "supvan.log")
    secret = "s" * 48
    with open(os.path.join(state, "secret"), "w") as f:
        f.write(secret)
    env = {k: v for k, v in os.environ.items() if k != "SUPVAN_HA_URL"} | dict(
        SUPVAN_TRANSPORT="ha",
        SUPVAN_CONFIG_KEY_FILE=os.path.join(state, "secret"),
        SUPVAN_HA_IDLE="2",
        SUPVAN_HA_SETTLE="0",
        SUPVAN_HOST="127.0.0.1",
        SUPVAN_PORT="18751",
        SUPVAN_INFO_PORT="18752",
        XDG_STATE_HOME=state,
        IPP_PRINTER_APP_POLL_SECS="1",
        IPP_PRINTER_APP_RETRY_MS="300",
        RUST_LOG="info",
    )
    url = await ha_url(hass, aiohttp_client)
    everything = list(ble_world.seen)

    def power(on: bool) -> None:
        if on:
            ble_world.seen[:] = everything
            ble_world.reachable.add(ADDRESS)
        else:
            ble_world.seen[:] = [s for s in everything if s.address.upper() != ADDRESS]
            ble_world.reachable.discard(ADDRESS)
            if not printer.disconnected:
                printer.drop()

    def registered():
        names = re.findall(rb"/ipp/print/([a-z0-9_]+)", _get("http://127.0.0.1:18751/"))
        return next((n.decode() for n in names if b"2603097351" in n), None)

    def hand_over():
        req = urllib.request.Request(
            "http://127.0.0.1:18752/ha-bridge", method="PUT",
            data=json.dumps({"url": url, "key": BRIDGE_KEY, "transport": "ha", "set_by": "integration"}).encode(),
            headers={"Authorization": f"Bearer {secret}", "Content-Type": "application/json"},
        )
        urllib.request.urlopen(req, timeout=5).read()

    async def prints(name: str) -> None:
        loop = asyncio.get_running_loop()
        job = await loop.run_in_executor(None, ipp.print_job, uri, doc, name)
        await _until(lambda: ipp.get_job(uri, job).get("state") == "completed", 60, f"{name} to print")

    def offline() -> bool:
        attrs = ipp.get_printer_attributes(uri, ["printer-state-reasons"])
        return "offline-report" in attrs["printer-state-reasons"]

    log = open(log_path, "w")
    printer.disconnected = True
    power(False)
    proc = await asyncio.create_subprocess_exec(SUP, cwd=state, env=env, stdout=log, stderr=log)
    try:
        loop = asyncio.get_running_loop()
        await _until(lambda: _get("http://127.0.0.1:18751/"), 20, "the service to start")
        await loop.run_in_executor(None, hand_over)
        await asyncio.sleep(1)
        assert not registered()
        power(True)
        name = await _until(registered, 25, "the printer to be added")
        uri = f"ipp://127.0.0.1:18751/ipp/print/{name}"
        doc = raster.pwg_document([raster.test_pattern("40x30", 0)])
        await prints("first")

        # Off, a print waits for it, on again: it comes out by itself.
        power(False)
        job = await loop.run_in_executor(None, ipp.print_job, uri, doc, "while off")
        await _until(offline, 20, "the print to be held")
        power(True)
        await _until(lambda: ipp.get_job(uri, job).get("state") == "completed", 60, "the held print")
        assert not offline()
        assert printer.labels == 2
        # Off and on without a print in between.
        power(False)
        await asyncio.sleep(3)
        power(True)
        await prints("after another break")

        # A print cancelled while the printer is off must not leave it "off".
        power(False)
        job = await loop.run_in_executor(None, ipp.print_job, uri, doc, "cancelled")
        await _until(offline, 20, "the print to be held")
        await loop.run_in_executor(None, ipp.cancel_job, uri, job)
        power(True)
        await _until(lambda: not offline(), 60, "the printer to be back after a cancel")
        assert printer.labels == 3

        # Switched off while nothing prints: shown as off, and back again.
        await asyncio.sleep(3)
        connects = ble_world.connects
        power(False)
        await _until(offline, 20, "the printer to be shown as off")
        assert ble_world.connects == connects, "found out without connecting"
        power(True)
        await _until(lambda: not offline(), 20, "the printer to be shown as on")
        assert proc.returncode is None, "never restarted"

        # The registration is kept under the same name.
        proc.terminate()
        await proc.wait()
        proc = await asyncio.create_subprocess_exec(SUP, cwd=state, env=env, stdout=log, stderr=log)
        assert await _until(registered, 20, "the registration to come back") == name
        assert len(set(re.findall(rb"/ipp/print/([a-z0-9_]+2603097351)", _get("http://127.0.0.1:18751/")))) == 1
    finally:
        proc.terminate()
        await proc.wait()
        log.close()
        print(open(log_path).read()[-40000:])
