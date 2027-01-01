"""The printer sensors and the queue controls."""

from __future__ import annotations

from datetime import timedelta

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.stickerbox import async_remove_config_entry_device
from custom_components.stickerbox.api import CannotConnect, InvalidAuth, StickerboxError

from .conftest import PRINT_ID, queued, t50


def value(hass: HomeAssistant, entity_id: str) -> str:
    state = hass.states.get(entity_id)
    assert state is not None, (entity_id, hass.states.async_entity_ids())
    return state.state


async def poll(hass: HomeAssistant, seconds: float = 11) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def press(hass: HomeAssistant, button: str) -> None:
    await hass.services.async_call(
        "button", "press", {"entity_id": f"button.stickerbox_{button}"}, blocking=True
    )


async def test_printer_sensors(hass, setup_stickerbox) -> None:
    assert value(hass, "binary_sensor.workshop_online") == "on"
    assert value(hass, "binary_sensor.workshop_problem") == "off"
    roll = hass.states.get("sensor.workshop_roll")
    assert roll.state == "40 × 30 mm"
    assert roll.attributes["product"] == 77 and roll.attributes["confirmed_by_hand"] is False
    left = hass.states.get("sensor.workshop_labels_left")
    assert left.state == "180" and left.attributes["unit_of_measurement"] == "labels"
    assert value(hass, "sensor.workshop_battery") == "ok"
    registry = dr.async_get(hass)
    devices = {d.name: d for d in dr.async_entries_for_config_entry(registry, setup_stickerbox.entry_id)}
    assert set(devices) == {"Stickerbox", "Workshop"}
    assert devices["Workshop"].via_device_id == devices["Stickerbox"].id
    assert devices["Workshop"].model == "Katasymbol T50M Pro"


async def test_printer_changes(hass, setup_stickerbox, api) -> None:
    api.printers = [t50(online=False, attention=["Lid open"], size=None, details=None)]
    await poll(hass)
    assert value(hass, "binary_sensor.workshop_online") == "off"
    problem = hass.states.get("binary_sensor.workshop_problem")
    assert problem.state == "on" and problem.attributes["reasons"] == ["Lid open"]
    for sensor in ("roll", "labels_left", "battery"):
        assert value(hass, f"sensor.workshop_{sensor}") == "unknown"
    # Stickerbox's printer service is down: no printers listed.
    api.printers = []
    await poll(hass, 30)
    assert value(hass, "binary_sensor.workshop_online") == "off"
    assert value(hass, "sensor.workshop_labels_left") == "unavailable"


async def test_online_is_unknown_when_nobody_looked(hass, setup_stickerbox, api) -> None:
    """Through Home Assistant's Bluetooth, Stickerbox checks only around prints."""
    online, now = "binary_sensor.workshop_online", int(dt_util.utcnow().timestamp())

    def seen(ago: int, **extra) -> None:
        api.printers = [t50(details={"updated": now - ago, "remaining": 9}, **extra)]

    for n, (ago, extra, expected) in enumerate((
        (30, {}, "on"),
        (600, {}, "unknown"),
        (600, {"state": "processing"}, "on"),     # a long run
        (600, {"online": False}, "off"),
    )):
        seen(ago, **extra)
        await poll(hass, 11 * (n + 1))
        assert value(hass, online) == expected, (ago, extra)
    checked = dt_util.parse_datetime(value(hass, "sensor.workshop_last_checked"))
    assert checked.timestamp() == now - 600
    assert value(hass, "sensor.workshop_labels_left") == "9", "the last known value stays"


async def test_odd_values_are_ignored(hass, setup_stickerbox, api) -> None:
    api.printers = [
        t50(attention="x", size=5, details={"remaining": "many", "battery": "full", "updated": "x", "roll": []}),
        "nonsense", {"name": None}, {"label": "nameless"},
    ]
    await poll(hass)
    assert value(hass, "sensor.workshop_labels_left") == "unknown"
    assert value(hass, "sensor.workshop_battery") == "unknown"
    assert value(hass, "binary_sensor.workshop_problem") == "off"


async def test_a_printer_found_later(hass, setup_stickerbox, api) -> None:
    api.printers = [t50(), t50(name="t50_2", label="Office")]
    await poll(hass)
    assert value(hass, "binary_sensor.office_online") == "on"
    # Only a printer that is gone can be deleted.
    office = next(
        d for d in dr.async_entries_for_config_entry(dr.async_get(hass), setup_stickerbox.entry_id)
        if d.name == "Office"
    )
    assert not await async_remove_config_entry_device(hass, setup_stickerbox, office)
    api.printers = [t50()]
    await poll(hass, 30)
    assert await async_remove_config_entry_device(hass, setup_stickerbox, office)


async def test_queue_sensors(hass, setup_stickerbox, api) -> None:
    assert value(hass, "sensor.stickerbox_queued_prints") == "0"
    assert value(hass, "sensor.stickerbox_current_print") == "unknown"
    api.pending = [
        queued("1" * 32, "Held up", "waiting"),
        queued(PRINT_ID, "Jam jars " * 50, "printing", on=["Workshop"], message="Printing"),
        queued("2" * 32, "Later"),
    ]
    await poll(hass)
    assert value(hass, "sensor.stickerbox_queued_prints") == "3"
    assert value(hass, "sensor.stickerbox_queued_labels") == "15"
    current = hass.states.get("sensor.stickerbox_current_print")
    assert current.state.startswith("Jam jars") and len(current.state) == 255
    assert current.attributes["id"] == PRINT_ID and current.attributes["printers"] == ["Workshop"]
    # With prints in the queue it looks again after 3 seconds.
    api.pending = []
    await poll(hass, 4)
    assert value(hass, "sensor.stickerbox_queued_prints") == "0"


async def test_pause_switch(hass, setup_stickerbox, api) -> None:
    switch = "switch.stickerbox_pause_queue"
    assert value(hass, switch) == "off"
    for service, state in (("turn_on", "on"), ("turn_off", "off")):
        await hass.services.async_call("switch", service, {"entity_id": switch}, blocking=True)
        assert value(hass, switch) == state
        assert api.paused is (state == "on")
    api.set_queue_paused.side_effect = StickerboxError("disk full")
    with pytest.raises(HomeAssistantError, match="disk full"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": switch}, blocking=True)
    assert value(hass, switch) == "off"


async def test_cancel_current(hass, setup_stickerbox, api) -> None:
    api.pending = [queued("2" * 32, "Later")]
    with pytest.raises(ServiceValidationError):
        await press(hass, "cancel_current_print")
    api.cancel_print.assert_not_called()
    # The print started after the last poll: still the right one.
    api.pending = [queued("2" * 32, "Later"), queued(PRINT_ID, "Now", "printing")]
    await press(hass, "cancel_current_print")
    api.cancel_print.assert_awaited_once_with(PRINT_ID)
    assert value(hass, "sensor.stickerbox_queued_prints") == "1"


async def test_cancel_all(hass, setup_stickerbox, api) -> None:
    ids = [c * 32 for c in "123"]
    api.pending = [queued(i, i[0], "printing" if i == ids[0] else "queued") for i in ids]
    cancel = api.cancel_print.side_effect

    async def refuse_second(print_id):
        if print_id == ids[1]:
            raise StickerboxError("try again")
        await cancel(print_id)

    api.cancel_print.side_effect = refuse_second
    with pytest.raises(HomeAssistantError, match="try again"):
        await press(hass, "cancel_all_prints")
    assert [c.args[0] for c in api.cancel_print.await_args_list] == ids[::-1], "the running one last"
    assert value(hass, "sensor.stickerbox_queued_prints") == "1"


async def test_clear_finished(hass, setup_stickerbox, api) -> None:
    await press(hass, "clear_finished_prints")
    api.clear_finished.assert_awaited_once_with()


async def test_stickerbox_away(hass, setup_stickerbox, api) -> None:
    """The entry stays loaded (the bridge needs it), and recovers."""
    status = api.status.side_effect
    api.status.side_effect = CannotConnect("down")
    assert await hass.config_entries.async_reload(setup_stickerbox.entry_id)
    await hass.async_block_till_done()
    assert setup_stickerbox.state is ConfigEntryState.LOADED
    assert value(hass, "switch.stickerbox_pause_queue") == "unavailable"
    api.status.side_effect = status
    await poll(hass)
    assert value(hass, "switch.stickerbox_pause_queue") == "off"
    assert value(hass, "binary_sensor.workshop_online") == "on"


async def test_refused_key_asks_for_a_new_one_and_stops_polling(hass, setup_stickerbox, api) -> None:
    api.status.side_effect = InvalidAuth()
    await poll(hass)
    flows = [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]
    assert len(flows) == 1
    assert setup_stickerbox.state is ConfigEntryState.LOADED
    calls = api.status.await_count
    for seconds in (30, 60, 90):
        await poll(hass, seconds)
    assert api.status.await_count == calls, "or Stickerbox would block this address"
