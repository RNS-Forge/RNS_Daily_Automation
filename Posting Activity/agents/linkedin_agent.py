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

EMOJI_PATTERN = re.compile(
    "[\U0001F300-\U0001F9FF\U0001FA00-\U0001FAFF\U00002700-\U000027BF\U00002600-\U000026FF]+",
    flags=re.UNICODE,
)


def _strip_emojis(text: str) -> str:
    return re.sub(r"[ \t]{2,}", " ", EMOJI_PATTERN.sub("", text)).strip()


LINKEDIN_TEMPLATES: list[dict[str, str]] = [
    {
        "id": "executive_briefing",
        "label": "Executive Briefing",
        "guidance": (
            "Write an Executive Briefing. Open with a sharp 1-sentence strategic headline, explain the development in 2-3 "
            "concise sentences, provide 3 crisp single-sentence bullets in key_points, and close with a strategic question."
        ),
    },
    {
        "id": "engineer_deep_dive",
        "label": "Engineering Breakdown",
        "guidance": (
            "Write a Practical Engineering Breakdown for AI builders. Open with a concrete technical bottleneck or shift, "
            "explain how the mechanism/release works in plain technical prose, and highlight real architecture or deployment trade-offs."
        ),
    },
    {
        "id": "contrarian_perspective",
        "label": "Industry Shift Analysis",
        "guidance": (
            "Write an Analytical Industry Perspective. Contrast a common market assumption with what this verified announcement "
            "actually proves, keep the tone calm and evidence-led, and avoid hype."
        ),
    },
    {
        "id": "builder_playbook",
        "label": "Builder Playbook",
        "guidance": (
            "Write an Actionable Adoption Checklist. Frame why the update matters in practice, then distill 3 concrete "
            "watchouts or next steps for product/engineering teams inside key_points."
        ),
    },
    {
        "id": "signal_and_impact",
        "label": "Signal & Impact Note",
        "guidance": (
            "Write a tight Signal-and-Impact Briefing. Lead directly with the verified news fact in the opening line, "
            "keep explanation crisp and factual, and distill a clear one-sentence Bottom Line insight."
        ),
    },
    {
        "id": "concise_editorial_note",
        "label": "Concise Editorial Narrative",
        "guidance": (
            "Write a crisp, human editorial essay in short readable paragraphs without section labels—thoughtful, restrained, "
            "and focused on why the shift matters long term."
        ),
    },
]


def select_linkedin_template(workflow_id: str, template_override: Optional[str] = None) -> dict[str, str]:
    if template_override:
        for tmpl in LINKEDIN_TEMPLATES:
            if tmpl["id"] == template_override:
                return tmpl
    seed = f"{datetime.now(timezone.utc).date().isoformat()}:{workflow_id}"
    idx = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % len(LINKEDIN_TEMPLATES)
    return LINKEDIN_TEMPLATES[idx]


class LinkedInPostOutput(BaseModel):
    post_title: str = Field(..., description="Short editorial title for internal tracking")
    opening_hook: str
    explanation: str
    key_points: list[str] = Field(default_factory=list, description="2-3 concise factual bullets for structured formats")
    insight: str
    conclusion: str
    hashtags: list[str] = Field(default_factory=list)


def _format_linkedin_post(
    parsed: LinkedInPostOutput,
    template_id: str,
    url: str,
    tags: list[str],
) -> str:
    hook = _strip_emojis(parsed.opening_hook)
    explanation = _strip_emojis(parsed.explanation)
    insight = _strip_emojis(parsed.insight)
    conclusion = _strip_emojis(parsed.conclusion)
    points = [_strip_emojis(p).lstrip("-•*0123456789. ") for p in (parsed.key_points or []) if _strip_emojis(p)][:3]
    if not points and insight:
        points = [s.strip() for s in re.split(r"(?<=[.!?])\s+", insight) if s.strip()][:3]

    if template_id == "executive_briefing":
        bullets = "\n".join(f"- {p}" for p in points) if points else f"- {insight}"
        sections = [hook, explanation, f"Key Takeaways:\n{bullets}", conclusion, f"Source: {url}", " ".join(tags)]
    elif template_id == "engineer_deep_dive":
        sections = [
            hook,
            f"What changed:\n{explanation}",
            f"Engineering implications:\n{insight}",
            conclusion,
            f"Reference: {url}",
            " ".join(tags),
        ]
    elif template_id == "contrarian_perspective":
        sections = [
            hook,
            f"What the verified evidence shows:\n{explanation}",
            insight,
            conclusion,
            f"Source: {url}",
            " ".join(tags),
        ]
    elif template_id == "builder_playbook":
        numbered = "\n".join(f"{i}. {p}" for i, p in enumerate(points, start=1)) if points else f"1. {insight}"
        sections = [hook, explanation, f"What AI teams should watch:\n{numbered}", conclusion, f"Read more: {url}", " ".join(tags)]
    elif template_id == "signal_and_impact":
        sections = [hook, explanation, f"Bottom line: {insight} {conclusion}".strip(), f"Source: {url}", " ".join(tags)]
    else:
        sections = [hook, explanation, insight, conclusion, f"Source: {url}", " ".join(tags)]

    return "\n\n".join(s for s in sections if s)


LINKEDIN_SYSTEM_PROMPT = """You are a senior LinkedIn technology writer crafting original posts from verified AI research.
RULES:
1. Follow the requested Editorial Template strictly for structure, tone, and pacing.
2. Natural, human-like professional writing. No emojis. No buzzword fluff, hype, or clickbait.
3. Ground every claim strictly in verified claims and research summary; never invent metrics.
4. Populate 2-3 concise factual bullets in key_points and 3-5 relevant hashtags."""


class LinkedInContentAgent:
    """AGENT 5: Generates varied, professional LinkedIn content grounded in verified research."""

    name = "LinkedInContentAgent"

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
        url = selected_topic["source_url"]
        template = select_linkedin_template(workflow_id, template_override=template_override)

        try:
            gemini = GeminiService()
            user_prompt = (
                "Editorial Template: {template_label}\n"
                "Style Guidance: {template_guidance}\n\n"
                "Topic: {headline}\nSource: {source_name}\nURL: {url}\n"
                "Research Summary: {summary}\nVerified Claims: {claims}\n"
                "Revision Feedback: {feedback}"
            )
            parsed = gemini.invoke_structured(
                system_prompt=LINKEDIN_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                schema=LinkedInPostOutput,
                variables={
                    "template_label": template["label"],
                    "template_guidance": template["guidance"],
                    "headline": selected_topic["article_title"],
                    "source_name": selected_topic["source_name"],
                    "url": url,
                    "summary": research_notes.get("research_summary", ""),
                    "claims": str(verified_claims),
                    "feedback": revision_feedback or "None",
                },
                temperature=0.4,
            )
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in LinkedInContentAgent: %s", exc)
            fallbacks.append("test_mode_gemini_linkedin_mock")
            parsed = LinkedInPostOutput(
                post_title=selected_topic["article_title"],
                opening_hook=f"A noteworthy engineering development from {selected_topic['source_name']}: {selected_topic['article_title']}.",
                explanation=research_notes.get("research_summary", selected_topic["article_title"]),
                key_points=[
                    f"Reported by {selected_topic['source_name']} with primary source attribution.",
                    "Requires reproducible evaluation against production workloads.",
                ],
                insight="For AI engineering teams, verified source grounding and reproducible benchmarks remain critical before adopting new tooling in production.",
                conclusion="How is your team evaluating these developments in practice?",
                hashtags=["#ArtificialIntelligence", "#AIEngineering", "#TechNews"],
            )

        tags = [t if t.startswith("#") else f"#{t}" for t in parsed.hashtags][:5] or ["#AI", "#TechNews"]
        full_post = _format_linkedin_post(parsed, template["id"], url, tags)
        fp = hashlib.sha256(full_post.encode("utf-8")).hexdigest()

        saved = self.content_repo.upsert_generated_content(
            workflow_id=workflow_id,
            topic_id=selected_topic.get("id"),
            platform="linkedin",
            post_title=parsed.post_title,
            post_content=full_post,
            hashtags=tags,
            content_fingerprint=fp,
            content_status="DRAFT",
        )
        out_file = self.settings.generated_content_dir / f"{workflow_id}_linkedin.txt"
        out_file.write_text(full_post, encoding="utf-8")

        return {
            "linkedin_content": {
                "id": str(saved["id"]),
                "post_title": parsed.post_title,
                "post_content": full_post,
                "template_style": template["id"],
                "hashtags": tags,
                "content_fingerprint": fp,
            },
            "fallbacks": fallbacks,
        }
