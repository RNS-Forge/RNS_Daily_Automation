from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any, Optional

import httpx

from agents.db_manager_agent import DBManagerAgent
from config.settings import get_settings
from repositories.publication_repository import PublicationRepository

logger = logging.getLogger(__name__)

LINKEDIN_IMAGES_INIT_URL = "https://api.linkedin.com/rest/images?action=initializeUpload"
LINKEDIN_POSTS_URL = "https://api.linkedin.com/rest/posts"


class LinkedInPublisher:
    """Official LinkedIn Posts API (/rest/posts) publisher with idempotency and test mode."""

    def __init__(self, pub_repo: Optional[PublicationRepository] = None):
        self.settings = get_settings()
        self.pub_repo = pub_repo or PublicationRepository()

    def is_configured(self) -> bool:
        return bool(self.settings.LINKEDIN_ACCESS_TOKEN and self.settings.LINKEDIN_PERSON_URN)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.LINKEDIN_ACCESS_TOKEN}",
            "X-Restli-Protocol-Version": "2.0.0",
            "Linkedin-Version": self.settings.LINKEDIN_API_VERSION,
            "Content-Type": "application/json",
        }

    def _upload_image(self, image_path: Path) -> str:
        with httpx.Client(timeout=40.0) as client:
            init_resp = client.post(
                LINKEDIN_IMAGES_INIT_URL,
                headers=self._headers(),
                json={"initializeUploadRequest": {"owner": self.settings.LINKEDIN_PERSON_URN}},
            )
            init_resp.raise_for_status()
            value = init_resp.json().get("value", {})
            upload_url = value.get("uploadUrl")
            image_urn = value.get("image")
            if not upload_url or not image_urn:
                raise RuntimeError(f"Unexpected LinkedIn initializeUpload payload: {init_resp.text}")

            put_resp = client.put(
                upload_url,
                content=image_path.read_bytes(),
                headers={
                    "Authorization": f"Bearer {self.settings.LINKEDIN_ACCESS_TOKEN}",
                    "Content-Type": "application/octet-stream",
                },
            )
            put_resp.raise_for_status()
            return image_urn

    def publish(
        self,
        workflow_id: str,
        content_id: Optional[str],
        text: str,
        image_path: Optional[str] = None,
        test_mode: bool = False,
    ) -> dict[str, Any]:
        fingerprint = hashlib.sha256(text.strip().encode("utf-8")).hexdigest()
        idempotency_key = f"{workflow_id}:linkedin:{fingerprint[:16]}"

        # Reconcile prior success before retrying
        existing = self.pub_repo.get_publication(workflow_id, "linkedin")
        if existing and existing["publication_status"] in ("PUBLISHED", "MOCK_PUBLISHED"):
            return {
                "publication_status": existing["publication_status"],
                "external_post_id": existing.get("external_post_id"),
                "publication_url": existing.get("publication_url"),
                "error_message": None,
                "duplicate_prevented": True,
            }

        if self.pub_repo.has_published_fingerprint("linkedin", fingerprint):
            err = "Duplicate LinkedIn post fingerprint already published."
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="linkedin",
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

        if not test_mode:
            try:
                raw_prev = (
                    self.pub_repo.get_recent_published_texts("linkedin", limit=25)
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
                        platform="linkedin",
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
            mock_id = f"urn:li:share:mock-{workflow_id[:8]}"
            mock_url = f"https://www.linkedin.com/feed/update/{mock_id}/"
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="linkedin",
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
            msg = "LinkedIn API credentials missing; saved ready-to-publish content for manual posting."
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="linkedin",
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
            payload: dict[str, Any] = {
                "author": self.settings.LINKEDIN_PERSON_URN,
                "commentary": text,
                "visibility": "PUBLIC",
                "distribution": {
                    "feedDistribution": "MAIN_FEED",
                    "targetEntities": [],
                    "thirdPartyDistributionChannels": [],
                },
                "lifecycleState": "PUBLISHED",
                "isReshareDisabledByAuthor": False,
            }
            if image_path and Path(image_path).is_file():
                image_urn = self._upload_image(Path(image_path))
                payload["content"] = {"media": {"title": "AI Industry Brief", "id": image_urn}}

            with httpx.Client(timeout=30.0) as client:
                resp = client.post(LINKEDIN_POSTS_URL, headers=self._headers(), json=payload)
            if resp.status_code >= 400:
                raise RuntimeError(f"LinkedIn API HTTP {resp.status_code}: {resp.text[:400]}")

            post_id = resp.headers.get("x-restli-id") or resp.headers.get("X-RestLi-Id") or ""
            post_url = f"https://www.linkedin.com/feed/update/{post_id}/" if post_id else None
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="linkedin",
                content_id=content_id,
                publication_status="PUBLISHED",
                idempotency_key=idempotency_key,
                content_fingerprint=fingerprint,
                external_post_id=post_id,
                publication_url=post_url,
            )
            return {
                "publication_status": "PUBLISHED",
                "external_post_id": post_id,
                "publication_url": post_url,
                "error_message": None,
            }
        except Exception as exc:
            err = self.settings.redact_secrets(str(exc))
            self.pub_repo.upsert_publication(
                workflow_id=workflow_id,
                platform="linkedin",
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
        idempotency_key = f"{workflow_id}:linkedin:{fingerprint[:16]}"
        self.pub_repo.upsert_publication(
            workflow_id=workflow_id,
            platform="linkedin",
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
