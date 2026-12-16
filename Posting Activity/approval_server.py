from __future__ import annotations

import html
import logging
import os
import random
import subprocess
import threading
import time
import traceback
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from fastapi import BackgroundTasks, FastAPI, Query
from fastapi.responses import HTMLResponse
import psycopg

from agents.master_monitor_agent import MasterMonitoringAgent
from agents.orchestrator import BrainManagerAgent
from config.settings import get_settings
from graph.workflow import resume_workflow, start_workflow
from repositories.agent_log_repository import AgentLogRepository
from repositories.email_repository import EmailRepository
from repositories.workflow_repository import WorkflowRepository
from services.approval_email_service import verify_approval_token
from services.database_service import get_db_service
from services.email_service import EmailService
from services.reporting_service import ReportingService

logger = logging.getLogger(__name__)
_scheduler = BackgroundScheduler()
JOB_ID = "aws_daily_content_job"
JOB_ID_EVENING = "aws_daily_content_job_evening"
_daily_job_lock = threading.Lock()
_run_started_mono: Optional[float] = None
STALE_RUN_TIMEOUT_SECONDS = 900.0
_last_run_status: dict[str, Any] = {
    "running_now": False,
    "workflow_id": None,
    "command": None,
    "status": "IDLE",
    "topic": None,
    "error": None,
    "updated_at": None,
}


def _send_failure_alert_email(
    wf_id: str,
    command: str,
    exc: Exception,
    tb_text: str,
) -> None:
    """Ensure ANY unhandled exception in daily/scheduled execution sends a full Master Monitor email."""
    try:
        email_repo = EmailRepository()
        if email_repo.has_sent_report(wf_id):
            return

        logs: list[dict[str, Any]] = []
        try:
            logs = AgentLogRepository().get_logs_for_workflow(wf_id)
        except Exception:
            pass

        err_msg = f"{type(exc).__name__}: {exc}\n\nTraceback:\n{tb_text[-1200:]}"
        fail_state: dict[str, Any] = {
            "workflow_id": wf_id,
            "command": command,
            "workflow_status": "FAILED",
            "overall_result": "FAILED",
            "selected_topic": {"article_title": "Daily Run Crashed Before Topic Selection"},
            "agent_errors": [
                {
                    "agent": "DailySchedulerRunner",
                    "category": "UNHANDLED_EXCEPTION",
                    "message": err_msg[:1000],
                    "attempt": 1,
                }
            ],
            "fallback_history": [f"unhandled_crash:{type(exc).__name__}"],
        }
        master_report = MasterMonitoringAgent().audit(fail_state, agent_logs=logs)
        manager_summary = BrainManagerAgent().review_monitoring_report(fail_state, master_report)
        enriched = {
            **fail_state,
            "master_monitor_report": master_report,
            "manager_diagnostic_summary": manager_summary,
        }
        report = ReportingService().build_report(enriched, logs)
        res = EmailService().send_report(
            subject=f"[ACTION REQUIRED] Daily Task Failed - {wf_id}",
            text_body=report["text_body"],
            html_body=report["html_body"],
        )
        email_repo.save_email_report(
            workflow_id=wf_id,
            recipient=res["recipient"],
            subject=f"[ACTION REQUIRED] Daily Task Failed - {wf_id}",
            report_body_text=report["text_body"],
            report_body_html=report["html_body"],
            delivery_status=res["delivery_status"],
            attempt_count=res["attempt_count"],
            error_message=res.get("error_message"),
        )
    except Exception as mail_exc:
        logger.exception("Failed sending crash alert email for %s: %s", wf_id, mail_exc)


def _reclaim_hung_headless_chrome_if_stale() -> bool:
    """If an earlier run has been stuck > 15 min, kill only temp headless Chrome profiles so it unwinds safely."""
    if not _daily_job_lock.locked() or _run_started_mono is None:
        return False
    elapsed = time.monotonic() - _run_started_mono
    if elapsed < STALE_RUN_TIMEOUT_SECONDS:
        return False
    logger.error(
        "Active run %s has been stuck for %.0fs (> %ss). Cleaning up temporary headless Chrome profiles.",
        _last_run_status.get("workflow_id"),
        elapsed,
        STALE_RUN_TIMEOUT_SECONDS,
    )
    if os.name != "nt":
        for pat in ("pw_fetch_", "pw_many_", "playwright_chromiumdev_profile"):
            try:
                subprocess.run(["pkill", "-9", "-f", pat], check=False, capture_output=True)
            except Exception:
                pass
    return True


def run_daily_job(
    skip_scrape_if_queued: bool = False,
    test_mode: bool | None = None,
    command: Optional[str] = None,
) -> dict[str, Any]:
    """Run one daily pipeline with overlap guard and guaranteed failure alert emailing."""
    global _run_started_mono
    if not _daily_job_lock.acquire(blocking=False):
        reclaimed = _reclaim_hung_headless_chrome_if_stale()
        if reclaimed:
            # Give the unwinding thread up to 5s to release the lock cleanly
            if not _daily_job_lock.acquire(timeout=5.0):
                return {
                    "ok": False,
                    "already_running": True,
                    "workflow_id": _last_run_status.get("workflow_id"),
                    "workflow_status": "STALE_UNWINDING",
                }
        else:
            logger.warning("Skipping overlapping run_daily_job because another run is already in progress.")
            return {
                "ok": False,
                "already_running": True,
                "workflow_id": _last_run_status.get("workflow_id"),
                "workflow_status": "ALREADY_RUNNING",
            }

    settings = get_settings()
    wf_id = f"wf-{uuid.uuid4().hex[:10]}"
    chosen_cmd = (command or settings.DAILY_COMMAND or "start").lower()
    if chosen_cmd not in ("start", "linkedin", "twitter"):
        chosen_cmd = "start"

    _run_started_mono = time.monotonic()
    _last_run_status.update(
        {
            "running_now": True,
            "workflow_id": wf_id,
            "command": chosen_cmd,
            "status": "RUNNING",
            "topic": None,
            "error": None,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    try:
        db = get_db_service()
        db.run_migrations()

        use_test = settings.TEST_MODE if test_mode is None else test_mode
        logger.info("Starting daily job %s (command=%s, skip_scrape=%s)", wf_id, chosen_cmd, skip_scrape_if_queued)
        try:
            outcome = start_workflow(
                workflow_id=wf_id,
                command=chosen_cmd,
                test_mode=use_test,
                require_human_approval=True,
                unattended=True,
                skip_scrape_if_queued=skip_scrape_if_queued,
                send_approval_email_on_pause=True,
            )
        except psycopg.OperationalError as db_exc:
            logger.warning("Transient DB SSL error starting %s (%s); resetting pool and retrying once.", wf_id, db_exc)
            db.reset_pool()
            time.sleep(2.0)
            wf_id = f"wf-{uuid.uuid4().hex[:10]}"
            _last_run_status["workflow_id"] = wf_id
            outcome = start_workflow(
                workflow_id=wf_id,
                command=chosen_cmd,
                test_mode=use_test,
                require_human_approval=True,
                unattended=True,
                skip_scrape_if_queued=skip_scrape_if_queued,
                send_approval_email_on_pause=True,
            )
        res = outcome.get("result") or {}
        paused_at = outcome.get("next") or []
        wf_status = "AWAITING_APPROVAL" if "human_approval" in paused_at else res.get("workflow_status", "UNKNOWN")
        topic_title = (res.get("selected_topic") or {}).get("article_title")
        _last_run_status.update(
            {
                "running_now": False,
                "status": wf_status,
                "topic": topic_title,
                "error": None if wf_status != "FAILED" else str(res.get("agent_errors") or "Workflow failed"),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        logger.info("Finished daily job %s with status=%s topic=%s", wf_id, wf_status, topic_title)
        return {
            "ok": wf_status != "FAILED",
            "workflow_id": wf_id,
            "workflow_status": wf_status,
            "topic": topic_title,
            "next": paused_at,
            "result": res,
        }
    except Exception as exc:
        tb_text = traceback.format_exc()
        logger.exception("Unhandled error inside run_daily_job (%s): %s", wf_id, exc)
        _last_run_status.update(
            {
                "running_now": False,
                "status": "FAILED",
                "error": f"{type(exc).__name__}: {exc}",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        try:
            WorkflowRepository().update_workflow(wf_id, workflow_status="FAILED", overall_result="FAILED")
        except Exception:
            pass
        _send_failure_alert_email(wf_id=wf_id, command=chosen_cmd, exc=exc, tb_text=tb_text)
        return {
            "ok": False,
            "workflow_id": wf_id,
            "workflow_status": "FAILED",
            "error": str(exc),
        }
    finally:
        _run_started_mono = None
        _daily_job_lock.release()


def _run_reject_retry_background(rejected_wf_id: str) -> None:
    try:
        resume_workflow(
            workflow_id=rejected_wf_id,
            resume_payload={"approval_status": "CANCELLED", "notes": "Rejected via email; retrying next topic."},
        )
        WorkflowRepository().update_workflow(rejected_wf_id, workflow_status="REJECTED", approval_status="REJECTED")
    except Exception as exc:
        logger.warning("Failed closing rejected workflow %s: %s", rejected_wf_id, exc)

    # Zero-scrape retry using next highest-scoring unselected topic queued in Supabase
    run_daily_job(skip_scrape_if_queued=True)


def _parse_hhmm_minutes(hhmm: str) -> int:
    hour_str, minute_str = (hhmm.strip().split(":") + ["0"])[:2]
    return int(hour_str) * 60 + int(minute_str)


def pick_daily_run_time(
    target_date: date,
    settings=None,
    rng: Optional[random.Random] = None,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> datetime:
    """Pick one randomized daily timestamp inside the configured IST window (default [08:00, 11:00) IST)."""
    cfg = settings or get_settings()
    gen = rng or random.SystemRandom()
    tz = ZoneInfo(cfg.DAILY_TIMEZONE)

    win_start = _parse_hhmm_minutes(window_start or cfg.DAILY_WINDOW_START)
    win_end = _parse_hhmm_minutes(window_end or cfg.DAILY_WINDOW_END)

    if window_start is not None or window_end is not None:
        chosen_pool = list(range(win_start, max(win_start + 1, win_end)))
    else:
        peak_start = max(win_start, _parse_hhmm_minutes(cfg.DAILY_PEAK_START))
        peak_end = min(win_end, _parse_hhmm_minutes(cfg.DAILY_PEAK_END))

        peak_minutes = list(range(peak_start, peak_end))
        off_peak_minutes = list(range(win_start, peak_start)) + list(range(peak_end, win_end))

        if peak_minutes and off_peak_minutes:
            chosen_pool = peak_minutes if gen.random() < float(cfg.DAILY_PEAK_WEIGHT) else off_peak_minutes
        else:
            chosen_pool = peak_minutes or off_peak_minutes or [win_start]

    minute_of_day = gen.choice(chosen_pool)
    second = gen.randint(0, 59)
    return datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        minute_of_day // 60,
        minute_of_day % 60,
        second,
        tzinfo=tz,
    )


def schedule_next_daily_job(force_tomorrow: bool = False, rng: Optional[random.Random] = None) -> Optional[datetime]:
    """Schedule the next random morning daily job using DateTrigger inside [08:00, 11:00) IST."""
    settings = get_settings()
    if not settings.DAILY_SCHEDULE_ENABLED:
        return None
    tz = ZoneInfo(settings.DAILY_TIMEZONE)
    now = datetime.now(tz)

    if not settings.DAILY_RANDOM_WINDOW_ENABLED:
        hour_str, minute_str = (settings.DAILY_RUN_TIME.split(":") + ["0"])[:2]
        trigger = CronTrigger(hour=int(hour_str), minute=int(minute_str), timezone=settings.DAILY_TIMEZONE)
        _scheduler.add_job(run_daily_job, trigger=trigger, id=JOB_ID, replace_existing=True, max_instances=1)
        job = _scheduler.get_job(JOB_ID)
        return job.next_run_time if job else None

    if force_tomorrow:
        run_dt = pick_daily_run_time(now.date() + timedelta(days=1), settings=settings, rng=rng)
    else:
        candidate = pick_daily_run_time(now.date(), settings=settings, rng=rng)
        run_dt = candidate if candidate > now + timedelta(seconds=30) else pick_daily_run_time(
            now.date() + timedelta(days=1), settings=settings, rng=rng
        )

    _scheduler.add_job(
        _run_daily_and_reschedule,
        trigger=DateTrigger(run_date=run_dt, timezone=tz),
        id=JOB_ID,
        replace_existing=True,
        max_instances=1,
    )
    logger.info("Scheduled next morning daily job for %s (%s).", run_dt.isoformat(), settings.DAILY_COMMAND)
    return run_dt


def schedule_next_evening_job(force_tomorrow: bool = False, rng: Optional[random.Random] = None) -> Optional[datetime]:
    """Schedule the next random evening daily job using DateTrigger inside [16:00, 19:00) IST."""
    settings = get_settings()
    if not (
        settings.DAILY_SCHEDULE_ENABLED
        and settings.DAILY_RANDOM_WINDOW_ENABLED
        and getattr(settings, "DAILY_SECOND_SLOT_ENABLED", False)
    ):
        return None
    tz = ZoneInfo(settings.DAILY_TIMEZONE)
    now = datetime.now(tz)
    ev_start = settings.DAILY_EVENING_WINDOW_START
    ev_end = settings.DAILY_EVENING_WINDOW_END

    if force_tomorrow:
        run_dt = pick_daily_run_time(
            now.date() + timedelta(days=1), settings=settings, rng=rng, window_start=ev_start, window_end=ev_end
        )
    else:
        candidate = pick_daily_run_time(
            now.date(), settings=settings, rng=rng, window_start=ev_start, window_end=ev_end
        )
        run_dt = candidate if candidate > now + timedelta(seconds=30) else pick_daily_run_time(
            now.date() + timedelta(days=1), settings=settings, rng=rng, window_start=ev_start, window_end=ev_end
        )

    _scheduler.add_job(
        _run_evening_and_reschedule,
        trigger=DateTrigger(run_date=run_dt, timezone=tz),
        id=JOB_ID_EVENING,
        replace_existing=True,
        max_instances=1,
    )
    logger.info("Scheduled next evening daily job for %s (%s).", run_dt.isoformat(), settings.DAILY_COMMAND)
    return run_dt


def _run_daily_and_reschedule() -> None:
    try:
        run_daily_job(skip_scrape_if_queued=False, test_mode=None)
    except Exception as exc:
        logger.exception("Scheduled morning daily run failed: %s", exc)
    finally:
        schedule_next_daily_job(force_tomorrow=True)


def _run_evening_and_reschedule() -> None:
    try:
        run_daily_job(skip_scrape_if_queued=False, test_mode=None)
    except Exception as exc:
        logger.exception("Scheduled evening daily run failed: %s", exc)
    finally:
        schedule_next_evening_job(force_tomorrow=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _scheduler
    settings = get_settings()
    db = get_db_service()
    if db.health_check().get("ok"):
        db.run_migrations()

    if settings.DAILY_SCHEDULE_ENABLED:
        if not _scheduler.running:
            _scheduler = BackgroundScheduler()
            _scheduler.start()
        next_dt = schedule_next_daily_job(force_tomorrow=False)
        next_ev_dt = schedule_next_evening_job(force_tomorrow=False)
        logger.info(
            "AWS daily scheduler started (random_window=%s, next_morning=%s, next_evening=%s, command=%s).",
            settings.DAILY_RANDOM_WINDOW_ENABLED,
            next_dt.isoformat() if next_dt else "none",
            next_ev_dt.isoformat() if next_ev_dt else "none",
            settings.DAILY_COMMAND,
        )
    yield
    if _scheduler.running:
        _scheduler.shutdown(wait=False)
        _scheduler = BackgroundScheduler()
    db.close()


app = FastAPI(title="AI Content Automation AWS Approval Service", lifespan=lifespan)


@app.get("/health")
def health():
    settings = get_settings()
    job = _scheduler.get_job(JOB_ID) if _scheduler.running else None
    ev_job = _scheduler.get_job(JOB_ID_EVENING) if _scheduler.running else None
    mode = "random_window" if settings.DAILY_RANDOM_WINDOW_ENABLED else "fixed_cron"
    if not settings.DAILY_RANDOM_WINDOW_ENABLED:
        window_desc = f"{settings.DAILY_RUN_TIME} ({settings.DAILY_TIMEZONE})"
    elif (
        settings.DAILY_WINDOW_START == settings.DAILY_PEAK_START
        and settings.DAILY_WINDOW_END == settings.DAILY_PEAK_END
    ) or settings.DAILY_PEAK_WEIGHT >= 1.0:
        window_desc = f"random {settings.DAILY_WINDOW_START}-{settings.DAILY_WINDOW_END} ({settings.DAILY_TIMEZONE})"
    else:
        window_desc = (
            f"{settings.DAILY_WINDOW_START}-{settings.DAILY_WINDOW_END} "
            f"({int(settings.DAILY_PEAK_WEIGHT * 100)}% {settings.DAILY_PEAK_START}-{settings.DAILY_PEAK_END}, {settings.DAILY_TIMEZONE})"
        )
    second_enabled = bool(
        settings.DAILY_SCHEDULE_ENABLED
        and settings.DAILY_RANDOM_WINDOW_ENABLED
        and getattr(settings, "DAILY_SECOND_SLOT_ENABLED", False)
    )
    next_morning_iso = job.next_run_time.isoformat() if (job and job.next_run_time) else None
    next_evening_iso = ev_job.next_run_time.isoformat() if (ev_job and ev_job.next_run_time) else None
    return {
        "status": "ok",
        "db_ok": get_db_service().health_check().get("ok", False),
        "daily_schedule_enabled": settings.DAILY_SCHEDULE_ENABLED,
        "daily_schedule_mode": mode,
        "daily_posts_per_day": 2 if second_enabled else 1,
        "daily_run_time": window_desc,
        "evening_run_time": (
            f"random {settings.DAILY_EVENING_WINDOW_START}-{settings.DAILY_EVENING_WINDOW_END} ({settings.DAILY_TIMEZONE})"
            if second_enabled
            else None
        ),
        "next_run": next_morning_iso,
        "next_evening_run": next_evening_iso,
        "next_runs": sorted([t for t in (next_morning_iso, next_evening_iso) if t]),
    }


@app.get("/status")
def service_status():
    latest_wf = None
    try:
        wf = WorkflowRepository().get_latest_workflow()
        if wf:
            latest_wf = {
                "workflow_id": wf.get("workflow_id"),
                "command": wf.get("command"),
                "workflow_status": wf.get("workflow_status"),
                "approval_status": wf.get("approval_status"),
                "overall_result": wf.get("overall_result"),
                "selected_topic": wf.get("selected_topic"),
                "started_at": wf["started_at"].isoformat() if wf.get("started_at") else None,
            }
    except Exception as exc:
        latest_wf = {"error": str(exc)}
    return {
        "running_now": _daily_job_lock.locked(),
        "last_run": _last_run_status,
        "latest_db_workflow": latest_wf,
    }


@app.post("/daily-run")
def trigger_daily_run(
    background_tasks: BackgroundTasks,
    command: Optional[str] = Query(default=None, description="Optional override: start | linkedin | twitter"),
):
    if _daily_job_lock.locked() and not _reclaim_hung_headless_chrome_if_stale():
        return {
            "started": False,
            "already_running": True,
            "active_run": _last_run_status,
            "message": "A daily run is already in progress; check GET /status for live progress.",
        }
    background_tasks.add_task(run_daily_job, False, None, command)
    return {
        "started": True,
        "command": command or get_settings().DAILY_COMMAND,
        "message": "Daily run triggered; approval or failure alert email will be sent automatically.",
    }


def _html_page(title: str, body_html: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content=f"""
        <html><body style="font-family:Segoe UI,Arial,sans-serif;background:#0f172a;color:#f8fafc;padding:40px;">
          <div style="max-width:640px;margin:auto;background:#1e293b;border:1px solid #334155;border-radius:12px;padding:28px;">
            <h2 style="margin-top:0;">{html.escape(title)}</h2>
            {body_html}
          </div>
        </body></html>
        """,
        status_code=status_code,
    )


@app.get("/approve", response_class=HTMLResponse)
def handle_email_approval(
    background_tasks: BackgroundTasks,
    wf: str = Query(...),
    action: str = Query(...),
    exp: int = Query(...),
    sig: str = Query(...),
):
    ok, reason = verify_approval_token(wf, action, exp, sig)
    if not ok:
        return _html_page("Invalid or Expired Link", f"<p>{html.escape(reason)}</p>", status_code=403)

    wf_row = WorkflowRepository().get_workflow(wf)
    if not wf_row:
        return _html_page("Workflow Not Found", f"<p>Workflow <code>{html.escape(wf)}</code> does not exist.</p>", status_code=404)

    if wf_row["workflow_status"] != "AWAITING_APPROVAL":
        return _html_page(
            "Action Already Recorded",
            f"<p>Workflow <code>{html.escape(wf)}</code> is already in status <strong>{html.escape(wf_row['workflow_status'])}</strong>. Duplicate actions are blocked.</p>",
        )

    if action == "post":
        cmd = (wf_row.get("command") or "start").lower()
        approval_choice = "APPROVE_LINKEDIN_ONLY" if cmd == "linkedin" else ("APPROVE_X_ONLY" if cmd == "twitter" else "APPROVE_BOTH")
        try:
            outcome = resume_workflow(
                workflow_id=wf,
                resume_payload={"approval_status": approval_choice, "notes": "Approved via email POST button"},
            )
        except Exception as exc:
            tb_text = traceback.format_exc()
            logger.exception("Approval resume_workflow failed for %s: %s", wf, exc)
            try:
                WorkflowRepository().update_workflow(wf, workflow_status="FAILED", overall_result="FAILED")
            except Exception:
                pass
            _send_failure_alert_email(wf_id=wf, command=cmd, exc=exc, tb_text=tb_text)
            return _html_page(
                "Publishing Failed — Alert Email Sent",
                f"<p>Workflow <code>{html.escape(wf)}</code> encountered an error: <code>{html.escape(str(exc))}</code>.</p>"
                "<p>A detailed Master Monitoring error report has been emailed to you.</p>",
                status_code=500,
            )
        res = outcome.get("result") or {}
        urls = res.get("publication_urls") or {}
        return _html_page(
            "Post Approved & Processed",
            f"<p>Workflow <code>{html.escape(wf)}</code> finished with result <strong>{html.escape(str(res.get('overall_result')))}</strong>.</p>"
            f"<p>LinkedIn: {html.escape(str(res.get('linkedin_publication_status', 'N/A')))} {html.escape(str(urls.get('linkedin', '')))}</p>"
            f"<p>X: {html.escape(str(res.get('x_publication_status', 'N/A')))} {html.escape(str(urls.get('x', '')))}</p>",
        )

    if action == "reject_retry":
        background_tasks.add_task(_run_reject_retry_background, wf)
        return _html_page(
            "Rejected — Retrying With Another Topic",
            f"<p>Workflow <code>{html.escape(wf)}</code> was rejected.</p>"
            "<p>A new run using the next ranked topic from Supabase (zero extra web scraping) has started. You will receive a fresh approval email shortly.</p>",
        )

    # action == "skip_today"
    resume_workflow(
        workflow_id=wf,
        resume_payload={"approval_status": "CANCELLED", "notes": "Today No Post clicked via email"},
    )
    WorkflowRepository().update_workflow(wf, workflow_status="CANCELLED_TODAY", approval_status="CANCELLED")
    return _html_page(
        "Cancelled for Today",
        f"<p>Workflow <code>{html.escape(wf)}</code> has been cancelled. Nothing will be posted today.</p>",
    )
