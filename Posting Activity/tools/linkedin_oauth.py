from __future__ import annotations

import http.server
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from config.settings import PROJECT_ROOT, get_settings, reset_settings_cache

LINKEDIN_AUTH_URL = "https://www.linkedin.com/oauth/v2/authorization"
LINKEDIN_TOKEN_URL = "https://www.linkedin.com/oauth/v2/accessToken"
LINKEDIN_USERINFO_URL = "https://api.linkedin.com/v2/userinfo"


def _upsert_env_vars(updates: dict[str, str], env_path: Optional[Path] = None) -> None:
    target = env_path or (PROJECT_ROOT / ".env")
    lines = target.read_text(encoding="utf-8").splitlines() if target.is_file() else []
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        matched_key = None
        for key in list(remaining.keys()):
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                matched_key = key
                break
        if matched_key is not None:
            new_lines.append(f"{matched_key}={remaining.pop(matched_key)}")
        else:
            new_lines.append(line)
    for key, val in remaining.items():
        new_lines.append(f"{key}={val}")
    target.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    reset_settings_cache()


def exchange_linkedin_code(code: str) -> dict[str, Any]:
    settings = get_settings()
    if not settings.LINKEDIN_CLIENT_ID or not settings.LINKEDIN_CLIENT_SECRET:
        raise RuntimeError("LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET must be set in .env.")

    with httpx.Client(timeout=20.0) as client:
        tok_resp = client.post(
            LINKEDIN_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": settings.LINKEDIN_REDIRECT_URI,
                "client_id": settings.LINKEDIN_CLIENT_ID,
                "client_secret": settings.LINKEDIN_CLIENT_SECRET,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if tok_resp.status_code >= 400:
            raise RuntimeError(f"LinkedIn token exchange failed ({tok_resp.status_code}): {tok_resp.text}")
        access_token = tok_resp.json().get("access_token")
        if not access_token:
            raise RuntimeError("LinkedIn did not return an access_token.")

        info_resp = client.get(
            LINKEDIN_USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if info_resp.status_code >= 400:
            raise RuntimeError(f"LinkedIn userinfo failed ({info_resp.status_code}): {info_resp.text}")
        sub = info_resp.json().get("sub")
        if not sub:
            raise RuntimeError("LinkedIn userinfo missing 'sub' member ID.")
        person_urn = f"urn:li:person:{sub}"

    _upsert_env_vars(
        {
            "LINKEDIN_ACCESS_TOKEN": access_token,
            "LINKEDIN_PERSON_URN": person_urn,
        }
    )
    return {"ok": True, "person_urn": person_urn}


def run_linkedin_oauth_flow(timeout_seconds: int = 180) -> dict[str, Any]:
    """
    Launch official LinkedIn OAuth 2.0 flow in Chrome using a temporary local callback server
    matching LINKEDIN_REDIRECT_URI (free Share on LinkedIn personal profile access).
    """
    settings = get_settings()
    if not settings.LINKEDIN_CLIENT_ID or not settings.LINKEDIN_CLIENT_SECRET:
        raise RuntimeError(
            "Set LINKEDIN_CLIENT_ID and LINKEDIN_CLIENT_SECRET in .env first "
            "(create a free app at https://www.linkedin.com/developers/apps with 'Share on LinkedIn' + OpenID Connect)."
        )

    parsed = urlparse(settings.LINKEDIN_REDIRECT_URI)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 8000
    expected_path = parsed.path or "/callback"

    captured: dict[str, Optional[str]] = {"code": None, "error": None}
    done_evt = threading.Event()

    class CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            req_parsed = urlparse(self.path)
            if req_parsed.path != expected_path:
                self.send_response(404)
                self.end_headers()
                return
            qs = parse_qs(req_parsed.query)
            captured["code"] = (qs.get("code") or [None])[0]
            captured["error"] = (qs.get("error_description") or qs.get("error") or [None])[0]
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            body = (
                "<h2>LinkedIn authorization received.</h2>"
                "<p>You can close this tab and return to the AI Content Automation CLI.</p>"
            )
            self.wfile.write(body.encode("utf-8"))
            done_evt.set()

        def log_message(self, _format, *args):
            return

    server = http.server.HTTPServer((host, port), CallbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        auth_url = f"{LINKEDIN_AUTH_URL}?" + urlencode(
            {
                "response_type": "code",
                "client_id": settings.LINKEDIN_CLIENT_ID,
                "redirect_uri": settings.LINKEDIN_REDIRECT_URI,
                "state": "ai_content_automation",
                "scope": "openid profile w_member_social",
            }
        )
        chrome_path = settings.resolved_chrome_path
        if chrome_path:
            subprocess.Popen([chrome_path, auth_url])
        else:
            return {"ok": False, "authorize_url": auth_url, "error": "Chrome not found; open authorize_url manually."}

        if not done_evt.wait(timeout=timeout_seconds):
            raise TimeoutError("Timed out waiting for LinkedIn OAuth callback in Chrome.")
        if captured["error"]:
            raise RuntimeError(f"LinkedIn OAuth error: {captured['error']}")
        if not captured["code"]:
            raise RuntimeError("LinkedIn callback did not include an authorization code.")
        return exchange_linkedin_code(captured["code"])
    finally:
        server.shutdown()
        server.server_close()
