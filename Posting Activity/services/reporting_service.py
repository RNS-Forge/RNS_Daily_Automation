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
