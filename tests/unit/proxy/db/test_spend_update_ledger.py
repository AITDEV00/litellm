"""Real-Postgres regressions for the spend update ledger SQL."""

import os
from typing import Final

import pytest

psycopg = pytest.importorskip("psycopg")

from litellm.proxy.db.spend_update_ledger import _PRUNE_SQL  # noqa: E402

_PG_URL: Final[str | None] = os.environ.get("SPEND_VIEW_TEST_PG_URL")


@pytest.mark.skipif(
    _PG_URL is None,
    reason="disposable Postgres fixture not configured (SPEND_VIEW_TEST_PG_URL)",
)
def test_prune_query_accepts_text_bound_timestamp_cutoff() -> None:
    assert _PG_URL is not None
    with psycopg.connect(_PG_URL, connect_timeout=10) as conn:
        conn.execute(
            """
            CREATE TEMP TABLE "LiteLLM_SpendUpdateLedger" (
                "batch_id" TEXT NOT NULL,
                "category" TEXT NOT NULL,
                "committed_at" TIMESTAMP(3) NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY ("batch_id", "category")
            )
            """
        )
        conn.execute(
            """
            INSERT INTO "LiteLLM_SpendUpdateLedger" ("batch_id", "category", "committed_at")
            VALUES
                ('old', 'category', TIMESTAMP '2026-01-01 00:00:00'),
                ('new', 'category', TIMESTAMP '2026-12-24 00:00:00')
            """
        )
        conn.execute(f"PREPARE prune_ledger(text, integer) AS {_PRUNE_SQL}")

        prepared = conn.execute(
            "EXECUTE prune_ledger(%s, %s)",
            ("2026-12-01T00:00:00+00:00", 1000),
        )
        assert prepared.rowcount == 1
        remaining = conn.execute(
            'SELECT "batch_id" FROM "LiteLLM_SpendUpdateLedger" ORDER BY "batch_id"'
        ).fetchall()
        assert remaining == [("new",)]
        conn.rollback()
