from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from langgraph.types import interrupt

from agents.fact_checker_agent import FactCheckingAgent
from agents.image_agent import ImageCreationAgent
from agents.linkedin_agent import LinkedInContentAgent
from agents.master_monitor_agent import MasterMonitoringAgent
from agents.orchestrator import BrainManagerAgent
from agents.quality_agent import QualityReviewAgent
from agents.research_agent import ResearchAgent
from agents.trend_agent import TrendDiscoveryAgent
from agents.x_agent import XContentAgent
from config.settings import get_settings
from graph.recovery import FailureCategory, build_error_record, classify_error
from graph.state import WorkflowState
from publishers.linkedin_publisher import LinkedInPublisher
from publishers.x_publisher import XPublisher
from repositories.agent_log_repository import AgentLogRepository
from repositories.content_repository import ContentRepository
from repositories.email_repository import EmailRepository
from repositories.topic_repository import TopicRepository
from repositories.workflow_repository import WorkflowRepository
from services.email_service import EmailService
from services.reporting_service import ReportingService, compute_overall_status

logger = logging.getLogger(__name__)
_publish_started_at: dict[str, float] = {}

_orchestrator = BrainManagerAgent()
_trend_agent = TrendDiscoveryAgent()
_research_agent = ResearchAgent()
_fact_checker = FactCheckingAgent()
_linkedin_agent = LinkedInContentAgent()
_x_agent = XContentAgent()
_image_agent = ImageCreationAgent()
_quality_agent = QualityReviewAgent()
_master_monitor = MasterMonitoringAgent()


def _log_exec(
    workflow_id: str,
    agent_name: str,
    status: str,
    input_summary: str,
    output_summary: str,
    error_message: str | None,
    retry_count: int,
    t0: float,
    started_dt: datetime,
) -> None:
    try:
        AgentLogRepository().log_agent_execution(
            workflow_id=workflow_id,
            agent_name=agent_name,
            execution_status=status,
            input_summary=input_summary,
            output_summary=output_summary,
            error_message=error_message,
            retry_count=retry_count,
            started_at=started_dt,
            completed_at=datetime.now(timezone.utc),
            execution_duration=round(time.perf_counter() - t0, 3),
        )
    except Exception as exc:
        logger.warning("Failed persisting agent log (%s): %s", agent_name, exc)


def manager_orchestrator_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    out = _orchestrator.initialize(state)
    WorkflowRepository().update_workflow(
        workflow_id=wf_id,
        workflow_status="RUNNING",
        state_snapshot={"stage": out["current_stage"]},
    )
    _log_exec(
        wf_id,
        _orchestrator.name,
        "COMPLETED",
        f"command={state.get('command')}",
        f"platforms={out['selected_platforms']}",
        None,
        0,
        t0,
        started_dt,
    )
    return out


def trend_discovery_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    test_mode = bool(state.get("test_mode", False))
    try:
        res = _trend_agent.discover(
            workflow_id=wf_id,
            max_per_source=8,
            test_mode=test_mode,
            skip_scrape_if_queued=bool(state.get("skip_scrape_if_queued", False)),
        )
        _log_exec(
            wf_id,
            _trend_agent.name,
            "COMPLETED",
            "Scanning configured AI sources",
            f"discovered={len(res['discovered_topics'])}",
            None,
            0,
            t0,
            started_dt,
        )
        return {
            "current_agent": _trend_agent.name,
            "current_stage": "TREND_DISCOVERY",
            "discovered_topics": res["discovered_topics"],
            "source_urls": res["source_urls"],
            "agent_errors": res["errors"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.NO_TRENDING_TOPICS, exc)
        _log_exec(wf_id, _trend_agent.name, "FAILED", "Scanning sources", "", str(exc), 0, t0, started_dt)
        return {
            "current_agent": _trend_agent.name,
            "current_stage": "TREND_DISCOVERY_FAILED",
            "workflow_status": "FAILED",
            "agent_errors": [build_error_record(_trend_agent.name, cat, str(exc))],
        }


def topic_ranking_node(state: WorkflowState) -> dict[str, Any]:
    topics = list(state.get("discovered_topics") or [])
    ranked = sorted(topics, key=lambda x: float(x.get("topic_score", 0.0)), reverse=True)
    return {
        "current_agent": _orchestrator.name,
        "current_stage": "TOPIC_RANKING",
        "discovered_topics": ranked,
    }


def topic_selection_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    topics = state.get("discovered_topics") or []
    selected, guard_notes = _orchestrator.choose_topic(topics, test_mode=bool(state.get("test_mode", False)))
    if not selected:
        return {
            "current_agent": _orchestrator.name,
            "current_stage": "TOPIC_SELECTION_FAILED",
            "workflow_status": "FAILED",
            "agent_errors": [
                build_error_record(
                    _orchestrator.name,
                    FailureCategory.NO_TRENDING_TOPICS,
                    f"All discovered topics matched 100% duplicate already-published posts ({guard_notes[:2]}).",
                )
            ],
        }
    TopicRepository().mark_selected_topic(wf_id, selected["id"])
    WorkflowRepository().update_workflow(wf_id, selected_topic=selected["article_title"])
    return {
        "current_agent": _orchestrator.name,
        "current_stage": "TOPIC_SELECTION",
        "selected_topic": selected,
        "fallback_history": guard_notes,
    }


def research_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state.get("selected_topic")
    test_mode = bool(state.get("test_mode", False))
    try:
        res = _research_agent.run(workflow_id=wf_id, selected_topic=selected, test_mode=test_mode)
        _log_exec(
            wf_id,
            _research_agent.name,
            "COMPLETED",
            selected["source_url"],
            res["research_notes"]["research_summary"][:250],
            None,
            0,
            t0,
            started_dt,
        )
        return {
            "current_agent": _research_agent.name,
            "current_stage": "RESEARCH",
            "extracted_content": res["extracted_content"],
            "research_notes": res["research_notes"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.RESEARCH_INCOMPLETE, exc)
        _log_exec(wf_id, _research_agent.name, "FAILED", selected["source_url"], "", str(exc), 0, t0, started_dt)
        return {
            "current_agent": _research_agent.name,
            "current_stage": "RESEARCH_FAILED",
            "workflow_status": "FAILED",
            "agent_errors": [build_error_record(_research_agent.name, cat, str(exc))],
        }


def fact_check_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    try:
        res = _fact_checker.run(
            workflow_id=wf_id,
            selected_topic=selected,
            research_notes=state.get("research_notes") or {},
            extracted_content=state.get("extracted_content") or "",
            test_mode=test_mode,
        )
        _log_exec(
            wf_id,
            _fact_checker.name,
            "COMPLETED",
            selected["article_title"],
            f"status={res['fact_check_status']}",
            None,
            state.get("fact_check_loops", 0),
            t0,
            started_dt,
        )
        return {
            "current_agent": _fact_checker.name,
            "current_stage": "FACT_CHECK",
            "fact_check_status": res["fact_check_status"],
            "verified_claims": res["verified_claims"],
            "unsupported_claims": res["unsupported_claims"],
            "fact_check_notes": res["fact_check_notes"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.FACT_CHECK_FAILED, exc)
        _log_exec(wf_id, _fact_checker.name, "FAILED", selected["article_title"], "", str(exc), 0, t0, started_dt)
        return {
            "current_agent": _fact_checker.name,
            "current_stage": "FACT_CHECK_ERROR",
            "fact_check_status": "FAILED",
            "agent_errors": [build_error_record(_fact_checker.name, cat, str(exc))],
        }


def research_recovery_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    loops = int(state.get("fact_check_loops", 0)) + 1
    guidance = (
        f"Previous fact check returned {state.get('fact_check_status')}. "
        f"Unsupported claims to remove or re-verify: {state.get('unsupported_claims')}. "
        f"Notes: {state.get('fact_check_notes')}"
    )
    try:
        res = _research_agent.run(
            workflow_id=wf_id,
            selected_topic=selected,
            extra_guidance=guidance,
            test_mode=test_mode,
        )
        _log_exec(
            wf_id,
            f"{_research_agent.name}[Recovery]",
            "COMPLETED",
            guidance[:200],
            res["research_notes"]["research_summary"][:200],
            None,
            loops,
            t0,
            started_dt,
        )
        return {
            "current_agent": _research_agent.name,
            "current_stage": "RESEARCH_RECOVERY",
            "extracted_content": res["extracted_content"],
            "research_notes": res["research_notes"],
            "fact_check_loops": loops,
            "retry_count": 1,
            "fallback_history": ["research_recovery_triggered", *res["fallbacks"]],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.RESEARCH_INCOMPLETE, exc)
        _log_exec(wf_id, f"{_research_agent.name}[Recovery]", "FAILED", guidance[:200], "", str(exc), loops, t0, started_dt)
        return {
            "current_stage": "RESEARCH_RECOVERY_FAILED",
            "fact_check_loops": loops,
            "workflow_status": "FAILED",
            "agent_errors": [build_error_record(_research_agent.name, cat, str(exc), attempt=loops)],
        }


def parallel_content_dispatch_node(state: WorkflowState) -> dict[str, Any]:
    return {
        "current_agent": _orchestrator.name,
        "current_stage": "PARALLEL_CONTENT_GENERATION",
    }


def linkedin_writer_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    feedback = state.get("quality_review_notes") or state.get("approval_notes") or ""
    try:
        res = _linkedin_agent.run(
            workflow_id=wf_id,
            selected_topic=selected,
            research_notes=state.get("research_notes") or {},
            verified_claims=state.get("verified_claims") or [],
            revision_feedback=feedback,
            test_mode=test_mode,
        )
        _log_exec(
            wf_id,
            _linkedin_agent.name,
            "COMPLETED",
            selected["article_title"],
            f"chars={len(res['linkedin_content']['post_content'])}",
            None,
            state.get("revision_loops", 0),
            t0,
            started_dt,
        )
        return {
            "current_agent": _linkedin_agent.name,
            "linkedin_content": res["linkedin_content"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.CONTENT_GENERATION_FAILED, exc)
        _log_exec(wf_id, _linkedin_agent.name, "FAILED", selected["article_title"], "", str(exc), 0, t0, started_dt)
        return {
            "agent_errors": [build_error_record(_linkedin_agent.name, cat, str(exc))],
        }


def x_writer_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    feedback = state.get("quality_review_notes") or state.get("approval_notes") or ""
    try:
        res = _x_agent.run(
            workflow_id=wf_id,
            selected_topic=selected,
            research_notes=state.get("research_notes") or {},
            verified_claims=state.get("verified_claims") or [],
            revision_feedback=feedback,
            test_mode=test_mode,
        )
        _log_exec(
            wf_id,
            _x_agent.name,
            "COMPLETED",
            selected["article_title"],
            f"chars={res['x_content']['char_count']}",
            None,
            state.get("revision_loops", 0),
            t0,
            started_dt,
        )
        return {
            "current_agent": _x_agent.name,
            "x_content": res["x_content"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.CONTENT_GENERATION_FAILED, exc)
        _log_exec(wf_id, _x_agent.name, "FAILED", selected["article_title"], "", str(exc), 0, t0, started_dt)
        return {
            "agent_errors": [build_error_record(_x_agent.name, cat, str(exc))],
        }


def image_creation_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    allow_chat_assist = not test_mode and not bool(state.get("unattended", False))
    settings = get_settings()
    provider = (settings.IMAGE_PROVIDER or "editorial_pillow").lower()

    try:
        if provider == "gemini_chat_assisted" and allow_chat_assist:
            plan, prep_fb = _image_agent.prepare_prompt(
                selected_topic=selected,
                research_notes=state.get("research_notes") or {},
                test_mode=test_mode,
            )
            decision = interrupt(
                {
                    "type": "image_prompt_assist",
                    "workflow_id": wf_id,
                    "headline": selected["article_title"],
                    "prompt": plan.visual_prompt,
                    "downloads_dir": str(settings.downloads_dir),
                }
            )
            mode = (decision or {}).get("mode", "fallback")
            img_path_str = (decision or {}).get("image_path")
            if mode == "downloaded" and img_path_str:
                from pathlib import Path

                res = _image_agent.finalize_asset(
                    workflow_id=wf_id,
                    prompt_used=plan.visual_prompt,
                    local_path=Path(img_path_str),
                    provider="gemini_chat_assisted",
                    fallbacks=prep_fb,
                    status_override="GENERATED",
                )
            else:
                res = _image_agent.run(
                    workflow_id=wf_id,
                    selected_topic=selected,
                    research_notes=state.get("research_notes") or {},
                    test_mode=test_mode,
                    plan=plan,
                    provider_override=settings.IMAGE_FALLBACK_PROVIDER,
                    fallbacks=[*prep_fb, "gemini_chat_assisted_fallback_to_local"],
                )
        else:
            res = _image_agent.run(
                workflow_id=wf_id,
                selected_topic=selected,
                research_notes=state.get("research_notes") or {},
                test_mode=test_mode,
            )
        _log_exec(
            wf_id,
            _image_agent.name,
            "COMPLETED",
            selected["article_title"],
            f"status={res['image_status']} path={res['image_path']}",
            None,
            0,
            t0,
            started_dt,
        )
        return {
            "current_agent": _image_agent.name,
            "current_stage": "IMAGE_CREATION",
            "image_path": res["image_path"],
            "image_metadata": res["image_metadata"],
            "image_status": res["image_status"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.IMAGE_GENERATION_FAILED, exc)
        _log_exec(wf_id, _image_agent.name, "FAILED", selected["article_title"], "", str(exc), 0, t0, started_dt)
        return {
            "current_agent": _image_agent.name,
            "current_stage": "IMAGE_CREATION_FAILED",
            "image_status": "FAILED",
            "agent_errors": [build_error_record(_image_agent.name, cat, str(exc))],
        }


def quality_review_node(state: WorkflowState) -> dict[str, Any]:
    started_dt = datetime.now(timezone.utc)
    t0 = time.perf_counter()
    wf_id = state["workflow_id"]
    selected = state["selected_topic"]
    test_mode = bool(state.get("test_mode", False))
    try:
        res = _quality_agent.run(
            selected_topic=selected,
            selected_platforms=state.get("selected_platforms") or ["linkedin", "x"],
            fact_check_status=state.get("fact_check_status", "VERIFIED"),
            verified_claims=state.get("verified_claims") or [],
            linkedin_content=state.get("linkedin_content") or {},
            x_content=state.get("x_content") or {},
            image_path=state.get("image_path"),
            image_status=state.get("image_status", "NOT_STARTED"),
            test_mode=test_mode,
        )
        _log_exec(
            wf_id,
            _quality_agent.name,
            "COMPLETED",
            "Reviewing drafts and image",
            f"status={res['quality_review_status']}",
            None,
            state.get("revision_loops", 0),
            t0,
            started_dt,
        )
        return {
            "current_agent": _quality_agent.name,
            "current_stage": "QUALITY_REVIEW",
            "quality_review_status": res["quality_review_status"],
            "revision_target": res["revision_target"],
            "quality_review_notes": res["quality_review_notes"],
            "fallback_history": res["fallbacks"],
        }
    except Exception as exc:
        cat = classify_error(FailureCategory.QUALITY_REVIEW_FAILED, exc)
        _log_exec(wf_id, _quality_agent.name, "FAILED", "Reviewing drafts", "", str(exc), 0, t0, started_dt)
        return {
            "current_agent": _quality_agent.name,
            "current_stage": "QUALITY_REVIEW_FAILED",
            "quality_review_status": "REJECTED",
            "agent_errors": [build_error_record(_quality_agent.name, cat, str(exc))],
        }


def revision_dispatch_node(state: WorkflowState) -> dict[str, Any]:
    loops = int(state.get("revision_loops", 0)) + 1
    return {
        "current_agent": _orchestrator.name,
        "current_stage": "REVISION",
        "revision_loops": loops,
        "retry_count": 1,
    }


def human_approval_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    require_approval = state.get("require_human_approval", True)
    current_approval = state.get("approval_status", "PENDING")

    if require_approval and current_approval == "PENDING":
        existing_wf = WorkflowRepository().get_workflow(wf_id)
        if not existing_wf or existing_wf.get("workflow_status") != "AWAITING_APPROVAL":
            WorkflowRepository().update_workflow(
                workflow_id=wf_id,
                workflow_status="AWAITING_APPROVAL",
                approval_status="PENDING",
                state_snapshot={
                    "selected_topic": state.get("selected_topic"),
                    "linkedin_content": state.get("linkedin_content"),
                    "x_content": state.get("x_content"),
                    "image_path": state.get("image_path"),
                    "fact_check_status": state.get("fact_check_status"),
                    "quality_review_status": state.get("quality_review_status"),
                },
            )
            if state.get("send_approval_email_on_pause"):
                from services.approval_email_service import ApprovalEmailService

                ApprovalEmailService().send_approval_request(state)
        decision = interrupt(
            {
                "workflow_id": wf_id,
                "selected_topic": state.get("selected_topic"),
                "research_summary": (state.get("research_notes") or {}).get("research_summary"),
                "fact_check_status": state.get("fact_check_status"),
                "linkedin_content": (state.get("linkedin_content") or {}).get("post_content"),
                "x_content": (state.get("x_content") or {}).get("post_content"),
                "image_path": state.get("image_path"),
                "quality_review_status": state.get("quality_review_status"),
                "selected_platforms": state.get("selected_platforms"),
            }
        )
        chosen = str((decision or {}).get("approval_status") or "CANCELLED")
        notes = str((decision or {}).get("notes") or "")
        WorkflowRepository().update_workflow(
            workflow_id=wf_id,
            workflow_status="RUNNING",
            approval_status=chosen,
        )
        return {
            "current_agent": _orchestrator.name,
            "current_stage": "HUMAN_APPROVAL",
            "approval_status": chosen,
            "approval_notes": notes,
        }

    return {
        "current_agent": _orchestrator.name,
        "current_stage": "HUMAN_APPROVAL",
        "approval_status": current_approval if current_approval != "PENDING" else "APPROVE_BOTH",
    }


def publishing_decision_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state.get("workflow_id")
    if wf_id:
        _publish_started_at[wf_id] = time.perf_counter()
    return {
        "current_agent": _orchestrator.name,
        "current_stage": "PUBLISHING_DECISION",
    }


def linkedin_publisher_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    li = state.get("linkedin_content") or {}
    if not li.get("post_content"):
        return {"linkedin_publication_status": "FAILED"}
    res = LinkedInPublisher().publish(
        workflow_id=wf_id,
        content_id=li.get("id"),
        text=li["post_content"],
        image_path=state.get("image_path"),
        test_mode=bool(state.get("test_mode", False)),
    )
    out: dict[str, Any] = {"linkedin_publication_status": res["publication_status"]}
    if res.get("external_post_id"):
        out["publication_ids"] = {"linkedin": res["external_post_id"]}
    if res.get("publication_url"):
        out["publication_urls"] = {"linkedin": res["publication_url"]}
    if res.get("error_message"):
        out["agent_errors"] = [
            build_error_record("LinkedInPublisher", FailureCategory.LINKEDIN_PUBLISH_FAILED, res["error_message"])
        ]
    return out


def x_publisher_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    x_data = state.get("x_content") or {}
    if not x_data.get("post_content"):
        return {"x_publication_status": "FAILED"}
    res = XPublisher().publish(
        workflow_id=wf_id,
        content_id=x_data.get("id"),
        text=x_data["post_content"],
        image_path=state.get("image_path"),
        test_mode=bool(state.get("test_mode", False)),
    )
    out: dict[str, Any] = {"x_publication_status": res["publication_status"]}
    if res.get("tagui_monitor_report"):
        tm = res["tagui_monitor_report"]
        out["tagui_monitor_report"] = tm
        _log_exec(
            wf_id,
            "TagUIMonitorAgent",
            tm.get("status", "COMPLETED"),
            f"script={tm.get('script_path')}",
            f"failed_step={tm.get('failed_step')} steps={tm.get('steps')}",
            None if tm.get("overall_ok") else tm.get("cause"),
            0,
            time.perf_counter(),
            datetime.now(timezone.utc),
        )
    if res.get("external_post_id"):
        out["publication_ids"] = {"x": res["external_post_id"]}
    if res.get("publication_url"):
        out["publication_urls"] = {"x": res["publication_url"]}
    if res.get("error_message"):
        out["agent_errors"] = [
            build_error_record("XPublisher", FailureCategory.X_PUBLISH_FAILED, res["error_message"])
        ]
    return out


def collect_results_node(state: WorkflowState) -> dict[str, Any]:
    return _orchestrator.finalize(state)


def update_supabase_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    overall = state.get("overall_result") or compute_overall_status(state)
    started_str = state.get("started_at")
    duration = 0.0
    if started_str:
        try:
            dt_start = datetime.fromisoformat(started_str)
            duration = round((datetime.now(timezone.utc) - dt_start).total_seconds(), 2)
        except Exception:
            pass

    WorkflowRepository().update_workflow(
        workflow_id=wf_id,
        workflow_status=state.get("workflow_status", "COMPLETED"),
        overall_result=overall,
        approval_status=state.get("approval_status"),
        completed=True,
        execution_duration=duration,
        state_snapshot={
            "overall_result": overall,
            "linkedin_publication_status": state.get("linkedin_publication_status"),
            "x_publication_status": state.get("x_publication_status"),
            "publication_urls": state.get("publication_urls"),
            "image_path": state.get("image_path"),
        },
    )
    return {
        "current_stage": "SUPABASE_UPDATED",
        "completed_at": datetime.now(timezone.utc).isoformat(),
        "execution_duration": duration,
        "overall_result": overall,
    }


def generate_email_report_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    settings = get_settings()
    wait_target = int(getattr(settings, "X_POST_WAIT_BEFORE_REPORT_SECONDS", 0) or 0)
    started_ts = _publish_started_at.pop(wf_id, None)
    if (
        wait_target > 0
        and not state.get("test_mode")
        and (settings.X_USE_TAGUI or settings.X_USE_PLAYWRIGHT)
        and "x" in (state.get("selected_platforms") or [])
        and state.get("approval_status") in ("APPROVE_BOTH", "APPROVE_X_ONLY")
    ):
        elapsed = (time.perf_counter() - started_ts) if started_ts is not None else 0.0
        remaining = max(0.0, float(wait_target) - elapsed)
        if remaining > 0:
            logger.info(
                "Waiting %.1fs before sending final email report so X TagUI posting finishes cleanly.",
                remaining,
            )
            time.sleep(remaining)

    mon_t0 = time.perf_counter()
    mon_dt = datetime.now(timezone.utc)
    logs = AgentLogRepository().get_logs_for_workflow(wf_id)
    master_report = _master_monitor.audit(state, agent_logs=logs)
    manager_summary = _orchestrator.review_monitoring_report(state, master_report)
    _log_exec(
        wf_id,
        _master_monitor.name,
        "COMPLETED",
        f"logs={len(logs)}",
        f"health={master_report.get('health_status')} findings={len(master_report.get('findings') or [])}",
        None,
        0,
        mon_t0,
        mon_dt,
    )
    logs = AgentLogRepository().get_logs_for_workflow(wf_id)
    enriched_state = {
        **state,
        "master_monitor_report": master_report,
        "manager_diagnostic_summary": manager_summary,
    }
    report = ReportingService().build_report(enriched_state, logs)
    return {
        "current_stage": "EMAIL_REPORT_GENERATED",
        "master_monitor_report": master_report,
        "manager_diagnostic_summary": manager_summary,
        "email_report_details": report,
    }


def smtp_send_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    report = state.get("email_report_details") or {}
    email_repo = EmailRepository()

    if email_repo.has_sent_report(wf_id):
        return {"email_report_status": "ALREADY_SENT"}

    email_svc = EmailService()
    res = email_svc.send_report(
        subject=report.get("subject", f"AI Content Automation - Execution Report - {wf_id}"),
        text_body=report.get("text_body", ""),
        html_body=report.get("html_body", ""),
        image_path=state.get("image_path"),
    )
    email_repo.save_email_report(
        workflow_id=wf_id,
        recipient=res["recipient"],
        subject=report.get("subject", f"AI Content Automation - Execution Report - {wf_id}"),
        report_body_text=report.get("text_body", ""),
        report_body_html=report.get("html_body", ""),
        delivery_status=res["delivery_status"],
        attempt_count=res["attempt_count"],
        error_message=res.get("error_message"),
    )
    return {"email_report_status": res["delivery_status"]}


def save_final_log_node(state: WorkflowState) -> dict[str, Any]:
    wf_id = state["workflow_id"]
    _log_exec(
        wf_id,
        _orchestrator.name,
        state.get("workflow_status", "COMPLETED"),
        f"command={state.get('command')}",
        f"overall={state.get('overall_result')} email={state.get('email_report_status')}",
        None,
        int(state.get("retry_count", 0)),
        time.perf_counter(),
        datetime.now(timezone.utc),
    )
    return {"current_stage": "COMPLETED"}
