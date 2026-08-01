"""Shared helpers for building queries and conversation configs from API requests."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perplexity_webui_scraper.config.conversation import ConversationConfig
from perplexity_webui_scraper.core.response import Coordinates


if TYPE_CHECKING:
    from perplexity_webui_scraper._internal.types import FileInput
    from perplexity_webui_scraper.api.schemas.request import (
        ChatCompletionRequest,
        PerplexityExtensions,
    )

_JSON_SYSTEM_PROMPT = (
    "Respond ONLY with valid JSON. Do not include any prose, explanation, or markdown fences outside the JSON object."
)

# Instruction injected to prevent Perplexity from using its internal code execution
# environment instead of displaying code in the response text.
_CODE_DISPLAY_INSTRUCTION = (
    "IMPORTANT: You do NOT have access to any code execution tools or sandbox. "
    "Always include ALL code directly in your response as markdown code blocks. "
    "Never reference external files like 'output/xxx.py' or claim code is 'ready in' a file. "
    "Never output XML tool-call tags like <execute_code> — write the full code inline."
)


def build_query_and_files(
    request: ChatCompletionRequest,
) -> tuple[str, list[FileInput]]:
    """Extract the query string and file attachments from message history.

    System messages are prepended with ``[System]: `` prefix.  User and
    assistant messages follow in order.  Base64 ``image_url`` parts are
    decoded into ``(bytes, filename, mimetype)`` tuples.

    When ``perplexity.response_format == "json_object"``, a JSON-output
    instruction is injected as the leading system message.

    Args:
        request: Validated :class:`ChatCompletionRequest`.

    Returns:
        ``(query_text, files)`` tuple.
    """
    parts: list[str] = []
    files: list[FileInput] = []

    # Always inject the code-display instruction to prevent Perplexity from
    # using its internal code execution sandbox instead of showing code inline.
    # Appended to the last user message (not as a [System] prefix) so the model
    # treats it as a user constraint rather than a fake system directive it can dismiss.
    _inject_code_instruction = True

    if request.perplexity is not None and request.perplexity.response_format == "json_object":
        parts.insert(0, f"[System]: {_JSON_SYSTEM_PROMPT}")

    for msg in request.messages:
        text = msg.text()

        match msg.role:
            case "system" | "developer":
                if text:
                    parts.insert(0, f"[System]: {text}")
            case "user" | "assistant":
                # If assistant message has tool_calls, append them as text
                if msg.tool_calls:
                    tool_text = _format_tool_calls(msg.tool_calls)
                    if text:
                        parts.append(f"{text}\n{tool_text}")
                    else:
                        parts.append(tool_text)
                elif text:
                    parts.append(text)
            case "tool":
                # Convert tool result to a user-role text message for Perplexity
                tool_id = msg.tool_call_id or "unknown"
                parts.append(f"[Tool Result ({tool_id})]:\n{text}")

        files.extend(msg.image_bytes())

    # Append the code-display instruction to the last part (the latest user message)
    # so the model treats it as a user constraint, not a dismissible system directive.
    if _inject_code_instruction and parts:
        parts[-1] = f"{parts[-1]}\n\n{_CODE_DISPLAY_INSTRUCTION}"

    return "\n\n".join(parts), files


def _format_tool_calls(tool_calls: list) -> str:
    """Format assistant tool_calls as text for Perplexity consumption.

    Args:
        tool_calls: List of ToolCall objects from the assistant message.

    Returns:
        Text representation of the tool calls.
    """
    lines: list[str] = ["[Tool Calls:]"]
    for tc in tool_calls:
        name = tc.function.name
        args = tc.function.arguments
        lines.append(f"  - {name}({args}) [id: {tc.id}]")
    return "\n".join(lines)


def build_conversation_config(
    model: str,
    ext: PerplexityExtensions | None,
) -> ConversationConfig:
    """Build a :class:`ConversationConfig` from a model ID and Perplexity extensions.

    Args:
        model: Model ID from the request.
        ext: Optional :class:`PerplexityExtensions` block.

    Returns:
        Fully populated :class:`ConversationConfig`.
    """
    if ext is None:
        return ConversationConfig(model=model)

    coordinates: Coordinates | None = None

    if ext.coordinates is not None:
        coordinates = Coordinates(
            latitude=ext.coordinates.latitude,
            longitude=ext.coordinates.longitude,
        )

    return ConversationConfig(
        model=model,
        citation_mode=ext.citation_mode or "clean",
        search_focus=ext.search_focus or "web",
        source_focus=ext.source_focus or "web",
        time_range=ext.time_range or "all",
        save_to_library=ext.save_to_library,
        language=ext.language or "en-US",
        timezone=ext.timezone,
        coordinates=coordinates,
        space_uuid=ext.space_uuid,
        allow_risky_model=ext.allow_risky_model,
        custom_model_mode=ext.custom_model_mode,
    )
