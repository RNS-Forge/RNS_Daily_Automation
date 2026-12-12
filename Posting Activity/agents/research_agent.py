from __future__ import annotations

import logging
from typing import Any

from pydantic import BaseModel, Field

from repositories.topic_repository import TopicRepository
from services.gemini_service import GeminiService
from tools.research_tools import fetch_article_with_fallback

logger = logging.getLogger(__name__)


class ResearchOutput(BaseModel):
    research_summary: str = Field(..., description="Concise, grounded factual summary")
    technical_significance: str = Field(..., description="Why this development matters technically or commercially")
    key_claims: list[str] = Field(default_factory=list, description="Specific verifiable claims from the source")
    useful_examples: list[str] = Field(default_factory=list, description="Concrete examples or metrics stated in the source")
    research_status: str = Field(default="COMPLETED", description="COMPLETED or INCOMPLETE")


RESEARCH_SYSTEM_PROMPT = """You are a senior AI research analyst.
Synthesize the provided source article into structured research notes.
STRICT RULES:
1. Only include facts, metrics, dates, and examples explicitly supported by the source text.
2. Never invent statistics, quotes, or claims.
3. If details are missing, mark research_status as INCOMPLETE or note the gap explicitly."""


class ResearchAgent:
    """AGENT 3: Extracts source article content in Chrome and synthesizes structured research notes."""

    name = "ResearchAgent"

    def __init__(self, topic_repo: TopicRepository | None = None):
        self.topic_repo = topic_repo or TopicRepository()

    def run(
        self,
        workflow_id: str,
        selected_topic: dict[str, Any],
        extra_guidance: str = "",
        test_mode: bool = False,
    ) -> dict[str, Any]:
        url = selected_topic["source_url"]
        extracted = fetch_article_with_fallback(url)
        fallbacks: list[str] = []

        article_text = extracted.get("text") or ""
        if extracted.get("method") == "httpx_fallback":
            fallbacks.append("article_extraction_httpx_fallback")

        if not extracted.get("ok"):
            snippet = selected_topic.get("raw_snippet") or ""
            if len(snippet) >= 40 and test_mode:
                article_text = f"{selected_topic['article_title']}\n\n{snippet}"
                fallbacks.append("test_mode_snippet_research_fallback")
            elif not test_mode:
                raise RuntimeError(
                    f"ARTICLE_EXTRACTION_FAILED: Could not extract {url}: {extracted.get('error', 'blocked or empty')}"
                )
            else:
                article_text = f"{selected_topic['article_title']}\n\nTest mode article research placeholder from source {url}."
                fallbacks.append("test_mode_article_placeholder")

        try:
            gemini = GeminiService()
            user_prompt = (
                "Headline: {headline}\nSource: {source_name}\nURL: {url}\n"
                "Guidance: {guidance}\n\nARTICLE TEXT:\n{article_text}"
            )
            parsed = gemini.invoke_structured(
                system_prompt=RESEARCH_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema=ResearchOutput,
                variables={
                    "headline": selected_topic["article_title"],
                    "source_name": selected_topic["source_name"],
                    "url": url,
                    "guidance": extra_guidance or "Standard deep factual synthesis.",
                    "article_text": article_text[:12000],
                },
            )
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in ResearchAgent due to Gemini error: %s", exc)
            fallbacks.append("test_mode_gemini_research_mock")
            parsed = ResearchOutput(
                research_summary=(
                    f"{selected_topic['article_title']} (reported by {selected_topic['source_name']}). "
                    f"Key context extracted from {url}: {article_text[:280]}"
                ),
                technical_significance="Demonstrates practical progress in AI engineering workflows grounded in the source article.",
                key_claims=[
                    f"Published by {selected_topic['source_name']} at {url}.",
                    f"Headline focus: {selected_topic['article_title']}.",
                ],
                useful_examples=[article_text[:180]],
                research_status="COMPLETED",
            )

        saved = self.topic_repo.save_research_result(
            workflow_id=workflow_id,
            topic_id=selected_topic.get("id"),
            research_summary=parsed.research_summary,
            source_references=[url],
            supporting_claims=parsed.key_claims,
            research_status=parsed.research_status,
        )

        return {
            "extracted_content": article_text[:8000],
            "research_notes": {
                "id": str(saved["id"]),
                "research_summary": parsed.research_summary,
                "technical_significance": parsed.technical_significance,
                "key_claims": parsed.key_claims,
                "useful_examples": parsed.useful_examples,
                "source_references": [url],
                "research_status": parsed.research_status,
            },
            "fallbacks": fallbacks,
        }
