"""Conversation agent of HyperNoesis Voice."""

# The tool loop is adapted from Home Assistant's OpenAI Conversation integration
# (Apache-2.0, see NOTICE).

from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import TYPE_CHECKING, Any, Literal, override

from homeassistant.components import conversation
from homeassistant.const import CONF_LLM_HASS_API, MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api import HyperNoesisError
from .chat import MAX_TOOL_CALLS, build_request
from .const import CONF_INSTRUCTIONS, DEFAULT_LLM_HASS_API, DOMAIN
from .entity import HyperNoesisEntity
from .messages import TOO_MANY_STEPS, UNAVAILABLE, reply, reply_for_error

if TYPE_CHECKING:
    from . import HyperNoesisConfigEntry

PARALLEL_UPDATES = 0

MAX_TOOL_ROUNDS = 8

# Home Assistant puts its own persona in the prompt when the prompt is empty.
# Our server has its own instructions, so an empty prompt is sent as a space.
EMPTY_PROMPT = " "


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HyperNoesisConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up the conversation agent."""
    async_add_entities([HyperNoesisConversationEntity(entry)])


class HyperNoesisConversationEntity(
    conversation.ConversationEntity,
    conversation.AbstractConversationAgent,
    HyperNoesisEntity,
):
    """Answer with HyperNoesis and control devices through Home Assistant."""

    # Named after the device: "HyperNoesis".
    _attr_name = None
    _attr_supports_streaming = True

    def __init__(self, entry: HyperNoesisConfigEntry) -> None:
        """Initialize the agent."""
        super().__init__(entry)
        self._llm_hass_api: list[str] = entry.options.get(
            CONF_LLM_HASS_API, DEFAULT_LLM_HASS_API
        )
        if self._llm_hass_api:
            self._attr_supported_features = (
                conversation.ConversationEntityFeature.CONTROL
            )

    @property
    @override
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Return the supported languages."""
        return MATCH_ALL

    @override
    async def async_added_to_hass(self) -> None:
        """Register the agent."""
        await super().async_added_to_hass()
        conversation.async_set_agent(self.hass, self.entry, self)

    @override
    async def async_will_remove_from_hass(self) -> None:
        """Unregister the agent."""
        conversation.async_unset_agent(self.hass, self.entry)
        await super().async_will_remove_from_hass()

    @override
    async def _async_handle_message(
        self,
        user_input: conversation.ConversationInput,
        chat_log: conversation.ChatLog,
    ) -> conversation.ConversationResult:
        """Answer a message."""
        try:
            await chat_log.async_provide_llm_data(
                user_input.as_llm_context(DOMAIN),
                self._llm_hass_api or None,
                self.entry.options.get(CONF_INSTRUCTIONS) or EMPTY_PROMPT,
                user_input.extra_system_prompt,
            )
        except conversation.ConverseError as err:
            return err.as_conversation_result()

        await self._async_handle_chat_log(chat_log, user_input.language)
        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    async def _async_handle_chat_log(
        self, chat_log: conversation.ChatLog, language: str
    ) -> None:
        """Ask the server until it answers without calling tools."""
        for _round in range(MAX_TOOL_ROUNDS):
            failed = False

            async def deltas() -> AsyncGenerator[
                conversation.AssistantContentDeltaDict
            ]:
                """Stream the answer; an error becomes a spoken reply."""
                nonlocal failed
                tool_calls = 0
                yield {"role": "assistant"}
                try:
                    async with aclosing(
                        self.client.converse(build_request(chat_log, language))
                    ) as events:
                        async for event in events:
                            delta = _event_to_delta(event, chat_log.llm_api)
                            if delta is None:
                                continue
                            if "tool_calls" in delta:
                                # The server takes no more back in one message.
                                if tool_calls == MAX_TOOL_CALLS:
                                    continue
                                tool_calls += 1
                            yield delta
                except HyperNoesisError as err:
                    failed = True
                    yield {
                        "role": "assistant",
                        "content": reply_for_error(err, language),
                    }

            start = len(chat_log.content)
            await self._async_add_deltas(chat_log, deltas())
            # Only an answer that called tools needs another round. A round
            # that added nothing would send the same request again.
            answers = [
                content
                for content in chat_log.content[start:]
                if isinstance(content, conversation.AssistantContent)
            ]
            if failed or not answers or not answers[-1].tool_calls:
                break
        else:
            await self._async_add_reply(chat_log, reply(TOO_MANY_STEPS, language))

        if not isinstance(chat_log.content[-1], conversation.AssistantContent):
            await self._async_add_reply(chat_log, reply(UNAVAILABLE, language))

    async def _async_add_reply(self, chat_log: conversation.ChatLog, text: str) -> None:
        """Add a reply of our own, streamed so a streaming pipeline speaks it."""

        async def deltas() -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
            yield {"role": "assistant", "content": text}

        await self._async_add_deltas(chat_log, deltas())

    async def _async_add_deltas(
        self,
        chat_log: conversation.ChatLog,
        deltas: AsyncGenerator[conversation.AssistantContentDeltaDict],
    ) -> None:
        """Add streamed content to the chat log and run the tools it calls."""
        async for _content in chat_log.async_add_delta_content_stream(
            self.entity_id, deltas
        ):
            pass


def _event_to_delta(
    event: dict[str, Any], llm_api: llm.APIInstance | None
) -> conversation.AssistantContentDeltaDict | None:
    """Return the chat log delta of an answer event; others are ignored."""
    match event["type"]:
        case "text":
            if isinstance(text := event.get("text"), str) and text:
                return {"content": text}
        case "tool_call" if llm_api is not None:
            name = event.get("name")
            args = event.get("args")
            if isinstance(name, str) and name:
                tool_input = llm.ToolInput(
                    tool_name=name, tool_args=args if isinstance(args, dict) else {}
                )
                if isinstance(call_id := event.get("id"), str) and call_id:
                    tool_input.id = call_id
                return {"tool_calls": [tool_input]}
    return None
