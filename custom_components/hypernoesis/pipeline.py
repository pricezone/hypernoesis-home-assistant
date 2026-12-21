"""Create the HyperNoesis Assist pipeline."""

# Adapted from the pipeline setup of Home Assistant Cloud (Apache-2.0, see NOTICE).

from typing import TYPE_CHECKING

from homeassistant.components.assist_pipeline import (
    async_create_default_pipeline,
    async_get_pipelines,
    async_update_pipeline,
)
from homeassistant.const import MATCH_ALL, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .const import DOMAIN, LOGGER, PIPELINE_NAME

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry


async def async_create_pipeline(
    hass: HomeAssistant, entry: HyperNoesisConfigEntry
) -> None:
    """Create a pipeline with our three engines in the language of Home Assistant.

    The preferred pipeline is left alone, the person chooses it.
    """
    registry = er.async_get(hass)
    engines = {
        platform: registry.async_get_entity_id(platform, DOMAIN, entry.entry_id)
        for platform in (Platform.CONVERSATION, Platform.STT, Platform.TTS)
    }
    conversation_engine = engines[Platform.CONVERSATION]
    stt_engine = engines[Platform.STT]
    tts_engine = engines[Platform.TTS]
    if conversation_engine is None or stt_engine is None or tts_engine is None:
        return

    if any(
        pipeline.conversation_engine == conversation_engine
        for pipeline in async_get_pipelines(hass)
    ):
        return

    # Picks the language of Home Assistant when our engines support it.
    pipeline = await async_create_default_pipeline(
        hass,
        stt_engine_id=stt_engine,
        tts_engine_id=tts_engine,
        pipeline_name=PIPELINE_NAME,
    )
    if pipeline is None:
        LOGGER.info(
            "No Assist pipeline created: HyperNoesis does not support the "
            "language of Home Assistant"
        )
        return

    await async_update_pipeline(
        hass,
        pipeline,
        conversation_engine=conversation_engine,
        conversation_language=MATCH_ALL,
        prefer_local_intents=True,
    )
