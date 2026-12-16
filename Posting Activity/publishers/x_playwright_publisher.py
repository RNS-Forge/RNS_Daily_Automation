from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
from playwright.sync_api import sync_playwright

from config.settings import get_settings

logger = logging.getLogger(__name__)

X_HOME_URL = "https://x.com/home"
X_TEXTBOX_SELECTOR = 'main textarea[aria-multiline="true"], main [data-testid="tweetTextarea_0"]'
X_FILE_INPUT_SELECTOR = 'main div[data-truncated-item] input[type="file"], main input[type="file"]'
X_ATTACHMENT_SELECTOR = (
    'main img[src^="blob:"], main button[aria-label*="Remove"], '
    'main button[aria-label*="Edit"], main [data-testid="attachments"]'
)
X_POST_BUTTON_SELECTOR = (
    'main button[data-slot="xds-button"].bg-btn-primary:has(span:text-is("Post")), '
    'main button[data-slot="xds-button"].bg-btn-primary:has-text("Post"), '
    'main [data-testid="tweetButtonInline"], '
    'main [data-testid="tweetButton"]'
)


class XPlaywrightPublisher:
    """Publishes X (Twitter) posts + images directly via Playwright using a persistent Chrome profile."""

    def __init__(self):
        self.settings = get_settings()

    def _resolve_profile_dir(self) -> Path:
        configured = (getattr(self.settings, "X_CHROME_PROFILE_DIR", "") or "").strip()
        profile_dir = Path(configured) if configured else (self.settings.storage_dir / "x_chrome_profile")
        if not profile_dir.exists():
            default_linux_chrome = Path.home() / ".config" / "google-chrome"
            if os.name != "nt" and default_linux_chrome.is_dir():
                try:
                    shutil.copytree(
                        default_linux_chrome,
                        profile_dir,
                        dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("Singleton*", "Lock", "*.lock", "Cache*", "Code Cache*"),
                    )
                    logger.info("Seeded Playwright X profile from %s -> %s", default_linux_chrome, profile_dir)
                except Exception as exc:
                    logger.warning("Could not seed Chrome profile from %s: %s", default_linux_chrome, exc)
            profile_dir.mkdir(parents=True, exist_ok=True)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
            lock_p = profile_dir / lock_name
            if lock_p.exists() or lock_p.is_symlink():
                try:
                    lock_p.unlink()
                except Exception:
                    pass
        return profile_dir

    def publish(
        self,
        workflow_id: str,
        text: str,
        image_path: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        valid_img = Path(image_path).expanduser().resolve() if image_path else None
        has_image = bool(valid_img and valid_img.is_file())
        steps: list[str] = ["[TAGUI_STEP:SCRIPT_STARTED]"]

        chrome_path = self.settings.resolved_chrome_path
        profile_dir = self._resolve_profile_dir()
        linux_display = (self.settings.TAGUI_DISPLAY or os.environ.get("DISPLAY") or "").strip()
        if linux_display and os.name != "nt":
            os.environ["DISPLAY"] = linux_display
        use_headless = bool(self.settings.CHROME_HEADLESS and not (os.name != "nt" and linux_display))

        screenshot_path = self.settings.generated_content_dir / f"{workflow_id}_x_playwright.png"
        published_url: Optional[str] = None
        error_msg: Optional[str] = None
        watchdog_s = max(90.0, float(self.settings.TAGUI_TIMEOUT_SECONDS or 150))
        timed_out = threading.Event()

        def _on_pw_timeout() -> None:
            timed_out.set()
            logger.warning("Playwright X watchdog (%ss) triggered; killing %s.", watchdog_s, profile_dir)
            if os.name != "nt":
                try:
                    subprocess.run(["pkill", "-9", "-f", str(profile_dir)], check=False, capture_output=True)
                except Exception:
                    pass

        timer = threading.Timer(watchdog_s, _on_pw_timeout)
        timer.daemon = True
        timer.start()

        try:
            with sync_playwright() as p:
                launch_kwargs: dict[str, Any] = {
                    "headless": use_headless,
                    "viewport": {"width": 1366, "height": 900},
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
                if chrome_path:
                    launch_kwargs["executable_path"] = chrome_path

                context = p.chromium.launch_persistent_context(str(profile_dir), **launch_kwargs)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_default_timeout(max(20000, int(self.settings.BROWSER_TIMEOUT_MS)))

                    # Step 2: Open https://x.com/home and verify logged-in composer
                    page.goto(X_HOME_URL, wait_until="domcontentloaded", timeout=35000)
                    try:
                        page.wait_for_load_state("networkidle", timeout=8000)
                    except PlaywrightTimeoutError:
                        pass
                    page.wait_for_timeout(int(self.settings.TAGUI_WAIT_LOAD_SECONDS) * 500)

                    cur_url = (page.url or "").lower()
                    if "/login" in cur_url or "/i/flow/login" in cur_url:
                        steps.append("[TAGUI_STEP:LOGIN_REQUIRED]")
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError(
                            f"X session not logged in (redirected to {page.url}). "
                            f"Sign into X on EC2 using profile {profile_dir}."
                        )

                    textbox = page.locator(X_TEXTBOX_SELECTOR).first
                    try:
                        textbox.wait_for(state="visible", timeout=15000)
                        steps.append("[TAGUI_STEP:PAGE_OPENED]")
                    except Exception as exc:
                        steps.append("[TAGUI_STEP:COMPOSER_NOT_FOUND]")
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError(f"X Home composer not found at {page.url}: {exc}") from exc

                    # Step 3: Click & confirm focus on textarea
                    try:
                        textbox.click()
                        page.wait_for_timeout(600)
                        is_focused = page.evaluate(
                            "() => { const el = document.querySelector('main textarea[aria-multiline=\"true\"], main [data-testid=\"tweetTextarea_0\"]'); return !!el && (document.activeElement === el || el.contains(document.activeElement)); }"
                        )
                        if not is_focused:
                            textbox.focus()
                            page.wait_for_timeout(300)
                        steps.append("[TAGUI_STEP:TEXTBOX_CLICKED]")
                    except Exception as exc:
                        steps.append("[TAGUI_STEP:TEXTBOX_NOT_FOCUSED]")
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError(f"Could not focus X composer textbox: {exc}") from exc

                    # Step 4: Enter/paste post text using real keyboard input so React enables the Post button
                    try:
                        clean_text = text.replace("\r\n", "\n").strip()
                        textbox.click()
                        page.wait_for_timeout(300)
                        page.keyboard.insert_text(clean_text)
                        page.keyboard.press("Space")
                        page.keyboard.press("Backspace")
                        page.wait_for_timeout(1200)
                        entered = page.evaluate(
                            "() => { const el = document.querySelector('main textarea[aria-multiline=\"true\"], main [data-testid=\"tweetTextarea_0\"]'); return el ? ((el.value !== undefined ? el.value : el.innerText) || '').trim().length : 0; }"
                        )
                        if int(entered or 0) == 0:
                            textbox.fill(clean_text)
                            page.wait_for_timeout(600)
                            textbox.press("End")
                            page.keyboard.press("Space")
                            page.keyboard.press("Backspace")
                            page.wait_for_timeout(800)
                            entered = page.evaluate(
                                "() => { const el = document.querySelector('main textarea[aria-multiline=\"true\"], main [data-testid=\"tweetTextarea_0\"]'); return el ? ((el.value !== undefined ? el.value : el.innerText) || '').trim().length : 0; }"
                            )
                        if int(entered or 0) == 0:
                            steps.append("[TAGUI_STEP:TEXT_PASTE_FAILED]")
                            page.screenshot(path=str(screenshot_path))
                            raise RuntimeError("Entered post text did not register in X composer DOM.")
                        steps.append("[TAGUI_STEP:TEXT_PASTED]")
                    except RuntimeError:
                        raise
                    except Exception as exc:
                        steps.append("[TAGUI_STEP:TEXT_PASTE_FAILED]")
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError(f"Failed entering text into X composer: {exc}") from exc

                    # Step 5: Attach image (if available) and verify preview before clicking Post
                    if has_image and valid_img is not None:
                        try:
                            file_input = page.locator(X_FILE_INPUT_SELECTOR).first
                            file_input.set_input_files(str(valid_img))
                            wait_upload_ms = max(12000, int(self.settings.TAGUI_WAIT_UPLOAD_SECONDS) * 1000)
                            page.locator(X_ATTACHMENT_SELECTOR).first.wait_for(state="visible", timeout=wait_upload_ms)
                            steps.append("[TAGUI_STEP:IMAGE_ATTACHED]")
                        except Exception as exc:
                            steps.append("[TAGUI_STEP:IMAGE_NOT_ATTACHED]")
                            page.screenshot(path=str(screenshot_path))
                            raise RuntimeError(f"Image failed to attach in X composer ({valid_img.name}): {exc}") from exc
                    else:
                        steps.append("[TAGUI_STEP:IMAGE_SKIPPED_NO_FILE]")

                    # Step 6: Click enabled Post button cleanly (with XDS fallback, wake, DOM click & Ctrl+Enter)
                    try:
                        post_btn = page.locator(X_POST_BUTTON_SELECTOR).first
                        try:
                            post_btn.wait_for(state="visible", timeout=6000)
                        except Exception:
                            post_btn = page.locator("main button").filter(has_text=re.compile(r"^\s*Post\s*$")).first
                            post_btn.wait_for(state="visible", timeout=6000)

                        post_btn.scroll_into_view_if_needed()
                        # If React kept button disabled after fill, wake input state with Space/Backspace
                        if post_btn.is_disabled() or (post_btn.get_attribute("aria-disabled") == "true"):
                            textbox.click()
                            page.keyboard.press("End")
                            page.keyboard.press("Space")
                            page.keyboard.press("Backspace")
                            page.wait_for_timeout(800)

                        clicked = False
                        try:
                            post_btn.click(timeout=6000)
                            clicked = True
                        except Exception:
                            pass

                        if not clicked:
                            try:
                                post_btn.evaluate("el => { el.disabled = false; el.removeAttribute('disabled'); el.click(); }")
                                clicked = True
                            except Exception:
                                pass

                        if not clicked:
                            textbox.click()
                            page.keyboard.press("Control+Enter")

                        steps.append("[TAGUI_STEP:POST_CLICKED]")
                    except Exception as exc:
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError(f"Failed clicking X Post button: {exc}") from exc

                    # Step 7: Confirm submission (toast OR composer cleared) & capture tweet link if shown
                    page.wait_for_timeout(4500)
                    confirmed_state = page.evaluate(
                        """() => {
                            const toast = document.body ? document.body.innerText : '';
                            const hasSentToast = /your post was sent/i.test(toast);
                            const el = document.querySelector('main textarea[aria-multiline="true"], main [data-testid="tweetTextarea_0"]');
                            const curLen = el ? (((el.value !== undefined ? el.value : el.innerText) || '').trim().length) : 0;
                            const viewLink = document.querySelector('a[href*="/status/"]');
                            return {
                                sent: hasSentToast || curLen === 0,
                                statusUrl: viewLink ? viewLink.href : null,
                            };
                        }"""
                    )
                    if confirmed_state and confirmed_state.get("statusUrl"):
                        published_url = str(confirmed_state["statusUrl"])
                    if confirmed_state and confirmed_state.get("sent"):
                        steps.append("[TAGUI_STEP:POST_CONFIRMED]")
                        steps.append("Post published successfully")
                    else:
                        steps.append("[TAGUI_STEP:POST_CLICK_UNVERIFIED]")
                        page.screenshot(path=str(screenshot_path))
                        raise RuntimeError("Clicked Post button, but X composer did not clear or show confirmation.")
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass

            return {
                "ok": True,
                "engine": "playwright",
                "tagui_missing": False,
                "script_path": str(screenshot_path),
                "external_post_id": f"pw-{workflow_id[:8]}",
                "publication_url": published_url,
                "has_image": has_image,
                "duration_s": round(time.perf_counter() - t0, 3),
                "returncode": 0,
                "display": linux_display or ("headless" if use_headless else None),
                "raw_output": "\n".join(steps),
            }
        except Exception as exc:
            error_msg = f"Playwright X watchdog timeout ({watchdog_s}s): {exc}" if timed_out.is_set() else str(exc)
            logger.warning("Playwright X publishing failed (%s): %s", workflow_id, error_msg)
            return {
                "ok": False,
                "engine": "playwright",
                "tagui_missing": False,
                "script_path": str(screenshot_path),
                "has_image": has_image,
                "duration_s": round(time.perf_counter() - t0, 3),
                "returncode": 1,
                "display": linux_display or ("headless" if use_headless else None),
                "raw_output": "\n".join(steps),
                "error": error_msg,
            }
        finally:
            timer.cancel()
