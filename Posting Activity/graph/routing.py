from __future__ import annotations

from config.settings import get_settings
from graph.state import WorkflowState


def route_after_discovery(state: WorkflowState) -> str:
    if state.get("workflow_status") == "FAILED" or not state.get("discovered_topics"):
        return "collect_results"
    return "topic_ranking"


def route_after_selection(state: WorkflowState) -> str:
    if state.get("workflow_status") == "FAILED" or not state.get("selected_topic"):
        return "collect_results"
    return "research"


def route_after_research(state: WorkflowState) -> str:
    if state.get("workflow_status") == "FAILED":
        return "collect_results"
    return "fact_check"


def route_after_fact_check(state: WorkflowState) -> str:
    settings = get_settings()
    status = state.get("fact_check_status", "FAILED")
    loops = int(state.get("fact_check_loops", 0))

    if status in ("VERIFIED", "PARTIALLY_VERIFIED"):
        return "parallel_content_dispatch"

    if loops < settings.MAX_FACT_CHECK_LOOPS:
        return "research_recovery"

    # Escalate unresolved claims to human approval/review rather than publishing silently
    if status == "NEEDS_HUMAN_REVIEW":
        return "parallel_content_dispatch"
    return "collect_results"


def route_after_research_recovery(state: WorkflowState) -> str:
    if state.get("workflow_status") == "FAILED":
        return "collect_results"
    return "fact_check"


def route_parallel_writers(state: WorkflowState) -> list[str]:
    platforms = state.get("selected_platforms") or ["linkedin", "x"]
    targets: list[str] = []
    if "linkedin" in platforms:
        targets.append("linkedin_writer")
    if "x" in platforms:
        targets.append("x_writer")
    return targets or ["linkedin_writer"]


def route_after_quality_review(state: WorkflowState) -> str:
    settings = get_settings()
    status = state.get("quality_review_status", "APPROVED")
    loops = int(state.get("revision_loops", 0))

    if status == "APPROVED":
        return "human_approval"
    if status == "NEEDS_REVISION" and loops < settings.MAX_REVISION_LOOPS:
        return "revision_dispatch"
    if status == "REJECTED":
        return "collect_results"
    return "human_approval"


def route_revision_target(state: WorkflowState) -> list[str]:
    target = state.get("revision_target") or "both"
    platforms = state.get("selected_platforms") or ["linkedin", "x"]
    if target == "image":
        return ["image_creation"]
    if target == "linkedin":
        return ["linkedin_writer"]
    if target == "x":
        return ["x_writer"]
    targets = []
    if "linkedin" in platforms:
        targets.append("linkedin_writer")
    if "x" in platforms:
        targets.append("x_writer")
    return targets or ["linkedin_writer"]


def route_after_human_approval(state: WorkflowState) -> str:
    approval = state.get("approval_status", "CANCELLED")
    if approval == "REVISE_CONTENT":
        return "revision_dispatch"
    if approval in ("APPROVE_BOTH", "APPROVE_LINKEDIN_ONLY", "APPROVE_X_ONLY"):
        return "publishing_decision"
    return "collect_results"


def route_parallel_publishers(state: WorkflowState) -> list[str]:
    approval = state.get("approval_status", "CANCELLED")
    platforms = state.get("selected_platforms") or ["linkedin", "x"]
    targets: list[str] = []
    if approval == "APPROVE_BOTH":
        if "linkedin" in platforms:
            targets.append("linkedin_publisher")
        if "x" in platforms:
            targets.append("x_publisher")
    elif approval == "APPROVE_LINKEDIN_ONLY" and "linkedin" in platforms:
        targets.append("linkedin_publisher")
    elif approval == "APPROVE_X_ONLY" and "x" in platforms:
        targets.append("x_publisher")
    return targets or ["collect_results"]
