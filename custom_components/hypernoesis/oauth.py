"""OAuth 2.0 with PKCE for HyperNoesis, as a public client without a secret."""

import os
from typing import Any, override

from aiohttp import ClientError, ClientTimeout
from yarl import URL

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    MY_AUTH_CALLBACK_PATH,
    LocalOAuth2ImplementationWithPkce,
)
from homeassistant.util.hass_dict import HassKey

from .const import (
    AUTHORIZE_PATH,
    BASE_URL_ENV,
    CLIENT_ID,
    DEFAULT_BASE_URL,
    DOMAIN,
    LOGGER,
    OAUTH_RESOURCE,
    OAUTH_SCOPE,
    REVOKE_PATH,
    TOKEN_PATH,
)

# Plain http is allowed only for a server on this computer.
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1"})
REVOKE_TIMEOUT = ClientTimeout(total=10)
DATA_WARNED_BASE_URLS: HassKey[set[str]] = HassKey(f"{DOMAIN}_warned_base_urls")


def base_url_from_environment() -> str:
    """Return the base URL of the server, replaced by a developer if set.

    Raises ValueError when the replacement is not https and not local.
    """
    base_url = (os.environ.get(BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
    url = URL(base_url)
    if not url.host or not (
        url.scheme == "https" or (url.scheme == "http" and url.host in LOCAL_HOSTS)
    ):
        raise ValueError(base_url)
    return base_url


def base_url_host(base_url: str) -> str:
    """Return the host of a base URL, with its port if it has one."""
    url = URL(base_url)
    return f"{url.host}:{url.explicit_port}" if url.explicit_port else str(url.host)


@callback
def async_warn_base_url(hass: HomeAssistant, base_url: str) -> None:
    """Warn once that another server than the default one is used."""
    warned = hass.data.setdefault(DATA_WARNED_BASE_URLS, set())
    if base_url not in warned:
        warned.add(base_url)
        LOGGER.warning(
            "Using the HyperNoesis server at %s instead of %s",
            base_url,
            DEFAULT_BASE_URL,
        )


async def async_revoke_refresh_token(
    hass: HomeAssistant, base_url: str, refresh_token: str
) -> None:
    """Ask the server to forget a sign-in (RFC 7009); failures are ignored."""
    try:
        response = await async_get_clientsession(hass).post(
            f"{base_url}{REVOKE_PATH}",
            data={
                "token": refresh_token,
                "token_type_hint": "refresh_token",
                "client_id": CLIENT_ID,
            },
            timeout=REVOKE_TIMEOUT,
        )
        response.release()
    except ClientError, TimeoutError:
        LOGGER.debug("Could not revoke the sign-in")
        return
    if response.status >= 400:
        LOGGER.debug("Revoking the sign-in failed: %s", response.status)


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
