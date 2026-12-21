"""Load the Home Assistant test plugin.

The plugin is loaded here rather than through its entry point (see pyproject.toml)
for two reasons. Home Assistant 2026.12 aliases httpx to httpx2 when it is first
imported, and that fails once anything has imported httpx; the plugin imports
respx, and with it httpx, before Home Assistant. And the newest plugin release
was built for Home Assistant 2026.10, so it imports one helper that later
releases removed.
"""

import homeassistant  # noqa: F401  # isort:skip

# The plugin patches these before any other Home Assistant import.
from pytest_homeassistant_custom_component import (  # isort:skip
    patch_json,  # noqa: F401
    patch_recorder,  # noqa: F401
    patch_time,  # noqa: F401
)

from homeassistant.components import logger

if not hasattr(logger, "_clear_logger_overwrites"):
    # Used only by the plugin's own logger fixtures, which these tests do not use.
    logger._clear_logger_overwrites = lambda hass: None

pytest_plugins = ["pytest_homeassistant_custom_component.plugins"]
