"""Control from /voice: the connection from this home to the HyperNoesis relay.

The home connects out, so nothing has to reach into the house. The relay passes
the tool calls of a voice call in and the results back out, and stores
nothing. Tokens, prompts, tool calls and results are never logged.
"""

import asyncio
import base64
from collections.abc import Callable
from contextlib import suppress
from datetime import datetime, timedelta
from enum import StrEnum
import json
import os
import random
import time
from typing import TYPE_CHECKING, Any, Final

from aiohttp import (
    ClientError,
    ClientWebSocketResponse,
    ClientWSTimeout,
    WSMsgType,
    WSServerHandshakeError,
)
import voluptuous as vol
from yarl import URL

from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import (
    async_listen_entity_updates,
)
from homeassistant.const import (
    EVENT_CORE_CONFIG_UPDATE,
    EVENT_STATE_CHANGED,
    __version__ as HA_VERSION,
)
from homeassistant.core import CALLBACK_TYPE, Context, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    intent,
    issue_registry as ir,
    llm,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.json import json_dumps
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .api import HyperNoesisAuthError, HyperNoesisClient, HyperNoesisError
from .chat import format_tools
from .const import (
    CONF_RELAY_STOPPED,
    DEFAULT_RELAY_URL,
    DOMAIN,
    ISSUE_RELAY_DISCONNECTED,
    ISSUE_RELAY_REPLACED,
    LOGGER,
    RELAY_URL_ENV,
)
from .home_rpc import PLATFORM_METHODS, PlatformRequestError, async_handle_platform
from .oauth import LOCAL_HOSTS
from .remote import RemoteControlAPI, RemoteToolError
from .smarthome import (
    CODE_ERROR as CODE_SMARTHOME_ERROR,
    CODE_UNSUPPORTED as CODE_SMARTHOME_UNSUPPORTED,
    SMARTHOME_METHODS,
    SmartHomeRequestError,
)
from .text import truncate_utf16

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry
    from .smarthome import HyperNoesisSmartHome

PROTOCOL: Final = 1
USER_AGENT: Final = "HyperNoesis Voice for Home Assistant"

# Close codes of the relay.
CLOSE_REPLACED: Final = 4000
CLOSE_PROTOCOL: Final = 4001
CLOSE_UNAUTHORIZED: Final = 4401
CLOSE_OTHER_ACCOUNT: Final = 4403
CLOSE_DROPPED: Final = 4404
CLOSE_IDLE: Final = 4408
CLOSE_GOING_AWAY: Final = 1001

# The relay sends the welcome soon after the hello, and closes a home that
# does not answer a request within 10 seconds.
WELCOME_TIMEOUT = 10.0
REQUEST_TIMEOUT = 8.0
# The relay pings every 30 seconds; this side pings too, to notice a
# connection that died without a word.
HEARTBEAT = 45.0
WS_TIMEOUT: Final = ClientWSTimeout(ws_receive=None, ws_close=5.0)
# Reconnecting waits a random time in the upper half of a window that doubles
# from this to a few minutes, and starts over after a connection that lasted.
BACKOFF_FIRST = 2.0
BACKOFF_MAX = 300.0
STABLE_AFTER = 60.0
# A fresh token is sent this long before the last one expires, or halfway
# through a shorter life; a refresh that fails is tried again after a while.
TOKEN_LEAD = 300.0
TOKEN_RETRY = 30.0
# The relay's guess for a token that does not say when it expires.
DEFAULT_TOKEN_LIFETIME = 3600.0
# Changes to the exposed devices are sent together after this pause.
UPDATE_COOLDOWN = 2.0

# Limits of the relay; text limits count UTF-16 code units.
MAX_MESSAGE_BYTES: Final = 1024 * 1024
MAX_PROMPT_CHARS: Final = 100_000
MAX_LANGUAGE_CHARS: Final = 35
MAX_VERSION_CHARS: Final = 40
MAX_ID_CHARS: Final = 64
MAX_ERROR_MESSAGE_CHARS: Final = 500
MAX_RESULT_BYTES: Final = 512 * 1024
# An Alexa discovery or a Google SYNC of a large home; the rest of the
# response message fits in what is left of the relay's limit.
MAX_SMARTHOME_RESULT_BYTES: Final = 960 * 1024
# Room for the other fields of a hello.
MESSAGE_MARGIN_BYTES: Final = 4 * 1024

CODE_TIMEOUT: Final = "tool.timeout"
CODE_FAILED: Final = "tool.failed"
CODE_UNKNOWN_TOOL: Final = "tool.unknown"
CODE_UNKNOWN_METHOD: Final = "request.unknown_method"
CODE_INVALID_REQUEST: Final = "request.invalid"
CODE_TOO_LARGE: Final = "result.too_large"
CODE_NOT_FOUND: Final = "target.not_found"
CODE_INVALID_ARGUMENTS: Final = "tool.invalid_arguments"


class RelayState(StrEnum):
    """Where the connection to the relay stands."""

    CONNECTING = "connecting"
    CONNECTED = "connected"
    BACKING_OFF = "backing_off"
    STOPPED = "stopped"


class _Next(StrEnum):
    """What to do after a connection ended."""

    STOP = "stop"
    RETRY = "retry"
    BACKOFF = "backoff"


def relay_url_from_environment() -> str:
    """Return the URL of the relay, replaced by a developer if set.

    Raises ValueError when the replacement is not wss and not local.
    """
    relay_url = os.environ.get(RELAY_URL_ENV) or DEFAULT_RELAY_URL
    url = URL(relay_url)
    if not url.host or not (
        url.scheme == "wss" or (url.scheme == "ws" and url.host in LOCAL_HOSTS)
    ):
        raise ValueError(relay_url)
    return relay_url


def relay_issue_id(key: str, entry_id: str) -> str:
    """Return the id of a relay repair issue of a config entry."""
    return f"{key}_{entry_id}"


def token_expiry(token: str) -> float | None:
    """Return when a JWT access token expires, read as the relay reads it."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
    except IndexError, ValueError:
        return None
    exp = claims.get("exp") if isinstance(claims, dict) else None
    return float(exp) if isinstance(exp, int | float) else None


class HyperNoesisRelay:
    """Keep this home connected to the relay while control from /voice is on."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: HyperNoesisConfigEntry,
        client: HyperNoesisClient,
        api: RemoteControlAPI,
        *,
        url: str,
        token_expires_at: Callable[[], float | None],
        smarthome: HyperNoesisSmartHome | None = None,
    ) -> None:
        """Initialize the connection; it starts with async_start.

        With smarthome, the requests of Alexa and Google Home are answered too.
        """
        self.hass = hass
        self.entry = entry
        self.url = url
        self.state = RelayState.STOPPED
        self.last_close_code: int | None = None
        self.last_error: str | None = None
        self.connected_at: datetime | None = None
        self.retry_at: datetime | None = None
        self.attempts = 0
        self._client = client
        self._api = api
        self._smarthome = smarthome
        self._token_expires_at = token_expires_at
        self._ws: ClientWebSocketResponse | None = None
        self._token: str | None = None
        self._token_expiry: float | None = None
        self._refused: str | None = None
        self._auth_lost = False
        self._reached = False
        self._sent: dict[str, Any] | None = None
        self._send_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._requests: set[asyncio.Task[None]] = set()
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._update = Debouncer(
            hass,
            LOGGER,
            cooldown=UPDATE_COOLDOWN,
            immediate=False,
            function=self._async_send_update,
        )

    @callback
    def async_start(self) -> None:
        """Connect, and send what changes while connected."""
        self._unsubscribe = [
            async_listen_entity_updates(
                self.hass, conversation.DOMAIN, self._async_schedule_update
            ),
            self.hass.bus.async_listen(
                er.EVENT_ENTITY_REGISTRY_UPDATED, self._async_on_event
            ),
            self.hass.bus.async_listen(
                dr.EVENT_DEVICE_REGISTRY_UPDATED, self._async_on_event
            ),
            self.hass.bus.async_listen(
                ar.EVENT_AREA_REGISTRY_UPDATED, self._async_on_event
            ),
            self.hass.bus.async_listen(EVENT_CORE_CONFIG_UPDATE, self._async_on_event),
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED,
                self._async_on_event,
                event_filter=_added_or_removed,
            ),
        ]
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_run(), f"{DOMAIN} relay"
        )

    async def async_stop(self) -> None:
        """Close the connection at once."""
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe = []
        self._update.async_shutdown()
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.state = RelayState.STOPPED

    @callback
    def async_diagnostics(self) -> dict[str, Any]:
        """Return the state of the connection, without tokens or content."""
        return {
            "state": self.state,
            "relay_host": URL(self.url).host,
            "last_close_code": self.last_close_code,
            "last_error": self.last_error,
            "connected_at": self.connected_at.isoformat()
            if self.connected_at
            else None,
            "retry_at": self.retry_at.isoformat() if self.retry_at else None,
            "attempts": self.attempts,
            "tools": len(self._sent["tools"]) if self._sent else None,
        }

    async def _async_run(self) -> None:
        """Connect again after each end, until told to stop."""
        retried = False
        while True:
            started = time.monotonic()
            self._reached = False
            try:
                next_step = await self._async_connect()
            except Exception:
                LOGGER.exception("The connection to the HyperNoesis relay failed")
                next_step = _Next.BACKOFF
            finally:
                self.connected_at = None
            if next_step is _Next.STOP:
                self.state = RelayState.STOPPED
                return
            if next_step is _Next.RETRY and (self._reached or not retried):
                # Once with a new token, right away.
                retried = True
                continue
            retried = False
            if time.monotonic() - started >= STABLE_AFTER:
                self.attempts = 0
            self.attempts += 1
            window = min(BACKOFF_MAX, BACKOFF_FIRST * 2 ** (self.attempts - 1))
            delay = random.uniform(window / 2, window)
            self.state = RelayState.BACKING_OFF
            self.retry_at = dt_util.utcnow() + timedelta(seconds=delay)
            LOGGER.debug("Connecting to the relay again in %.0f seconds", delay)
            await asyncio.sleep(delay)
            self.retry_at = None

    async def _async_connect(self) -> _Next:
        """Connect once; return what to do when the connection ends."""
        self.state = RelayState.CONNECTING
        self._auth_lost = False
        refused, self._refused = self._refused, None
        try:
            token = await self._async_token(refused)
        except HyperNoesisAuthError:
            # Reauth has started; signing in again reloads the entry.
            self.last_error = "auth"
            return _Next.STOP
        except HyperNoesisError:
            self.last_error = "token"
            return _Next.BACKOFF
        expires_at = self._token_expires_at()

        try:
            ws = await async_get_clientsession(self.hass).ws_connect(
                self.url,
                headers={"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT},
                heartbeat=HEARTBEAT,
                timeout=WS_TIMEOUT,
                max_msg_size=MAX_MESSAGE_BYTES,
            )
        except WSServerHandshakeError as err:
            self.last_error = f"http_{err.status}"
            if err.status == 401 and refused is None:
                # Replace the token the relay refused, and try again.
                self._refused = token
                return _Next.RETRY
            return _Next.BACKOFF
        except ClientError, TimeoutError, OSError:
            self.last_error = "connection"
            return _Next.BACKOFF

        try:
            return await self._async_session(ws, token, expires_at)
        finally:
            self._ws = None
            self._sent = None
            for task in list(self._requests):
                task.cancel()
            if not ws.closed:
                await ws.close()

    async def _async_session(
        self, ws: ClientWebSocketResponse, token: str, expires_at: float | None
    ) -> _Next:
        """Say hello, then answer requests until the connection ends."""
        # The token the relay checked, to replace if it refuses it later.
        self._token = token
        payload = await self._async_payload()
        try:
            await self._async_send(
                ws,
                {
                    "type": "hello",
                    "protocol": PROTOCOL,
                    "integration": await self._async_version(),
                    "homeAssistant": HA_VERSION[:MAX_VERSION_CHARS],
                    **payload,
                },
            )
        except ClientError, ConnectionError, RuntimeError:
            # Closed right after it opened; the close code says why, if known.
            return self._after_close(ws)
        try:
            async with asyncio.timeout(WELCOME_TIMEOUT):
                while not await self._async_welcomed(ws):
                    pass
        except TimeoutError:
            self.last_error = "no_welcome"
            return _Next.BACKOFF
        except ConnectionError:
            return self._after_close(ws)

        self.state = RelayState.CONNECTED
        self._reached = True
        self.connected_at = dt_util.utcnow()
        self.last_error = None
        self._delete_issues()
        self._ws = ws
        self._sent = payload
        self._token_expiry = expires_at
        LOGGER.debug("Connected to the relay")
        # Send what changed while waiting for the welcome.
        self._update.async_schedule_call()
        if self._smarthome is not None:
            self._smarthome.async_on_relay_connected()

        keep_token = self.entry.async_create_background_task(
            self.hass, self._async_keep_token(ws), f"{DOMAIN} relay token"
        )
        try:
            async for message in ws:
                if message.type is WSMsgType.TEXT:
                    self._async_on_text(ws, message.data)
                elif message.type is WSMsgType.ERROR:
                    break
        finally:
            keep_token.cancel()
        return self._after_close(ws)

    async def _async_welcomed(self, ws: ClientWebSocketResponse) -> bool:
        """Read one message before the welcome; raise when the relay closes."""
        message = await ws.receive()
        if message.type in (
            WSMsgType.CLOSE,
            WSMsgType.CLOSING,
            WSMsgType.CLOSED,
            WSMsgType.ERROR,
        ):
            raise ConnectionError
        if message.type is not WSMsgType.TEXT:
            return False
        with suppress(ValueError):
            data = json.loads(message.data)
            return isinstance(data, dict) and data.get("type") == "welcome"
        return False

    def _after_close(self, ws: ClientWebSocketResponse) -> _Next:
        """Decide what follows the end of a connection."""
        code = ws.close_code
        self.last_close_code = code
        if self._auth_lost:
            self.last_error = "auth"
            return _Next.STOP
        if code == CLOSE_REPLACED:
            # Another Home Assistant on the same account took over: let it.
            LOGGER.warning(
                "Another Home Assistant took over control from /voice for this "
                "HyperNoesis account"
            )
            self._stop_for(ISSUE_RELAY_REPLACED)
            return _Next.STOP
        if code == CLOSE_DROPPED:
            LOGGER.warning("HyperNoesis disconnected control from /voice")
            self._stop_for(ISSUE_RELAY_DISCONNECTED)
            return _Next.STOP
        if code == CLOSE_UNAUTHORIZED:
            self._refused = self._token
            return _Next.RETRY
        if code in (CLOSE_PROTOCOL, CLOSE_OTHER_ACCOUNT):
            LOGGER.warning("The HyperNoesis relay closed the connection: %s", code)
        else:
            LOGGER.debug("The HyperNoesis relay closed the connection: %s", code)
        return _Next.BACKOFF

    async def _async_keep_token(self, ws: ClientWebSocketResponse) -> None:
        """Send a fresh token before the last one expires."""
        sent_at = time.time()
        while self._token is not None:
            token = self._token
            deadline = self._token_deadline(token, sent_at)
            lead = min(TOKEN_LEAD, max(0.0, deadline - time.time()) / 2)
            await asyncio.sleep(max(0.0, deadline - lead - time.time()))
            try:
                fresh = await self._async_token(token)
            except HyperNoesisAuthError:
                self._auth_lost = True
                await ws.close()
                return
            except HyperNoesisError:
                fresh = token
            if fresh == token:
                # The relay keeps the old one for a minute after it expires.
                await asyncio.sleep(TOKEN_RETRY)
                continue
            self._token_expiry = self._token_expires_at()
            try:
                await self._async_send(ws, {"type": "token", "token": fresh})
            except ClientError, ConnectionError, RuntimeError:
                return
            self._token = fresh
            sent_at = time.time()

    async def _async_token(self, refused: str | None) -> str:
        """Return a valid access token, replacing the refused one.

        A refresh that started finishes even if the connection ends meanwhile:
        cut off halfway, the new refresh token could be lost, and with it the
        sign-in.
        """
        task = self.hass.async_create_task(
            self._client.token(refused), f"{DOMAIN} relay token refresh"
        )
        # Read the outcome when nobody waits for it any more.
        task.add_done_callback(_outcome_read)
        return await asyncio.shield(task)

    def _token_deadline(self, token: str, sent_at: float) -> float:
        """Return when the relay stops taking a token."""
        relay_deadline = token_expiry(token) or sent_at + DEFAULT_TOKEN_LIFETIME
        if self._token_expiry is None:
            return relay_deadline
        return min(relay_deadline, self._token_expiry)

    @callback
    def _async_on_text(self, ws: ClientWebSocketResponse, text: str) -> None:
        """Answer a request of the relay; other messages are ignored."""
        try:
            message = json.loads(text)
        except ValueError:
            return
        if not isinstance(message, dict) or message.get("type") != "request":
            return
        request_id = message.get("id")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= MAX_ID_CHARS:
            return
        task = self.entry.async_create_background_task(
            self.hass,
            self._async_answer(ws, request_id, message),
            f"{DOMAIN} relay request",
        )
        self._requests.add(task)
        task.add_done_callback(self._requests.discard)

    async def _async_answer(
        self, ws: ClientWebSocketResponse, request_id: str, message: dict[str, Any]
    ) -> None:
        """Run one request and send its result or error."""
        response: dict[str, Any] = {"type": "response", "id": request_id}
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                response["result"] = await self._async_run_request(message)
        except RemoteToolError as err:
            response["error"] = _error(err.code, str(err))
        except TimeoutError:
            response["error"] = _error(CODE_TIMEOUT, "The home did not answer in time.")
        except Exception:
            LOGGER.exception("A request from /voice failed")
            response["error"] = _error(CODE_FAILED, "The request failed.")
        with suppress(ClientError, ConnectionError, RuntimeError):
            await self._async_send(ws, response)

    async def _async_run_request(self, message: dict[str, Any]) -> Any:
        """Run a tool call or a platform request and return its result."""
        method = message.get("method")
        if isinstance(method, str) and method in SMARTHOME_METHODS:
            return await self._async_run_smarthome(method, message.get("params"))
        if isinstance(method, str) and method in PLATFORM_METHODS:
            return await self._async_run_platform(method, message.get("params"))
        if method != "tool":
            raise RemoteToolError(CODE_UNKNOWN_METHOD, "Only tool calls are answered.")
        params = message.get("params")
        if not isinstance(params, dict):
            raise RemoteToolError(CODE_INVALID_REQUEST, "The request has no params.")
        name = params.get("name")
        args = params.get("args")
        if args is None:
            args = {}
        if not isinstance(name, str) or not isinstance(args, dict):
            raise RemoteToolError(
                CODE_INVALID_REQUEST, "A tool call needs a name and its args."
            )

        instance = await self._api.async_get_api_instance(self._llm_context())
        if not any(tool.name == name for tool in instance.tools):
            raise RemoteToolError(CODE_UNKNOWN_TOOL, f"There is no tool {name}.")
        try:
            result = await instance.async_call_tool(
                llm.ToolInput(tool_name=name, tool_args=args)
            )
        except RemoteToolError:
            raise
        except intent.MatchFailedError as err:
            raise RemoteToolError(CODE_NOT_FOUND, str(err)) from err
        except intent.InvalidSlotInfo as err:
            raise RemoteToolError(CODE_INVALID_ARGUMENTS, str(err)) from err
        except HomeAssistantError as err:
            raise RemoteToolError(CODE_FAILED, str(err)) from err
        except Exception as err:
            LOGGER.exception("A tool call from /voice failed")
            raise RemoteToolError(CODE_FAILED, "The tool failed.") from err

        tool_result = getattr(llm, "ToolResult", None)
        # Home Assistant 2026.12 wraps the data in a ToolResult.
        data = (
            result.data if tool_result and isinstance(result, tool_result) else result
        )
        encoded = json_dumps(data)
        if len(encoded.encode()) > MAX_RESULT_BYTES:
            raise RemoteToolError(CODE_TOO_LARGE, "The result is too large.")
        return json.loads(encoded)

    async def _async_run_platform(self, method: str, params: Any) -> dict[str, Any]:
        """Run a request of the HyperNoesis platform (the instance page)."""
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RemoteToolError(CODE_INVALID_REQUEST, "The request has no params.")
        try:
            return await async_handle_platform(
                self.hass, self.entry, method, params, self._async_schedule_update
            )
        except vol.Invalid as err:
            raise RemoteToolError(CODE_INVALID_ARGUMENTS, str(err)) from err
        except PlatformRequestError as err:
            raise RemoteToolError(err.code, str(err)) from err

    async def _async_run_smarthome(self, method: str, params: Any) -> dict[str, Any]:
        """Answer Alexa or Google Home, passed on by the HyperNoesis platform."""
        if self._smarthome is None:
            raise RemoteToolError(
                CODE_SMARTHOME_UNSUPPORTED, "Alexa and Google Home are off here."
            )
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise RemoteToolError(CODE_SMARTHOME_ERROR, "The request has no params.")
        try:
            result = await self._smarthome.async_handle(method, params)
        except SmartHomeRequestError as err:
            raise RemoteToolError(err.code, str(err)) from err
        encoded = json_dumps(result)
        if len(encoded.encode()) > MAX_SMARTHOME_RESULT_BYTES:
            raise RemoteToolError(CODE_SMARTHOME_ERROR, "The answer is too large.")
        return json.loads(encoded)

    async def _async_payload(self) -> dict[str, Any]:
        """Return the tools, the prompt and the language of the home."""
        instance = await self._api.async_get_api_instance(self._llm_context())
        payload = {
            "tools": format_tools(instance),
            "prompt": truncate_utf16(instance.api_prompt, MAX_PROMPT_CHARS),
            "language": self.hass.config.language[:MAX_LANGUAGE_CHARS],
        }
        # The relay closes a connection whose message is larger than its limit.
        while (
            len(json_dumps(payload).encode()) > MAX_MESSAGE_BYTES - MESSAGE_MARGIN_BYTES
            and payload["prompt"]
        ):
            payload["prompt"] = payload["prompt"][: len(payload["prompt"]) // 2]
        return payload

    async def _async_send_update(self) -> None:
        """Send the tools, prompt and language if they changed."""
        if (ws := self._ws) is None or ws.closed:
            return
        payload = await self._async_payload()
        if payload == self._sent:
            return
        self._sent = payload
        with suppress(ClientError, ConnectionError, RuntimeError):
            await self._async_send(ws, {"type": "update", **payload})

    @callback
    def _async_schedule_update(self) -> None:
        """Send the changes after a pause, together."""
        if self._ws is not None:
            self._update.async_schedule_call()

    @callback
    def _async_on_event(self, event: Event[Any]) -> None:
        """Check for changes after an event that can change the devices."""
        self._async_schedule_update()

    async def _async_send(
        self, ws: ClientWebSocketResponse, message: dict[str, Any]
    ) -> None:
        """Send one message; messages never interleave."""
        async with self._send_lock:
            await ws.send_str(json_dumps(message))

    async def _async_version(self) -> str:
        """Return the version of this integration."""
        integration = await async_get_integration(self.hass, DOMAIN)
        return str(integration.version or "0")[:MAX_VERSION_CHARS]

    def _llm_context(self) -> llm.LLMContext:
        """Return the context of a voice call from outside the house."""
        return llm.LLMContext(
            platform=DOMAIN,
            context=Context(),
            language=self.hass.config.language,
            assistant=conversation.DOMAIN,
            device_id=None,
        )

    def _stop_for(self, reason: str) -> None:
        """Stay stopped, also after a restart, until the options are saved."""
        self.hass.config_entries.async_update_entry(
            self.entry, options={**self.entry.options, CONF_RELAY_STOPPED: reason}
        )
        async_create_relay_issue(self.hass, self.entry.entry_id, reason)

    def _delete_issues(self) -> None:
        """Remove the issues once connected again."""
        async_delete_relay_issues(self.hass, self.entry.entry_id)


@callback
def async_create_relay_issue(hass: HomeAssistant, entry_id: str, reason: str) -> None:
    """Show why control from /voice stopped."""
    if reason not in (ISSUE_RELAY_REPLACED, ISSUE_RELAY_DISCONNECTED):
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        relay_issue_id(reason, entry_id),
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=reason,
    )


@callback
def async_delete_relay_issues(hass: HomeAssistant, entry_id: str) -> None:
    """Remove the relay repair issues of a config entry."""
    for key in (ISSUE_RELAY_REPLACED, ISSUE_RELAY_DISCONNECTED):
        ir.async_delete_issue(hass, DOMAIN, relay_issue_id(key, entry_id))


@callback
def _added_or_removed(event_data: Any) -> bool:
    """Return if a state change added or removed an entity."""
    return event_data["old_state"] is None or event_data["new_state"] is None


def _outcome_read(task: asyncio.Task[Any]) -> None:
    """Mark the outcome of a task as read, so a failure is not reported twice."""
    if not task.cancelled():
        task.exception()


def _error(code: str, message: str) -> dict[str, str]:
    """Return an error within the limits of the relay."""
    return {
        "code": code[:MAX_ID_CHARS],
        "message": truncate_utf16(message, MAX_ERROR_MESSAGE_CHARS),
    }
