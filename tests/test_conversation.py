"""Tests for the conversation agent."""

from typing import Any, override

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import voluptuous as vol

from custom_components.hypernoesis.chat import (
    MAX_MESSAGES,
    convert_content,
    trim_messages,
)
from custom_components.hypernoesis.const import DOMAIN, ISSUE_NO_CREDITS
from custom_components.hypernoesis.conversation import MAX_TOOL_ROUNDS
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import intent, issue_registry as ir, llm
from homeassistant.setup import async_setup_component
from homeassistant.util.json import JsonObjectType

from .conftest import API_URL, ResponseQueue, sse

AGENT_ID = "conversation.hypernoesis"


class LightTool(llm.Tool):
    """A tool that records its calls."""

    name = "set_light"
    description = "Turn a light on or off"
    parameters = vol.Schema({vol.Required("name"): str, vol.Optional("on"): bool})

    def __init__(self) -> None:
        """Initialize the tool."""
        self.calls: list[dict[str, Any]] = []

    @override
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> Any:
        """Record the call."""
        self.calls.append(tool_input.tool_args)
        data: JsonObjectType = {"success": True}
        # Home Assistant 2026.12 wants a ToolResult, 2026.8 has none.
        if tool_result := getattr(llm, "ToolResult", None):
            return tool_result(data=data)
        return data


class BadNameTool(LightTool):
    """A tool with a name the API refuses."""

    name = "bad name!"


class FakeAPI(llm.API):
    """An LLM API with our tools."""

    tool: LightTool

    @override
    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        """Return the tools."""
        return llm.APIInstance(
            api=self,
            api_prompt="Fake API prompt",
            llm_context=llm_context,
            tools=[self.tool, BadNameTool()],
        )


@pytest.fixture
def light_tool(hass: HomeAssistant) -> LightTool:
    """Register an LLM API with a light tool."""
    tool = LightTool()
    api = FakeAPI(hass=hass, id="fake_api", name="Fake")
    api.tool = tool
    llm.async_register_api(hass, api)
    return tool


@pytest.fixture
def entry_options() -> dict[str, Any]:
    """Use the fake API in these tests."""
    return {CONF_LLM_HASS_API: ["fake_api"]}


@pytest.fixture
def conversation_api(mock_api: AiohttpClientMocker) -> ResponseQueue:
    """Answer conversation requests from a queue."""
    queue = ResponseQueue()
    mock_api.post(f"{API_URL}/conversation", side_effect=queue)
    return queue


async def _converse(
    hass: HomeAssistant, text: str, language: str = "en"
) -> conversation.ConversationResult:
    return await conversation.async_converse(
        hass, text, None, Context(), language=language, agent_id=AGENT_ID
    )


def _speech(result: conversation.ConversationResult) -> str:
    return result.response.speech["plain"]["speech"]


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_text_answer(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """A text answer is spoken and the request follows the contract."""
    conversation_api.add(
        sse(
            {"type": "text", "text": "Hello "},
            {"type": "text", "text": "there.", "unknown_field": 1},
            {"type": "something_new"},
            {"type": "done", "reason": "stop"},
        )
    )
    result = await _converse(hass, "hi")
    assert _speech(result) == "Hello there."
    assert result.continue_conversation is False
    state = hass.states.get(AGENT_ID)
    assert state is not None
    assert state.attributes["supported_features"] == (
        conversation.ConversationEntityFeature.CONTROL
    )

    body = conversation_api.requests[0]
    assert body["language"] == "en"
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert [tool["name"] for tool in body["tools"]] == ["set_light"]
    assert body["tools"][0]["parameters"]["type"] == "object"
    assert set(body["tools"][0]["parameters"]["properties"]) == {"name", "on"}
    assert "Fake API prompt" in body["home"]
    # Our server has its own instructions: no persona from Home Assistant.
    assert llm.DEFAULT_INSTRUCTIONS_PROMPT.strip() not in body["home"]


@pytest.mark.usefixtures("setup_integration")
async def test_tool_call_then_answer(
    hass: HomeAssistant, conversation_api: ResponseQueue, light_tool: LightTool
) -> None:
    """A tool call runs in Home Assistant and its result goes back."""
    conversation_api.add(
        sse(
            {
                "type": "tool_call",
                "id": "call-1",
                "name": "set_light",
                "args": {"name": "kitchen", "on": True},
            },
            {"type": "done", "reason": "tool_calls"},
        )
    )
    conversation_api.add(sse({"type": "text", "text": "Το άναψα. Κάτι άλλο;"}))

    result = await _converse(hass, "άναψε την κουζίνα", "el")

    assert _speech(result) == "Το άναψα. Κάτι άλλο;"
    assert result.continue_conversation is True
    assert light_tool.calls == [{"name": "kitchen", "on": True}]
    assert len(conversation_api.requests) == 2
    assert conversation_api.requests[1]["messages"] == [
        {"role": "user", "content": "άναψε την κουζίνα"},
        {
            "role": "assistant",
            "toolCalls": [
                {
                    "id": "call-1",
                    "name": "set_light",
                    "args": {"name": "kitchen", "on": True},
                }
            ],
        },
        {
            "role": "tool",
            "toolCallId": "call-1",
            "toolName": "set_light",
            "result": {"success": True},
        },
    ]

    # The next turn carries the history.
    conversation_api.add(sse({"type": "text", "text": "Εντάξει."}))
    await conversation.async_converse(
        hass,
        "όχι",
        result.conversation_id,
        Context(),
        language="el",
        agent_id=AGENT_ID,
    )
    messages = conversation_api.requests[2]["messages"]
    assert [message["role"] for message in messages] == [
        "user",
        "assistant",
        "tool",
        "assistant",
        "user",
    ]


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_split_stream(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """A stream split inside events and inside Greek letters still works."""
    stream = sse(
        {"type": "text", "text": "Καλημέρα! "},
        {"type": "text", "text": "Πώς είσαι;"},
        {"type": "done", "reason": "stop"},
    )
    conversation_api.add([stream[i : i + 3] for i in range(0, len(stream), 3)])
    result = await _converse(hass, "καλημέρα", "el")
    assert _speech(result) == "Καλημέρα! Πώς είσαι;"
    assert result.continue_conversation is True


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_tool_not_exposed(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """A call to a tool Home Assistant does not offer returns an error to the model."""
    conversation_api.add(
        sse({"type": "tool_call", "id": "call-9", "name": "unlock_door", "args": {}})
    )
    conversation_api.add(sse({"type": "text", "text": "I can't do that."}))
    result = await _converse(hass, "unlock the door")
    assert _speech(result) == "I can't do that."
    tool_message = conversation_api.requests[1]["messages"][-1]
    assert tool_message["role"] == "tool"
    assert tool_message["toolName"] == "unlock_door"
    assert tool_message["result"]["error"] == "HomeAssistantError"


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_no_credits(hass: HomeAssistant, conversation_api: ResponseQueue) -> None:
    """No credits: a spoken reply and a repair issue until a request works."""
    conversation_api.add(
        b'{"code":"error.insufficientCredits","message":"No credits"}', status=402
    )
    result = await _converse(hass, "γεια", "el-GR")
    assert result.response.response_type is intent.IntentResponseType.ACTION_DONE
    assert _speech(result).startswith("Τελείωσαν οι μονάδες σου")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS)
    assert issue is not None
    assert issue.learn_more_url == "https://www.hypernoesis.ai"

    conversation_api.add(sse({"type": "text", "text": "Γεια!"}))
    await _converse(hass, "γεια", "el")
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS) is None


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_no_credits_mid_stream(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """An error event in the stream ends the answer with a spoken reply."""
    conversation_api.add(
        sse(
            {"type": "text", "text": "Let me"},
            {"type": "error", "code": "error.insufficientCredits"},
        )
    )
    result = await _converse(hass, "hello")
    assert _speech(result).startswith("Your HyperNoesis credits have run out")
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS) is not None


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_daily_limit(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """The daily limit is spoken without a repair issue."""
    conversation_api.add(b'{"code":"error.dailyLimit","message":"Limit"}', status=429)
    result = await _converse(hass, "hello")
    assert _speech(result) == (
        "You have reached today's HyperNoesis limit, please try again tomorrow."
    )
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NO_CREDITS) is None


@pytest.mark.usefixtures("light_tool")
async def test_unauthorized_starts_reauth(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    conversation_api: ResponseQueue,
) -> None:
    """A refused token is spoken and starts reauth."""
    conversation_api.add(b'{"code":"error.unauthorized"}', status=401)
    result = await _converse(hass, "γεια", "el")
    assert _speech(result).startswith("Χάθηκε η σύνδεση")
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == setup_integration.entry_id


@pytest.mark.usefixtures("setup_integration")
async def test_max_tool_rounds(
    hass: HomeAssistant, conversation_api: ResponseQueue, light_tool: LightTool
) -> None:
    """A model that keeps calling tools is stopped after the last round."""
    for index in range(MAX_TOOL_ROUNDS + 2):
        conversation_api.add(
            sse(
                {
                    "type": "tool_call",
                    "id": f"call-{index}",
                    "name": "set_light",
                    "args": {"name": "kitchen"},
                }
            )
        )
    result = await _converse(hass, "keep going")
    assert len(conversation_api.requests) == MAX_TOOL_ROUNDS
    assert len(light_tool.calls) == MAX_TOOL_ROUNDS
    assert _speech(result) == "That took too many steps, please try asking more simply."


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_empty_answer(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """An answer without text is replaced with a spoken reply."""
    conversation_api.add(sse({"type": "done", "reason": "other"}))
    result = await _converse(hass, "hello")
    assert (
        _speech(result) == "I can't reach HyperNoesis right now, please try again soon."
    )


@pytest.mark.parametrize("entry_options", [{CONF_LLM_HASS_API: []}])
@pytest.mark.usefixtures("setup_integration")
async def test_without_device_control(
    hass: HomeAssistant, conversation_api: ResponseQueue, light_tool: LightTool
) -> None:
    """Without an LLM API there are no tools and tool calls are ignored."""
    queue = conversation_api
    queue.add(
        sse(
            {"type": "tool_call", "id": "c", "name": "set_light", "args": {}},
            {"type": "text", "text": "Just talking."},
        )
    )
    result = await _converse(hass, "hi")
    assert _speech(result) == "Just talking."
    assert queue.requests[0]["tools"] == []
    assert light_tool.calls == []
    state = hass.states.get(AGENT_ID)
    assert state is not None
    assert not state.attributes.get("supported_features")


@pytest.mark.parametrize("entry_options", [{CONF_LLM_HASS_API: ["assist"]}])
async def test_assist_api_tools(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_api: AiohttpClientMocker,
) -> None:
    """The tools of the real Assist API convert to JSON Schema."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "intent", {})
    hass.states.async_set("light.kitchen", "off", {"friendly_name": "Kitchen light"})
    async_expose_entity(hass, conversation.DOMAIN, "light.kitchen", True)
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    queue = ResponseQueue()
    mock_api.post(f"{API_URL}/conversation", side_effect=queue)
    queue.add(sse({"type": "text", "text": "Ok."}))

    await _converse(hass, "turn on the kitchen light")

    body = queue.requests[0]
    names = [tool["name"] for tool in body["tools"]]
    # Home Assistant 2026.12 prefixes tool names with their source ("intent__").
    assert any(name.endswith("HassTurnOn") for name in names)
    assert all(tool["parameters"].get("type") == "object" for tool in body["tools"])
    assert "Kitchen light" in body["home"]


def _turn(index: int, rounds: int = 1) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": f"u{index}"}]
    for round_index in range(rounds):
        call_id = f"c{index}-{round_index}"
        messages.append(
            {
                "role": "assistant",
                "toolCalls": [{"id": call_id, "name": "t", "args": {}}],
            }
        )
        messages.append(
            {"role": "tool", "toolCallId": call_id, "toolName": "t", "result": {}}
        )
    messages.append({"role": "assistant", "content": f"a{index}"})
    return messages


def _valid(messages: list[dict[str, Any]]) -> None:
    assert messages[0]["role"] == "user"
    seen_calls: set[str] = set()
    for message in messages:
        for call in message.get("toolCalls", []):
            seen_calls.add(call["id"])
        if message["role"] == "tool":
            assert message["toolCallId"] in seen_calls


def test_trim_by_count() -> None:
    """Old turns are dropped whole to stay within the message limit."""
    messages = [message for index in range(80) for message in _turn(index)]
    messages.append({"role": "user", "content": "last"})
    trimmed = trim_messages(messages, budget=10_000_000)
    assert len(trimmed) <= MAX_MESSAGES
    assert trimmed[-1] == {"role": "user", "content": "last"}
    _valid(trimmed)
    # Whole turns: the first kept message starts a turn of the original.
    assert trimmed == messages[len(messages) - len(trimmed) :]


def test_trim_by_size() -> None:
    """Old turns are dropped to stay within the byte budget."""
    messages = []
    for index in range(10):
        messages.extend(_turn(index))
        messages[-1]["content"] = "x" * 1000
    messages.append({"role": "user", "content": "last"})
    trimmed = trim_messages(messages, budget=3_500)
    assert len(trimmed) < len(messages)
    assert sum(len(str(message)) for message in trimmed) < 4_000
    _valid(trimmed)


def test_trim_one_long_turn() -> None:
    """A single turn that is too long loses its oldest tool rounds."""
    messages = _turn(0, rounds=150)[:-1]
    trimmed = trim_messages(messages, budget=10_000_000)
    assert len(trimmed) <= MAX_MESSAGES
    assert trimmed[0] == {"role": "user", "content": "u0"}
    assert trimmed[-1] == messages[-1]
    _valid(trimmed)


def test_convert_content_limits() -> None:
    """Long texts are cut and tool results without their call are left out."""
    content = [
        conversation.SystemContent(content="system"),
        conversation.ToolResultContent(
            agent_id=AGENT_ID,
            tool_call_id="orphan",
            tool_name="t",
            **_result({"ok": True}),
        ),
        conversation.UserContent(content="u" * 9_000),
        conversation.AssistantContent(agent_id=AGENT_ID, content="a" * 25_000),
        conversation.AssistantContent(agent_id=AGENT_ID, content=None),
    ]
    messages = convert_content(content)
    assert messages == [
        {"role": "user", "content": "u" * 8_000},
        {"role": "assistant", "content": "a" * 20_000},
    ]


def _result(data: JsonObjectType) -> dict[str, Any]:
    """Return the tool result arguments for this Home Assistant version."""
    if tool_result := getattr(llm, "ToolResult", None):
        return {"result": tool_result(data=data)}
    return {"tool_result": data}
