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

    # Verify distinct LinkedIn formatting & link placements across 8 templates
    mock_content_repo = MagicMock()
    mock_content_repo.upsert_generated_content.return_value = {"id": "content-1"}
    mock_brain = MagicMock()
    mock_brain.pick_fresh_linkedin_template.side_effect = lambda workflow_id, available_templates, template_override=None: next(
        t for t in available_templates if t["id"] == template_override
    )
    li_agent = LinkedInContentAgent(content_repo=mock_content_repo, brain_manager=mock_brain)

    outputs = {}
    for tmpl_id in ("two_para_link", "one_para_question_link", "link_mid_analysis", "numbered_playbook", "signal_briefing"):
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

    assert "Full report (Lab): https://example.com/ai" in outputs["two_para_link"]
    assert "Announcement (Lab): https://example.com/ai\n\nWhy it matters:" in outputs["link_mid_analysis"]
    assert "What AI teams should watch:\n1." in outputs["numbered_playbook"]
    assert "Signal:" in outputs["signal_briefing"] and "Bottom line:" in outputs["signal_briefing"]
    assert len(LINKEDIN_TEMPLATES) == 8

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


def test_strict_morning_8_to_11_daily_scheduler_window(monkeypatch):
    import random
    from datetime import date, datetime

    monkeypatch.setenv("DAILY_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("DAILY_RANDOM_WINDOW_ENABLED", "true")
    monkeypatch.setenv("DAILY_WINDOW_START", "08:00")
    monkeypatch.setenv("DAILY_WINDOW_END", "11:00")
    monkeypatch.setenv("DAILY_PEAK_START", "08:00")
    monkeypatch.setenv("DAILY_PEAK_END", "11:00")
    monkeypatch.setenv("DAILY_PEAK_WEIGHT", "1.0")
    monkeypatch.setenv("DAILY_TIMEZONE", "Asia/Kolkata")
    s = reset_settings_cache()

    rng = random.Random(123)
    for _ in range(200):
        dt = approval_server.pick_daily_run_time(date(2026, 12, 14), settings=s, rng=rng)
        assert str(dt.tzinfo) == "Asia/Kolkata"
        assert 8 <= dt.hour < 11

    fake_db = MagicMock()
    fake_db.health_check.return_value = {"ok": True}
    with patch.object(approval_server, "get_db_service", return_value=fake_db), TestClient(approval_server.app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["daily_schedule_mode"] == "random_window"
        assert body["daily_run_time"] == "random 08:00-11:00 (Asia/Kolkata)"
        next_dt = datetime.fromisoformat(body["next_run"])
        assert 8 <= next_dt.hour < 11

    reset_settings_cache()


def test_two_daily_posts_morning_and_evening_ist_windows(monkeypatch):
    import random
    from datetime import date, datetime

    monkeypatch.setenv("DAILY_SCHEDULE_ENABLED", "true")
    monkeypatch.setenv("DAILY_RANDOM_WINDOW_ENABLED", "true")
    monkeypatch.setenv("DAILY_WINDOW_START", "08:00")
    monkeypatch.setenv("DAILY_WINDOW_END", "11:00")
    monkeypatch.setenv("DAILY_PEAK_START", "08:00")
    monkeypatch.setenv("DAILY_PEAK_END", "11:00")
    monkeypatch.setenv("DAILY_PEAK_WEIGHT", "1.0")
    monkeypatch.setenv("DAILY_SECOND_SLOT_ENABLED", "true")
    monkeypatch.setenv("DAILY_EVENING_WINDOW_START", "16:00")
    monkeypatch.setenv("DAILY_EVENING_WINDOW_END", "19:00")
    monkeypatch.setenv("DAILY_TIMEZONE", "Asia/Kolkata")
    s = reset_settings_cache()

    rng = random.Random(456)
    for _ in range(200):
        ev_dt = approval_server.pick_daily_run_time(
            date(2026, 12, 15),
            settings=s,
            rng=rng,
            window_start=s.DAILY_EVENING_WINDOW_START,
            window_end=s.DAILY_EVENING_WINDOW_END,
        )
        assert str(ev_dt.tzinfo) == "Asia/Kolkata"
        assert 16 <= ev_dt.hour < 19

    fake_db = MagicMock()
    fake_db.health_check.return_value = {"ok": True}
    with patch.object(approval_server, "get_db_service", return_value=fake_db), TestClient(approval_server.app) as client:
        res = client.get("/health")
        assert res.status_code == 200
        body = res.json()
        assert body["daily_posts_per_day"] == 2
        assert body["daily_run_time"] == "random 08:00-11:00 (Asia/Kolkata)"
        assert body["evening_run_time"] == "random 16:00-19:00 (Asia/Kolkata)"
        m_dt = datetime.fromisoformat(body["next_run"])
        e_dt = datetime.fromisoformat(body["next_evening_run"])
        assert 8 <= m_dt.hour < 11
        assert 16 <= e_dt.hour < 19
        assert len(body["next_runs"]) == 2

    reset_settings_cache()


def test_db_manager_cooldown_brain_and_zero_wasted_api_calls(tmp_path, monkeypatch):
    from agents.db_manager_agent import DBManagerAgent
    from agents.fact_checker_agent import FactCheckingAgent
    from agents.image_agent import ImageCreationAgent
    from agents.linkedin_agent import LINKEDIN_TEMPLATES
    from agents.orchestrator import BrainManagerAgent

    mock_repo = MagicMock()
    mock_repo.existing_fingerprints.return_value = {"fp-old-1"}
    mock_repo.get_processed_topic_keys.return_value = [
        {
            "article_title": "Mazda and OpenAI rethink automotive design with Astra",
            "source_url": "https://openai.com/index/mazda-astra",
            "content_fingerprint": "fp-old-1",
        }
    ]
    mock_repo.get_recent_topics_within_days.return_value = [
        {"article_title": "Mazda and OpenAI rethink automotive design with Astra"}
    ]
    mock_repo.get_recent_linkedin_templates.return_value = ["two_para_link", "one_para_question_link"]

    db_mgr = DBManagerAgent(topic_repo=mock_repo)
    brain = BrainManagerAgent(db_manager=db_mgr)

    candidates = [
        {
            "id": "c-dup-url",
            "article_title": "Totally New Title Wrapper",
            "source_url": "https://openai.com/index/mazda-astra?utm_source=feed",
            "content_fingerprint": "fp-new-x",
            "topic_score": 99.0,
        },
        {
            "id": "c-related-not-100pct",
            "article_title": "OpenAI partners with Mazda on Astra automotive engineering",
            "source_url": "https://techcrunch.com/mazda-openai-astra-story",
            "content_fingerprint": "fp-new-y",
            "topic_score": 95.0,
        },
        {
            "id": "c-fresh",
            "article_title": "NVIDIA launches Blackwell Ultra inference servers",
            "source_url": "https://huggingface.co/blog/blackwell-ultra",
            "content_fingerprint": "fp-new-z",
            "topic_score": 82.0,
        },
    ]
    chosen, notes = brain.choose_topic(candidates)
    assert chosen is not None
    # c-dup-url is 100% same URL so skipped; c-related-not-100pct is <100% same so ALLOWED
    assert chosen["id"] == "c-related-not-100pct"
    assert notes == ["db_guard_skipped:1"]

    tmpl = brain.pick_fresh_linkedin_template("wf-fresh-1", LINKEDIN_TEMPLATES)
    assert tmpl["id"] not in ("two_para_link", "one_para_question_link")

    # FactCheckingAgent uses deterministic grounding (0 Gemini calls) when MINIMAL_API_CALLS=true
    monkeypatch.setenv("MINIMAL_API_CALLS", "true")
    monkeypatch.setenv("ALLOW_GENERATED_IMAGES", "false")
    monkeypatch.setenv("ALLOW_TEXT_ONLY_IF_IMAGE_FAILS", "true")
    monkeypatch.setenv("IMAGE_PROVIDER", "google_search")
    monkeypatch.setenv("IMAGE_FALLBACK_PROVIDER", "none")
    reset_settings_cache()

    with patch("agents.fact_checker_agent.GeminiService") as mock_fc_gem:
        fc = FactCheckingAgent(topic_repo=mock_repo).run(
            workflow_id="wf-fc-det",
            selected_topic={"id": "t1", "article_title": "Blackwell Ultra", "source_url": "https://huggingface.co/blog/blackwell-ultra"},
            research_notes={"key_claims": ["Blackwell Ultra delivers 2.5x throughput on FP4 workloads."]},
            extracted_content=(
                "NVIDIA announced Blackwell Ultra today. In benchmarks published in the release post, "
                "Blackwell Ultra delivers 2.5x throughput on FP4 workloads across data center clusters."
            ),
            test_mode=False,
        )
        assert fc["fact_check_status"] == "VERIFIED"
        mock_fc_gem.assert_not_called()

    # ImageCreationAgent skips generated image fallback when Google search yields nothing and ALLOW_GENERATED_IMAGES=false
    with (
        patch("agents.image_agent.ImageSearchManager.run", side_effect=RuntimeError("no results")),
        patch("agents.image_agent.create_image_asset") as mock_gen_img,
        patch("agents.image_agent.GeminiService") as mock_img_gem,
    ):
        img_out = ImageCreationAgent(content_repo=MagicMock(), storage_service=MagicMock()).run(
            workflow_id="wf-no-gen",
            selected_topic={"article_title": "AI", "source_url": "https://example.com"},
            research_notes={"research_summary": "AI"},
            test_mode=False,
        )
        assert img_out["image_status"] == "SKIPPED_NO_MATCH"
        assert img_out["image_path"] is None
        mock_gen_img.assert_not_called()
        mock_img_gem.assert_not_called()

    reset_settings_cache()


def test_image_search_extractors_vision_model_fallback_and_x_wait(tmp_path, monkeypatch):
    import os
    from PIL import Image
    from agents.image_search_pipeline import GoogleImageFinderAgent, ImageMatchEvaluation, ImageMatcher
    from graph import nodes
    from publishers.x_tagui_publisher import XTagUIPublisher

    finder = GoogleImageFinderAgent()
    g_html = """
    <html><body>
      <a href="/imgres?imgurl=https://cdn.techcrunch.com/claude-safety-banner&amp;tbnid=abc">img</a>
      <script>["https://anthropic.com/images/survey-chart", 1200, 675]</script>
      <script>["https://www.shutterstock.com/watermarked.jpg", 1200, 800]</script>
    </body></html>
    """
    extracted = finder._extract_google_image_urls(g_html)
    assert "https://cdn.techcrunch.com/claude-safety-banner" in extracted
    assert "https://anthropic.com/images/survey-chart" in extracted
    assert all("shutterstock" not in u for u in extracted)

    # Create sample checked candidate image
    cand_img = tmp_path / "cand.png"
    Image.new("RGB", (640, 360), color=(20, 40, 80)).save(cand_img)

    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("VISION_MODEL", "gemini-2.5-flash")
    reset_settings_cache()

    matcher = ImageMatcher()
    calls = []

    class _FakeGemini:
        def __init__(self, model_name=None):
            self.model_name = model_name

        def build_chat_model(self):
            model = self.model_name
            calls.append(model)

            class _FakeLLM:
                def with_structured_output(self, schema):
                    class _Runner:
                        def invoke(self, msgs):
                            if model == "gemini-2.5-flash":
                                raise RuntimeError("transient test error on first model")
                            return ImageMatchEvaluation(
                                best_index=0,
                                is_suitable=True,
                                relevance_score=88,
                                reason="Matches topic cleanly",
                            )

                    return _Runner()

            return _FakeLLM()

    with patch("agents.image_search_pipeline.GeminiService", _FakeGemini):
        best = matcher.select_best_match(
            checked_candidates=[{"temp_path": cand_img, "origin": "google_images_chrome", "alt": "AI Safety"}],
            headline="Claude users safety survey",
            summary="Survey on AI safety",
            ideal_visual="Anthropic AI safety chart",
            test_mode=False,
        )
    assert best is not None
    assert best["match_score"] == 88
    assert calls[:2] == ["gemini-2.5-flash", "gemini-2.5-flash-lite"]

    # Verify X settle wait runs only when X TagUI approval ran (skipped in test_mode)
    monkeypatch.setenv("X_USE_TAGUI", "true")
    monkeypatch.setenv("X_POST_WAIT_BEFORE_REPORT_SECONDS", "120")
    reset_settings_cache()

    fake_log_repo = MagicMock()
    fake_log_repo.get_logs_for_workflow.return_value = []
    fake_rep = MagicMock()
    fake_rep.build_report.return_value = {"subject": "ok", "text_body": "ok", "html_body": "ok"}

    with (
        patch.object(nodes, "AgentLogRepository", return_value=fake_log_repo),
        patch.object(nodes, "ReportingService", return_value=fake_rep),
        patch.object(nodes.time, "sleep") as mock_sleep,
    ):
        nodes._publish_started_at["wf-wait-1"] = nodes.time.perf_counter()
        nodes.generate_email_report_node(
            {
                "workflow_id": "wf-wait-1",
                "test_mode": False,
                "selected_platforms": ["linkedin", "x"],
                "approval_status": "APPROVE_BOTH",
            }
        )
        assert mock_sleep.call_count == 1
        assert 115.0 <= mock_sleep.call_args[0][0] <= 120.0

        mock_sleep.reset_mock()
        nodes.generate_email_report_node(
            {
                "workflow_id": "wf-wait-2",
                "test_mode": True,
                "selected_platforms": ["linkedin", "x"],
                "approval_status": "APPROVE_BOTH",
            }
        )
        mock_sleep.assert_not_called()

    # TagUI publisher preserves Linux DISPLAY=:10.0 when running on Linux
    monkeypatch.setenv("TAGUI_DISPLAY", ":10.0")
    reset_settings_cache()
    pub = XTagUIPublisher()
    assert pub.settings.TAGUI_DISPLAY == ":10.0"
    assert os.name in ("nt", "posix")

    reset_settings_cache()


def test_tagui_monitor_and_master_monitor_to_manager_email_report(tmp_path, monkeypatch):
    from agents.image_agent import ImageCreationAgent
    from agents.master_monitor_agent import MasterMonitoringAgent
    from agents.orchestrator import BrainManagerAgent
    from agents.tagui_monitor_agent import TagUIMonitorAgent
    from graph import nodes
    from publishers.x_tagui_publisher import build_x_tag_script

    # 1. Google search must NEVER generate a fallback image even if flags are toggled
    monkeypatch.setenv("IMAGE_PROVIDER", "google_search")
    monkeypatch.setenv("ALLOW_GENERATED_IMAGES", "true")
    monkeypatch.setenv("IMAGE_FALLBACK_PROVIDER", "editorial_pillow")
    monkeypatch.setenv("ALLOW_TEXT_ONLY_IF_IMAGE_FAILS", "true")
    reset_settings_cache()

    with (
        patch("agents.image_agent.ImageSearchManager.run", side_effect=RuntimeError("r1_cands=0")),
        patch("agents.image_agent.create_image_asset") as mock_gen,
    ):
        res_no_gen = ImageCreationAgent(content_repo=MagicMock(), storage_service=MagicMock()).run(
            workflow_id="wf-strict-google",
            selected_topic={"article_title": "AI Safety", "source_url": "https://example.com"},
            research_notes={"research_summary": "Summary"},
            test_mode=False,
        )
        assert res_no_gen["image_status"] == "SKIPPED_NO_MATCH"
        mock_gen.assert_not_called()

    # 2. TagUI script emits step markers and TagUIMonitorAgent audits success + failure steps
    img_file = tmp_path / "post.png"
    img_file.write_bytes(b"png")
    script_txt = build_x_tag_script("Hello X", image_path=str(img_file))
    for marker in (
        "[TAGUI_STEP:SCRIPT_STARTED]",
        "PAGE_OPENED",
        "TEXTBOX_CLICKED",
        "TEXT_PASTED",
        "IMAGE_ATTACHED",
        "[TAGUI_STEP:POST_CLICKED]",
        "POST_CONFIRMED",
    ):
        assert marker in script_txt

    tm = TagUIMonitorAgent()
    ok_rep = tm.inspect(
        "wf-tm-ok",
        {
            "ok": True,
            "tagui_missing": False,
            "has_image": True,
            "returncode": 0,
            "display": ":10.0",
            "script_path": str(tmp_path / "ok.tag"),
            "raw_output": "\n".join(
                [
                    "[TAGUI_STEP:SCRIPT_STARTED]",
                    "[TAGUI_STEP:PAGE_OPENED]",
                    "[TAGUI_STEP:TEXTBOX_CLICKED]",
                    "[TAGUI_STEP:TEXT_PASTED]",
                    "[TAGUI_STEP:IMAGE_ATTACHED]",
                    "[TAGUI_STEP:POST_CLICKED]",
                    "[TAGUI_STEP:POST_CONFIRMED]",
                    "Post published successfully",
                ]
            ),
        },
    )
    assert ok_rep["overall_ok"] is True
    assert ok_rep["failed_step"] == "NONE"
    assert all(v == "PASS" for v in ok_rep["steps"].values())

    fail_rep = tm.inspect(
        "wf-tm-fail",
        {
            "ok": False,
            "tagui_missing": False,
            "has_image": True,
            "returncode": 1,
            "display": ":10.0",
            "script_path": str(tmp_path / "fail.tag"),
            "raw_output": "[TAGUI_STEP:SCRIPT_STARTED]\n[TAGUI_STEP:PAGE_OPENED]\n[TAGUI_STEP:TEXTBOX_CLICKED]\n[TAGUI_STEP:TEXT_PASTED]\n[TAGUI_STEP:IMAGE_NOT_ATTACHED]",
            "error": "IMAGE_NOT_ATTACHED",
        },
    )
    assert fail_rep["overall_ok"] is False
    assert fail_rep["failed_step"] == "image_uploaded"
    assert fail_rep["steps"]["text_pasted"] == "PASS"
    assert fail_rep["steps"]["image_uploaded"] == "FAIL"
    assert fail_rep["steps"]["post_clicked"] == "NOT_RUN"

    # 3. MasterMonitoringAgent -> BrainManagerAgent -> ReportingService email report
    state = {
        "workflow_id": "wf-mon-1",
        "command": "start",
        "selected_platforms": ["linkedin", "x"],
        "selected_topic": {
            "article_title": "Claude Users Survey",
            "source_name": "TechCrunch",
            "source_url": "https://techcrunch.com/claude",
        },
        "research_notes": {"research_summary": "Summary"},
        "linkedin_content": {"post_content": "LinkedIn body"},
        "x_content": {"post_content": "X body"},
        "linkedin_publication_status": "PUBLISHED",
        "x_publication_status": "FAILED",
        "image_status": "SKIPPED_NO_MATCH",
        "image_metadata": {"error": "r1_cands=0"},
        "tagui_monitor_report": fail_rep,
        "fallback_history": ["google_search_failed:r1_cands=0"],
        "agent_errors": [],
        "test_mode": True,
    }
    master_rep = MasterMonitoringAgent().audit(state, agent_logs=[])
    assert master_rep["health_status"] == "ACTION_REQUIRED"
    assert any("image_uploaded" in f["component"] for f in master_rep["findings"])
    assert any("ImageCreationAgent" in f["component"] for f in master_rep["findings"])

    mgr_summary = BrainManagerAgent().review_monitoring_report(state, master_rep)
    assert mgr_summary["reported_by"] == "MasterMonitoringAgent"
    assert mgr_summary["reviewed_by"] == "BrainManagerAgent"
    assert mgr_summary["action_items"]

    monkeypatch.setenv("X_POST_WAIT_BEFORE_REPORT_SECONDS", "0")
    reset_settings_cache()
    fake_log_repo = MagicMock()
    fake_log_repo.get_logs_for_workflow.return_value = []
    with patch.object(nodes, "AgentLogRepository", return_value=fake_log_repo):
        out = nodes.generate_email_report_node(state)
    rep = out["email_report_details"]
    assert "[TAGUI X STEP MONITOR]" in rep["text_body"]
    assert "[MASTER MONITORING & MANAGER BRIEFING]" in rep["text_body"]
    assert "TagUI X Publishing Step Monitor" in rep["html_body"]
    assert "Master Monitoring Agent" in rep["html_body"]
    assert "image_uploaded" in rep["html_body"]

    reset_settings_cache()


def test_custom_ai_sources_and_exact_100pct_duplicate_only(monkeypatch):
    from agents.db_manager_agent import DBManagerAgent, topics_are_related
    from config.sources import load_sources
    from publishers.linkedin_publisher import LinkedInPublisher

    monkeypatch.setenv("DUPLICATE_SIMILARITY_THRESHOLD", "0.99")
    reset_settings_cache()

    urls = [s.url for s in load_sources()]
    assert urls == [
        "https://techcrunch.com/category/artificial-intelligence/",
        "https://the-decoder.com/",
        "https://venturebeat.com/category/ai",
        "https://www.technologyreview.com/",
    ]

    prev_post = "Anthropic safety survey reveals Claude users prioritize alignment research."
    near_dup = "Anthropic safety survey shows Claude users prioritize alignment and safety."
    exact_dup = "Anthropic safety survey reveals Claude users prioritize alignment research!"

    rel_near, sim_near = topics_are_related(prev_post, near_dup)
    rel_exact, sim_exact = topics_are_related(prev_post, exact_dup)
    assert rel_near is False and sim_near < 0.99
    assert rel_exact is True and sim_exact >= 0.99

    db_mgr = DBManagerAgent(topic_repo=MagicMock())
    blocked_exact, _, _ = db_mgr.check_post_duplicate(exact_dup, [prev_post])
    allowed_near, _, _ = db_mgr.check_post_duplicate(near_dup, [prev_post])
    assert blocked_exact is True
    assert allowed_near is False

    fake_pub_repo = MagicMock()
    fake_pub_repo.get_publication.return_value = None
    fake_pub_repo.has_published_fingerprint.return_value = False
    fake_pub_repo.get_recent_published_texts.return_value = [prev_post]

    pub = LinkedInPublisher(pub_repo=fake_pub_repo)
    res_block = pub.publish("wf-dup-100", None, exact_dup, test_mode=False)
    assert res_block["publication_status"] == "DUPLICATE_BLOCKED"

    # Anything <100% same clears the duplicate gate cleanly
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "")
    monkeypatch.setenv("LINKEDIN_PERSON_URN", "")
    reset_settings_cache()
    pub2 = LinkedInPublisher(pub_repo=fake_pub_repo)
    res_allow = pub2.publish("wf-dup-near", None, near_dup, test_mode=False)
    assert res_allow["publication_status"] != "DUPLICATE_BLOCKED"

    reset_settings_cache()


def test_unhandled_daily_crash_emails_detailed_report_and_status_endpoint(monkeypatch):
    monkeypatch.setenv("DAILY_SCHEDULE_ENABLED", "false")
    reset_settings_cache()

    fake_db = MagicMock()
    fake_db.health_check.return_value = {"ok": True}
    fake_wf_repo = MagicMock()
    fake_wf_repo.get_latest_workflow.return_value = {
        "workflow_id": "wf-latest-1",
        "command": "start",
        "workflow_status": "FAILED",
        "approval_status": "PENDING",
        "overall_result": "FAILED",
        "selected_topic": "Crash Test",
        "started_at": None,
    }
    fake_email_repo = MagicMock()
    fake_email_repo.has_sent_report.return_value = False
    fake_email_svc = MagicMock()
    fake_email_svc.send_report.return_value = {
        "recipient": "dest@example.com",
        "delivery_status": "SENT",
        "attempt_count": 1,
        "error_message": None,
    }
    fake_log_repo = MagicMock()
    fake_log_repo.get_logs_for_workflow.return_value = []

    with (
        patch.object(approval_server, "get_db_service", return_value=fake_db),
        patch.object(approval_server, "WorkflowRepository", return_value=fake_wf_repo),
        patch.object(approval_server, "EmailRepository", return_value=fake_email_repo),
        patch.object(approval_server, "EmailService", return_value=fake_email_svc),
        patch.object(approval_server, "AgentLogRepository", return_value=fake_log_repo),
        patch.object(approval_server, "start_workflow", side_effect=RuntimeError("Chrome launch crash simulation")),
    ):
        res = approval_server.run_daily_job(test_mode=False, command="start")
        assert res["ok"] is False
        assert res["workflow_status"] == "FAILED"
        fake_email_svc.send_report.assert_called_once()
        mail_kwargs = fake_email_svc.send_report.call_args.kwargs
        assert "[ACTION REQUIRED] Daily Task Failed" in mail_kwargs["subject"]
        assert "Chrome launch crash simulation" in mail_kwargs["text_body"]
        assert "MASTER MONITORING & MANAGER BRIEFING" in mail_kwargs["text_body"]

        with TestClient(approval_server.app) as client:
            st = client.get("/status")
            assert st.status_code == 200
            body = st.json()
            assert body["running_now"] is False
            assert body["latest_db_workflow"]["workflow_id"] == "wf-latest-1"

    reset_settings_cache()


def test_playwright_x_publisher_replaces_tagui_and_reports_steps(tmp_path, monkeypatch):
    from publishers.x_publisher import XPublisher

    monkeypatch.setenv("X_API_KEY", "")
    monkeypatch.setenv("X_API_SECRET", "")
    monkeypatch.setenv("X_ACCESS_TOKEN", "")
    monkeypatch.setenv("X_ACCESS_TOKEN_SECRET", "")
    monkeypatch.setenv("X_USE_PLAYWRIGHT", "true")
    monkeypatch.setenv("X_USE_TAGUI", "false")
    monkeypatch.setenv("DUPLICATE_SIMILARITY_THRESHOLD", "0.99")
    reset_settings_cache()

    fake_pub_repo = MagicMock()
    fake_pub_repo.get_publication.return_value = None
    fake_pub_repo.has_published_fingerprint.return_value = False
    fake_pub_repo.get_recent_published_texts.return_value = []

    fake_pw_ok = {
        "ok": True,
        "engine": "playwright",
        "tagui_missing": False,
        "script_path": str(tmp_path / "wf_pw_x.png"),
        "external_post_id": "pw-wfpw1234",
        "publication_url": "https://x.com/sanjay_ms/status/123456789",
        "has_image": True,
        "duration_s": 8.4,
        "returncode": 0,
        "display": ":10.0",
        "raw_output": "\n".join(
            [
                "[TAGUI_STEP:SCRIPT_STARTED]",
                "[TAGUI_STEP:PAGE_OPENED]",
                "[TAGUI_STEP:TEXTBOX_CLICKED]",
                "[TAGUI_STEP:TEXT_PASTED]",
                "[TAGUI_STEP:IMAGE_ATTACHED]",
                "[TAGUI_STEP:POST_CLICKED]",
                "[TAGUI_STEP:POST_CONFIRMED]",
                "Post published successfully",
            ]
        ),
    }

    with patch("publishers.x_publisher.XPlaywrightPublisher.publish", return_value=fake_pw_ok) as mock_pw:
        res = XPublisher(pub_repo=fake_pub_repo).publish(
            workflow_id="wfpw123456",
            content_id="cid-1",
            text="Playwright X automation live test #AI",
            image_path=None,
            test_mode=False,
        )
        mock_pw.assert_called_once()
        assert res["publication_status"] == "PUBLISHED"
        assert res["publication_url"] == "https://x.com/sanjay_ms/status/123456789"
        assert res["tagui_monitor_report"]["engine"] == "playwright"
        assert res["tagui_monitor_report"]["overall_ok"] is True
        assert res["tagui_monitor_report"]["failed_step"] == "NONE"

    fake_pw_fail = {
        "ok": False,
        "engine": "playwright",
        "tagui_missing": False,
        "script_path": str(tmp_path / "wf_pw_err.png"),
        "has_image": True,
        "duration_s": 5.1,
        "returncode": 1,
        "display": ":10.0",
        "raw_output": "[TAGUI_STEP:SCRIPT_STARTED]\n[TAGUI_STEP:LOGIN_REQUIRED]",
        "error": "X session not logged in (redirected to https://x.com/i/flow/login).",
    }
    with patch("publishers.x_publisher.XPlaywrightPublisher.publish", return_value=fake_pw_fail):
        res_fail = XPublisher(pub_repo=fake_pub_repo).publish(
            workflow_id="wfpwfail99",
            content_id="cid-2",
            text="Playwright X failure test #AI",
            image_path=None,
            test_mode=False,
        )
        assert res_fail["publication_status"] == "FAILED"
        assert res_fail["tagui_monitor_report"]["engine"] == "playwright"
        assert res_fail["tagui_monitor_report"]["failed_step"] == "page_opened"

    # Regression check: GoogleImageFinderAgent.find_candidates exists and returns article_meta + Google Images URLs
    from agents.image_search_pipeline import GoogleImageFinderAgent

    fake_article = SimpleNamespace(
        blocked_reason=None,
        html='<html><head><meta property="og:image" content="https://cdn.example.com/hero.jpg"></head></html>',
        final_url="https://example.com/story",
        title="Story",
    )
    fake_gimg = SimpleNamespace(
        blocked_reason=None,
        html='<a href="/imgres?imgurl=https://images.example.com/chart.png&amp;tbnid=1">x</a>',
    )
    mock_chrome = MagicMock()
    mock_chrome.fetch_page.side_effect = [fake_article, fake_gimg, fake_gimg]
    with patch("agents.image_search_pipeline.ChromeBrowserTool", return_value=mock_chrome):
        cands = GoogleImageFinderAgent().find_candidates("https://example.com/story", ["Gemini agent"], max_total=5)
        assert [c["origin"] for c in cands][:2] == ["article_meta", "google_images_chrome"]

    reset_settings_cache()


def test_database_ssl_disconnect_auto_recovers(tmp_path, monkeypatch):
    import psycopg
    from services.database_service import DatabaseService, _verify_conn_alive

    svc = DatabaseService(dsn="postgresql://postgres:pw@localhost:5432/postgres")
    # 1. Pool check rejects closed connections and checks open ones via SELECT 1
    closed_conn = MagicMock(closed=True)
    try:
        _verify_conn_alive(closed_conn)
        assert False, "Expected OperationalError for closed conn"
    except psycopg.OperationalError:
        pass

    open_conn = MagicMock(closed=False, autocommit=False)
    _verify_conn_alive(open_conn)
    open_conn.execute.assert_called_once_with("SELECT 1")
    assert open_conn.autocommit is False

    # 2. run_migrations resets stale SSL pool & retries cleanly on OperationalError
    fake_cur = MagicMock()
    fake_cur.fetchall.return_value = [{"version": "001_initial"}]
    fake_conn = MagicMock()
    fake_conn.cursor.return_value.__enter__.return_value = fake_cur
    fake_conn.cursor.return_value.__exit__.return_value = False

    fake_ctx = MagicMock()
    fake_ctx.__enter__.return_value = fake_conn
    fake_ctx.__exit__.return_value = False

    calls = {"inspect": 0, "reset": 0}

    def _inspect_flaky():
        calls["inspect"] += 1
        if calls["inspect"] == 1:
            raise psycopg.OperationalError("consuming input failed: SSL connection has been closed unexpectedly")
        return ["workflows"]

    orig_reset = svc.reset_pool

    def _track_reset():
        calls["reset"] += 1
        orig_reset()

    with (
        patch.object(svc, "inspect_existing_tables", side_effect=_inspect_flaky),
        patch.object(svc, "connection", return_value=fake_ctx),
        patch.object(svc, "reset_pool", side_effect=_track_reset),
        patch("services.database_service.time.sleep"),
        patch("services.database_service.PROJECT_ROOT", tmp_path),
    ):
        (tmp_path / "migrations").mkdir(parents=True, exist_ok=True)
        res = svc.run_migrations()
        assert res["tables_after"] == ["workflows"]
        assert calls["reset"] == 1
        assert calls["inspect"] == 3


def test_browser_tools_http_fast_path_skips_chrome_for_news_html():
    from tools.browser_tools import ChromeBrowserTool

    sample_html = (
        "<html><head><title>TechCrunch AI</title></head><body><main>"
        + "<article><h2>AI Release Update 2026</h2><p>" + ("Detailed engineering coverage " * 12) + "</p>"
        + "<a href='/a1'>Link 1</a><a href='/a2'>Link 2</a><a href='/a3'>Link 3</a></article>"
        + "</main></body></html>"
    )
    fake_resp = MagicMock(status_code=200, text=sample_html, url="https://techcrunch.com/category/artificial-intelligence/")

    with (
        patch("tools.browser_tools.httpx.get", return_value=fake_resp) as mock_get,
        patch("tools.browser_tools.sync_playwright") as mock_pw,
    ):
        tool = ChromeBrowserTool()
        batch = tool.fetch_many(
            [
                "https://techcrunch.com/category/artificial-intelligence/",
                "https://the-decoder.com/",
            ]
        )
        assert len(batch) == 2
        assert all(getattr(item, "used_chrome", True) is False for item in batch)
        assert all(getattr(item, "blocked_reason", "x") is None for item in batch)
        assert mock_get.call_count == 2
        mock_pw.assert_not_called()

        single = tool.fetch_page("https://venturebeat.com/category/ai")
        assert single.used_chrome is False
        mock_pw.assert_not_called()
