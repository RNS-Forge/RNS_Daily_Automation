from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

from config.settings import get_settings

logger = logging.getLogger(__name__)


def copy_to_clipboard(text: str) -> dict[str, Any]:
    try:
        import win32clipboard
        import win32con

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()
        return {"ok": True, "chars": len(text)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def focus_chrome_window() -> dict[str, Any]:
    """Bring an open Google Chrome window to the foreground using Pywinauto."""
    try:
        from pywinauto import Desktop

        for win in Desktop(backend="uia").windows():
            title = (win.window_text() or "").strip()
            if "Chrome" in title:
                try:
                    if win.get_show_state() == 2:
                        win.restore()
                    win.set_focus()
                    return {"ok": True, "title": title}
                except Exception as exc:
                    return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": "No open Chrome window detected."}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def open_manual_publish_in_chrome(
    platform: str,
    post_text: str,
    image_path: Optional[str] = None,
) -> dict[str, Any]:
    """
    Authorized manual publishing helper using the user's already-logged-in Chrome browser.
    Copies approved post text to Windows clipboard, opens the official compose page in Chrome,
    focuses Chrome with Pywinauto, and reveals the generated image in Windows Explorer.
    """
    settings = get_settings()
    chrome_path = settings.resolved_chrome_path
    target_url = (
        "https://www.linkedin.com/feed/"
        if platform == "linkedin"
        else "https://x.com/compose/post"
    )
    clip = copy_to_clipboard(post_text)
    focus_res = None
    if chrome_path:
        subprocess.Popen([chrome_path, target_url])
        time.sleep(1.0)
        focus_res = focus_chrome_window()

    if image_path and Path(image_path).is_file():
        subprocess.Popen(["explorer.exe", f"/select,{Path(image_path).resolve()}"])

    return {
        "ok": bool(chrome_path),
        "platform": platform,
        "url": target_url,
        "clipboard": clip,
        "chrome_focus": focus_res,
        "image_revealed": bool(image_path and Path(image_path).is_file()),
    }


def open_gemini_chat_for_image(prompt: str, downloads_dir: Path) -> dict[str, Any]:
    """
    Copy the generated image prompt to clipboard and open Gemini Chat in the user's
    already-logged-in Chrome browser, plus open Posting Activity/downloads in Explorer.
    """
    settings = get_settings()
    chrome_path = settings.resolved_chrome_path
    gemini_url = settings.GEMINI_CHAT_URL
    clip = copy_to_clipboard(prompt)
    downloads_dir.mkdir(parents=True, exist_ok=True)
    focus_res = None
    if chrome_path:
        subprocess.Popen([chrome_path, gemini_url])
        time.sleep(1.0)
        focus_res = focus_chrome_window()

    return {
        "ok": bool(chrome_path),
        "url": gemini_url,
        "clipboard": clip,
        "chrome_focus": focus_res,
        "downloads_dir": str(downloads_dir.resolve()),
    }
