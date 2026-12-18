"""Implementations of the planner, researcher, assessor, replanner, and writer."""

from __future__ import annotations

import json
import time
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.tools import BaseTool

from novel_agent.agent.context import (
    bounded_unique as _bounded_unique,
    compact_json as _json,
    conversation_messages as _conversation_messages,
    current_task as _current_task,
    decode_tool_result as _tool_result,
    evidence_source as _evidence_source,
    evidence_summary as _evidence_summary,
    first_pending_task_id as _first_pending_task_id,
    hypothesis_summary as _hypothesis_summary,
    is_simple_question,
    latest_tool_exchange as _latest_tool_exchange,
    normalized_quote as _normalized_quote,
    recent_book_sections as _recent_book_sections,
    recent_search_hits as _recent_search_hits,
    research_history as _research_history,
    tool_call_fingerprints as _tool_call_fingerprints,
)
from novel_agent.agent.prompts import (
    ASSESSOR_PROMPT,
    PLANNER_PROMPT,
    REPLANNER_PROMPT,
    RESEARCHER_PROMPT,
    WRITER_PROMPT,
)
from novel_agent.agent.schemas import AssessmentOutput, PlanOutput, ReplanOutput
from novel_agent.agent.state import AgentState
from novel_agent.corpus.repository import NovelCorpus
from novel_agent.runtime.config import (
    structured_output_retries as configured_structured_retries,
)
from novel_agent.runtime.structured_output import DiagnosticCallback, invoke_structured
from novel_agent.runtime.tracing import ModelUsageCallback, model_usage_event

MAX_UNRESOLVED_QUESTIONS = 8
MAX_SUGGESTED_QUERIES = 5
MAX_HYPOTHESES = 8
MAX_RESEARCH_EVIDENCE = 6


class AgentNodes:
    """状态图中各节点的实现。

    节点接收完整 AgentState，但只返回本轮发生变化的字段。Planner、Assessor 和
    Replanner 要求模型返回 Pydantic 结构；Researcher 允许模型通过
    tool_calls 自主选择检索工具，Writer 则直接接收 Markdown 文本。
    """

    def __init__(
        self,
        model: BaseChatModel,
        tools: list[BaseTool],
        corpus: NovelCorpus,
        *,
        structured_retries: int | None = None,
        on_diagnostic: DiagnosticCallback | None = None,
        on_model_usage: ModelUsageCallback | None = None,
    ):
        self.model = model
        self.corpus = corpus
        self.structured_retries = (
            configured_structured_retries()
            if structured_retries is None
            else structured_retries
        )
        self.on_diagnostic = on_diagnostic
        self.on_model_usage = on_model_usage

        # Researcher 绑定真实工具；Planner、Assessor 和 Replanner 绑定输出
        # schema。Writer 使用未绑定工具的基础模型，避免兼容接口忽略 named
        # tool_choice 时丢弃已经生成的最终正文。
        self.research_model = model.bind_tools(tools)
        structured_options = {"method": "function_calling", "include_raw": True}
        self.plan_model = model.with_structured_output(PlanOutput, **structured_options)
        self.assess_model = model.with_structured_output(AssessmentOutput, **structured_options)
        self.replan_model = model.with_structured_output(ReplanOutput, **structured_options)

    def _invoke_structured(
        self, runnable: Any, messages: list[Any], schema: type[Any], source_node: str
    ) -> Any:
        return invoke_structured(
            runnable,
            messages,
            schema,
            source_node=source_node,
            retries=self.structured_retries,
            on_diagnostic=self.on_diagnostic,
            on_model_usage=self.on_model_usage,
        ).value

    def planner(self, state: AgentState) -> dict[str, Any]:
        """把用户问题拆成最多三个可调查任务，并激活第一个任务。

        简单事实题不值得多调用一次模型，因此直接走本地生成的单任务计划。
        """

        if is_simple_question(state["question"]):
            return {
                "question_mode": "simple",
                "plan": [{
                    "task_id": "T1",
                    "description": "查找能够直接回答问题的原文",
                    "status": "in_progress",
                }],
                "current_task_id": "T1",
            }

        output = self._invoke_structured(
            self.plan_model,
            [
                SystemMessage(content=PLANNER_PROMPT),
                *_conversation_messages(state),
                HumanMessage(content=state["question"]),
            ],
            PlanOutput,
            "planner",
        )
        tasks = [task.model_dump() for task in output.tasks[:3]]
        if not tasks:
            tasks = [{
                "task_id": "T1",
                "description": "查找与问题直接相关的原文",
                "status": "pending",
            }]
        tasks[0]["status"] = "in_progress"
        return {"question_mode": "complex", "plan": tasks, "current_task_id": tasks[0]["task_id"]}

    def researcher(self, state: AgentState) -> dict[str, Any]:
        """根据当前任务和证据缺口，决定下一次要调用哪些小说检索工具。"""

        # 在调用模型前先执行硬预算检查，保证调查循环一定能够结束。
        if state["step_count"] >= state["max_steps"]:
            return {
                "messages": [AIMessage(content="已达到最大调查步数，进入证据审查。")],
                "termination_reason": "max_steps_reached",
            }

        # 传递目录 ID 和少量命中预览，便于限定章节并读取上下文。
        current_attempts = state["task_attempts"].get(state.get("current_task_id"), 0)
        context = {
            "current_task": _current_task(state),
            "plan_status": [
                {"task_id": task.get("task_id"), "status": task.get("status")}
                for task in state["plan"]
            ],
            "verified_evidence": _evidence_summary(state["evidence"], limit=MAX_RESEARCH_EVIDENCE),
            "unresolved_questions": state["unresolved_questions"][-MAX_UNRESOLVED_QUESTIONS:],
            "suggested_queries": state["suggested_queries"][-MAX_SUGGESTED_QUERIES:],
            "remaining_steps": state["max_steps"] - state["step_count"],
            "remaining_task_attempts": max(0, state["max_task_attempts"] - current_attempts),
            "recent_book_sections": _recent_book_sections(state["messages"]),
            "recent_search_hits": _recent_search_hits(state["messages"]),
            "recent_tool_calls": [
                {
                    "tool": item.get("tool"),
                    "args": item.get("args", {}),
                    "fingerprint": item.get("fingerprint"),
                    "ok": item.get("ok"),
                }
                for item in state["tool_call_history"][-3:]
            ],
        }
        messages = [
            SystemMessage(content=RESEARCHER_PROMPT),
            *_conversation_messages(state),
            *_research_history(state["messages"]),
            HumanMessage(content="当前状态：\n" + _json(context)),
        ]
        started = time.perf_counter()
        response = self.research_model.invoke(messages)
        if self.on_model_usage is not None:
            self.on_model_usage(model_usage_event(response, "researcher", time.perf_counter() - started))
        if not isinstance(response, AIMessage):
            response = AIMessage(content=str(response))
        if len(response.tool_calls) > 2:
            response = response.model_copy(update={"tool_calls": response.tool_calls[:2]})

        # 同一调用连续出现通常表示模型陷入循环。这里主动熔断，让 Assessor
        # 使用已有证据收尾，而不是继续浪费步数。
        fingerprints = _tool_call_fingerprints(response)
        recent_fingerprints = [item.get("fingerprint") for item in state["tool_call_history"][-2:]]
        if fingerprints and all(recent_fingerprints.count(item) >= 2 for item in fingerprints):
            return {
                "messages": [AIMessage(content="检测到连续重复工具调用，进入证据审查。")],
                "step_count": state["step_count"] + 1,
                "termination_reason": "repeated_tool_call",
            }
        return {"messages": [response], "step_count": state["step_count"] + 1}

    def assessor(self, state: AgentState) -> dict[str, Any]:
        """审查本轮工具结果，并充当整个调查循环的决策中心。

        该节点会：提取并校验证据、维护假设和任务状态、记录工具调用，最后
        生成 review。路由函数根据 review 决定继续 Researcher、进入 Replanner，
        或交给 Writer。
        """

        # 找到最近一次 AI tool_calls 及其对应的 ToolMessage。ToolNode 只负责
        # 执行工具，工具结果的业务含义统一在这里解释。
        last_call_index, tool_messages = _latest_tool_exchange(state["messages"])
        current_task_id = state.get("current_task_id") or "unassigned"
        attempts_after_round = state["task_attempts"].get(current_task_id, 0) + int(bool(tool_messages))
        tool_results = [
            {"tool_name": message.name, "tool_result": _tool_result(message.content)}
            for message in tool_messages
        ]
        prompt_data = {
            "current_task": _current_task(state),
            "question_mode": state["question_mode"],
            "plan": state["plan"],
            "existing_evidence": _evidence_summary(state["evidence"]),
            "existing_hypotheses": _hypothesis_summary(state["hypotheses"]),
            "unresolved_questions": state["unresolved_questions"][-MAX_UNRESOLVED_QUESTIONS:],
            "tool_results": tool_results,
            "steps": {"used": state["step_count"], "maximum": state["max_steps"]},
            "task_attempts": {"used": attempts_after_round, "maximum": state["max_task_attempts"]},
            "remaining_replans": state["max_replans"] - state["replan_count"],
        }
        output = self._invoke_structured(
            self.assess_model,
            [
                SystemMessage(content=ASSESSOR_PROMPT),
                *_conversation_messages(state),
                HumanMessage(content=state["question"]),
                HumanMessage(content="当前状态与当轮工具结果：\n" + _json(prompt_data)),
            ],
            AssessmentOutput,
            "assessor",
        )

        # 引文须来自当轮可引用的原文。用工具返回的位置覆盖模型填的出处。
        existing_ids = {item["evidence_id"] for item in state["evidence"]}
        existing_quotes = {
            _normalized_quote(str(item.get("quote", "")))
            for item in state["evidence"]
            if _normalized_quote(str(item.get("quote", "")))
        }
        evidence = list(state["evidence"])
        rejected_quotes: list[str] = []
        current_count = sum(item.get("task_id") == current_task_id for item in evidence)
        remaining_capacity = max(0, state["max_evidence_per_task"] - current_count)
        for item in output.evidence[:3]:
            if remaining_capacity <= 0:
                break
            if item.evidence_id in existing_ids:
                continue
            normalized_quote = _normalized_quote(item.quote)
            if not normalized_quote or normalized_quote in existing_quotes:
                continue
            source = _evidence_source(tool_results, item.chunk_id, item.quote.strip())
            try:
                valid = source is not None and self.corpus.validate_quote(item.chunk_id, item.quote)
            except KeyError:
                valid = False
            if source is None or not valid:
                rejected_quotes.append(item.evidence_id)
                continue
            evidence_item = item.model_dump()
            evidence_item.update(
                task_id=current_task_id,
                section_title=source["section_title"],
                start_line=source["start_line"],
                end_line=source["end_line"],
            )
            evidence.append(evidence_item)
            existing_ids.add(item.evidence_id)
            existing_quotes.add(normalized_quote)
            remaining_capacity -= 1

        # 假设允许随着新证据被 revised/rejected；相同 ID 会覆盖旧版本。
        hypothesis_by_id = {item["hypothesis_id"]: item for item in state["hypotheses"]}
        for hypothesis in output.hypotheses:
            hypothesis_by_id[hypothesis.hypothesis_id] = hypothesis.model_dump()
        hypotheses = list(hypothesis_by_id.values())
        hypotheses.sort(key=lambda item: item.get("status") not in {"active", "revised"})
        hypotheses = hypotheses[:MAX_HYPOTHESES]

        # 将 ToolMessage 与发起它的 tool_call 重新配对，供重复调用检测和 UI 展示。
        history = list(state["tool_call_history"])
        calls_by_id: dict[str, dict[str, Any]] = {}
        if last_call_index >= 0:
            call_message = state["messages"][last_call_index]
            if isinstance(call_message, AIMessage):
                calls_by_id = {str(call.get("id")): call for call in call_message.tool_calls}
        for tool_message in tool_messages:
            matching_call = calls_by_id.get(str(tool_message.tool_call_id), {})
            fingerprint = (
                f"{matching_call.get('name')}:{json.dumps(matching_call.get('args', {}), ensure_ascii=False, sort_keys=True)}"
                if matching_call
                else f"{tool_message.name}:unknown"
            )
            content = str(tool_message.content)
            parsed_result = _tool_result(tool_message.content)
            history.append({
                "tool": tool_message.name,
                "args": matching_call.get("args", {}),
                "fingerprint": fingerprint,
                "ok": not (isinstance(parsed_result, dict) and "error" in parsed_result),
                "result_size_chars": len(content),
                "rejected_evidence_ids": rejected_quotes,
                "graph_version": parsed_result.get("graph_version") if isinstance(parsed_result, dict) else None,
                "truncated": parsed_result.get("truncated", False) if isinstance(parsed_result, dict) else False,
            })

        unresolved = _bounded_unique(
            [*state["unresolved_questions"], *output.unresolved_questions],
            MAX_UNRESOLVED_QUESTIONS,
        )
        suggested_queries = _bounded_unique(output.suggested_queries, MAX_SUGGESTED_QUERIES)
        task_attempts = dict(state["task_attempts"])
        if tool_messages:
            task_attempts[current_task_id] = attempts_after_round

        # 任务只有在 Assessor 判定完成且至少拥有一条有效证据时才能 completed；
        # 达到单任务尝试上限仍无证据时标为 blocked，避免卡死在一个任务上。
        plan = [dict(task) for task in state["plan"]]
        completed = set(output.completed_task_ids)
        evidence_task_ids = {item.get("task_id") for item in evidence}
        for task in plan:
            if task["task_id"] in completed and task["task_id"] in evidence_task_ids:
                task["status"] = "completed"

        current_task = next((task for task in plan if task.get("task_id") == current_task_id), None)
        if (
            current_task is not None
            and current_task.get("status") == "in_progress"
            and task_attempts.get(str(current_task_id), 0) >= state["max_task_attempts"]
        ):
            current_task["status"] = "completed" if current_task_id in evidence_task_ids else "blocked"

        next_task_id = output.next_task_id
        available_ids = {
            task["task_id"] for task in plan if task.get("status") in {"pending", "in_progress"}
        }
        if next_task_id not in available_ids:
            next_task_id = _first_pending_task_id(plan)
        for task in plan:
            if task["task_id"] == next_task_id and task["status"] == "pending":
                task["status"] = "in_progress"

        # “模型认为证据充分”还不够：计划中的每项任务也必须已经得到处理。
        # 这是代码层的约束，用来防止模型过早结束调查。
        all_tasks_resolved = bool(plan) and all(
            task.get("status") in {"completed", "blocked"} for task in plan
        )
        effective_sufficient = output.sufficient and all_tasks_resolved
        review = {
            "sufficient": effective_sufficient,
            "missing_information": output.missing_information[:MAX_UNRESOLVED_QUESTIONS],
            "contradictions": output.contradictions[:MAX_UNRESOLVED_QUESTIONS],
            "suggested_queries": suggested_queries,
            "should_replan": output.should_replan,
            "completed_task_ids": output.completed_task_ids,
            "next_task_id": next_task_id,
            "rationale": output.rationale,
            "decision_summary": output.decision_summary,
            "all_tasks_resolved": all_tasks_resolved,
        }
        if output.sufficient and not all_tasks_resolved:
            review["rationale"] = (
                output.rationale + "；仍有未完成计划任务，因此继续调查。"
            ).strip("；")

        termination = state.get("termination_reason")
        if effective_sufficient:
            termination = "evidence_sufficient"
        elif state["step_count"] >= state["max_steps"]:
            termination = "max_steps_reached"
        elif all_tasks_resolved and (
            state["question_mode"] == "simple"
            or not output.should_replan
            or state["replan_count"] >= state["max_replans"]
        ):
            termination = "tasks_resolved"

        return {
            "plan": plan,
            "current_task_id": next_task_id,
            "task_attempts": task_attempts,
            "evidence": evidence,
            "hypotheses": hypotheses,
            "unresolved_questions": unresolved,
            "suggested_queries": suggested_queries,
            "tool_call_history": history,
            "review": review,
            "termination_reason": termination,
        }

    def replanner(self, state: AgentState) -> dict[str, Any]:
        """根据证据缺口重写后续计划，同时保留已完成/阻塞任务的状态。"""

        prompt_data = {
            "plan": state["plan"],
            "seen_task_ids": sorted({
                *(task["task_id"] for task in state["plan"]),
                *state["task_attempts"],
                *(item["task_id"] for item in state["evidence"]),
            }),
            "remaining_steps": state["max_steps"] - state["step_count"],
            "evidence_summary": _evidence_summary(state["evidence"]),
            "review": {
                key: (state["review"] or {}).get(key)
                for key in ("missing_information", "contradictions", "suggested_queries", "rationale")
            },
        }
        output = self._invoke_structured(
            self.replan_model,
            [
                SystemMessage(content=REPLANNER_PROMPT),
                *_conversation_messages(state),
                HumanMessage(content=state["question"]),
                HumanMessage(content="当前调查摘要：\n" + _json(prompt_data)),
            ],
            ReplanOutput,
            "replanner",
        )
        tasks = [task.model_dump() for task in output.tasks[:3]]
        previous_status = {task["task_id"]: task["status"] for task in state["plan"]}
        for task in tasks:
            if previous_status.get(task["task_id"]) in {"completed", "blocked"}:
                task["status"] = previous_status[task["task_id"]]
        next_task_id = _first_pending_task_id(tasks)
        if next_task_id:
            for task in tasks:
                if task["task_id"] == next_task_id:
                    task["status"] = "in_progress"
                    break
        return {
            "plan": tasks,
            "current_task_id": next_task_id,
            "replan_count": state["replan_count"] + 1,
        }

    def writer(self, state: AgentState) -> dict[str, Any]:
        """只使用已经过校验的证据生成最终答案，并显式报告材料限制。"""

        review = state["review"] or {}
        prompt_data = {
            "evidence": _evidence_summary(state["evidence"], include_quote=True),
            "relevant_hypotheses": _hypothesis_summary(state["hypotheses"], limit=5),
            "missing_information": review.get("missing_information", []),
            "contradictions": review.get("contradictions", []),
            "termination_reason": state["termination_reason"],
        }
        messages = [
            SystemMessage(content=WRITER_PROMPT),
            *_conversation_messages(state),
            HumanMessage(content=state["question"]),
            HumanMessage(content="已验证材料：\n" + _json(prompt_data)),
        ]
        started = time.perf_counter()
        response = self.model.invoke(messages)
        if self.on_model_usage is not None:
            self.on_model_usage(
                model_usage_event(response, "writer", time.perf_counter() - started)
            )

        answer = _response_text(response)
        if not answer:
            raise RuntimeError("Writer 模型返回了空文本，无法生成最终答案。")

        limitations = _writer_limitations(review, state.get("termination_reason"))
        return {"final_answer": answer, "limitations": limitations}


def _response_text(response: Any) -> str:
    """Extract plain text from common LangChain message content shapes."""

    content = getattr(response, "content", response)
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""

    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif isinstance(block, dict) and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(part.strip() for part in parts if part.strip()).strip()


def _writer_limitations(
    review: dict[str, Any], termination_reason: str | None
) -> list[str]:
    """Build user-visible limitations from validated state, not model formatting."""

    limitations = [
        *(f"缺失信息：{item}" for item in review.get("missing_information", []) if item),
        *(f"证据矛盾：{item}" for item in review.get("contradictions", []) if item),
    ]
    termination_notes = {
        "max_steps_reached": "调查已达最大步数，结论仅基于当前已验证证据。",
        "repeated_tool_call": "检索路径出现重复，结论仅基于当前已验证证据。",
    }
    note = termination_notes.get(termination_reason)
    if note:
        limitations.append(note)
    return _bounded_unique(limitations, MAX_UNRESOLVED_QUESTIONS)
