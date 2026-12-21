"""Config flow for the HyperNoesis Voice integration."""

from collections.abc import Mapping
import logging
from typing import Any, override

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
from homeassistant.helpers import config_entry_oauth2_flow, llm
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TemplateSelector,
)

from .api import HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError
from .const import (
    CONF_BASE_URL,
    CONF_INSTRUCTIONS,
    CONF_VOICE,
    DEFAULT_BASE_URL,
    DEFAULT_LLM_HASS_API,
    DOMAIN,
    LOGGER,
)
from .oauth import (
    HyperNoesisImplementation,
    async_revoke_refresh_token,
    base_url_from_environment,
    base_url_host,
)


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

    @staticmethod
    @callback
    @override
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return HyperNoesisOptionsFlow()


class HyperNoesisOptionsFlow(OptionsFlowWithReload):
    """Choose device control, extra instructions and the voice."""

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
            return self.async_create_entry(data=user_input)

        apis = {api.id: api.name for api in llm.async_get_apis(self.hass)}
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
