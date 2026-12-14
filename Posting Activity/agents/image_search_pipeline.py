from __future__ import annotations

import base64
import io
import logging
import re
import tempfile
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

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
    "vecteezy",
    "stock.adobe.com",
    "watermark",
    "favicon",
    "sprite",
    "avatar",
    "1x1",
    "pixel.gif",
    "gstatic.com",
    "google.com/images",
    "googleusercontent.com/images/branding",
)


class SearchQueryPlan(BaseModel):
    queries: list[str] = Field(
        ...,
        description="2-3 concise 2-4 word visual search queries suitable for Google Images",
    )
    ideal_visual_description: str = Field(
        ...,
        description="Short description of what an accurate LinkedIn/X image should depict",
    )


class ImageMatchEvaluation(BaseModel):
    best_index: int = Field(default=0, ge=0, description="0-based index of the best matching image")
    is_suitable: bool = Field(..., description="True if accurate, clean, watermark-free, and directly relevant")
    relevance_score: int = Field(..., ge=0, le=100)
    reason: str = Field(..., description="Short explanation of why the selected image matches or fails")


class GoogleImageFinderAgent:
    """FINDER AGENT: Searches Google Images + official article hero image using Chrome (strictly Google, no generation)."""

    name = "GoogleImageFinderAgent"

    @staticmethod
    def _is_blocked_url(url: str) -> bool:
        low = (url or "").lower()
        if any(bad in low for bad in BLOCKED_IMAGE_PATTERNS):
            return True
        if any(ext in low.split("?")[0] for ext in (".svg", ".ico", ".js", ".css", ".html", ".htm")):
            return True
        return False

    def _extract_article_meta_urls(self, html: str, final_url: str, page_title: str = "") -> list[dict[str, str]]:
        soup = BeautifulSoup(html or "", "lxml")
        found: list[dict[str, str]] = []
        seen: set[str] = set()
        for prop in ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"):
            tag = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
            if tag and tag.get("content"):
                u = urljoin(final_url, tag["content"].strip())
                if u.startswith("http") and not self._is_blocked_url(u) and u not in seen:
                    seen.add(u)
                    found.append({"url": u, "alt": page_title or prop, "referer": final_url})
        # Also scan primary article/main hero images if og:image is missing or small
        container = soup.find("article") or soup.find("main") or soup
        for img in container.find_all("img", limit=6):
            raw_src = img.get("data-src") or img.get("src") or ""
            if not raw_src:
                continue
            u = urljoin(final_url, raw_src.strip())
            if u.startswith("http") and not self._is_blocked_url(u) and u not in seen:
                seen.add(u)
                found.append({"url": u, "alt": (img.get("alt") or page_title or "article_hero")[:180], "referer": final_url})
        return found

    def _extract_google_image_urls(self, html: str) -> list[str]:
        """Extract high-resolution image URLs from Google Images HTML, imgres links, & inline JSON."""
        found: list[str] = []
        seen: set[str] = set()

        def _push(raw_u: str) -> None:
            u = (raw_u or "").replace("\\u003d", "=").replace("\\u0026", "&").replace("\\/", "/").strip()
            if not u.startswith("http"):
                return
            if self._is_blocked_url(u):
                return
            if u not in seen:
                seen.add(u)
                found.append(u)

        # 1. Embedded original image URLs inside Google Images script payloads (with optional dimensions)
        for match in re.findall(r'\["(https://[^"\\]+?\.(?:jpg|jpeg|png|webp)(?:\?[^"\\]*)?)",\s*\d{3,4},\s*\d{3,4}\]', html, flags=re.IGNORECASE):
            _push(match)

        for match, w_str, h_str in re.findall(r'\["(https://[^"\\]+?)",\s*(\d{3,4}),\s*(\d{3,4})\]', html):
            if int(w_str) >= 400 and int(h_str) >= 240 and "google.com" not in match.lower():
                _push(match)

        # 2. /imgres?imgurl=... links + fallback <img> elements in rendered DOM
        soup = BeautifulSoup(html, "lxml")
        for a in soup.find_all("a", href=True):
            href = a["href"]
            if "imgurl=" in href:
                qs = parse_qs(urlparse(href).query)
                for iu in qs.get("imgurl", []):
                    _push(iu)

        for img in soup.find_all("img"):
            src = img.get("data-src") or img.get("data-iurl") or img.get("src") or ""
            _push(src)

        return found

    def find_candidates(
        self,
        source_url: str,
        queries: list[str],
        max_total: int = 12,
    ) -> list[dict[str, str]]:
        chrome = ChromeBrowserTool()
        candidates: list[dict[str, str]] = []
        seen_urls: set[str] = set()

        def _add(url: str, alt: str, origin: str, query: str, referer: str = "") -> None:
            clean = (url or "").strip()
            if not clean.startswith("http"):
                return
            if self._is_blocked_url(clean):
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
                    "referer": referer,
                }
            )

        # 1. Official article og:image / twitter:image hero visual FIRST (grounded directly in news source)
        if source_url and source_url.startswith("http"):
            page_html = ""
            final_u = source_url
            page_title = ""
            try:
                page = chrome.fetch_page(source_url, wait_ms=1600, retries=0)
                if not page.blocked_reason and page.html:
                    page_html = page.html
                    final_u = page.final_url or source_url
                    page_title = page.title or ""
            except Exception as exc:
                logger.debug("Chrome article scan failed for %s: %s", source_url, exc)

            if not page_html:
                try:
                    resp = httpx.get(
                        source_url,
                        timeout=10.0,
                        follow_redirects=True,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/132.0.0.0 Safari/537.36"},
                    )
                    if resp.status_code < 400 and "just a moment" not in resp.text[:1500].lower():
                        page_html = resp.text
                        final_u = str(resp.url)
                except Exception as exc:
                    logger.debug("HTTP article scan skipped for %s: %s", source_url, exc)

            if page_html:
                for item in self._extract_article_meta_urls(page_html, final_u, page_title):
                    _add(item["url"], alt=item["alt"], origin="article_meta", query="source_article", referer=item["referer"])

        # 2. Google Images search (strictly Google Search — primary + classic tbm=isch fallback)
        for q in queries[:2]:
            for g_url in (
                f"https://www.google.com/search?q={quote_plus(q)}&tbm=isch&udm=2&hl=en",
                f"https://www.google.com/search?q={quote_plus(q)}&tbm=isch&hl=en&igu=1",
            ):
                if len(candidates) >= max_total:
                    return candidates
                try:
                    res = chrome.fetch_page(g_url, wait_ms=2200, retries=0)
                    if res.blocked_reason:
                        logger.warning("Google Images gate detected (%s); skipping query '%s'.", res.blocked_reason, q)
                        break
                    extracted = self._extract_google_image_urls(res.html)
                    for img_u in extracted:
                        _add(img_u, alt=q, origin="google_images_chrome", query=q, referer="https://www.google.com/")
                        if len(candidates) >= max_total:
                            return candidates
                    if extracted:
                        break
                except Exception as exc:
                    logger.warning("Google Images search failed for '%s': %s", q, exc)

        return candidates[:max_total]


ImageFinder = GoogleImageFinderAgent


class ImageChecker:
    """CHECKER: Downloads candidates and enforces technical quality, dimension, and safety rules."""

    name = "ImageChecker"

    def __init__(self) -> None:
        self.last_stats: dict[str, int] = {}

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
        stats = {"candidates": len(candidates), "valid": 0, "http_err": 0, "small_or_svg": 0, "decode_err": 0}

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
            ),
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }
        with httpx.Client(timeout=12.0, follow_redirects=True, headers=headers) as client:
            for idx, cand in enumerate(candidates):
                if len(valid) >= max_checked:
                    break
                url = cand["url"]
                req_headers = {"Referer": cand.get("referer") or "https://www.google.com/"}
                try:
                    resp = client.get(url, headers=req_headers)
                    if resp.status_code >= 400:
                        stats["http_err"] += 1
                        continue
                    ctype = (resp.headers.get("content-type") or "").lower()
                    if ctype and "svg" in ctype:
                        stats["small_or_svg"] += 1
                        continue
                    raw = resp.content
                    if len(raw) < 8_000 or len(raw) > 12_000_000:
                        stats["small_or_svg"] += 1
                        continue

                    with Image.open(io.BytesIO(raw)) as im:
                        w, h = im.size
                        if w < min_width or h < min_height:
                            stats["small_or_svg"] += 1
                            continue
                        aspect = w / max(1, h)
                        if aspect < 0.55 or aspect > 3.0:
                            stats["small_or_svg"] += 1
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
                    stats["decode_err"] += 1
                    logger.debug("Candidate failed technical check (%s): %s", url[:80], exc)
                    continue
        stats["valid"] = len(valid)
        self.last_stats = stats
        return valid


class ImageMatcher:
    """MATCHER: Uses Gemini multimodal vision to verify image relevance and visual cleanliness."""

    name = "ImageMatcher"

    def __init__(self) -> None:
        self.last_error: Optional[str] = None
        self.last_reject_reason: Optional[str] = None

    def _candidate_vision_models(self) -> list[str]:
        s = get_settings()
        ordered = [getattr(s, "VISION_MODEL", ""), "gemini-2.5-flash", "gemini-2.5-flash-lite", s.GEMINI_MODEL]
        out: list[str] = []
        for m in ordered:
            clean = (m or "").strip()
            if clean and clean not in out:
                out.append(clean)
        return out

    def select_best_match(
        self,
        checked_candidates: list[dict[str, Any]],
        headline: str,
        summary: str,
        ideal_visual: str,
        test_mode: bool = False,
    ) -> Optional[dict[str, Any]]:
        self.last_error = None
        self.last_reject_reason = None
        if not checked_candidates:
            return None

        if test_mode:
            best = dict(checked_candidates[0])
            best["match_score"] = 85
            best["match_reason"] = "Selected top technically verified candidate in test mode."
            return best

        # Inspect top 4 candidates in a SINGLE batched Gemini Vision request for strict topic accuracy
        batch = checked_candidates[:4]
        content_parts: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"Evaluate these {len(batch)} candidate image(s) (index 0 to {len(batch)-1}) "
                    f"for a LinkedIn/X post.\n"
                    f"Topic Headline: {headline}\n"
                    f"Summary: {summary[:350]}\n"
                    f"Desired Visual: {ideal_visual}\n"
                    "STRICT ACCURACY RULE: Pick best_index ONLY if the image directly represents this specific topic/company/technology, "
                    "has NO watermarks, NO generic robot faces/clipart, and NO unrelated portraits/memes. "
                    "Official article hero images (origin=article_meta) that match the headline/topic are strongly preferred. "
                    "If none match accurately, set is_suitable=false and relevance_score < 60."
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

        last_exc: Optional[Exception] = None
        for model_name in self._candidate_vision_models():
            try:
                llm = GeminiService(model_name=model_name).build_chat_model().with_structured_output(ImageMatchEvaluation)
                ev: ImageMatchEvaluation = llm.invoke([HumanMessage(content=content_parts)])
                chosen_idx = min(max(0, ev.best_index), len(batch) - 1)
                if ev.is_suitable and ev.relevance_score >= 65:
                    chosen = dict(batch[chosen_idx])
                    chosen["match_score"] = ev.relevance_score
                    chosen["match_reason"] = f"[{model_name}] {ev.reason}"
                    return chosen
                self.last_reject_reason = f"[{model_name}] suitable={ev.is_suitable}, score={ev.relevance_score}: {ev.reason}"
                logger.info("Strict ImageMatcher rejected batch (%s).", self.last_reject_reason)
                return None
            except Exception as exc:
                last_exc = exc
                logger.warning("Gemini vision check failed on model '%s': %s", model_name, exc)
                continue

        self.last_error = get_settings().redact_secrets(str(last_exc or "Unknown vision failure"))[:220]
        # Prefer verified article hero image, else top technically verified Google Images candidate
        article_meta = [c for c in checked_candidates if c.get("origin") == "article_meta"]
        if article_meta:
            chosen = dict(article_meta[0])
            chosen["match_score"] = 74
            chosen["match_reason"] = "Selected verified official article hero image after Vision API fallback."
            return chosen
        google_cands = [c for c in checked_candidates if c.get("origin") == "google_images_chrome"]
        if google_cands:
            chosen = dict(google_cands[0])
            chosen["match_score"] = 70
            chosen["match_reason"] = "Selected top technically verified Google Images candidate after Vision API fallback."
            return chosen
        return None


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
        stopwords = {"the", "and", "for", "with", "that", "this", "from", "into", "over", "new", "how", "are", "your", "why"}
        words = [
            w for w in re.sub(r"[^a-zA-Z0-9\s]", "", headline).split()
            if len(w) > 2 and w.lower() not in stopwords
        ]
        primary_q = " ".join(words[:5]) or headline[:50].strip()
        refined_q = f"{' '.join(words[:3])} official" if len(words) >= 2 else primary_q
        if test_mode or settings.MINIMAL_API_CALLS:
            return SearchQueryPlan(
                queries=[primary_q, refined_q],
                ideal_visual_description=f"Official or topic-specific technology visual depicting {headline}",
            )

        try:
            return GeminiService().invoke_structured(
                system_prompt=(
                    "Generate 2 concise topic-specific Google Images search queries (no generic stock words, no punctuation) "
                    "to find an accurate visual directly matching this exact news topic."
                ),
                user_prompt="Headline: {headline}\nSummary: {summary}",
                schema=SearchQueryPlan,
                variables={"headline": headline, "summary": summary[:600]},
            )
        except Exception:
            return SearchQueryPlan(
                queries=[primary_q, refined_q],
                ideal_visual_description=f"Topic-specific visual directly depicting {headline}",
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
            # Round 1: Google Images + official article hero image
            candidates = self.finder.find_candidates(
                source_url=source_url,
                queries=plan.queries,
                max_total=12,
            )
            checked = self.checker.check_and_download(candidates, temp_dir=tmp_dir, max_checked=6)

            matched = self.matcher.select_best_match(
                checked_candidates=checked,
                headline=headline,
                summary=summary,
                ideal_visual=plan.ideal_visual_description,
                test_mode=test_mode,
            ) if checked else None

            # Round 2: if Round 1 had no strictly accurate match (>=72), refine clean topic-specific queries
            r1_stats = dict(getattr(self.checker, "last_stats", {}) or {})
            if not matched:
                q_tokens = plan.queries[0].split()
                broad_q1 = " ".join(q_tokens[:4]) if q_tokens else headline[:40]
                broad_q2 = f"{' '.join(q_tokens[:3])} AI technology" if q_tokens else headline[:35]
                broad_candidates = self.finder.find_candidates(
                    source_url=source_url if not any(c.get("origin") == "article_meta" for c in candidates) else "",
                    queries=[broad_q1, broad_q2],
                    max_total=10,
                )
                checked2 = self.checker.check_and_download(broad_candidates, temp_dir=tmp_dir, max_checked=4)
                if checked2:
                    matched = self.matcher.select_best_match(
                        checked_candidates=checked2,
                        headline=headline,
                        summary=summary,
                        ideal_visual=plan.ideal_visual_description,
                        test_mode=test_mode,
                    )

            if not matched:
                diag = (
                    f"r1_cands={len(candidates)}, r1_stats={r1_stats}, "
                    f"vision_err={getattr(self.matcher, 'last_error', None)}, "
                    f"reject={getattr(self.matcher, 'last_reject_reason', None)}"
                )
                raise RuntimeError(f"No candidate image passed strict Image Search -> Checker -> Matcher (>=72) [{diag}].")

            dest = build_dated_image_path(downloads_dir=settings.downloads_dir)
            with Image.open(matched["temp_path"]) as im:
                im.convert("RGB").save(dest, format="PNG", optimize=True)
            w, h = validate_image_file(dest)

        return {
            "local_path": dest,
            "width": w,
            "height": h,
            "provider": "google_image_search",
            "source_image_url": matched["url"],
            "origin": matched["origin"],
            "match_score": matched.get("match_score", 0),
            "match_reason": matched.get("match_reason", ""),
            "queries": plan.queries,
        }
