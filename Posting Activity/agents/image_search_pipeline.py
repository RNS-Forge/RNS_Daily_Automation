from __future__ import annotations

import base64
import io
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote_plus, urljoin

import httpx
from bs4 import BeautifulSoup
from langchain_core.messages import HumanMessage
from PIL import Image
from pydantic import BaseModel, Field

from config.settings import get_settings
from services.gemini_service import GeminiService
from tools.browser_tools import ChromeBrowserTool
from tools.image_tools import build_dated_image_path, validate_image_file

logger = logging.getLogger(__name__)

BLOCKED_IMAGE_PATTERNS = (
    "shutterstock",
    "gettyimages",
    "istockphoto",
    "alamy",
    "depositphotos",
    "123rf",
    "dreamstime",
    "watermark",
    "favicon",
    "sprite",
    "avatar",
    "1x1",
    "pixel.gif",
)


class SearchQueryPlan(BaseModel):
    queries: list[str] = Field(
        ...,
        description="2-3 concise 2-4 word visual search queries suitable for stock/open image search",
    )
    ideal_visual_description: str = Field(
        ...,
        description="Short description of what a relevant professional LinkedIn/X image should depict",
    )


class ImageMatchEvaluation(BaseModel):
    best_index: int = Field(default=0, ge=0, description="0-based index of the best matching image")
    is_suitable: bool = Field(..., description="True if professional, clean, watermark-free, and relevant")
    relevance_score: int = Field(..., ge=0, le=100)
    reason: str = Field(..., description="Short explanation of why the selected image matches or fails")


class ImageFinder:
    """FINDER: Searches source article metadata + open web image search using Google Chrome."""

    name = "ImageFinder"

    def find_candidates(
        self,
        source_url: str,
        queries: list[str],
        max_total: int = 10,
    ) -> list[dict[str, str]]:
        chrome = ChromeBrowserTool()
        candidates: list[dict[str, str]] = []
        seen_urls: set[str] = set()

        def _add(url: str, alt: str, origin: str, query: str) -> None:
            clean = (url or "").strip()
            if not clean.startswith("http"):
                return
            if any(bad in clean.lower() for bad in BLOCKED_IMAGE_PATTERNS):
                return
            if clean in seen_urls:
                return
            seen_urls.add(clean)
            candidates.append(
                {
                    "url": clean,
                    "alt": (alt or "").strip()[:200],
                    "origin": origin,
                    "query": query,
                }
            )

        # 1. Check original article page for og:image / twitter:image / hero image
        if source_url and source_url.startswith("http"):
            try:
                page = chrome.fetch_page(source_url, wait_ms=1200, retries=0)
                if not page.blocked_reason:
                    soup = BeautifulSoup(page.html, "lxml")
                    for prop in ("og:image", "twitter:image", "twitter:image:src"):
                        tag = soup.find("meta", attrs={"property": prop}) or soup.find(
                            "meta", attrs={"name": prop}
                        )
                        if tag and tag.get("content"):
                            _add(
                                urljoin(page.final_url, tag["content"]),
                                alt=page.title or prop,
                                origin="article_meta",
                                query="source_article",
                            )
            except Exception as exc:
                logger.debug("Article image meta scan skipped for %s: %s", source_url, exc)

        # 2. Search Openverse in Google Chrome (CC/open-licensed images)
        for q in queries[:2]:
            search_url = f"https://openverse.org/search/image?q={quote_plus(q)}"
            try:
                res = chrome.fetch_page(search_url, wait_ms=2200, retries=0)
                if res.blocked_reason:
                    logger.warning("Openverse blocked: %s", res.blocked_reason)
                    continue
                soup = BeautifulSoup(res.html, "lxml")
                for img in soup.find_all("img"):
                    src = img.get("src") or ""
                    alt = img.get("alt") or q
                    if not src.startswith("http"):
                        continue
                    # Resolve full-resolution Openverse image URL when possible
                    ov_match = re.search(r"/v1/images/([0-9a-fA-F-]+)/thumb", src)
                    full_src = src
                    if ov_match:
                        img_id = ov_match.group(1)
                        resolved = self._resolve_openverse_full_url(img_id)
                        if resolved:
                            full_src = resolved
                    _add(full_src, alt=alt, origin="openverse_chrome", query=q)
                    if len(candidates) >= max_total:
                        return candidates
            except Exception as exc:
                logger.warning("Openverse search failed for '%s': %s", q, exc)

        # 3. Secondary Wikimedia Commons MediaSearch in Chrome if needed
        if len(candidates) < 4 and queries:
            q = queries[0]
            wiki_url = (
                "https://commons.wikimedia.org/w/index.php?"
                f"search={quote_plus(q)}&title=Special:MediaSearch&type=image"
            )
            try:
                res = chrome.fetch_page(wiki_url, wait_ms=2200, retries=0)
                if not res.blocked_reason:
                    soup = BeautifulSoup(res.html, "lxml")
                    for img in soup.find_all("img"):
                        src = img.get("src") or ""
                        if "upload.wikimedia.org" in src:
                            _add(src, alt=img.get("alt") or q, origin="wikimedia_chrome", query=q)
                            if len(candidates) >= max_total:
                                break
            except Exception as exc:
                logger.debug("Wikimedia search skipped for '%s': %s", q, exc)

        return candidates[:max_total]

    def _resolve_openverse_full_url(self, image_id: str) -> Optional[str]:
        try:
            with httpx.Client(timeout=6.0) as client:
                r = client.get(f"https://api.openverse.org/v1/images/{image_id}/")
                if r.status_code == 200:
                    data = r.json()
                    return data.get("url") or data.get("thumbnail")
        except Exception:
            pass
        return None


class ImageChecker:
    """CHECKER: Downloads candidates and enforces technical quality, dimension, and safety rules."""

    name = "ImageChecker"

    def check_and_download(
        self,
        candidates: list[dict[str, str]],
        temp_dir: Path,
        min_width: int = 500,
        min_height: int = 300,
        max_checked: int = 5,
    ) -> list[dict[str, Any]]:
        temp_dir.mkdir(parents=True, exist_ok=True)
        valid: list[dict[str, Any]] = []

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
            )
        }
        with httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client:
            for idx, cand in enumerate(candidates):
                if len(valid) >= max_checked:
                    break
                url = cand["url"]
                try:
                    resp = client.get(url)
                    if resp.status_code >= 400:
                        continue
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if ctype and "svg" in ctype:
                        continue
                    raw = resp.content
                    if len(raw) < 8_000 or len(raw) > 12_000_000:
                        continue

                    with Image.open(io.BytesIO(raw)) as im:
                        w, h = im.size
                        if w < min_width or h < min_height:
                            continue
                        aspect = w / max(1, h)
                        if aspect < 0.55 or aspect > 3.0:
                            continue
                        out_file = temp_dir / f"cand_{idx}.png"
                        im.convert("RGB").save(out_file, format="PNG", optimize=True)

                    valid.append(
                        {
                            **cand,
                            "temp_path": out_file,
                            "width": w,
                            "height": h,
                            "aspect": round(aspect, 2),
                        }
                    )
                except Exception as exc:
                    logger.debug("Candidate failed technical check (%s): %s", url[:80], exc)
                    continue
        return valid


class ImageMatcher:
    """MATCHER: Uses Gemini multimodal vision to verify image relevance and visual cleanliness."""

    name = "ImageMatcher"

    def select_best_match(
        self,
        checked_candidates: list[dict[str, Any]],
        headline: str,
        summary: str,
        ideal_visual: str,
        test_mode: bool = False,
    ) -> Optional[dict[str, Any]]:
        if not checked_candidates:
            return None

        if test_mode:
            best = dict(checked_candidates[0])
            best["match_score"] = 85
            best["match_reason"] = "Selected top technically verified candidate in test mode."
            return best

        # Minimal API calls: inspect top 2 candidates in a SINGLE batched Gemini Vision request
        batch = checked_candidates[:2]
        try:
            llm = GeminiService().build_chat_model().with_structured_output(ImageMatchEvaluation)
            content_parts: list[dict[str, Any]] = [
                {
                    "type": "text",
                    "text": (
                        f"Evaluate these {len(batch)} candidate image(s) (index 0 to {len(batch)-1}) "
                        f"for a LinkedIn and X post.\n"
                        f"Topic Headline: {headline}\n"
                        f"Summary: {summary[:350]}\n"
                        f"Desired Visual: {ideal_visual}\n"
                        "Pick best_index of the cleanest, watermark-free, most relevant visual. "
                        "Set is_suitable=true and relevance_score (0-100)."
                    ),
                }
            ]
            for idx, cand in enumerate(batch):
                with Image.open(cand["temp_path"]) as im:
                    preview = im.copy()
                    preview.thumbnail((640, 640))
                    buf = io.BytesIO()
                    preview.save(buf, format="PNG")
                    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                content_parts.append(
                    {
                        "type": "text",
                        "text": f"Candidate {idx}: origin={cand.get('origin', '')}, alt={cand.get('alt', '')}",
                    }
                )
                content_parts.append(
                    {"type": "image_url", "image_url": f"data:image/png;base64,{b64}"}
                )

            ev: ImageMatchEvaluation = llm.invoke([HumanMessage(content=content_parts)])
            chosen_idx = min(max(0, ev.best_index), len(batch) - 1)
            if ev.is_suitable and ev.relevance_score >= 55:
                chosen = dict(batch[chosen_idx])
                chosen["match_score"] = ev.relevance_score
                chosen["match_reason"] = ev.reason
                return chosen
        except Exception as exc:
            logger.warning("Batched Gemini vision match check failed: %s", exc)

        # Deterministic metadata fallback if Gemini vision failed or candidates scored low
        article_meta = [c for c in checked_candidates if c.get("origin") == "article_meta"]
        chosen = dict(article_meta[0] if article_meta else checked_candidates[0])
        chosen["match_score"] = 60
        chosen["match_reason"] = "Selected highest-priority verified candidate after vision check fallback."
        return chosen


class ImageSearchManager:
    """MANAGER: Coordinates ImageFinder, ImageChecker, and ImageMatcher with retry & dated save."""

    name = "ImageSearchManager"

    def __init__(
        self,
        finder: Optional[ImageFinder] = None,
        checker: Optional[ImageChecker] = None,
        matcher: Optional[ImageMatcher] = None,
    ):
        self.finder = finder or ImageFinder()
        self.checker = checker or ImageChecker()
        self.matcher = matcher or ImageMatcher()

    def build_search_plan(
        self,
        headline: str,
        summary: str,
        test_mode: bool = False,
    ) -> SearchQueryPlan:
        settings = get_settings()
        if test_mode or settings.MINIMAL_API_CALLS:
            stopwords = {"the", "and", "for", "with", "that", "this", "from", "into", "over", "new", "how", "are", "your"}
            words = [
                w for w in re.sub(r"[^a-zA-Z0-9\s]", "", headline).split()
                if len(w) > 2 and w.lower() not in stopwords
            ][:4]
            q = " ".join(words) or "artificial intelligence technology"
            return SearchQueryPlan(
                queries=[q, "artificial intelligence technology"],
                ideal_visual_description=f"Clean technology visual representing {headline}",
            )

        try:
            return GeminiService().invoke_structured(
                system_prompt=(
                    "Generate 2-3 concise 2-4 word visual search queries (no quotes, no punctuation) "
                    "to find a clean, professional technology photo or illustration on open image search "
                    "for this AI news topic."
                ),
                user_prompt="Headline: {headline}\nSummary: {summary}",
                schema=SearchQueryPlan,
                variables={"headline": headline, "summary": summary[:600]},
            )
        except Exception:
            return SearchQueryPlan(
                queries=["artificial intelligence technology", "software engineering abstract"],
                ideal_visual_description=f"Professional AI technology illustration for {headline}",
            )

    def run(
        self,
        workflow_id: str,
        source_url: str,
        headline: str,
        summary: str,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        settings = get_settings()
        plan = self.build_search_plan(headline=headline, summary=summary, test_mode=test_mode)

        with tempfile.TemporaryDirectory(prefix=f"imgsearch_{workflow_id}_") as tmp:
            tmp_dir = Path(tmp)
            # Round 1: article + planned queries
            candidates = self.finder.find_candidates(
                source_url=source_url,
                queries=plan.queries,
                max_total=10,
            )
            checked = self.checker.check_and_download(candidates, temp_dir=tmp_dir, max_checked=5)

            # Round 2: broaden to general AI technology query if Round 1 had no valid images
            if not checked:
                broad_candidates = self.finder.find_candidates(
                    source_url="",
                    queries=["artificial intelligence", "neural network technology"],
                    max_total=8,
                )
                checked = self.checker.check_and_download(broad_candidates, temp_dir=tmp_dir, max_checked=4)

            matched = self.matcher.select_best_match(
                checked_candidates=checked,
                headline=headline,
                summary=summary,
                ideal_visual=plan.ideal_visual_description,
                test_mode=test_mode,
            )
            if not matched:
                raise RuntimeError("No candidate image passed Finder -> Checker -> Matcher pipeline.")

            dest = build_dated_image_path(downloads_dir=settings.downloads_dir)
            with Image.open(matched["temp_path"]) as im:
                im.convert("RGB").save(dest, format="PNG", optimize=True)
            w, h = validate_image_file(dest)

        return {
            "local_path": dest,
            "width": w,
            "height": h,
            "provider": "browser_image_search",
            "source_image_url": matched["url"],
            "origin": matched["origin"],
            "match_score": matched.get("match_score", 0),
            "match_reason": matched.get("match_reason", ""),
            "queries": plan.queries,
        }
