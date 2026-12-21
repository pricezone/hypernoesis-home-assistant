"""Tests for the conversation agent."""

from typing import Any, override

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
import voluptuous as vol

from custom_components.hypernoesis.chat import (
    MAX_MESSAGES,
    MAX_TOOL_CALLS,
    convert_content,
    trim_messages,
)
from custom_components.hypernoesis.conversation import MAX_TOOL_ROUNDS
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.const import CONF_LLM_HASS_API
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import intent, llm
from homeassistant.setup import async_setup_component
from homeassistant.util.json import JsonObjectType

from .conftest import (
    API_URL,
    NEW_TOKEN,
    TOKEN_URL,
    ResponseQueue,
    calls,
    no_credits_issue,
    sse,
)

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


UNAVAILABLE = "I can't reach HyperNoesis right now, please try again soon."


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
    issue = no_credits_issue(hass)
    assert issue is not None
    assert issue.learn_more_url == "https://www.hypernoesis.ai"

    conversation_api.add(sse({"type": "text", "text": "Γεια!"}))
    await _converse(hass, "γεια", "el")
    assert no_credits_issue(hass) is None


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
    assert no_credits_issue(hass) is not None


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
    assert no_credits_issue(hass) is None


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_payment_required_without_code(
    hass: HomeAssistant, conversation_api: ResponseQueue
) -> None:
    """A 402 without our code, for example from the host, is not about credits."""
    conversation_api.add(b"<html>Payment required</html>", status=402)
    result = await _converse(hass, "hello")
    assert _speech(result) == UNAVAILABLE
    assert no_credits_issue(hass) is None


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_refused_token_refreshed(
    hass: HomeAssistant, conversation_api: ResponseQueue, mock_api: AiohttpClientMocker
) -> None:
    """A token refused before it expires is refreshed and the request repeated."""
    mock_api.post(TOKEN_URL, json=NEW_TOKEN)
    conversation_api.add(b'{"code":"error.unauthorized"}', status=401)
    conversation_api.add(sse({"type": "text", "text": "Hi!"}))

    result = await _converse(hass, "hi")

    assert _speech(result) == "Hi!"
    assert len(conversation_api.requests) == 2
    assert len(calls(mock_api, "post", TOKEN_URL)) == 1
    headers = [
        headers["Authorization"]
        for _method, url, _data, headers in mock_api.mock_calls
        if url.path.endswith("/conversation")
    ]
    assert headers == ["Bearer access-1", "Bearer access-2"]
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.usefixtures("light_tool")
async def test_unauthorized_starts_reauth(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    conversation_api: ResponseQueue,
    mock_api: AiohttpClientMocker,
) -> None:
    """A token refused again after a refresh is spoken and starts reauth."""
    mock_api.post(TOKEN_URL, json=NEW_TOKEN)
    conversation_api.add(b'{"code":"error.unauthorized"}', status=401)
    conversation_api.add(b'{"code":"error.unauthorized"}', status=401)
    result = await _converse(hass, "γεια", "el")
    assert _speech(result).startswith("Χάθηκε η σύνδεση")
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]
    assert flows[0]["context"]["entry_id"] == setup_integration.entry_id


@pytest.mark.usefixtures("light_tool", "setup_integration")
async def test_unauthorized_without_code(
    hass: HomeAssistant, conversation_api: ResponseQueue, mock_api: AiohttpClientMocker
) -> None:
    """A 401 without our code, for example from a proxy, does not ask to sign in."""
    mock_api.post(TOKEN_URL, json=NEW_TOKEN)
    conversation_api.add(b"Unauthorized", status=401)
    conversation_api.add(b"Unauthorized", status=401)
    result = await _converse(hass, "hello")
    await hass.async_block_till_done()
    assert _speech(result) == UNAVAILABLE
    assert not hass.config_entries.flow.async_progress()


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
    assert _speech(result) == UNAVAILABLE


@pytest.mark.parametrize(
    "empty_round",
    [sse({"type": "done", "reason": "stop"}), sse(done=False)],
    ids=["done", "cut"],
)
@pytest.mark.usefixtures("setup_integration")
async def test_empty_round_after_tools(
    hass: HomeAssistant,
    conversation_api: ResponseQueue,
    light_tool: LightTool,
    empty_round: bytes,
) -> None:
    """An empty answer after a tool round ends the turn, it is not sent again."""
    conversation_api.add(
        sse(
            {
                "type": "tool_call",
                "id": "call-1",
                "name": "set_light",
                "args": {"name": "kitchen"},
            }
        )
    )
    for _ in range(MAX_TOOL_ROUNDS):
        conversation_api.add(empty_round)

    result = await _converse(hass, "toggle the kitchen light")

    assert len(conversation_api.requests) == 2
    assert len(light_tool.calls) == 1
    assert _speech(result) == UNAVAILABLE


@pytest.mark.usefixtures("setup_integration")
async def test_tool_calls_per_answer(
    hass: HomeAssistant, conversation_api: ResponseQueue, light_tool: LightTool
) -> None:
    """At most 32 tool calls of one answer run, as the server takes no more."""
    conversation_api.add(
        sse(
            *(
                {
                    "type": "tool_call",
                    "id": f"call-{index}",
                    "name": "set_light",
                    "args": {"name": f"light {index}"},
                }
                for index in range(MAX_TOOL_CALLS + 8)
            )
        )
    )
    conversation_api.add(sse({"type": "text", "text": "Done."}))

    result = await _converse(hass, "all lights")

    assert _speech(result) == "Done."
    assert len(light_tool.calls) == MAX_TOOL_CALLS
    messages = conversation_api.requests[1]["messages"]
    assert len(messages[-MAX_TOOL_CALLS - 1]["toolCalls"]) == MAX_TOOL_CALLS
    assert [message["role"] for message in messages[-MAX_TOOL_CALLS:]] == [
        "tool"
    ] * MAX_TOOL_CALLS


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


def test_convert_content_counts_utf16() -> None:
    """Limits count UTF-16 code units, as the server does: an emoji is two."""
    content = [
        conversation.SystemContent(content="system"),
        conversation.UserContent(content="😀" * 4_001),
    ]
    (message,) = convert_content(content)
    assert message["content"] == "😀" * 4_000


def test_convert_content_tool_calls() -> None:
    """An answer keeps 32 tool calls, and only their results."""
    calls_ = [
        llm.ToolInput(id=f"c{index}", tool_name="t", tool_args={})
        for index in range(MAX_TOOL_CALLS + 2)
    ]
    content = [
        conversation.SystemContent(content="system"),
        conversation.UserContent(content="go"),
        conversation.AssistantContent(agent_id=AGENT_ID, tool_calls=calls_),
        *(
            conversation.ToolResultContent(
                agent_id=AGENT_ID,
                tool_call_id=call.id,
                tool_name="t",
                **_result({"ok": True}),
            )
            for call in calls_
        ),
    ]
    messages = convert_content(content)
    assert len(messages[1]["toolCalls"]) == MAX_TOOL_CALLS
    assert len(messages) == 2 + MAX_TOOL_CALLS
    assert messages[-1]["toolCallId"] == f"c{MAX_TOOL_CALLS - 1}"


def _result(data: JsonObjectType) -> dict[str, Any]:
    """Return the tool result arguments for this Home Assistant version."""
    if tool_result := getattr(llm, "ToolResult", None):
        return {"result": tool_result(data=data)}
    return {"tool_result": data}
