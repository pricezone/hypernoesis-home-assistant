"""Tests for the HyperNoesis Voice speech to text."""

from collections.abc import AsyncIterator
import json
from typing import Any

from aiohttp import FormData
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hypernoesis.const import DOMAIN, ISSUE_NO_CREDITS
from custom_components.hypernoesis.stt import (
    MAX_AUDIO_BYTES,
    MAX_KEYTERMS,
    async_get_keyterms,
)
from homeassistant.components import conversation, stt
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    entity_registry as er,
    floor_registry as fr,
    issue_registry as ir,
)

from .conftest import API_URL, calls

ONE_SECOND = b"\x01\x00" * 16_000


def _metadata(language: str = "el") -> stt.SpeechMetadata:
    return stt.SpeechMetadata(
        language=language,
        format=stt.AudioFormats.WAV,
        codec=stt.AudioCodecs.PCM,
        bit_rate=stt.AudioBitRates.BITRATE_16,
        sample_rate=stt.AudioSampleRates.SAMPLERATE_16000,
        channel=stt.AudioChannels.CHANNEL_MONO,
    )


def _fields(form: FormData) -> dict[str, Any]:
    """Return the fields of a multipart body by name."""
    return {options["name"]: value for options, _headers, value in form._fields}


class Stream:
    """Audio chunks that count how many were read."""

    def __init__(self, chunks: list[bytes]) -> None:
        """Initialize the stream."""
        self.chunks = chunks
        self.read = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        """Yield the chunks."""
        for chunk in self.chunks:
            self.read += 1
            yield chunk


async def _transcribe(hass: HomeAssistant, stream: Stream) -> stt.SpeechResult:
    entity = stt.async_get_speech_to_text_entity(hass, "stt.hypernoesis")
    assert entity is not None
    return await entity.async_process_audio_stream(_metadata(), stream)


@pytest.mark.usefixtures("setup_integration")
async def test_transcribe(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Audio is sent as raw PCM with the language and the names of the house."""
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen light"})
    async_expose_entity(hass, conversation.DOMAIN, "light.kitchen", True)
    aioclient_mock.post(f"{API_URL}/stt", json={"text": "άναψε το φως"})

    result = await _transcribe(hass, Stream([ONE_SECOND, ONE_SECOND]))

    assert result.result is stt.SpeechResultState.SUCCESS
    assert result.text == "άναψε το φως"
    (form,) = calls(aioclient_mock, "post", f"{API_URL}/stt")
    fields = _fields(form)
    assert fields["audio"] == ONE_SECOND * 2
    assert fields["language"] == "el"
    assert json.loads(fields["keyterms"]) == ["Kitchen light"]


@pytest.mark.usefixtures("setup_integration")
async def test_no_audio(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Without audio nothing is sent and the text is empty."""
    result = await _transcribe(hass, Stream([]))

    assert result.result is stt.SpeechResultState.SUCCESS
    assert result.text == ""
    assert not calls(aioclient_mock, "post", f"{API_URL}/stt")


@pytest.mark.usefixtures("setup_integration")
async def test_nothing_said(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Empty text from the server is a normal result."""
    aioclient_mock.post(f"{API_URL}/stt", json={"text": ""})

    result = await _transcribe(hass, Stream([ONE_SECOND]))

    assert result.result is stt.SpeechResultState.SUCCESS
    assert result.text == ""


@pytest.mark.usefixtures("setup_integration")
async def test_too_long(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Audio is cut at 60 seconds and the rest is not read."""
    aioclient_mock.post(f"{API_URL}/stt", json={"text": "ok"})
    stream = Stream([ONE_SECOND] * 90)

    result = await _transcribe(hass, stream)

    assert result.text == "ok"
    (form,) = calls(aioclient_mock, "post", f"{API_URL}/stt")
    assert len(_fields(form)["audio"]) == MAX_AUDIO_BYTES
    assert stream.read == 60


@pytest.mark.usefixtures("setup_integration")
async def test_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """A failure is an error result, and no credits raise a repair issue."""
    aioclient_mock.post(
        f"{API_URL}/stt", json={"code": "error.insufficientCredits"}, status=402
    )

    result = await _transcribe(hass, Stream([ONE_SECOND]))

    assert result.result is stt.SpeechResultState.ERROR
    assert result.text is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS)


@pytest.mark.usefixtures("setup_integration")
async def test_provider_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A failing speech provider is an error result, and the next try works."""
    aioclient_mock.post(f"{API_URL}/stt", json={"code": "error.general"}, status=502)

    result = await _transcribe(hass, Stream([ONE_SECOND]))

    assert result.result is stt.SpeechResultState.ERROR
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert not ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS)

    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{API_URL}/stt", json={"text": "ok"})
    result = await _transcribe(hass, Stream([ONE_SECOND]))
    assert result.text == "ok"


@pytest.mark.usefixtures("setup_integration")
async def test_unauthorized_starts_reauth(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
) -> None:
    """A rejected token asks the person to sign in again."""
    aioclient_mock.post(
        f"{API_URL}/stt", json={"code": "error.unauthorized"}, status=401
    )

    result = await _transcribe(hass, Stream([ONE_SECOND]))
    await hass.async_block_till_done()

    assert result.result is stt.SpeechResultState.ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert flows[0]["context"]["entry_id"] == config_entry.entry_id


@pytest.mark.usefixtures("setup_integration")
async def test_keyterms(hass: HomeAssistant) -> None:
    """Names of floors, areas and exposed entities, each once."""
    floor = fr.async_get(hass).async_create("Ground floor", aliases={"Ισόγειο"})
    ar.async_get(hass).async_create(
        "Kitchen", floor_id=floor.floor_id, aliases={"Κουζίνα", "kitchen"}
    )
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create(
        "light", "test", "lamp", suggested_object_id="lamp"
    )
    registry.async_update_entity(lamp.entity_id, aliases=["Φωτιστικό", " "])
    hass.states.async_set(lamp.entity_id, "off", {"friendly_name": "Lamp"})
    hass.states.async_set("light.long", "off", {"friendly_name": "x" * 101})
    hass.states.async_set("light.hidden", "off", {"friendly_name": "Hidden"})
    for entity_id in (lamp.entity_id, "light.long"):
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    async_expose_entity(hass, conversation.DOMAIN, "light.hidden", False)

    keyterms = async_get_keyterms(hass)

    assert keyterms[:3] == ["Ground floor", "Ισόγειο", "Kitchen"]
    assert set(keyterms) >= {"Κουζίνα", "Lamp", "Φωτιστικό"}
    assert "kitchen" not in keyterms
    assert "Hidden" not in keyterms
    assert all(term.strip() and len(term) <= 100 for term in keyterms)
    assert len(keyterms) == len({term.casefold() for term in keyterms})


@pytest.mark.usefixtures("setup_integration")
async def test_keyterms_limit(hass: HomeAssistant) -> None:
    """At most 300 names are sent."""
    for index in range(MAX_KEYTERMS + 20):
        ar.async_get(hass).async_create(f"Room {index}")

    keyterms = async_get_keyterms(hass)

    assert len(keyterms) == MAX_KEYTERMS
    assert keyterms[0] == "Room 0"
