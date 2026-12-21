"""Tests for the HyperNoesis Voice speech to text."""

from collections.abc import AsyncIterator
import json
from typing import Any

from aiohttp import FormData
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.hypernoesis.const import DOMAIN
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
    device_registry as dr,
    entity_registry as er,
    floor_registry as fr,
)

from .conftest import API_URL, NEW_TOKEN, TOKEN_URL, calls, no_credits_issue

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
    entity = stt.async_get_speech_to_text_entity(hass, "stt.hypernoesis_speech_to_text")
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
    assert no_credits_issue(hass) is not None


@pytest.mark.usefixtures("setup_integration")
async def test_provider_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A failing speech provider is an error result, and the next try works."""
    aioclient_mock.post(f"{API_URL}/stt", json={"code": "error.general"}, status=502)

    result = await _transcribe(hass, Stream([ONE_SECOND]))

    assert result.result is stt.SpeechResultState.ERROR
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert no_credits_issue(hass) is None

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
    """A token refused again after a refresh asks the person to sign in again."""
    aioclient_mock.post(TOKEN_URL, json=NEW_TOKEN)
    aioclient_mock.post(
        f"{API_URL}/stt", json={"code": "error.unauthorized"}, status=401
    )

    result = await _transcribe(hass, Stream([ONE_SECOND]))
    await hass.async_block_till_done()

    assert result.result is stt.SpeechResultState.ERROR
    assert len(calls(aioclient_mock, "post", f"{API_URL}/stt")) == 2
    assert len(calls(aioclient_mock, "post", TOKEN_URL)) == 1
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == ["reauth"]
    assert flows[0]["context"]["entry_id"] == config_entry.entry_id


@pytest.mark.usefixtures("setup_integration")
async def test_keyterms(hass: HomeAssistant) -> None:
    """Names of exposed entities and of their areas and floors, each once."""
    floor = fr.async_get(hass).async_create("Ground floor", aliases={"Ισόγειο"})
    fr.async_get(hass).async_create("Attic")
    areas = ar.async_get(hass)
    kitchen = areas.async_create(
        "Kitchen", floor_id=floor.floor_id, aliases={"Κουζίνα", "kitchen"}
    )
    office = areas.async_create("Office")
    areas.async_create("Garage")
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "desk")}
    )
    dr.async_get(hass).async_update_device(device.id, area_id=office.id)

    registry = er.async_get(hass)
    lamp = registry.async_get_or_create(
        "light", "test", "lamp", suggested_object_id="lamp"
    )
    registry.async_update_entity(
        lamp.entity_id, aliases=["Φωτιστικό", " "], area_id=kitchen.id
    )
    desk = registry.async_get_or_create(
        "light", "test", "desk", suggested_object_id="desk", device_id=device.id
    )
    hidden = registry.async_get_or_create(
        "light", "test", "hidden", suggested_object_id="hidden"
    )
    garage = areas.async_get_area_by_name("Garage")
    assert garage is not None
    registry.async_update_entity(hidden.entity_id, area_id=garage.id)
    hass.states.async_set(lamp.entity_id, "off", {"friendly_name": "Lamp"})
    hass.states.async_set(desk.entity_id, "off", {"friendly_name": "Desk lamp"})
    hass.states.async_set(hidden.entity_id, "off", {"friendly_name": "Hidden"})
    # 100 UTF-16 code units fit, 101 do not: the emoji counts twice.
    hass.states.async_set("light.fits", "off", {"friendly_name": "😀" + "x" * 98})
    hass.states.async_set("light.long", "off", {"friendly_name": "😀" + "x" * 99})
    for entity_id in (lamp.entity_id, desk.entity_id, "light.fits", "light.long"):
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)
    async_expose_entity(hass, conversation.DOMAIN, hidden.entity_id, False)

    keyterms = async_get_keyterms(hass)

    assert keyterms[:4] == ["Ground floor", "Ισόγειο", "Kitchen", "Κουζίνα"]
    assert set(keyterms) >= {"Office", "Lamp", "Φωτιστικό", "Desk lamp"}
    assert "😀" + "x" * 98 in keyterms
    assert "😀" + "x" * 99 not in keyterms
    for absent in ("Attic", "Garage", "Hidden", "kitchen"):
        assert absent not in keyterms
    assert all(term.strip() for term in keyterms)
    assert len(keyterms) == len({term.casefold() for term in keyterms})


@pytest.mark.usefixtures("setup_integration")
async def test_keyterms_limit(hass: HomeAssistant) -> None:
    """At most 300 names are sent."""
    for index in range(MAX_KEYTERMS + 20):
        entity_id = f"light.light_{index}"
        hass.states.async_set(entity_id, "off", {"friendly_name": f"Light {index}"})
        async_expose_entity(hass, conversation.DOMAIN, entity_id, True)

    keyterms = async_get_keyterms(hass)

    assert len(keyterms) == MAX_KEYTERMS
    assert keyterms[0] == "Light 0"
