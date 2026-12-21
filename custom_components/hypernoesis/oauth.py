"""OAuth 2.0 with PKCE for HyperNoesis, as a public client without a secret."""

import os
from typing import Any, override

from homeassistant.core import HomeAssistant
from homeassistant.helpers.config_entry_oauth2_flow import (
    MY_AUTH_CALLBACK_PATH,
    LocalOAuth2ImplementationWithPkce,
)

from .const import (
    AUTHORIZE_PATH,
    BASE_URL_ENV,
    CLIENT_ID,
    DEFAULT_BASE_URL,
    DOMAIN,
    OAUTH_RESOURCE,
    OAUTH_SCOPE,
    TOKEN_PATH,
)


def base_url_from_environment() -> str:
    """Return the base URL of the server, replaced by a developer if set."""
    return (os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")


class HyperNoesisImplementation(LocalOAuth2ImplementationWithPkce):
    """Sign in to HyperNoesis with a fixed public client id."""

    def __init__(self, hass: HomeAssistant, base_url: str) -> None:
        """Initialize the implementation for a server."""
        super().__init__(
            hass,
            DOMAIN,
            CLIENT_ID,
            authorize_url=f"{base_url}{AUTHORIZE_PATH}",
            token_url=f"{base_url}{TOKEN_PATH}",
        )

    @property
    @override
    def name(self) -> str:
        """Name of the implementation."""
        return "HyperNoesis"

    @property
    @override
    def redirect_uri(self) -> str:
        """Return the only redirect URI the server accepts."""
        return MY_AUTH_CALLBACK_PATH

    @property
    @override
    def extra_authorize_data(self) -> dict[str, Any]:
        """Add the scope and the resource to the authorize URL."""
        return {
            **super().extra_authorize_data,
            "scope": OAUTH_SCOPE,
            "resource": OAUTH_RESOURCE,
        }

    @override
    async def _token_request(self, data: dict) -> dict:
        """Add the resource to every token request, also to refreshes."""
        return await super()._token_request({**data, "resource": OAUTH_RESOURCE})
