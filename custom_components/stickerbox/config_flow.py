"""Config flow for Stickerbox."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.hassio import is_hassio
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.helpers.service_info.hassio import HassioServiceInfo

from .api import CannotConnect, InvalidAuth, NotStickerbox, StickerboxClient, StickerboxError
from .const import CONF_API_KEY, CONF_BRIDGE_KEY, CONF_HANDED_OVER, CONF_URL, DOMAIN

_LOGGER = logging.getLogger(__name__)

CONF_HAND_OVER = "hand_over"
CONF_HA_URL = "ha_url"
CONF_TRANSPORT = "transport"

_URL = re.compile(
    r"^https?://(?:[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?"
    r"(?:/[A-Za-z0-9._~/-]*)?$"
)
_KEY = re.compile(r"^[A-Za-z0-9_-]{10,200}$")

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
TRANSPORT = SelectSelector(
    SelectSelectorConfig(options=["ha", "both"], translation_key="transport", mode=SelectSelectorMode.LIST)
)


def normalize_url(url: str) -> str | None:
    url = url.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    return url if _URL.match(url) and len(url) <= 200 else None


def _internal_url(hass: HomeAssistant) -> str:
    try:
        return get_url(hass, allow_external=False, allow_cloud=False, prefer_external=False)
    except NoURLAvailableError:
        return "http://homeassistant.local:8123"


def _url_from_app(hass: HomeAssistant) -> str | None:
    """Home Assistant's address as its own apps reach it (the Supervisor's
    DNS knows the name "homeassistant"). None if it only answers https,
    which the printer service can't use yet."""
    api = hass.config.api
    if api is None or api.use_ssl:
        return None
    return f"http://homeassistant:{api.port}"


def _app_data(config: Mapping[str, Any]) -> dict[str, str] | None:
    """Address and key out of what the Stickerbox app announced."""
    url = normalize_url(f"http://{config.get('host')}:{config.get('port')}")
    key = config.get("api_key")
    if url is None or not isinstance(key, str) or not _KEY.match(key):
        return None
    return {CONF_URL: url, CONF_API_KEY: key}


async def _find_app(hass: HomeAssistant) -> dict[str, str] | None:
    """Address and key of the Stickerbox app running on this Home Assistant,
    from the message it leaves with the Supervisor on each start. The
    Supervisor lists only the messages of apps that are running."""
    if not is_hassio(hass):
        return None
    from aiohasupervisor import SupervisorError

    from homeassistant.components.hassio import get_supervisor_client

    try:
        messages = await get_supervisor_client(hass).discovery.list()
    except SupervisorError as err:
        _LOGGER.warning("Couldn't ask the Supervisor for the Stickerbox app: %s", err)
        return None
    return next((d for m in messages if m.service == DOMAIN and (d := _app_data(m.config))), None)


async def _connect_app(
    hass: HomeAssistant, app: Mapping[str, str]
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    """Check the app and hand it a new bridge key, its only way to a printer.
    Returns (entry data, errors, placeholders)."""
    from . import new_bridge_key

    ha_url = _url_from_app(hass)
    if ha_url is None:
        return {}, {"base": "ha_needs_http"}, {}
    if err := await _check_stickerbox(hass, app[CONF_URL], app[CONF_API_KEY]):
        return {}, {"base": "app_" + err}, {}
    data = {**app, CONF_BRIDGE_KEY: new_bridge_key(), CONF_HANDED_OVER: True}
    errors, extra = await _hand_over(hass, data, {CONF_HA_URL: ha_url, CONF_TRANSPORT: "ha"})
    return data, errors, extra


async def _leave_server(hass: HomeAssistant, old: Mapping[str, Any]) -> None:
    """Have the Stickerbox server used until now forget its bridge key, which
    no longer works. It may be switched off already; that's fine."""
    client = StickerboxClient(async_get_clientsession(hass), old[CONF_URL], old[CONF_API_KEY])
    try:
        async with asyncio.timeout(5):
            st = await client.bridge_status()
            if st.get("configured") and st.get("source") != "env" and st.get("set_by") != "settings":
                await client.remove_bridge()
    except (StickerboxError, TimeoutError) as err:
        _LOGGER.info("The Stickerbox server at %s wasn't told to stop using the bridge: %r", old[CONF_URL], err)


async def _check_stickerbox(hass: HomeAssistant, url: str, key: str) -> str | None:
    """None if Stickerbox answers with that key, else an error id."""
    client = StickerboxClient(async_get_clientsession(hass), url, key)
    try:
        await client.status()
    except InvalidAuth:
        return "invalid_auth"
    except CannotConnect:
        return "cannot_connect"
    except (NotStickerbox, StickerboxError):
        return "not_stickerbox"
    return None


def _stickerbox_schema(defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_URL, default=defaults.get(CONF_URL, "")): str,
            vol.Required(CONF_API_KEY): PASSWORD,
        }
    )


def _bridge_schema(hass: HomeAssistant, defaults: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HAND_OVER, default=False): bool,
            vol.Required(CONF_HA_URL, default=defaults.get(CONF_HA_URL) or _internal_url(hass)): str,
            vol.Required(CONF_TRANSPORT, default=defaults.get(CONF_TRANSPORT, "ha")): TRANSPORT,
        }
    )


async def _hand_over(
    hass: HomeAssistant, data: Mapping[str, Any], user_input: Mapping[str, Any]
) -> tuple[dict[str, str], dict[str, str]]:
    """Send the bridge key to Stickerbox. Returns (errors, placeholders)."""
    ha_url = user_input[CONF_HA_URL].strip().rstrip("/")
    if not ha_url.startswith("http://") or not _URL.match(ha_url):
        return {CONF_HA_URL: "ha_url_http"}, {}
    client = StickerboxClient(async_get_clientsession(hass), data[CONF_URL], data[CONF_API_KEY])
    try:
        await client.set_bridge(ha_url, data[CONF_BRIDGE_KEY], user_input[CONF_TRANSPORT])
    except InvalidAuth:
        return {"base": "invalid_auth"}, {}
    except CannotConnect:
        return {"base": "cannot_connect"}, {}
    except StickerboxError as err:
        return {"base": "hand_over_failed"}, {"error": str(err)}
    return {}, {}


class StickerboxConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up Stickerbox (one entry)."""

    VERSION = 2

    def __init__(self) -> None:
        self._data: dict[str, Any] = {}
        self._app: dict[str, str] | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return StickerboxOptionsFlow()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The app on this Home Assistant, or a server elsewhere. Without a
        Supervisor there are no apps, so nothing to choose."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if is_hassio(self.hass):
            return self.async_show_menu(step_id="user", menu_options=["app", "server"])
        return await self.async_step_server()

    async def async_step_server(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Stickerbox's address and an API key."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            key = user_input[CONF_API_KEY].strip()
            if url is None:
                errors[CONF_URL] = "invalid_url"
            elif not _KEY.match(key):
                errors[CONF_API_KEY] = "invalid_auth"
            elif err := await _check_stickerbox(self.hass, url, key):
                errors["base"] = err
            else:
                from . import new_bridge_key

                self._data = {
                    CONF_URL: url,
                    CONF_API_KEY: key,
                    CONF_BRIDGE_KEY: new_bridge_key(),
                    CONF_HANDED_OVER: False,
                }
                return await self.async_step_bridge()
        return self.async_show_form(
            step_id="server", data_schema=_stickerbox_schema(user_input or {}), errors=errors
        )

    async def async_step_hassio(self, discovery_info: HassioServiceInfo) -> ConfigFlowResult:
        """The Stickerbox app runs on this Home Assistant and sent its
        address and key through the Supervisor."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        self._app = _app_data(discovery_info.config)
        if self._app is None:
            return self.async_abort(reason="invalid_discovery")
        self.context["title_placeholders"] = {"name": discovery_info.name}
        return await self.async_step_app()

    async def _app_form(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, ConfigFlowResult | None]:
        """One screen that connects the app: it says what the app gets, and
        submitting it is the consent. Returns (entry data, None) once
        connected, else (None, the screen)."""
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if self._app is None:
            self._app = await _find_app(self.hass)
        if self._app is None:
            errors["base"] = "app_not_found"
        elif user_input is not None:
            data, errors, extra = await _connect_app(self.hass, self._app)
            if not errors:
                return data, None
            placeholders.update(extra)
            # Ask again for the next try: a restart can have changed the key.
            self._app = await _find_app(self.hass) or self._app
        return None, self.async_show_form(
            step_id=step_id, data_schema=vol.Schema({}), errors=errors, description_placeholders=placeholders
        )

    async def async_step_app(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use the Stickerbox app on this Home Assistant."""
        data, form = await self._app_form("app", user_input)
        return form or self.async_create_entry(title="Stickerbox", data=data)

    async def _move_to_app(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        data, form = await self._app_form(step_id, user_input)
        if form:
            return form
        old = dict(entry.data)
        result = self.async_update_reload_and_abort(entry, data_updates=data)
        if old.get(CONF_HANDED_OVER) and old.get(CONF_URL) and old[CONF_URL] != data[CONF_URL]:
            await _leave_server(self.hass, old)
        return result

    async def async_step_reconfigure_app(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Change from a server to the app (or connect the app again)."""
        return await self._move_to_app("reconfigure_app", self._get_reconfigure_entry(), user_input)

    async def async_step_reauth_app(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """The app has a new key, e.g. after it was installed again."""
        return await self._move_to_app("reauth_app", self._get_reauth_entry(), user_input)

    async def async_step_bridge(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Whether Stickerbox may print through Home Assistant's Bluetooth."""
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            if user_input[CONF_HAND_OVER]:
                errors, extra = await _hand_over(self.hass, self._data, user_input)
                placeholders.update(extra)
                if not errors:
                    self._data[CONF_HANDED_OVER] = True
            if not errors:
                return self.async_create_entry(title="Stickerbox", data=self._data)
        return self.async_show_form(
            step_id="bridge",
            data_schema=_bridge_schema(self.hass, user_input or {}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        app = await _find_app(self.hass)
        if app and app[CONF_URL] == entry_data.get(CONF_URL):
            self._app = app
            return await self.async_step_reauth_app()
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Stickerbox's address and key (missing, or refused)."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            key = user_input[CONF_API_KEY].strip()
            if url is None:
                errors[CONF_URL] = "invalid_url"
            elif err := await _check_stickerbox(self.hass, url, key):
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_URL: url, CONF_API_KEY: key}
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=_stickerbox_schema(user_input or entry.data),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """The app or a server, as in the first setup."""
        if is_hassio(self.hass):
            return self.async_show_menu(
                step_id="reconfigure", menu_options=["reconfigure_app", "reconfigure_server"]
            )
        return await self.async_step_reconfigure_server()

    async def async_step_reconfigure_server(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change Stickerbox's address or key."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            url = normalize_url(user_input[CONF_URL])
            key = user_input[CONF_API_KEY].strip()
            if url is None:
                errors[CONF_URL] = "invalid_url"
            elif err := await _check_stickerbox(self.hass, url, key):
                errors["base"] = err
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_URL: url, CONF_API_KEY: key}
                )
        return self.async_show_form(
            step_id="reconfigure_server",
            data_schema=_stickerbox_schema(user_input or entry.data),
            errors=errors,
        )


class StickerboxOptionsFlow(OptionsFlow):
    """The bridge key: hand it over, show it, replace it, turn the bridge off."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["hand_over", "show_key", "new_key", "turn_off"]
        )

    def _update(self, **changes: Any) -> None:
        self.hass.config_entries.async_update_entry(
            self.config_entry, data={**self.config_entry.data, **changes}
        )

    async def async_step_hand_over(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            if not user_input[CONF_HAND_OVER]:
                return self.async_create_entry(data={})
            errors, extra = await _hand_over(self.hass, self.config_entry.data, user_input)
            placeholders.update(extra)
            if not errors:
                self._update(**{CONF_HANDED_OVER: True})
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="hand_over",
            data_schema=_bridge_schema(self.hass, user_input or {}),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_show_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="show_key",
            data_schema=vol.Schema({}),
            description_placeholders={"key": self.config_entry.data[CONF_BRIDGE_KEY]},
        )

    async def async_step_new_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """A new key: the old one stops working at once."""
        from . import new_bridge_key

        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            key = new_bridge_key()
            if self.config_entry.data.get(CONF_HANDED_OVER):
                # Tell Stickerbox first, keeping where it points and how.
                client = StickerboxClient(
                    async_get_clientsession(self.hass),
                    self.config_entry.data[CONF_URL],
                    self.config_entry.data[CONF_API_KEY],
                )
                try:
                    st = await client.bridge_status()
                    if st.get("configured") and st.get("url"):
                        await client.set_bridge(st["url"], key, st.get("transport") or "ha")
                except StickerboxError as err:
                    errors["base"] = "hand_over_failed"
                    placeholders["error"] = str(err) or type(err).__name__
            if not errors:
                self._update(**{CONF_BRIDGE_KEY: key})
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="new_key", data_schema=vol.Schema({}), errors=errors, description_placeholders=placeholders
        )

    async def async_step_turn_off(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Remove the key from Stickerbox and give the bridge a new one, so
        a copy kept anywhere stops working too."""
        from . import new_bridge_key

        errors: dict[str, str] = {}
        placeholders = {"error": ""}
        if user_input is not None:
            client = StickerboxClient(
                async_get_clientsession(self.hass),
                self.config_entry.data[CONF_URL],
                self.config_entry.data[CONF_API_KEY],
            )
            try:
                st = await client.bridge_status()
                if st.get("configured") and st.get("source") != "env":
                    await client.remove_bridge()
            except StickerboxError as err:
                errors["base"] = "hand_over_failed"
                placeholders["error"] = str(err) or type(err).__name__
            if not errors:
                self._update(**{CONF_HANDED_OVER: False, CONF_BRIDGE_KEY: new_bridge_key()})
                return self.async_create_entry(data={})
        return self.async_show_form(
            step_id="turn_off", data_schema=vol.Schema({}), errors=errors, description_placeholders=placeholders
        )
