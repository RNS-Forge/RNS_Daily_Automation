from __future__ import annotations

import json
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class ContentRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def upsert_generated_content(
        self,
        workflow_id: str,
        topic_id: Optional[str],
        platform: str,
        post_title: str,
        post_content: str,
        hashtags: list[str],
        content_fingerprint: str,
        content_status: str,
        image_path: Optional[str] = None,
        image_metadata: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.generated_content
                        (workflow_id, topic_id, platform, post_title, post_content, hashtags,
                         image_path, image_metadata, content_fingerprint, content_status)
                    VALUES (%s, %s::uuid, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s, %s)
                    ON CONFLICT (workflow_id, platform) DO UPDATE SET
                        post_title = EXCLUDED.post_title,
                        post_content = EXCLUDED.post_content,
                        hashtags = EXCLUDED.hashtags,
                        image_path = COALESCE(EXCLUDED.image_path, public.generated_content.image_path),
                        image_metadata = CASE
                            WHEN EXCLUDED.image_metadata = '{}'::jsonb THEN public.generated_content.image_metadata
                            ELSE EXCLUDED.image_metadata
                        END,
                        content_fingerprint = EXCLUDED.content_fingerprint,
                        content_status = EXCLUDED.content_status,
                        updated_at = NOW()
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        topic_id,
                        platform,
                        post_title,
                        post_content,
                        json.dumps(hashtags),
                        image_path,
                        json.dumps(image_metadata or {}),
                        content_fingerprint,
                        content_status,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def attach_image_to_content(
        self, workflow_id: str, image_path: str, image_metadata: dict[str, Any]
    ) -> None:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE public.generated_content
                    SET image_path = %s, image_metadata = %s::jsonb, updated_at = NOW()
                    WHERE workflow_id = %s;
                    """,
                    (image_path, json.dumps(image_metadata), workflow_id),
                )
            conn.commit()

    def save_image_asset(
        self,
        workflow_id: str,
        filename: str,
        storage_path: str,
        storage_backend: str,
        file_type: str,
        file_size: int,
        width: int,
        height: int,
        generation_provider: str,
        generation_status: str,
        prompt_used: str,
    ) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.image_assets
                        (workflow_id, filename, storage_path, storage_backend, file_type, file_size,
                         width, height, generation_provider, generation_status, prompt_used)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        filename,
                        storage_path,
                        storage_backend,
                        file_type,
                        file_size,
                        width,
                        height,
                        generation_provider,
                        generation_status,
                        prompt_used,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_content_by_workflow(self, workflow_id: str) -> dict[str, dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.generated_content WHERE workflow_id = %s;",
                    (workflow_id,),
                )
                rows = cur.fetchall()
        return {r["platform"]: dict(r) for r in rows}
