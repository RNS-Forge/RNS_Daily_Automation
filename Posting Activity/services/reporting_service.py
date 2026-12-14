from __future__ import annotations

import html
from datetime import datetime, timezone
from typing import Any

from config.settings import get_settings


def compute_overall_status(state: dict[str, Any]) -> str:
    """Compute canonical Section 12 overall status."""
    wf_status = state.get("workflow_status", "")
    approval = state.get("approval_status", "PENDING")
    selected_platforms = state.get("selected_platforms") or ["linkedin", "x"]
    li_pub = state.get("linkedin_publication_status", "NOT_STARTED")
    x_pub = state.get("x_publication_status", "NOT_STARTED")

    if wf_status == "FAILED":
        return "FAILED"
    if approval == "PENDING":
        return "AWAITING_APPROVAL"
    if approval in ("SAVED_AS_DRAFT", "REJECTED", "CANCELLED"):
        return "DRAFT_ONLY"

    statuses = []
    if "linkedin" in selected_platforms:
        statuses.append(li_pub)
    if "x" in selected_platforms:
        statuses.append(x_pub)

    if statuses and all(s in ("PUBLISHED", "MOCK_PUBLISHED") for s in statuses):
        return "SUCCESS"
    if any(s in ("PUBLISHED", "MOCK_PUBLISHED") for s in statuses):
        return "PARTIAL_SUCCESS"
    if any(s == "MANUAL_PENDING" for s in statuses):
        return "PARTIAL_SUCCESS" if len(statuses) > 1 else "DRAFT_ONLY"
    if any(s == "FAILED" for s in statuses):
        return "FAILED"
    return "DRAFT_ONLY"


class ReportingService:
    """Generate structured HTML and plain-text workflow execution reports."""

    def build_report(
        self,
        state: dict[str, Any],
        agent_logs: list[dict[str, Any]],
    ) -> dict[str, Any]:
        settings = get_settings()
        wf_id = state.get("workflow_id", "unknown")
        overall_status = state.get("overall_result") or compute_overall_status(state)
        subject = f"AI Content Automation - Execution Report - {wf_id}"

        started_at = state.get("started_at") or ""
        completed_at = state.get("completed_at") or datetime.now(timezone.utc).isoformat()
        duration = state.get("execution_duration", 0.0)
        selected_topic = state.get("selected_topic") or {}
        topic_title = selected_topic.get("article_title") or selected_topic.get("topic") or "None selected"
        source_url = selected_topic.get("source_url") or ""
        source_name = selected_topic.get("source_name") or ""
        published_at = selected_topic.get("published_at") or "Not specified"
        research_summary = (state.get("research_notes") or {}).get("research_summary") or "N/A"

        li_content = (state.get("linkedin_content") or {}).get("post_content") or "Not generated"
        x_content = (state.get("x_content") or {}).get("post_content") or "Not generated"
        li_status = state.get("linkedin_publication_status", "NOT_STARTED")
        x_status = state.get("x_publication_status", "NOT_STARTED")
        pub_urls = state.get("publication_urls") or {}
        li_url = pub_urls.get("linkedin") or "N/A"
        x_url = pub_urls.get("x") or "N/A"

        errors = state.get("agent_errors") or []
        fallbacks = state.get("fallback_history") or []
        retry_count = state.get("retry_count", 0)
        img_path = state.get("image_path") or "N/A"
        img_status = state.get("image_status", "NOT_STARTED")
        cmd_lower = (state.get("command") or "").lower()
        selected_platforms = state.get("selected_platforms") or (
            ["linkedin"] if cmd_lower == "linkedin" else (["x"] if cmd_lower == "twitter" else ["linkedin", "x"])
        )
        show_linkedin = ("linkedin" in selected_platforms) or li_content != "Not generated" or li_status != "NOT_STARTED"
        show_x = ("x" in selected_platforms) or x_content != "Not generated" or x_status != "NOT_STARTED"

        # Plain-text version
        agent_lines = []
        for log in agent_logs:
            agent_lines.append(
                f"- {log.get('agent_name')}: {log.get('execution_status')} | "
                f"duration={log.get('execution_duration', 0):.2f}s | retries={log.get('retry_count', 0)}"
                + (f" | error={log.get('error_message')}" if log.get("error_message") else "")
            )

        platform_text_lines: list[str] = []
        if show_linkedin:
            platform_text_lines.extend(
                [
                    "[LINKEDIN RESULT]",
                    f"Publication Status: {li_status}",
                    f"Publication URL: {li_url}",
                    f"Post Content:\n{li_content}",
                    "",
                ]
            )
        if show_x:
            platform_text_lines.extend(
                [
                    "[X RESULT]",
                    f"Publication Status: {x_status}",
                    f"Publication URL: {x_url}",
                    f"Post Content:\n{x_content}",
                    "",
                ]
            )

        # Monitoring telemetry (TagUIMonitorAgent + MasterMonitoringAgent -> BrainManagerAgent)
        tagui_rep = state.get("tagui_monitor_report") or {}
        master_rep = state.get("master_monitor_report") or {}
        mgr_summary = state.get("manager_diagnostic_summary") or {}
        tagui_steps = tagui_rep.get("steps") or {}
        findings = mgr_summary.get("findings") or master_rep.get("findings") or []

        tagui_text_lines: list[str] = []
        if tagui_rep:
            tagui_text_lines.extend(
                [
                    "",
                    "[TAGUI X STEP MONITOR]",
                    f"Overall TagUI OK: {tagui_rep.get('overall_ok')} | Failed Step: {tagui_rep.get('failed_step', 'NONE')} | Display: {tagui_rep.get('display', 'N/A')}",
                    f"Steps: script_runs={tagui_steps.get('script_runs')}, page_opened={tagui_steps.get('page_opened')}, textbox_clicked={tagui_steps.get('textbox_clicked')}, text_pasted={tagui_steps.get('text_pasted')}, image_uploaded={tagui_steps.get('image_uploaded')}, post_clicked={tagui_steps.get('post_clicked')}, post_confirmed={tagui_steps.get('post_confirmed')}",
                    f"Cause: {tagui_rep.get('cause', '')}",
                    f"How to Fix: {tagui_rep.get('how_to_fix', '')}",
                ]
            )

        master_text_lines: list[str] = ["", "[MASTER MONITORING & MANAGER BRIEFING]"]
        if mgr_summary:
            master_text_lines.append(
                f"Health: {mgr_summary.get('health_status', 'HEALTHY')} | Runtime: {mgr_summary.get('runtime_environment', 'unknown')} | Reported By: {mgr_summary.get('reported_by', 'MasterMonitoringAgent')} -> {mgr_summary.get('reviewed_by', 'BrainManagerAgent')}"
            )
            master_text_lines.append(f"Manager Briefing: {mgr_summary.get('headline', '')}")
        if findings:
            for item in findings:
                master_text_lines.append(
                    f"- [{item.get('severity')}] {item.get('component')}: {item.get('issue')} | Cause: {item.get('root_cause')} | Fix: {item.get('how_to_fix')}"
                )
        else:
            master_text_lines.append("- No operational struggles or issues detected.")

        text_body = "\n".join(
            [
                f"=== {subject} ===",
                "",
                "[EXECUTION SUMMARY]",
                f"Workflow ID: {wf_id}",
                f"Command: {state.get('command', '')}",
                f"Overall Status: {overall_status}",
                f"Started At: {started_at}",
                f"Completed At: {completed_at}",
                f"Duration: {duration}s",
                f"Selected Topic: {topic_title}",
                "",
                "[TOPIC INFORMATION]",
                f"Title: {topic_title}",
                f"Source: {source_name}",
                f"URL: {source_url}",
                f"Publication Date: {published_at}",
                f"Research Summary: {research_summary}",
                "",
                *platform_text_lines,
                "[IMAGE INFORMATION]",
                f"Image Status: {img_status}",
                f"Image Path: {img_path}",
                "",
                "[AGENT EXECUTION REPORT]",
                *(agent_lines or ["- No agent logs recorded."]),
                *tagui_text_lines,
                *master_text_lines,
                "",
                "[RECOVERY INFORMATION]",
                f"Total Retries: {retry_count}",
                f"Fallbacks Used: {fallbacks}",
                f"Errors: {errors}",
            ]
        )

        # HTML version (table-based layout + preheader for clean Gmail inbox rendering)
        esc = html.escape
        badge_bg, badge_fg = (
            ("#dcfce7", "#166534")
            if overall_status == "SUCCESS"
            else ("#fef3c7", "#92400e")
            if overall_status == "PARTIAL_SUCCESS"
            else ("#fee2e2", "#991b1b")
            if overall_status == "FAILED"
            else ("#e0f2fe", "#075985")
        )
        agent_rows_html = "".join(
            f"<tr><td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(l.get('agent_name')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(l.get('execution_status')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{float(l.get('execution_duration') or 0):.2f}s</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{int(l.get('retry_count') or 0)}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(l.get('error_message') or '-'))}</td></tr>"
            for l in agent_logs
        )

        li_html_block = (
            f"""              <h3 style="margin-bottom:6px;font-size:15px;">LinkedIn Result ({esc(str(li_status))})</h3>
              <p style="margin-top:0;font-size:13px;"><strong>URL:</strong> {esc(str(li_url))}</p>
              <div style="white-space:pre-wrap;background:#f8fafc;border:1px solid #e2e8f0;padding:14px;border-radius:8px;font-size:14px;line-height:1.55;">{esc(str(li_content))}</div>"""
            if show_linkedin
            else ""
        )
        x_html_block = (
            f"""              <h3 style="margin-bottom:6px;font-size:15px;">X Result ({esc(str(x_status))})</h3>
              <p style="margin-top:0;font-size:13px;"><strong>URL:</strong> {esc(str(x_url))}</p>
              <div style="white-space:pre-wrap;background:#f8fafc;border:1px solid #e2e8f0;padding:14px;border-radius:8px;font-size:14px;line-height:1.55;">{esc(str(x_content))}</div>"""
            if show_x
            else ""
        )

        tagui_html_block = ""
        if tagui_rep:
            step_labels = [
                ("1. Script Runs", tagui_steps.get("script_runs", "N/A")),
                ("2. X Page Opened", tagui_steps.get("page_opened", "N/A")),
                ("3. Textbox Clicked", tagui_steps.get("textbox_clicked", "N/A")),
                ("4. Text Pasted", tagui_steps.get("text_pasted", "N/A")),
                ("5. Image Uploaded", tagui_steps.get("image_uploaded", "N/A")),
                ("6. Post Button Clicked", tagui_steps.get("post_clicked", "N/A")),
                ("7. Post Confirmed", tagui_steps.get("post_confirmed", "N/A")),
            ]
            step_rows = "".join(
                f"<tr><td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(lbl)}</td>"
                f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;font-weight:700;color:{'#166534' if st_val == 'PASS' else ('#991b1b' if st_val == 'FAIL' else '#475569')};\">{esc(str(st_val))}</td></tr>"
                for lbl, st_val in step_labels
            )
            tagui_err_detail = (
                f"<p style=\"font-size:13px;color:#991b1b;background:#fef2f2;border:1px solid #fecaca;padding:10px;border-radius:6px;\">"
                f"<strong>Failed Step:</strong> {esc(str(tagui_rep.get('failed_step')))}<br/>"
                f"<strong>Cause:</strong> {esc(str(tagui_rep.get('cause', '')))}<br/>"
                f"<strong>How to Fix:</strong> {esc(str(tagui_rep.get('how_to_fix', '')))}</p>"
                if not tagui_rep.get("overall_ok")
                else "<p style=\"font-size:13px;color:#166534;\"><strong>TagUI Result:</strong> All X steps passed.</p>"
            )
            tagui_html_block = f"""
              <h3 style="margin-top:18px;margin-bottom:6px;font-size:15px;">TagUI X Publishing Step Monitor</h3>
              {tagui_err_detail}
              <table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:12px;border:1px solid #e2e8f0;">
                <tr style="background:#f8fafc;text-align:left;"><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Step</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Status</th></tr>
                {step_rows}
              </table>"""

        health_val = str(mgr_summary.get("health_status") or master_rep.get("health_status") or "HEALTHY")
        finding_rows = "".join(
            f"<tr><td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;font-weight:700;color:{'#991b1b' if f.get('severity') == 'CRITICAL' else ('#92400e' if f.get('severity') == 'WARNING' else '#075985')};\">{esc(str(f.get('severity')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(f.get('component')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(f.get('issue')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(f.get('root_cause')))}</td>"
            f"<td style=\"padding:6px 8px;border-bottom:1px solid #e2e8f0;\">{esc(str(f.get('how_to_fix')))}</td></tr>"
            for f in findings
        )
        master_html_block = f"""
              <h3 style="margin-top:18px;margin-bottom:6px;font-size:15px;">Master Monitoring Agent &amp; Manager Briefing ({esc(health_val)})</h3>
              <p style="font-size:13px;color:#334155;margin-top:0;"><strong>Manager Summary:</strong> {esc(str(mgr_summary.get('headline') or 'No monitoring issues detected.'))} <em>(Runtime: {esc(str(mgr_summary.get('runtime_environment') or master_rep.get('runtime_environment') or 'standard'))})</em></p>
              <table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:12px;border:1px solid #e2e8f0;">
                <tr style="background:#f8fafc;text-align:left;"><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Severity</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Component</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Issue</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Cause</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">How to Fix</th></tr>
                {finding_rows or '<tr><td colspan="5" style="padding:8px;color:#166534;">No operational struggles detected across workflow stages.</td></tr>'}
              </table>"""

        html_body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;color:#f4f6f9;">{esc(overall_status)}: {esc(str(topic_title)[:80])}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f4f6f9;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="680" cellpadding="0" cellspacing="0" style="max-width:680px;width:100%;background-color:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
          <tr>
            <td style="background-color:#0f172a;padding:20px 24px;color:#ffffff;">
              <div style="font-size:12px;letter-spacing:0.06em;text-transform:uppercase;color:#94a3b8;margin-bottom:4px;">Execution Summary &bull; {esc(str(wf_id))}</div>
              <div style="font-size:18px;font-weight:700;color:#ffffff;">{esc(str(topic_title))}</div>
            </td>
          </tr>
          <tr>
            <td style="padding:20px 24px;">
              <p style="margin-top:0;"><strong>Overall Status:</strong> <span style="display:inline-block;padding:4px 10px;border-radius:6px;background:{badge_bg};color:{badge_fg};font-weight:700;font-size:13px;">{esc(overall_status)}</span></p>
              <p style="font-size:13px;color:#475569;"><strong>Command:</strong> {esc(str(state.get('command', '')))} &bull; <strong>Duration:</strong> {esc(str(duration))}s<br/>
              <strong>Source:</strong> {esc(str(source_name))} &mdash; <a href="{esc(str(source_url))}" style="color:#2563eb;text-decoration:none;">{esc(str(source_url))}</a></p>
              <p style="font-size:14px;line-height:1.55;color:#334155;"><strong>Research Summary:</strong> {esc(str(research_summary))}</p>
{li_html_block}
{x_html_block}
              <h3 style="margin-bottom:6px;font-size:15px;">Image &amp; Agent Trace</h3>
              <p style="font-size:13px;color:#475569;"><strong>Image:</strong> {esc(str(img_status))} (<code>{esc(str(img_path))}</code>)</p>
              <table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;font-size:12px;border:1px solid #e2e8f0;">
                <tr style="background:#f8fafc;text-align:left;"><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Agent</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Status</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Duration</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Retries</th><th style="padding:8px;border-bottom:1px solid #e2e8f0;">Error</th></tr>
                {agent_rows_html or '<tr><td colspan="5" style="padding:8px;">No logs recorded</td></tr>'}
              </table>
{tagui_html_block}
{master_html_block}
              <p style="font-size:12px;color:#64748b;margin-top:16px;"><strong>Retries:</strong> {int(retry_count)} | <strong>Fallbacks:</strong> {esc(str(fallbacks))} | <strong>Errors:</strong> {esc(str(errors))}</p>
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

        report_file = settings.reports_dir / f"report_{wf_id}.html"
        report_file.write_text(html_body, encoding="utf-8")

        return {
            "subject": subject,
            "overall_status": overall_status,
            "text_body": text_body,
            "html_body": html_body,
            "report_file": str(report_file),
        }
