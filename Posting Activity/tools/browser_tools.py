from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Optional

import httpx
from bs4 import BeautifulSoup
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
        return BeautifulSoup(html or "", "lxml").get_text(" ", strip=True)


def _kill_profile_processes(profile_marker: str) -> None:
    """Terminate hung Chrome/Playwright processes bound to a temporary profile directory on Linux."""
    if os.name == "nt" or not profile_marker:
        return
    try:
        subprocess.run(["pkill", "-9", "-f", profile_marker], check=False, capture_output=True)
    except Exception:
        pass


def _fast_http_fetch(url: str, timeout_s: float = 10.0) -> Optional[ChromeFetchResult]:
    """
    Lightweight HTTP fast-path for HTML news pages so 1 GB t3.micro instances
    avoid spawning 800 MB Chrome processes unless JS rendering is actually needed.
    """
    if "google.com/search" in url.lower():
        return None
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/132.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        resp = httpx.get(url, timeout=timeout_s, follow_redirects=True, headers=headers)
        if resp.status_code >= 400:
            return None
        html = resp.text or ""
        if len(html) < 250:
            return None
        soup = BeautifulSoup(html, "lxml")
        title = (soup.title.get_text(" ", strip=True) if soup.title else "").strip()
        text = soup.get_text(" ", strip=True)
        blocked = _detect_challenge(title, text, html)
        if blocked:
            return ChromeFetchResult(
                url=url,
                final_url=str(resp.url),
                title=title,
                html=html,
                text=text,
                blocked_reason=blocked,
                used_chrome=False,
            )
        if len(text) < 120 or len(soup.find_all("a", href=True)) < 3:
            return None
        return ChromeFetchResult(
            url=url,
            final_url=str(resp.url),
            title=title,
            html=html,
            text=text,
            blocked_reason=None,
            used_chrome=False,
        )
    except Exception:
        return None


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

    def fetch_page(self, url: str, wait_ms: int = 1500, retries: int = 1, prefer_http: bool = True) -> ChromeFetchResult:
        if prefer_http:
            fast = _fast_http_fetch(url)
            if fast is not None:
                return fast

        if not self.chrome_path and os.name == "nt":
            raise RuntimeError(
                "Google Chrome executable not found. Set CHROME_EXECUTABLE_PATH in .env."
            )

        last_error: Optional[Exception] = None
        for attempt in range(retries + 1):
            try:
                return self._fetch_once(url, wait_ms=wait_ms)
            except (PlaywrightTimeoutError, PlaywrightError, OSError, RuntimeError) as exc:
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
        watchdog_s = max(40.0, (self.timeout_ms / 1000.0) + 15.0)
        with tempfile.TemporaryDirectory(prefix="pw_fetch_") as tmp_profile:
            timed_out = threading.Event()

            def _on_timeout() -> None:
                timed_out.set()
                logger.warning("Playwright single-page watchdog (%ss) triggered for %s; killing %s.", watchdog_s, url, tmp_profile)
                _kill_profile_processes(tmp_profile)

            timer = threading.Timer(watchdog_s, _on_timeout)
            timer.daemon = True
            timer.start()
            context = None
            try:
                with sync_playwright() as p:
                    launch_kwargs: dict = {
                        "headless": self.headless,
                        "viewport": {"width": 1366, "height": 900},
                        "user_agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/132.0.0.0 Safari/537.36"
                        ),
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
                    context = p.chromium.launch_persistent_context(tmp_profile, **launch_kwargs)
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_default_timeout(self.timeout_ms)
                    if not self.headless:
                        _focus_chrome_window()

                    page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                    try:
                        page.wait_for_load_state("networkidle", timeout=min(6000, self.timeout_ms))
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
            except Exception as exc:
                if timed_out.is_set():
                    raise RuntimeError(f"Playwright watchdog timeout ({watchdog_s}s) loading {url}") from exc
                raise
            finally:
                timer.cancel()
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                _kill_profile_processes(tmp_profile)

    def fetch_many(self, urls: list[str], wait_ms: int = 1200, prefer_http: bool = True) -> list[ChromeFetchResult | Exception]:
        results: list[Optional[ChromeFetchResult | Exception]] = [None] * len(urls)
        browser_indices: list[int] = []

        if prefer_http:
            for idx, url in enumerate(urls):
                fast = _fast_http_fetch(url)
                if fast is not None:
                    results[idx] = fast
                else:
                    browser_indices.append(idx)
        else:
            browser_indices = list(range(len(urls)))

        if not browser_indices:
            return [r for r in results if r is not None]

        if not self.chrome_path and os.name == "nt":
            for idx in browser_indices:
                results[idx] = RuntimeError("Google Chrome executable not found.")
            return [r if r is not None else RuntimeError("Unknown fetch state") for r in results]

        watchdog_s = max(60.0, len(browser_indices) * ((self.timeout_ms / 1000.0) + 10.0))
        with tempfile.TemporaryDirectory(prefix="pw_many_") as tmp_profile:
            timed_out = threading.Event()

            def _on_timeout() -> None:
                timed_out.set()
                logger.warning("Playwright batch watchdog (%ss) triggered; killing %s.", watchdog_s, tmp_profile)
                _kill_profile_processes(tmp_profile)

            timer = threading.Timer(watchdog_s, _on_timeout)
            timer.daemon = True
            timer.start()
            context = None
            try:
                with sync_playwright() as p:
                    launch_kwargs: dict = {
                        "headless": self.headless,
                        "viewport": {"width": 1366, "height": 900},
                        "user_agent": (
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/132.0.0.0 Safari/537.36"
                        ),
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
                    context = p.chromium.launch_persistent_context(tmp_profile, **launch_kwargs)
                    if not self.headless:
                        _focus_chrome_window()

                    for idx in browser_indices:
                        url = urls[idx]
                        page = context.new_page()
                        page.set_default_timeout(self.timeout_ms)
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                            try:
                                page.wait_for_load_state("networkidle", timeout=5000)
                            except PlaywrightTimeoutError:
                                pass
                            if wait_ms > 0:
                                page.wait_for_timeout(wait_ms)
                            final_url = page.url
                            title = (page.title() or "").strip()
                            html = page.content() or ""
                            text = _safe_body_text(page, html)
                            blocked = _detect_challenge(title, text, html)
                            results[idx] = ChromeFetchResult(
                                url=url,
                                final_url=final_url,
                                title=title,
                                html=html,
                                text=text,
                                blocked_reason=blocked,
                                used_chrome=True,
                            )
                        except Exception as exc:
                            results[idx] = exc
                        finally:
                            try:
                                page.close()
                            except Exception:
                                pass
            except Exception as exc:
                for idx in browser_indices:
                    if results[idx] is None:
                        results[idx] = RuntimeError(
                            f"Playwright batch watchdog timeout ({watchdog_s}s)" if timed_out.is_set() else str(exc)
                        )
            finally:
                timer.cancel()
                if context is not None:
                    try:
                        context.close()
                    except Exception:
                        pass
                _kill_profile_processes(tmp_profile)

        return [r if r is not None else RuntimeError("Missing fetch result") for r in results]
