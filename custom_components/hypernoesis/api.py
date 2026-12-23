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
from urllib.parse import quote

from aiohttp import ClientError, ClientResponse, ClientSession, ClientTimeout, FormData

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import OAuth2TokenRequestReauthError
from homeassistant.helpers import issue_registry as ir

from .const import API_PATH, DOMAIN, ISSUE_NO_CREDITS, LOGGER, WEBSITE_URL

REQUEST_TIMEOUT = ClientTimeout(total=20)
STT_TIMEOUT = ClientTimeout(total=60, connect=15)
# Within the ten seconds Home Assistant gives its own Alexa reports.
SMARTHOME_TIMEOUT = ClientTimeout(total=10)
# Streams have no total limit, only a limit on the wait for the next bytes.
STREAM_TIMEOUT = ClientTimeout(total=None, connect=15, sock_read=60)

CODE_UNAUTHORIZED = "error.unauthorized"
CODE_FORBIDDEN = "error.forbidden"
CODE_NO_CREDITS = "error.insufficientCredits"
CODE_DAILY_LIMIT = "error.dailyLimit"
CODE_RATE_LIMIT = "error.rateLimit"

# Requests that cost credits: one that works shows the credits are back.
PAID_PATHS = frozenset({"/conversation", "/stt", "/tts"})

# Returns a valid access token. Given the token the server just refused, it
# replaces that token first.
type TokenGetter = Callable[[str | None], Awaitable[str]]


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
    # The account's Home Control instance, and whether its backups are on.
    home_control_instance: str | None = None
    home_control_backups: bool = False
    # Whether someone who reaches this home linked Alexa or Google Home.
    smart_home_alexa: bool = False
    smart_home_google: bool = False


@dataclass(frozen=True, slots=True)
class StoredBackup:
    """A backup kept by HyperNoesis, with the metadata Home Assistant sent."""

    backup_id: str
    metadata: dict[str, Any]


@dataclass(frozen=True, slots=True)
class Voice:
    """A voice for text to speech."""

    voice_id: str
    name: str


def _home_control(value: Any) -> tuple[str | None, bool]:
    """Return the Home Control instance /me names, and whether its backups are on."""
    if not isinstance(value, dict) or not isinstance(value.get("instanceId"), str):
        return None, False
    return value["instanceId"], value.get("backups") is True


def _smart_home(value: Any) -> tuple[bool, bool]:
    """Return whether /me says Alexa and Google Home are linked; missing is no."""
    if not isinstance(value, dict):
        return False, False
    return value.get("alexa") is True, value.get("google") is True


def _url(data: dict[str, Any], key: str) -> str:
    """Return an https address from an answer."""
    url = data.get(key)
    if not isinstance(url, str) or not url.startswith("https://"):
        raise HyperNoesisError("invalid_response")
    return url


def no_credits_issue_id(entry_id: str) -> str:
    """Return the id of the no-credits repair issue of a config entry."""
    return f"{ISSUE_NO_CREDITS}_{entry_id}"


def error_from_code(code: str | None, status: int | None = None) -> HyperNoesisError:
    """Return the typed error for an error code or HTTP status.

    Only the codes of our server mean a lost sign-in or no credits. A bare
    401, 402 or 403 can come from a proxy or a firewall in between.
    """
    if code in (CODE_UNAUTHORIZED, CODE_FORBIDDEN):
        return HyperNoesisAuthError(code)
    if code == CODE_NO_CREDITS:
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
        get_token: TokenGetter,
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
        home_control, backups = _home_control(data.get("homeControl"))
        alexa, google = _smart_home(data.get("smartHome"))
        try:
            user = data["user"]
            account = Account(
                user_id=str(user["id"]),
                name=str(user.get("name") or ""),
                credits=float(data["credits"]),
                daily_limit=float(data.get("dailyLimit") or 0),
                used_today=float(data.get("usedToday") or 0),
                home_control_instance=home_control,
                home_control_backups=backups,
                smart_home_alexa=alexa,
                smart_home_google=google,
            )
        except (KeyError, TypeError, ValueError) as err:
            raise HyperNoesisError("invalid_response") from err
        if account.credits > 0:
            self._async_delete_no_credits_issue()
        else:
            self._async_create_no_credits_issue()
        return account

    def url(self, path: str) -> str:
        """Return the address of a path of the assist API."""
        return f"{self._api_url}{path}"

    async def smarthome_report(
        self, path: str, body: dict[str, Any]
    ) -> tuple[int, dict[str, Any] | None]:
        """Send a report for Alexa or Google Home; return the status and answer.

        The caller reads the answer: Amazon's own error codes come inside it.
        """
        response = await self._request(
            "POST",
            path,
            client_timeout=SMARTHOME_TIMEOUT,
            json_body=body,
            check_status=False,
        )
        try:
            data = await response.json(content_type=None)
        except ClientError, TimeoutError, ValueError:
            data = None
        finally:
            response.release()
        return response.status, data if isinstance(data, dict) else None

    async def backups(self) -> list[StoredBackup]:
        """Return the backups HyperNoesis keeps for this account."""
        data = await self._json("GET", "/backups")
        backups = data.get("backups")
        if not isinstance(backups, list):
            raise HyperNoesisError("invalid_response")
        return [
            StoredBackup(backup_id=str(backup["backupId"]), metadata=backup["metadata"])
            for backup in backups
            if isinstance(backup, dict)
            and backup.get("backupId")
            and isinstance(backup.get("metadata"), dict)
        ]

    async def backup_upload_url(
        self, backup_id: str, size: int, md5: str, metadata: dict[str, Any]
    ) -> str:
        """Return where to send a backup of this size and MD5 (base64)."""
        data = await self._json(
            "POST",
            "/backups",
            json_body={
                "backupId": backup_id,
                "size": size,
                "md5": md5,
                "metadata": metadata,
            },
        )
        return _url(data, "uploadUrl")

    async def backup_complete(self, backup_id: str) -> None:
        """Tell HyperNoesis the backup was sent in full."""
        await self._json("POST", f"/backups/{quote(backup_id, safe='')}/complete")

    async def backup_download_url(self, backup_id: str) -> str:
        """Return where to fetch a backup from."""
        data = await self._json("GET", f"/backups/{quote(backup_id, safe='')}")
        return _url(data, "downloadUrl")

    async def backup_delete(self, backup_id: str) -> None:
        """Delete a backup HyperNoesis keeps."""
        await self._json("DELETE", f"/backups/{quote(backup_id, safe='')}")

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

        An error event raises the matching error, and so does an answer that
        stops without a done event: it is not complete.
        """
        response = await self._request(
            "POST", "/conversation", client_timeout=STREAM_TIMEOUT, json_body=body
        )
        done = False
        try:
            async for event in iter_sse_events(response.content.iter_any()):
                if event["type"] == "error":
                    code = event.get("code")
                    raise self._async_handle_error(
                        error_from_code(code if isinstance(code, str) else None)
                    )
                done = done or event["type"] == "done"
                yield event
        except (ClientError, TimeoutError) as err:
            raise HyperNoesisError("connection") from err
        finally:
            response.release()
        if not done:
            raise HyperNoesisError("connection")

    async def transcribe(self, audio: bytes, language: str, keyterms: list[str]) -> str:
        """Return the text spoken in raw 16 kHz 16-bit mono PCM audio."""

        def form() -> FormData:
            # A form can be sent only once, so a retry needs a new one.
            form = FormData()
            form.add_field(
                "audio",
                audio,
                filename="audio.pcm",
                content_type="application/octet-stream",
            )
            form.add_field("language", language)
            form.add_field("keyterms", json.dumps(keyterms, ensure_ascii=False))
            return form

        data = await self._json("POST", "/stt", client_timeout=STT_TIMEOUT, form=form)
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
            "POST", "/tts", client_timeout=STREAM_TIMEOUT, json_body=body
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
        self,
        method: str,
        path: str,
        *,
        client_timeout: ClientTimeout,
        json_body: Any = None,
        form: Callable[[], FormData] | None = None,
        check_status: bool = True,
    ) -> ClientResponse:
        """Make a request, return the response or raise a typed error.

        Without check_status, a response with an error status is returned too.
        """
        token = await self._token(None)
        response = await self._send(
            method,
            path,
            token,
            client_timeout=client_timeout,
            json_body=json_body,
            form=form,
        )
        if response.status == HTTPStatus.UNAUTHORIZED:
            # The server can refuse a token before it expires, for example
            # after a restart: replace it once before asking to sign in again.
            response.release()
            token = await self._token(token)
            response = await self._send(
                method,
                path,
                token,
                client_timeout=client_timeout,
                json_body=json_body,
                form=form,
            )

        if response.status >= 400 and check_status:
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

        if path in PAID_PATHS:
            self._async_delete_no_credits_issue()
        return response

    async def token(self, refused: str | None = None) -> str:
        """Return a valid access token, replacing the one given first.

        Raises HyperNoesisAuthError, and starts reauth, when the sign-in is
        gone; HyperNoesisError when the token could not be refreshed now.
        """
        return await self._token(refused)

    async def _token(self, refused: str | None) -> str:
        """Return a valid access token, replacing the one that was refused."""
        try:
            return await self._get_token(refused)
        except OAuth2TokenRequestReauthError as err:
            raise self._async_handle_error(
                HyperNoesisAuthError("invalid_grant")
            ) from err
        except (ClientError, TimeoutError) as err:
            # Includes token endpoint failures that are worth a retry.
            raise HyperNoesisError("connection") from err

    async def _send(
        self,
        method: str,
        path: str,
        token: str,
        *,
        client_timeout: ClientTimeout,
        json_body: Any,
        form: Callable[[], FormData] | None,
    ) -> ClientResponse:
        """Send one request with the token."""
        try:
            return await self._session.request(
                method,
                f"{self._api_url}{path}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=client_timeout,
                json=json_body,
                data=form() if form is not None else None,
            )
        except (ClientError, TimeoutError) as err:
            raise HyperNoesisError("connection") from err

    def _async_handle_error(self, error: HyperNoesisError) -> HyperNoesisError:
        """Start reauth or show the repair issue that the error calls for."""
        if self._entry is None:
            return error
        if isinstance(error, HyperNoesisAuthError):
            self._entry.async_start_reauth(self._hass)
        elif isinstance(error, HyperNoesisNoCreditsError):
            self._async_create_no_credits_issue()
        return error

    def _async_create_no_credits_issue(self) -> None:
        """Show that the credits have run out."""
        if self._entry is not None:
            ir.async_create_issue(
                self._hass,
                DOMAIN,
                no_credits_issue_id(self._entry.entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_NO_CREDITS,
                learn_more_url=WEBSITE_URL,
            )

    def _async_delete_no_credits_issue(self) -> None:
        """Remove the repair issue once the credits are back."""
        if self._entry is not None:
            ir.async_delete_issue(
                self._hass, DOMAIN, no_credits_issue_id(self._entry.entry_id)
            )
