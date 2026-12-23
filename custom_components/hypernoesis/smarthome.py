"""Alexa and Google Home: the devices of this home, through the relay.

A person who links HyperNoesis Home Control in the Alexa app or the Google
Home app reaches this home through HyperNoesis and the relay. Their messages
are answered here by Home Assistant's own handlers for Alexa and Google, with
configurations of this integration, as Home Assistant Cloud does it.

They reach only the devices a voice call from /voice may reach (remote.py),
and never a lock, an alarm, or a garage door, gate or door, whatever those
rules allow. State changes go back out through HyperNoesis, which passes them
on to Amazon and Google, and only for a platform that someone who reaches
this home has linked. Messages, devices and states are never logged here.
"""

import asyncio
from collections.abc import Mapping
from contextvars import ContextVar
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Final, override

import voluptuous as vol

from homeassistant.components import conversation
from homeassistant.components.alexa import (
    DOMAIN as ALEXA_DOMAIN,
    config as alexa_config,
    entities as alexa_entities,
    smart_home as alexa_smart_home,
    state_report as alexa_state_report,
)
from homeassistant.components.alexa.const import API_CHANGE, Cause
from homeassistant.components.alexa.errors import NoTokenAvailable, RequireRelink
from homeassistant.components.google_assistant import (
    helpers as google_helpers,
    smart_home as google_smart_home,
)
from homeassistant.components.google_assistant.const import (
    ERR_PROTOCOL_ERROR,
    SOURCE_CLOUD,
)
from homeassistant.components.homeassistant.exposed_entities import (
    async_listen_entity_updates,
    async_should_expose,
)
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.significant_change import create_checker
from homeassistant.helpers.storage import Store

from .api import HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError
from .const import DOMAIN, LOGGER
from .remote import ASSISTANT, COVER_DOMAIN, async_is_allowed

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

SMARTHOME_METHODS: Final = frozenset(
    {"smarthome.alexa", "smarthome.google", "smarthome.links"}
)
# Why a request of the platform was refused.
CODE_UNSUPPORTED: Final = "smarthome.unsupported"
CODE_ERROR: Final = "smarthome.error"

# Where the reports go, under the assist API.
ALEXA_EVENTS_PATH: Final = "/smarthome/alexa/events"
GOOGLE_REPORT_PATH: Final = "/smarthome/google/report"
GOOGLE_SYNC_PATH: Final = "/smarthome/google/sync"
# Amazon's answer, passed on by HyperNoesis, when nobody has Alexa linked.
SKILL_DISABLED: Final = "SKILL_DISABLED_EXCEPTION"
# HyperNoesis's answer for an agent user not linked to this home.
NOT_LINKED: Final = "smarthome.notLinked"

# Never listed or controlled, also if the rules of /voice change.
NEVER_DOMAINS: Final = frozenset({"alarm_control_panel", "lock"})
NEVER_COVER_CLASSES: Final = frozenset({"door", "garage", "gate"})

# Home Assistant Cloud uses the same: Alexa does not tell the locale.
ALEXA_LOCALE: Final = "en-US"
DOORBELL_INTERFACE: Final = "Alexa.DoorbellEventSource"
# Changes to the exposed devices are sent together after this pause.
SYNC_COOLDOWN = 2.0

GOOGLE_SYNC: Final = "action.devices.SYNC"
GOOGLE_QUERY: Final = "action.devices.QUERY"
GOOGLE_EXECUTE: Final = "action.devices.EXECUTE"
# The only intents that reach the home; HyperNoesis answers DISCONNECT.
GOOGLE_INTENTS: Final = frozenset({GOOGLE_SYNC, GOOGLE_QUERY, GOOGLE_EXECUTE})
ERR_DEVICE_NOT_FOUND: Final = "deviceNotFound"

STORE_VERSION: Final = 1

LINKS_SCHEMA: Final = vol.Schema(
    {vol.Required("alexa"): bool, vol.Required("google"): bool}, extra=vol.ALLOW_EXTRA
)
ALEXA_SCHEMA: Final = vol.Schema({vol.Required("message"): dict}, extra=vol.ALLOW_EXTRA)
GOOGLE_SCHEMA: Final = vol.Schema(
    {
        vol.Required("message"): dict,
        vol.Required("agentUserId"): vol.All(str, vol.Length(min=1, max=200)),
    },
    extra=vol.ALLOW_EXTRA,
)
# The shape of a Google request that Home Assistant's handler reads without
# checking; anything else is refused before it runs, so it logs nothing.
GOOGLE_MESSAGE_SCHEMA: Final = vol.Schema(
    {
        vol.Required("requestId"): str,
        vol.Required("inputs"): vol.All(
            [
                vol.Schema(
                    {vol.Required("intent"): vol.In(GOOGLE_INTENTS)},
                    extra=vol.ALLOW_EXTRA,
                )
            ],
            vol.Length(min=1, max=1),
        ),
    },
    extra=vol.ALLOW_EXTRA,
)
GOOGLE_DEVICES_SCHEMA: Final = [
    vol.Schema(
        {vol.Required("id"): vol.All(str, vol.Length(min=1))}, extra=vol.ALLOW_EXTRA
    )
]
GOOGLE_PAYLOAD_SCHEMAS: Final = {
    GOOGLE_QUERY: vol.Schema(
        {vol.Required("devices"): GOOGLE_DEVICES_SCHEMA}, extra=vol.ALLOW_EXTRA
    ),
    GOOGLE_EXECUTE: vol.Schema(
        {
            vol.Required("commands"): [
                vol.Schema(
                    {
                        vol.Required("devices"): GOOGLE_DEVICES_SCHEMA,
                        vol.Required("execution"): [
                            vol.Schema(
                                {
                                    vol.Required("command"): str,
                                    vol.Optional("params"): dict,
                                    vol.Optional("challenge"): dict,
                                },
                                extra=vol.ALLOW_EXTRA,
                            )
                        ],
                    },
                    extra=vol.ALLOW_EXTRA,
                )
            ]
        },
        extra=vol.ALLOW_EXTRA,
    ),
}
# Bearer tokens of the person in an Alexa directive. HyperNoesis replaces
# them before the relay; the home never needs them, so they are dropped too.
ALEXA_TOKEN_KEYS: Final = frozenset({"scope", "grantee"})
# Stands in for the person's authorization code in an AcceptGrant, which
# Home Assistant reads but does not use here.
ALEXA_GRANT_CODE: Final = "redacted"
# What a Google report carries, by device.
GOOGLE_REPORT_KEYS: Final = ("states", "notifications")

# The Google agent user of the request being handled: the person who asked.
_AGENT_USER: ContextVar[str | None] = ContextVar(f"{DOMAIN}_agent_user", default=None)


class SmartHomeRequestError(Exception):
    """A request of the platform that cannot be answered; safe to show."""

    def __init__(self, message: str, code: str = CODE_ERROR) -> None:
        """Initialize with the code the platform reads."""
        super().__init__(message)
        self.code = code


@callback
def async_may_expose(hass: HomeAssistant, entity_id: str) -> bool:
    """Return if Alexa and Google Home may list and control a device.

    The devices a voice call from /voice may reach, and never a lock, an alarm,
    or a garage door, gate or door, whatever the rules of /voice allow.
    """
    if (
        (state := hass.states.get(entity_id)) is None
        # The state machine finds an id in any case, but the exposure settings
        # do not: they would take it for a new device and save it as one.
        or state.entity_id != entity_id
        or state.domain in NEVER_DOMAINS
    ):
        return False
    entity_entry = er.async_get(hass).async_get(entity_id)
    if state.domain == COVER_DOMAIN and (
        _device_classes(state, entity_entry) & NEVER_COVER_CLASSES
    ):
        return False
    return async_should_expose(hass, ASSISTANT, entity_id) and async_is_allowed(
        state, entity_entry
    )


def alexa_store_key(entry_id: str) -> str:
    """Return the storage key of an entry's Alexa settings."""
    return f"{DOMAIN}.{entry_id}.alexa"


def google_store_key(entry_id: str) -> str:
    """Return the storage key of an entry's Google agent users."""
    return f"{DOMAIN}.{entry_id}.google"


async def async_remove_stores(hass: HomeAssistant, entry_id: str) -> None:
    """Remove what a removed entry kept for Alexa and Google Home."""
    for key in (alexa_store_key(entry_id), google_store_key(entry_id)):
        await Store[dict[str, Any]](hass, STORE_VERSION, key).async_remove()


class _AlexaStore(alexa_config.AlexaConfigStore):
    """Home Assistant's Alexa store, in a file of this entry.

    Its own file is shared by the Alexa integration and Home Assistant Cloud.
    """

    def __init__(self, hass: HomeAssistant, key: str) -> None:
        """Initialize the store under its own key."""
        super().__init__(hass)
        self._store = Store(hass, self._STORAGE_VERSION, key)


class HyperNoesisAlexaConfig(alexa_config.AbstractConfig):
    """Alexa through HyperNoesis, after CloudAlexaConfig of Home Assistant Cloud.

    Directives come in through the relay. State reports go to HyperNoesis with
    the integration's own token, and HyperNoesis sends a copy to Amazon for
    each person who linked Alexa.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HyperNoesisConfigEntry,
        client: HyperNoesisClient,
    ) -> None:
        """Initialize the configuration; async_initialize loads it."""
        super().__init__(hass)
        self._entry = entry
        self._client = client
        self._linked = False
        self._token: str | None = None
        self._refused: str | None = None
        self._unsub_reports: CALLBACK_TYPE | None = None
        self._reports_lock = asyncio.Lock()
        self._stopped = False

    @property
    def linked(self) -> bool:
        """Return if someone who reaches this home linked Alexa."""
        return self._linked

    @property
    @override
    def should_report_state(self) -> bool:
        """Report while linked, and until Amazon says the skill is disabled.

        Home Assistant marks the configuration authorized at each directive.
        """
        return self._linked and self.authorized and not self._stopped

    @property
    @override
    def is_reporting_states(self) -> bool:
        """Return if state changes are reported."""
        return self._unsub_reports is not None

    @property
    @override
    def endpoint(self) -> str:
        """Return where the reports go: HyperNoesis, not Amazon."""
        return self._client.url(ALEXA_EVENTS_PATH)

    @property
    @override
    def locale(self) -> str:
        """Return the locale of the capabilities."""
        return ALEXA_LOCALE

    @callback
    @override
    def user_identifier(self) -> str:
        """Return an identifier of this configuration, not of a person."""
        return self._entry.entry_id

    @callback
    @override
    def should_expose(self, entity_id: str) -> bool:
        """Return if Alexa may list and control a device."""
        return async_may_expose(self.hass, entity_id)

    @override
    async def async_initialize(self) -> None:
        """Load the settings of this entry."""
        self._store = _AlexaStore(self.hass, alexa_store_key(self._entry.entry_id))
        await self._store.async_load()

    @callback
    @override
    def async_invalidate_access_token(self) -> None:
        """Replace the current token before the next report."""
        self._refused = self._token

    @override
    async def async_get_access_token(self) -> str | None:
        """Return the integration's own access token for HyperNoesis.

        Once stopped there is none, also for a report that waited for it.
        """
        if self._stopped:
            raise NoTokenAvailable
        refused, self._refused = self._refused, None
        try:
            self._token = await self._client.token(refused)
        except HyperNoesisAuthError as err:
            raise RequireRelink from err
        except HyperNoesisError as err:
            raise NoTokenAvailable from err
        if self._stopped:
            raise NoTokenAvailable
        return self._token

    async def async_set_linked(self, linked: bool) -> None:
        """Start or stop the reports as someone links or unlinks Alexa."""
        self._linked = linked
        if self.should_report_state != self.is_reporting_states:
            if self.should_report_state:
                await self.async_enable_proactive_mode()
            else:
                await self.async_disable_proactive_mode()

    @override
    async def async_enable_proactive_mode(self) -> None:
        """Report the state changes of the exposed devices.

        Home Assistant's own reports only log an answer they do not expect;
        these also stop when Amazon says the skill is disabled.
        """
        async with self._reports_lock:
            if self._unsub_reports is not None or not self.should_report_state:
                return
            unsub = await self._async_listen_states()
            # The links, the authorization or the entry may have changed meanwhile.
            if self.should_report_state:
                self._unsub_reports = unsub
            else:
                unsub()

    @override
    async def async_disable_proactive_mode(self) -> None:
        """Stop reporting."""
        async with self._reports_lock:
            if (unsub := self._unsub_reports) is not None:
                self._unsub_reports = None
                unsub()

    async def async_shutdown(self) -> None:
        """Stop for good, as the entry unloads: nothing is reported after this."""
        self._stopped = True
        await self.async_disable_proactive_mode()
        self.async_deinitialize()

    async def async_send_changes(
        self, to_update: list[str], to_remove: list[str]
    ) -> None:
        """Tell Alexa about devices exposed, changed or no longer exposed.

        Adapted from async_send_add_or_update_message and
        async_send_delete_message in Home Assistant's alexa/state_report.py:
        the devices are checked again after the wait for the token.
        """
        for name, entity_ids in (
            ("AddOrUpdateReport", to_update),
            ("DeleteReport", to_remove),
        ):
            if not entity_ids or not self._may_report():
                continue
            try:
                token = await self.async_get_access_token()
            except NoTokenAvailable, RequireRelink:
                LOGGER.debug("No token for a change of the devices for Alexa")
                return
            # The exposure, the links or the entry may have changed meanwhile.
            if not self._may_report():
                return
            if name == "AddOrUpdateReport":
                endpoints = self._discovery_endpoints(entity_ids)
            else:
                endpoints = [
                    {"endpointId": self.generate_alexa_id(entity_id)}
                    for entity_id in entity_ids
                    if entity_id.split(".", 1)[0] in alexa_entities.ENTITY_ADAPTERS
                ]
            if not endpoints:
                continue
            message = alexa_state_report.AlexaResponse(
                name=name,
                namespace="Alexa.Discovery",
                payload={
                    "endpoints": endpoints,
                    "scope": {"type": "BearerToken", "token": token},
                },
            )
            await self._async_send_event(message.serialize())

    def _may_report(self) -> bool:
        """Return if a report may go out now."""
        return not self._stopped and self.is_reporting_states

    def _discovery_endpoints(self, entity_ids: list[str]) -> list[dict[str, Any]]:
        """Return the discovery endpoints of the devices still exposed."""
        endpoints = []
        for entity_id in entity_ids:
            domain = entity_id.split(".", 1)[0]
            if (
                domain not in alexa_entities.ENTITY_ADAPTERS
                or (state := self.hass.states.get(entity_id)) is None
                or not self.should_expose(entity_id)
            ):
                continue
            entity = alexa_entities.ENTITY_ADAPTERS[domain](self.hass, self, state)
            endpoints.append(entity.serialize_discovery())
        return endpoints

    async def _async_listen_states(self) -> CALLBACK_TYPE:
        """Send a ChangeReport for each significant change of an exposed device.

        Adapted from async_enable_proactive_mode in Home Assistant's
        alexa/state_report.py, with this integration's sender.
        """
        checker = await create_checker(
            self.hass, ALEXA_DOMAIN, _alexa_extra_significant_check
        )

        @callback
        def state_filter(data: EventStateChangedData) -> bool:
            new_state = data["new_state"]
            return (
                self.hass.is_running
                and new_state is not None
                and new_state.domain in alexa_entities.ENTITY_ADAPTERS
                and self.should_expose(new_state.entity_id)
            )

        async def state_listener(event: Event[EventStateChangedData]) -> None:
            if (new_state := event.data["new_state"]) is None:
                return
            entity = alexa_entities.ENTITY_ADAPTERS[new_state.domain](
                self.hass, self, new_state
            )
            interfaces = list(entity.interfaces())
            # Doorbells are event entities, which are never exposed.
            if any(
                interface.name() == DOORBELL_INTERFACE for interface in interfaces
            ) or not any(
                interface.properties_proactively_reported() for interface in interfaces
            ):
                return
            properties = list(entity.serialize_properties())
            if not checker.async_is_significant_change(new_state, extra_arg=properties):
                return
            await self._async_send_change_report(
                new_state.entity_id, entity.alexa_id(), properties
            )

        return self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, state_listener, event_filter=state_filter
        )

    async def _async_send_change_report(
        self, entity_id: str, endpoint_id: str, properties: list[dict[str, Any]]
    ) -> None:
        """Send one ChangeReport, as Home Assistant builds it."""
        if not self._may_report():
            return
        try:
            token = await self.async_get_access_token()
        except NoTokenAvailable, RequireRelink:
            # The next change tries again; a lost sign-in has started reauth.
            LOGGER.debug("No token for an Alexa report")
            return
        # The exposure, the links or the entry may have changed meanwhile.
        if not self._may_report() or not self.should_expose(entity_id):
            return
        message = alexa_state_report.AlexaResponse(
            name="ChangeReport",
            namespace="Alexa",
            payload={
                API_CHANGE: {
                    "cause": {"type": Cause.APP_INTERACTION},
                    "properties": properties,
                }
            },
        )
        message.set_endpoint_full(token, endpoint_id)
        await self._async_send_event(message.serialize())

    async def _async_send_event(self, event: dict[str, Any]) -> None:
        """Send an event to HyperNoesis, which passes it on to Amazon."""
        try:
            status, answer = await self._client.smarthome_report(
                ALEXA_EVENTS_PATH, event
            )
        except HyperNoesisError:
            LOGGER.debug("An Alexa report did not reach HyperNoesis")
            return
        await self._async_check_answer(status, answer)

    async def _async_check_answer(
        self, status: int, answer: Mapping[str, Any] | None
    ) -> None:
        """Stop the reports when nobody who reaches this home has Alexa linked."""
        if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
            return
        payload = answer.get("payload") if answer else None
        code = payload.get("code") if isinstance(payload, dict) else None
        if status == HTTPStatus.FORBIDDEN and code == SKILL_DISABLED:
            LOGGER.info("Alexa is no longer linked: its state reports stop")
            # The next directive, from someone who linked again, restarts them.
            await self.set_authorized(False)
            return
        LOGGER.debug("HyperNoesis refused an Alexa report: %s %s", status, code)


class HyperNoesisGoogleConfig(google_helpers.AbstractConfig):
    """Google Home through HyperNoesis, after CloudGoogleConfig of Home Assistant Cloud.

    Each person who linked Google Home is an agent user of this home; the
    agent users are kept in a store of the entry.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HyperNoesisConfigEntry,
        client: HyperNoesisClient,
    ) -> None:
        """Initialize the configuration; async_initialize loads it."""
        super().__init__(hass)
        self._entry = entry
        self._client = client
        self._linked = False
        self._store = Store[dict[str, Any]](
            hass, STORE_VERSION, google_store_key(entry.entry_id)
        )
        self._agent_users: list[str] = []
        self._stopped = False

    @property
    def linked(self) -> bool:
        """Return if someone who reaches this home linked Google Home."""
        return self._linked

    @property
    @override
    def enabled(self) -> bool:
        """Return if Google Home is enabled: HyperNoesis decides who reaches it."""
        return True

    @property
    @override
    def entity_config(self) -> dict[str, Any]:
        """Return the entity configuration: none."""
        return {}

    @property
    @override
    def secure_devices_pin(self) -> str | None:
        """Return no PIN, so a device that asks for one is refused."""
        return None

    @property
    @override
    def should_report_state(self) -> bool:
        """Report only while someone who reaches this home has it linked."""
        return self._linked

    @override
    def get_local_webhook_id(self, agent_user_id: Any) -> str | None:
        """Return no webhook: local fulfillment is never turned on."""
        return None

    @override
    def get_local_user_id(self, webhook_id: Any) -> str | None:
        """Return no user: local fulfillment is never turned on."""
        return None

    @override
    def get_agent_user_id_from_context(self, context: Context) -> str:
        """Return the agent user of the request being handled."""
        return _AGENT_USER.get() or ""

    @override
    def get_agent_user_id_from_webhook(self, webhook_id: str) -> str | None:
        """Return no agent user: local fulfillment is never turned on."""
        return None

    @override
    def should_expose(self, entity_id: str) -> bool:
        """Return if Google Home may list and control a device.

        Nothing once stopped: Home Assistant 2026.8 can leave its state
        listener behind when the entry unloads during the first report.
        """
        return not self._stopped and async_may_expose(self.hass, entity_id)

    @override
    def should_2fa(self, state: State) -> bool:
        """Ask for a PIN where Google would; with none set, it is refused."""
        return True

    @override
    async def async_initialize(self) -> None:
        """Load the agent users, then let Home Assistant sync at start."""
        data = await self._store.async_load() or {}
        self._agent_users = [
            agent_user_id
            for agent_user_id in data.get("agent_user_ids", [])
            if isinstance(agent_user_id, str) and agent_user_id
        ]
        await super().async_initialize()

    @override
    async def async_report_state(
        self, message: dict[str, Any], agent_user_id: str, event_id: str | None = None
    ) -> HTTPStatus:
        """Send a state report for one agent user through HyperNoesis.

        A device hidden since Home Assistant took its state is left out.
        """
        if not self._may_send():
            return HTTPStatus.SERVICE_UNAVAILABLE
        if (message := self._without_hidden(message)) is None:
            return HTTPStatus.OK
        return await self._async_post(
            GOOGLE_REPORT_PATH,
            {"agentUserId": agent_user_id, "eventId": event_id, "payload": message},
            agent_user_id,
        )

    @override
    async def _async_request_sync_devices(self, agent_user_id: str) -> int:
        """Ask Google, through HyperNoesis, to sync the devices again."""
        return await self._async_post(
            GOOGLE_SYNC_PATH, {"agentUserId": agent_user_id}, agent_user_id
        )

    @override
    async def async_connect_agent_user(self, agent_user_id: str) -> None:
        """Keep the agent user of a SYNC."""
        if agent_user_id and agent_user_id not in self._agent_users:
            self._agent_users.append(agent_user_id)
            await self._async_save()

    @override
    async def async_disconnect_agent_user(self, agent_user_id: str) -> None:
        """Forget an agent user that is no longer linked to this home."""
        if agent_user_id in self._agent_users:
            self._agent_users.remove(agent_user_id)
            await self._async_save()

    @callback
    @override
    def async_get_agent_users(self) -> tuple[str, ...]:
        """Return the agent users to report to: none while nobody has it linked."""
        return tuple(self._agent_users) if self._linked else ()

    async def async_set_linked(self, linked: bool) -> None:
        """Start or stop the reports as someone links or unlinks Google Home."""
        if self._stopped or linked == self._linked:
            return
        self._linked = linked
        if not linked:
            self._async_cancel_syncs()
            self.async_disable_report_state()
            return
        self.async_enable_report_state()
        if self.hass.is_running:
            # Each device tells Google whether it reports its state.
            self._entry.async_create_background_task(
                self.hass, self.async_sync_entities_all(), f"{DOMAIN} google sync"
            )

    @callback
    def async_shutdown(self) -> None:
        """Stop for good, as the entry unloads: nothing is sent after this."""
        self._stopped = True
        self._linked = False
        self._async_cancel_syncs()
        self.async_disable_report_state()
        self.async_deinitialize()

    @callback
    def _async_cancel_syncs(self) -> None:
        """Cancel the syncs Home Assistant asks for a while after a change."""
        for unsub in self._google_sync_unsub.values():
            unsub()
        self._google_sync_unsub.clear()

    def _may_send(self) -> bool:
        """Return if a report or a sync may go out now."""
        return self._linked and not self._stopped

    def _without_hidden(self, message: dict[str, Any]) -> dict[str, Any] | None:
        """Return a report without the devices Google may no longer reach.

        None when nothing is left to report.
        """
        devices = message.get("devices")
        if not isinstance(devices, dict):
            return message
        kept = {
            key: part for key, part in devices.items() if key not in GOOGLE_REPORT_KEYS
        }
        for key in GOOGLE_REPORT_KEYS:
            if isinstance(part := devices.get(key), dict) and (
                shown := {
                    entity_id: value
                    for entity_id, value in part.items()
                    if self.should_expose(entity_id)
                }
            ):
                kept[key] = shown
        if not any(key in kept for key in GOOGLE_REPORT_KEYS):
            return None
        return {**message, "devices": kept}

    async def _async_post(
        self, path: str, body: dict[str, Any], agent_user_id: str
    ) -> HTTPStatus:
        """Send a report; return the status Home Assistant expects."""
        if not self._may_send():
            return HTTPStatus.SERVICE_UNAVAILABLE
        try:
            status, answer = await self._client.smarthome_report(path, body)
        except HyperNoesisError:
            LOGGER.debug("A Google Home report did not reach HyperNoesis")
            return HTTPStatus.SERVICE_UNAVAILABLE
        if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
            return HTTPStatus.OK
        code = answer.get("code") if answer else None
        if status == HTTPStatus.NOT_FOUND and code == NOT_LINKED:
            await self.async_disconnect_agent_user(agent_user_id)
            return HTTPStatus.NOT_FOUND
        LOGGER.debug("HyperNoesis refused a Google Home report: %s %s", status, code)
        # Never NOT_FOUND here: Home Assistant would forget the agent user.
        return HTTPStatus.BAD_GATEWAY

    async def _async_save(self) -> None:
        """Keep the agent users."""
        await self._store.async_save({"agent_user_ids": self._agent_users})


class HyperNoesisSmartHome:
    """Alexa and Google Home for one entry, while control from /voice is on."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HyperNoesisConfigEntry,
        client: HyperNoesisClient,
    ) -> None:
        """Initialize; async_start loads the settings."""
        self.hass = hass
        self.entry = entry
        self.alexa = HyperNoesisAlexaConfig(hass, entry, client)
        self.google = HyperNoesisGoogleConfig(hass, entry, client)
        self._exposed: set[str] = set()
        self._changed: set[str] = set()
        self._connected_before = False
        self._stopped = False
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._sync = Debouncer(
            hass,
            LOGGER,
            cooldown=SYNC_COOLDOWN,
            immediate=False,
            function=self._async_send_changes,
        )

    async def async_start(self) -> None:
        """Load the settings and take the links /me read at setup."""
        await self.alexa.async_initialize()
        await self.google.async_initialize()
        self._exposed = self._async_exposed()
        coordinator = self.entry.runtime_data.coordinator
        self._unsubscribe.append(
            coordinator.async_add_listener(self._async_account_updated)
        )
        self._unsubscribe.append(
            async_listen_entity_updates(
                self.hass, conversation.DOMAIN, self._sync.async_schedule_call
            )
        )
        self._unsubscribe.append(
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_entity_registry_updated
            )
        )
        if (account := coordinator.data) is not None:
            await self.async_set_links(
                account.smart_home_alexa, account.smart_home_google
            )

    async def async_stop(self) -> None:
        """Stop reporting and listening, also after a setup that failed."""
        if self._stopped:
            return
        self._stopped = True
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        self._sync.async_shutdown()
        await self.alexa.async_shutdown()
        self.google.async_shutdown()

    async def async_handle(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """Answer a request of the platform."""
        try:
            if method == "smarthome.links":
                links = LINKS_SCHEMA(params)
                await self.async_set_links(links["alexa"], links["google"])
                return {"ok": True}
            if method == "smarthome.alexa":
                message = ALEXA_SCHEMA(params)["message"]
                return {"response": await self._async_alexa(message)}
            if method == "smarthome.google":
                request = GOOGLE_SCHEMA(params)
                return {
                    "response": await self._async_google(
                        request["message"], request["agentUserId"]
                    )
                }
        except vol.Invalid as err:
            raise SmartHomeRequestError(str(err)) from err
        raise SmartHomeRequestError(f"Unknown method {method}", CODE_UNSUPPORTED)

    async def async_set_links(self, alexa: bool, google: bool) -> None:
        """Report state only for the platforms someone has linked."""
        await self.alexa.async_set_linked(alexa)
        await self.google.async_set_linked(google)

    @callback
    def async_on_relay_connected(self) -> None:
        """Read the links again after the relay connection came back.

        HyperNoesis tells the links when the home says hello, but the relay
        cannot pass that on, so /me is read again.
        """
        if not self._connected_before:
            # The setup has just read /me.
            self._connected_before = True
            return
        self.entry.async_create_background_task(
            self.hass,
            self.entry.runtime_data.coordinator.async_request_refresh(),
            f"{DOMAIN} smart home links",
        )

    @callback
    def async_diagnostics(self) -> dict[str, Any]:
        """Return the state of the reports, without agent users."""
        return {
            "alexa": {
                "linked": self.alexa.linked,
                "authorized": self.alexa.authorized,
                "reporting": self.alexa.is_reporting_states,
            },
            "google": {
                "linked": self.google.linked,
                "reporting": self.google.is_reporting_state,
                "agent_users": len(self.google.async_get_agent_users()),
            },
        }

    async def _async_alexa(self, message: dict[str, Any]) -> dict[str, Any]:
        """Answer an Alexa directive with Home Assistant's handler."""
        try:
            return await alexa_smart_home.async_handle_message(
                self.hass, self.alexa, _without_tokens(message)
            )
        except Exception as err:
            # Only a malformed directive gets here; the handler answers errors.
            raise SmartHomeRequestError("The Alexa directive is malformed.") from err

    async def _async_google(
        self, message: dict[str, Any], agent_user_id: str
    ) -> dict[str, Any] | None:
        """Answer a Google request with Home Assistant's handler.

        Home Assistant's QUERY and EXECUTE trust Google to name only synced
        devices; here every other device is refused before they run.
        """
        try:
            message = GOOGLE_MESSAGE_SCHEMA(message)
            [request_input] = message["inputs"]
            intent = request_input["intent"]
            refused: list[str] = []
            if intent != GOOGLE_SYNC:
                payload, refused = _without_refused(
                    self.hass,
                    intent,
                    GOOGLE_PAYLOAD_SCHEMAS[intent](request_input.get("payload")),
                )
                message = {**message, "inputs": [{**request_input, "payload": payload}]}
        except vol.Invalid:
            # Home Assistant's handler would log the whole request as an error.
            LOGGER.debug("A malformed Google request was refused")
            request_id = message.get("requestId")
            return {
                "requestId": request_id if isinstance(request_id, str) else None,
                "payload": {"errorCode": ERR_PROTOCOL_ERROR},
            }
        token = _AGENT_USER.set(agent_user_id)
        try:
            response = await google_smart_home.async_handle_message(
                self.hass, self.google, agent_user_id, None, message, SOURCE_CLOUD
            )
        except Exception as err:
            raise SmartHomeRequestError("The Google request is malformed.") from err
        finally:
            _AGENT_USER.reset(token)
        if refused and response is not None:
            _add_refused(intent, response["payload"], refused)
        return response

    @callback
    def _async_account_updated(self) -> None:
        """Take the links from a fresh /me."""
        coordinator = self.entry.runtime_data.coordinator
        if not coordinator.last_update_success or (account := coordinator.data) is None:
            return
        self.entry.async_create_background_task(
            self.hass,
            self.async_set_links(account.smart_home_alexa, account.smart_home_google),
            f"{DOMAIN} smart home links",
        )

    @callback
    def _async_entity_registry_updated(
        self, event: Event[er.EventEntityRegistryUpdatedData]
    ) -> None:
        """Send a device again after a change of its name, aliases or area."""
        data = event.data
        if data["action"] == "update" and not (
            set(data["changes"]) & er.ENTITY_DESCRIBING_ATTRIBUTES
        ):
            return
        self._changed.add(data["entity_id"])
        self._sync.async_schedule_call()

    async def _async_send_changes(self) -> None:
        """Tell Alexa and Google about the devices that changed."""
        exposed = self._async_exposed()
        changed, self._changed = self._changed, set()
        added = (exposed - self._exposed) | (changed & exposed)
        removed = self._exposed - exposed
        self._exposed = exposed
        if not added and not removed:
            return
        supported = {
            entity.entity_id
            for entity in alexa_entities.async_get_entities(self.hass, self.alexa)
        }
        await self.alexa.async_send_changes(sorted(added & supported), sorted(removed))
        self.google.async_schedule_google_sync_all()

    @callback
    def _async_exposed(self) -> set[str]:
        """Return the devices Alexa and Google Home may reach."""
        return {
            state.entity_id
            for state in self.hass.states.async_all()
            if async_may_expose(self.hass, state.entity_id)
        }


@callback
def _alexa_extra_significant_check(  # noqa: PLR0917  # the signature Home Assistant calls
    hass: HomeAssistant,
    old_state: str,
    old_attrs: Mapping[Any, Any],
    old_extra_arg: Any,
    new_state: str,
    new_attrs: Mapping[Any, Any],
    new_extra_arg: Any,
) -> bool:
    """Return if the reported properties changed, as Home Assistant checks it."""
    return old_extra_arg is not None and old_extra_arg != new_extra_arg


def _device_classes(state: State, entity_entry: er.RegistryEntry | None) -> set[str]:
    """Return every device class a device is given."""
    return {
        device_class
        for device_class in (
            entity_entry.device_class if entity_entry else None,
            entity_entry.original_device_class if entity_entry else None,
            state.attributes.get("device_class"),
        )
        if device_class
    }


def _without_refused(
    hass: HomeAssistant, intent: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Return a QUERY or EXECUTE payload without the devices Google may not reach.

    The payload has the shape of GOOGLE_PAYLOAD_SCHEMAS.
    """
    refused: list[str] = []

    def allowed(devices: list[dict[str, Any]]) -> list[dict[str, Any]]:
        kept = []
        for device in devices:
            if async_may_expose(hass, device_id := device["id"]):
                kept.append(device)
            elif device_id not in refused:
                refused.append(device_id)
        return kept

    if intent == GOOGLE_QUERY:
        return {**payload, "devices": allowed(payload["devices"])}, refused
    commands = [
        {**command, "devices": allowed(command["devices"])}
        for command in payload["commands"]
    ]
    return {**payload, "commands": commands}, refused


def _without_tokens(message: dict[str, Any]) -> dict[str, Any]:
    """Return an Alexa directive without the person's tokens or grant code.

    Home Assistant copies the endpoint of a directive into its answer, so a
    token left in it would go back out too. It reads the code of an
    AcceptGrant, so the code is replaced, not dropped.
    """
    directive = message.get("directive")
    if not isinstance(directive, dict):
        return message
    directive = dict(directive)
    for key in ("endpoint", "payload"):
        if isinstance(part := directive.get(key), dict):
            directive[key] = {
                name: value
                for name, value in part.items()
                if name not in ALEXA_TOKEN_KEYS
            }
    payload = directive.get("payload")
    if isinstance(payload, dict) and isinstance(grant := payload.get("grant"), dict):
        directive["payload"] = {**payload, "grant": {**grant, "code": ALEXA_GRANT_CODE}}
    return {**message, "directive": directive}


def _add_refused(intent: str, payload: dict[str, Any], refused: list[str]) -> None:
    """Answer the refused devices as devices this home does not have."""
    if "errorCode" in payload:
        return
    error = {"status": "ERROR", "errorCode": ERR_DEVICE_NOT_FOUND}
    if intent == GOOGLE_QUERY:
        devices = payload.setdefault("devices", {})
        for device_id in refused:
            devices[device_id] = {"online": False, **error}
        return
    payload.setdefault("commands", []).append({"ids": refused, **error})
