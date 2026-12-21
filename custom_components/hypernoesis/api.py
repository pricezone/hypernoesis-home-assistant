"""Client for the HyperNoesis assist API.

Requests go through the shared aiohttp session of Home Assistant. Tokens,
prompts, transcripts and device lists are never logged.
"""

import codecs
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable
from dataclasses import dataclass
from http import HTTPStatus
import json
from typing import Any

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, FormData

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import OAuth2TokenRequestReauthError
from homeassistant.helpers import issue_registry as ir

from .const import API_PATH, DOMAIN, ISSUE_NO_CREDITS, LOGGER, WEBSITE_URL

REQUEST_TIMEOUT = ClientTimeout(total=20)
STT_TIMEOUT = ClientTimeout(total=60, connect=15)
# Streams have no total limit, only a limit on the wait for the next bytes.
STREAM_TIMEOUT = ClientTimeout(total=None, connect=15, sock_read=60)

CODE_UNAUTHORIZED = "error.unauthorized"
CODE_FORBIDDEN = "error.forbidden"
CODE_NO_CREDITS = "error.insufficientCredits"
CODE_DAILY_LIMIT = "error.dailyLimit"
CODE_RATE_LIMIT = "error.rateLimit"


class HyperNoesisError(Exception):
    """A request to HyperNoesis failed."""

    def __init__(self, code: str | None = None) -> None:
        """Initialize the error with the code the server sent, if any."""
        super().__init__(code or "unknown")
        self.code = code


class HyperNoesisAuthError(HyperNoesisError):
    """The connection to the account is gone: sign in again."""


class HyperNoesisNoCreditsError(HyperNoesisError):
    """The account has no credits left."""


class HyperNoesisDailyLimitError(HyperNoesisError):
    """The daily limit of the account is reached."""


class HyperNoesisRateLimitError(HyperNoesisError):
    """Too many requests in a short time."""


@dataclass(frozen=True, slots=True)
class Account:
    """The account behind the connection, from /me."""

    user_id: str
    name: str
    credits: float
    daily_limit: float
    used_today: float


@dataclass(frozen=True, slots=True)
class Voice:
    """A voice for text to speech."""

    voice_id: str
    name: str


def error_from_code(code: str | None, status: int | None = None) -> HyperNoesisError:
    """Return the typed error for an error code or HTTP status."""
    if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN) or code in (
        CODE_UNAUTHORIZED,
        CODE_FORBIDDEN,
    ):
        return HyperNoesisAuthError(code)
    if status == HTTPStatus.PAYMENT_REQUIRED or code == CODE_NO_CREDITS:
        return HyperNoesisNoCreditsError(code)
    if code == CODE_DAILY_LIMIT:
        return HyperNoesisDailyLimitError(code)
    if status == HTTPStatus.TOO_MANY_REQUESTS or code == CODE_RATE_LIMIT:
        return HyperNoesisRateLimitError(code)
    return HyperNoesisError(code or (f"http_{status}" if status else None))


async def iter_sse_events(
    chunks: AsyncIterable[bytes],
) -> AsyncGenerator[dict[str, Any]]:
    """Parse server-sent events into JSON objects.

    Chunks may end anywhere, also inside a multi-byte character. Lines other
    than data lines and events that are not JSON objects are skipped.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buffer = ""
    async for chunk in chunks:
        buffer = (buffer + decoder.decode(chunk)).replace("\r\n", "\n")
        while "\n\n" in buffer:
            block, buffer = buffer.split("\n\n", 1)
            if (event := _parse_sse_block(block)) is not None:
                yield event
    buffer = (buffer + decoder.decode(b"", final=True)).replace("\r\n", "\n")
    if (event := _parse_sse_block(buffer)) is not None:
        yield event


def _parse_sse_block(block: str) -> dict[str, Any] | None:
    """Return the JSON object of one event block, if it holds one."""
    data = [
        line[5:].removeprefix(" ")
        for line in block.split("\n")
        if line.startswith("data:")
    ]
    if not data:
        return None
    try:
        event = json.loads("\n".join(data))
    except ValueError:
        return None
    if not isinstance(event, dict) or not isinstance(event.get("type"), str):
        return None
    return event


class HyperNoesisClient:
    """Client for the assist API of one account."""

    def __init__(
        self,
        hass: HomeAssistant,
        session: ClientSession,
        base_url: str,
        get_token: Callable[[], Awaitable[str]],
        entry: ConfigEntry | None = None,
    ) -> None:
        """Initialize the client.

        With an entry, a refused token starts reauth and running out of
        credits shows a repair issue.
        """
        self._hass = hass
        self._session = session
        self._api_url = f"{base_url.rstrip('/')}{API_PATH}"
        self._get_token = get_token
        self._entry = entry

    async def me(self) -> Account:
        """Return the account, its credits and its use today."""
        data = await self._json("GET", "/me")
        try:
            user = data["user"]
            account = Account(
                user_id=str(user["id"]),
                name=str(user.get("name") or ""),
                credits=float(data["credits"]),
                daily_limit=float(data.get("dailyLimit") or 0),
                used_today=float(data.get("usedToday") or 0),
            )
        except (KeyError, TypeError, ValueError) as err:
            raise HyperNoesisError("invalid_response") from err
        if account.credits > 0:
            self._async_delete_no_credits_issue()
        return account

    async def voices(self) -> list[Voice]:
        """Return the voices, the default one first."""
        data = await self._json("GET", "/voices")
        voices = data.get("voices")
        if not isinstance(voices, list):
            raise HyperNoesisError("invalid_response")
        return [
            Voice(voice_id=str(voice["id"]), name=str(voice.get("name") or voice["id"]))
            for voice in voices
            if isinstance(voice, dict) and voice.get("id")
        ]

    async def converse(self, body: dict[str, Any]) -> AsyncGenerator[dict[str, Any]]:
        """Send a conversation and yield the events of the answer.

        An error event raises the matching error.
        """
        response = await self._request(
            "POST", "/conversation", client_timeout=STREAM_TIMEOUT, json=body
        )
        try:
            async for event in iter_sse_events(response.content.iter_any()):
                if event["type"] == "error":
                    code = event.get("code")
                    raise self._async_handle_error(
                        error_from_code(code if isinstance(code, str) else None)
                    )
                yield event
        except (ClientError, TimeoutError) as err:
            raise HyperNoesisError("connection") from err
        finally:
            response.release()

    async def transcribe(self, audio: bytes, language: str, keyterms: list[str]) -> str:
        """Return the text spoken in raw 16 kHz 16-bit mono PCM audio."""
        form = FormData()
        form.add_field(
            "audio",
            audio,
            filename="audio.pcm",
            content_type="application/octet-stream",
        )
        form.add_field("language", language)
        form.add_field("keyterms", json.dumps(keyterms, ensure_ascii=False))
        data = await self._json("POST", "/stt", client_timeout=STT_TIMEOUT, data=form)
        text = data.get("text")
        return text.strip() if isinstance(text, str) else ""

    async def speak(
        self, text: str, language: str | None, voice: str | None
    ) -> AsyncGenerator[bytes]:
        """Yield MP3 audio of the text as it arrives."""
        body: dict[str, Any] = {"text": text}
        if language:
            body["language"] = language
        if voice:
            body["voice"] = voice
        response = await self._request(
            "POST", "/tts", client_timeout=STREAM_TIMEOUT, json=body
        )
        try:
            async for chunk in response.content.iter_any():
                yield chunk
        except (ClientError, TimeoutError) as err:
            raise HyperNoesisError("connection") from err
        finally:
            response.release()

    async def _json(
        self,
        method: str,
        path: str,
        *,
        client_timeout: ClientTimeout = REQUEST_TIMEOUT,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Make a request and return its JSON object."""
        response = await self._request(
            method, path, client_timeout=client_timeout, **kwargs
        )
        try:
            data = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError) as err:
            raise HyperNoesisError("invalid_response") from err
        finally:
            response.release()
        if not isinstance(data, dict):
            raise HyperNoesisError("invalid_response")
        return data

    async def _request(
        self, method: str, path: str, *, client_timeout: ClientTimeout, **kwargs: Any
    ) -> ClientResponse:
        """Make a request, return the response or raise a typed error."""
        try:
            token = await self._get_token()
        except OAuth2TokenRequestReauthError as err:
            raise self._async_handle_error(
                HyperNoesisAuthError("invalid_grant")
            ) from err
        except (ClientError, TimeoutError) as err:
            # Includes token endpoint failures that are worth a retry.
            raise HyperNoesisError("connection") from err

        try:
            response = await self._session.request(
                method,
                f"{self._api_url}{path}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=client_timeout,
                **kwargs,
            )
        except (ClientError, TimeoutError) as err:
            raise HyperNoesisError("connection") from err

        if response.status >= 400:
            code: str | None = None
            try:
                data = await response.json(content_type=None)
            except ClientError, TimeoutError, ValueError:
                data = None
            finally:
                response.release()
            if isinstance(data, dict) and isinstance(data.get("code"), str):
                code = data["code"]
            LOGGER.debug("Request to %s failed: %s %s", path, response.status, code)
            raise self._async_handle_error(error_from_code(code, response.status))

        if path != "/me":
            self._async_delete_no_credits_issue()
        return response

    def _async_handle_error(self, error: HyperNoesisError) -> HyperNoesisError:
        """Start reauth or show the repair issue that the error calls for."""
        if self._entry is None:
            return error
        if isinstance(error, HyperNoesisAuthError):
            self._entry.async_start_reauth(self._hass)
        elif isinstance(error, HyperNoesisNoCreditsError):
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                ISSUE_NO_CREDITS,
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_CREDITS,
                learn_more_url=WEBSITE_URL,
            )
        return error

    def _async_delete_no_credits_issue(self) -> None:
        """Remove the repair issue once requests work again."""
        if self._entry is not None:
            ir.async_delete_issue(self._hass, DOMAIN, ISSUE_NO_CREDITS)
