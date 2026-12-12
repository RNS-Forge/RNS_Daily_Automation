from __future__ import annotations

import uuid

import pytest

from repositories.topic_repository import TopicRepository
from repositories.workflow_repository import WorkflowRepository
from services.database_service import get_db_service


@pytest.fixture(scope="module")
def supabase_available():
    db = get_db_service()
    health = db.health_check()
    if not health.get("ok"):
        pytest.skip(f"Supabase unavailable in this environment: {health.get('error')}")
    db.run_migrations()
    return db


def test_supabase_crud_and_duplicate_prevention(supabase_available):
    wf_repo = WorkflowRepository(supabase_available)
    topic_repo = TopicRepository(supabase_available)
    wf_id = f"wf-test-{uuid.uuid4().hex[:8]}"

    wf = wf_repo.create_workflow(workflow_id=wf_id, thread_id=f"thread-{wf_id}", command="start")
    assert wf["workflow_id"] == wf_id

    fp = f"fp-test-{uuid.uuid4().hex}"
    saved = topic_repo.save_discovered_topics(
        wf_id,
        [
            {
                "topic": "Supabase Integration Test Topic",
                "article_title": "Supabase Integration Test Topic",
                "source_url": f"https://example.com/{wf_id}",
                "source_name": "Test Suite",
                "topic_score": 88.0,
                "content_fingerprint": fp,
                "raw_snippet": "Test snippet",
            }
        ],
    )
    assert len(saved) == 1

    # Duplicate fingerprint must be skipped by ON CONFLICT DO NOTHING
    dup = topic_repo.save_discovered_topics(
        wf_id,
        [
            {
                "topic": "Supabase Integration Test Topic",
                "article_title": "Supabase Integration Test Topic",
                "source_url": f"https://example.com/{wf_id}",
                "source_name": "Test Suite",
                "topic_score": 88.0,
                "content_fingerprint": fp,
                "raw_snippet": "Test snippet",
            }
        ],
    )
    assert len(dup) == 0

    # Clean up test row (CASCADE removes child discovered_topics row)
    with supabase_available.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM public.workflows WHERE workflow_id = %s;", (wf_id,))
        conn.commit()
