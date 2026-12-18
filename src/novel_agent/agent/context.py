"""Pure helpers for compacting and interpreting agent context."""

from __future__ import annotations

import json
import re
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from novel_agent.agent.state import AgentState

MAX_HYPOTHESES = 8


def compact_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str)


def current_task(state: AgentState) -> dict[str, Any] | None:
    task_id = state.get("current_task_id")
    return next(
        (task for task in state.get("plan", []) if task.get("task_id") == task_id),
        None,
    )


def first_pending_task_id(plan: list[dict[str, Any]]) -> str | None:
    for task in plan:
        if task.get("status") in {"pending", "in_progress"}:
            return str(task.get("task_id"))
    return None


def tool_call_fingerprints(message: AIMessage) -> list[str]:
    return [
        f"{call.get('name')}:{json.dumps(call.get('args', {}), ensure_ascii=False, sort_keys=True)}"
        for call in message.tool_calls
    ]


def normalized_quote(value: str) -> str:
    return re.sub(r"\s+", "", value).strip("，。；：、,.!！?？\"'“”‘’")


def bounded_unique(values: list[str], limit: int) -> list[str]:
    unique = list(
        dict.fromkeys(value.strip() for value in values if value and value.strip())
    )
    return unique[-limit:]


def research_history(messages: list[Any]) -> list[Any]:
    """只保留原问题，避免把已经处理的大段工具结果反复发给模型。"""

    first_human = next(
        (message for message in messages if isinstance(message, HumanMessage)),
        None,
    )
    return [first_human] if first_human is not None else []


def conversation_messages(state: AgentState) -> list[Any]:
    """Convert persisted Q/A turns into role-correct, tool-free chat context."""

    messages: list[Any] = []
    for turn in state.get("conversation_history", [])[-10:]:
        question = str(turn.get("question") or "").strip()
        answer = str(turn.get("answer") or "").strip()
        if question and answer:
            messages.extend(
                [HumanMessage(content=question), AIMessage(content=answer)]
            )
    return messages


def evidence_summary(
    evidence: list[dict[str, Any]],
    *,
    limit: int | None = None,
    include_quote: bool = False,
) -> list[dict[str, Any]]:
    selected = evidence[-limit:] if limit is not None else evidence
    keys = ["evidence_id", "task_id", "claim", "chunk_id", "supports"]
    if include_quote:
        keys.extend(
            ["quote", "section_title", "start_line", "end_line", "interpretation"]
        )
    return [{key: item.get(key) for key in keys} for item in selected]


def hypothesis_summary(
    hypotheses: list[dict[str, Any]], limit: int = MAX_HYPOTHESES
) -> list[dict[str, Any]]:
    keys = ["hypothesis_id", "statement", "confidence", "status"]
    return [{key: item.get(key) for key in keys} for item in hypotheses[-limit:]]


def latest_tool_exchange(messages: list[Any]) -> tuple[int, list[ToolMessage]]:
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if isinstance(message, AIMessage):
            if not message.tool_calls:
                return -1, []
            return index, [
                candidate
                for candidate in messages[index + 1 :]
                if isinstance(candidate, ToolMessage)
            ]
    return -1, []


def recent_search_hits(messages: list[Any]) -> list[dict[str, Any]]:
    """Keep a few locations from the latest tool round so research can read them next."""

    _, tool_messages = latest_tool_exchange(messages)
    hits = []
    for message in tool_messages:
        if message.name != "search_novel":
            continue
        result = decode_tool_result(message.content)
        if not isinstance(result, list):
            continue
        for hit in result[:3]:
            if isinstance(hit, dict) and hit.get("chunk_id"):
                hits.append({
                    "chunk_id": hit["chunk_id"],
                    "section_id": hit.get("section_id"),
                    "section_title": hit.get("section_title"),
                    "preview": str(hit.get("snippet") or "")[:160],
                })
    return hits


def recent_book_sections(messages: list[Any]) -> list[dict[str, Any]]:
    """Retain the last directory page so later rounds can use its section IDs."""

    for message in reversed(messages):
        if not isinstance(message, ToolMessage) or message.name != "get_book_structure":
            continue
        result = decode_tool_result(message.content)
        if isinstance(result, dict) and result.get("sections"):
            return [
                {"section_id": section["section_id"], "title": section["title"]}
                for section in result["sections"][:20]
            ]
    return []


def evidence_source(
    tool_results: list[dict[str, Any]], chunk_id: str, quote: str
) -> dict[str, Any] | None:
    """Find the narrowest passage in this round that actually contains the quote."""

    matches = []
    for tool in tool_results:
        field = {"search_novel": "snippet", "read_context": "text", "read_section": "text"}.get(
            tool["tool_name"]
        )
        result = tool["tool_result"]
        if field is None or not isinstance(result, list):
            continue
        matches.extend(item for item in result if item["chunk_id"] == chunk_id and quote in item[field])
    return min(matches, key=lambda item: item["end_line"] - item["start_line"], default=None)


def decode_tool_result(content: Any) -> Any:
    if not isinstance(content, str):
        return content
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return content


_COMPLEX_QUESTION_MARKERS = (
    "分析", "为什么", "为何", "如何体现", "变化", "成长", "关系", "动机", "原因",
    "意义", "象征", "主题", "对比", "评价", "解读", "发展", "矛盾", "影响", "阶段",
)


def is_simple_question(question: str) -> bool:
    normalized = re.sub(r"\s+", "", question)
    return len(normalized) <= 60 and not any(
        marker in normalized for marker in _COMPLEX_QUESTION_MARKERS
    )
