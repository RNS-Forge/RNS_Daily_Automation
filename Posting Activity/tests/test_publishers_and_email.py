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
    assert "[X RESULT]" in built["text_body"]

    li_only_report = report_svc.build_report(
        {
            **state,
            "workflow_id": "wf-li-only-1",
            "command": "linkedin",
            "selected_platforms": ["linkedin"],
            "x_content": {},
            "x_publication_status": "NOT_STARTED",
        },
        [],
    )
    assert "[X RESULT]" not in li_only_report["text_body"]
    assert "X Result (NOT_STARTED)" not in li_only_report["html_body"]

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


def test_x_tagui_publisher_script_generation_and_status(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from PIL import Image
    from config.settings import reset_settings_cache
    from publishers.x_tagui_publisher import build_x_tag_script

    img = tmp_path / "card.png"
    Image.new("RGB", (600, 400), color=(15, 60, 120)).save(img)

    script = build_x_tag_script(
        text="Line one\nLine two #AI",
        image_path=str(img),
        wait_load_seconds=10,
        wait_upload_seconds=20,
    )
    assert "https://x.com/home" in script
    assert "click //main//textarea[@aria-multiline='true']" in script
    assert "TEXTBOX_CLICKED" in script
    assert "type //main//textarea[@aria-multiline='true'] as Line one[enter]Line two #AI" in script
    assert "upload main div[data-truncated-item] input[type=file] as " in script
    assert "wait 20" in script
    assert "IMAGE_ATTACHED" in script

    monkeypatch.setenv("X_API_KEY", "")
    monkeypatch.setenv("X_USE_TAGUI", "true")
    monkeypatch.setattr("config.settings.PROJECT_ROOT", tmp_path)
    reset_settings_cache()

    x_repo = MagicMock()
    x_repo.get_publication.return_value = None
    x_repo.has_published_fingerprint.return_value = False
    x_pub = XPublisher(pub_repo=x_repo)

    with (
        patch("publishers.x_tagui_publisher.shutil.which", return_value="C:\\tagui\\src\\tagui.cmd"),
        patch(
            "publishers.x_tagui_publisher.subprocess.run",
            return_value=SimpleNamespace(returncode=0, stdout="Post published successfully\n", stderr=""),
        ),
    ):
        res_ok = x_pub.publish("wf-tagui-1", "cid-1", "Line one\nLine two #AI", image_path=str(img), test_mode=False)
    assert res_ok["publication_status"] == "PUBLISHED"
    assert res_ok["external_post_id"] == "tagui-wf-tagui"

    with patch("publishers.x_tagui_publisher.shutil.which", return_value=None):
        res_missing = x_pub.publish("wf-tagui-2", "cid-2", "Another post #AI", test_mode=False)
    assert res_missing["publication_status"] == "MANUAL_PENDING"

    reset_settings_cache()


def test_sync_x_tagui_publishes_approved_pending_ec2_x_drafts(tmp_path, monkeypatch):
    import main as cli_main
    from config.settings import reset_settings_cache

    monkeypatch.setattr("config.settings.PROJECT_ROOT", tmp_path)
    reset_settings_cache()

    fake_pub_repo = MagicMock()
    fake_pub_repo.get_pending_x_publications.return_value = [
        {
            "workflow_id": "wf-ec2-x-1",
            "content_id": "cid-x-1",
            "post_content": "Approved EC2 tweet #AI",
            "image_path": "/app/downloads/missing_on_windows.png",
            "image_metadata": {"source_image_url": ""},
            "approval_status": "APPROVE_BOTH",
        }
    ]
    fake_wf_repo = MagicMock()
    fake_wf_repo.get_workflow.return_value = {
        "workflow_id": "wf-ec2-x-1",
        "workflow_status": "PARTIAL_SUCCESS",
        "overall_result": "PARTIAL_SUCCESS",
        "state_snapshot": {"linkedin_publication_status": "PUBLISHED"},
    }
    fake_x_pub = MagicMock()
    fake_x_pub.publish.return_value = {"publication_status": "PUBLISHED", "external_post_id": "tagui-wf-ec2-x"}

    with (
        patch("repositories.publication_repository.PublicationRepository", return_value=fake_pub_repo),
        patch("main.WorkflowRepository", return_value=fake_wf_repo),
        patch("main.XPublisher", return_value=fake_x_pub),
    ):
        rc = cli_main.cmd_sync_x_tagui(test_mode=False)

    assert rc == 0
    fake_x_pub.publish.assert_called_once()
    fake_wf_repo.update_workflow.assert_called_once()
    assert fake_wf_repo.update_workflow.call_args.kwargs["workflow_status"] == "COMPLETED"
    assert fake_wf_repo.update_workflow.call_args.kwargs["overall_result"] == "SUCCESS"
    reset_settings_cache()
