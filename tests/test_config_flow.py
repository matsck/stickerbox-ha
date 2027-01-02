"""Setting up Stickerbox, handing over the bridge key, and the options."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.stickerbox.api import CannotConnect, InvalidAuth, NotStickerbox, StickerboxError

from .conftest import BRIDGE_KEY, ENTRY_DATA

CLIENT = "custom_components.stickerbox.config_flow.StickerboxClient"


@pytest.fixture
def stickerbox():
    """A fake Stickerbox API (status, bridge status, set/remove bridge)."""
    api = AsyncMock()
    api.status.return_value = {"online": True, "queue": {}}
    api.bridge_status.return_value = {"available": True, "configured": True, "url": "http://10.0.0.2:8123",
                                      "transport": "both", "source": "settings"}
    api.set_bridge.return_value = {"ok": True, "restart": True}
    api.remove_bridge.return_value = {"ok": True, "restart": True}
    with patch(CLIENT, return_value=api) as cls:
        api.cls = cls
        yield api


async def start(hass):
    return await hass.config_entries.flow.async_init("stickerbox", context={"source": config_entries.SOURCE_USER})


async def test_setup_without_handing_over(hass: HomeAssistant, mock_bluetooth, ble_world, stickerbox) -> None:
    result = await start(hass)
    assert result["step_id"] == "user"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "labelprinterservice.local/", "api_key": "sb_abcdefghijkl"}
    )
    assert result["step_id"] == "bridge"
    assert stickerbox.cls.call_args.args[1:] == ("http://labelprinterservice.local", "sb_abcdefghijkl")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"hand_over": False, "ha_url": "http://ha:8123", "transport": "ha"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    data = result["data"]
    assert data["url"] == "http://labelprinterservice.local" and data["handed_over"] is False
    assert data["bridge_key"].startswith("sbb_") and len(data["bridge_key"]) >= 40
    stickerbox.set_bridge.assert_not_called()


async def test_setup_handing_over(hass, mock_bluetooth, ble_world, stickerbox) -> None:
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "http://10.0.0.9", "api_key": "sb_abcdefghijkl"}
    )
    # https for Home Assistant is refused before anything is sent.
    bad = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"hand_over": True, "ha_url": "https://ha.example", "transport": "ha"}
    )
    assert bad["errors"] == {"ha_url": "ha_url_http"}
    stickerbox.set_bridge.assert_not_called()
    result = await hass.config_entries.flow.async_configure(
        bad["flow_id"], {"hand_over": True, "ha_url": "http://homeassistant.local:8123/", "transport": "ha"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    url, key, transport = stickerbox.set_bridge.call_args.args
    assert url == "http://homeassistant.local:8123" and transport == "ha"
    assert key == result["data"]["bridge_key"]
    assert result["data"]["handed_over"] is True


async def test_hand_over_refused_by_stickerbox(hass, mock_bluetooth, ble_world, stickerbox) -> None:
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "http://10.0.0.9", "api_key": "sb_abcdefghijkl"}
    )
    stickerbox.set_bridge.side_effect = StickerboxError("Run install.sh once more")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"hand_over": True, "ha_url": "http://ha:8123", "transport": "both"}
    )
    assert result["errors"] == {"base": "hand_over_failed"}
    assert "install.sh" in result["description_placeholders"]["error"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [(CannotConnect("x"), "cannot_connect"), (InvalidAuth(), "invalid_auth"), (NotStickerbox("x"), "not_stickerbox")],
)
async def test_stickerbox_errors(hass, mock_bluetooth, ble_world, stickerbox, error, expected) -> None:
    stickerbox.status.side_effect = error
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"url": "http://10.0.0.9", "api_key": "sb_abcdefghijkl"}
    )
    assert result["errors"] == {"base": expected}


async def test_bad_address_and_key(hass, mock_bluetooth, ble_world, stickerbox) -> None:
    result = await start(hass)
    for url, key, errors in (
        ("http://a b", "sb_abcdefghijkl", {"url": "invalid_url"}),
        ("ftp:/x", "sb_abcdefghijkl", {"url": "invalid_url"}),
        ("http://-host", "sb_abcdefghijkl", {"url": "invalid_url"}),
        ("http://host:99999999", "sb_abcdefghijkl", {"url": "invalid_url"}),
        ("http://10.0.0.9", "short", {"api_key": "invalid_auth"}),
        ("http://10.0.0.9", "sb key with spaces", {"api_key": "invalid_auth"}),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"url": url, "api_key": key})
        assert result["errors"] == errors, (url, key)
    stickerbox.status.assert_not_called()


async def test_only_one_entry(hass, setup_stickerbox, stickerbox) -> None:
    result = await start(hass)
    assert result["type"] is FlowResultType.ABORT


async def test_old_entries_get_a_key_and_ask_for_stickerbox(hass, mock_bluetooth, ble_world, stickerbox) -> None:
    entry = MockConfigEntry(domain="stickerbox", data={}, unique_id="stickerbox", version=1)
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.version == 2 and entry.data["bridge_key"].startswith("sbb_")
    flows = [f for f in hass.config_entries.flow.async_progress() if f["context"]["source"] == "reauth"]
    assert len(flows) == 1 and flows[0]["handler"] == "stickerbox"
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"url": "http://10.0.0.9", "api_key": "sb_abcdefghijkl"}
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert entry.data["url"] == "http://10.0.0.9"
    assert entry.state is config_entries.ConfigEntryState.LOADED


async def test_options_show_key(hass, setup_stickerbox, stickerbox) -> None:
    result = await hass.config_entries.options.async_init(setup_stickerbox.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "show_key"})
    assert result["description_placeholders"]["key"] == BRIDGE_KEY


async def test_options_new_key_is_sent_to_stickerbox(hass, setup_stickerbox, stickerbox) -> None:
    hass.config_entries.async_update_entry(setup_stickerbox, data={**ENTRY_DATA, "handed_over": True})
    result = await hass.config_entries.options.async_init(setup_stickerbox.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "new_key"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    new = setup_stickerbox.data["bridge_key"]
    assert new != BRIDGE_KEY and new.startswith("sbb_")
    assert stickerbox.set_bridge.call_args.args == ("http://10.0.0.2:8123", new, "both"), "same place, new key"


async def test_options_new_key_not_changed_if_stickerbox_refuses(hass, setup_stickerbox, stickerbox) -> None:
    hass.config_entries.async_update_entry(setup_stickerbox, data={**ENTRY_DATA, "handed_over": True})
    stickerbox.set_bridge.side_effect = CannotConnect("down")
    result = await hass.config_entries.options.async_init(setup_stickerbox.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "new_key"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["errors"] == {"base": "hand_over_failed"}
    assert setup_stickerbox.data["bridge_key"] == BRIDGE_KEY, "Stickerbox keeps working with the old key"


async def test_options_turn_off(hass, setup_stickerbox, stickerbox) -> None:
    hass.config_entries.async_update_entry(setup_stickerbox, data={**ENTRY_DATA, "handed_over": True})
    result = await hass.config_entries.options.async_init(setup_stickerbox.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "turn_off"})
    result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    stickerbox.remove_bridge.assert_awaited_once()
    assert setup_stickerbox.data["handed_over"] is False
    assert setup_stickerbox.data["bridge_key"] != BRIDGE_KEY, "copies of the old key stop working"


async def test_options_hand_over_later(hass, setup_stickerbox, stickerbox) -> None:
    result = await hass.config_entries.options.async_init(setup_stickerbox.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "hand_over"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"hand_over": True, "ha_url": "http://ha:8123", "transport": "ha"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert stickerbox.set_bridge.call_args.args == ("http://ha:8123", BRIDGE_KEY, "ha")
    assert setup_stickerbox.data["handed_over"] is True


REMOVE_CLIENT = "custom_components.stickerbox.StickerboxClient"


@pytest.mark.parametrize(
    ("handed_over", "bridge", "removed"),
    [
        (True, {}, True),
        (False, {}, False),
        (True, {"configured": False}, False),
        (True, {"source": "env"}, False),
        (True, {"set_by": "settings"}, False),
    ],
)
async def test_deleting_the_integration_tells_stickerbox(
    hass, setup_stickerbox, stickerbox, handed_over, bridge, removed
) -> None:
    hass.config_entries.async_update_entry(setup_stickerbox, data={**setup_stickerbox.data, "handed_over": handed_over})
    stickerbox.bridge_status.return_value = {
        **stickerbox.bridge_status.return_value, "set_by": "integration", **bridge
    }
    with patch(REMOVE_CLIENT, return_value=stickerbox):
        await hass.config_entries.async_remove(setup_stickerbox.entry_id)
        await hass.async_block_till_done()
    assert stickerbox.remove_bridge.await_count == (1 if removed else 0)
    assert not hass.config_entries.async_entries("stickerbox")


async def test_deleting_works_while_stickerbox_is_away(hass, setup_stickerbox, stickerbox, caplog) -> None:
    hass.config_entries.async_update_entry(setup_stickerbox, data={**setup_stickerbox.data, "handed_over": True})
    stickerbox.bridge_status.side_effect = CannotConnect("no route")
    with patch(REMOVE_CLIENT, return_value=stickerbox):
        await hass.config_entries.async_remove(setup_stickerbox.entry_id)
        await hass.async_block_till_done()
    assert not hass.config_entries.async_entries("stickerbox")
    assert "Couldn't tell Stickerbox" in caplog.text
