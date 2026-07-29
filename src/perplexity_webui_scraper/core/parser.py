"""SSE line parsing and conversation state update logic.

This module handles all data extraction from the Perplexity SSE stream:
parsing raw bytes lines, processing structured JSON data chunks, extracting
clarifying questions, formatting citations, and updating conversation state.

All functions are pure (or near-pure) and operate on plain data structures,
making them independently testable without any HTTP or client machinery.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from orjson import JSONDecodeError, loads

from perplexity_webui_scraper._internal.constants import (
    CITATION_PATTERN,
    JSON_OBJECT_PATTERN,
)
from perplexity_webui_scraper._internal.exceptions import (
    RateLimitError,
    ResearchClarifyingQuestionsError,
    ResponseParsingError,
)


if TYPE_CHECKING:
    from re import Match

    from perplexity_webui_scraper._internal.types import CitationMode
    from perplexity_webui_scraper.core.response import SearchResultItem


def parse_sse_line(line: str | bytes) -> dict[str, Any] | None:
    """Parse a single SSE data line into a dict.

    SSE lines follow the format ``data: <json-payload>``.  Any line that does
    not start with this prefix is silently ignored.

    Args:
        line: A raw SSE line as bytes or a string.

    Returns:
        Deserialized JSON dict, or ``None`` if the line is not a data line.
    """
    if isinstance(line, bytes):
        if line.startswith(b"data: "):
            return loads(line[6:])
    elif line.startswith("data: "):
        return loads(line[6:])

    return None


def process_sse_data(
    data: dict[str, Any],
    search_results: list[SearchResultItem],
    citation_mode: CitationMode,
) -> tuple[str | None, list[str], list[SearchResultItem], dict[str, Any]]:
    """Process a single SSE data chunk and extract state updates.

    Handles both the schematized block format (``blocks`` key) and the
    plain text format (``text`` key).  Recognises ``FINAL`` and
    ``RESEARCH_CLARIFYING_QUESTIONS`` step types.

    Args:
        data: Deserialized SSE data dict.
        search_results: Current list of search results (used for citation
            formatting).
        citation_mode: Current citation rendering mode.

    Returns:
        A 4-tuple of ``(answer, chunks, updated_search_results, raw_data)``.
        Any element may be ``None`` / empty if the chunk does not contain it.

    Raises:
        ResearchClarifyingQuestionsError: If the response is a clarification
            request from Deep Research mode.
        ResponseParsingError: If the response has an unexpected structure or
            signals a failure status.
    """
    status = str(data.get("status", "")).upper()
    error_code = data.get("error_code")

    if error_code is not None:
        message = str(data.get("text") or error_code)

        if "RATE_LIMIT" in str(error_code).upper():
            raise RateLimitError(message)

        raise ResponseParsingError(
            f"Query processing failed: {message}",
            raw_data=str(data),
        )

    if status == "FAILED":
        raise ResponseParsingError(
            f"Query processing failed: {data.get('text', 'Unknown error')}",
            raw_data=str(data),
        )

    if not data.get("text") and "blocks" not in data:
        return None, [], search_results, {}

    # Schematized API: incremental markdown_block frames.
    #
    # While generating, Perplexity emits frames whose "text" field holds only
    # pro-search step metadata (no FINAL step) while the actual answer deltas
    # live in blocks[].markdown_block.chunks with progress == "IN_PROGRESS".
    # Those frames must be handled here, before the "text" branch below, or
    # the incremental content is dropped and the whole answer only surfaces on
    # the final frame — which kills token-by-token streaming for clients.
    if "blocks" in data:
        answer, chunks, updated, raw = _process_markdown_blocks(
            data["blocks"], search_results, citation_mode
        )
        if answer is not None:
            return answer, chunks, updated, raw

    # Schematized API format: blocks with workflow_block — use only when text is empty
    if "blocks" in data and not data.get("text"):
        return _process_blocks(data["blocks"], search_results, citation_mode)

    try:
        json_data = loads(data["text"])
    except KeyError as error:
        raise ValueError("Missing 'text' field in SSE data chunk") from error
    except JSONDecodeError:
        json_data = dict(data)
        json_data["answer"] = data.get("text")

    if isinstance(json_data, list):
        return _process_block_list(json_data, search_results, citation_mode)

    if isinstance(json_data, dict):
        updated_results, answer, chunks, raw = _extract_state(json_data, search_results, citation_mode)
        return answer, chunks, updated_results, raw

    raise ResponseParsingError(
        "Unexpected JSON structure in 'text' field",
        raw_data=str(json_data),
    )


def extract_clarifying_questions(item: dict[str, Any]) -> list[str]:
    """Extract clarifying question strings from a ``RESEARCH_CLARIFYING_QUESTIONS`` step.

    Handles all known content shapes:

    - ``{"questions": [...]}``
    - ``{"clarifying_questions": [...]}``
    - Any dict value that is a string containing ``"?"``
    - Plain list of strings
    - Plain string

    Args:
        item: The raw step item dict from the SSE block list.

    Returns:
        List of clarifying question strings.  Empty list if none found.
    """
    questions: list[str] = []
    content = item.get("content", {})

    if isinstance(content, dict):
        if "questions" in content:
            raw = content["questions"]
            if isinstance(raw, list):
                questions = [str(q) for q in raw if q]
        elif "clarifying_questions" in content:
            raw = content["clarifying_questions"]
            if isinstance(raw, list):
                questions = [str(q) for q in raw if q]
        elif not questions:
            for value in content.values():
                if isinstance(value, str) and "?" in value:
                    questions.append(value)
    elif isinstance(content, list):
        questions = [str(q) for q in content if q]
    elif isinstance(content, str):
        questions = [content]

    return questions


def format_citations(
    text: str | None,
    citation_mode: CitationMode,
    search_results: list[SearchResultItem],
) -> str | None:
    """Apply citation formatting to response text.

    Args:
        text: The raw answer text (may contain ``[1]``, ``[2]`` … markers).
        citation_mode: Controls rendering behaviour.
        search_results: Current search result list for URL lookup.

    Returns:
        Formatted text, or the original text if ``citation_mode == "default"``
        or the text is ``None`` / empty.
    """
    if not text or citation_mode == "default":
        return text

    def replacer(m: Match[str]) -> str:
        """Replace a single citation marker according to the current mode."""
        num = m.group(1)

        if not num.isdigit():
            return m.group(0)

        if citation_mode == "clean":
            return ""

        idx = int(num) - 1

        if 0 <= idx < len(search_results):
            url = search_results[idx].url or ""

            if citation_mode == "markdown" and url:
                return f"[{num}]({url})"

        return m.group(0)

    return CITATION_PATTERN.sub(replacer, text)


def _process_markdown_blocks(
    blocks: list[dict[str, Any]],
    search_results: list[SearchResultItem],
    citation_mode: CitationMode,
) -> tuple[str | None, list[str], list[SearchResultItem], dict[str, Any]]:
    """Extract answer text from the schematized ``markdown_block`` shape.

    Perplexity streams the answer through frames carrying::

        blocks: [
            {
                "intended_usage": "ask_text",
                "markdown_block": {
                    "progress": "IN_PROGRESS",
                    "chunks": ["one two t"],
                    "chunk_starting_offset": 0,
                },
            },
            ...
        ]

    ``IN_PROGRESS`` frames carry only the newly produced chunks (the offset is
    a chunk index, not a character index), so callers must accumulate them.
    The terminal ``DONE`` frame repeats the full chunk list and adds a complete
    ``answer`` field.

    Args:
        blocks: The ``blocks`` list from an SSE frame.
        search_results: Current search results, used for citation formatting.
        citation_mode: Citation rendering mode.

    Returns:
        Same 4-tuple as :func:`process_sse_data`.  ``answer`` is ``None`` when
        no ``ask_text`` markdown block is present, signalling the caller to try
        another strategy.
    """
    for block in blocks:
        if block.get("intended_usage") != "ask_text":
            continue

        mb = block.get("markdown_block")

        if not isinstance(mb, dict):
            continue

        raw_chunks = [c for c in (mb.get("chunks") or []) if c]
        # DONE frames provide the assembled answer; IN_PROGRESS ones do not,
        # so fall back to joining the chunks carried by this frame.
        answer_text = mb.get("answer") or ("".join(raw_chunks) if raw_chunks else None)

        if answer_text is None:
            continue

        formatted_answer = format_citations(answer_text, citation_mode, search_results)
        formatted_chunks = [
            formatted
            for chunk in raw_chunks
            for formatted in (format_citations(chunk, citation_mode, search_results),)
            if formatted is not None
        ]

        # Signal to the caller that these chunks extend the answer rather than
        # replace it, so it can accumulate instead of overwriting.  Consumed
        # (and removed) by Conversation._apply_sse_data.
        raw: dict[str, Any] = {}

        if not mb.get("answer"):
            raw["_markdown_incremental"] = True

        return formatted_answer, formatted_chunks, search_results, raw

    return None, [], search_results, {}


def _process_blocks(
    blocks: list[dict[str, Any]],
    search_results: list[SearchResultItem],
    citation_mode: CitationMode,
) -> tuple[str | None, list[str], list[SearchResultItem], dict[str, Any]]:
    """Process schematized API blocks (workflow_block format).

    Extracts text from workflow_block → steps → items → payload.text_payload.text.
    Also collects web_results from sources_payload items.
    """
    from perplexity_webui_scraper.core.response import SearchResultItem  # noqa: PLC0415

    answer: str | None = None
    chunks: list[str] = []
    updated_results = search_results

    for block in blocks:
        if block.get("intended_usage") != "ask_text":
            continue

        wb = block.get("workflow_block", {})
        if wb.get("status") != "WORKFLOW_COMPLETED":
            continue

        for step in wb.get("steps", []):
            for item in step.get("items", []):
                payload = item.get("payload", {})

                # Extract text from text_payload
                tp = payload.get("text_payload", {})
                if tp.get("text"):
                    answer = tp["text"]
                    if tp.get("chunks"):
                        chunks = tp["chunks"]

                # Extract sources from sources_payload
                sp = payload.get("sources_payload", {})
                if sp.get("sources"):
                    updated_results = [
                        SearchResultItem(
                            title=s.get("title") or s.get("name"),
                            snippet=s.get("snippet"),
                            url=s.get("url"),
                        )
                        for s in sp["sources"]
                        if isinstance(s, dict)
                    ]

    formatted_answer = format_citations(answer, citation_mode, updated_results)
    formatted_chunks = [
        c for c in chunks
        if c is not None
        and (fc := format_citations(c, citation_mode, updated_results)) is not None
    ]

    return formatted_answer, formatted_chunks, updated_results, {}


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _process_block_list(
    block_list: list[Any],
    search_results: list[SearchResultItem],
    citation_mode: CitationMode,
) -> tuple[str | None, list[str], list[SearchResultItem], dict[str, Any]]:
    """Process a list of step blocks, looking for FINAL or clarifying questions.

    Args:
        block_list: List of step dicts from the ``text`` field.
        search_results: Current search results for citation lookup.
        citation_mode: Citation rendering mode.

    Returns:
        Same 4-tuple as :func:`process_sse_data`.

    Raises:
        ResearchClarifyingQuestionsError: If a clarification step is found.
    """
    for item in block_list:
        step_type = item.get("step_type")

        if step_type == "RESEARCH_CLARIFYING_QUESTIONS":
            questions = extract_clarifying_questions(item)
            raise ResearchClarifyingQuestionsError(questions)

        if step_type == "FINAL":
            raw_content: dict[str, Any] = item.get("content", {})
            answer_content = raw_content.get("answer")

            answer_data: dict[str, Any]

            if isinstance(answer_content, str) and JSON_OBJECT_PATTERN.match(answer_content):
                from orjson import loads as _loads  # noqa: PLC0415

                answer_data = _loads(answer_content)
            else:
                answer_data = raw_content

            updated, answer, chunks, raw = _extract_state(answer_data, search_results, citation_mode)
            return answer, chunks, updated, raw

    return None, [], search_results, {}


def _extract_state(
    answer_data: dict[str, Any],
    current_results: list[SearchResultItem],
    citation_mode: CitationMode,
) -> tuple[list[SearchResultItem], str | None, list[str], dict[str, Any]]:
    """Extract answer, chunks, and search results from a parsed answer dict.

    Args:
        answer_data: The dict containing ``answer``, ``chunks``, ``web_results``.
        current_results: Previous search results (used if none in this chunk).
        citation_mode: Citation rendering mode.

    Returns:
        4-tuple of ``(search_results, answer, chunks, raw_data)``.
    """
    from perplexity_webui_scraper.core.response import SearchResultItem  # noqa: PLC0415

    web_results = answer_data.get("web_results", [])
    updated_results = current_results

    if web_results:
        updated_results = [
            SearchResultItem(
                title=r.get("name"),
                snippet=r.get("snippet"),
                url=r.get("url"),
            )
            for r in web_results
            if isinstance(r, dict)
        ]

    answer_text: str | None = answer_data.get("answer")
    formatted_answer = format_citations(answer_text, citation_mode, updated_results)

    raw_chunks: list[Any] = answer_data.get("chunks", [])
    formatted_chunks: list[str] = []

    if raw_chunks:
        formatted_chunks = [
            c
            for chunk in raw_chunks
            if chunk is not None
            for c in (format_citations(chunk, citation_mode, updated_results),)
            if c is not None
        ]

    return updated_results, formatted_answer, formatted_chunks, answer_data
