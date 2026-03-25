from __future__ import annotations

import tempfile

import pytest

from gitflow_guardian.state.store import SQLiteIdempotencyStore


@pytest.mark.asyncio
async def test_idempotency_store_check_and_mark_dedupes():
    with tempfile.TemporaryDirectory() as td:
        db_path = f"{td}/store.sqlite3"
        store = SQLiteIdempotencyStore(database_url=f"sqlite:///{db_path}")

        res1 = await store.check_and_mark(event_id="evt_1")
        res2 = await store.check_and_mark(event_id="evt_1")

        assert res1.already_processed is False
        assert res2.already_processed is True

