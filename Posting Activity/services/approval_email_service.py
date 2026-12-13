from __future__ import annotations

import hashlib
import hmac
import html
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from config.settings import get_settings
from repositories.email_repository import EmailRepository
from services.email_service import EmailService

VALID_ACTIONS = ("post", "reject_retry", "skip_today")


def _signing_secret() -> bytes:
    settings = get_settings()
    secret = (
        settings.APPROVAL_WEBHOOK_SECRET
        or settings.active_gemini_key
        or settings.DATABASE_POOLER_URL
        or "local-dev-approval-secret"
    )
    return hashlib.sha256(secret.encode("utf-8")).digest()


def sign_approval_action(workflow_id: str, action: str, exp_ts: int) -> str:
    if action not in VALID_ACTIONS:
        raise ValueError(f"Unsupported approval action: {action}")
    payload = f"{workflow_id}:{action}:{exp_ts}".encode("utf-8")
    return hmac.new(_signing_secret(), payload, hashlib.sha256).hexdigest()


def verify_approval_token(workflow_id: str, action: str, exp_ts: int, sig: str) -> tuple[bool, str]:
    if action not in VALID_ACTIONS:
        return False, "Invalid action."
    if int(time.time()) > exp_ts:
        return False, "Approval link has expired."
    expected = sign_approval_action(workflow_id, action, exp_ts)
    if not hmac.compare_digest(expected, sig or ""):
        return False, "Invalid or tampered approval signature."
    return True, "OK"


def build_approval_links(workflow_id: str, ttl_seconds: int = 86400) -> dict[str, str]:
    settings = get_settings()
    base = settings.APPROVAL_PUBLIC_BASE_URL.rstrip("/")
    exp_ts = int(time.time()) + ttl_seconds
    links: dict[str, str] = {}
    for action in VALID_ACTIONS:
        sig = sign_approval_action(workflow_id, action, exp_ts)
        qs = urlencode({"wf": workflow_id, "action": action, "exp": exp_ts, "sig": sig})
        links[action] = f"{base}/approve?{qs}"
    return links


class ApprovalEmailService:
    """Sends daily one-click approval emails with POST, REJECT, and TODAY NO POST buttons."""

    def send_approval_request(self, state: dict[str, Any]) -> dict[str, Any]:
        settings = get_settings()
        wf_id = state["workflow_id"]
        topic = state.get("selected_topic") or {}
        title = topic.get("article_title") or topic.get("topic") or "AI Update"
        source_url = topic.get("source_url") or ""
        source_name = topic.get("source_name") or ""
        research_summary = (state.get("research_notes") or {}).get("research_summary") or ""
        li_post = (state.get("linkedin_content") or {}).get("post_content") or "N/A"
        x_post = (state.get("x_content") or {}).get("post_content") or "N/A"
        image_path = state.get("image_path")
        fc_status = state.get("fact_check_status", "N/A")
        qr_status = state.get("quality_review_status", "N/A")

        links = build_approval_links(wf_id)
        today_label = datetime.now(timezone.utc).strftime("%b %d")
        short_title = title[:68].rstrip() + ("..." if len(title) > 68 else "")
        platforms = state.get("selected_platforms") or ["linkedin"]
        show_li = ("linkedin" in platforms) and li_post != "N/A"
        show_x = ("x" in platforms) and x_post != "N/A"

        if show_li and show_x:
            subject = f"LinkedIn & X Drafts Ready ({today_label}): {short_title}"
        elif show_x and not show_li:
            subject = f"X Draft Ready ({today_label}): {short_title}"
        else:
            subject = f"LinkedIn Draft Ready ({today_label}): {short_title}"

        template_style = (state.get("linkedin_content") or {}).get("template_style") or "editorial"
        li_line_count = len([ln for ln in li_post.splitlines() if ln.strip()])

        draft_text_lines: list[str] = []
        if show_li or not show_x:
            draft_text_lines.extend(
                [
                    "LinkedIn Post Draft:",
                    "-" * 40,
                    li_post,
                    "-" * 40,
                    "",
                ]
            )
        if show_x:
            draft_text_lines.extend(
                [
                    "X (Twitter) Draft:",
                    "-" * 40,
                    x_post,
                    "-" * 40,
                    "",
                ]
            )

        text_body = "\n".join(
            [
                f"Daily AI Digest Ready for Review ({today_label})",
                "",
                f"Topic: {title}",
                f"Source: {source_name} ({source_url})",
                f"Verification: Fact-Check {fc_status} | Quality {qr_status} | Style {template_style}",
                "",
                "Research Summary:",
                research_summary or "Verified summary attached in draft.",
                "",
                *draft_text_lines,
                "Choose an action (links valid for 24 hours):",
                f"- POST now: {links['post']}",
                f"- REJECT (try another queued topic): {links['reject_retry']}",
                f"- TODAY NO POST (skip publishing today): {links['skip_today']}",
                "",
                f"Workflow reference: {wf_id} | Draft paragraphs: {li_line_count}",
            ]
        )

        esc = html.escape
        preheader = esc(f"Review today's AI draft on {short_title} and choose POST, REJECT, or TODAY NO POST.")
        li_section_html = ""
        if show_li or not show_x:
            li_section_html = f"""
          <tr>
            <td style="padding:18px 24px 0 24px;">
              <div style="font-size:12px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;color:#64748b;margin-bottom:8px;">LinkedIn Post Draft</div>
              <div style="background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:16px;font-size:14px;line-height:1.6;color:#0f172a;white-space:pre-wrap;">{esc(li_post)}</div>
            </td>
          </tr>"""
        x_section_html = ""
        if show_x:
            x_section_html = f"""
          <tr>
            <td style="padding:18px 24px 0 24px;">
              <div style="font-size:12px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;color:#64748b;margin-bottom:8px;">X Draft</div>
              <div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px;font-size:14px;line-height:1.55;color:#1e293b;white-space:pre-wrap;">{esc(x_post)}</div>
            </td>
          </tr>"""

        html_body = f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1.0"></head>
<body style="margin:0;padding:0;background-color:#f4f6f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
  <div style="display:none;max-height:0;overflow:hidden;mso-hide:all;font-size:1px;line-height:1px;color:#f4f6f9;">{preheader}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background-color:#f4f6f9;padding:24px 12px;">
    <tr>
      <td align="center">
        <table role="presentation" width="640" cellpadding="0" cellspacing="0" style="max-width:640px;width:100%;background-color:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
          <tr>
            <td style="background-color:#0f172a;padding:20px 24px;color:#ffffff;">
              <div style="font-size:12px;letter-spacing:0.06em;text-transform:uppercase;color:#94a3b8;margin-bottom:4px;">Daily AI Digest &bull; {esc(today_label)}</div>
              <div style="font-size:19px;font-weight:700;line-height:1.3;color:#ffffff;">{esc(title)}</div>
            </td>
          </tr>
          <tr>
            <td style="padding:16px 24px 0 24px;font-size:13px;color:#475569;">
              <strong>Source:</strong> {esc(source_name)} &mdash; <a href="{esc(source_url)}" style="color:#2563eb;text-decoration:none;">Read original article</a><br>
              <strong>Checks:</strong> Fact-Check {esc(fc_status)} &bull; Quality {esc(qr_status)} &bull; Template <code>{esc(template_style)}</code>
            </td>
          </tr>
          <tr>
            <td style="padding:18px 24px 0 24px;">
              <div style="background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:16px;">
                <div style="font-size:13px;font-weight:600;color:#334155;margin-bottom:12px;">Select an action for today&apos;s post:</div>
                <table role="presentation" cellpadding="0" cellspacing="0">
                  <tr>
                    <td style="padding-right:10px;padding-bottom:8px;">
                      <a href="{esc(links['post'])}" role="button" style="display:inline-block;background-color:#15803d;color:#ffffff;text-decoration:none;padding:11px 20px;border-radius:8px;font-size:14px;font-weight:700;">POST</a>
                    </td>
                    <td style="padding-right:10px;padding-bottom:8px;">
                      <a href="{esc(links['reject_retry'])}" role="button" style="display:inline-block;background-color:#b45309;color:#ffffff;text-decoration:none;padding:11px 18px;border-radius:8px;font-size:14px;font-weight:700;">REJECT (Retry Another)</a>
                    </td>
                    <td style="padding-bottom:8px;">
                      <a href="{esc(links['skip_today'])}" role="button" style="display:inline-block;background-color:#475569;color:#ffffff;text-decoration:none;padding:11px 18px;border-radius:8px;font-size:14px;font-weight:700;">TODAY NO POST</a>
                    </td>
                  </tr>
                </table>
              </div>
            </td>
          </tr>
          <tr>
            <td style="padding:18px 24px 0 24px;">
              <div style="font-size:12px;font-weight:700;letter-spacing:0.04em;text-transform:uppercase;color:#64748b;margin-bottom:6px;">Research Brief</div>
              <div style="font-size:14px;line-height:1.55;color:#334155;">{esc(research_summary)}</div>
            </td>
          </tr>{li_section_html}{x_section_html}
          <tr>
            <td style="padding:20px 24px 24px 24px;font-size:12px;line-height:1.5;color:#64748b;border-top:1px solid #f1f5f9;">
              Workflow ID: <code>{esc(wf_id)}</code> &bull; Attached visual: <code>{esc(str(image_path or 'None'))}</code><br>
              Sent by your AWS daily scheduler ({esc(settings.DAILY_WINDOW_START)}-{esc(settings.DAILY_WINDOW_END)} IST) to {esc(settings.active_smtp_to)}. Approval links expire in 24 hours.
            </td>
          </tr>
        </table>
      </td>
    </tr>
  </table>
</body>
</html>"""

        res = EmailService().send_report(
            subject=subject,
            text_body=text_body,
            html_body=html_body,
            image_path=image_path,
        )
        status = "APPROVAL_SENT" if res["delivery_status"] == "SENT" else res["delivery_status"]
        EmailRepository().save_email_report(
            workflow_id=wf_id,
            recipient=res["recipient"],
            subject=subject,
            report_body_text=text_body,
            report_body_html=html_body,
            delivery_status=status,
            attempt_count=res["attempt_count"],
            error_message=res.get("error_message"),
        )
        return {**res, "delivery_status": status, "links": links}
