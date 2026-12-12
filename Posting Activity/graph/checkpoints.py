from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Iterator

from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.postgres import PostgresSaver

from services.database_service import get_db_service

logger = logging.getLogger(__name__)


@contextmanager
def get_checkpointer(use_memory_fallback: bool = False) -> Iterator[PostgresSaver | MemorySaver]:
    """
    Provide the official LangGraph PostgreSQL Checkpointer backed by Supabase PostgreSQL.
    Falls back to MemorySaver only when explicitly requested for isolated unit tests.
    """
    if use_memory_fallback:
        yield MemorySaver()
        return

    db = get_db_service()
    dsn = db.resolve_dsn()
    with PostgresSaver.from_conn_string(dsn) as checkpointer:
        checkpointer.setup()
        yield checkpointer
