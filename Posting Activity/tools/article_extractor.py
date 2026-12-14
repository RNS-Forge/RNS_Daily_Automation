from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from config.sources import SourceSpec

AI_CORE_KEYWORDS = {
    "ai": 3,
    "artificial intelligence": 4,
    "llm": 4,
    "large language model": 4,
    "generative ai": 4,
    "machine learning": 3,
    "deep learning": 3,
    "neural": 2,
    "transformer": 3,
    "agent": 3,
    "agentic": 4,
    "multimodal": 3,
    "reasoning": 3,
    "openai": 3,
    "anthropic": 3,
    "claude": 3,
    "gemini": 3,
    "deepmind": 3,
    "hugging face": 3,
    "huggingface": 3,
    "mistral": 3,
    "llama": 3,
    "qwen": 3,
    "deepseek": 3,
    "gpt": 3,
    "diffusion": 3,
    "inference": 3,
    "fine-tuning": 3,
    "rag": 3,
    "benchmark": 2,
    "open-source": 2,
    "open weights": 3,
    "robotics": 2,
    "paper": 2,
    "model": 1,
}

USEFULNESS_KEYWORDS = (
    "release",
    "launch",
    "introduce",
    "open-source",
    "open source",
    "open weights",
    "benchmark",
    "research",
    "paper",
    "sdk",
    "api",
    "framework",
    "tool",
    "guide",
    "architecture",
    "agent",
    "evaluation",
    "safety",
)

SKIP_URL_PATTERNS = (
    "/tag/",
    "/tags/",
    "/topic/",
    "/newsletter",
    "/podcast",
    "/video",
    "/author/",
    "/category/",
    "/about",
    "/contact",
    "/privacy",
    "/terms",
    "/login",
    "/signup",
    "/subscribe",
    "/pricing",
    "/careers",
    "/jobs",
    "mailto:",
    "javascript:",
    "#",
)

TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "ref",
    "fbclid",
    "gclid",
}


@dataclass
class ExtractedTopicCandidate:
    topic: str
    article_title: str
    source_url: str
    source_name: str
    published_at: Optional[datetime]
    topic_score: float
    content_fingerprint: str
    raw_snippet: str


def canonicalize_url(raw_url: str) -> str:
    parsed = urlparse(raw_url.strip())
    clean_query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse(
        (
            parsed.scheme.lower() or "https",
            parsed.netloc.lower(),
            path,
            "",
            urlencode(clean_query),
            "",
        )
    )


def compute_fingerprint(url: str, title: str) -> str:
    norm_title = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", "", title.lower())).strip()
    canon_url = canonicalize_url(url)
    return hashlib.sha256(f"{canon_url}|{norm_title}".encode("utf-8")).hexdigest()


def parse_date_flexible(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%d", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text[:30], fmt).replace(tzinfo=timezone.utc)
        except Exception:
            continue
    return None


def score_candidate(
    title: str,
    snippet: str,
    published_at: Optional[datetime],
    priority: int = 10,
) -> float:
    combined = f"{title} {snippet}".lower()
    raw_rel = sum(
        w for kw, w in AI_CORE_KEYWORDS.items() if re.search(rf"\b{re.escape(kw)}\b", combined)
    )
    relevance = min(100.0, 25.0 + raw_rel * 7.5 + min(priority, 15))
    if raw_rel == 0:
        relevance = max(10.0, relevance - 25.0)

    recency = 55.0
    if published_at is not None:
        age_hours = max(0.0, (datetime.now(timezone.utc) - published_at).total_seconds() / 3600.0)
        if age_hours <= 24:
            recency = 98.0
        elif age_hours <= 48:
            recency = 90.0
        elif age_hours <= 72:
            recency = 82.0
        elif age_hours <= 168:
            recency = 68.0
        else:
            recency = max(25.0, 60.0 - (age_hours / 24.0))

    use_hits = sum(1 for kw in USEFULNESS_KEYWORDS if kw in combined)
    usefulness = min(100.0, 35.0 + use_hits * 11.0 + min(20.0, len(snippet) / 15.0))
    return round(0.45 * relevance + 0.30 * recency + 0.25 * usefulness, 2)


def _is_valid_url(url: str, base_url: str, allow_external: bool = False) -> bool:
    lower = url.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return False
    if any(p in lower for p in SKIP_URL_PATTERNS):
        return False
    base_host = urlparse(base_url).netloc.lower().lstrip("www.")
    target_host = urlparse(url).netloc.lower().lstrip("www.")
    if not allow_external and base_host and target_host != base_host:
        return False
    return canonicalize_url(url) != canonicalize_url(base_url)


def extract_candidates(
    html: str,
    final_url: str,
    source: SourceSpec,
    max_items: int = 6,
) -> list[ExtractedTopicCandidate]:
    stripped = html.lstrip()
    if stripped.startswith("<?xml") or "<rss" in stripped[:400] or "<feed" in stripped[:400]:
        return _extract_rss(html, source, max_items)

    if source.source_type == "hn" or "news.ycombinator.com" in final_url:
        return _extract_hn(html, source, max_items)

    soup = BeautifulSoup(html, "lxml")
    candidates: list[ExtractedTopicCandidate] = []
    seen: set[str] = set()

    containers = soup.select("article, [class*='post'], [class*='card'], [class*='story']")
    for box in containers:
        heading = box.find(["h1", "h2", "h3", "h4"])
        anchor = heading.find("a", href=True) if heading else box.find("a", href=True)
        if not anchor:
            continue
        full_url = urljoin(final_url, anchor.get("href", "").strip())
        if not _is_valid_url(full_url, final_url):
            continue
        canon = canonicalize_url(full_url)
        if canon in seen:
            continue

        title = (heading.get_text(" ", strip=True) if heading else anchor.get_text(" ", strip=True)).strip()
        if len(title) < 16 or len(title) > 260:
            continue

        time_el = box.find("time")
        pub_str = (time_el.get("datetime") or time_el.get_text(" ", strip=True)) if time_el else None
        pub_dt = parse_date_flexible(pub_str)
        p_el = box.find("p")
        snippet = p_el.get_text(" ", strip=True)[:350] if p_el else ""

        seen.add(canon)
        candidates.append(
            ExtractedTopicCandidate(
                topic=title,
                article_title=title,
                source_url=canon,
                source_name=source.name,
                published_at=pub_dt,
                topic_score=score_candidate(title, snippet, pub_dt, source.priority),
                content_fingerprint=compute_fingerprint(canon, title),
                raw_snippet=snippet,
            )
        )
        if len(candidates) >= max_items:
            return candidates

    main_area = soup.find("main") or soup
    for anchor in main_area.find_all("a", href=True):
        full_url = urljoin(final_url, anchor.get("href", "").strip())
        if not _is_valid_url(full_url, final_url):
            continue
        canon = canonicalize_url(full_url)
        if canon in seen:
            continue

        heading = anchor.find(["h1", "h2", "h3", "h4"])
        title = (heading.get_text(" ", strip=True) if heading else anchor.get_text(" ", strip=True)).strip()
        if len(title) < 20 or len(title) > 260 or len(title.split()) < 4:
            continue

        parent = anchor.find_parent(["div", "li", "section"])
        time_el = parent.find("time") if parent else None
        pub_str = (time_el.get("datetime") or time_el.get_text(" ", strip=True)) if time_el else None
        pub_dt = parse_date_flexible(pub_str)
        p_el = parent.find("p") if parent else None
        snippet = p_el.get_text(" ", strip=True)[:350] if p_el else ""

        seen.add(canon)
        candidates.append(
            ExtractedTopicCandidate(
                topic=title,
                article_title=title,
                source_url=canon,
                source_name=source.name,
                published_at=pub_dt,
                topic_score=score_candidate(title, snippet, pub_dt, source.priority),
                content_fingerprint=compute_fingerprint(canon, title),
                raw_snippet=snippet,
            )
        )
        if len(candidates) >= max_items:
            break

    return candidates


def _extract_hn(html: str, source: SourceSpec, max_items: int) -> list[ExtractedTopicCandidate]:
    soup = BeautifulSoup(html, "lxml")
    out: list[ExtractedTopicCandidate] = []
    for row in soup.select("tr.athing"):
        link = row.select_one("span.titleline > a")
        if not link:
            continue
        title = link.get_text(" ", strip=True)
        full_url = urljoin(source.url, link.get("href", ""))
        if not full_url.startswith("http"):
            continue
        score = score_candidate(title, "", None, source.priority)
        if score < 48.0:
            continue
        sub = row.find_next_sibling("tr")
        age = sub.select_one("span.age") if sub else None
        age_title = age.get("title") if age else None
        pub_dt = parse_date_flexible(age_title.split()[0] if age_title else None)
        canon = canonicalize_url(full_url)
        out.append(
            ExtractedTopicCandidate(
                topic=title,
                article_title=title,
                source_url=canon,
                source_name=source.name,
                published_at=pub_dt,
                topic_score=score_candidate(title, "", pub_dt, source.priority),
                content_fingerprint=compute_fingerprint(canon, title),
                raw_snippet=(sub.get_text(" ", strip=True)[:300] if sub else ""),
            )
        )
        if len(out) >= max_items:
            break
    return out


def _extract_rss(xml_text: str, source: SourceSpec, max_items: int) -> list[ExtractedTopicCandidate]:
    soup = BeautifulSoup(xml_text, "xml")
    out: list[ExtractedTopicCandidate] = []
    for item in soup.find_all(["item", "entry"])[:max_items]:
        title_el = item.find("title")
        link_el = item.find("link")
        if not title_el or not link_el:
            continue
        title = title_el.get_text(" ", strip=True)
        href = link_el.get("href") or link_el.get_text(strip=True)
        if not href:
            continue
        canon = canonicalize_url(urljoin(source.url, href))
        pub_el = item.find(["pubDate", "published", "updated"])
        pub_dt = parse_date_flexible(pub_el.get_text(strip=True) if pub_el else None)
        desc_el = item.find(["description", "summary", "content"])
        snippet = (
            BeautifulSoup(desc_el.get_text(" ", strip=True), "lxml").get_text(" ", strip=True)[:350]
            if desc_el
            else ""
        )
        out.append(
            ExtractedTopicCandidate(
                topic=title,
                article_title=title,
                source_url=canon,
                source_name=source.name,
                published_at=pub_dt,
                topic_score=score_candidate(title, snippet, pub_dt, source.priority),
                content_fingerprint=compute_fingerprint(canon, title),
                raw_snippet=snippet,
            )
        )
    return out


def extract_clean_article_text(html: str, fallback_text: str = "") -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "aside"]):
        tag.decompose()
    main = soup.find("article") or soup.find("main") or soup.find(attrs={"role": "main"})
    target = main if main is not None else soup.body
    if target is None:
        return fallback_text.strip()

    blocks: list[str] = []
    for el in target.find_all(["h1", "h2", "h3", "p", "li"]):
        txt = el.get_text(" ", strip=True)
        if len(txt) >= 25:
            blocks.append(txt)
    text = "\n\n".join(blocks)
    if len(text) < 200 and fallback_text:
        text = fallback_text
    return re.sub(r"\n{3,}", "\n\n", text).strip()
