from __future__ import annotations

import logging
from typing import Any

import httpx
from langchain_core.tools import tool

from config.settings import get_settings
from tools.article_extractor import extract_clean_article_text
from tools.browser_tools import ChromeBrowserTool

logger = logging.getLogger(__name__)


def fetch_article_with_fallback(url: str) -> dict[str, Any]:
    """
    Primary extraction via Google Chrome (Playwright); falls back to direct HTTPX
    if Chrome fails on a transient error (never bypassing CAPTCHA/anti-bot gates).
    """
    chrome = ChromeBrowserTool()
    try:
        res = chrome.fetch_page(url, wait_ms=1600, retries=1)
        if res.blocked_reason:
            return {"ok": False, "url": url, "blocked": True, "error": res.blocked_reason, "text": ""}
        clean = extract_clean_article_text(res.html, fallback_text=res.text)
        return {
            "ok": len(clean) >= 120,
            "url": res.final_url,
            "title": res.title,
            "text": clean[:25000],
            "method": "chrome_playwright",
            "blocked": False,
        }
    except Exception as chrome_exc:
        logger.warning("Chrome extraction failed for %s (%s); trying HTTPX fallback.", url, chrome_exc)
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True) as client:
                resp = client.get(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/132.0.0.0"},
                )
                resp.raise_for_status()
                html = resp.text
            clean = extract_clean_article_text(html)
            return {
                "ok": len(clean) >= 120,
                "url": str(resp.url),
                "title": "",
                "text": clean[:25000],
                "method": "httpx_fallback",
                "blocked": False,
            }
        except Exception as http_exc:
            return {
                "ok": False,
                "url": url,
                "blocked": False,
                "error": f"Chrome error: {chrome_exc} | HTTP fallback error: {http_exc}",
                "text": "",
            }


@tool
def fetch_article_tool(url: str) -> str:
    """Fetch and extract clean text from an article URL using Google Chrome."""
    res = fetch_article_with_fallback(url)
    if not res.get("ok"):
        return f"EXTRACTION_FAILED: {res.get('error', 'Insufficient article text')}"
    settings = get_settings()
    out_file = settings.articles_dir / f"{abs(hash(url))}.txt"
    out_file.write_text(res["text"], encoding="utf-8")
    return res["text"][:10000]
