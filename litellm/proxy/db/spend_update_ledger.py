"""Postgres idempotency ledger for Redis-buffered spend commits.

A committed spend batch is acknowledged in Redis only after its DB transaction returns. A
process crash in that gap leaves the stream entries pending and redelivery re-applies the
additive increments. Each drained batch records a claim per category in the same transaction
as the increment, so a replay whose claim already exists skips that category.
"""

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

from typing_extensions import LiteralString

_CLAIM_SQL: Final[LiteralString] = (
    'INSERT INTO "LiteLLM_SpendUpdateLedger" ("batch_id", "category") '
    'VALUES ($1, $2) ON CONFLICT ("batch_id", "category") DO NOTHING'
)
_PRUNE_SQL: Final[LiteralString] = (
    'DELETE FROM "LiteLLM_SpendUpdateLedger" '
    'WHERE ("batch_id", "category") IN ('
    'SELECT "batch_id", "category" FROM "LiteLLM_SpendUpdateLedger" '
    'WHERE "committed_at" < $1::timestamptz '
    'ORDER BY "committed_at" LIMIT $2 FOR UPDATE SKIP LOCKED'
    ")"
)

SPEND_UPDATE_LEDGER_RETENTION: Final = timedelta(days=30)
DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_BATCH: Final = 1000
DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES: Final = 10


class _RawExecutor(Protocol):
    async def execute_raw(self, query: LiteralString, *args: object) -> int: ...


@dataclass(frozen=True, slots=True)
class SpendUpdateLedgerKey:
    batch_id: str
    category: str


def _payload_digest(payload: str) -> str:
    return hashlib.sha256(payload.encode()).hexdigest()


def spend_update_batch_id(
    redis_key: str,
    *,
    stream_entries: Sequence[tuple[str, str]] = (),
    legacy_payloads: Sequence[str] = (),
    legacy_nonce: str | None = None,
) -> str | None:
    """Identity for the exact uncommitted batch drained from one buffer key.

    Stream entry ids are part of the identity: a reclaim hands the same entry ids to the
    next consumer, so a crash before ACK derives the same batch id and the ledger skips
    the replay. A restore writes a new stream entry, but its payload carries the original
    batch id in an envelope, which the drain uses directly instead of re-deriving an id.

    Legacy list payloads have no stable identity, so a fresh legacy-only drain passes a
    caller-minted nonce. The resulting batch id travels in the restore envelope, keeping
    a retry on the original id while two drains of identical payloads stay distinct.
    """
    if not stream_entries and not legacy_payloads:
        return None
    ordered_legacy: Final = tuple(sorted(legacy_payloads))
    components: Final = (
        *(f"stream:{entry_id}:{_payload_digest(payload)}" for entry_id, payload in stream_entries),
        *(f"legacy:{index}:{_payload_digest(payload)}" for index, payload in enumerate(ordered_legacy)),
        *(() if legacy_nonce is None else (f"nonce:{legacy_nonce}",)),
    )
    canonical: Final = "\n".join(sorted(components))
    return hashlib.sha256(f"{redis_key}\n{canonical}".encode()).hexdigest()


def main_table_ledger_key(batch_id: str | None, table_name: str) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"db_spend:{table_name}")


def daily_spend_batch_token(transactions: Mapping[str, object]) -> str:
    """Content identity for one daily batch, stable across a retry that rebuilds the batch.

    A retry restores only the rows that did not commit, so positional batch numbers
    shift and cannot identify the original statement. Hashing the exact rows makes
    a claim skip proof that this statement, not an earlier one, already committed.
    """
    canonical: Final = json.dumps(
        tuple((key, transactions[key]) for key in sorted(transactions)),
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return _payload_digest(canonical)


def daily_spend_ledger_key(batch_id: str | None, entity_type: str, batch_token: str) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"daily:{entity_type}:{batch_token}")


def team_member_spend_ledger_key(batch_id: str | None, team_id: str) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"db_spend:LiteLLM_TeamMembership:{team_id}")


def budget_window_spend_ledger_key(batch_id: str | None) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category="db_spend:LiteLLM_BudgetWindowSpend")


def model_performance_rollup_ledger_key(batch_id: str | None, batch_index: int) -> SpendUpdateLedgerKey | None:
    if batch_id is None:
        return None
    return SpendUpdateLedgerKey(batch_id=batch_id, category=f"db_spend:LiteLLM_ModelPerformanceRollup:{batch_index}")


async def claim_spend_update(transaction: _RawExecutor, key: SpendUpdateLedgerKey) -> bool:
    inserted: Final = await transaction.execute_raw(_CLAIM_SQL, key.batch_id, key.category)
    return inserted > 0


async def _prune_batches(
    executor: _RawExecutor,
    older_than: datetime,
    batch_limit: int,
    remaining_batches: int,
    deleted_so_far: int = 0,
) -> int:
    if remaining_batches <= 0:
        return deleted_so_far
    deleted: Final = int(await executor.execute_raw(_PRUNE_SQL, older_than, batch_limit))
    total: Final = deleted_so_far + deleted
    if deleted < batch_limit:
        return total
    return await _prune_batches(executor, older_than, batch_limit, remaining_batches - 1, total)


async def prune_spend_update_ledger(
    executor: _RawExecutor,
    *,
    older_than: datetime,
    batch_limit: int = DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_BATCH,
    max_batches: int = DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES,
) -> int:
    """Delete committed ledger rows older than ``older_than`` in bounded chunks.

    Each batch uses ``FOR UPDATE SKIP LOCKED`` so concurrent pruners and spend
    commits do not block or delete each other's work. Stops early once a batch
    comes back short, or after ``max_batches`` so one scheduler tick stays bounded.
    """
    if batch_limit <= 0:
        raise ValueError("batch_limit must be positive")
    if max_batches <= 0:
        raise ValueError("max_batches must be positive")
    return await _prune_batches(executor, older_than, batch_limit, max_batches)
