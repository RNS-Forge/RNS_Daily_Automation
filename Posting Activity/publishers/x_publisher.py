from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Optional

import requests
from requests_oauthlib import OAuth1

from agents.db_manager_agent import DBManagerAgent
from config.settings import get_settings
from agents.tagui_monitor_agent import TagUIMonitorAgent
from publishers.x_playwright_publisher import XPlaywrightPublisher
from publishers.x_tagui_publisher import XTagUIPublisher
from repositories.publication_repository import PublicationRepository

logger = logging.getLogger(__name__)

X_MEDIA_UPLOAD_URL = "https://upload.twitter.com/1.1/media/upload.json"
X_TWEETS_URL = "https://api.twitter.com/2/tweets"


class XPublisher:
    """Official X (Twitter) API v2 publisher with OAuth 1.0a media upload and idempotency."""

    def __init__(self, pub_repo: Optional[PublicationRepository] = None):
        self.settings = get_settings()
        self.pub_repo = pub_repo or PublicationRepository()

    def is_configured(self) -> bool:
        return bool(
            self.settings.X_API_KEY
            and self.settings.X_API_SECRET
            and self.settings.X_ACCESS_TOKEN
            and self.settings.X_ACCESS_TOKEN_SECRET
        )

    def _oauth1(self) -> OAuth1:
        return OAuth1(
            self.settings.X_API_KEY,
            self.settings.X_API_SECRET,
            self.settings.X_ACCESS_TOKEN,
            self.settings.X_ACCESS_TOKEN_SECRET,
        )

    def _upload_media(self, auth: OAuth1, image_path: Path) -> str:
        with image_path.open("rb") as fh:
            resp = requests.post(X_MEDIA_UPLOAD_URL, auth=auth, files={"media": fh}, timeout=35)
        if resp.status_code >= 400:
            raise RuntimeError(f"X media upload HTTP {resp.status_code}: {resp.text[:300]}")
        media_id = resp.json().get("media_id_string")
        if not media_id:
            raise RuntimeError(f"X media upload missing media_id_string: {resp.text[:300]}")
        return str(media_id)

    def publish(
        self,
        workflow_id: str,
        content_id: Optional[str],
        text: str,
        image_path: Optional[str] = None,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
        idempotency_key = f"{workflow_id}:x:{fingerprint[:16]}"

        existing = self.pub_repo.get_publication(workflow_id, "x")
        if existing and existing["publication_status"] in ("PUBLISHED", "MOCK_PUBLISHED"):
            return {
                "publication_status": existing["publication_status"],
                "external_post_id": existing.get("external_post_id"),
                "publication_url": existing.get("publication_url"),
                "error_message": None,
                "duplicate_prevented": True,
            }

        if self.pub_repo.has_published_fingerprint("x", fingerprint):
            err = "Duplicate X post fingerprint already published."
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="DUPLICATE_BLOCKED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                error_message=err,
            )
            return {
                "publication_status": "DUPLICATE_BLOCKED",
                "external_post_id": None,
                "publication_url": None,
                "error_message": err,
            }

        if len(text) > 280:
            err = f"X post exceeds 280 chars ({len(text)})."
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="FAILED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                error_message=err,
            )
            return {
                "publication_status": "FAILED",
                "external_post_id": None,
                "publication_url": None,
                "error_message": err,
            }

        if not test_mode:
            try:
                raw_prev = (
                    self.pub_repo.get_recent_published_texts("x", limit=25)
                    if callable(getattr(self.pub_repo, "get_recent_published_texts", None))
                    else []
                )
            except Exception:
                raw_prev = []
            if isinstance(raw_prev, list) and raw_prev:
                is_dup, _sim, dup_err = DBManagerAgent().check_post_duplicate(text, raw_prev)
                if is_dup:
                    self.pub_repo.upsert_publication(
                        workflow_id=workflow_id,
                        platform="x",
                        content_id=content_id,
                        publication_status="DUPLICATE_BLOCKED",
                        idempotency_key=idempotency_key,
                        content_fingerprint=fingerprint,
                        error_message=dup_err,
                    )
                    return {
                        "publication_status": "DUPLICATE_BLOCKED",
                        "external_post_id": None,
                        "publication_url": None,
                        "error_message": dup_err,
                    }

        if test_mode:
            mock_id = f"mock-x-{workflow_id[:8]}"
            mock_url = f"https://x.com/i/web/status/{mock_id}"
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="MOCK_PUBLISHED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                external_post_id=mock_id,
                publication_url=mock_url,
            )
            return {
                "publication_status": "MOCK_PUBLISHED",
                "external_post_id": mock_id,
                "publication_url": mock_url,
                "error_message": None,
            }

        if not self.is_configured():
            if self.settings.X_USE_PLAYWRIGHT or self.settings.X_USE_TAGUI:
                browser_res = (
                    XPlaywrightPublisher().publish(workflow_id=workflow_id, text=text, image_path=image_path)
                    if self.settings.X_USE_PLAYWRIGHT
                    else XTagUIPublisher().publish(workflow_id=workflow_id, text=text, image_path=image_path)
                )
                tagui_monitor = TagUIMonitorAgent().inspect(
                    workflow_id=workflow_id,
                    tag_result=browser_res,
                    image_path=image_path,
                )
                if browser_res.get("ok"):
                    ext_id = browser_res.get("external_post_id") or f"pw-{workflow_id[:8]}"
                    pub_url = browser_res.get("publication_url")
                    self.pub_repo.upsert_publication(
                        workflow_id=workflow_id,
                        platform="x",
                        content_id=content_id,
                        publication_status="PUBLISHED",
                        idempotency_key=idempotency_key,
                        content_fingerprint=fingerprint,
                        external_post_id=ext_id,
                        publication_url=pub_url,
                    )
                    return {
                        "publication_status": "PUBLISHED",
                        "external_post_id": ext_id,
                        "publication_url": pub_url,
                        "script_path": browser_res.get("script_path"),
                        "tagui_monitor_report": tagui_monitor,
                        "error_message": None,
                    }

                status = "MANUAL_PENDING" if browser_res.get("tagui_missing") else "FAILED"
                err_msg = self.settings.redact_secrets(browser_res.get("error") or "X browser publishing failed.")
                self.pub_repo.upsert_publication(
                    workflow_id=workflow_id,
                    platform="x",
                    content_id=content_id,
                    publication_status=status,
                    idempotency_key=idempotency_key,
                    content_fingerprint=fingerprint,
                    error_message=err_msg,
                )
                return {
                    "publication_status": status,
                    "external_post_id": None,
                    "publication_url": None,
                    "script_path": browser_res.get("script_path"),
                    "tagui_monitor_report": tagui_monitor,
                    "error_message": err_msg,
                }

            msg = "X API credentials missing (or credits unconfigured); saved draft for manual publishing."
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="MANUAL_PENDING",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                error_message=msg,
            )
            return {
                "publication_status": "MANUAL_PENDING",
                "external_post_id": None,
                "publication_url": None,
                "error_message": msg,
            }

        try:
            auth = self._oauth1()
            payload: dict[str, Any] = {"text": text}
            if image_path and Path(image_path).is_file():
                media_id = self._upload_media(auth, Path(image_path))
                payload["media"] = {"media_ids": [media_id]}

            resp = requests.post(X_TWEETS_URL, auth=auth, json=payload, timeout=30)
            if resp.status_code >= 400:
                raise RuntimeError(f"X API HTTP {resp.status_code}: {resp.text[:400]}")

            tweet_id = str((resp.json().get("data") or {}).get("id") or "")
            tweet_url = f"https://x.com/i/web/status/{tweet_id}" if tweet_id else None
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="PUBLISHED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                external_post_id=tweet_id,
                publication_url=tweet_url,
            )
            return {
                "publication_status": "PUBLISHED",
                "external_post_id": tweet_id,
                "publication_url": tweet_url,
                "error_message": None,
            }
        except Exception as exc:
            err = self.settings.redact_secrets(str(exc))
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="x",
                content_id=content_id,
                publication_status="FAILED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                error_message=err,
            )
            return {
                "publication_status": "FAILED",
                "external_post_id": None,
                "publication_url": None,
                "error_message": err,
            }

    def confirm_manual_publish(
        self,
        workflow_id: str,
        content_id: Optional[str],
        text: str,
        publication_url: Optional[str] = None,
    ) -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
        idempotency_key = f"{workflow_id}:x:{fingerprint[:16]}"
        self.pub_repo.upsert_publication(
            workflow_id=workflow_id,
            platform="x",
            content_id=content_id,
            publication_status="PUBLISHED",
            idempotency_key=idempotency_key,
            content_fingerprint=fingerprint,
            external_post_id="manual-chrome",
            publication_url=publication_url,
            error_message=None,
        )
        return {
            "publication_status": "PUBLISHED",
            "external_post_id": "manual-chrome",
            "publication_url": publication_url,
            "error_message": None,
        }
