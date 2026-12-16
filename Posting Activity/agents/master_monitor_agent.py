from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from config.settings import get_settings

logger = logging.getLogger(__name__)


class MasterMonitoringAgent:
    """
    MASTER MONITORING AGENT: Audits the entire end-to-end workflow execution,
    ingests TagUIMonitorAgent step telemetry, identifies every struggle, bottleneck,
    fallback, or failure with its exact root cause and fix steps, and reports directly
    to BrainManagerAgent for inclusion in the final email report.
    """

    name = "MasterMonitoringAgent"

    def audit(
        self,
        state: dict[str, Any],
        agent_logs: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        wf_id = state.get("workflow_id", "unknown")
        logs = list(agent_logs or [])
        errors = list(state.get("agent_errors") or [])
        fallbacks = [str(f) for f in (state.get("fallback_history") or [])]
        tagui_rep = dict(state.get("tagui_monitor_report") or {})
        selected_platforms = state.get("selected_platforms") or ["linkedin", "x"]
        in_docker = Path("/.dockerenv").exists()

        findings: list[dict[str, str]] = []

        def _add(component: str, severity: str, issue: str, root_cause: str, how_to_fix: str) -> None:
            findings.append(
                {
                    "component": component,
                    "severity": severity,
                    "issue": issue,
                    "root_cause": root_cause,
                    "how_to_fix": how_to_fix,
                }
            )

        # 1. X / TagUI Monitoring Check (via TagUIMonitorAgent)
        x_status = state.get("x_publication_status", "NOT_STARTED")
        if "x" in selected_platforms:
            if tagui_rep:
                if not tagui_rep.get("overall_ok"):
                    eng = "Playwright" if tagui_rep.get("engine") == "playwright" else "TagUI"
                    _add(
                        component=f"X / {eng} ({tagui_rep.get('failed_step', 'unknown')})",
                        severity="CRITICAL",
                        issue=f"{eng} failed at step '{tagui_rep.get('failed_step')}' (X status: {x_status}).",
                        root_cause=str(tagui_rep.get("cause") or f"{eng} execution did not complete."),
                        how_to_fix=str(tagui_rep.get("how_to_fix") or "Check X browser logs and DISPLAY=:10.0 on host."),
                    )
            elif x_status in ("MANUAL_PENDING", "FAILED"):
                _add(
                    component="XPublisher",
                    severity="CRITICAL" if x_status == "FAILED" else "WARNING",
                    issue=f"X post did not publish automatically (status={x_status}).",
                    root_cause=(
                        "App is running inside Docker without host Chrome session access."
                        if in_docker
                        else ("X_USE_PLAYWRIGHT / X_USE_TAGUI disabled and X API credentials are empty." if not (settings.X_USE_PLAYWRIGHT or settings.X_USE_TAGUI) else "No X browser step trace was captured.")
                    ),
                    how_to_fix="Enable `X_USE_PLAYWRIGHT=true` on host systemd service (`ai-automation-approval`) with `TAGUI_DISPLAY=:10.0`.",
                )

        # 2. LinkedIn Publishing Check
        li_status = state.get("linkedin_publication_status", "NOT_STARTED")
        if "linkedin" in selected_platforms and li_status in ("FAILED", "MANUAL_PENDING"):
            li_errs = [e.get("message") for e in errors if e.get("agent") == "LinkedInPublisher"]
            _add(
                component="LinkedInPublisher",
                severity="CRITICAL" if li_status == "FAILED" else "WARNING",
                issue=f"LinkedIn did not publish (status={li_status}).",
                root_cause=li_errs[0] if li_errs else "LinkedIn OAuth token missing or expired.",
                how_to_fix="Run `linkedin-auth` to refresh your LinkedIn OAuth access token in `.env`.",
            )

        # 3. Image Search Pipeline Check (Google-only, no generation)
        img_status = state.get("image_status", "NOT_STARTED")
        img_meta = state.get("image_metadata") or {}
        if img_status in ("SKIPPED_NO_MATCH", "FAILED"):
            raw_err = str(img_meta.get("error") or "")
            if not raw_err:
                fb_match = [f for f in fallbacks if "google_search_failed:" in f]
                raw_err = fb_match[0].split("google_search_failed:", 1)[1] if fb_match else "No valid Google/article candidate passed checks."
            if "r1_cands=0" in raw_err:
                cause = f"Google Images returned 0 extractable URLs (possible Google consent/CAPTCHA gate on datacenter IP or article scan failure). Detail: {raw_err}"
                fix = "Verify Chromium can load Google Images/source article cleanly without anti-bot gate, or check network/article og:image availability."
            elif "vision_err=" in raw_err and "None" not in raw_err.split("vision_err=", 1)[1].split(",")[0]:
                cause = f"Gemini Vision model errored during image evaluation (`VISION_MODEL={settings.VISION_MODEL}`). Detail: {raw_err}"
                fix = "Ensure `VISION_MODEL=gemini-2.5-flash` (or valid multimodal key) has quota in `.env`."
            else:
                cause = f"Downloaded candidates did not pass strict dimension/quality or relevance check. Detail: {raw_err}"
                fix = "Inspect `r1_stats` and `reject` reason above; broaden headline keywords if needed (generation stays disabled)."
            _add(
                component="ImageCreationAgent (Google Search)",
                severity="WARNING",
                issue=f"No image attached to post (status={img_status}; generation disabled).",
                root_cause=cause[:320],
                how_to_fix=fix,
            )

        # 4. LLM, Scraping, DB Guard & Agent Latency Struggles
        for fb in fallbacks:
            if fb.startswith("skipped_blocked_source:"):
                src = fb.split(":", 1)[1]
                _add(
                    component=f"TrendDiscoveryAgent ({src})",
                    severity="INFO",
                    issue=f"Source '{src}' was skipped due to anti-bot/CAPTCHA gate.",
                    root_cause="Target site served a bot/CAPTCHA challenge (`just a moment` / Cloudflare); skipped per policy.",
                    how_to_fix="No action required; remaining open AI news sources were used automatically.",
                )
            elif "groq" in fb.lower() or "quota" in fb.lower():
                _add(
                    component="GeminiService -> Groq Backup",
                    severity="WARNING",
                    issue=f"Primary LLM fell back or triggered recovery ({fb}).",
                    root_cause=f"Gemini primary model (`{settings.GEMINI_MODEL}`) hit an error or quota limit and fell back cleanly to Groq (`{settings.GROQ_MODEL}`).",
                    how_to_fix="Verify `GEMINI_MODEL` / `GEMINI_API_KEY` quota if Groq fallback happens on every run.",
                )

        for err in errors:
            agent_name = str(err.get("agent") or "UnknownAgent")
            cat = str(err.get("category") or "ERROR")
            msg = str(err.get("message") or "")
            if agent_name in ("XPublisher", "LinkedInPublisher") or " anti-bot" in msg.lower() or "anti-bot" in msg.lower():
                continue  # Already covered with richer root-cause detail above
            if "ssl connection has been closed" in msg.lower() or "operationalerror" in msg.lower():
                _add(
                    component=agent_name,
                    severity="CRITICAL",
                    issue="Supabase PostgreSQL SSL connection dropped unexpectedly.",
                    root_cause="Idle Supabase/PgBouncer SSL socket was closed by NAT or pooler before query execution.",
                    how_to_fix="DatabaseService now checks connection liveness (`SELECT 1`), expires idle sockets after 180s, and auto-retries on OperationalError.",
                )
                continue
            _add(
                component=agent_name,
                severity="WARNING" if cat == "WEBSITE_UNAVAILABLE" else "CRITICAL",
                issue=f"{agent_name} reported {cat}.",
                root_cause=msg[:280],
                how_to_fix="Check logs/automation.log on EC2 for stack trace and verify external dependencies.",
            )

        for log in logs:
            dur = float(log.get("execution_duration") or 0.0)
            ag = str(log.get("agent_name") or "")
            st = str(log.get("execution_status") or "")
            if st == "FAILED":
                _add(
                    component=ag,
                    severity="CRITICAL",
                    issue=f"Agent `{ag}` ended with FAILED status.",
                    root_cause=str(log.get("error_message") or "Unspecified execution error."),
                    how_to_fix="Inspect failing stage inputs and service credentials.",
                )
            elif dur > 60.0 and ag not in ("XPublisher", "TagUIMonitorAgent"):
                _add(
                    component=ag,
                    severity="INFO",
                    issue=f"Agent `{ag}` ran slowly ({dur:.1f}s).",
                    root_cause="Playwright page timeouts or multi-round retries slowed down this stage.",
                    how_to_fix="Review `BROWSER_TIMEOUT_MS` and blocked sources if duration keeps increasing.",
                )

        critical_cnt = sum(1 for f in findings if f["severity"] == "CRITICAL")
        warning_cnt = sum(1 for f in findings if f["severity"] == "WARNING")
        overall_health = (
            "ACTION_REQUIRED" if critical_cnt > 0 else ("DEGRADED" if warning_cnt > 0 else "HEALTHY")
        )

        logger.info(
            "MasterMonitoringAgent [%s]: health=%s critical=%s warning=%s total_findings=%s",
            wf_id,
            overall_health,
            critical_cnt,
            warning_cnt,
            len(findings),
        )
        return {
            "agent": self.name,
            "workflow_id": wf_id,
            "health_status": overall_health,
            "runtime_environment": "docker_container" if in_docker else "host_os",
            "tagui_monitor_report": tagui_rep,
            "findings": findings,
            "critical_count": critical_cnt,
            "warning_count": warning_cnt,
            "info_count": len(findings) - critical_cnt - warning_cnt,
        }
