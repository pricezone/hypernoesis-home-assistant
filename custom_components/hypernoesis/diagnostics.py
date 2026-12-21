"""Diagnostics for the HyperNoesis Voice integration."""

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

TO_REDACT = {
    "access_token",
    "instructions",
    "name",
    "refresh_token",
    "token",
    "unique_id",
    "user_id",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> dict[str, Any]:
    """Return diagnostics without tokens and without who the account belongs to."""
    data = entry.runtime_data
    account = data.coordinator.data
    return async_redact_data(
        {
            "entry": entry.as_dict(),
            "account": asdict(account) if account else None,
            "last_update_success": data.coordinator.last_update_success,
            "voices": len(data.voices),
        },
        TO_REDACT,
    )
