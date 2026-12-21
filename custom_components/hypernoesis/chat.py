"""Turn a chat log into a conversation request within the limits of the API."""

from collections.abc import Callable, Iterable
import re
from typing import Any

from homeassistant.components import conversation
from homeassistant.helpers import llm
from homeassistant.helpers.json import json_dumps

from .text import truncate_utf16

try:
    from probatio import to_openapi
except ImportError:  # Home Assistant 2026.8 still uses voluptuous
    to_openapi = None
    from voluptuous_openapi import OpenApiVersion, convert

MAX_MESSAGES = 200
MAX_USER_CHARS = 8_000
MAX_ASSISTANT_CHARS = 20_000
MAX_TOOLS = 128
MAX_TOOL_CALLS = 32
MAX_TOOL_DESCRIPTION_CHARS = 4_000
MAX_HOME_CHARS = 100_000
MAX_BODY_BYTES = 1_000_000
# Text limits count UTF-16 code units, as the server does.
# Room for the JSON around the messages and for any difference in encoding.
BODY_MARGIN_BYTES = 10_000
TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")

type Message = dict[str, Any]


def build_request(chat_log: conversation.ChatLog, language: str) -> dict[str, Any]:
    """Return the body of a conversation request for the chat log."""
    system = chat_log.content[0]
    home = system.content if isinstance(system, conversation.SystemContent) else ""
    body: dict[str, Any] = {
        "language": language,
        "messages": [],
        "tools": format_tools(chat_log.llm_api),
        "home": truncate_utf16(home.strip(), MAX_HOME_CHARS),
    }
    budget = MAX_BODY_BYTES - BODY_MARGIN_BYTES - _size(body)
    body["messages"] = trim_messages(convert_content(chat_log.content), budget)
    return body


def format_tools(llm_api: llm.APIInstance | None) -> list[dict[str, Any]]:
    """Return the tools in the format of the API, leaving out names it refuses."""
    if llm_api is None:
        return []
    tools = [
        {
            "name": tool.name,
            "description": truncate_utf16(
                tool.description or "", MAX_TOOL_DESCRIPTION_CHARS
            ),
            "parameters": _json_schema(tool.parameters, llm_api.custom_serializer),
        }
        for tool in llm_api.tools
        if TOOL_NAME.fullmatch(tool.name)
    ]
    return tools[:MAX_TOOLS]


# Adapted from Home Assistant's OpenAI Conversation integration (Apache-2.0,
# see NOTICE).
def _json_schema(
    schema: Any, custom_serializer: Callable[[Any], Any] | None
) -> dict[str, Any]:
    """Convert the schema of a tool's parameters to JSON Schema."""
    if to_openapi is not None:
        return to_openapi(
            schema, custom_serializer=custom_serializer, openapi_version="3.1.0"
        )
    return convert(
        schema,
        custom_serializer=custom_serializer,
        openapi_version=OpenApiVersion.V3_1,
    )


def convert_content(content: Iterable[conversation.Content]) -> list[Message]:
    """Convert the chat log to messages; the system prompt is sent apart."""
    messages: list[Message] = []
    tool_call_ids: set[str] = set()
    for item in content:
        if isinstance(item, conversation.UserContent):
            messages.append(
                {
                    "role": "user",
                    "content": truncate_utf16(item.content, MAX_USER_CHARS),
                }
            )
        elif isinstance(item, conversation.AssistantContent):
            message: Message = {"role": "assistant"}
            if item.content:
                message["content"] = truncate_utf16(item.content, MAX_ASSISTANT_CHARS)
            # Results of the calls left out are left out too, as their ids are
            # never seen.
            if tool_calls := [
                {"id": call.id, "name": call.tool_name, "args": call.tool_args}
                for call in item.tool_calls or ()
                if not call.external
            ][:MAX_TOOL_CALLS]:
                message["toolCalls"] = tool_calls
                tool_call_ids.update(call["id"] for call in tool_calls)
            if len(message) > 1:
                messages.append(message)
        elif (
            isinstance(item, conversation.ToolResultContent)
            and item.tool_call_id in tool_call_ids
        ):
            messages.append(
                {
                    "role": "tool",
                    "toolCallId": item.tool_call_id,
                    "toolName": item.tool_name,
                    "result": _tool_result_data(item),
                }
            )
    return messages


def _tool_result_data(item: conversation.ToolResultContent) -> Any:
    """Return the data of a tool result."""
    # Home Assistant 2026.12 wraps it in a ToolResult and deprecates tool_result.
    if (result := getattr(item, "result", None)) is not None:
        return result.data
    return item.tool_result


def trim_messages(messages: list[Message], budget: int) -> list[Message]:
    """Drop the oldest turns until the messages fit the count and the bytes.

    A turn starts at a user message and is dropped whole, so no tool result
    loses its tool call and the messages never start with a tool result. A
    single turn that is still too long loses its oldest tool rounds.
    """
    blocks: list[list[Message]] = []
    for message in messages:
        if message["role"] == "tool" and blocks:
            blocks[-1].append(message)
        else:
            blocks.append([message])

    def fits() -> bool:
        return (
            sum(len(block) for block in blocks) <= MAX_MESSAGES
            and sum(_size(message) + 1 for block in blocks for message in block)
            <= budget
        )

    while not fits() and (next_turn := _next_turn(blocks)) is not None:
        del blocks[:next_turn]
    while not fits() and len(blocks) > 2:
        del blocks[1]
    return [message for block in blocks for message in block]


def _next_turn(blocks: list[list[Message]]) -> int | None:
    """Return the index of the block that starts the second turn."""
    for index, block in enumerate(blocks[1:], start=1):
        if block[0]["role"] == "user":
            return index
    return None


def _size(value: Any) -> int:
    """Return the size of a value as JSON in bytes."""
    return len(json_dumps(value).encode())
