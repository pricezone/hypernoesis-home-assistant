"""Tests for the API client and the event stream parser."""

from collections.abc import AsyncIterator
from typing import Any

from aiohttp import ClientError
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hypernoesis.api import (
    HyperNoesisAuthError,
    HyperNoesisClient,
    HyperNoesisDailyLimitError,
    HyperNoesisError,
    HyperNoesisNoCreditsError,
    HyperNoesisRateLimitError,
    error_from_code,
    iter_sse_events,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import json_bytes

from .conftest import API_URL, BASE_URL, ME, ResponseQueue, sse


async def _chunks(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


async def _events(*chunks: bytes) -> list[dict[str, Any]]:
    return [event async for event in iter_sse_events(_chunks(*chunks))]


async def test_sse_split_anywhere() -> None:
    """Events split at every byte, also inside Greek letters, parse the same."""
    stream = sse(
        {"type": "text", "text": "Καλησπέρα, "},
        {"type": "text", "text": "τι κάνεις;"},
        {"type": "done", "reason": "stop"},
    )
    expected = await _events(stream)
    assert [event.get("text") for event in expected] == [
        "Καλησπέρα, ",
        "τι κάνεις;",
        None,
    ]
    assert await _events(*(stream[i : i + 1] for i in range(len(stream)))) == expected
    for cut in range(1, len(stream)):
        assert await _events(stream[:cut], stream[cut:]) == expected


async def test_sse_tolerates_unknown_and_malformed() -> None:
    """Comments, other fields, bad JSON and unknown events are handled."""
    events = await _events(
        b": keep-alive\r\n\r\n",
        b'event: message\r\nid: 7\r\ndata: {"type":"text","text":"a","extra":1}\r\n\r\n',
        b"data: not json\n\n",
        b"data: [1, 2]\n\n",
        b'data: {"no_type": true}\n\n',
        b'data: {"type":"future_event","x":1}\n\n',
        b'data: {"type":"done","reason":"stop"}',  # no blank line at the end
    )
    assert events == [
        {"type": "text", "text": "a", "extra": 1},
        {"type": "future_event", "x": 1},
        {"type": "done", "reason": "stop"},
    ]


@pytest.mark.parametrize(
    ("code", "status", "error"),
    [
        ("error.unauthorized", 401, HyperNoesisAuthError),
        ("error.forbidden", 403, HyperNoesisAuthError),
        # A proxy, a firewall or the host can answer these without our code.
        (None, 401, HyperNoesisError),
        (None, 403, HyperNoesisError),
        (None, 402, HyperNoesisError),
        ("error.insufficientCredits", 402, HyperNoesisNoCreditsError),
        ("error.insufficientCredits", None, HyperNoesisNoCreditsError),
        ("error.dailyLimit", 429, HyperNoesisDailyLimitError),
        ("error.rateLimit", 429, HyperNoesisRateLimitError),
        (None, 429, HyperNoesisRateLimitError),
        ("error.tooLarge", 413, HyperNoesisError),
        (None, 500, HyperNoesisError),
        ("error.general", 502, HyperNoesisError),
    ],
)
def test_error_from_code(
    code: str | None, status: int | None, error: type[HyperNoesisError]
) -> None:
    """Codes and statuses map to typed errors."""
    assert type(error_from_code(code, status)) is error


async def _token(refused: str | None) -> str:
    return "secret-token"


class Tokens:
    """Hand out tokens and replace the one the server refused."""

    def __init__(self) -> None:
        """Initialize with the first token."""
        self.current = "token-1"
        self.refused: list[str] = []

    async def __call__(self, refused: str | None) -> str:
        """Return the current token, a new one after a refusal."""
        if refused is not None:
            self.refused.append(refused)
            if refused == self.current:
                self.current = f"token-{len(self.refused) + 1}"
        return self.current


async def test_client_requests(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The client sends the token and parses the answers."""
    aioclient_mock.get(f"{API_URL}/me", json=ME)
    aioclient_mock.get(
        f"{API_URL}/voices",
        json={"voices": [{"id": "v1", "name": "One"}, {"id": "v2"}, {"name": "x"}]},
    )
    client = HyperNoesisClient(
        hass, async_get_clientsession(hass), BASE_URL + "/", _token
    )
    account = await client.me()
    assert account.user_id == "user-1"
    assert account.credits == 1234.5
    assert account.used_today == 12
    voices = await client.voices()
    assert [(voice.voice_id, voice.name) for voice in voices] == [
        ("v1", "One"),
        ("v2", "v2"),
    ]
    assert aioclient_mock.mock_calls[0][3]["Authorization"] == "Bearer secret-token"


async def test_client_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Failures become typed errors."""
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, _token)
    aioclient_mock.get(
        f"{API_URL}/me", status=429, json={"code": "error.dailyLimit", "message": "x"}
    )
    with pytest.raises(HyperNoesisDailyLimitError):
        await client.me()

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_URL}/me", exc=ClientError())
    with pytest.raises(HyperNoesisError, match="connection"):
        await client.me()

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{API_URL}/me", json={"user": {}})
    with pytest.raises(HyperNoesisError, match="invalid_response"):
        await client.me()


async def test_converse_error_event(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An error event in the stream raises the matching error."""
    queue = ResponseQueue()
    queue.add(
        sse(
            {"type": "text", "text": "Hi"},
            {"type": "error", "code": "error.insufficientCredits"},
        )
    )
    aioclient_mock.post(f"{API_URL}/conversation", side_effect=queue)
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, _token)
    events: list[dict[str, Any]] = []

    async def read() -> None:
        async for event in client.converse({"messages": []}):
            events.append(event)  # noqa: PERF401

    with pytest.raises(HyperNoesisNoCreditsError):
        await read()
    assert events == [{"type": "text", "text": "Hi"}]


async def test_converse_without_done(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An answer that stops without a done event is not complete."""
    queue = ResponseQueue()
    queue.add(sse({"type": "text", "text": "Half an"}, done=False))
    aioclient_mock.post(f"{API_URL}/conversation", side_effect=queue)
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, _token)

    async def read() -> None:
        async for _event in client.converse({"messages": []}):
            pass

    with pytest.raises(HyperNoesisError, match="connection"):
        await read()


def _authorizations(aioclient_mock: AiohttpClientMocker) -> list[str]:
    return [headers["Authorization"] for *_, headers in aioclient_mock.mock_calls]


async def test_refused_token_replaced_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A refused token is replaced and the request sent again, once."""
    queue = ResponseQueue()
    queue.add(b'{"code":"error.unauthorized"}', status=401)
    queue.add(json_bytes(ME))
    aioclient_mock.get(f"{API_URL}/me", side_effect=queue)
    tokens = Tokens()
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, tokens)

    account = await client.me()

    assert account.user_id == "user-1"
    assert tokens.refused == ["token-1"]
    assert _authorizations(aioclient_mock) == ["Bearer token-1", "Bearer token-2"]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b'{"code":"error.unauthorized"}', HyperNoesisAuthError),
        (b"<html>Unauthorized</html>", HyperNoesisError),
    ],
)
async def test_refused_twice(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    body: bytes,
    error: type[HyperNoesisError],
) -> None:
    """A second refusal is final; only our own code means a lost sign-in."""
    queue = ResponseQueue()
    queue.add(body, status=401)
    queue.add(body, status=401)
    aioclient_mock.get(f"{API_URL}/me", side_effect=queue)
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, Tokens())

    with pytest.raises(HyperNoesisError) as err:
        await client.me()

    assert type(err.value) is error
    assert len(aioclient_mock.mock_calls) == 2


async def test_refused_audio_sent_again(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Speech to text sends a new form after a refused token."""
    queue = ResponseQueue()
    queue.add(b'{"code":"error.unauthorized"}', status=401)
    queue.add(b'{"text":"ok"}')
    aioclient_mock.post(f"{API_URL}/stt", side_effect=queue)
    client = HyperNoesisClient(hass, async_get_clientsession(hass), BASE_URL, Tokens())

    assert await client.transcribe(b"\x00\x01", "el", []) == "ok"
    first, second = queue.requests
    assert first is not second
