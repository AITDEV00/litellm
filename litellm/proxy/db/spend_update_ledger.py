"""Postgres idempotency ledger for Redis-buffered spend commits.

A committed spend batch is acknowledged in Redis only after its DB transaction returns. A
process crash in that gap leaves the stream entries pending and redelivery re-applies the
additive increments. Each drained batch records a claim per category in the same transaction
as the increment, so a replay whose claim already exists skips that category.
"""

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from typing_extensions import LiteralString

_CLAIM_SQL: Final[LiteralString] = (
    'INSERT INTO "LiteLLM_SpendUpdateLedger" ("batch_id", "category") '
    'VALUES ($1, $2) ON CONFLICT ("batch_id", "category") DO NOTHING'
)


class _RawExecutor(Protocol):
    async def execute_raw(self, query: LiteralString, *args: object) -> int: ...


@dataclass(frozen=True, slots=True)
class SpendUpdateLedgerKey:
    batch_id: str
    category: str


def spend_update_batch_id(entry_ids: Sequence[str]) -> str | None:
    if not entry_ids:
        return None
    ordered: Final = sorted(entry_ids)
    return hashlib.sha256("\n".join(ordered).encode()).hexdigest()


def main_table_ledger_key(batch_id: str | None, table_name: str) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"db_spend:{table_name}")


def daily_spend_ledger_key(batch_id: str | None, entity_type: str, batch_index: int) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"daily:{entity_type}:{batch_index}")


async def claim_spend_update(transaction: _RawExecutor, key: SpendUpdateLedgerKey) -> bool:
    inserted: Final = await transaction.execute_raw(_CLAIM_SQL, key.batch_id, key.category)
    return inserted > 0
