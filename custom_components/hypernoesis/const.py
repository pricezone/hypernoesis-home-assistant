"""Constants for the HyperNoesis Voice integration."""

import logging
from typing import Final

DOMAIN: Final = "hypernoesis"
LOGGER = logging.getLogger(__package__)

DEFAULT_BASE_URL: Final = "https://www.hypernoesis.ai"
# A developer who runs a test server sets this before adding the integration.
BASE_URL_ENV: Final = "HYPERNOESIS_BASE_URL"
API_PATH: Final = "/api/v1/assist"
AUTHORIZE_PATH: Final = "/api/auth/oauth2/authorize"
TOKEN_PATH: Final = "/api/auth/oauth2/token"
REVOKE_PATH: Final = "/api/auth/oauth2/revoke"

CLIENT_ID: Final = "hypernoesis-home-assistant"
OAUTH_SCOPE: Final = "assist offline_access"
# The same on every host, also when the base URL is replaced.
OAUTH_RESOURCE: Final = "https://www.hypernoesis.ai/api/v1/assist"

WEBSITE_URL: Final = "https://www.hypernoesis.ai"

# A token this close to its end is refreshed before it is used.
TOKEN_MARGIN_SECONDS: Final = 60

CONF_BASE_URL: Final = "base_url"
CONF_PIPELINE_CREATED: Final = "pipeline_created"
CONF_INSTRUCTIONS: Final = "instructions"
CONF_VOICE: Final = "voice"
CONF_REMOTE_CONTROL: Final = "remote_control"
CONF_AREA_HOMES: Final = "area_homes"
# Set when the relay stopped this home for good; saving the options clears it.
CONF_RELAY_STOPPED: Final = "relay_stopped"
# The Home Control instance an entry links: only such an entry keeps backups
# with HyperNoesis and answers the platform's requests.
CONF_HOME_CONTROL: Final = "home_control"

DEFAULT_LLM_HASS_API: Final = ["assist"]

SUPPORTED_LANGUAGES: Final = ["el", "en"]
PIPELINE_NAME: Final = "HyperNoesis"

ISSUE_NO_CREDITS: Final = "no_credits"
ISSUE_RELAY_REPLACED: Final = "relay_replaced"
ISSUE_RELAY_DISCONNECTED: Final = "relay_disconnected"
ISSUE_RESTORE_FAILED: Final = "restore_failed"

# Control from /voice: the home keeps a connection out to the relay, which
# passes the tool calls of a voice call in and the results back out.
DEFAULT_RELAY_URL: Final = "wss://relay.hypernoesis.eu/v1/home"
# A developer who runs a test relay sets this.
RELAY_URL_ENV: Final = "HYPERNOESIS_RELAY_URL"
REMOTE_API_ID: Final = "hypernoesis_remote"

# Sent when an account's Home Control backups come or go.
SIGNAL_BACKUP_AGENTS: Final = f"{DOMAIN}_backup_agents"
