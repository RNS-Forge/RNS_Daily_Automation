from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from services.gemini_service import GeminiService

logger = logging.getLogger(__name__)


class QualityReviewOutput(BaseModel):
    review_status: Literal["APPROVED", "NEEDS_REVISION", "REJECTED"]
    revision_target: Optional[Literal["linkedin", "x", "image", "both"]] = None
    review_notes: str = ""
    issues_found: list[str] = Field(default_factory=list)


QUALITY_SYSTEM_PROMPT = """You are an independent Editorial Quality Review Agent.
Review the LinkedIn post, X post, image metadata, source references, and fact-check results.
Check: factual consistency, grammar, readability, relevance, duplicate/copied text, platform suitability, hashtags, image relevance, source attribution, and unsupported claims.
Return APPROVED, NEEDS_REVISION (with revision_target), or REJECTED."""


class QualityReviewAgent:
    """AGENT 8: Independently audits generated posts and image metadata before human approval."""

    name = "QualityReviewAgent"

    def run(
        self,
        selected_topic: dict[str, Any],
        selected_platforms: list[str],
        fact_check_status: str,
        verified_claims: list[str],
        linkedin_content: dict[str, Any],
        x_content: dict[str, Any],
        image_path: Optional[str],
        image_status: str,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        fallbacks: list[str] = []

        # Deterministic pre-checks before LLM audit
        issues: list[str] = []
        revision_target: Optional[str] = None
        if "x" in selected_platforms:
            x_text = (x_content or {}).get("post_content", "")
            if not x_text:
                issues.append("X post content is missing.")
                revision_target = "x"
            elif len(x_text) > 280:
                issues.append(f"X post exceeds 280 chars ({len(x_text)}).")
                revision_target = "x"

        if "linkedin" in selected_platforms:
            li_text = (linkedin_content or {}).get("post_content", "")
            if not li_text or len(li_text) < 80:
                issues.append("LinkedIn post content is missing or too short.")
                revision_target = "both" if revision_target == "x" else "linkedin"
            elif selected_topic["source_url"] not in li_text:
                issues.append("LinkedIn post missing source attribution URL.")
                revision_target = "both" if revision_target == "x" else "linkedin"

        if image_path and not Path(image_path).is_file():
            issues.append("Image path recorded but file missing on disk.")
            revision_target = revision_target or "image"

        if issues:
            return {
                "quality_review_status": "NEEDS_REVISION",
                "revision_target": revision_target,
                "quality_review_notes": "; ".join(issues),
                "fallbacks": fallbacks,
            }

        from config.settings import get_settings

        if get_settings().MINIMAL_API_CALLS:
            return {
                "quality_review_status": "APPROVED",
                "revision_target": None,
                "quality_review_notes": "Passed deterministic quality, attribution, and format checks (minimal-API mode).",
                "fallbacks": fallbacks,
            }

        try:
            gemini = GeminiService()
            user_prompt = (
                "Headline: {headline}\nSource URL: {url}\nFact-Check Status: {fc_status}\n"
                "Verified Claims: {claims}\n\n"
                "LINKEDIN POST:\n{li_post}\n\n"
                "X POST:\n{x_post}\n\n"
                "IMAGE STATUS: {img_status} ({img_path})"
            )
            parsed = gemini.invoke_structured(
                system_prompt=QUALITY_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema=QualityReviewOutput,
                variables={
                    "headline": selected_topic["article_title"],
                    "url": selected_topic["source_url"],
                    "fc_status": fact_check_status,
                    "claims": str(verified_claims),
                    "li_post": (linkedin_content or {}).get("post_content", "N/A"),
                    "x_post": (x_content or {}).get("post_content", "N/A"),
                    "img_status": image_status,
                    "img_path": image_path or "None",
                },
                temperature=0.1,
            )
            return {
                "quality_review_status": parsed.review_status,
                "revision_target": parsed.revision_target,
                "quality_review_notes": parsed.review_notes,
                "fallbacks": fallbacks,
            }
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in QualityReviewAgent: %s", exc)
            fallbacks.append("test_mode_gemini_quality_mock")
            return {
                "quality_review_status": "APPROVED",
                "revision_target": None,
                "quality_review_notes": "Passed deterministic checks and test-mode quality audit.",
                "fallbacks": fallbacks,
            }
