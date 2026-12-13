from __future__ import annotations

import json
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class TopicRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def existing_fingerprints(self) -> set[str]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT content_fingerprint FROM public.discovered_topics;")
                return {r["content_fingerprint"] for r in cur.fetchall()}

    def get_unselected_topics(self, limit: int = 10) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM public.discovered_topics
                    WHERE is_selected = FALSE
                    ORDER BY topic_score DESC, discovered_at DESC
                    LIMIT %s;
                    """,
                    (limit,),
                )
                return [dict(r) for r in cur.fetchall()]

    def save_discovered_topics(
        self, workflow_id: str, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                for cand in candidates:
                    cur.execute(
                        """
                        INSERT INTO public.discovered_topics
                            (workflow_id, topic, article_title, source_url, source_name,
                             published_at, topic_score, content_fingerprint, raw_snippet)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (content_fingerprint) DO NOTHING
                        RETURNING *;
                        """,
                        (
                            workflow_id,
                            cand["topic"],
                            cand["article_title"],
                            cand["source_url"],
                            cand["source_name"],
                            cand.get("published_at"),
                            float(cand.get("topic_score", 0.0)),
                            cand["content_fingerprint"],
                            cand.get("raw_snippet", ""),
                        ),
                    )
                    row = cur.fetchone()
                    if row:
                        saved.append(dict(row))
            conn.commit()
        return saved

    def mark_selected_topic(self, workflow_id: str, topic_id: str) -> None:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE public.discovered_topics SET is_selected = TRUE WHERE id = %s::uuid;",
                    (topic_id,),
                )
            conn.commit()

    def save_research_result(
        self,
        workflow_id: str,
        topic_id: Optional[str],
        research_summary: str,
        source_references: list[str],
        supporting_claims: list[str],
        research_status: str,
    ) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.research_results
                        (workflow_id, topic_id, research_summary, source_references, supporting_claims, research_status)
                    VALUES (%s, %s::uuid, %s, %s::jsonb, %s::jsonb, %s)
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        topic_id,
                        research_summary,
                        json.dumps(source_references),
                        json.dumps(supporting_claims),
                        research_status,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_processed_topic_keys(self) -> list[dict[str, Any]]:
        """Return all previously selected or published topics to prevent exact duplicates."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT dt.article_title, dt.source_url, dt.content_fingerprint, dt.discovered_at
                    FROM public.discovered_topics dt
                    LEFT JOIN public.workflows w ON w.workflow_id = dt.workflow_id
                    LEFT JOIN public.publications p ON p.workflow_id = dt.workflow_id
                    WHERE dt.is_selected = TRUE
                       OR p.publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED', 'AWAITING_APPROVAL')
                       OR (w.selected_topic IS NOT NULL AND w.workflow_status NOT IN ('FAILED', 'CANCELLED_TODAY', 'REJECTED'));
                    """
                )
                return [dict(r) for r in cur.fetchall()]

    def get_recent_topics_within_days(self, days: int = 2) -> list[dict[str, Any]]:
        """Return topics/posts selected or published within the last N days for related-topic cooldown."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT dt.article_title, dt.source_url, dt.content_fingerprint,
                           COALESCE(p.published_at, w.started_at, dt.discovered_at) AS activity_at
                    FROM public.discovered_topics dt
                    LEFT JOIN public.workflows w ON w.workflow_id = dt.workflow_id
                    LEFT JOIN public.publications p ON p.workflow_id = dt.workflow_id
                    WHERE (
                        dt.is_selected = TRUE
                        OR p.publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED', 'AWAITING_APPROVAL')
                    )
                    AND COALESCE(p.published_at, w.started_at, dt.discovered_at) >= NOW() - (%s * INTERVAL '1 day')
                    ORDER BY activity_at DESC;
                    """,
                    (int(days),),
                )
                return [dict(r) for r in cur.fetchall()]

    def get_recent_linkedin_templates(self, limit: int = 5) -> list[str]:
        """Return recent LinkedIn template_style IDs from workflow snapshots or generated content."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(
                        w.state_snapshot->'linkedin_content'->>'template_style',
                        gc.image_metadata->>'template_style'
                    ) AS template_style
                    FROM public.workflows w
                    LEFT JOIN public.generated_content gc
                      ON gc.workflow_id = w.workflow_id AND gc.platform = 'linkedin'
                    WHERE w.workflow_status NOT IN ('FAILED', 'CANCELLED_TODAY', 'REJECTED')
                      AND COALESCE(
                        w.state_snapshot->'linkedin_content'->>'template_style',
                        gc.image_metadata->>'template_style'
                      ) IS NOT NULL
                    ORDER BY w.started_at DESC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
                return [str(r["template_style"]) for r in cur.fetchall() if r.get("template_style")]

    def save_fact_check(
        self,
        workflow_id: str,
        topic_id: Optional[str],
        verification_status: str,
        verified_claims: list[str],
        unsupported_claims: list[str],
        reviewer_notes: str,
    ) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.fact_checks
                        (workflow_id, topic_id, verification_status, verified_claims, unsupported_claims, reviewer_notes)
                    VALUES (%s, %s::uuid, %s, %s::jsonb, %s::jsonb, %s)
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        topic_id,
                        verification_status,
                        json.dumps(verified_claims),
                        json.dumps(unsupported_claims),
                        reviewer_notes,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_processed_topic_keys(self) -> list[dict[str, Any]]:
        """Return all previously selected or published topics to prevent exact duplicates."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT DISTINCT dt.article_title, dt.source_url, dt.content_fingerprint, dt.discovered_at
                    FROM public.discovered_topics dt
                    LEFT JOIN public.workflows w ON w.workflow_id = dt.workflow_id
                    LEFT JOIN public.publications p ON p.workflow_id = dt.workflow_id
                    WHERE dt.is_selected = TRUE
                       OR p.publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED', 'AWAITING_APPROVAL')
                       OR (w.selected_topic IS NOT NULL AND w.workflow_status NOT IN ('FAILED', 'CANCELLED_TODAY', 'REJECTED'));
                    """
                )
                return [dict(r) for r in cur.fetchall()]

    def get_recent_topics_within_days(self, days: int = 2) -> list[dict[str, Any]]:
        """Return topics/posts selected or published within the last N days for related-topic cooldown."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT dt.article_title, dt.source_url, dt.content_fingerprint,
                           COALESCE(p.published_at, w.started_at, dt.discovered_at) AS activity_at
                    FROM public.discovered_topics dt
                    LEFT JOIN public.workflows w ON w.workflow_id = dt.workflow_id
                    LEFT JOIN public.publications p ON p.workflow_id = dt.workflow_id
                    WHERE (
                        dt.is_selected = TRUE
                        OR p.publication_status IN ('PUBLISHED', 'MOCK_PUBLISHED', 'AWAITING_APPROVAL')
                    )
                    AND COALESCE(p.published_at, w.started_at, dt.discovered_at) >= NOW() - (%s * INTERVAL '1 day')
                    ORDER BY activity_at DESC;
                    """,
                    (int(days),),
                )
                return [dict(r) for r in cur.fetchall()]

    def get_recent_linkedin_templates(self, limit: int = 5) -> list[str]:
        """Return recent LinkedIn template_style IDs from workflow snapshots or generated content."""
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(
                        w.state_snapshot->'linkedin_content'->>'template_style',
                        gc.image_metadata->>'template_style'
                    ) AS template_style
                    FROM public.workflows w
                    LEFT JOIN public.generated_content gc
                      ON gc.workflow_id = w.workflow_id AND gc.platform = 'linkedin'
                    WHERE w.workflow_status NOT IN ('FAILED', 'CANCELLED_TODAY', 'REJECTED')
                      AND COALESCE(
                        w.state_snapshot->'linkedin_content'->>'template_style',
                        gc.image_metadata->>'template_style'
                      ) IS NOT NULL
                    ORDER BY w.started_at DESC
                    LIMIT %s;
                    """,
                    (int(limit),),
                )
                return [str(r["template_style"]) for r in cur.fetchall() if r.get("template_style")]
