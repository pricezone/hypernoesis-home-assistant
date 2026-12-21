"""Tests for the HyperNoesis Voice text to speech."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.hypernoesis.const import CONF_VOICE, DOMAIN
from custom_components.hypernoesis.tts import HyperNoesisTextToSpeechEntity, _group
from homeassistant.components import tts
from homeassistant.components.tts import TTSAudioRequest, Voice
from homeassistant.components.tts.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import API_URL, ChunkedResponse
from .test_sentences import _frame, _id3


def _frame_for(text: str) -> bytes:
    """Return the MP3 frame the server sends for a text."""
    return _frame(sum(text.encode()) % 256)


def _audio(text: str) -> bytes:
    """Return the MP3 the server sends for a text."""
    return _id3() + _frame_for(text)


class SpeakServer:
    """Answer speech requests and keep what was asked."""

    def __init__(self) -> None:
        """Initialize the server."""
        self.requests: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.gated_text: str | None = None
        self.status = 200
        self.code = "error.insufficientCredits"

    async def __call__(
        self, method: str, url: URL, data: Any
    ) -> AiohttpClientMockResponse:
        """Return the audio of the next sentence."""
        self.requests.append(data)
        if self.status != 200:
            return AiohttpClientMockResponse(
                method,
                url,
                status=self.status,
                json={"code": self.code},
            )
        audio = _audio(data["text"])
        if data["text"] == self.gated_text and self.gate is not None:
            return GatedResponse(method, url, [audio[:100], audio[100:]], self.gate)
        return ChunkedResponse(method, url, [audio])

    @property
    def texts(self) -> list[str]:
        """Return the texts that were spoken."""
        return [request["text"] for request in self.requests]


class GatedStream:
    """A body whose second chunk waits for a signal."""

    def __init__(self, chunks: list[bytes], gate: asyncio.Event) -> None:
        """Initialize the stream."""
        self._chunks = chunks
        self._gate = gate

    async def iter_any(self) -> AsyncIterator[bytes]:
        """Yield the first chunk, wait, then the rest."""
        yield self._chunks[0]
        await self._gate.wait()
        for chunk in self._chunks[1:]:
            yield chunk


class GatedResponse(ChunkedResponse):
    """A response whose body pauses after the first chunk."""

    def __init__(
        self, method: str, url: URL, chunks: list[bytes], gate: asyncio.Event
    ) -> None:
        """Initialize the response."""
        super().__init__(method, url, chunks)
        self._gate = gate

    @property
    def content(self) -> GatedStream:  # type: ignore[override]
        """Return the gated body."""
        return GatedStream(self._chunks, self._gate)


@pytest.fixture
def speak_server(aioclient_mock: AiohttpClientMocker) -> SpeakServer:
    """Mock the speech endpoint."""
    server = SpeakServer()
    aioclient_mock.post(f"{API_URL}/tts", side_effect=server)
    return server


def _entity(hass: HomeAssistant) -> HyperNoesisTextToSpeechEntity:
    entity = hass.data[DATA_COMPONENT].get_entity("tts.hypernoesis_text_to_speech")
    assert isinstance(entity, HyperNoesisTextToSpeechEntity)
    return entity


async def _message(*parts: str) -> AsyncGenerator[str]:
    for part in parts:
        yield part


async def _collect(gen: AsyncGenerator[bytes]) -> bytes:
    return b"".join([chunk async for chunk in gen])


@pytest.mark.usefixtures("setup_integration")
async def test_voices(hass: HomeAssistant) -> None:
    """The voices come from the server and the first is the default."""
    entity = _entity(hass)
    assert entity.async_get_supported_voices("el") == [
        Voice("voice-1", "Νοή"),
        Voice("voice-2", "Ada"),
    ]
    assert entity.default_options == {CONF_VOICE: "voice-1"}
    assert entity.supported_languages == ["el", "en"]


@pytest.mark.parametrize("entry_options", [{CONF_VOICE: "voice-2"}])
@pytest.mark.usefixtures("setup_integration")
async def test_voice_option(hass: HomeAssistant) -> None:
    """The voice chosen in the options is the default."""
    assert _entity(hass).default_options == {CONF_VOICE: "voice-2"}


@pytest.mark.parametrize("entry_options", [{CONF_VOICE: "voice-gone"}])
@pytest.mark.usefixtures("setup_integration")
async def test_voice_option_gone(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A chosen voice the server no longer offers falls back to the first."""
    assert _entity(hass).default_options == {CONF_VOICE: "voice-1"}
    # The entity is set up by the fixture, before the test itself.
    messages = [record.getMessage() for record in caplog.get_records("setup")]
    assert any("no longer offered" in message for message in messages)


def test_group_counts_utf16() -> None:
    """Pieces stay within the limit in UTF-16 code units."""
    assert _group(["😀😀.", "😀."], max_chars=9) == ["😀😀. 😀."]
    assert _group(["😀😀.", "😀."], max_chars=8) == ["😀😀.", "😀."]


@pytest.mark.usefixtures("setup_integration")
async def test_stream_message_fails(
    hass: HomeAssistant, speak_server: SpeakServer
) -> None:
    """A failing text stream ends the speech after what was complete."""

    async def message() -> AsyncGenerator[str]:
        yield "Hello there. "
        await asyncio.sleep(0)
        raise ValueError("broken")

    response = await _entity(hass).async_stream_tts_audio(
        TTSAudioRequest(language="en", options={}, message_gen=message())
    )

    async with asyncio.timeout(5):
        audio = await _collect(response.data_gen)
    assert audio == _audio("Hello there.")


@pytest.mark.usefixtures("setup_integration")
async def test_get_tts_audio(hass: HomeAssistant, speak_server: SpeakServer) -> None:
    """A whole message is spoken in one request."""
    extension, audio = await _entity(hass).async_get_tts_audio(
        "Γεια σου! Τι κάνεις;", "el", {CONF_VOICE: "voice-1"}
    )

    assert extension == "mp3"
    assert audio == _audio("Γεια σου! Τι κάνεις;")
    assert speak_server.requests == [
        {"text": "Γεια σου! Τι κάνεις;", "language": "el", "voice": "voice-1"}
    ]


@pytest.mark.usefixtures("setup_integration")
async def test_stream(hass: HomeAssistant, speak_server: SpeakServer) -> None:
    """Streamed text is spoken sentence by sentence as one MP3 stream."""
    response = await _entity(hass).async_stream_tts_audio(
        TTSAudioRequest(
            language="el",
            options={CONF_VOICE: "voice-2"},
            message_gen=_message(
                "Γεια σου", "! Τι ", "κάνεις; Έξω έχει 3", ".5 βαθμούς, π.χ. ", "κρύο."
            ),
        )
    )

    audio = await _collect(response.data_gen)

    assert response.extension == "mp3"
    assert speak_server.texts == [
        "Γεια σου!",
        "Τι κάνεις;",
        "Έξω έχει 3.5 βαθμούς, π.χ. κρύο.",
    ]
    assert {request["voice"] for request in speak_server.requests} == {"voice-2"}
    # Only the first piece keeps its ID3 tag, so the pieces play as one stream.
    assert audio == b"".join(
        [_id3(), *(_frame_for(text) for text in speak_server.texts)]
    )


@pytest.mark.usefixtures("setup_integration")
async def test_stream_first_sentence_early(
    hass: HomeAssistant, speak_server: SpeakServer
) -> None:
    """The first sentence is spoken before the rest of the text exists."""
    more_text = asyncio.Event()

    async def message() -> AsyncGenerator[str]:
        yield "Hello there. And"
        await more_text.wait()
        yield " goodbye."

    response = await _entity(hass).async_stream_tts_audio(
        TTSAudioRequest(language="en", options={}, message_gen=message())
    )
    data = response.data_gen

    async with asyncio.timeout(5):
        first = await anext(data)
    assert first.startswith(b"ID3")
    assert speak_server.texts == ["Hello there."]

    more_text.set()
    await _collect(data)
    assert speak_server.texts == ["Hello there.", "And goodbye."]


@pytest.mark.usefixtures("setup_integration")
async def test_stream_prefetch(hass: HomeAssistant, speak_server: SpeakServer) -> None:
    """The next sentence is fetched while the first one is still playing."""
    speak_server.gate = asyncio.Event()
    speak_server.gated_text = "One."
    response = await _entity(hass).async_stream_tts_audio(
        TTSAudioRequest(
            language="en", options={}, message_gen=_message("One. Two. Three.")
        )
    )
    data = response.data_gen

    async with asyncio.timeout(5):
        first = await anext(data)
    await hass.async_block_till_done()
    assert speak_server.texts == ["One.", "Two."]

    speak_server.gate.set()
    audio = first + await _collect(data)
    assert audio == _audio("One.") + _frame_for("Two.") + _frame_for("Three.")
    assert speak_server.texts == ["One.", "Two.", "Three."]


@pytest.mark.usefixtures("setup_integration")
async def test_stream_nothing_to_say(
    hass: HomeAssistant, speak_server: SpeakServer
) -> None:
    """Empty text sends no request."""
    response = await _entity(hass).async_stream_tts_audio(
        TTSAudioRequest(language="en", options={}, message_gen=_message("", "  \n"))
    )

    assert await _collect(response.data_gen) == b""
    assert speak_server.requests == []


@pytest.mark.usefixtures("setup_integration")
async def test_errors(hass: HomeAssistant, speak_server: SpeakServer) -> None:
    """Failures raise errors that Home Assistant shows."""
    speak_server.status = 402
    entity = _entity(hass)

    with pytest.raises(HomeAssistantError) as err:
        await entity.async_get_tts_audio("Hello.", "en", {})
    assert err.value.translation_key == "no_credits"

    response = await entity.async_stream_tts_audio(
        TTSAudioRequest(language="en", options={}, message_gen=_message("Hi. Bye."))
    )
    with pytest.raises(HomeAssistantError) as err:
        await _collect(response.data_gen)
    assert err.value.translation_key == "no_credits"


@pytest.mark.usefixtures("setup_integration")
async def test_provider_failure(hass: HomeAssistant, speak_server: SpeakServer) -> None:
    """A failing speech provider raises a short error and asks for no sign in."""
    speak_server.status = 502
    speak_server.code = "error.general"

    with pytest.raises(HomeAssistantError) as err:
        await _entity(hass).async_get_tts_audio("Hello.", "en", {})

    assert err.value.translation_key == "cannot_connect"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


@pytest.mark.usefixtures("setup_integration")
async def test_through_home_assistant(
    hass: HomeAssistant, speak_server: SpeakServer
) -> None:
    """Home Assistant's own speech code gets audio from the entity."""
    stream = tts.async_create_stream(hass, _entity(hass).entity_id, "en", {})
    stream.async_set_message("Hello there. How are you?")

    audio = b"".join([chunk async for chunk in stream.async_stream_result()])

    assert audio.startswith(_id3())
    assert speak_server.texts

    stream = tts.async_create_stream(hass, _entity(hass).entity_id, "el", {})
    stream.async_set_message_stream(_message("Γεια σου! ", "Τι κάνεις;"))

    audio = b"".join([chunk async for chunk in stream.async_stream_result()])

    assert audio == _audio("Γεια σου!") + _frame_for("Τι κάνεις;")
