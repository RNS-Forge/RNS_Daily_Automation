from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

from config.sources import SourceSpec
from graph.recovery import FailureCategory, classify_error, is_transient_error
from graph.routing import (
    route_after_fact_check,
    route_after_human_approval,
    route_after_quality_review,
    route_parallel_publishers,
    route_parallel_writers,
)
from graph.workflow import build_workflow_graph
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from tools.article_extractor import canonicalize_url, compute_fingerprint, extract_candidates, score_candidate
from tools.image_tools import build_dated_image_path, import_downloaded_image, render_editorial_pillow_image


def test_url_canonicalization_and_candidate_extraction():
    raw = "https://TechCrunch.com/2026/12/10/new-ai-agent/?utm_source=hn#section"
    assert canonicalize_url(raw) == "https://techcrunch.com/2026/12/10/new-ai-agent"

    html = """
    <html><body><main>
      <article>
        <h2><a href="/2026/12/10/open-agent-sdk">Open Agent SDK Released for Multi-Agent Workflows</a></h2>
        <time datetime="2026-12-10T10:00:00Z">Dec 10, 2026</time>
        <p>New open-weights evaluation benchmark improves tool-use reliability.</p>
      </article>
    </main></body></html>
    """
    src = SourceSpec(name="TechCrunch AI", url="https://techcrunch.com/category/artificial-intelligence/")
    cands = extract_candidates(html, "https://techcrunch.com/category/artificial-intelligence/", src)
    assert len(cands) == 1
    assert cands[0].topic_score > 70.0
    assert cands[0].content_fingerprint == compute_fingerprint(cands[0].source_url, cands[0].article_title)


def test_score_candidate_ranks_ai_higher_than_unrelated():
    ai_score = score_candidate("DeepMind announces new reasoning LLM benchmark", "Open weights & API SDK", None, 14)
    other_score = score_candidate("Local restaurant menu updates for winter", "New pasta dishes", None, 5)
    assert ai_score > other_score


def test_editorial_pillow_image_generation(tmp_path):
    img_path = tmp_path / "test_visual.png"
    w, h = render_editorial_pillow_image(
        output_path=img_path,
        headline="Multi-Agent Orchestration with LangGraph & Gemini",
        sublabel="Grounded AI research and automated publishing verification",
        category_badge="AI SYSTEMS",
        source_name="Hugging Face Blog",
        accent_terms=["LangGraph", "Gemini", "Supabase"],
    )
    assert img_path.is_file()
    assert (w, h) == (1200, 675)


def test_dated_image_download_and_rename(tmp_path):
    import time
    from datetime import datetime
    from PIL import Image

    dl_dir = tmp_path / "downloads"
    raw_src = tmp_path / "Gemini_Generated_Image_raw.png"
    Image.new("RGB", (800, 600), color=(20, 40, 80)).save(raw_src)

    imported = import_downloaded_image(
        since_ts=time.time() - 60,
        explicit_path=str(raw_src),
        downloads_dir=dl_dir,
    )
    assert imported is not None
    expected_prefix = datetime.now().strftime("%Y-%m-%d")
    assert imported["local_path"].parent == dl_dir
    assert imported["local_path"].name == f"{expected_prefix}.png"
    assert (imported["width"], imported["height"]) == (800, 600)

    # Second image on the same date increments cleanly without overwriting
    second_path = build_dated_image_path(downloads_dir=dl_dir)
    assert second_path.name == f"{expected_prefix}_2.png"


def test_conditional_routing_and_error_classification():
    assert classify_error(FailureCategory.GEMINI_API_ERROR, RuntimeError("429 RESOURCE_EXHAUSTED")) == FailureCategory.GEMINI_QUOTA_EXCEEDED
    assert not is_transient_error(RuntimeError("401 API_KEY_INVALID"))
    assert is_transient_error(RuntimeError("Timeout waiting for upstream"))

    assert route_after_fact_check({"fact_check_status": "VERIFIED", "fact_check_loops": 0}) == "parallel_content_dispatch"
    assert route_after_fact_check({"fact_check_status": "FAILED", "fact_check_loops": 0}) == "research_recovery"
    assert route_after_fact_check({"fact_check_status": "FAILED", "fact_check_loops": 5}) == "collect_results"

    assert route_parallel_writers({"selected_platforms": ["linkedin", "x"]}) == ["linkedin_writer", "x_writer"]
    assert route_parallel_writers({"selected_platforms": ["linkedin"]}) == ["linkedin_writer"]

    assert route_after_quality_review({"quality_review_status": "NEEDS_REVISION", "revision_loops": 0}) == "revision_dispatch"
    assert route_after_quality_review({"quality_review_status": "REJECTED", "revision_loops": 0}) == "collect_results"

    assert route_after_human_approval({"approval_status": "APPROVE_BOTH"}) == "publishing_decision"
    assert route_after_human_approval({"approval_status": "SAVED_AS_DRAFT"}) == "collect_results"
    assert route_parallel_publishers({"approval_status": "APPROVE_LINKEDIN_ONLY", "selected_platforms": ["linkedin", "x"]}) == ["linkedin_publisher"]


def test_langgraph_interrupt_and_resume_in_memory():
    """Verify graph interrupt at human_approval and resume via Command(resume=...) using MemorySaver."""
    wf_id = f"wf-mem-{uuid.uuid4().hex[:8]}"
    cfg = {"configurable": {"thread_id": f"thread-{wf_id}"}}
    mock_topic = {
        "id": str(uuid.uuid4()),
        "topic": "Test AI Topic",
        "article_title": "Test AI Topic",
        "source_url": "https://huggingface.co/blog/test",
        "source_name": "Hugging Face Blog",
        "topic_score": 90.0,
        "content_fingerprint": f"fp-{wf_id}",
        "raw_snippet": "AI benchmark release details.",
    }

    with (
        patch("graph.nodes.WorkflowRepository") as wf_repo_cls,
        patch("graph.nodes.TopicRepository") as topic_repo_cls,
        patch("graph.nodes.ContentRepository") as content_repo_cls,
        patch("graph.nodes.AgentLogRepository") as log_repo_cls,
        patch("graph.nodes.EmailRepository") as email_repo_cls,
        patch("agents.trend_agent.TrendDiscoveryAgent.discover") as mock_discover,
        patch("agents.research_agent.ResearchAgent.run") as mock_research,
        patch("agents.fact_checker_agent.FactCheckingAgent.run") as mock_fc,
        patch("agents.linkedin_agent.LinkedInContentAgent.run") as mock_li,
        patch("agents.x_agent.XContentAgent.run") as mock_x,
        patch("agents.image_agent.ImageCreationAgent.run") as mock_img,
        patch("agents.quality_agent.QualityReviewAgent.run") as mock_qual,
        patch("publishers.linkedin_publisher.LinkedInPublisher.publish") as mock_pub_li,
        patch("publishers.x_publisher.XPublisher.publish") as mock_pub_x,
        patch("services.email_service.EmailService.send_report") as mock_email,
    ):
        wf_repo_cls.return_value = MagicMock()
        topic_repo_cls.return_value = MagicMock()
        content_repo_cls.return_value = MagicMock()
        log_repo_cls.return_value.get_logs_for_workflow.return_value = []
        email_repo_cls.return_value.has_sent_report.return_value = False

        mock_discover.return_value = {
            "discovered_topics": [mock_topic],
            "source_urls": [mock_topic["source_url"]],
            "errors": [],
            "fallbacks": [],
        }
        mock_research.return_value = {
            "extracted_content": "Extracted AI benchmark text.",
            "research_notes": {"research_summary": "Summary", "key_claims": ["Claim 1"]},
            "fallbacks": [],
        }
        mock_fc.return_value = {
            "fact_check_status": "VERIFIED",
            "verified_claims": ["Claim 1"],
            "unsupported_claims": [],
            "fact_check_notes": "Verified",
            "fallbacks": [],
        }
        mock_li.return_value = {
            "linkedin_content": {"id": str(uuid.uuid4()), "post_content": "LinkedIn post\nSource: https://huggingface.co/blog/test"},
            "fallbacks": [],
        }
        mock_x.return_value = {
            "x_content": {"id": str(uuid.uuid4()), "post_content": "Short X post #AI", "char_count": 16},
            "fallbacks": [],
        }
        mock_img.return_value = {
            "image_path": None,
            "image_metadata": {},
            "image_status": "GENERATED",
            "fallbacks": [],
        }
        mock_qual.return_value = {
            "quality_review_status": "APPROVED",
            "revision_target": None,
            "quality_review_notes": "Good",
            "fallbacks": [],
        }
        mock_pub_li.return_value = {"publication_status": "MOCK_PUBLISHED", "external_post_id": "li-1", "publication_url": "https://linkedin.com/1"}
        mock_pub_x.return_value = {"publication_status": "FAILED", "error_message": "Simulated X failure"}
        mock_email.return_value = {"delivery_status": "SENT", "recipient": "test@example.com", "attempt_count": 1}

        graph = build_workflow_graph(checkpointer=MemorySaver())
        paused = graph.invoke(
            {
                "workflow_id": wf_id,
                "thread_id": f"thread-{wf_id}",
                "command": "start",
                "test_mode": True,
                "require_human_approval": True,
                "retry_count": 0,
                "agent_errors": [],
                "fallback_history": [],
                "publication_ids": {},
                "publication_urls": {},
            },
            config=cfg,
        )
        assert "__interrupt__" in paused

        resumed = graph.invoke(Command(resume={"approval_status": "APPROVE_BOTH", "notes": "Ship it"}), config=cfg)
        assert resumed["linkedin_publication_status"] == "MOCK_PUBLISHED"
        assert resumed["x_publication_status"] == "FAILED"
        # Partial failure: LinkedIn succeeded even though X failed
        assert resumed["overall_result"] == "PARTIAL_SUCCESS"
        assert resumed["email_report_status"] == "SENT"
