from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from pydantic import BaseModel, Field

from config.settings import get_settings
from repositories.content_repository import ContentRepository
from services.gemini_service import GeminiService

logger = logging.getLogger(__name__)

X_MAX_CHARS = 280
EMOJI_PATTERN = re.compile(
    "[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF]+",
    flags=re.UNICODE,
)


X_TEMPLATES: list[dict[str, str]] = [
    {"id": "sharp_take", "label": "Sharp Declarative Take", "guidance": "Lead with a direct, high-signal conclusion and concise context."},
    {"id": "data_first", "label": "Fact-First Lead", "guidance": "Open with the most concrete verified fact or shift, then add practical context."},
    {"id": "engineer_note", "label": "Builder Note", "guidance": "Write from a practitioner lens focusing on what engineers/builders actually gain."},
    {"id": "signal_vs_noise", "label": "Signal vs Noise", "guidance": "Frame what actually changed behind the headline without hype."},
    {"id": "question_hook", "label": "Crisp Question Hook", "guidance": "Open with one tight 1-line question and answer it immediately with verified context."},
]


def select_x_template(workflow_id: str, template_override: Optional[str] = None) -> dict[str, str]:
    if template_override:
        for tmpl in X_TEMPLATES:
            if tmpl["id"] == template_override:
                return tmpl
    seed = f"{datetime.now(timezone.utc).date().isoformat()}:x:{workflow_id}"
    idx = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % len(X_TEMPLATES)
    return X_TEMPLATES[idx]


def _enforce_280(text: str, hashtags: list[str]) -> str:
    cleaned = re.sub(r"\s+", " ", EMOJI_PATTERN.sub("", text)).strip()
    if len(cleaned) <= X_MAX_CHARS:
        return cleaned
    tag_suffix = " " + " ".join(hashtags[:2]) if hashtags else ""
    budget = X_MAX_CHARS - len(tag_suffix)
    if budget > 70:
        without_tags = re.sub(r"\s*#[A-Za-z0-9_]+", "", cleaned).strip()
        cand = without_tags[:budget].rsplit(" ", 1)[0].rstrip(",;:-") + "."
        res = f"{cand}{tag_suffix}".strip()
        if len(res) <= X_MAX_CHARS:
            return res
    return cleaned[: X_MAX_CHARS - 1].rsplit(" ", 1)[0].rstrip(",;:-") + "."


class XPostOutput(BaseModel):
    post_text: str = Field(..., description="Standalone concise X post <= 265 chars")
    hashtags: list[str] = Field(default_factory=list)


X_SYSTEM_PROMPT = """You are a concise technology writer crafting an original X (Twitter) post.
RULES:
1. Write a standalone, freshly phrased short post (NEVER truncate a LinkedIn post).
2. Strong opening, clear insight, 1-2 relevant hashtags. No emojis or hype.
3. CRITICAL: Total post_text MUST be <= 265 characters including hashtags."""


class XContentAgent:
    """AGENT 6: Generates standalone, concise platform-native X content."""

    name = "XContentAgent"

    def __init__(self, content_repo: ContentRepository | None = None):
        self.content_repo = content_repo or ContentRepository()
        self.settings = get_settings()

    def run(
        self,
        workflow_id: str,
        selected_topic: dict[str, Any],
        research_notes: dict[str, Any],
        verified_claims: list[str],
        revision_feedback: str = "",
        template_override: Optional[str] = None,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        fallbacks: list[str] = []
        template = select_x_template(workflow_id, template_override=template_override)
        try:
            gemini = GeminiService()
            user_prompt = (
                "Style: {template_label} — {template_guidance}\n"
                "Topic: {headline}\nSource: {source_name}\n"
                "Summary: {summary}\nVerified Claims: {claims}\n"
                "Revision Feedback: {feedback}"
            )
            parsed = gemini.invoke_structured(
                system_prompt=X_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema=XPostOutput,
                variables={
                    "template_label": template["label"],
                    "template_guidance": template["guidance"],
                    "headline": selected_topic["article_title"],
                    "source_name": selected_topic["source_name"],
                    "summary": research_notes.get("research_summary", ""),
                    "claims": str(verified_claims),
                    "feedback": revision_feedback or "None",
                },
                temperature=0.4,
            )
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in XContentAgent: %s", exc)
            fallbacks.append("test_mode_gemini_x_mock")
            short_title = selected_topic["article_title"][:125]
            parsed = XPostOutput(
                post_text=(
                    f"{short_title} — {selected_topic['source_name']} highlights practical "
                    f"AI progress backed by source verification. #AI #Tech"
                ),
                hashtags=["#AI", "#Tech"],
            )

        tags = [t if t.startswith("#") else f"#{t}" for t in parsed.hashtags][:2] or ["#AI"]
        final_x = _enforce_280(parsed.post_text, tags)
        fp = hashlib.sha256(final_x.encode("utf-8")).hexdigest()

        saved = self.content_repo.upsert_generated_content(
            workflow_id=workflow_id,
            topic_id=selected_topic.get("id"),
            platform="x",
            post_title=selected_topic["article_title"][:120],
            post_content=final_x,
            hashtags=tags,
            content_fingerprint=fp,
            content_status="DRAFT",
        )
        out_file = self.settings.generated_content_dir / f"{workflow_id}_x.txt"
        out_file.write_text(final_x, encoding="utf-8")

        return {
            "x_content": {
                "id": str(saved["id"]),
                "post_content": final_x,
                "template_style": template["id"],
                "char_count": len(final_x),
                "hashtags": tags,
                "content_fingerprint": fp,
            },
            "fallbacks": fallbacks,
        }
