from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class PublicationRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def has_published_fingerprint(self, platform: str, content_fingerprint: str) -> bool:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM public.publications
                    WHERE platform = %s AND content_fingerprint = %s
                      AND publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED')
                    LIMIT 1;
                    """,
                    (platform, content_fingerprint),
                )
                return cur.fetchone() is not None

    def get_publication(self, workflow_id: str, platform: str) -> Optional[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM public.publications
                    WHERE workflow_id = %s AND platform = %s;
                    """,
                    (workflow_id, platform),
                )
                row = cur.fetchone()
        return dict(row) if row else None

    def upsert_publication(
        self,
        workflow_id: str,
        platform: str,
        content_id: Optional[str],
        publication_status: str,
        idempotency_key: str,
        content_fingerprint: str,
        external_post_id: Optional[str] = None,
        publication_url: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> dict[str, Any]:
        pub_time = (
            datetime.now(timezone.utc)
            if publication_status in ("PUBLISHED", "MOCK_PUBLISHED")
            else None
        )
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.publications
                        (workflow_id, platform, content_id, publication_status, external_post_id,
                         publication_url, idempotency_key, content_fingerprint, published_at, error_message)
                    VALUES (%s, %s, %s::uuid, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (workflow_id, platform) DO UPDATE SET
                        publication_status = EXCLUDED.publication_status,
                        external_post_id = COALESCE(EXCLUDED.external_post_id, public.publications.external_post_id),
                        publication_url = COALESCE(EXCLUDED.publication_url, public.publications.publication_url),
                        published_at = COALESCE(EXCLUDED.published_at, public.publications.published_at),
                        error_message = EXCLUDED.error_message
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        platform,
                        content_id,
                        publication_status,
                        external_post_id,
                        publication_url,
                        idempotency_key,
                        content_fingerprint,
                        pub_time,
                        error_message,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_pending_x_publications(self, limit: int = 5) -> list[dict[str, Any]]:
        """Return approved X posts currently waiting for local Windows TagUI/manual publishing."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT p.workflow_id, p.content_id, gc.post_content, gc.image_path,
                           gc.image_metadata, w.approval_status
                    FROM public.publications p
                    JOIN public.workflows w ON w.workflow_id = p.workflow_id
                    JOIN public.generated_content gc
                      ON gc.workflow_id = p.workflow_id AND gc.platform = 'x'
                    WHERE p.platform = 'x'
                      AND p.publication_status = 'MANUAL_PENDING'
                      AND w.approval_status IN ('APPROVE_BOTH', 'APPROVE_X_ONLY')
                    ORDER BY w.started_at DESC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
                return [dict(r) for r in cur.fetchall()]

    def get_recent_published_texts(self, platform: str, limit: int = 25) -> list[str]:
        """Return recent published post bodies for >50% duplicate checking."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT gc.post_content
                    FROM public.publications p
                    JOIN public.generated_content gc
                      ON gc.workflow_id = p.workflow_id AND gc.platform = p.platform
                    WHERE p.platform = %s
                      AND p.publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED')
                    ORDER BY p.published_at DESC NULLS LAST
                    LIMIT %s;
                    """,
                    (platform, int(limit)),
                )
                return [str(r["post_content"]) for r in cur.fetchall() if r.get("post_content")]
