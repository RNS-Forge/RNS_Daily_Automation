from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable, Optional

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from graph.checkpoints import get_checkpointer
from graph.nodes import (
    collect_results_node,
    fact_check_node,
    generate_email_report_node,
    human_approval_node,
    image_creation_node,
    linkedin_publisher_node,
    linkedin_writer_node,
    manager_orchestrator_node,
    parallel_content_dispatch_node,
    publishing_decision_node,
    quality_review_node,
    research_node,
    research_recovery_node,
    revision_dispatch_node,
    save_final_log_node,
    smtp_send_node,
    topic_ranking_node,
    topic_selection_node,
    trend_discovery_node,
    update_supabase_node,
    x_publisher_node,
    x_writer_node,
)
from graph.routing import (
    route_after_discovery,
    route_after_fact_check,
    route_after_human_approval,
    route_after_quality_review,
    route_after_research,
    route_after_research_recovery,
    route_after_selection,
    route_parallel_publishers,
    route_parallel_writers,
    route_revision_target,
)
from graph.state import WorkflowState
from repositories.workflow_repository import WorkflowRepository
from services.langsmith_service import LangSmithService


def build_workflow_graph(checkpointer=None):
    builder = StateGraph(WorkflowState)

    builder.add_node("manager_orchestrator", manager_orchestrator_node)
    builder.add_node("trend_discovery", trend_discovery_node)
    builder.add_node("topic_ranking", topic_ranking_node)
    builder.add_node("topic_selection", topic_selection_node)
    builder.add_node("research", research_node)
    builder.add_node("fact_check", fact_check_node)
    builder.add_node("research_recovery", research_recovery_node)
    builder.add_node("parallel_content_dispatch", parallel_content_dispatch_node)
    builder.add_node("linkedin_writer", linkedin_writer_node)
    builder.add_node("x_writer", x_writer_node)
    builder.add_node("image_creation", image_creation_node)
    builder.add_node("quality_review", quality_review_node)
    builder.add_node("revision_dispatch", revision_dispatch_node)
    builder.add_node("human_approval", human_approval_node)
    builder.add_node("publishing_decision", publishing_decision_node)
    builder.add_node("linkedin_publisher", linkedin_publisher_node)
    builder.add_node("x_publisher", x_publisher_node)
    builder.add_node("collect_results", collect_results_node)
    builder.add_node("update_supabase", update_supabase_node)
    builder.add_node("generate_email_report", generate_email_report_node)
    builder.add_node("smtp_send", smtp_send_node)
    builder.add_node("save_final_log", save_final_log_node)

    builder.add_edge(START, "manager_orchestrator")
    builder.add_edge("manager_orchestrator", "trend_discovery")
    builder.add_conditional_edges(
        "trend_discovery",
        route_after_discovery,
        {"topic_ranking": "topic_ranking", "collect_results": "collect_results"},
    )
    builder.add_edge("topic_ranking", "topic_selection")
    builder.add_conditional_edges(
        "topic_selection",
        route_after_selection,
        {"research": "research", "collect_results": "collect_results"},
    )
    builder.add_conditional_edges(
        "research",
        route_after_research,
        {"fact_check": "fact_check", "collect_results": "collect_results"},
    )
    builder.add_conditional_edges(
        "fact_check",
        route_after_fact_check,
        {
            "parallel_content_dispatch": "parallel_content_dispatch",
            "research_recovery": "research_recovery",
            "collect_results": "collect_results",
        },
    )
    builder.add_conditional_edges(
        "research_recovery",
        route_after_research_recovery,
        {"fact_check": "fact_check", "collect_results": "collect_results"},
    )
    builder.add_conditional_edges(
        "parallel_content_dispatch",
        route_parallel_writers,
        {"linkedin_writer": "linkedin_writer", "x_writer": "x_writer"},
    )
    builder.add_edge("linkedin_writer", "image_creation")
    builder.add_edge("x_writer", "image_creation")
    builder.add_edge("image_creation", "quality_review")

    builder.add_conditional_edges(
        "quality_review",
        route_after_quality_review,
        {
            "human_approval": "human_approval",
            "revision_dispatch": "revision_dispatch",
            "collect_results": "collect_results",
        },
    )
    builder.add_conditional_edges(
        "revision_dispatch",
        route_revision_target,
        {
            "linkedin_writer": "linkedin_writer",
            "x_writer": "x_writer",
            "image_creation": "image_creation",
        },
    )
    builder.add_conditional_edges(
        "human_approval",
        route_after_human_approval,
        {
            "publishing_decision": "publishing_decision",
            "revision_dispatch": "revision_dispatch",
            "collect_results": "collect_results",
        },
    )
    builder.add_conditional_edges(
        "publishing_decision",
        route_parallel_publishers,
        {
            "linkedin_publisher": "linkedin_publisher",
            "x_publisher": "x_publisher",
            "collect_results": "collect_results",
        },
    )
    builder.add_edge("linkedin_publisher", "collect_results")
    builder.add_edge("x_publisher", "collect_results")
    builder.add_edge("collect_results", "update_supabase")
    builder.add_edge("update_supabase", "generate_email_report")
    builder.add_edge("generate_email_report", "smtp_send")
    builder.add_edge("smtp_send", "save_final_log")
    builder.add_edge("save_final_log", END)

    return builder.compile(checkpointer=checkpointer)


def _execute_stream(
    graph,
    payload: Any,
    config: dict[str, Any],
    on_update: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    for chunk in graph.stream(payload, config=config, stream_mode="updates"):
        if on_update and isinstance(chunk, dict):
            for node_name, node_out in chunk.items():
                if node_name != "__interrupt__" and isinstance(node_out, dict):
                    on_update(node_name, node_out)
    snapshot = graph.get_state(config)
    return {
        "result": dict(snapshot.values or {}),
        "next": list(snapshot.next or ()),
        "tasks": snapshot.tasks,
    }


def start_workflow(
    workflow_id: str,
    command: str = "start",
    test_mode: bool = False,
    require_human_approval: bool = True,
    unattended: bool = False,
    skip_scrape_if_queued: bool = False,
    send_approval_email_on_pause: bool = False,
    use_memory_checkpointer: bool = False,
    on_update: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    thread_id = f"thread-{workflow_id}"
    WorkflowRepository().create_workflow(workflow_id=workflow_id, thread_id=thread_id, command=command)
    config = LangSmithService().get_run_config(workflow_id=workflow_id, thread_id=thread_id)

    initial_state: WorkflowState = {
        "workflow_id": workflow_id,
        "thread_id": thread_id,
        "command": command,
        "test_mode": test_mode,
        "require_human_approval": require_human_approval,
        "unattended": unattended,
        "skip_scrape_if_queued": skip_scrape_if_queued,
        "send_approval_email_on_pause": send_approval_email_on_pause,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "retry_count": 0,
        "agent_errors": [],
        "fallback_history": [],
        "publication_ids": {},
        "publication_urls": {},
    }

    with get_checkpointer(use_memory_fallback=use_memory_checkpointer) as cp:
        graph = build_workflow_graph(checkpointer=cp)
        return _execute_stream(graph, initial_state, config=config, on_update=on_update)


def resume_workflow(
    workflow_id: str,
    resume_payload: Optional[dict[str, Any]] = None,
    use_memory_checkpointer: bool = False,
    on_update: Optional[Callable[[str, dict[str, Any]], None]] = None,
) -> dict[str, Any]:
    thread_id = f"thread-{workflow_id}"
    config = LangSmithService().get_run_config(workflow_id=workflow_id, thread_id=thread_id)

    with get_checkpointer(use_memory_fallback=use_memory_checkpointer) as cp:
        graph = build_workflow_graph(checkpointer=cp)
        payload = Command(resume=resume_payload) if resume_payload is not None else None
        return _execute_stream(graph, payload, config=config, on_update=on_update)
