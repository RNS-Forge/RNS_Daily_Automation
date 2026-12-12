from __future__ import annotations

import smtplib
from unittest.mock import MagicMock, patch

from publishers.linkedin_publisher import LinkedInPublisher
from publishers.x_publisher import XPublisher
from services.email_service import EmailService
from services.reporting_service import ReportingService


def test_linkedin_and_x_mock_publishing_and_duplicate_guard():
    li_repo = MagicMock()
    li_repo.get_publication.return_value = None
    li_repo.has_published_fingerprint.return_value = False

    li_pub = LinkedInPublisher(pub_repo=li_repo)
    res_li = li_pub.publish("wf-1", None, "Hello LinkedIn AI community", test_mode=True)
    assert res_li["publication_status"] == "MOCK_PUBLISHED"
    assert res_li["publication_url"].startswith("https://www.linkedin.com/")

    # Simulate duplicate fingerprint already published
    li_repo.has_published_fingerprint.return_value = True
    dup_li = li_pub.publish("wf-2", None, "Hello LinkedIn AI community", test_mode=True)
    assert dup_li["publication_status"] == "DUPLICATE_BLOCKED"

    # X publisher 280 char limit enforcement
    x_repo = MagicMock()
    x_repo.get_publication.return_value = None
    x_repo.has_published_fingerprint.return_value = False
    x_pub = XPublisher(pub_repo=x_repo)
    too_long = x_pub.publish("wf-1", None, "A" * 285, test_mode=True)
    assert too_long["publication_status"] == "FAILED"

    manual_li = li_pub.confirm_manual_publish("wf-3", None, "Manual post text", "https://www.linkedin.com/feed/update/123/")
    assert manual_li["publication_status"] == "PUBLISHED"
    assert manual_li["external_post_id"] == "manual-chrome"

    manual_x = x_pub.confirm_manual_publish("wf-3", None, "Manual X post #AI", "https://x.com/i/web/status/456")
    assert manual_x["publication_status"] == "PUBLISHED"
    assert manual_x["external_post_id"] == "manual-chrome"


def test_smtp_email_reporting_and_failure_recovery(tmp_path):
    report_svc = ReportingService()
    state = {
        "workflow_id": "wf-email-1",
        "command": "start",
        "overall_result": "SUCCESS",
        "selected_topic": {"article_title": "AI Test", "source_url": "https://example.com", "source_name": "Example"},
        "research_notes": {"research_summary": "Summary"},
        "linkedin_content": {"post_content": "LI text"},
        "x_content": {"post_content": "X text"},
        "linkedin_publication_status": "MOCK_PUBLISHED",
        "x_publication_status": "MOCK_PUBLISHED",
        "publication_urls": {"linkedin": "https://li/1", "x": "https://x/1"},
        "image_status": "GENERATED",
        "image_path": str(tmp_path / "missing.png"),
        "retry_count": 1,
        "agent_errors": [],
        "fallback_history": ["test_fallback"],
    }
    built = report_svc.build_report(state, [{"agent_name": "TrendDiscoveryAgent", "execution_status": "COMPLETED", "execution_duration": 1.2, "retry_count": 0}])
    assert built["subject"] == "AI Content Automation - Execution Report - wf-email-1"
    assert "SUCCESS" in built["text_body"]

    email_svc = EmailService()
    email_svc.settings.SMTP_HOST = "smtp.example.com"
    email_svc.settings.SMTP_USERNAME = "user@example.com"
    email_svc.settings.SMTP_PASSWORD = "secret"
    email_svc.settings.SMTP_FROM = "user@example.com"
    email_svc.settings.SMTP_TO = "dest@example.com"

    with patch("smtplib.SMTP") as mock_smtp:
        # Attempt 1 fails transiently, Attempt 2 succeeds
        instance = MagicMock()
        mock_smtp.return_value.__enter__.return_value = instance
        instance.send_message.side_effect = [smtplib.SMTPException("Temporary timeout"), None]
        res = email_svc.send_report(
            subject=built["subject"],
            text_body=built["text_body"],
            html_body=built["html_body"],
            max_attempts=2,
        )
        assert res["delivery_status"] == "SENT"
        assert res["attempt_count"] == 2
