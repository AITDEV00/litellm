import asyncio
import json
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Final, cast
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fakeredis import FakeAsyncRedis, FakeServer

from litellm._service_logger import ServiceLogging
from litellm.caching.redis_cache import RedisCache, RedisCircuitBreaker, RedisPipelineCommandOutcome
from litellm.constants import (
    REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
    REDIS_SPEND_UPDATE_STREAM_GROUP,
    REDIS_UPDATE_BUFFER_KEY,
    REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
)
from litellm.proxy._types import (
    DBSpendUpdateTransactions,
    Litellm_EntityType,
)
from litellm.proxy.db.db_spend_update_writer import (
    DBSpendUpdateWriter,
    _spend_table_has_ledger_evidence,
    _spend_tables_left_to_send,
    _SpendTableName,
    _TeamMemberSpendRequeueFailed,
)
from litellm.proxy.db.db_transaction_queue.redis_update_buffer import RedisUpdateBuffer
from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
    build_window_spend_transaction,
)
from litellm.proxy.db.rollup_lock_timeout import rollup_lock_timeout_sql
from litellm.types.caching import RedisStreamAddOperation
from tests.unit.proxy.db.test_db_spend_update_writer import (
    Statement,
    _daily_txn,
    _daily_upserts,
    _DailySpendFakeDB,
    _empty_spend_transactions,
    _postgres_rejection,
    _rollup_transaction,
    _row_values,
    _team_member_only_transactions,
    _window_spend_upserts,
    _WindowSpendFakeDB,
    _WindowSpendFakePrisma,
)

# ---------------------------------------------------------------------------
# Spend commit idempotency ledger
# ---------------------------------------------------------------------------


_LEDGER_TABLES: Final = (
    "litellm_usertable",
    "litellm_verificationtoken",
    "litellm_teamtable",
    "litellm_teammembership",
    "litellm_organizationtable",
    "litellm_organizationmembership",
    "litellm_projecttable",
    "litellm_tagtable",
    "litellm_agentstable",
    "litellm_modelaccessgroupbudgettable",
    "litellm_endusertable",
)


def _ledger_aware_batcher(db: "_LedgerAwareDb") -> MagicMock:
    batcher: Final = MagicMock()

    def record(table_attr: str):
        def update_many(*, where: Mapping[str, object], data: Mapping[str, object]) -> None:
            if db.fail_writes and (db.fail_table is None or db.fail_table == table_attr):
                raise db.write_error if db.write_error is not None else RuntimeError("write failed")
            db.events.append(("write", table_attr, dict(where), dict(data)))

        return MagicMock(side_effect=update_many)

    for table_attr in _LEDGER_TABLES:
        table: Final = MagicMock()
        table.update_many = record(table_attr)
        table.upsert = record(table_attr)
        setattr(batcher, table_attr, table)
    return batcher


class _LedgerAwareTx:
    def __init__(self, db: "_LedgerAwareDb") -> None:
        self.db = db
        self.working: set[tuple[str, str]] = set(db.committed)

    async def __aenter__(self) -> "_LedgerAwareTx":
        self.db.events.append(("begin",))
        return self

    async def __aexit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        if exc_type is None:
            self.db.committed = frozenset(self.working)
            self.db.events.append(("commit",))
        else:
            self.db.events.append(("rollback",))
        return False

    async def execute_raw(self, query: str, *args: object) -> int:
        if "LiteLLM_SpendUpdateLedger" in query:
            batch_id, category = cast(tuple[str, str], args)
            self.db.events.append(("claim", batch_id, category))
            key: Final = (batch_id, category)
            if key in self.working:
                return 0
            self.working.add(key)
            return 1
        self.db.events.append(("raw", query, args))
        return 1

    async def query_raw(self, query: str, *args: object) -> list[dict[str, object]]:
        self.db.events.append(("query", query, args))
        team_id = args[0] if args else None
        locked = self.db.locked_teams is None or team_id in self.db.locked_teams
        return [{"locked": locked}]

    def batch_(self) -> AbstractAsyncContextManager[MagicMock]:
        batcher: Final = _ledger_aware_batcher(self.db)

        @asynccontextmanager
        async def batch() -> AsyncIterator[MagicMock]:
            yield batcher

        return batch()


class _LedgerAwareDb:
    def __init__(self) -> None:
        self.committed: frozenset[tuple[str, str]] = frozenset()
        self.events: list[tuple[object, ...]] = []
        self.fail_writes = False
        self.write_error: Exception | None = None
        self.fail_table: str | None = None
        self.locked_teams: frozenset[str] | None = None

    def tx(self, timeout: timedelta | None = None) -> AbstractAsyncContextManager[_LedgerAwareTx]:
        _ = timeout
        return _LedgerAwareTx(self)


class _LedgerAwarePrisma:
    def __init__(self, db: _LedgerAwareDb) -> None:
        self.db = db


class _LedgerRedisBuffer:
    def __init__(
        self,
        drained: tuple[object, ...],
        batch_id_by_key: Mapping[str, str | None] | None = None,
    ) -> None:
        self.drained = drained
        self.batch_id_by_key: Mapping[str, str | None] = batch_id_by_key or {}
        self.acked: list[tuple[str, ...]] = []
        self.restored: list[dict[str, object]] = []

    async def store_in_memory_spend_updates_in_redis(self, **kwargs: object) -> None:
        _ = kwargs

    async def get_all_transactions_from_redis_buffer_pipeline(self) -> tuple[object, ...]:
        return self.drained

    def ledger_batch_id_for_key(self, redis_key: str) -> str | None:
        return self.batch_id_by_key.get(redis_key)

    async def ack_spend_buffer_entries(self, *redis_keys: str) -> None:
        self.acked.append(redis_keys)

    async def restore_transactions_to_redis(self, **kwargs: object) -> None:
        self.restored.append(dict(kwargs))


class _StreamRedisCache(RedisCache):
    def __init__(self, client: FakeAsyncRedis) -> None:
        self._injected_client: Final = client
        self.namespace = None
        self.redis_kwargs = {}
        self.redis_version = "7.0.0"
        self._circuit_breaker: Final = RedisCircuitBreaker(failure_threshold=5, recovery_timeout=30)
        self.service_logger_obj: Final = ServiceLogging()
        self.default_ttl = None

    def init_async_client(self) -> FakeAsyncRedis:
        return self._injected_client


_UPDATE_STREAM_KEY: Final = f"{REDIS_UPDATE_BUFFER_KEY}:stream"


class _LedgerDailySpendFakeDB(_DailySpendFakeDB):
    def __init__(self) -> None:
        super().__init__(failing_table=None)
        self.ledger: set[tuple[str, str]] = set()

    async def execute_raw(self, query: str, *args: object) -> int:
        if "LiteLLM_SpendUpdateLedger" in query:
            batch_id, category = cast(tuple[str, str], args)
            key: Final = (batch_id, category)
            if key in self.ledger:
                return 0
            self.ledger.add(key)
            return 1
        return await super().execute_raw(query, *args)


def _ledger_proxy_logging() -> MagicMock:
    proxy_logging: Final = MagicMock()
    proxy_logging.call_details = {}
    proxy_logging.failure_handler = AsyncMock()
    return proxy_logging


def _ledger_writer(redis_buffer: _LedgerRedisBuffer | None = None) -> DBSpendUpdateWriter:
    writer: Final = DBSpendUpdateWriter()
    if redis_buffer is not None:
        writer.redis_update_buffer = cast(RedisUpdateBuffer, redis_buffer)
    writer.pod_lock_manager = AsyncMock()
    writer.pod_lock_manager.acquire_lock = AsyncMock(return_value=True)
    writer.pod_lock_manager.release_lock = AsyncMock()
    return writer


@pytest.mark.asyncio
async def test_main_spend_commit_claims_batch_category_in_the_same_transaction_as_the_increment():
    db: Final = _LedgerAwareDb()
    batch_id: Final = "batch-main"
    writer: Final = _ledger_writer()

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_empty_spend_transactions(user_list_transactions={"user-1": 0.5}),
        ledger_batch_id=batch_id,
    )

    assert [event for event in db.events if event != ("raw", rollup_lock_timeout_sql(), ())] == [
        ("begin",),
        ("claim", batch_id, "db_spend:LiteLLM_UserTable"),
        ("write", "litellm_usertable", {"user_id": "user-1"}, {"spend": {"increment": 0.5}}),
        ("commit",),
    ]


@pytest.mark.asyncio
async def test_main_spend_commit_claims_end_user_rows_in_the_same_transaction():
    db: Final = _LedgerAwareDb()
    writer: Final = _ledger_writer()

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_empty_spend_transactions(end_user_list_transactions={"end-user-1": 0.5}),
        ledger_batch_id="batch-end-user",
    )

    assert [event for event in db.events if event != ("raw", rollup_lock_timeout_sql(), ())] == [
        ("begin",),
        ("claim", "batch-end-user", "db_spend:LiteLLM_EndUserTable"),
        (
            "write",
            "litellm_endusertable",
            {"user_id": "end-user-1"},
            {
                "create": {"user_id": "end-user-1", "spend": 0.5, "blocked": False},
                "update": {"spend": {"increment": 0.5}},
            },
        ),
        ("commit",),
    ]

    db.events.clear()
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_empty_spend_transactions(end_user_list_transactions={"end-user-1": 0.5}),
        ledger_batch_id="batch-end-user",
    )
    assert [event for event in db.events if event[0] == "write"] == []


@pytest.mark.asyncio
async def test_main_spend_commit_skips_a_table_already_claimed_for_the_batch():
    db: Final = _LedgerAwareDb()
    db.committed = frozenset({("batch-1", "db_spend:LiteLLM_UserTable")})
    writer: Final = _ledger_writer()

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_empty_spend_transactions(user_list_transactions={"user-1": 0.5}),
        ledger_batch_id="batch-1",
    )

    assert [event for event in db.events if event != ("raw", rollup_lock_timeout_sql(), ())] == [
        ("begin",),
        ("claim", "batch-1", "db_spend:LiteLLM_UserTable"),
        ("commit",),
    ]


@pytest.mark.asyncio
async def test_main_spend_commit_rolls_back_the_claim_when_the_increment_fails_so_the_retry_applies():
    db: Final = _LedgerAwareDb()
    db.fail_writes = True
    writer: Final = _ledger_writer()

    with pytest.raises(RuntimeError, match="write failed"):
        await writer._commit_spend_updates_to_db(
            prisma_client=_LedgerAwarePrisma(db),
            n_retry_times=0,
            proxy_logging_obj=_ledger_proxy_logging(),
            db_spend_update_transactions=_empty_spend_transactions(user_list_transactions={"user-1": 0.5}),
            ledger_batch_id="batch-retry",
        )

    assert db.committed == frozenset()
    assert ("rollback",) in db.events

    db.fail_writes = False
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_empty_spend_transactions(user_list_transactions={"user-1": 0.5}),
        ledger_batch_id="batch-retry",
    )

    assert db.committed == frozenset({("batch-retry", "db_spend:LiteLLM_UserTable")})
    writes: Final = [event for event in db.events if event[0] == "write"]
    assert writes == [("write", "litellm_usertable", {"user_id": "user-1"}, {"spend": {"increment": 0.5}})]


@pytest.mark.asyncio
async def test_redis_pipeline_redelivery_skips_committed_tables_and_still_acks():
    batch_id: Final = "batch-main-redelivery"
    db_spend: Final = _empty_spend_transactions(
        user_list_transactions={"user-1": 0.5},
        key_list_transactions={"key-1": 0.75},
    )
    db: Final = _LedgerAwareDb()
    first_buffer: Final = _LedgerRedisBuffer(
        (db_spend, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )
    first_writer: Final = _ledger_writer(first_buffer)

    await first_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    first_writes: Final = [event for event in db.events if event[0] == "write"]
    assert len(first_writes) == 2
    assert first_buffer.acked == [(REDIS_UPDATE_BUFFER_KEY,)]
    assert db.committed == frozenset(
        {(batch_id, "db_spend:LiteLLM_UserTable"), (batch_id, "db_spend:LiteLLM_VerificationToken")}
    )

    redelivered_db: Final = _LedgerRedisBuffer(
        (db_spend, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )
    redelivered_writer: Final = _ledger_writer(redelivered_db)
    db.events.clear()

    await redelivered_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert [event for event in db.events if event[0] == "write"] == []
    assert redelivered_db.acked == [(REDIS_UPDATE_BUFFER_KEY,)]
    assert redelivered_db.restored == []


@pytest.mark.asyncio
async def test_daily_spend_commit_skips_rows_when_the_batch_category_was_already_claimed():
    db: Final = _LedgerDailySpendFakeDB()
    batch_id: Final = "batch-daily-1"
    first: Final = {"key-a": _daily_txn(user_id="user-1")}
    second: Final = {"key-a": _daily_txn(user_id="user-1")}

    await DBSpendUpdateWriter.update_daily_user_spend(
        n_retry_times=0,
        prisma_client=_WindowSpendFakePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        daily_spend_transactions=first,
        ledger_batch_id=batch_id,
    )
    await DBSpendUpdateWriter.update_daily_user_spend(
        n_retry_times=0,
        prisma_client=_WindowSpendFakePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        daily_spend_transactions=second,
        ledger_batch_id=batch_id,
    )

    categories: Final = {category for claimed_batch, category in db.ledger if claimed_batch == batch_id}
    assert len(categories) == 1
    assert next(iter(categories)).startswith("daily:user:")
    assert len(_daily_upserts(db, "LiteLLM_DailyUserSpend")) == 1


@pytest.mark.asyncio
async def test_daily_spend_commit_claims_each_batch_separately_and_skips_all_on_replay():
    db: Final = _LedgerDailySpendFakeDB()
    batch_id: Final = "batch-daily-2"
    rows: Final = {f"key-{i:03d}": _daily_txn(user_id=f"user-{i:03d}") for i in range(150)}

    await DBSpendUpdateWriter.update_daily_user_spend(
        n_retry_times=0,
        prisma_client=_WindowSpendFakePrisma(db),
        proxy_logging_obj=MagicMock(),
        daily_spend_transactions=dict(rows),
        ledger_batch_id=batch_id,
    )

    categories: Final = {category for claimed_batch, category in db.ledger if claimed_batch == batch_id}
    assert len(categories) == 2
    assert all(category.startswith("daily:user:") for category in categories)
    assert len(_daily_upserts(db, "LiteLLM_DailyUserSpend")) == 2

    await DBSpendUpdateWriter.update_daily_user_spend(
        n_retry_times=0,
        prisma_client=_WindowSpendFakePrisma(db),
        proxy_logging_obj=MagicMock(),
        daily_spend_transactions=dict(rows),
        ledger_batch_id=batch_id,
    )

    assert len(_daily_upserts(db, "LiteLLM_DailyUserSpend")) == 2


def test_spend_update_batch_id_is_payload_based_and_scoped_by_buffer_key():
    from litellm.proxy.db.spend_update_ledger import spend_update_batch_id

    assert spend_update_batch_id("k", stream_entries=(), legacy_payloads=()) is None
    assert spend_update_batch_id("k", stream_entries=(("1-0", "p1"), ("2-0", "p2"))) == spend_update_batch_id(
        "k", stream_entries=(("2-0", "p2"), ("1-0", "p1"))
    )
    assert spend_update_batch_id("k", stream_entries=(("1-0", "p1"), ("2-0", "p2"))) != spend_update_batch_id(
        "k", stream_entries=(("1-0", "p1"), ("2-0", "p3"))
    )
    assert spend_update_batch_id("k", stream_entries=(("1-0", "p1"),)) != spend_update_batch_id(
        "other-k", stream_entries=(("1-0", "p1"),)
    )
    assert spend_update_batch_id("k", stream_entries=(("1-0", "p1"),)) != spend_update_batch_id(
        "k", stream_entries=(("2-0", "p1"),)
    )
    legacy: Final = spend_update_batch_id("k", legacy_payloads=("legacy-json",))
    assert legacy is not None
    assert legacy == spend_update_batch_id("k", legacy_payloads=("legacy-json",))
    assert spend_update_batch_id("k", legacy_payloads=("legacy-b", "legacy-a")) == spend_update_batch_id(
        "k", legacy_payloads=("legacy-a", "legacy-b")
    )
    assert legacy != spend_update_batch_id("k", legacy_payloads=("legacy-other",))
    assert legacy != spend_update_batch_id("k", legacy_payloads=("legacy-json",), legacy_nonce="n1")
    assert spend_update_batch_id("k", stream_entries=(("1-0", "p1"),)) != spend_update_batch_id(
        "k", legacy_payloads=("p1",)
    )


@pytest.mark.asyncio
async def test_redis_pipeline_daily_redelivery_skips_committed_batch_and_still_acks():
    batch_id: Final = "batch-daily-redelivery"
    daily_user: Final = {"key-a": _daily_txn(user_id="user-1")}
    db: Final = _LedgerAwareDb()
    first_buffer: Final = _LedgerRedisBuffer(
        (None, dict(daily_user), None, None, None, None, None),
        {REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY: batch_id},
    )
    first_writer: Final = _ledger_writer(first_buffer)

    await first_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    daily_claims: Final = {category for claimed_batch, category in db.committed if claimed_batch == batch_id}
    assert len(daily_claims) == 1
    assert next(iter(daily_claims)).startswith("daily:user:")
    first_upserts: Final = [
        event for event in db.events if event[0] == "raw" and "LiteLLM_DailyUserSpend" in str(event[1])
    ]
    assert len(first_upserts) == 1
    assert first_buffer.acked == [(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,)]

    redelivered_db: Final = _LedgerRedisBuffer(
        (None, dict(daily_user), None, None, None, None, None),
        {REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY: batch_id},
    )
    redelivered_writer: Final = _ledger_writer(redelivered_db)
    db.events.clear()

    await redelivered_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert [event for event in db.events if event[0] == "raw" and "LiteLLM_DailyUserSpend" in str(event[1])] == []
    assert redelivered_db.acked == [(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,)]
    assert redelivered_db.restored == []


@pytest.mark.asyncio
async def test_team_member_spend_claims_each_team_and_skips_replay():
    db: Final = _LedgerAwareDb()
    writer: Final = _ledger_writer()
    team_member_spend: Final = {"team_id::team-1::user_id::u-1": 0.5}

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
        ledger_batch_id="batch-team",
    )

    assert db.committed == frozenset({("batch-team", "db_spend:LiteLLM_TeamMembership:team-1")})
    team_writes: Final = [
        event for event in db.events if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1])
    ]
    assert len(team_writes) == 1

    db.events.clear()
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
        ledger_batch_id="batch-team",
    )

    assert ("claim", "batch-team", "db_spend:LiteLLM_TeamMembership:team-1") in db.events
    assert [event for event in db.events if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1])] == []
    assert db.committed == frozenset({("batch-team", "db_spend:LiteLLM_TeamMembership:team-1")})


@pytest.mark.asyncio
async def test_contended_team_member_is_claimed_only_after_its_lock_is_acquired():
    db: Final = _LedgerAwareDb()
    db.locked_teams = frozenset({"team-1"})
    writer: Final = _ledger_writer()
    requeue: Final = AsyncMock()
    team_member_spend: Final = {
        "team_id::team-1::user_id::u-1": 0.25,
        "team_id::team-2::user_id::u-2": 0.5,
    }
    batch_id: Final = "batch-team-contended"

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
        on_team_member_spend_contended=requeue,
        ledger_batch_id=batch_id,
    )

    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    assert ("claim", batch_id, "db_spend:LiteLLM_TeamMembership:team-2") not in db.events
    requeue.assert_awaited_once_with({"team_id::team-2::user_id::u-2": 0.5})

    requeue.reset_mock()
    db.events.clear()
    db.locked_teams = frozenset({"team-1", "team-2"})
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions({"team_id::team-2::user_id::u-2": 0.5}),
        on_team_member_spend_contended=requeue,
        ledger_batch_id=batch_id,
    )

    assert db.committed == frozenset(
        {
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-1"),
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-2"),
        }
    )
    requeue.assert_not_awaited()
    team2_writes: Final = [
        event
        for event in db.events
        if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1]) and '"user_id": "u-2"' in str(event[2])
    ]
    assert len(team2_writes) == 1

    requeue.reset_mock()
    db.events.clear()
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
        on_team_member_spend_contended=requeue,
        ledger_batch_id=batch_id,
    )

    requeue.assert_not_awaited()
    assert [event for event in db.events if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1])] == []


@pytest.mark.asyncio
async def test_crash_between_team_member_commit_and_requeue_replays_contended_spend_once():
    db: Final = _LedgerAwareDb()
    db.locked_teams = frozenset({"team-1"})
    writer: Final = _ledger_writer()
    team_member_spend: Final = {
        "team_id::team-1::user_id::u-1": 0.25,
        "team_id::team-2::user_id::u-2": 0.5,
    }
    batch_id: Final = "batch-team-crash"

    with pytest.raises(_TeamMemberSpendRequeueFailed):
        await writer._commit_spend_updates_to_db(
            prisma_client=_LedgerAwarePrisma(db),
            n_retry_times=0,
            proxy_logging_obj=_ledger_proxy_logging(),
            db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
            on_team_member_spend_contended=AsyncMock(side_effect=RuntimeError("requeue did not run")),
            ledger_batch_id=batch_id,
        )

    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    db.locked_teams = frozenset({"team-1", "team-2"})
    db.events.clear()
    requeue: Final = AsyncMock()
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=_team_member_only_transactions(team_member_spend),
        on_team_member_spend_contended=requeue,
        ledger_batch_id=batch_id,
    )

    requeue.assert_not_awaited()
    assert db.committed == frozenset(
        {
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-1"),
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-2"),
        }
    )
    writes_by_team: Final = [
        str(event[2]) for event in db.events if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1])
    ]
    assert len(writes_by_team) == 1
    assert '"user_id": "u-2"' in writes_by_team[0]
    assert '"user_id": "u-1"' not in writes_by_team[0]


_LEDGER_MAIN_TABLE_CASES: Final = (
    ("user_list_transactions", "db_spend:LiteLLM_UserTable", {"user-1": 0.5}),
    ("end_user_list_transactions", "db_spend:LiteLLM_EndUserTable", {"end-user-1": 0.5}),
    ("key_list_transactions", "db_spend:LiteLLM_VerificationToken", {"key-1": 0.5}),
    ("team_list_transactions", "db_spend:LiteLLM_TeamTable", {"team-1": 0.5}),
    ("org_list_transactions", "db_spend:LiteLLM_OrganizationTable", {"org-1": 0.5}),
    (
        "org_member_list_transactions",
        "db_spend:LiteLLM_OrganizationMembership",
        {"organization_id::org-1::user_id::u-1": 0.5},
    ),
    ("project_list_transactions", "db_spend:LiteLLM_ProjectTable", {"project-1": 0.5}),
    ("tag_list_transactions", "db_spend:LiteLLM_TagTable", {"tag-1": 0.5}),
    (
        "model_access_group_list_transactions",
        "db_spend:LiteLLM_ModelAccessGroupBudgetTable",
        {"group-1": 0.5},
    ),
    ("agent_list_transactions", "db_spend:LiteLLM_AgentsTable", {"agent-1": 0.5}),
)


@pytest.mark.parametrize(("field", "ledger_category", "entity_spend"), _LEDGER_MAIN_TABLE_CASES)
@pytest.mark.asyncio
async def test_every_main_spend_category_claims_the_batch_and_skips_replay(
    field: str, ledger_category: str, entity_spend: dict[str, float]
):
    db: Final = _LedgerAwareDb()
    writer: Final = _ledger_writer()
    transactions: Final = _empty_spend_transactions(**{field: entity_spend})

    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=transactions,
        ledger_batch_id="batch-all-main",
    )

    assert ("batch-all-main", ledger_category) in db.committed
    assert len([event for event in db.events if event[0] == "write"]) == 1

    db.events.clear()
    await writer._commit_spend_updates_to_db(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
        db_spend_update_transactions=transactions,
        ledger_batch_id="batch-all-main",
    )

    assert [event for event in db.events if event[0] == "write"] == []
    assert ("claim", "batch-all-main", ledger_category) in db.events


@pytest.mark.asyncio
async def test_model_performance_rollup_claims_batch_and_skips_replay():
    db: Final = _LedgerAwareDb()
    rollups: Final = {"gpt-4o::2026-08-11T00:00:00": _rollup_transaction()}

    await DBSpendUpdateWriter.update_model_performance_rollup(
        n_retry_times=0,
        prisma_client=_LedgerAwarePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        rollup_transactions=rollups,
        ledger_batch_id="batch-rollup",
    )

    assert db.committed == frozenset({("batch-rollup", "db_spend:LiteLLM_ModelPerformanceRollup:0")})
    rollup_writes: Final = [
        event for event in db.events if event[0] == "raw" and "LiteLLM_ModelPerformanceRollup" in str(event[1])
    ]
    assert len(rollup_writes) == 1

    db.events.clear()
    await DBSpendUpdateWriter.update_model_performance_rollup(
        n_retry_times=0,
        prisma_client=_LedgerAwarePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        rollup_transactions=rollups,
        ledger_batch_id="batch-rollup",
    )

    assert [
        event for event in db.events if event[0] == "raw" and "LiteLLM_ModelPerformanceRollup" in str(event[1])
    ] == []
    assert ("claim", "batch-rollup", "db_spend:LiteLLM_ModelPerformanceRollup:0") in db.events


@pytest.mark.asyncio
async def test_model_performance_rollup_claims_each_batch_separately_and_skips_all_on_replay():
    db: Final = _LedgerAwareDb()
    rollups: Final = {f"gpt-4o::{index:03d}": _rollup_transaction() for index in range(201)}

    await DBSpendUpdateWriter.update_model_performance_rollup(
        n_retry_times=0,
        prisma_client=_LedgerAwarePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        rollup_transactions=rollups,
        ledger_batch_id="batch-rollup-multi",
    )

    assert db.committed == frozenset(
        {
            ("batch-rollup-multi", "db_spend:LiteLLM_ModelPerformanceRollup:0"),
            ("batch-rollup-multi", "db_spend:LiteLLM_ModelPerformanceRollup:1"),
        }
    )
    rollup_writes: Final = [
        event for event in db.events if event[0] == "raw" and "LiteLLM_ModelPerformanceRollup" in str(event[1])
    ]
    assert len(rollup_writes) == 2

    db.events.clear()
    await DBSpendUpdateWriter.update_model_performance_rollup(
        n_retry_times=0,
        prisma_client=_LedgerAwarePrisma(db),
        proxy_logging_obj=_ledger_proxy_logging(),
        rollup_transactions=rollups,
        ledger_batch_id="batch-rollup-multi",
    )

    assert [
        event for event in db.events if event[0] == "raw" and "LiteLLM_ModelPerformanceRollup" in str(event[1])
    ] == []


@pytest.mark.asyncio
async def test_ambiguous_commit_requeues_in_flight_table_when_ledger_covers_it():
    transactions: Final = _empty_spend_transactions(
        user_list_transactions={"user-1": 1.0},
        key_list_transactions={"key-1": 1.0},
        team_list_transactions={"team-1": 1.0},
    )
    failure: Final = httpx.ReadTimeout("reply lost after the statement was sent")

    without_ledger: Final = _spend_tables_left_to_send(
        transactions,
        ("user_list_transactions",),
        failure,
        in_flight_table="key_list_transactions",
        ledger_batch_id=None,
    )
    assert without_ledger is not None
    assert without_ledger["key_list_transactions"] is None
    assert without_ledger["team_list_transactions"] == {"team-1": 1.0}

    with_ledger: Final = _spend_tables_left_to_send(
        transactions,
        ("user_list_transactions",),
        failure,
        in_flight_table="key_list_transactions",
        ledger_batch_id="batch-ledger",
    )
    assert with_ledger is not None
    assert with_ledger["key_list_transactions"] == {"key-1": 1.0}
    assert with_ledger["team_list_transactions"] == {"team-1": 1.0}


@pytest.mark.asyncio
async def test_ambiguous_commit_uses_explicit_in_flight_table_not_commit_order_length():
    transactions: Final = _empty_spend_transactions(
        user_list_transactions={"user-1": 1.0},
        key_list_transactions={"key-1": 1.0},
        team_list_transactions={"team-1": 1.0},
    )
    failure: Final = httpx.ReadTimeout("reply lost after the statement was sent")

    remaining: Final = _spend_tables_left_to_send(
        transactions,
        ("user_list_transactions",),
        failure,
        in_flight_table="team_list_transactions",
        ledger_batch_id=None,
    )

    assert remaining is not None
    assert remaining["team_list_transactions"] is None
    assert remaining["key_list_transactions"] == {"key-1": 1.0}
    assert remaining["user_list_transactions"] is None


@pytest.mark.asyncio
async def test_redis_ambiguous_commit_restores_ledger_covered_table_instead_of_dropping_it():
    batch_id: Final = "batch-ambiguous-ledger"
    transactions: Final = _empty_spend_transactions(
        user_list_transactions={"user-1": 1.0},
        key_list_transactions={"key-1": 1.0},
    )
    db: Final = _LedgerAwareDb()
    db.fail_writes = True
    db.fail_table = "litellm_verificationtoken"
    db.write_error = httpx.ReadTimeout("reply lost after the statement was sent")
    buffer: Final = _LedgerRedisBuffer(
        (transactions, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )
    writer: Final = _ledger_writer(buffer)

    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert buffer.restored
    restored_db_spend: Final = buffer.restored[-1]["db_spend_update_transactions"]
    assert restored_db_spend["key_list_transactions"] == {"key-1": 1.0}
    assert restored_db_spend["user_list_transactions"] is None


@pytest.mark.asyncio
async def test_prune_spend_update_ledger_deletes_bounded_rows_older_than_cutoff():
    from datetime import UTC

    from litellm.proxy.db.spend_update_ledger import prune_spend_update_ledger

    calls: Final[list[tuple[str, tuple[object, ...]]]] = []

    class _Executor:
        async def execute_raw(self, query: str, *args: object) -> int:
            calls.append((query, args))
            return 123

    cutoff: Final = datetime(2026, 12, 1, tzinfo=UTC)

    deleted: Final = await prune_spend_update_ledger(_Executor(), older_than=cutoff, batch_limit=250)

    assert deleted == 123
    query, args = calls[0]
    assert 'DELETE FROM "LiteLLM_SpendUpdateLedger"' in query
    assert '"committed_at" < $1' in query
    assert 'ORDER BY "committed_at" LIMIT $2 FOR UPDATE SKIP LOCKED' in query
    assert args == (cutoff, 250)

    with pytest.raises(ValueError, match="batch_limit"):
        await prune_spend_update_ledger(_Executor(), older_than=cutoff, batch_limit=0)
    with pytest.raises(ValueError, match="max_batches"):
        await prune_spend_update_ledger(_Executor(), older_than=cutoff, max_batches=0)


@pytest.mark.asyncio
async def test_prune_spend_update_ledger_drains_bounded_batches():
    from datetime import UTC

    from litellm.proxy.db.spend_update_ledger import (
        DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES,
        SPEND_UPDATE_LEDGER_RETENTION,
        prune_spend_update_ledger,
    )

    assert SPEND_UPDATE_LEDGER_RETENTION >= timedelta(days=30)
    cutoff: Final = datetime(2026, 12, 1, tzinfo=UTC)
    calls: Final[list[tuple[str, tuple[object, ...]]]] = []

    class _Executor:
        def __init__(self, batches: list[int]) -> None:
            self.batches = batches

        async def execute_raw(self, query: str, *args: object) -> int:
            calls.append((query, args))
            return self.batches.pop(0)

    deleted: Final = await prune_spend_update_ledger(_Executor([250, 250, 10]), older_than=cutoff, batch_limit=250)
    assert deleted == 510
    assert len(calls) == 3

    calls.clear()
    capped: Final = await prune_spend_update_ledger(
        _Executor([250] * DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES),
        older_than=cutoff,
        batch_limit=250,
        max_batches=DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES,
    )
    assert capped == 250 * DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES
    assert len(calls) == DEFAULT_SPEND_UPDATE_LEDGER_PRUNE_MAX_BATCHES


@pytest.mark.asyncio
async def test_update_spend_prunes_the_ledger_under_the_leader_lock_and_throttles(monkeypatch):
    from litellm.proxy.db import spend_update_ledger
    from litellm.proxy.utils import update_spend

    writer: Final = DBSpendUpdateWriter()
    writer.pod_lock_manager = AsyncMock()
    writer.pod_lock_manager.acquire_lock = AsyncMock(return_value=True)
    writer.pod_lock_manager.release_lock = AsyncMock()
    handler: Final = AsyncMock()
    writer.db_update_spend_transaction_handler = handler
    prune: Final = AsyncMock(return_value=7)
    monkeypatch.setattr(spend_update_ledger, "prune_spend_update_ledger", prune)
    proxy_logging: Final = MagicMock()
    proxy_logging.db_spend_update_writer = writer
    prisma_client: Final = MagicMock()
    prisma_client._spend_log_transactions_lock = asyncio.Lock()
    prisma_client._tool_usage_transactions_lock = asyncio.Lock()
    prisma_client._model_usage_transactions_lock = asyncio.Lock()
    prisma_client._autorouter_turn_transactions_lock = asyncio.Lock()
    prisma_client.baseline_accounting_lock = asyncio.Lock()
    prisma_client.spend_log_transactions = []
    prisma_client.tool_usage_transactions = []
    prisma_client.model_usage_transactions = []
    prisma_client.autorouter_turn_transactions = []
    prisma_client.baseline_accounting_transactions = []

    await update_spend(prisma_client=prisma_client, db_writer_client=None, proxy_logging_obj=proxy_logging)

    prune.assert_awaited_once()
    (executor,) = prune.await_args.args
    assert executor is prisma_client.db
    assert prune.await_args.kwargs["older_than"] <= datetime.now(timezone.utc) - timedelta(days=30)
    writer.pod_lock_manager.acquire_lock.assert_awaited_once()
    writer.pod_lock_manager.release_lock.assert_awaited_once()

    await update_spend(prisma_client=prisma_client, db_writer_client=None, proxy_logging_obj=proxy_logging)

    assert prune.await_count == 1
    assert handler.await_count == 2
    writer.pod_lock_manager.release_lock.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_spend_ambiguous_failure_keeps_rows_for_retry_when_ledger_batch_id_present():
    db: Final = _DailySpendFakeDB(failing_table="LiteLLM_DailyUserSpend", failure=httpx.ReadTimeout("no reply"))
    rows: Final = {"key-a": _daily_txn(user_id="user-1")}

    with pytest.raises(httpx.ReadTimeout):
        await DBSpendUpdateWriter.update_daily_user_spend(
            n_retry_times=0,
            prisma_client=_WindowSpendFakePrisma(db),
            proxy_logging_obj=_ledger_proxy_logging(),
            daily_spend_transactions=rows,
            ledger_batch_id="batch-daily-ambiguous",
        )

    assert list(rows) == ["key-a"]
    assert _daily_upserts(db, "LiteLLM_DailyUserSpend") == []


@pytest.mark.asyncio
async def test_unknown_write_failure_is_not_treated_as_requeue_safe():
    from litellm.proxy.db.exception_handler import db_write_failure_is_requeue_safe

    assert db_write_failure_is_requeue_safe(RuntimeError("unexpected failure")) is False
    assert db_write_failure_is_requeue_safe(httpx.ConnectError("refused")) is True
    assert db_write_failure_is_requeue_safe(httpx.ReadTimeout("reply lost")) is False


def test_spend_tables_left_to_send_requires_ledger_coverage_for_an_ambiguous_failure():
    failure: Final = RuntimeError("unexpected failure")
    covered: Final = _empty_spend_transactions(user_list_transactions={"user-1": 1.0})
    uncovered_transactions = {"custom_unledgered_table": {"row-1": 1.0}}

    assert (
        _spend_tables_left_to_send(
            covered,
            (),
            failure,
            in_flight_table="user_list_transactions",
            ledger_batch_id="batch-covered",
        )
        == covered
    )
    assert (
        _spend_tables_left_to_send(
            covered,
            (),
            failure,
            in_flight_table="user_list_transactions",
            ledger_batch_id="batch-not-covered",
            ledger_covered_tables=frozenset(),
        )
        is None
    )
    remaining = _spend_tables_left_to_send(
        cast(DBSpendUpdateTransactions, uncovered_transactions),
        (),
        failure,
        in_flight_table=cast(_SpendTableName, "custom_unledgered_table"),
        ledger_batch_id="batch-covered",
    )
    assert remaining is None


class _RollbackDailyLedgerDB(_LedgerDailySpendFakeDB):
    def __init__(self) -> None:
        super().__init__()
        self.failure: Exception | None = None
        self.fail_on_upsert_number: int | None = None
        self.attempted_upserts = 0
        self.upserts: list[Statement] = []

    async def execute_raw(self, query: str, *args: object) -> int:
        if "LiteLLM_DailyUserSpend" in query:
            self.attempted_upserts += 1
            if (
                self.failure is not None
                and self.fail_on_upsert_number is not None
                and self.attempted_upserts == self.fail_on_upsert_number
            ):
                raise self.failure
        result = await super().execute_raw(query, *args)
        if "LiteLLM_DailyUserSpend" in query:
            self.upserts.append((query, cast(tuple[object, ...], args)))
        return result

    @asynccontextmanager
    async def _tx(self) -> AsyncIterator["_RollbackDailyLedgerDB"]:
        ledger_snapshot: Final = frozenset(self.ledger)
        try:
            yield self
        except BaseException:
            self.ledger = set(ledger_snapshot)
            raise


@pytest.mark.asyncio
async def test_daily_multi_batch_failure_restore_does_not_reuse_committed_batch_number():
    batch_id: Final = "batch-daily-multi-restore"
    rows: Final = {f"user-{i:03d}": _daily_txn(user_id=f"user-{i:03d}") for i in range(150)}
    db: Final = _RollbackDailyLedgerDB()
    db.failure = httpx.ReadTimeout("reply lost on the second batch")
    db.fail_on_upsert_number = 2
    first_buffer: Final = _LedgerRedisBuffer(
        (None, rows, None, None, None, None, None),
        {REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY: batch_id},
    )

    await _ledger_writer(first_buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert len(db.upserts) == 1
    assert _row_values(db.upserts[0], "user_id") == [f"user-{i:03d}" for i in range(100)]
    assert len(rows) == 50
    restored_kwargs: Final = first_buffer.restored[-1]
    assert restored_kwargs.get("preserve_batch_identity", True) is True
    restored_rows: Final = restored_kwargs["daily_spend_update_transactions"]
    assert len(restored_rows) == 50
    assert set(restored_rows) == {f"user-{i:03d}" for i in range(100, 150)}
    assert len(db.ledger) == 1

    db.failure = None
    second_buffer: Final = _LedgerRedisBuffer(
        (None, dict(restored_rows), None, None, None, None, None),
        {REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY: batch_id},
    )
    await _ledger_writer(second_buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert len(db.upserts) == 2
    assert _row_values(db.upserts[1], "user_id") == [f"user-{i:03d}" for i in range(100, 150)]
    assert len(db.ledger) == 2
    assert all(category.startswith("daily:user:") for _, category in db.ledger)
    assert second_buffer.acked == [(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,)]
    assert second_buffer.restored == []


@pytest.mark.asyncio
async def test_redis_ambiguous_commit_redrain_preserves_batch_identity_and_skips_committed_tables():
    batch_id: Final = "batch-redrain"
    transactions: Final = _empty_spend_transactions(
        user_list_transactions={"user-1": 1.0},
        key_list_transactions={"key-1": 1.0},
    )
    db: Final = _LedgerAwareDb()
    db.fail_writes = True
    db.fail_table = "litellm_verificationtoken"
    db.write_error = httpx.ReadTimeout("reply lost after the statement was sent")
    first_buffer: Final = _LedgerRedisBuffer(
        (transactions, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )

    await _ledger_writer(first_buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_UserTable")})
    restore_kwargs: Final = first_buffer.restored[-1]
    assert restore_kwargs.get("preserve_batch_identity", True) is True
    restored_transactions: Final = restore_kwargs["db_spend_update_transactions"]
    assert restored_transactions["user_list_transactions"] is None
    assert restored_transactions["key_list_transactions"] == {"key-1": 1.0}

    db.fail_writes = False
    db.events.clear()
    second_buffer: Final = _LedgerRedisBuffer(
        (restored_transactions, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )
    await _ledger_writer(second_buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert second_buffer.acked == [(REDIS_UPDATE_BUFFER_KEY,)]
    assert second_buffer.restored == []
    redrain_writes: Final = [event for event in db.events if event[0] == "write"]
    assert len(redrain_writes) == 1
    assert redrain_writes[0][1] == "litellm_verificationtoken"
    assert redrain_writes[0][3]["spend"] == {"increment": 1.0}
    assert db.committed == frozenset(
        {
            (batch_id, "db_spend:LiteLLM_UserTable"),
            (batch_id, "db_spend:LiteLLM_VerificationToken"),
        }
    )

    db.events.clear()
    third_buffer: Final = _LedgerRedisBuffer(
        (transactions, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: batch_id},
    )
    await _ledger_writer(third_buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert [event for event in db.events if event[0] == "write"] == []
    assert third_buffer.acked == [(REDIS_UPDATE_BUFFER_KEY,)]
    assert third_buffer.restored == []


def _team_member_writes(events: list[tuple[object, ...]]) -> list[list[dict[str, object]]]:
    return [
        json.loads(str(event[2][0]))
        for event in events
        if event[0] == "raw" and "LiteLLM_TeamMembership" in str(event[1])
    ]


def _stream_writer(cache: RedisCache) -> DBSpendUpdateWriter:
    writer = DBSpendUpdateWriter(redis_cache=cache)
    writer.pod_lock_manager = AsyncMock()
    writer.pod_lock_manager.acquire_lock = AsyncMock(return_value=True)
    writer.pod_lock_manager.release_lock = AsyncMock()
    return writer


@pytest.mark.asyncio
async def test_two_fresh_stream_drains_of_identical_payloads_get_distinct_batch_ids_and_both_commit():
    client: Final = FakeAsyncRedis(server=FakeServer())
    writer: Final = _stream_writer(_StreamRedisCache(client))
    db: Final = _LedgerAwareDb()
    prisma: Final = _LedgerAwarePrisma(db)

    for _ in range(2):
        await writer.spend_update_queue.add_update(
            {"entity_type": Litellm_EntityType.KEY, "entity_id": "key-1", "response_cost": 1.0}
        )
        await writer._commit_spend_updates_to_db_with_redis(
            prisma_client=prisma,
            n_retry_times=0,
            proxy_logging_obj=_ledger_proxy_logging(),
        )

    assert len(db.committed) == 2
    assert {category for _, category in db.committed} == {"db_spend:LiteLLM_VerificationToken"}
    writes: Final = [event for event in db.events if event[0] == "write"]
    assert len(writes) == 2
    assert await client.xlen(_UPDATE_STREAM_KEY) == 0


@pytest.mark.asyncio
async def test_restored_stream_retry_keeps_original_batch_id_and_commits_under_it():
    client: Final = FakeAsyncRedis(server=FakeServer())
    writer: Final = _stream_writer(_StreamRedisCache(client))
    await writer.spend_update_queue.add_update(
        {"entity_type": Litellm_EntityType.KEY, "entity_id": "key-1", "response_cost": 1.0}
    )
    await writer.redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=writer.spend_update_queue,
        daily_spend_update_queue=writer.daily_spend_update_queue,
        daily_team_spend_update_queue=writer.daily_team_spend_update_queue,
        daily_org_spend_update_queue=writer.daily_org_spend_update_queue,
        daily_end_user_spend_update_queue=writer.daily_end_user_spend_update_queue,
        daily_agent_spend_update_queue=writer.daily_agent_spend_update_queue,
        window_spend_update_queue=writer.window_spend_update_queue,
    )
    drained: Final = await writer.redis_update_buffer.get_all_transactions_from_redis_buffer_pipeline()
    original_batch_id: Final = writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY)
    assert drained[0] is not None
    assert original_batch_id is not None

    await writer.redis_update_buffer.restore_transactions_to_redis(db_spend_update_transactions=drained[0])
    db: Final = _LedgerAwareDb()
    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY) == original_batch_id
    assert db.committed == frozenset({(original_batch_id, "db_spend:LiteLLM_VerificationToken")})
    writes: Final = [event for event in db.events if event[0] == "write"]
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_contended_team_member_requeue_acks_original_and_redrains_contended_subset_once():
    client: Final = FakeAsyncRedis(server=FakeServer())
    writer: Final = _stream_writer(_StreamRedisCache(client))
    db: Final = _LedgerAwareDb()
    db.locked_teams = frozenset({"team-1"})
    prisma: Final = _LedgerAwarePrisma(db)
    for entity_id in ("team_id::team-1::user_id::u-1", "team_id::team-2::user_id::u-2"):
        await writer.spend_update_queue.add_update(
            {
                "entity_type": Litellm_EntityType.TEAM_MEMBER,
                "entity_id": entity_id,
                "response_cost": 0.5,
            }
        )

    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=prisma,
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    batch_id: Final = writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY)
    assert batch_id is not None
    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    first_rows: Final = _team_member_writes(db.events)
    assert len(first_rows) == 1
    assert {row["team_id"] for row in first_rows[0]} == {"team-1"}
    assert await client.xlen(_UPDATE_STREAM_KEY) == 1
    assert (
        await _StreamRedisCache(client).async_xpending_ids(_UPDATE_STREAM_KEY, REDIS_SPEND_UPDATE_STREAM_GROUP, 10)
        == ()
    )

    db.locked_teams = None
    db.events.clear()
    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=prisma,
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert db.committed == frozenset(
        {
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-1"),
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-2"),
        }
    )
    second_rows: Final = _team_member_writes(db.events)
    assert len(second_rows) == 1
    assert second_rows[0] == [{"user_id": "u-2", "team_id": "team-2", "cost": 0.5}]
    assert await client.xlen(_UPDATE_STREAM_KEY) == 0


@pytest.mark.asyncio
async def test_team_member_crash_before_ack_replay_skips_the_claimed_write(monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    first_writer: Final = _stream_writer(_StreamRedisCache(client))
    db: Final = _LedgerAwareDb()
    await first_writer.spend_update_queue.add_update(
        {
            "entity_type": Litellm_EntityType.TEAM_MEMBER,
            "entity_id": "team_id::team-1::user_id::u-1",
            "response_cost": 0.5,
        }
    )
    first_writer.redis_update_buffer.ack_spend_buffer_entries = AsyncMock(
        side_effect=RuntimeError("process died before ack")
    )
    await first_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    batch_id: Final = first_writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY)
    assert batch_id is not None
    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    assert len(_team_member_writes(db.events)) == 1
    assert await client.xlen(_UPDATE_STREAM_KEY) == 1

    db.events.clear()
    second_writer: Final = _stream_writer(_StreamRedisCache(client))
    await second_writer._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert second_writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY) == batch_id
    assert _team_member_writes(db.events) == []
    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    assert await client.xlen(_UPDATE_STREAM_KEY) == 0


class _AmbiguousRestoredXaddCache(_StreamRedisCache):
    async def async_xadd_pipeline(
        self,
        xadd_list: Sequence[RedisStreamAddOperation],
        group: str | None = None,
    ) -> tuple[RedisPipelineCommandOutcome[int], ...]:
        outcomes: Final = await super().async_xadd_pipeline(xadd_list, group)
        if any("__litellm_spend_batch" in operation["fields"].get("payload", "") for operation in xadd_list):
            raise ConnectionError("connection lost after XADD applied")
        return outcomes


@pytest.mark.asyncio
async def test_ambiguous_team_member_requeue_xadd_applied_and_redrained_applies_contended_spend_once():
    client: Final = FakeAsyncRedis(server=FakeServer())
    writer: Final = _stream_writer(_AmbiguousRestoredXaddCache(client))
    db: Final = _LedgerAwareDb()
    db.locked_teams = frozenset({"team-1"})
    prisma: Final = _LedgerAwarePrisma(db)
    for entity_id in ("team_id::team-1::user_id::u-1", "team_id::team-2::user_id::u-2"):
        await writer.spend_update_queue.add_update(
            {
                "entity_type": Litellm_EntityType.TEAM_MEMBER,
                "entity_id": entity_id,
                "response_cost": 0.5,
            }
        )

    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=prisma,
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    batch_id: Final = writer.redis_update_buffer.ledger_batch_id_for_key(REDIS_UPDATE_BUFFER_KEY)
    assert batch_id is not None
    assert db.committed == frozenset({(batch_id, "db_spend:LiteLLM_TeamMembership:team-1")})
    first_rows: Final = _team_member_writes(db.events)
    assert len(first_rows) == 1
    assert first_rows[0] == [{"user_id": "u-1", "team_id": "team-1", "cost": 0.5}]
    assert await client.xlen(_UPDATE_STREAM_KEY) == 2

    db.locked_teams = None
    db.events.clear()
    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=prisma,
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert db.committed == frozenset(
        {
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-1"),
            (batch_id, "db_spend:LiteLLM_TeamMembership:team-2"),
        }
    )
    second_rows: Final = _team_member_writes(db.events)
    assert len(second_rows) == 1
    assert second_rows[0] == [{"user_id": "u-2", "team_id": "team-2", "cost": 0.5}]
    assert await client.xlen(_UPDATE_STREAM_KEY) == 0


@pytest.mark.parametrize("sqlstate", ["23514", "22021"])
@pytest.mark.asyncio
async def test_ledger_backed_main_batch_permanent_rejection_is_dropped_and_acked(sqlstate: str):
    db: Final = _LedgerAwareDb()
    db.fail_writes = True
    db.fail_table = "litellm_verificationtoken"
    db.write_error = _postgres_rejection(sqlstate)
    transactions: Final = _empty_spend_transactions(key_list_transactions={"key-1": 1.0})
    buffer: Final = _LedgerRedisBuffer(
        (transactions, None, None, None, None, None, None),
        {REDIS_UPDATE_BUFFER_KEY: "batch-main-rejected"},
    )

    await _ledger_writer(buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert [event for event in db.events if event[0] == "write"] == []
    assert buffer.acked == [(REDIS_UPDATE_BUFFER_KEY,)]
    assert buffer.restored == []
    assert db.committed == frozenset()


@pytest.mark.parametrize("sqlstate", ["23514", "22021"])
@pytest.mark.asyncio
async def test_ledger_backed_daily_batch_permanent_rejection_is_dropped_and_acked(sqlstate: str):
    rows: Final = {"key-a": _daily_txn(user_id="user-1")}
    db: Final = _DailySpendFakeDB(
        failing_table="LiteLLM_DailyUserSpend",
        failure=_postgres_rejection(sqlstate),
    )
    buffer: Final = _LedgerRedisBuffer(
        (None, rows, None, None, None, None, None),
        {REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY: "batch-daily-rejected"},
    )

    await _ledger_writer(buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert rows == {}
    assert buffer.acked == [(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,)]
    assert buffer.restored == []


@pytest.mark.parametrize("sqlstate", ["23514", "22021"])
@pytest.mark.asyncio
async def test_ledger_backed_window_batch_permanent_rejection_is_dropped_and_acked(sqlstate: str):
    window_transactions: Final = (
        build_window_spend_transaction(
            entity_type="team",
            entity_id="team-1",
            window_duration="7d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=2.0,
        ),
    )
    db: Final = _WindowSpendFakeDB()
    db.query_raw = AsyncMock(side_effect=_postgres_rejection(sqlstate))
    buffer: Final = _LedgerRedisBuffer(
        (None, None, None, None, None, None, window_transactions),
        {REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY: "batch-window-rejected"},
    )

    await _ledger_writer(buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert _window_spend_upserts(db) == []
    assert buffer.acked == [(REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,)]
    assert buffer.restored == []


def test_team_member_table_has_no_verifiable_batch_ledger_evidence():
    assert (
        _spend_table_has_ledger_evidence(
            "team_member_list_transactions",
            "batch",
            frozenset({"team_member_list_transactions"}),
        )
        is False
    )
    assert (
        _spend_table_has_ledger_evidence(
            "team_list_transactions",
            "batch",
            frozenset({"team_list_transactions"}),
        )
        is True
    )
    remaining: Final = _spend_tables_left_to_send(
        _team_member_only_transactions({"team_id::team-1::user_id::u-1": 1.0}),
        (),
        httpx.ReadTimeout("reply lost after the statement was sent"),
        in_flight_table="team_member_list_transactions",
        ledger_batch_id="batch",
    )
    assert remaining is None


class _WindowLedgerFakeBatcher:
    def __init__(self, db: "_WindowLedgerFakeDb") -> None:
        self.db = db

    def execute_raw(self, query: str, *args: object) -> None:
        self.db.events.append(("upsert", query, args))


class _WindowLedgerFakeTransaction:
    def __init__(self, db: "_WindowLedgerFakeDb") -> None:
        self.db = db

    async def execute_raw(self, query: str, *args: object) -> int:
        self.db.events.append(("execute", query, args))
        return 1

    def batch_(self) -> AbstractAsyncContextManager[_WindowLedgerFakeBatcher]:
        db = self.db

        @asynccontextmanager
        async def batch() -> AsyncIterator[_WindowLedgerFakeBatcher]:
            yield _WindowLedgerFakeBatcher(db)

        return batch()


class _WindowLedgerFakeDb:
    def __init__(self) -> None:
        self.events: list[tuple[object, ...]] = []

    async def query_raw(self, query: str, *args: object) -> list[dict[str, str]]:
        _ = (query, args)
        return [{"entity_type": "team", "entity_id": "team-1", "window_duration": "7d"}]

    def tx(self, timeout: timedelta | None = None) -> AbstractAsyncContextManager[_WindowLedgerFakeTransaction]:
        _ = timeout
        db = self

        @asynccontextmanager
        async def context() -> AsyncIterator[_WindowLedgerFakeTransaction]:
            yield _WindowLedgerFakeTransaction(db)

        return context()


@pytest.mark.asyncio
async def test_window_writer_claims_ledger_before_upsert_with_non_none_batch_id():
    window_transactions: Final = (
        build_window_spend_transaction(
            entity_type="team",
            entity_id="team-1",
            window_duration="7d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=2.0,
        ),
    )
    buffer: Final = _LedgerRedisBuffer(
        (None, None, None, None, None, None, window_transactions),
        {REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY: "batch-window-ledger-order"},
    )
    db: Final = _WindowLedgerFakeDb()

    await _ledger_writer(buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    claim_index: Final = next(
        index
        for index, event in enumerate(db.events)
        if event[0] == "execute" and "LiteLLM_SpendUpdateLedger" in str(event[1])
    )
    upsert_index: Final = next(
        index
        for index, event in enumerate(db.events)
        if event[0] == "upsert" and "LiteLLM_BudgetWindowSpend" in str(event[1])
    )
    assert claim_index < upsert_index
    assert db.events[claim_index][2] == (
        "batch-window-ledger-order",
        "db_spend:LiteLLM_BudgetWindowSpend",
    )
    assert buffer.acked == [(REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,)]


@pytest.mark.asyncio
async def test_rollup_writer_claims_ledger_before_upsert_with_non_none_batch_id():
    rollups: Final = {"gpt-4o::2026-08-11T00:00:00": _rollup_transaction()}
    mock_buffer: Final = AsyncMock()
    mock_buffer.store_in_memory_model_performance_rollup_updates_in_redis = AsyncMock()
    mock_buffer.get_all_model_performance_rollup_transactions_from_redis_buffer = AsyncMock(return_value=rollups)
    mock_buffer.ledger_batch_id_for_key = MagicMock(return_value="batch-rollup-ledger-order")
    mock_buffer.ack_spend_buffer_entries = AsyncMock()
    mock_buffer.restore_transactions_to_redis = AsyncMock()
    db: Final = _LedgerAwareDb()

    await _ledger_writer(cast(RedisUpdateBuffer, mock_buffer))._commit_model_performance_rollup_to_db_with_redis(
        prisma_client=_LedgerAwarePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    claim_index: Final = next(index for index, event in enumerate(db.events) if event[0] == "claim")
    upsert_index: Final = next(
        index
        for index, event in enumerate(db.events)
        if event[0] == "raw" and "LiteLLM_ModelPerformanceRollup" in str(event[1])
    )
    assert claim_index < upsert_index
    assert db.events[claim_index] == (
        "claim",
        "batch-rollup-ledger-order",
        "db_spend:LiteLLM_ModelPerformanceRollup:0",
    )
    mock_buffer.ack_spend_buffer_entries.assert_awaited_once_with(REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY)


@pytest.mark.asyncio
async def test_ledger_backed_window_batch_ambiguous_failure_is_still_restored():
    window_transactions: Final = (
        build_window_spend_transaction(
            entity_type="team",
            entity_id="team-1",
            window_duration="7d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=2.0,
        ),
    )
    db: Final = _WindowSpendFakeDB()
    db.query_raw = AsyncMock(side_effect=httpx.ReadTimeout("reply lost after the statement was sent"))
    buffer: Final = _LedgerRedisBuffer(
        (None, None, None, None, None, None, window_transactions),
        {REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY: "batch-window-ambiguous"},
    )

    await _ledger_writer(buffer)._commit_spend_updates_to_db_with_redis(
        prisma_client=_WindowSpendFakePrisma(db),
        n_retry_times=0,
        proxy_logging_obj=_ledger_proxy_logging(),
    )

    assert buffer.restored == [{"window_spend_update_transactions": window_transactions}]
    assert buffer.acked == []


@pytest.mark.asyncio
async def test_rollup_writer_permanent_rejection_is_dropped_and_acked_without_restore():
    rollups: Final = {"gpt-4o::2026-08-11T00:00:00": _rollup_transaction()}
    mock_buffer: Final = AsyncMock()
    mock_buffer.store_in_memory_model_performance_rollup_updates_in_redis = AsyncMock()
    mock_buffer.get_all_model_performance_rollup_transactions_from_redis_buffer = AsyncMock(return_value=rollups)
    mock_buffer.ledger_batch_id_for_key = MagicMock(return_value="batch-rollup-rejected")
    mock_buffer.ack_spend_buffer_entries = AsyncMock()
    mock_buffer.restore_transactions_to_redis = AsyncMock()
    db: Final = _LedgerAwareDb()

    with patch.object(
        DBSpendUpdateWriter,
        "update_model_performance_rollup",
        new=AsyncMock(side_effect=_postgres_rejection("23514")),
    ):
        await _ledger_writer(cast(RedisUpdateBuffer, mock_buffer))._commit_model_performance_rollup_to_db_with_redis(
            prisma_client=_LedgerAwarePrisma(db),
            n_retry_times=0,
            proxy_logging_obj=_ledger_proxy_logging(),
        )

    mock_buffer.ack_spend_buffer_entries.assert_awaited_once_with(REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY)
    mock_buffer.restore_transactions_to_redis.assert_not_awaited()
    assert db.committed == frozenset()
