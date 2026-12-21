"""Speech to text of HyperNoesis Voice."""

from collections.abc import AsyncIterable
from typing import TYPE_CHECKING, override

from homeassistant.components import conversation, stt
from homeassistant.components.homeassistant.exposed_entities import async_should_expose
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    floor_registry as fr,
)
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import HyperNoesisError
from .const import LOGGER, SUPPORTED_LANGUAGES
from .entity import HyperNoesisEntity

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

PARALLEL_UPDATES = 0

SAMPLE_RATE = 16_000
SAMPLE_BYTES = 2
MAX_SECONDS = 60
MAX_AUDIO_BYTES = SAMPLE_RATE * SAMPLE_BYTES * MAX_SECONDS
MAX_KEYTERMS = 300
MAX_KEYTERM_CHARS = 100


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HyperNoesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up speech to text."""
    async_add_entities([HyperNoesisSpeechToTextEntity(entry)])


class HyperNoesisSpeechToTextEntity(stt.SpeechToTextEntity, HyperNoesisEntity):
    """Turn spoken Greek or English into text with HyperNoesis."""

    @property
    @override
    def supported_languages(self) -> list[str]:
        """Return the supported languages."""
        return SUPPORTED_LANGUAGES

    @property
    @override
    def supported_formats(self) -> list[stt.AudioFormats]:
        """Return the supported formats."""
        return [stt.AudioFormats.WAV]

    @property
    @override
    def supported_codecs(self) -> list[stt.AudioCodecs]:
        """Return the supported codecs."""
        return [stt.AudioCodecs.PCM]

    @property
    @override
    def supported_bit_rates(self) -> list[stt.AudioBitRates]:
        """Return the supported bit rates."""
        return [stt.AudioBitRates.BITRATE_16]

    @property
    @override
    def supported_sample_rates(self) -> list[stt.AudioSampleRates]:
        """Return the supported sample rates."""
        return [stt.AudioSampleRates.SAMPLERATE_16000]

    @property
    @override
    def supported_channels(self) -> list[stt.AudioChannels]:
        """Return the supported channels."""
        return [stt.AudioChannels.CHANNEL_MONO]

    @override
    async def async_process_audio_stream(
        self, metadata: stt.SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> stt.SpeechResult:
        """Collect raw PCM audio, cut at 60 seconds, and transcribe it."""
        audio = bytearray()
        async for chunk in stream:
            audio += chunk
            if len(audio) >= MAX_AUDIO_BYTES:
                break
        if not audio:
            return stt.SpeechResult("", stt.SpeechResultState.SUCCESS)

        try:
            text = await self.client.transcribe(
                bytes(audio[:MAX_AUDIO_BYTES]),
                metadata.language,
                async_get_keyterms(self.hass),
            )
        except HyperNoesisError as err:
            LOGGER.warning("Speech to text failed: %s", err)
            return stt.SpeechResult(None, stt.SpeechResultState.ERROR)
        # Empty text is a normal result: nothing was said.
        return stt.SpeechResult(text, stt.SpeechResultState.SUCCESS)


@callback
def async_get_keyterms(hass: HomeAssistant) -> list[str]:
    """Return names that help recognition: floors, areas and exposed entities."""
    names: list[str] = []
    for floor in fr.async_get(hass).async_list_floors():
        names.extend((floor.name, *sorted(floor.aliases)))
    for area in ar.async_get(hass).async_list_areas():
        names.extend((area.name, *sorted(area.aliases)))
    registry = er.async_get(hass)
    for state in hass.states.async_all():
        if not async_should_expose(hass, conversation.DOMAIN, state.entity_id):
            continue
        names.append(state.name)
        if entry := registry.async_get(state.entity_id):
            names.extend(er.async_get_entity_aliases(hass, entry))

    unique: dict[str, str] = {}
    for name in names:
        if (name := name.strip()) and len(name) <= MAX_KEYTERM_CHARS:
            unique.setdefault(name.casefold(), name)
    return list(unique.values())[:MAX_KEYTERMS]
