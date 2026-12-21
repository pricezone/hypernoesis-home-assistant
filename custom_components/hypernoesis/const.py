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

CONF_BASE_URL: Final = "base_url"
CONF_PIPELINE_CREATED: Final = "pipeline_created"
CONF_INSTRUCTIONS: Final = "instructions"
CONF_VOICE: Final = "voice"

DEFAULT_LLM_HASS_API: Final = ["assist"]

SUPPORTED_LANGUAGES: Final = ["el", "en"]
PIPELINE_NAME: Final = "HyperNoesis"

ISSUE_NO_CREDITS: Final = "no_credits"
