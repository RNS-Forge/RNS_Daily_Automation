from __future__ import annotations

from datetime import datetime
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class AgentLogRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def log_agent_execution(
        self,
        workflow_id: str,
        agent_name: str,
        execution_status: str,
        input_summary: str,
        output_summary: str,
        error_message: Optional[str],
        retry_count: int,
        started_at: datetime,
        completed_at: datetime,
        execution_duration: float,
    ) -> dict[str, Any]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.agent_execution_logs
                        (workflow_id, agent_name, execution_status, input_summary, output_summary,
                         error_message, retry_count, started_at, completed_at, execution_duration)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        agent_name,
                        execution_status,
                        input_summary[:1000],
                        output_summary[:1000],
                        error_message[:1000] if error_message else None,
                        retry_count,
                        started_at,
                        completed_at,
                        execution_duration,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_logs_for_workflow(self, workflow_id: str) -> list[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM public.agent_execution_logs
                    WHERE workflow_id = %s
                    ORDER BY started_at ASC;
                    """,
                    (workflow_id,),
                )
                return [dict(r) for r in cur.fetchall()]
