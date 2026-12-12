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
