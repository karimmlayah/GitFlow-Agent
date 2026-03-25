from __future__ import annotations

import asyncio
import os
import sqlite3
import json
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from pathlib import Path


def _parse_sqlite_path(database_url: str) -> str:
    # Support `sqlite:///./relative/path.db` and `sqlite:///absolute/path.db`.
    if not database_url.startswith("sqlite:///"):
        raise ValueError("Only sqlite:///... database_url is supported in this prototype.")
    path = database_url[len("sqlite:///") :]
    return os.path.abspath(path)


@dataclass
class IdempotencyResult:
    already_processed: bool
    event_id: str


class SQLiteIdempotencyStore:
    def __init__(self, *, database_url: str):
        self._db_path = _parse_sqlite_path(database_url)

    async def init(self) -> None:
        # In some sandboxed environments, the target directory might not be writable.
        # For prototype reliability, we fall back to a workspace-local DB if needed.
        try:
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            await asyncio.to_thread(self._init_sync)
        except sqlite3.OperationalError:
            self._db_path = self._fallback_db_path()
            os.makedirs(os.path.dirname(self._db_path), exist_ok=True)
            await asyncio.to_thread(self._init_sync)

    def _fallback_db_path(self) -> str:
        base_dir = Path.cwd() / ".gitflow_guardian_data"
        base_dir.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(self._db_path.encode("utf-8")).hexdigest()[:16]
        return str(base_dir / f"event_store_{digest}.sqlite3")

    def _init_sync(self) -> None:
        with sqlite3.connect(self._db_path) as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS processed_events (
                  event_id TEXT PRIMARY KEY,
                  processed_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS event_logs (
                  event_id TEXT PRIMARY KEY,
                  processed_at TEXT NOT NULL,
                  event_kind TEXT NOT NULL,
                  summary_json TEXT NOT NULL
                )
                """
            )

    async def check_and_mark(self, *, event_id: str) -> IdempotencyResult:
        # Atomic operation: INSERT OR IGNORE.
        await self.init_if_needed()
        processed_at = datetime.now(timezone.utc).isoformat()

        def _op() -> bool:
            with sqlite3.connect(self._db_path) as conn:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO processed_events(event_id, processed_at) VALUES(?, ?)",
                    (event_id, processed_at),
                )
                return cur.rowcount == 1

        inserted = await asyncio.to_thread(_op)
        return IdempotencyResult(already_processed=not inserted, event_id=event_id)

    async def init_if_needed(self) -> None:
        # Lazy init: if table doesn't exist, init() will handle it.
        # Lightweight heuristic: create table on every call is fine for prototype.
        await self.init()

    async def record_event_log(
        self,
        *,
        event_id: str,
        event_kind: str,
        summary: dict[str, Any],
    ) -> None:
        await self.init_if_needed()
        processed_at = datetime.now(timezone.utc).isoformat()

        def _op() -> None:
            with sqlite3.connect(self._db_path) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO event_logs(event_id, processed_at, event_kind, summary_json)
                    VALUES(?, ?, ?, ?)
                    """,
                    (event_id, processed_at, event_kind, json.dumps(summary)),
                )

        await asyncio.to_thread(_op)

    async def list_recent_event_logs(self, *, limit: int = 25) -> list[dict[str, Any]]:
        await self.init_if_needed()

        def _op() -> list[dict[str, Any]]:
            with sqlite3.connect(self._db_path) as conn:
                cur = conn.execute(
                    """
                    SELECT event_id, processed_at, event_kind, summary_json
                    FROM event_logs
                    ORDER BY processed_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
                rows = []
                for event_id, processed_at, event_kind, summary_json in cur.fetchall():
                    try:
                        summary = json.loads(summary_json) if summary_json else {}
                    except Exception:
                        summary = {"raw": summary_json}
                    rows.append(
                        {
                            "event_id": event_id,
                            "processed_at": processed_at,
                            "event_kind": event_kind,
                            "summary": summary,
                        }
                    )
                return rows

        return await asyncio.to_thread(_op)

