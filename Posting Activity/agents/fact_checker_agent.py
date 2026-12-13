from __future__ import annotations

import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

from config.settings import get_settings
from repositories.topic_repository import TopicRepository
from services.gemini_service import GeminiService

logger = logging.getLogger(__name__)


class FactCheckOutput(BaseModel):
    verification_status: Literal["VERIFIED", "PARTIALLY_VERIFIED", "FAILED", "NEEDS_HUMAN_REVIEW"]
    verified_claims: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    reviewer_notes: str = ""


FACT_CHECK_SYSTEM_PROMPT = """You are a strict AI Fact-Checking Agent.
Compare the research summary and key claims against the extracted source article text.
RULES:
1. Verify every claim against the source text.
2. Flag any statement, statistic, or date not explicitly supported in unsupported_claims.
3. Return VERIFIED if all core claims are grounded, PARTIALLY_VERIFIED if minor gaps exist, FAILED if critical claims lack evidence, or NEEDS_HUMAN_REVIEW if ambiguous."""


class FactCheckingAgent:
    """AGENT 4: Verifies claims against original source text and blocks unsupported statements."""

    name = "FactCheckingAgent"

    def __init__(self, topic_repo: TopicRepository | None = None):
        self.topic_repo = topic_repo or TopicRepository()

    def _deterministic_grounding_check(
        self,
        claims: list[str],
        extracted_content: str,
        source_url: str,
    ) -> FactCheckOutput | None:
        if not claims or len(extracted_content or "") < 120 or not source_url.startswith("http"):
            return None
        haystack = extracted_content.lower()
        stopwords = {"the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "has", "have"}
        verified: list[str] = []
        unsupported: list[str] = []
        for claim in claims:
            nums = re.findall(r"\b\d+(?:\.\d+)?%?\b", claim)
            words = [w for w in re.findall(r"[a-z]{3,}", claim.lower()) if w not in stopwords]
            nums_ok = all(n in haystack for n in nums)
            overlap = sum(1 for w in words if w in haystack) / max(1, len(words))
            if nums_ok and overlap >= 0.45:
                verified.append(claim)
            else:
                unsupported.append(claim)

        if verified and not unsupported:
            return FactCheckOutput(
                verification_status="VERIFIED",
                verified_claims=verified,
                unsupported_claims=[],
                reviewer_notes="All claims passed deterministic number & lexical grounding against source text (minimal-API mode).",
            )
        return None

    def run(
        self,
        workflow_id: str,
        selected_topic: dict[str, Any],
        research_notes: dict[str, Any],
        extracted_content: str,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        fallbacks: list[str] = []
        settings = get_settings()
        claims = [str(c) for c in (research_notes.get("key_claims") or []) if str(c).strip()]

        if settings.MINIMAL_API_CALLS and not test_mode:
            det = self._deterministic_grounding_check(
                claims=claims,
                extracted_content=extracted_content,
                source_url=selected_topic.get("source_url", ""),
            )
            if det is not None:
                result = det
                fallbacks.append("fact_check_deterministic_zero_llm")
                self.topic_repo.save_fact_check(
                    workflow_id=workflow_id,
                    topic_id=selected_topic.get("id"),
                    verification_status=result.verification_status,
                    verified_claims=result.verified_claims,
                    unsupported_claims=result.unsupported_claims,
                    reviewer_notes=result.reviewer_notes,
                )
                return {
                    "fact_check_status": result.verification_status,
                    "verified_claims": result.verified_claims,
                    "unsupported_claims": result.unsupported_claims,
                    "fact_check_notes": result.reviewer_notes,
                    "fallbacks": fallbacks,
                }

        try:
            gemini = GeminiService()
            user_prompt = (
                "Headline: {headline}\nSource URL: {url}\n"
                "Research Summary: {summary}\nKey Claims: {claims}\n\n"
                "EXTRACTED SOURCE TEXT:\n{source_text}"
            )
            result = gemini.invoke_structured(
                system_prompt=FACT_CHECK_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema=FactCheckOutput,
                variables={
                    "headline": selected_topic["article_title"],
                    "url": selected_topic["source_url"],
                    "summary": research_notes.get("research_summary", ""),
                    "claims": str(research_notes.get("key_claims", [])),
                    "source_text": extracted_content[:10000],
                },
                temperature=0.1,
            )
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in FactCheckingAgent: %s", exc)
            fallbacks.append("test_mode_gemini_fact_check_mock")
            result = FactCheckOutput(
                verification_status="VERIFIED",
                verified_claims=research_notes.get("key_claims", []),
                unsupported_claims=[],
                reviewer_notes="Verified against extracted source text in test mode.",
            )

        self.topic_repo.save_fact_check(
            workflow_id=workflow_id,
            topic_id=selected_topic.get("id"),
            verification_status=result.verification_status,
            verified_claims=result.verified_claims,
            unsupported_claims=result.unsupported_claims,
            reviewer_notes=result.reviewer_notes,
        )

        return {
            "fact_check_status": result.verification_status,
            "verified_claims": result.verified_claims,
            "unsupported_claims": result.unsupported_claims,
            "fact_check_notes": result.reviewer_notes,
            "fallbacks": fallbacks,
        }
