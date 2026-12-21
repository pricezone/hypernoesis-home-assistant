"""Tests for the HyperNoesis Voice diagnostics."""

import json

from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from homeassistant.components.diagnostics import REDACTED
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from .conftest import USER_ID


async def test_diagnostics(
    hass: HomeAssistant,
    hass_client: ClientSessionGenerator,
    setup_integration: MockConfigEntry,
) -> None:
    """Diagnostics leave out the tokens and who the account belongs to."""
    assert await async_setup_component(hass, "diagnostics", {})

    result = await get_diagnostics_for_config_entry(
        hass, hass_client, setup_integration
    )

    dumped = json.dumps(result)
    for secret in ("access-1", "refresh-1", USER_ID, "Test Person"):
        assert secret not in dumped
    assert result["entry"]["data"]["token"] == REDACTED
    assert result["entry"]["unique_id"] == REDACTED
    assert result["account"]["user_id"] == REDACTED
    assert result["account"]["credits"] == 1234.5
    assert result["account"]["used_today"] == 12
    assert result["last_update_success"] is True
    assert result["voices"] == 2
