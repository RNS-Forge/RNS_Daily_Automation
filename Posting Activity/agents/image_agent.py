from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from agents.image_search_pipeline import ImageSearchManager
from config.settings import get_settings
from repositories.content_repository import ContentRepository
from services.gemini_service import GeminiService
from services.storage_service import StorageService
from tools.image_tools import create_image_asset, validate_image_file

logger = logging.getLogger(__name__)


class ImagePromptPlan(BaseModel):
    visual_prompt: str = Field(
        ...,
        description="Detailed, vivid prompt for AI image generation matching the topic, no text inside image",
    )
    category_badge: str = Field(default="AI BRIEFING")
    visual_headline: str
    sublabel: str
    accent_terms: list[str] = Field(default_factory=list)
    theme_name: str = Field(default="neural_navy")


IMAGE_SYSTEM_PROMPT = """You are an editorial technology art director.
Create a detailed, photorealistic or clean 3D editorial illustration prompt matching the topic and social content.
Also provide concise fallback metadata (category_badge, visual_headline, sublabel, accent_terms, theme_name from neural_navy/deep_slate/emerald_compute)."""


class ImageCreationAgent:
    """
    AGENT 7: Sources or creates a verified image for the post.
    Supports:
      - browser_search (ImageSearchManager -> ImageFinder -> ImageChecker -> ImageMatcher)
      - editorial_pillow (local CPU fallback)
      - gemini_image / gemini_chat_assisted
    """

    name = "ImageCreationAgent"

    def __init__(
        self,
        content_repo: ContentRepository | None = None,
        storage_service: StorageService | None = None,
    ):
        self.content_repo = content_repo or ContentRepository()
        self.storage_service = storage_service or StorageService()
        self.settings = get_settings()

    def prepare_prompt(
        self,
        selected_topic: dict[str, Any],
        research_notes: dict[str, Any],
        test_mode: bool = False,
    ) -> tuple[ImagePromptPlan, list[str]]:
        fallbacks: list[str] = []
        headline = selected_topic["article_title"]
        summary = research_notes.get("research_summary", headline)

        try:
            gemini = GeminiService()
            plan = gemini.invoke_structured(
                system_prompt=IMAGE_SYSTEM_PROMPT,
                user_prompt="Topic: {headline}\nSummary: {summary}",
                schema=ImagePromptPlan,
                variables={"headline": headline, "summary": summary[:1000]},
                temperature=0.35,
            )
            return plan, fallbacks
        except Exception as exc:
            if not test_mode and self.settings.IMAGE_PROVIDER == "gemini_image":
                raise
            fallbacks.append("image_art_direction_deterministic_fallback")
            plan = ImagePromptPlan(
                visual_prompt=(
                    f"Clean minimalist dark-mode editorial technology illustration representing '{headline}'. "
                    f"Context: {summary[:220]}. Sleek lighting, subtle cyan and indigo accents, 16:9 composition, no text."
                ),
                category_badge="AI BRIEFING",
                visual_headline=headline[:90],
                sublabel=summary[:115],
                accent_terms=["AI Research", selected_topic.get("source_name", "Tech")],
                theme_name="neural_navy",
            )
            return plan, fallbacks

    def finalize_asset(
        self,
        workflow_id: str,
        prompt_used: str,
        local_path: Path,
        provider: str,
        fallbacks: list[str],
        status_override: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        w, h = validate_image_file(local_path)
        stored = self.storage_service.store_image(local_path, workflow_id=workflow_id)
        metadata = {
            **stored,
            "width": w,
            "height": h,
            "provider": provider,
            "prompt": prompt_used,
            **(extra_metadata or {}),
        }
        status = status_override or (
            "FALLBACK_USED" if any("fallback" in f for f in fallbacks) else "GENERATED"
        )
        self.content_repo.save_image_asset(
            workflow_id=workflow_id,
            filename=stored["filename"],
            storage_path=stored["storage_path"],
            storage_backend=stored["storage_backend"],
            file_type=stored["file_type"],
            file_size=stored["file_size"],
            width=w,
            height=h,
            generation_provider=provider,
            generation_status=status,
            prompt_used=prompt_used,
        )
        self.content_repo.attach_image_to_content(
            workflow_id=workflow_id,
            image_path=stored["local_path"],
            image_metadata=metadata,
        )
        return {
            "image_path": stored["local_path"],
            "image_metadata": metadata,
            "image_status": status,
            "fallbacks": fallbacks,
        }

    def run(
        self,
        workflow_id: str,
        selected_topic: dict[str, Any],
        research_notes: dict[str, Any],
        test_mode: bool = False,
        plan: ImagePromptPlan | None = None,
        provider_override: str | None = None,
        fallbacks: list[str] | None = None,
    ) -> dict[str, Any]:
        prep_fallbacks = list(fallbacks or [])
        headline = selected_topic["article_title"]
        summary = research_notes.get("research_summary", headline)
        primary = (provider_override or self.settings.IMAGE_PROVIDER or "google_search").lower()

        if primary in ("google_search", "browser_search"):
            try:
                res = ImageSearchManager().run(
                    workflow_id=workflow_id,
                    source_url=selected_topic.get("source_url", ""),
                    headline=headline,
                    summary=summary,
                    test_mode=test_mode,
                )
                return self.finalize_asset(
                    workflow_id=workflow_id,
                    prompt_used=f"Google Image queries: {res['queries']} | Match: {res['match_reason']}",
                    local_path=res["local_path"],
                    provider=res.get("provider", "google_image_search"),
                    fallbacks=prep_fallbacks,
                    status_override="GENERATED",
                    extra_metadata={
                        "source_image_url": res["source_image_url"],
                        "origin": res["origin"],
                        "match_score": res["match_score"],
                        "match_reason": res["match_reason"],
                    },
                )
            except Exception as exc:
                logger.warning("Google image search failed (%s).", exc)
                prep_fallbacks.append(f"google_search_failed:{exc}")
                if not self.settings.ALLOW_GENERATED_IMAGES or (self.settings.IMAGE_FALLBACK_PROVIDER or "none").lower() in ("", "none"):
                    if self.settings.ALLOW_TEXT_ONLY_IF_IMAGE_FAILS:
                        prep_fallbacks.append("text_only_no_generated_image")
                        return {
                            "image_path": None,
                            "image_metadata": {"error": str(exc)},
                            "image_status": "SKIPPED_NO_MATCH",
                            "fallbacks": prep_fallbacks,
                        }
                    raise RuntimeError(f"IMAGE_SEARCH_FAILED: {exc}") from exc
                primary = self.settings.IMAGE_FALLBACK_PROVIDER

        if plan is None:
            plan, extra_fb = self.prepare_prompt(selected_topic, research_notes, test_mode=test_mode)
            prep_fallbacks.extend(extra_fb)

        if primary == "gemini_chat_assisted":
            primary = self.settings.IMAGE_FALLBACK_PROVIDER or "editorial_pillow"
        fallback_provider = self.settings.IMAGE_FALLBACK_PROVIDER or "editorial_pillow"

        last_err: Exception | None = None
        asset = None

        for idx, prov in enumerate([primary, primary, fallback_provider]):
            if idx == 2 and prov == primary:
                continue
            try:
                asset = create_image_asset(
                    workflow_id=workflow_id,
                    prompt=plan.visual_prompt,
                    headline=plan.visual_headline,
                    sublabel=plan.sublabel,
                    category_badge=plan.category_badge,
                    source_name=selected_topic.get("source_name", "AI Source"),
                    accent_terms=plan.accent_terms,
                    theme_name=plan.theme_name,
                    provider_override=prov,
                )
                if idx == 1:
                    prep_fallbacks.append(f"image_retry_succeeded:{prov}")
                elif idx == 2:
                    prep_fallbacks.append(f"image_fallback_provider_used:{prov}")
                break
            except Exception as exc:
                last_err = exc
                logger.warning("Image attempt %s (%s) failed: %s", idx + 1, prov, exc)

        if asset is None:
            if self.settings.ALLOW_TEXT_ONLY_IF_IMAGE_FAILS:
                prep_fallbacks.append("text_only_fallback_enabled")
                return {
                    "image_path": None,
                    "image_metadata": {"error": str(last_err)},
                    "image_status": "FAILED",
                    "fallbacks": prep_fallbacks,
                }
            raise RuntimeError(f"IMAGE_GENERATION_FAILED: {last_err}")

        return self.finalize_asset(
            workflow_id=workflow_id,
            prompt_used=plan.visual_prompt,
            local_path=asset["local_path"],
            provider=asset["provider"],
            fallbacks=prep_fallbacks,
        )
