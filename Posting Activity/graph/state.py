from __future__ import annotations

import operator
from typing import Annotated, Any, Optional, TypedDict


def _merge_dicts(left: dict[str, Any] | None, right: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(left or {})
    if right:
        out.update(right)
    return out


def _take_last(left: str | None, right: str | None) -> str:
    return right if right is not None else (left or "")


class WorkflowState(TypedDict, total=False):
    workflow_id: str
    thread_id: str
    command: str  # start | linkedin | twitter | retry
    selected_platforms: list[str]
    test_mode: bool
    require_human_approval: bool
    unattended: bool
    skip_scrape_if_queued: bool
    send_approval_email_on_pause: bool

    current_agent: Annotated[str, _take_last]
    current_stage: Annotated[str, _take_last]
    workflow_status: str  # RUNNING | AWAITING_APPROVAL | COMPLETED | PARTIAL_SUCCESS | FAILED | STOPPED
    stop_requested: bool

    discovered_topics: list[dict[str, Any]]
    selected_topic: Optional[dict[str, Any]]
    source_urls: list[str]
    extracted_content: str

    research_notes: dict[str, Any]
    verified_claims: list[str]
    unsupported_claims: list[str]
    fact_check_status: str  # VERIFIED | PARTIALLY_VERIFIED | FAILED | NEEDS_HUMAN_REVIEW
    fact_check_notes: str
    fact_check_loops: int

    linkedin_content: dict[str, Any]
    x_content: dict[str, Any]
    image_path: Optional[str]
    image_metadata: dict[str, Any]
    image_status: str  # GENERATED | FALLBACK_USED | FAILED | SKIPPED

    quality_review_status: str  # APPROVED | NEEDS_REVISION | REJECTED
    quality_review_notes: str
    revision_target: Optional[str]  # linkedin | x | image | both | None
    revision_loops: int

    approval_status: str  # PENDING | APPROVE_BOTH | APPROVE_LINKEDIN_ONLY | APPROVE_X_ONLY | REVISE_CONTENT | SAVED_AS_DRAFT | CANCELLED
    approval_notes: str

    linkedin_publication_status: str
    x_publication_status: str
    publication_ids: Annotated[dict[str, str], _merge_dicts]
    publication_urls: Annotated[dict[str, str], _merge_dicts]

    retry_count: Annotated[int, operator.add]
    agent_errors: Annotated[list[dict[str, Any]], operator.add]
    fallback_history: Annotated[list[str], operator.add]

    email_report_status: str
    email_report_details: dict[str, Any]
    tagui_monitor_report: dict[str, Any]
    master_monitor_report: dict[str, Any]
    manager_diagnostic_summary: dict[str, Any]
    overall_result: str

    started_at: str
    completed_at: str
    execution_duration: float
