"""Daily account check for the HyperNoesis Voice integration."""

from datetime import timedelta
from typing import TYPE_CHECKING, override

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import Account, HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError
from .const import DOMAIN, LOGGER

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

# The refresh token lasts 30 days and is renewed at every refresh, so one call
# a day keeps the connection of a house nobody talks to.
UPDATE_INTERVAL = timedelta(days=1)


class HyperNoesisCoordinator(DataUpdateCoordinator[Account]):
    """Fetch the account once a day."""

    config_entry: HyperNoesisConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HyperNoesisConfigEntry,
        client: HyperNoesisClient,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self.client = client

    @override
    async def _async_update_data(self) -> Account:
        """Fetch the account."""
        try:
            return await self.client.me()
        except HyperNoesisAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except HyperNoesisError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cannot_connect",
            ) from err
