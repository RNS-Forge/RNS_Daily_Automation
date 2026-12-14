from __future__ import annotations

import logging
import re
from difflib import SequenceMatcher
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

from config.settings import get_settings
from repositories.topic_repository import TopicRepository

logger = logging.getLogger(__name__)

# Common English + broad domain words excluded when comparing story similarity
TOPIC_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "over", "new",
    "how", "are", "your", "you", "why", "what", "when", "where", "who", "its",
    "has", "have", "had", "was", "were", "will", "can", "now", "about", "more",
    "than", "after", "before", "using", "via", "announced", "announces", "release",
    "releases", "released", "launch", "launches", "launched", "update", "updates",
    "artificial", "intelligence", "model", "models", "system", "systems", "tool",
    "tools", "tech", "news", "blog", "paper", "research", "company", "adoption",
}


def normalize_url(url: str) -> str:
    """Strip tracking query params, fragments, and trailing slashes for exact URL dedup."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    clean_path = parsed.path.rstrip("/") or "/"
    return urlunparse((parsed.scheme.lower(), parsed.netloc.lower(), clean_path, "", "", ""))


def normalize_title(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (title or "").lower())).strip()


def extract_topic_tokens(text: str) -> set[str]:
    cleaned = normalize_title(text)
    return {tok for tok in cleaned.split() if len(tok) >= 3 and tok not in TOPIC_STOPWORDS}


def compute_duplicate_ratio(text_a: str, text_b: str) -> float:
    """
    Compute duplicate similarity in [0.0, 1.0] between two topics or post bodies.
    Uses distinctive non-stopword overlap plus normalized sequence ratio.
    """
    norm_a = normalize_title(text_a)
    norm_b = normalize_title(text_b)
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0

    tokens_a = extract_topic_tokens(norm_a)
    tokens_b = extract_topic_tokens(norm_b)
    token_ratio = 0.0
    if tokens_a and tokens_b:
        shared = tokens_a & tokens_b
        jaccard = len(shared) / max(1, len(tokens_a | tokens_b))
        containment = len(shared) / max(1, min(len(tokens_a), len(tokens_b)))
        # Single-word overlap on tiny 2-word titles shouldn't exceed 50% unless Jaccard agrees or sequence aligns
        if len(shared) >= 2:
            token_ratio = max(jaccard, containment)
        else:
            token_ratio = jaccard

    seq_ratio = SequenceMatcher(None, norm_a, norm_b).ratio()
    return round(max(token_ratio, seq_ratio), 3)


def topics_are_related(
    title_a: str,
    title_b: str,
    threshold: Optional[float] = None,
) -> tuple[bool, float]:
    """
    Return (is_duplicate, similarity).
    With default DUPLICATE_SIMILARITY_THRESHOLD=0.99, ONLY 100% identical topics/posts
    are blocked; anything less than 100% duplicate is allowed.
    """
    thr = float(threshold if threshold is not None else getattr(get_settings(), "DUPLICATE_SIMILARITY_THRESHOLD", 0.99))
    sim = compute_duplicate_ratio(title_a, title_b)
    return sim >= thr, sim


class DBManagerAgent:
    """
    Database governance agent: prevents exact duplicate topics/posts permanently
    and enforces a N-day cooldown (default 2 days) before posting related stories.
    """

    name = "DBManagerAgent"

    def __init__(self, topic_repo: Optional[TopicRepository] = None):
        self.topic_repo = topic_repo or TopicRepository()

    def load_memory(self, cooldown_days: Optional[int] = None) -> dict[str, Any]:
        days = cooldown_days if cooldown_days is not None else get_settings().RELATED_TOPIC_COOLDOWN_DAYS
        all_urls: set[str] = set()
        all_titles: set[str] = set()
        all_fps: set[str] = set()
        recent_items: list[dict[str, Any]] = []
        recent_templates: list[str] = []

        try:
            fps = self.topic_repo.existing_fingerprints()
            if isinstance(fps, set):
                all_fps.update(fps)
        except Exception as exc:
            logger.debug("DBManagerAgent existing_fingerprints skipped: %s", exc)

        try:
            processed = self.topic_repo.get_processed_topic_keys()
            if isinstance(processed, list):
                for row in processed:
                    if not isinstance(row, dict):
                        continue
                    if row.get("content_fingerprint"):
                        all_fps.add(str(row["content_fingerprint"]))
                    u = normalize_url(str(row.get("source_url") or ""))
                    if u:
                        all_urls.add(u)
                    t = normalize_title(str(row.get("article_title") or ""))
                    if t:
                        all_titles.add(t)
        except Exception as exc:
            logger.debug("DBManagerAgent get_processed_topic_keys skipped: %s", exc)

        try:
            recent = self.topic_repo.get_recent_topics_within_days(days=days)
            if isinstance(recent, list):
                recent_items = [r for r in recent if isinstance(r, dict) and r.get("article_title")]
        except Exception as exc:
            logger.debug("DBManagerAgent get_recent_topics_within_days skipped: %s", exc)

        try:
            tmpls = self.topic_repo.get_recent_linkedin_templates(limit=5)
            if isinstance(tmpls, list):
                recent_templates = [str(x) for x in tmpls]
        except Exception as exc:
            logger.debug("DBManagerAgent get_recent_linkedin_templates skipped: %s", exc)

        return {
            "cooldown_days": days,
            "all_fingerprints": all_fps,
            "all_urls": all_urls,
            "all_titles": all_titles,
            "recent_items": recent_items,
            "recent_templates": recent_templates,
        }

    def check_candidate(
        self,
        candidate: dict[str, Any],
        memory: dict[str, Any],
    ) -> tuple[bool, str]:
        title = str(candidate.get("article_title") or candidate.get("topic") or "")
        url = normalize_url(str(candidate.get("source_url") or ""))
        fp = str(candidate.get("content_fingerprint") or "")
        norm_title = normalize_title(title)

        if fp and fp in memory.get("all_fingerprints", set()):
            return False, "EXACT_DUPLICATE_FINGERPRINT"
        if url and url in memory.get("all_urls", set()):
            return False, "EXACT_DUPLICATE_URL"
        if norm_title and norm_title in memory.get("all_titles", set()):
            return False, "EXACT_DUPLICATE_TITLE"

        days = int(memory.get("cooldown_days", 2))
        thr = float(getattr(get_settings(), "DUPLICATE_SIMILARITY_THRESHOLD", 0.99))
        if thr < 0.99:
            for prev in memory.get("recent_items", []):
                prev_title = str(prev.get("article_title") or "")
                is_dup, score = topics_are_related(title, prev_title, threshold=thr)
                if is_dup:
                    pct = int(round(score * 100))
                    return False, f"DUPLICATE_{days}D (dup={pct}%, prev='{prev_title[:55]}')"

        return True, "ELIGIBLE"

    def check_post_duplicate(
        self,
        post_text: str,
        previous_posts: list[str],
        threshold: Optional[float] = None,
    ) -> tuple[bool, float, str]:
        """Return (is_blocked, max_similarity, reason). Blocks ONLY if 100% same (>= threshold, default 0.99)."""
        thr = float(threshold if threshold is not None else getattr(get_settings(), "DUPLICATE_SIMILARITY_THRESHOLD", 0.99))
        best_sim = 0.0
        best_prev = ""
        norm_new = normalize_title(post_text)
        for prev in previous_posts or []:
            if norm_new and norm_new == normalize_title(prev):
                return True, 1.0, f"Post is 100% identical to an already published post ('{prev[:70]}...'); blocking publish."
            sim = compute_duplicate_ratio(post_text, prev)
            if sim > best_sim:
                best_sim = sim
                best_prev = prev[:70]
        if best_sim >= thr:
            pct = int(round(best_sim * 100))
            return True, best_sim, f"Post is {pct}% duplicate of previous post '{best_prev}...'; blocking publish."
        return False, best_sim, "OK"

    def filter_eligible_candidates(
        self,
        candidates: list[dict[str, Any]],
        cooldown_days: Optional[int] = None,
        allow_within_batch_related: bool = True,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        memory = self.load_memory(cooldown_days=cooldown_days)
        eligible: list[dict[str, Any]] = []
        skipped: list[str] = []
        batch_titles: list[str] = []

        for cand in sorted(candidates, key=lambda x: float(x.get("topic_score", 0.0)), reverse=True):
            ok, reason = self.check_candidate(cand, memory)
            if not ok:
                skipped.append(f"{reason}: {str(cand.get('article_title', ''))[:50]}")
                continue

            if not allow_within_batch_related:
                title = str(cand.get("article_title") or cand.get("topic") or "")
                if any(topics_are_related(title, prev_t)[0] for prev_t in batch_titles):
                    skipped.append(f"WITHIN_BATCH_RELATED: {title[:50]}")
                    continue
                batch_titles.append(title)

            eligible.append(cand)

        return eligible, skipped
