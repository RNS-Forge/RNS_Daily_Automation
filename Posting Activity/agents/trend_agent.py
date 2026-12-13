from __future__ import annotations

import logging
from typing import Any

from agents.db_manager_agent import DBManagerAgent
from config.sources import load_sources
from repositories.topic_repository import TopicRepository
from tools.article_extractor import (
    ExtractedTopicCandidate,
    compute_fingerprint,
    extract_candidates,
)
from tools.browser_tools import ChromeBrowserTool

logger = logging.getLogger(__name__)


class TrendDiscoveryAgent:
    """AGENT 2: Discovers trending AI articles in Chrome, deduplicates, and ranks them."""

    name = "TrendDiscoveryAgent"

    def __init__(self, topic_repo: TopicRepository | None = None, db_manager: DBManagerAgent | None = None):
        self.topic_repo = topic_repo or TopicRepository()
        self.db_manager = db_manager or DBManagerAgent(topic_repo=self.topic_repo)

    def discover(
        self,
        workflow_id: str,
        max_per_source: int = 5,
        test_mode: bool = False,
        skip_scrape_if_queued: bool = False,
    ) -> dict[str, Any]:
        if skip_scrape_if_queued:
            queued = self.topic_repo.get_unselected_topics(limit=15)
            if queued:
                queued_dicts = [
                    {
                        "id": str(r["id"]),
                        "topic": r["topic"],
                        "article_title": r["article_title"],
                        "source_url": r["source_url"],
                        "source_name": r["source_name"],
                        "published_at": r["published_at"].isoformat() if r.get("published_at") else None,
                        "topic_score": float(r["topic_score"]),
                        "content_fingerprint": r["content_fingerprint"],
                        "raw_snippet": r.get("raw_snippet", ""),
                    }
                    for r in queued
                ]
                eligible_queued, skipped_q = self.db_manager.filter_eligible_candidates(queued_dicts)
                if eligible_queued:
                    return {
                        "discovered_topics": eligible_queued,
                        "source_urls": [r["source_url"] for r in eligible_queued],
                        "errors": [],
                        "fallbacks": ["reused_queued_topics_zero_scrape"] + ([f"cooldown_filtered:{len(skipped_q)}"] if skipped_q else []),
                    }

        sources = load_sources()
        chrome = ChromeBrowserTool()
        urls = [s.url for s in sources]
        fallbacks: list[str] = []
        errors: list[dict[str, Any]] = []
        raw_candidates: list[ExtractedTopicCandidate] = []

        try:
            results = chrome.fetch_many(urls, wait_ms=1200)
        except Exception as exc:
            if test_mode:
                fallbacks.append("trend_discovery_test_mode_fixture")
                results = []
                errors.append({"agent": self.name, "category": "WEBSITE_UNAVAILABLE", "message": str(exc)})
            else:
                raise RuntimeError(f"Chrome browser unavailable during trend discovery: {exc}") from exc

        for source, res in zip(sources, results):
            if isinstance(res, Exception):
                errors.append({"agent": self.name, "category": "WEBSITE_UNAVAILABLE", "message": f"{source.name}: {res}"})
                fallbacks.append(f"skipped_unavailable_source:{source.name}")
                continue
            if res.blocked_reason:
                errors.append({"agent": self.name, "category": "WEBSITE_UNAVAILABLE", "message": f"{source.name}: {res.blocked_reason}"})
                fallbacks.append(f"skipped_blocked_source:{source.name}")
                continue

            cands = extract_candidates(res.html, res.final_url, source, max_items=max_per_source)
            raw_candidates.extend(cands)

        if not raw_candidates and test_mode:
            title = "Open-Weights Agentic Workflow Benchmarking Update (Test Mode)"
            url = "https://huggingface.co/blog"
            raw_candidates.append(
                ExtractedTopicCandidate(
                    topic=title,
                    article_title=title,
                    source_url=url,
                    source_name="Hugging Face Blog",
                    published_at=None,
                    topic_score=86.5,
                    content_fingerprint=compute_fingerprint(url, f"{title}-{workflow_id}"),
                    raw_snippet="Structured multi-agent tool-calling benchmark and open-weights evaluation report.",
                )
            )
            fallbacks.append("used_test_mode_sample_topic")

        if not raw_candidates:
            raise RuntimeError("NO_TRENDING_TOPICS: No AI topics could be extracted from configured sources.")

        candidate_dicts = [
            {
                "topic": c.topic,
                "article_title": c.article_title,
                "source_url": c.source_url,
                "source_name": c.source_name,
                "published_at": c.published_at.isoformat() if c.published_at else None,
                "topic_score": c.topic_score,
                "content_fingerprint": c.content_fingerprint,
                "raw_snippet": c.raw_snippet,
            }
            for c in raw_candidates
        ]
        unique_cands, skipped_reasons = self.db_manager.filter_eligible_candidates(candidate_dicts)
        if skipped_reasons:
            fallbacks.append(f"db_filtered_duplicates_or_cooldown:{len(skipped_reasons)}")

        if not unique_cands and test_mode:
            # Ensure test mode can always proceed even if URL was seen in an earlier test
            first = raw_candidates[0]
            unique_cands.append(
                {
                    "topic": first.topic,
                    "article_title": first.article_title,
                    "source_url": first.source_url,
                    "source_name": first.source_name,
                    "published_at": first.published_at.isoformat() if first.published_at else None,
                    "topic_score": first.topic_score,
                    "content_fingerprint": compute_fingerprint(first.source_url, f"{first.article_title}-{workflow_id}"),
                    "raw_snippet": first.raw_snippet,
                }
            )
            fallbacks.append("dedup_relaxed_for_test_mode")

        saved_rows = self.topic_repo.save_discovered_topics(workflow_id, unique_cands[:15])
        if not saved_rows:
            queued = self.topic_repo.get_unselected_topics(limit=10)
            if queued:
                saved_rows = queued
                fallbacks.append("reused_unselected_queued_topics")

        topics_out = [
            {
                "id": str(r["id"]),
                "topic": r["topic"],
                "article_title": r["article_title"],
                "source_url": r["source_url"],
                "source_name": r["source_name"],
                "published_at": r["published_at"].isoformat() if r.get("published_at") else None,
                "topic_score": float(r["topic_score"]),
                "content_fingerprint": r["content_fingerprint"],
                "raw_snippet": r.get("raw_snippet", ""),
            }
            for r in saved_rows
        ]
        if not topics_out:
            raise RuntimeError("NO_TRENDING_TOPICS: All discovered topics were already selected or published.")

        return {
            "discovered_topics": topics_out,
            "source_urls": [t["source_url"] for t in topics_out],
            "errors": errors,
            "fallbacks": fallbacks,
        }
