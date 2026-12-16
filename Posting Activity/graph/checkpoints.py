from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from typing import Iterator

import psycopg
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver

from services.database_service import get_db_service

logger = logging.getLogger(__name__)


@contextmanager
def get_checkpointer(use_memory_fallback: bool = False) -> Iterator[PostgresSaver | MemorySaver]:
    """
    Provide the official LangGraph PostgreSQL Checkpointer backed by Supabase PostgreSQL.
    Retries transient SSL/OperationalError once before failing.
    """
    if use_memory_fallback:
        yield MemorySaver()
        return

    db = get_db_service()
    for attempt in range(2):
        dsn = db.resolve_dsn()
        try:
            with PostgresSaver.from_conn_string(dsn) as checkpointer:
                checkpointer.setup()
                yield checkpointer
                return
        except psycopg.OperationalError as exc:
            if attempt == 0:
                logger.warning("PostgresSaver SSL/connection error; retrying with fresh DSN: %s", exc)
                db.reset_pool()
                time.sleep(1.5)
                continue
            raise
