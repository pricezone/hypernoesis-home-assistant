"""Config flow for the HyperNoesis Voice integration."""

from collections.abc import Mapping
import logging
from operator import attrgetter
import time
from typing import Any, override

from aiohttp import ClientError, ClientResponseError
import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigEntryState,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers import area_registry as ar, config_entry_oauth2_flow, llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TemplateSelector,
    TextSelector,
)

from .api import HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError
from .const import (
    CONF_AREA_HOMES,
    CONF_BASE_URL,
    CONF_HOME_CONTROL,
    CONF_INSTRUCTIONS,
    CONF_REMOTE_CONTROL,
    CONF_VOICE,
    DEFAULT_BASE_URL,
    DEFAULT_LLM_HASS_API,
    DOMAIN,
    LOGGER,
    REMOTE_API_ID,
    TOKEN_MARGIN_SECONDS,
)
from .oauth import (
    HyperNoesisImplementation,
    async_revoke_refresh_token,
    base_url_from_environment,
    base_url_host,
)
from .provision import INSTANCE_ID, async_write_carried_token
from .remote import default_home_name


class HyperNoesisFlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN
):
    """Connect a HyperNoesis account."""

    DOMAIN = DOMAIN
    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        super().__init__()
        self._base_url = DEFAULT_BASE_URL

    @property
    @override
    def logger(self) -> logging.Logger:
        """Return the logger."""
        return LOGGER

    @override
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Send the person to HyperNoesis to sign in."""
        try:
            self._base_url = base_url_from_environment()
        except ValueError:
            return self.async_abort(reason="invalid_base_url")
        return await self._async_step_sign_in()

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauth when the connection to the account is lost."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask before sending the person to sign in again."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        self._base_url = self._get_reauth_entry().data.get(
            CONF_BASE_URL, DEFAULT_BASE_URL
        )
        return await self._async_step_sign_in()

    async def _async_step_sign_in(self) -> ConfigFlowResult:
        """Sign in with a new PKCE verifier for this flow."""
        self.flow_impl = HyperNoesisImplementation(self.hass, self._base_url)
        return await self.async_step_auth()

    @override
    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry for the account that signed in."""
        access_token: str = data["token"]["access_token"]

        async def get_token(refused: str | None) -> str:
            # A token fresh from the sign-in has nothing to replace it.
            return access_token

        client = HyperNoesisClient(
            self.hass, async_get_clientsession(self.hass), self._base_url, get_token
        )
        try:
            account = await client.me()
        except HyperNoesisAuthError:
            return self.async_abort(reason="invalid_auth")
        except HyperNoesisError:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(account.user_id)
        try:
            if self.source == SOURCE_REAUTH:
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data_updates=data
                )
            self._abort_if_unique_id_configured()
        except AbortFlow:
            # The new sign-in is not kept, so the server can forget it.
            if refresh_token := data["token"].get("refresh_token"):
                await async_revoke_refresh_token(
                    self.hass, self._base_url, refresh_token
                )
            raise

        title = "HyperNoesis"
        if self._base_url != DEFAULT_BASE_URL:
            data[CONF_BASE_URL] = self._base_url
            title = f"HyperNoesis ({base_url_host(self._base_url)})"
        return self.async_create_entry(
            title=title,
            data=data,
            options={CONF_LLM_HASS_API: DEFAULT_LLM_HASS_API},
        )

    async def async_step_import(self, import_data: dict[str, Any]) -> ConfigFlowResult:
        """Link a Home Control server with the sign-in HyperNoesis made for it.

        The file can be older than an hour (a server kept in stock), so an
        expired token is refreshed first, and kept where a restore leaves it
        before anything else can fail: the refresh spent the file's refresh
        token. A server that already has an entry (restored from another
        server's backup) keeps its own sign-in, which the carried token
        brought up to date: the file's may be spent.
        """
        instance_id = str(import_data[INSTANCE_ID])
        if entries := self._async_current_entries(include_ignore=False):
            entry = entries[0]
            if entry.data.get(CONF_HOME_CONTROL) != instance_id:
                self.hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_HOME_CONTROL: instance_id}
                )
            return self.async_abort(reason="provisioned")

        token: dict[str, Any] = dict(import_data["token"])
        implementation = HyperNoesisImplementation(self.hass, DEFAULT_BASE_URL)
        if float(token["expires_at"]) < time.time() + TOKEN_MARGIN_SECONDS:
            try:
                token = await implementation.async_refresh_token(token)
            except ClientResponseError:
                return self.async_abort(reason="invalid_auth")
            except ClientError, TimeoutError:
                return self.async_abort(reason="cannot_connect")
            await async_write_carried_token(self.hass, None, token)

        access_token = str(token["access_token"])

        async def get_token(refused: str | None) -> str:
            return access_token

        client = HyperNoesisClient(
            self.hass, async_get_clientsession(self.hass), DEFAULT_BASE_URL, get_token
        )
        try:
            account = await client.me()
        except HyperNoesisAuthError:
            return self.async_abort(reason="invalid_auth")
        except HyperNoesisError:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(account.user_id)
        return self.async_create_entry(
            title="HyperNoesis",
            data={
                "auth_implementation": DOMAIN,
                "token": token,
                CONF_HOME_CONTROL: instance_id,
            },
            # The order of a Home Control server is the consent to control
            # it from /voice.
            options={
                CONF_LLM_HASS_API: DEFAULT_LLM_HASS_API,
                CONF_REMOTE_CONTROL: True,
            },
        )

    @callback
    def _async_current_entry_for_unique_id(self) -> ConfigEntry | None:
        """Return the entry of the account in this flow, if there is one."""
        return self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, self.unique_id or ""
        )

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return HyperNoesisOptionsFlow()


class HyperNoesisOptionsFlow(OptionsFlowWithReload):
    """Choose device control, extra instructions, the voice and /voice control."""

    _options: dict[str, Any]

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the options."""
        voices = (
            self.config_entry.runtime_data.voices
            if self.config_entry.state is ConfigEntryState.LOADED
            else []
        )
        if user_input is not None:
            # An empty choice means no device control, not the default.
            user_input.setdefault(CONF_LLM_HASS_API, [])
            # Without the list of voices the field is not shown: keep the voice.
            if not voices and (voice := self.config_entry.options.get(CONF_VOICE)):
                user_input[CONF_VOICE] = voice
            self._options = user_input
            if user_input.get(CONF_REMOTE_CONTROL) and self._areas():
                return await self.async_step_homes()
            return self._async_finish()

        # Control from /voice has its own option, not one for this agent.
        apis = {
            api.id: api.name
            for api in llm.async_get_apis(self.hass)
            if api.id != REMOTE_API_ID
        }
        options = dict(self.config_entry.options)
        options[CONF_LLM_HASS_API] = [
            api_id
            for api_id in options.get(CONF_LLM_HASS_API, DEFAULT_LLM_HASS_API)
            if api_id in apis
        ]

        schema: dict[vol.Marker, Any] = {
            vol.Optional(CONF_LLM_HASS_API): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=api_id, label=name)
                        for api_id, name in apis.items()
                    ],
                    multiple=True,
                )
            ),
            vol.Optional(CONF_INSTRUCTIONS): TemplateSelector(),
            vol.Optional(CONF_REMOTE_CONTROL, default=False): BooleanSelector(),
        }
        if voices:
            schema[vol.Optional(CONF_VOICE)] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=voice.voice_id, label=voice.name)
                        for voice in voices
                    ],
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )

        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(schema), options
            ),
        )

    async def async_step_homes(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Name the home of each room, for devices in more than one home."""
        areas = self._areas()
        saved: Mapping[str, str] = self.config_entry.options.get(CONF_AREA_HOMES, {})
        default = default_home_name(self.hass.config.language)
        if user_input is not None:
            self._options[CONF_AREA_HOMES] = {
                area.id: str(user_input.get(area.name) or "").strip() or default
                for area in areas
            }
            return self._async_finish()

        # The fields are named after the rooms, so the form needs no labels.
        return self.async_show_form(
            step_id="homes",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        area.name, default=saved.get(area.id, default)
                    ): TextSelector()
                    for area in areas
                }
            ),
        )

    def _areas(self) -> list[ar.AreaEntry]:
        """Return the rooms of this Home Assistant by name."""
        return sorted(
            ar.async_get(self.hass).async_list_areas(), key=attrgetter("name")
        )

    def _async_finish(self) -> ConfigFlowResult:
        """Save the options; the home names stay when the step was skipped.

        Saving also clears a stop by the relay, so the home connects again.
        """
        if CONF_AREA_HOMES not in self._options and (
            homes := self.config_entry.options.get(CONF_AREA_HOMES)
        ):
            self._options[CONF_AREA_HOMES] = homes
        return self.async_create_entry(data=self._options)
