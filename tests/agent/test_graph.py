from __future__ import annotations

import json
from typing import Any, ClassVar

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda

from novel_agent.agent.context import (
    conversation_messages as _conversation_messages,
    is_simple_question,
    latest_tool_exchange as _latest_tool_exchange,
    research_history as _research_history,
)
from novel_agent.agent.graph import build_agent_graph
from novel_agent.agent.nodes import AgentNodes
from novel_agent.agent.routing import route_after_assessor, route_after_researcher
from novel_agent.agent.schemas import (
    AssessmentOutput,
    PlanOutput,
    ReplanOutput,
)
from novel_agent.agent.state import initial_state
from novel_agent.agent.tools import build_tools
from novel_agent.application.service import execute_agent
from novel_agent.corpus.repository import NovelCorpus


class ScriptedChatModel(BaseChatModel):
    structured_bindings: ClassVar[list[tuple[type[Any], dict[str, Any]]]] = []
    structured_messages: ClassVar[dict[type[Any], list[BaseMessage]]] = {}
    research_messages: ClassVar[list[BaseMessage]] = []
    writer_messages: ClassVar[list[BaseMessage]] = []
    assessment_chunk_id: ClassVar[str] = ""

    @property
    def _llm_type(self) -> str:
        return "scripted-test-model"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        if messages and "小说解读写作者" in str(messages[0].content):
            type(self).writer_messages = messages
            return ChatResult(
                generations=[ChatGeneration(message=AIMessage(content="基于现有证据完成。"))]
            )
        type(self).research_messages = messages
        return ChatResult(
            generations=[
                ChatGeneration(
                    message=AIMessage(
                        content="",
                        tool_calls=[
                            {
                                "name": "search_novel",
                                "args": {"keyword": "人物", "top_k": 2},
                                "id": "scripted-call",
                                "type": "tool_call",
                            }
                        ],
                    )
                )
            ]
        )

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedChatModel":
        return self

    def with_structured_output(self, schema: Any, **kwargs: Any) -> RunnableLambda:
        self.structured_bindings.append((schema, kwargs))
        def produce(messages: list[BaseMessage]) -> Any:
            type(self).structured_messages[schema] = messages
            if schema is PlanOutput:
                return PlanOutput(
                    tasks=[{"task_id": "T1", "description": "查找人物", "status": "pending"}]
                )
            if schema is AssessmentOutput:
                return AssessmentOutput(
                    evidence=[{
                        "evidence_id": "E1",
                        "task_id": "T1",
                        "claim": "人物出现",
                        "quote": "人物在这里出现",
                        "section_title": "第一章 开始",
                        "start_line": 1,
                        "end_line": 2,
                        "chunk_id": self.assessment_chunk_id,
                        "supports": True,
                        "interpretation": "直接证据",
                    }],
                    decision_summary="完成一次搜索",
                    sufficient=True,
                    completed_task_ids=["T1"],
                )
            if schema is ReplanOutput:
                return ReplanOutput(tasks=[], rationale="无需重规划")
            raise AssertionError(f"unexpected schema: {schema}")

        return RunnableLambda(produce)


def test_decision_nodes_capture_raw_structured_responses(tmp_path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("第一章 开始\n\n人物在这里出现。" * 20, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    ScriptedChatModel.structured_bindings.clear()
    ScriptedChatModel.structured_messages.clear()

    AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus, structured_retries=0)

    assert {schema for schema, _ in ScriptedChatModel.structured_bindings} == {
        PlanOutput,
        AssessmentOutput,
        ReplanOutput,
    }
    assert all(
        options == {"method": "function_calling", "include_raw": True}
        for _, options in ScriptedChatModel.structured_bindings
    )


def test_all_model_nodes_receive_conversation_history(corpus: NovelCorpus) -> None:
    ScriptedChatModel.structured_messages.clear()
    ScriptedChatModel.research_messages = []
    ScriptedChatModel.writer_messages = []
    ScriptedChatModel.assessment_chunk_id = corpus.document.chunks[0].chunk_id
    nodes = AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus)
    state = initial_state(
        "分析人物关系的变化",
        8,
        [{"question": "前一个问题", "answer": "前一个结论"}],
    )

    state.update(nodes.planner(state))
    nodes.researcher(state)
    nodes.assessor(state)
    nodes.replanner(state)
    nodes.writer(state)

    message_sets = [
        ScriptedChatModel.research_messages,
        *(ScriptedChatModel.structured_messages[schema]
          for schema in (PlanOutput, AssessmentOutput, ReplanOutput)),
        ScriptedChatModel.writer_messages,
    ]
    for messages in message_sets:
        contents = [str(message.content) for message in messages]
        assert "前一个问题" in contents
        assert "前一个结论" in contents


def test_researcher_routes_to_tools_for_tool_call() -> None:
    state = initial_state("问题", 10)
    state["messages"] = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "search_novel",
                    "args": {"keyword": "人物"},
                    "id": "call-1",
                    "type": "tool_call",
                }
            ],
        )
    ]

    assert route_after_researcher(state) == "tools"


def test_researcher_routes_to_assessor_without_tool_call() -> None:
    state = initial_state("问题", 10)
    state["messages"] = [AIMessage(content="信息可能已经足够。")]

    assert route_after_researcher(state) == "assessor"


def test_assessor_routes_by_review_and_budget() -> None:
    state = initial_state("问题", 10)
    state["review"] = {"sufficient": True, "should_replan": False}
    assert route_after_assessor(state) == "writer"

    state["review"] = {"sufficient": False, "should_replan": True}
    state["question_mode"] = "complex"
    assert route_after_assessor(state) == "replanner"

    state["review"] = {"sufficient": False, "should_replan": False}
    assert route_after_assessor(state) == "researcher"

    state["step_count"] = 10
    assert route_after_assessor(state) == "writer"

    state["step_count"] = 1
    state["termination_reason"] = "repeated_tool_call"
    assert route_after_assessor(state) == "writer"


def test_full_graph_executes_tool_loop_with_scripted_model(tmp_path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("第一章 开始\n\n人物在这里出现。" * 100, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    ScriptedChatModel.assessment_chunk_id = corpus.document.chunks[0].chunk_id
    tools = build_tools(corpus)
    graph = build_agent_graph(ScriptedChatModel(), tools, corpus)
    config = {"configurable": {"thread_id": "test-thread"}}

    result = graph.invoke(initial_state("人物在哪里出现？", 5), config=config)

    assert result["final_answer"] == "基于现有证据完成。"
    assert len(result["tool_call_history"]) == 1
    assert result["tool_call_history"][0]["tool"] == "search_novel"
    assert result["termination_reason"] == "evidence_sufficient"


def test_writer_uses_plain_markdown_and_deterministic_limitations(
    corpus: NovelCorpus,
) -> None:
    nodes = AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus)
    state = initial_state("分析人物变化", 8)
    state["review"] = {
        "missing_information": ["缺少后续章节"],
        "contradictions": ["两处叙述不一致"],
    }
    state["termination_reason"] = "max_steps_reached"

    update = nodes.writer(state)

    assert update["final_answer"] == "基于现有证据完成。"
    assert update["limitations"] == [
        "缺失信息：缺少后续章节",
        "证据矛盾：两处叙述不一致",
        "调查已达最大步数，结论仅基于当前已验证证据。",
    ]


def test_shared_execution_service_streams_updates(tmp_path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("第一章 开始\n\n人物在这里出现。" * 100, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    ScriptedChatModel.assessment_chunk_id = corpus.document.chunks[0].chunk_id
    seen_nodes: list[str] = []

    result = execute_agent(
        corpus,
        "人物在哪里出现？",
        max_steps=5,
        thread_id="service-test",
        model=ScriptedChatModel(),
        on_update=lambda node, _update, _state: seen_nodes.append(node),
    )

    assert result.cancelled is False
    assert result.state["final_answer"] == "基于现有证据完成。"
    assert seen_nodes == ["planner", "researcher", "tools", "assessor", "writer"]
    assert result.state["model_call_count"] == 3
    assert result.state["token_usage"]["unknown_call_count"] == 3


def test_research_history_drops_processed_tool_results() -> None:
    messages: list[BaseMessage] = [HumanMessage(content="问题")]
    for index in range(8):
        call_id = f"call-{index}"
        messages.extend(
            [
                AIMessage(
                    content="",
                    tool_calls=[
                        {
                            "name": "search_novel",
                            "args": {"keyword": str(index)},
                            "id": call_id,
                            "type": "tool_call",
                        }
                    ],
                ),
                ToolMessage(content="结果", tool_call_id=call_id, name="search_novel"),
            ]
        )

    recent = _research_history(messages)

    assert isinstance(recent[0], HumanMessage)
    assert len(recent) == 1


def test_conversation_history_is_bounded_role_correct_and_tool_free() -> None:
    history = [
        {"question": f"问题 {index}", "answer": f"答案 {index}"}
        for index in range(12)
    ]
    state = initial_state("当前问题", 5, history)

    messages = _conversation_messages(state)

    assert len(state["conversation_history"]) == 10
    assert state["conversation_history"][0]["question"] == "问题 2"
    assert [type(message) for message in messages[:2]] == [HumanMessage, AIMessage]
    assert messages[0].content == "问题 2"
    assert messages[-1].content == "答案 11"
    assert len(state["messages"]) == 1
    assert state["messages"][0].content == "当前问题"


def test_latest_tool_exchange_does_not_reuse_previous_result() -> None:
    messages: list[BaseMessage] = [
        HumanMessage(content="问题"),
        AIMessage(
            content="",
            tool_calls=[{
                "name": "search_novel",
                "args": {"keyword": "人物"},
                "id": "call-1",
                "type": "tool_call",
            }],
        ),
        ToolMessage(content="[]", tool_call_id="call-1", name="search_novel"),
        AIMessage(content="不再调用工具"),
    ]

    assert _latest_tool_exchange(messages) == (-1, [])


def test_recent_search_locations_and_task_budget_reach_model_nodes(corpus: NovelCorpus) -> None:
    tools = build_tools(corpus)
    search = next(tool for tool in tools if tool.name == "search_novel")
    directory = next(tool for tool in tools if tool.name == "get_book_structure")
    directory_args = {"section_limit": 2}
    directory_content = directory.invoke(directory_args)
    tool_args = {"keyword": "庙会", "top_k": 2}
    tool_content = search.invoke(tool_args)
    hit = json.loads(tool_content)[0]
    nodes = AgentNodes(ScriptedChatModel(), tools, corpus)
    state = initial_state("分析庙会情节", 8)
    state.update(nodes.planner(state))
    state["messages"].extend([
        AIMessage(content="", tool_calls=[{
            "name": "get_book_structure", "args": directory_args, "id": "directory-1", "type": "tool_call",
        }]),
        ToolMessage(content=directory_content, tool_call_id="directory-1", name="get_book_structure"),
        AIMessage(content="", tool_calls=[{
            "name": "search_novel", "args": tool_args, "id": "search-1", "type": "tool_call",
        }]),
        ToolMessage(content=tool_content, tool_call_id="search-1", name="search_novel"),
    ])
    state["step_count"] = 1
    ScriptedChatModel.assessment_chunk_id = hit["chunk_id"]

    state.update(nodes.assessor(state))
    nodes.researcher(state)

    assess_data = json.loads(ScriptedChatModel.structured_messages[AssessmentOutput][-1].content.split("\n", 1)[1])
    assert assess_data["tool_results"][0]["tool_result"][0] == hit
    assert assess_data["task_attempts"] == {"used": 1, "maximum": 2}
    research_messages = ScriptedChatModel.research_messages
    research_data = json.loads(research_messages[-1].content.split("\n", 1)[1])
    assert research_data["recent_book_sections"] == [
        {"section_id": section["section_id"], "title": section["title"]}
        for section in json.loads(directory_content)["sections"]
    ]
    assert research_data["recent_search_hits"][0] == {
        "chunk_id": hit["chunk_id"],
        "section_id": hit["section_id"],
        "section_title": hit["section_title"],
        "preview": hit["snippet"][:160],
    }
    assert research_data["remaining_task_attempts"] == 1
    assert all(not isinstance(message, ToolMessage) for message in research_messages)


def test_replanner_receives_previous_task_ids_even_after_plan_changes(corpus: NovelCorpus) -> None:
    nodes = AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus)
    state = initial_state("分析庙会情节", 8)
    state.update(nodes.planner(state))
    state["task_attempts"] = {"T2": 2}
    state["evidence"] = [{"task_id": "T3", "evidence_id": "E1"}]
    state["step_count"] = 3

    nodes.replanner(state)

    message = ScriptedChatModel.structured_messages[ReplanOutput][-1]
    context = json.loads(message.content.split("\n", 1)[1])
    assert context["seen_task_ids"] == ["T1", "T2", "T3"]
    assert context["remaining_steps"] == 5


def test_assessor_accepts_only_seen_text_and_uses_tool_citation(corpus: NovelCorpus) -> None:
    tools = build_tools(corpus)
    search = next(tool for tool in tools if tool.name == "search_novel")
    args = {"keyword": "庙会", "top_k": 1}
    content = search.invoke(args)
    hit = json.loads(content)[0]
    unseen_quote = corpus.get_chunk(hit["chunk_id"]).text
    seen_quote = "吕树在庙会上遇到了吕小鱼"
    assert seen_quote in hit["snippet"]
    assert unseen_quote not in hit["snippet"]
    candidate = {
        "task_id": "T1",
        "claim": "二人在庙会上相遇",
        "section_title": "模型写错的章名",
        "chunk_id": hit["chunk_id"],
        "start_line": 999,
        "end_line": 999,
        "interpretation": "交代相遇地点",
    }
    nodes = AgentNodes(ScriptedChatModel(), tools, corpus)
    state = initial_state("他们在哪里遇见？", 4)
    state.update(nodes.planner(state))
    state["messages"].extend([
        AIMessage(content="", tool_calls=[{
            "name": "search_novel", "args": args, "id": "search-1", "type": "tool_call",
        }]),
        ToolMessage(content=content, tool_call_id="search-1", name="search_novel"),
    ])
    nodes.assess_model = RunnableLambda(lambda _: AssessmentOutput(
        evidence=[
            {**candidate, "evidence_id": "E1", "quote": seen_quote},
            {**candidate, "evidence_id": "E2", "quote": unseen_quote},
        ],
        sufficient=True,
        completed_task_ids=["T1"],
    ))

    result = nodes.assessor(state)

    assert len(result["evidence"]) == 1
    evidence = result["evidence"][0]
    assert evidence["evidence_id"] == "E1"
    assert all(evidence[key] == hit[key] for key in ("chunk_id", "section_title", "start_line", "end_line"))
    assert result["tool_call_history"][0]["rejected_evidence_ids"] == ["E2"]


def test_simple_question_uses_deterministic_single_task_plan(tmp_path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("第一章\n\n人物在这里出现。", encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    nodes = AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus)
    state = initial_state("人物在哪里出现？", 8)

    update = nodes.planner(state)

    assert is_simple_question(state["question"]) is True
    assert update["question_mode"] == "simple"
    assert len(update["plan"]) == 1
    assert is_simple_question("分析人物关系的变化") is False


def test_assessor_advances_task_after_attempt_budget(tmp_path) -> None:
    path = tmp_path / "sample.txt"
    path.write_text("第一章 开始\n\n人物在这里出现。" * 100, encoding="utf-8")
    corpus = NovelCorpus.from_path(path)
    nodes = AgentNodes(ScriptedChatModel(), build_tools(corpus), corpus)
    nodes.assess_model = RunnableLambda(
        lambda _: AssessmentOutput(sufficient=False, should_replan=False)
    )
    state = initial_state("分析人物变化", 8)
    state["plan"] = [
        {"task_id": "T1", "description": "早期", "status": "in_progress"},
        {"task_id": "T2", "description": "后期", "status": "pending"},
    ]
    state["current_task_id"] = "T1"
    state["task_attempts"] = {"T1": 2}
    state["evidence"] = [
        {
            "evidence_id": "E1",
            "task_id": "T1",
            "claim": "人物出现",
            "quote": "人物在这里出现",
            "section_title": "第一章 开始",
            "start_line": 1,
            "end_line": 2,
            "chunk_id": corpus.document.chunks[0].chunk_id,
            "supports": True,
            "interpretation": "早期证据",
        }
    ]

    update = nodes.assessor(state)

    assert update["plan"][0]["status"] == "completed"
    assert update["plan"][1]["status"] == "in_progress"
    assert update["current_task_id"] == "T2"
