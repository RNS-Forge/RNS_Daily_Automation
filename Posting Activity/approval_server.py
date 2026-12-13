from __future__ import annotations

import html
import logging
import random
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from typing import Any, Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from fastapi import BackgroundTasks, FastAPI, Query
from fastapi.responses import HTMLResponse

from config.settings import get_settings
from graph.workflow import resume_workflow, start_workflow
from repositories.workflow_repository import WorkflowRepository
from services.approval_email_service import verify_approval_token
from services.database_service import get_db_service

logger = logging.getLogger(__name__)
_scheduler = BackgroundScheduler()
JOB_ID = "aws_daily_content_job"


def run_daily_job(
    skip_scrape_if_queued: bool = False,
    test_mode: bool | None = None,
    command: Optional[str] = None,
) -> dict[str, Any]:
    """Run one daily pipeline and pause at AWAITING_APPROVAL after emailing approval buttons."""
    settings = get_settings()
    db = get_db_service()
    db.run_migrations()

    wf_id = f"wf-{uuid.uuid4().hex[:10]}"
    use_test = settings.TEST_MODE if test_mode is None else test_mode
    chosen_cmd = (command or settings.DAILY_COMMAND or "start").lower()
    if chosen_cmd not in ("start", "linkedin", "twitter"):
        chosen_cmd = "start"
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
    return {
        "ok": wf_status != "FAILED",
        "workflow_id": wf_id,
        "workflow_status": wf_status,
        "topic": (res.get("selected_topic") or {}).get("article_title"),
        "next": paused_at,
        "result": res,
    }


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
) -> datetime:
    """Pick one randomized daily timestamp inside [07:00, 19:00) IST with 75% bias in [08:00, 11:00)."""
    cfg = settings or get_settings()
    gen = rng or random.SystemRandom()
    tz = ZoneInfo(cfg.DAILY_TIMEZONE)

    win_start = _parse_hhmm_minutes(cfg.DAILY_WINDOW_START)
    win_end = _parse_hhmm_minutes(cfg.DAILY_WINDOW_END)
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
    """Schedule the next random daily job using DateTrigger (75% 08:00-11:00, 25% 07:00-08:00 / 11:00-19:00 IST)."""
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
    logger.info("Scheduled next random daily job for %s (%s).", run_dt.isoformat(), settings.DAILY_COMMAND)
    return run_dt


def _run_daily_and_reschedule() -> None:
    try:
        run_daily_job(skip_scrape_if_queued=False, test_mode=None)
    except Exception as exc:
        logger.exception("Scheduled daily run failed: %s", exc)
    finally:
        schedule_next_daily_job(force_tomorrow=True)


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
        logger.info(
            "AWS daily scheduler started (random_window=%s, next_run=%s, command=%s).",
            settings.DAILY_RANDOM_WINDOW_ENABLED,
            next_dt.isoformat() if next_dt else "none",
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
    mode = "random_window" if settings.DAILY_RANDOM_WINDOW_ENABLED else "fixed_cron"
    window_desc = (
        f"{settings.DAILY_WINDOW_START}-{settings.DAILY_WINDOW_END} "
        f"({int(settings.DAILY_PEAK_WEIGHT * 100)}% {settings.DAILY_PEAK_START}-{settings.DAILY_PEAK_END}, {settings.DAILY_TIMEZONE})"
        if settings.DAILY_RANDOM_WINDOW_ENABLED
        else f"{settings.DAILY_RUN_TIME} ({settings.DAILY_TIMEZONE})"
    )
    return {
        "status": "ok",
        "db_ok": get_db_service().health_check().get("ok", False),
        "daily_schedule_enabled": settings.DAILY_SCHEDULE_ENABLED,
        "daily_schedule_mode": mode,
        "daily_run_time": window_desc,
        "next_run": job.next_run_time.isoformat() if (job and job.next_run_time) else None,
    }


@app.post("/daily-run")
def trigger_daily_run(
    background_tasks: BackgroundTasks,
    command: Optional[str] = Query(default=None, description="Optional override: start | linkedin | twitter"),
):
    background_tasks.add_task(run_daily_job, False, None, command)
    return {
        "started": True,
        "command": command or get_settings().DAILY_COMMAND,
        "message": "Daily run triggered; approval email will be sent when draft is ready.",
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
        outcome = resume_workflow(
            workflow_id=wf,
            resume_payload={"approval_status": approval_choice, "notes": "Approved via email POST button"},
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
