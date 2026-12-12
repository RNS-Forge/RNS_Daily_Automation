from __future__ import annotations

import smtplib
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient
from PIL import Image

import approval_server
from agents.image_search_pipeline import ImageMatcher, ImageSearchManager
from agents.quality_agent import QualityReviewAgent
from agents.trend_agent import TrendDiscoveryAgent
from config.settings import get_settings, reset_settings_cache
from services.approval_email_service import (
    ApprovalEmailService,
    build_approval_links,
    sign_approval_action,
    verify_approval_token,
)


def test_hmac_approval_tokens_and_links(monkeypatch):
    monkeypatch.setenv("APPROVAL_WEBHOOK_SECRET", "unit-test-secret-key")
    monkeypatch.setenv("APPROVAL_PUBLIC_BASE_URL", "https://bot.example.com")
    reset_settings_cache()

    links = build_approval_links("wf-hmac-1", ttl_seconds=3600)
    assert set(links.keys()) == {"post", "reject_retry", "skip_today"}

    for expected_action, url in links.items():
        parsed = urlparse(url)
        assert parsed.scheme == "https"
        assert parsed.netloc == "bot.example.com"
        assert parsed.path == "/approve"
        qs = parse_qs(parsed.query)
        ok, reason = verify_approval_token(
            qs["wf"][0],
            qs["action"][0],
            int(qs["exp"][0]),
            qs["sig"][0],
        )
        assert ok is True
        assert reason == "OK"
        assert qs["action"][0] == expected_action

    # Tampered action or signature fails
    qs_post = parse_qs(urlparse(links["post"]).query)
    ok_tamper, _ = verify_approval_token("wf-hmac-1", "skip_today", int(qs_post["exp"][0]), qs_post["sig"][0])
    assert ok_tamper is False

    # Expired token fails
    past_exp = int(time.time()) - 10
    expired_sig = sign_approval_action("wf-hmac-1", "post", past_exp)
    ok_exp, msg_exp = verify_approval_token("wf-hmac-1", "post", past_exp, expired_sig)
    assert ok_exp is False
    assert "expired" in msg_exp.lower()

    reset_settings_cache()


def test_approval_email_service_contains_three_buttons_and_persists(monkeypatch):
    monkeypatch.setenv("APPROVAL_WEBHOOK_SECRET", "unit-test-secret-key")
    monkeypatch.setenv("APPROVAL_PUBLIC_BASE_URL", "http://ec2.example.com:8080")
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_USERNAME", "sender@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "smtp-pass")
    monkeypatch.setenv("SMTP_FROM", "sender@example.com")
    monkeypatch.setenv("SMTP_TO", "owner@example.com")
    reset_settings_cache()

    captured_messages = []

    class _FakeSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, user, pwd):
            pass

        def send_message(self, msg):
            captured_messages.append(msg)

    mock_repo = MagicMock()
    with patch("smtplib.SMTP", _FakeSMTP), patch("services.approval_email_service.EmailRepository", return_value=mock_repo):
        out = ApprovalEmailService().send_approval_request(
            {
                "workflow_id": "wf-email-btn-1",
                "selected_topic": {
                    "article_title": "Open-Weight AI Release",
                    "source_url": "https://example.com/ai-release",
                    "source_name": "Example News",
                },
                "research_notes": {"research_summary": "Verified summary details."},
                "linkedin_content": {"post_content": "LinkedIn draft body.\nSource: https://example.com/ai-release"},
                "x_content": {"post_content": "X short draft #AI"},
                "fact_check_status": "VERIFIED",
                "quality_review_status": "APPROVED",
            }
        )

    assert out["delivery_status"] == "APPROVAL_SENT"
    assert len(captured_messages) == 1
    body_text = captured_messages[0].get_body(preferencelist=("plain",)).get_content()
    body_html = captured_messages[0].get_body(preferencelist=("html",)).get_content()
    assert "action=post" in body_text
    assert "action=reject_retry" in body_text
    assert "action=skip_today" in body_text
    assert ">POST<" in body_html
    assert ">REJECT (Retry Another)<" in body_html
    assert ">TODAY NO POST<" in body_html
    mock_repo.save_email_report.assert_called_once()
    assert mock_repo.save_email_report.call_args.kwargs["delivery_status"] == "APPROVAL_SENT"

    reset_settings_cache()


def test_approval_server_routes_post_reject_skip_and_duplicate_guard(monkeypatch):
    monkeypatch.setenv("APPROVAL_WEBHOOK_SECRET", "unit-test-secret-key")
    monkeypatch.setenv("APPROVAL_PUBLIC_BASE_URL", "http://testserver")
    monkeypatch.setenv("DAILY_SCHEDULE_ENABLED", "false")
    reset_settings_cache()

    fake_db = MagicMock()
    fake_db.health_check.return_value = {"ok": True}

    fake_wf_repo = MagicMock()
    fake_wf_repo.get_workflow.return_value = {
        "workflow_id": "wf-srv-1",
        "command": "linkedin",
        "workflow_status": "AWAITING_APPROVAL",
    }

    links = build_approval_links("wf-srv-1", ttl_seconds=3600)

    def _to_path(url: str) -> str:
        p = urlparse(url)
        return f"{p.path}?{p.query}"

    with (
        patch.object(approval_server, "get_db_service", return_value=fake_db),
        patch.object(approval_server, "WorkflowRepository", return_value=fake_wf_repo),
        patch.object(
            approval_server,
            "resume_workflow",
            return_value={
                "result": {
                    "overall_result": "SUCCESS",
                    "linkedin_publication_status": "PUBLISHED",
                    "x_publication_status": "NOT_REQUESTED",
                    "publication_urls": {"linkedin": "https://www.linkedin.com/feed/update/urn:li:share:1/"},
                }
            },
        ) as mock_resume,
        patch.object(approval_server, "_run_reject_retry_background") as mock_retry_bg,
        TestClient(approval_server.app) as client,
    ):
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.json()["db_ok"] is True

        # 1. Invalid signature -> 403
        bad = client.get("/approve?wf=wf-srv-1&action=post&exp=9999999999&sig=deadbeef")
        assert bad.status_code == 403

        # 2. POST button -> resumes with APPROVE_LINKEDIN_ONLY when command == 'linkedin'
        r_post = client.get(_to_path(links["post"]))
        assert r_post.status_code == 200
        assert "Post Approved" in r_post.text
        mock_resume.assert_called_once_with(
            workflow_id="wf-srv-1",
            resume_payload={"approval_status": "APPROVE_LINKEDIN_ONLY", "notes": "Approved via email POST button"},
        )

        # 3. REJECT button -> schedules zero-scrape retry background task
        r_reject = client.get(_to_path(links["reject_retry"]))
        assert r_reject.status_code == 200
        assert "Retrying With Another Topic" in r_reject.text
        mock_retry_bg.assert_called_once_with("wf-srv-1")

        # 4. TODAY NO POST button -> resumes with CANCELLED and marks CANCELLED_TODAY
        mock_resume.reset_mock()
        r_skip = client.get(_to_path(links["skip_today"]))
        assert r_skip.status_code == 200
        assert "Cancelled for Today" in r_skip.text
        mock_resume.assert_called_once_with(
            workflow_id="wf-srv-1",
            resume_payload={"approval_status": "CANCELLED", "notes": "Today No Post clicked via email"},
        )
        fake_wf_repo.update_workflow.assert_called_with(
            "wf-srv-1", workflow_status="CANCELLED_TODAY", approval_status="CANCELLED"
        )

        # 5. Duplicate click when workflow already finished
        fake_wf_repo.get_workflow.return_value = {
            "workflow_id": "wf-srv-1",
            "command": "linkedin",
            "workflow_status": "COMPLETED",
        }
        r_dup = client.get(_to_path(links["post"]))
        assert r_dup.status_code == 200
        assert "Duplicate actions are blocked" in r_dup.text

    reset_settings_cache()


def test_minimal_api_mode_skips_unnecessary_llm_and_scrape_calls(tmp_path, monkeypatch):
    monkeypatch.setenv("MINIMAL_API_CALLS", "true")
    reset_settings_cache()
    assert get_settings().MINIMAL_API_CALLS is True

    # 1. QualityReviewAgent approves without calling GeminiService when deterministic checks pass
    with patch("agents.quality_agent.GeminiService") as mock_gem_cls:
        qr = QualityReviewAgent().run(
            selected_topic={"article_title": "Test", "source_url": "https://example.com/post"},
            selected_platforms=["linkedin"],
            fact_check_status="VERIFIED",
            verified_claims=["Claim A"],
            linkedin_content={
                "post_content": "This is a solid technical post about AI systems.\n\nSource: https://example.com/post\n#AI"
                + (" insight" * 10)
            },
            x_content={},
            image_path=None,
            image_status="SKIPPED",
            test_mode=False,
        )
        assert qr["quality_review_status"] == "APPROVED"
        mock_gem_cls.assert_not_called()

    # 2. ImageSearchManager.build_search_plan skips GeminiService in minimal-API mode
    with patch("agents.image_search_pipeline.GeminiService") as mock_img_gem:
        plan = ImageSearchManager().build_search_plan(
            headline="OpenAI Releases Faster Model Architecture",
            summary="Technical release notes.",
            test_mode=False,
        )
        assert len(plan.queries) >= 2
        mock_img_gem.assert_not_called()

    # 3. ImageMatcher batches up to 2 candidates into 1 single Gemini Vision call
    img1 = tmp_path / "c1.png"
    img2 = tmp_path / "c2.png"
    Image.new("RGB", (800, 500), color=(20, 40, 80)).save(img1)
    Image.new("RGB", (800, 500), color=(40, 80, 120)).save(img2)

    mock_structured_llm = MagicMock()
    mock_structured_llm.invoke.return_value = SimpleNamespace(
        best_index=1, is_suitable=True, relevance_score=91, reason="Second image matches best."
    )
    mock_chat_model = MagicMock()
    mock_chat_model.with_structured_output.return_value = mock_structured_llm
    mock_gem = MagicMock()
    mock_gem.build_chat_model.return_value = mock_chat_model
    with patch("agents.image_search_pipeline.GeminiService", return_value=mock_gem):
        chosen = ImageMatcher().select_best_match(
            checked_candidates=[
                {"url": "https://example.com/1.png", "alt": "c1", "temp_path": img1, "width": 800, "height": 500},
                {"url": "https://example.com/2.png", "alt": "c2", "temp_path": img2, "width": 800, "height": 500},
            ],
            headline="OpenAI Model Architecture",
            summary="Technical release notes.",
            ideal_visual="clean dark neural compute server",
            test_mode=False,
        )
    assert mock_structured_llm.invoke.call_count == 1
    assert chosen["url"] == "https://example.com/2.png"
    assert chosen["match_score"] == 91

    # 4. TrendDiscoveryAgent.discover(..., skip_scrape_if_queued=True) reuses DB queue with 0 Chrome scrapes
    mock_topic_repo = MagicMock()
    mock_topic_repo.get_unselected_topics.return_value = [
        {
            "id": "topic-uuid-2",
            "topic": "Queued Topic 2",
            "article_title": "Queued Topic 2",
            "source_url": "https://example.com/queued-2",
            "source_name": "Example",
            "published_at": None,
            "topic_score": 88.0,
            "content_fingerprint": "fp-queued-2",
            "raw_snippet": "Snippet",
        }
    ]
    with patch("agents.trend_agent.ChromeBrowserTool") as mock_chrome:
        td_out = TrendDiscoveryAgent(topic_repo=mock_topic_repo).discover(
            workflow_id="wf-retry-1",
            skip_scrape_if_queued=True,
        )
        assert td_out["fallbacks"] == ["reused_queued_topics_zero_scrape"]
        assert td_out["discovered_topics"][0]["source_url"] == "https://example.com/queued-2"
        mock_chrome.assert_not_called()

    reset_settings_cache()


def test_groq_backup_fallback_and_smtp_env_aliases(monkeypatch):
    from pydantic import BaseModel
    from services.gemini_service import GeminiService

    class _DemoOut(BaseModel):
        headline: str
        score: int

    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_USERNAME", "")
    monkeypatch.setenv("SMTP_USER", "alias@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "")
    monkeypatch.setenv("SMTP_PASS", "app-pass-secret-123")
    monkeypatch.setenv("SMTP_FROM", "alias@example.com")
    monkeypatch.setenv("SMTP_TO", "")
    monkeypatch.setenv("GEMINI_API_KEY", "fake-gemini-key")
    monkeypatch.setenv("GROQ_API_KEY", "gsk_test_secret_value_123456")
    monkeypatch.setenv("GROQ_MODEL", "llama-3.3-70b-versatile")
    reset_settings_cache()

    s = get_settings()
    assert s.active_smtp_username == "alias@example.com"
    assert s.active_smtp_password == "app-pass-secret-123"
    assert s.active_smtp_to == "alias@example.com"
    assert s.active_groq_key == "gsk_test_secret_value_123456"
    assert "gsk_test_secret_value_123456" not in s.redact_secrets("err gsk_test_secret_value_123456")
    assert "app-pass-secret-123" not in s.redact_secrets("err app-pass-secret-123")

    svc = GeminiService()
    mock_chain = MagicMock()
    mock_chain.invoke.side_effect = RuntimeError("400 API_KEY_INVALID")

    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.json.return_value = {
        "choices": [{"message": {"content": '{"headline": "Groq Fallback OK", "score": 95}'}}]
    }

    with (
        patch.object(svc, "build_chat_model", return_value=MagicMock()),
        patch("services.gemini_service.ChatPromptTemplate") as mock_prompt_cls,
        patch("services.gemini_service.httpx.post", return_value=fake_resp) as mock_post,
    ):
        mock_prompt = MagicMock()
        mock_prompt.__or__.return_value = mock_chain
        mock_prompt.format_messages.return_value = [
            SimpleNamespace(content="system text"),
            SimpleNamespace(content="user text"),
        ]
        mock_prompt_cls.from_messages.return_value = mock_prompt

        res = svc.invoke_structured(
            system_prompt="sys",
            user_prompt="usr {topic}",
            schema=_DemoOut,
            variables={"topic": "AI"},
        )

    assert res.headline == "Groq Fallback OK"
    assert res.score == 95
    assert svc.last_provider == "groq:llama-3.3-70b-versatile"
    assert svc.last_fallback_reason == "GEMINI_API_ERROR"
    mock_post.assert_called_once()
    assert mock_post.call_args.args[0].endswith("/chat/completions")

    reset_settings_cache()


def test_email_rfc_headers_and_varied_linkedin_templates(tmp_path, monkeypatch):
    from agents.linkedin_agent import LINKEDIN_TEMPLATES, LinkedInContentAgent

    monkeypatch.setenv("SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setenv("SMTP_USERNAME", "sender@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-pass")
    monkeypatch.setenv("SMTP_FROM", "sender@example.com")
    monkeypatch.setenv("SMTP_TO", "dest@example.com")
    monkeypatch.setattr("config.settings.PROJECT_ROOT", tmp_path)
    reset_settings_cache()

    sent_msgs = []

    class _CaptureSMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def ehlo(self):
            pass

        def starttls(self):
            pass

        def login(self, u, p):
            pass

        def send_message(self, msg):
            sent_msgs.append(msg)

    mock_email_repo = MagicMock()
    with patch("smtplib.SMTP", _CaptureSMTP), patch("services.approval_email_service.EmailRepository", return_value=mock_email_repo):
        ApprovalEmailService().send_approval_request(
            {
                "workflow_id": "wf-hdr-1",
                "selected_topic": {
                    "article_title": "Open-Weight Reasoning Benchmarks",
                    "source_url": "https://example.com/bench",
                    "source_name": "Example Lab",
                },
                "research_notes": {"research_summary": "Verified benchmark details."},
                "linkedin_content": {"post_content": "Draft\nSource: https://example.com/bench", "template_style": "builder_playbook"},
                "x_content": {"post_content": "Short #AI"},
                "fact_check_status": "VERIFIED",
                "quality_review_status": "APPROVED",
            }
        )

    assert len(sent_msgs) == 1
    msg = sent_msgs[0]
    assert msg["Date"]
    assert msg["Message-ID"]
    assert msg["Reply-To"] == "sender@example.com"
    assert "Sanjay AI Digest" in msg["From"]
    assert msg["Subject"].startswith("LinkedIn Draft Ready (")

    # Verify distinct LinkedIn formatting across professional templates
    mock_content_repo = MagicMock()
    mock_content_repo.upsert_generated_content.return_value = {"id": "content-1"}
    li_agent = LinkedInContentAgent(content_repo=mock_content_repo)

    outputs = {}
    for tmpl_id in ("executive_briefing", "engineer_deep_dive", "builder_playbook", "signal_and_impact"):
        out = li_agent.run(
            workflow_id=f"wf-{tmpl_id}",
            selected_topic={"id": "t1", "article_title": "AI Release", "source_url": "https://example.com/ai", "source_name": "Lab"},
            research_notes={"research_summary": "Summary of the release."},
            verified_claims=["Verified claim"],
            template_override=tmpl_id,
            test_mode=True,
        )["linkedin_content"]
        outputs[tmpl_id] = out["post_content"]
        assert out["template_style"] == tmpl_id

    assert "Key Takeaways:\n-" in outputs["executive_briefing"]
    assert "What changed:\n" in outputs["engineer_deep_dive"]
    assert "What AI teams should watch:\n1." in outputs["builder_playbook"]
    assert "Bottom line:" in outputs["signal_and_impact"]
    assert len(LINKEDIN_TEMPLATES) == 6

    reset_settings_cache()


def test_random_daily_scheduler_window_and_peak_distribution(monkeypatch):
    import random
    from datetime import date, datetime

    monkeypatch.setenv("DAILY_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("DAILY_RANDOM_WINDOW_ENABLED", "true")
    monkeypatch.setenv("DAILY_WINDOW_START", "07:00")
    monkeypatch.setenv("DAILY_WINDOW_END", "19:00")
    monkeypatch.setenv("DAILY_PEAK_START", "08:00")
    monkeypatch.setenv("DAILY_PEAK_END", "11:00")
    monkeypatch.setenv("DAILY_PEAK_WEIGHT", "0.75")
    monkeypatch.setenv("DAILY_TIMEZONE", "Asia/Kolkata")
    s = reset_settings_cache()

    rng = random.Random(42)
    peak_hits = 0
    off_peak_hits = 0
    for i in range(1000):
        dt = approval_server.pick_daily_run_time(date(2026, 12, 13), settings=s, rng=rng)
        assert str(dt.tzinfo) == "Asia/Kolkata"
        mins = dt.hour * 60 + dt.minute
        assert 420 <= mins < 1140
        if 480 <= mins < 660:
            peak_hits += 1
        else:
            off_peak_hits += 1

    ratio = peak_hits / 1000.0
    assert 0.70 <= ratio <= 0.80
    assert peak_hits + off_peak_hits == 1000

    fake_db = MagicMock()
    fake_db.health_check.return_value = {"ok": True}
    with patch.object(approval_server, "get_db_service", return_value=fake_db), TestClient(approval_server.app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["daily_schedule_mode"] == "random_window"
        assert "07:00-19:00" in body["daily_run_time"]
        assert "75% 08:00-11:00" in body["daily_run_time"]
        next_dt = datetime.fromisoformat(body["next_run"])
        assert 7 <= next_dt.hour < 19

    reset_settings_cache()
