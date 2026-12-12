from __future__ import annotations

import logging
import socket
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Optional
from urllib.parse import urlparse

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from config.settings import PROJECT_ROOT, get_settings

logger = logging.getLogger(__name__)


def _host_reachable_tcp(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for fam, st, proto, _, addr in infos:
            try:
                sock = socket.socket(fam, st, proto)
                sock.settimeout(timeout)
                sock.connect(addr)
                sock.close()
                return True
            except OSError:
                continue
    except OSError:
        return False
    return False


class DatabaseService:
    """Central Supabase PostgreSQL connection pool, health check, and migration runner."""

    def __init__(self, dsn: Optional[str] = None):
        self._explicit_dsn = dsn
        self._pool: Optional[ConnectionPool] = None
        self._active_dsn: Optional[str] = None

    def resolve_dsn(self) -> str:
        if self._explicit_dsn:
            return self._explicit_dsn
        if self._active_dsn:
            return self._active_dsn

        settings = get_settings()
        primary = settings.DATABASE_URL.strip()
        pooler = settings.DATABASE_POOLER_URL.strip()

        if primary:
            parsed = urlparse(primary)
            if parsed.hostname and _host_reachable_tcp(parsed.hostname, parsed.port or 5432):
                self._active_dsn = primary
                return primary
            logger.warning(
                "Direct PostgreSQL host '%s' is unreachable (likely IPv6-only on IPv4 network). Checking pooler.",
                parsed.hostname,
            )

        if pooler:
            self._active_dsn = pooler
            return pooler

        if primary:
            self._active_dsn = primary
            return primary

        raise RuntimeError(
            "DATABASE_URL is not configured. Set DATABASE_URL (and DATABASE_POOLER_URL if IPv4-only) in .env."
        )

    def get_pool(self) -> ConnectionPool:
        if self._pool is None:
            dsn = self.resolve_dsn()
            self._pool = ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=5,
                timeout=15.0,
                open=True,
                kwargs={"row_factory": dict_row, "autocommit": False},
            )
        return self._pool

    @contextmanager
    def connection(self) -> Iterator[psycopg.Connection]:
        pool = self.get_pool()
        with pool.connection() as conn:
            yield conn

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None

    def health_check(self) -> dict[str, Any]:
        settings = get_settings()
        try:
            dsn = self.resolve_dsn()
            parsed = urlparse(dsn)
            with self.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT current_database() AS db, current_user AS usr, version() AS ver;")
                    row = cur.fetchone()
            return {
                "ok": True,
                "host": parsed.hostname,
                "port": parsed.port or 5432,
                "database": row["db"],
                "user": row["usr"],
                "version": row["ver"].split(",")[0],
            }
        except Exception as exc:
            return {
                "ok": False,
                "error": settings.redact_secrets(str(exc)),
            }

    def inspect_existing_tables(self) -> list[str]:
        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT table_name
                    FROM information_schema.tables
                    WHERE table_schema = 'public'
                      AND table_type = 'BASE TABLE'
                    ORDER BY table_name;
                    """
                )
                return [r["table_name"] for r in cur.fetchall()]

    def run_migrations(self) -> dict[str, Any]:
        migrations_dir = PROJECT_ROOT / "migrations"
        sql_files = sorted(migrations_dir.glob("*.sql"))
        existing = self.inspect_existing_tables()
        applied_now: list[str] = []

        with self.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS public.schema_migrations (
                        version TEXT PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    );
                    """
                )
                conn.commit()

                cur.execute("SELECT version FROM public.schema_migrations;")
                already_applied = {r["version"] for r in cur.fetchall()}

                for sql_file in sql_files:
                    version = sql_file.stem
                    if version in already_applied:
                        continue
                    sql_text = sql_file.read_text(encoding="utf-8")
                    cur.execute(sql_text)
                    cur.execute(
                        "INSERT INTO public.schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING;",
                        (version,),
                    )
                    conn.commit()
                    applied_now.append(version)
                    logger.info("Applied database migration: %s", version)

        return {
            "existing_tables_before": existing,
            "applied_migrations": applied_now,
            "tables_after": self.inspect_existing_tables(),
        }


_db_service: Optional[DatabaseService] = None


def get_db_service() -> DatabaseService:
    global _db_service
    if _db_service is None:
        _db_service = DatabaseService()
    return _db_service
