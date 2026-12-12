from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from services.database_service import DatabaseService, get_db_service


class EmailRepository:
    def __init__(self, db: Optional[DatabaseService] = None):
        self.db = db or get_db_service()

    def has_sent_report(self, workflow_id: str) -> bool:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT 1 FROM public.email_reports
                    WHERE workflow_id = %s AND delivery_status = 'SENT'
                    LIMIT 1;
                    """,
                    (workflow_id,),
                )
                return cur.fetchone() is not None

    def save_email_report(
        self,
        workflow_id: str,
        recipient: str,
        subject: str,
        report_body_text: str,
        report_body_html: str,
        delivery_status: str,
        attempt_count: int,
        error_message: Optional[str] = None,
    ) -> dict[str, Any]:
        sent_at = datetime.now(timezone.utc) if delivery_status == "SENT" else None
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO public.email_reports
                        (workflow_id, recipient, subject, report_body_text, report_body_html,
                         delivery_status, attempt_count, sent_at, error_message)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING *;
                    """,
                    (
                        workflow_id,
                        recipient,
                        subject,
                        report_body_text,
                        report_body_html,
                        delivery_status,
                        attempt_count,
                        sent_at,
                        error_message,
                    ),
                )
                row = cur.fetchone()
            conn.commit()
        return dict(row)

    def get_latest_report(self) -> Optional[dict[str, Any]]:
        with self.db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM public.email_reports ORDER BY created_at DESC LIMIT 1;")
                row = cur.fetchone()
        return dict(row) if row else None
