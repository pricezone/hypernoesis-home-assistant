"""Text to speech of HyperNoesis Voice."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterable
from typing import TYPE_CHECKING, Any, override

from homeassistant.components.tts import (
    TextToSpeechEntity,
    TTSAudioRequest,
    TTSAudioResponse,
    TtsAudioType,
    Voice,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import HyperNoesisError
from .const import CONF_VOICE, SUPPORTED_LANGUAGES
from .entity import HyperNoesisEntity, ha_error
from .mp3 import Mp3Joiner
from .sentences import SentenceSplitter

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HyperNoesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up text to speech."""
    language = "el" if hass.config.language.lower().startswith("el") else "en"
    async_add_entities([HyperNoesisTextToSpeechEntity(entry, language)])


class HyperNoesisTextToSpeechEntity(TextToSpeechEntity, HyperNoesisEntity):
    """Speak Greek or English with the voices of HyperNoesis."""

    _attr_supported_languages = SUPPORTED_LANGUAGES
    _attr_supported_options = [CONF_VOICE]

    def __init__(self, entry: HyperNoesisConfigEntry, default_language: str) -> None:
        """Initialize the entity."""
        super().__init__(entry)
        self._attr_default_language = default_language
        self._voices = [
            Voice(voice.voice_id, voice.name) for voice in entry.runtime_data.voices
        ]
        default_voice = entry.options.get(CONF_VOICE) or (
            self._voices[0].voice_id if self._voices else None
        )
        # Part of the cache key, so a new voice is not served from the cache.
        self._attr_default_options = {CONF_VOICE: default_voice}

    @callback
    @override
    def async_get_supported_voices(self, language: str) -> list[Voice]:
        """Return the voices; the default one is first."""
        return self._voices

    @override
    async def async_get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> TtsAudioType:
        """Return MP3 audio of a whole message."""
        splitter = SentenceSplitter()
        pieces = [*splitter.add(message), *splitter.finish()]
        joiner = Mp3Joiner()
        audio = bytearray()
        try:
            for piece in _group(pieces):
                async for chunk in joiner.piece(
                    self.client.speak(piece, language, options.get(CONF_VOICE))
                ):
                    audio += chunk
        except HyperNoesisError as err:
            raise ha_error(err) from err
        return "mp3", bytes(audio)

    @override
    async def async_stream_tts_audio(
        self, request: TTSAudioRequest
    ) -> TTSAudioResponse:
        """Speak text while it is still being written."""
        return TTSAudioResponse("mp3", self._stream(request))

    async def _stream(self, request: TTSAudioRequest) -> AsyncGenerator[bytes]:
        """Speak the first sentence at once and fetch each next one meanwhile."""
        sentences: asyncio.Queue[str | None] = asyncio.Queue()
        reader = self.hass.async_create_background_task(
            _read_sentences(request.message_gen, sentences),
            "hypernoesis_tts_sentences",
        )
        voice = request.options.get(CONF_VOICE)
        joiner = Mp3Joiner()
        prefetch: asyncio.Task[bytes | None] | None = None
        try:
            if (first := await sentences.get()) is None:
                return
            async for chunk in joiner.piece(
                self.client.speak(first, request.language, voice)
            ):
                # Fetch the next sentence once the first one is on its way, so
                # its request does not overtake the first one.
                if prefetch is None:
                    prefetch = self._async_prefetch(sentences, request.language, voice)
                yield chunk
            if prefetch is None:
                prefetch = self._async_prefetch(sentences, request.language, voice)
            while (audio := await prefetch) is not None:
                prefetch = self._async_prefetch(sentences, request.language, voice)
                async for chunk in joiner.piece(_once(audio)):
                    yield chunk
        except HyperNoesisError as err:
            raise ha_error(err) from err
        finally:
            reader.cancel()
            if prefetch is not None:
                _cancel(prefetch)

    def _async_prefetch(
        self, sentences: asyncio.Queue[str | None], language: str, voice: str | None
    ) -> asyncio.Task[bytes | None]:
        """Start fetching the audio of the next sentence."""
        return self.hass.async_create_task(self._fetch_next(sentences, language, voice))

    async def _fetch_next(
        self, sentences: asyncio.Queue[str | None], language: str, voice: str | None
    ) -> bytes | None:
        """Wait for the next sentence and return its audio, None at the end."""
        if (sentence := await sentences.get()) is None:
            return None
        return b"".join(
            [chunk async for chunk in self.client.speak(sentence, language, voice)]
        )


async def _read_sentences(
    message_gen: AsyncIterable[str], sentences: asyncio.Queue[str | None]
) -> None:
    """Put each sentence in the queue as soon as it is complete, then None."""
    splitter = SentenceSplitter()
    try:
        async for text in message_gen:
            for sentence in splitter.add(text):
                sentences.put_nowait(sentence)
        for sentence in splitter.finish():
            sentences.put_nowait(sentence)
    finally:
        sentences.put_nowait(None)


def _group(sentences: list[str], max_chars: int = 5_000) -> list[str]:
    """Join sentences into as few pieces as the length limit allows."""
    pieces: list[str] = []
    for sentence in sentences:
        if pieces and len(pieces[-1]) + 1 + len(sentence) <= max_chars:
            pieces[-1] += " " + sentence
        else:
            pieces.append(sentence)
    return pieces


def _cancel(task: asyncio.Task[bytes | None]) -> None:
    """Cancel a fetch that is no longer needed, or take its error if it failed."""
    if not task.done():
        task.cancel()
    elif not task.cancelled():
        task.exception()


async def _once(data: bytes) -> AsyncGenerator[bytes]:
    """Yield bytes that are already complete."""
    yield data
