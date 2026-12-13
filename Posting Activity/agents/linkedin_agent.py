from __future__ import annotations

import hashlib
import logging
import re
from typing import Any, Optional

from pydantic import BaseModel, Field

from agents.orchestrator import BrainManagerAgent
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
        "id": "two_para_link",
        "label": "Two Paragraphs + Inline Link",
        "guidance": (
            "Write strictly 2 concise, thoughtful paragraphs: paragraph 1 summarizes what happened cleanly; "
            "paragraph 2 explains the engineering or business impact. Keep conclusion blank or integrate into paragraph 2."
        ),
    },
    {
        "id": "one_para_question_link",
        "label": "Single Paragraph + Open Question + Link",
        "guidance": (
            "Write ONE tight, high-signal paragraph combining context and takeaway, then write one sharp "
            "question for peers in `conclusion`. Short, punchy, native LinkedIn feel."
        ),
    },
    {
        "id": "question_first_bullets",
        "label": "Question Hook + 3 Bullet Takeaways",
        "guidance": (
            "Open with a sharp industry question in `conclusion`, follow with a 1-sentence setup in `opening_hook`, "
            "and place 3 crisp factual bullets in `key_points`."
        ),
    },
    {
        "id": "link_mid_analysis",
        "label": "Headline + Early Link + Engineering Deep Dive",
        "guidance": (
            "Write a bold 1-sentence opening hook, then explain the technical details (`explanation`) and practical "
            "trade-offs (`insight`) so readers see the source link right after the announcement hook."
        ),
    },
    {
        "id": "numbered_playbook",
        "label": "Numbered Builder Checklist + Link + Question",
        "guidance": (
            "Lead with a practical observation, explain briefly, and distill 3 concrete numbered action items "
            "for AI teams inside `key_points`."
        ),
    },
    {
        "id": "contrarian_shift",
        "label": "Assumption vs Verified Evidence",
        "guidance": (
            "Challenge a common industry assumption in `opening_hook`, contrast with the verified facts in `explanation`, "
            "and share one grounded industry shift in `insight`."
        ),
    },
    {
        "id": "micro_note",
        "label": "Short Native Micro-Note + Link + Question",
        "guidance": (
            "Write a super clean, ultra-concise 2-sentence editorial note (`opening_hook` + `insight`) with a crisp "
            "discussion prompt in `conclusion`."
        ),
    },
    {
        "id": "signal_briefing",
        "label": "Signal / Impact / Bottom Line Brief",
        "guidance": (
            "Distill the news into Signal (`opening_hook`), Impact (`explanation`), and Bottom line (`insight`) in crisp "
            "executive phrasing."
        ),
    },
]


def select_linkedin_template(workflow_id: str, template_override: Optional[str] = None) -> dict[str, str]:
    return BrainManagerAgent().pick_fresh_linkedin_template(
        workflow_id=workflow_id,
        available_templates=LINKEDIN_TEMPLATES,
        template_override=template_override,
    )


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
    source_name: str,
    tags: list[str],
) -> str:
    hook = _strip_emojis(parsed.opening_hook)
    explanation = _strip_emojis(parsed.explanation)
    insight = _strip_emojis(parsed.insight)
    conclusion = _strip_emojis(parsed.conclusion)
    tag_line = " ".join(tags)
    points = [_strip_emojis(p).lstrip("-•*0123456789. ") for p in (parsed.key_points or []) if _strip_emojis(p)][:3]
    if not points and insight:
        points = [s.strip() for s in re.split(r"(?<=[.!?])\s+", insight) if s.strip()][:3]

    if template_id == "two_para_link":
        sections = [
            f"{hook} {explanation}".strip(),
            insight,
            f"Full report ({source_name}): {url}",
            tag_line,
        ]
    elif template_id == "one_para_question_link":
        sections = [
            f"{hook} {explanation} {insight}".strip(),
            conclusion,
            f"{url}\n\n{tag_line}",
        ]
    elif template_id == "question_first_bullets":
        bullets = "\n".join(f"- {p}" for p in points) if points else f"- {insight}"
        sections = [
            conclusion or hook,
            f"{hook}\n\n{bullets}",
            f"Details via {source_name}: {url}",
            tag_line,
        ]
    elif template_id == "link_mid_analysis":
        sections = [
            hook,
            f"Announcement ({source_name}): {url}",
            f"Why it matters:\n{explanation}\n\n{insight}",
            f"{conclusion}\n\n{tag_line}" if conclusion else tag_line,
        ]
    elif template_id == "numbered_playbook":
        numbered = "\n".join(f"{i}. {p}" for i, p in enumerate(points, start=1)) if points else f"1. {insight}"
        sections = [
            hook,
            explanation,
            f"What AI teams should watch:\n{numbered}",
            f"{conclusion} ({url})" if conclusion else url,
            tag_line,
        ]
    elif template_id == "contrarian_shift":
        sections = [
            hook,
            f"What the verified details show ({url}):\n{explanation}",
            f"{insight}\n\n{conclusion}".strip(),
            tag_line,
        ]
    elif template_id == "micro_note":
        sections = [
            hook,
            f"{insight} — {source_name} ({url})",
            conclusion,
            tag_line,
        ]
    elif template_id == "signal_briefing":
        sections = [
            f"Signal: {hook}",
            f"Impact: {explanation}",
            f"Bottom line: {insight}",
            f"Read more: {url} | {tag_line}",
        ]
    else:
        sections = [hook, explanation, insight, f"{conclusion} {url}".strip(), tag_line]

    return "\n\n".join(s for s in sections if s)


LINKEDIN_SYSTEM_PROMPT = """You are a senior LinkedIn technology writer crafting original posts from verified AI research.
RULES:
1. Follow the requested Editorial Template strictly for structure, tone, and pacing so posts do NOT look repetitive.
2. Natural, human-like professional writing. No emojis. No buzzword fluff, hype, or clickbait.
3. Ground every claim strictly in verified claims and research summary; never invent metrics.
4. Populate 2-3 concise factual points in key_points and 3-5 relevant hashtags."""


class LinkedInContentAgent:
    """AGENT 5: Generates non-repetitive, varied professional LinkedIn content grounded in verified research."""

    name = "LinkedInContentAgent"

    def __init__(
        self,
        content_repo: ContentRepository | None = None,
        brain_manager: BrainManagerAgent | None = None,
    ):
        self.content_repo = content_repo or ContentRepository()
        self.brain = brain_manager or BrainManagerAgent()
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
        source_name = selected_topic.get("source_name") or "Source"
        template = self.brain.pick_fresh_linkedin_template(
            workflow_id=workflow_id,
            available_templates=LINKEDIN_TEMPLATES,
            template_override=template_override,
        )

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
                    "source_name": source_name,
                    "url": url,
                    "summary": research_notes.get("research_summary", ""),
                    "claims": str(verified_claims),
                    "feedback": revision_feedback or "None",
                },
                temperature=0.45,
            )
        except Exception as exc:
            if not test_mode:
                raise
            logger.warning("Test mode fallback in LinkedInContentAgent: %s", exc)
            fallbacks.append("test_mode_gemini_linkedin_mock")
            parsed = LinkedInPostOutput(
                post_title=selected_topic["article_title"],
                opening_hook=f"A noteworthy engineering development from {source_name}: {selected_topic['article_title']}.",
                explanation=research_notes.get("research_summary", selected_topic["article_title"]),
                key_points=[
                    f"Reported by {source_name} with primary source attribution.",
                    "Requires reproducible evaluation against production workloads.",
                    "Demonstrates practical engineering trade-offs over hype.",
                ],
                insight="For AI engineering teams, verified source grounding and reproducible benchmarks remain critical before adopting new tooling in production.",
                conclusion="How is your team evaluating these developments in practice?",
                hashtags=["#ArtificialIntelligence", "#AIEngineering", "#TechNews"],
            )

        tags = [t if t.startswith("#") else f"#{t}" for t in parsed.hashtags][:5] or ["#AI", "#TechNews"]
        full_post = _format_linkedin_post(parsed, template["id"], url, source_name, tags)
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
            image_metadata={"template_style": template["id"]},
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
