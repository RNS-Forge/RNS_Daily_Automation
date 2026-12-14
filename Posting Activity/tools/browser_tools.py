from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Optional

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from config.settings import get_settings

logger = logging.getLogger(__name__)

BOT_CHALLENGE_MARKERS = (
    "verify you are human",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "attention required! | cloudflare",
    "just a moment...",
    "access denied",
)


@dataclass
class ChromeFetchResult:
    url: str
    final_url: str
    title: str
    html: str
    text: str
    blocked_reason: Optional[str] = None
    used_chrome: bool = True


def _detect_challenge(title: str, text: str, html: str) -> Optional[str]:
    haystack = f"{title}\n{text[:2500]}\n{html[:4000]}".lower()
    for marker in BOT_CHALLENGE_MARKERS:
        if marker in haystack:
            return f"Anti-bot/CAPTCHA gate detected ('{marker}'). Skipping bypass per policy."
    return None


def _safe_body_text(page, html: str) -> str:
    try:
        return (page.inner_text("body", timeout=5000) or "").strip()
    except Exception:
        from bs4 import BeautifulSoup

        return BeautifulSoup(html or "", "lxml").get_text(" ", strip=True)


def _focus_chrome_window() -> None:
    try:
        from pywinauto import Desktop

        for win in Desktop(backend="uia").windows():
            title = (win.window_text() or "").strip()
            if "Chrome" in title:
                try:
                    if win.get_show_state() == 2:
                        win.restore()
                    win.set_focus()
                    return
                except Exception:
                    return
    except Exception:
        pass


class ChromeBrowserTool:
    """Playwright-backed Google Chrome browser controller."""

    def __init__(self, headless: Optional[bool] = None, timeout_ms: Optional[int] = None):
        settings = get_settings()
        self.chrome_path = settings.resolved_chrome_path
        self.headless = settings.CHROME_HEADLESS if headless is None else headless
        self.timeout_ms = timeout_ms or settings.BROWSER_TIMEOUT_MS

    def health_check(self) -> dict:
        return {
            "chrome_found": bool(self.chrome_path) or os.name != "nt",
            "chrome_path": self.chrome_path or "playwright-bundled-chromium",
            "headless": self.headless,
        }

    def fetch_page(self, url: str, wait_ms: int = 1500, retries: int = 1) -> ChromeFetchResult:
        if not self.chrome_path and os.name == "nt":
            raise RuntimeError(
                "Google Chrome executable not found. Set CHROME_EXECUTABLE_PATH in .env."
            )

        last_error: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                return self._fetch_once(url, wait_ms=wait_ms)
            except (PlaywrightTimeoutError, PlaywrightError, OSError) as exc:
                last_error = exc
                logger.warning(
                    "Chrome fetch attempt %s/%s failed for %s: %s",
                    attempt + 1,
                    retries + 1,
                    url,
                    exc,
                )
                time.sleep(1.0)

        raise RuntimeError(f"Chrome failed to load {url}: {last_error}")

    def _fetch_once(self, url: str, wait_ms: int = 1500) -> ChromeFetchResult:
        with sync_playwright() as p:
            browser = None
            try:
                launch_kwargs: dict = {
                    "headless": self.headless,
                    "args": [
                        "--disable-blink-features=AutomationControlled",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        "--disable-gpu",
                        "--disable-extensions",
                    ],
                }
                if self.chrome_path:
                    launch_kwargs["executable_path"] = self.chrome_path
                browser = p.chromium.launch(**launch_kwargs)
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/132.0.0.0 Safari/537.36"
                    ),
                )
                page = context.new_page()
                page.set_default_timeout(self.timeout_ms)
                if not self.headless:
                    _focus_chrome_window()

                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                try:
                    page.wait_for_load_state("networkidle", timeout=min(7000, self.timeout_ms))
                except PlaywrightTimeoutError:
                    pass
                if wait_ms > 0:
                    page.wait_for_timeout(wait_ms)

                final_url = page.url
                title = (page.title() or "").strip()
                html = page.content() or ""
                text = _safe_body_text(page, html)
                blocked = _detect_challenge(title, text, html)
                return ChromeFetchResult(
                    url=url,
                    final_url=final_url,
                    title=title,
                    html=html,
                    text=text,
                    blocked_reason=blocked,
                    used_chrome=True,
                )
            finally:
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass

    def fetch_many(self, urls: list[str], wait_ms: int = 1200) -> list[ChromeFetchResult | Exception]:
        if not self.chrome_path and os.name == "nt":
            raise RuntimeError("Google Chrome executable not found.")

        results: list[ChromeFetchResult | Exception] = []
        with sync_playwright() as p:
            launch_kwargs: dict = {
                "headless": self.headless,
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                ],
            }
            if self.chrome_path:
                launch_kwargs["executable_path"] = self.chrome_path
            browser = p.chromium.launch(**launch_kwargs)
            try:
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    user_agent=(
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/132.0.0.0 Safari/537.36"
                    ),
                )
                if not self.headless:
                    _focus_chrome_window()

                for url in urls:
                    page = context.new_page()
                    page.set_default_timeout(self.timeout_ms)
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                        try:
                            page.wait_for_load_state("networkidle", timeout=6000)
                        except PlaywrightTimeoutError:
                            pass
                        if wait_ms > 0:
                            page.wait_for_timeout(wait_ms)
                        final_url = page.url
                        title = (page.title() or "").strip()
                        html = page.content() or ""
                        text = _safe_body_text(page, html)
                        blocked = _detect_challenge(title, text, html)
                        results.append(
                            ChromeFetchResult(
                                url=url,
                                final_url=final_url,
                                title=title,
                                html=html,
                                text=text,
                                blocked_reason=blocked,
                                used_chrome=True,
                            )
                        )
                    except Exception as exc:
                        results.append(exc)
                    finally:
                        try:
                            page.close()
                        except Exception:
                            pass
            finally:
                try:
                    context.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass
        return results
