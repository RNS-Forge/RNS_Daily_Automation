from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class WorkflowRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def create_workflow(self, workflow_id: str, thread_id: str, command: str) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.workflows (workflow_id, thread_id, command, workflow_status)
                    VALUES (%s, %s, %s, 'RUNNING')
                    ON CONFLICT (workflow_id) DO UPDATE SET workflow_status = 'RUNNING'
                    RETURNING *;
                    """,
                    (workflow_id, thread_id, command),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def update_workflow(
        self,
        workflow_id: str,
        workflow_status: Optional[str] = None,
        selected_topic: Optional[str] = None,
        overall_result: Optional[str] = None,
        approval_status: Optional[str] = None,
        completed: bool = False,
        execution_duration: Optional[float] = None,
        state_snapshot: Optional[dict[str, Any]] = None,
    ) -> None:
        sets: list[str] = []
        params: list[Any] = []
        if workflow_status is not None:
            sets.append("workflow_status = %s")
            params.append(workflow_status)
        if selected_topic is not None:
            sets.append("selected_topic = %s")
            params.append(selected_topic)
        if overall_result is not None:
            sets.append("overall_result = %s")
            params.append(overall_result)
        if approval_status is not None:
            sets.append("approval_status = %s")
            params.append(approval_status)
        if completed:
            sets.append("completed_at = %s")
            params.append(datetime.now(timezone.utc))
        if execution_duration is not None:
            sets.append("execution_duration = %s")
            params.append(execution_duration)
        if state_snapshot is not None:
            sets.append("state_snapshot = %s::jsonb")
            params.append(json.dumps(state_snapshot, default=str))

        if not sets:
            return
        params.append(workflow_id)
        sql = f"UPDATE public.workflows SET {', '.join(sets)} WHERE workflow_id = %s;"
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
            conn.commit()

    def get_workflow(self, workflow_id: str) -> Optional[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM public.workflows WHERE workflow_id = %s;", (workflow_id,))
                row = cur.fetchone()
        return dict(row) if row else None

    def get_latest_workflow(self) -> Optional[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM public.workflows ORDER BY started_at DESC LIMIT 1;")
                row = cur.fetchone()
        return dict(row) if row else None

    def get_latest_resumable_workflow(self) -> Optional[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM public.workflows
                    WHERE workflow_status IN ('FAILED', 'PAUSED', 'AWAITING_APPROVAL', 'PARTIAL_SUCCESS', 'STOPPED')
                    ORDER BY started_at DESC
                    LIMIT 1;
                    """
                )
                row = cur.fetchone()
        return dict(row) if row else None

    def list_workflows(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM public.workflows ORDER BY started_at DESC LIMIT %s;",
                    (limit,),
                )
                return [dict(r) for r in cur.fetchall()]
