"""
Handles buffering database `UPDATE` transactions in Redis before committing them to the database

This is to prevent deadlocks and improve reliability
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime
from functools import reduce
from itertools import chain
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    TypeAlias,
    TypeVar,
    cast,
)

from pydantic import TypeAdapter
from redis.exceptions import RedisError

from litellm._internal_context import with_service_target
from litellm._logging import verbose_proxy_logger
from litellm._uuid import uuid
from litellm.caching import RedisCache
from litellm.constants import (
    LITELLM_SPEND_BUFFER_USE_REDIS_STREAMS_ENV,
    MAX_REDIS_BUFFER_DEQUEUE_COUNT,
    REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_TAG_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
    REDIS_SPEND_LOGS_BUFFER_KEY,
    REDIS_SPEND_LOGS_BUFFER_MAX_ROWS,
    REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS,
    REDIS_SPEND_UPDATE_STREAM_GROUP,
    REDIS_SPEND_UPDATE_STREAM_MAXLEN,
    REDIS_TOOL_DISCOVERY_BUFFER_KEY,
    REDIS_UPDATE_BUFFER_KEY,
    REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
)
from litellm.litellm_core_utils.safe_json_dumps import safe_dumps
from litellm.proxy._types import (
    BaseDailySpendTransaction,
    DailyAgentSpendTransaction,
    DailyEndUserSpendTransaction,
    DailyOrganizationSpendTransaction,
    DailyTagSpendTransaction,
    DailyTeamSpendTransaction,
    DailyUserSpendTransaction,
    DBSpendUpdateTransactions,
    Litellm_EntityType,
    ModelPerformanceRollupTransaction,
    SpendUpdateQueueItem,
    ToolDiscoveryQueueItem,
)
from litellm.proxy.db.db_transaction_queue.base_update_queue import service_logger_obj
from litellm.proxy.db.db_transaction_queue.daily_spend_update_queue import (
    DailySpendUpdateQueue,
)
from litellm.proxy.db.db_transaction_queue.model_performance_rollup_update_queue import (
    ModelPerformanceRollupUpdateQueue,
)
from litellm.proxy.db.db_transaction_queue.spend_update_queue import SpendUpdateQueue
from litellm.proxy.db.db_transaction_queue.tool_discovery_queue import (
    ToolDiscoveryQueue,
    aggregate_tool_discoveries,
)
from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
    WindowSpendTransaction,
    WindowSpendUpdateQueue,
    to_wire_payload,
)
from litellm.proxy.db.spend_log_batching import SpendLogRow
from litellm.secret_managers.main import str_to_bool
from litellm.types.caching import (
    RedisPipelineLpopOperation,
    RedisPipelineRpushOperation,
    RedisStreamAddOperation,
    RedisStreamEntry,
)
from litellm.types.services import ServiceTypes

SPEND_QUEUE_TARGET: Final = "spend_queue"

_DURABLE_STREAM_METHODS: Final = (
    "async_xadd_pipeline",
    "async_ensure_stream_consumer_group",
    "async_xreadgroup",
    "async_xack",
    "async_xautoclaim",
    "async_replace_stream_entries",
)

_PIPELINE_SPEND_BUFFER_KEYS: Final = (
    REDIS_UPDATE_BUFFER_KEY,
    REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
    REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
    REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
)

if TYPE_CHECKING:
    from litellm.proxy.utils import PrismaClient
else:
    PrismaClient = Any

BufferedSpendTransactions: TypeAlias = DBSpendUpdateTransactions | Mapping[str, BaseDailySpendTransaction]

RestoreTransactions: TypeAlias = Callable[[], Awaitable[None]]

_SpendTransactionField: TypeAlias = Literal[
    "user_list_transactions",
    "end_user_list_transactions",
    "key_list_transactions",
    "team_list_transactions",
    "team_member_list_transactions",
    "org_list_transactions",
    "org_member_list_transactions",
    "project_list_transactions",
    "tag_list_transactions",
    "agent_list_transactions",
    "model_access_group_list_transactions",
]

_SPEND_TRANSACTION_FIELDS: Final[tuple[_SpendTransactionField, ...]] = (
    "user_list_transactions",
    "end_user_list_transactions",
    "key_list_transactions",
    "team_list_transactions",
    "team_member_list_transactions",
    "org_list_transactions",
    "org_member_list_transactions",
    "project_list_transactions",
    "tag_list_transactions",
    "agent_list_transactions",
    "model_access_group_list_transactions",
)

_ValueT = TypeVar("_ValueT")


def _spend_log_json_default(value: object) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


def _encode_spend_log_row(row: SpendLogRow) -> str:
    return json.dumps(row, default=_spend_log_json_default)


def _decode_spend_log_row(encoded: str) -> dict[str, object] | None:
    decoded: Final = json.loads(encoded)
    return decoded if isinstance(decoded, dict) else None


def _accumulated_spend(totals: Mapping[str, float], entities: Mapping[str, float]) -> dict[str, float]:
    return {**totals, **{entity_id: totals.get(entity_id, 0) + amount for entity_id, amount in entities.items()}}


def _entity_transactions(transaction: DBSpendUpdateTransactions, field: _SpendTransactionField) -> dict[str, float]:
    entities: Final[dict[str, float] | None] = transaction.get(field)
    return entities if isinstance(entities, dict) else {}


def _merged_entity_transactions(
    list_of_transactions: Sequence[DBSpendUpdateTransactions],
    field: _SpendTransactionField,
) -> dict[str, float]:
    return reduce(
        _accumulated_spend,
        (_entity_transactions(transaction, field) for transaction in list_of_transactions),
        {},
    )


_TOOL_DISCOVERY_ITEMS: Final = TypeAdapter(list[ToolDiscoveryQueueItem])


class RedisUpdateBuffer:
    """
    Handles buffering database `UPDATE` transactions in Redis before committing them to the database

    This is to prevent deadlocks and improve reliability
    """

    def __init__(
        self,
        redis_cache: RedisCache | None = None,
    ):
        self.redis_cache = redis_cache
        self._stream_consumer_name: Final = f"litellm-spend-buffer-{uuid.uuid4()}"
        self._pending_stream_entries: dict[str, tuple[RedisStreamEntry, ...]] = {}

    @staticmethod
    def _spend_streams_flag_enabled() -> bool:
        raw: Final = os.getenv(LITELLM_SPEND_BUFFER_USE_REDIS_STREAMS_ENV)
        if raw is None:
            return True
        parsed: Final = str_to_bool(raw)
        return True if parsed is None else parsed

    @staticmethod
    def _redis_supports_streams(redis_cache: object) -> bool:
        return all(callable(getattr(type(redis_cache), name, None)) for name in _DURABLE_STREAM_METHODS)

    def durable_streams_active(self) -> bool:
        return (
            self._spend_streams_flag_enabled()
            and self.redis_cache is not None
            and self._redis_supports_streams(self.redis_cache)
        )

    def _record_pending_stream_entries(
        self,
        entries_by_key: Mapping[str, tuple[RedisStreamEntry, ...]],
    ) -> None:
        updated: Final = dict(self._pending_stream_entries)
        for redis_key, entries in entries_by_key.items():
            if entries:
                updated[redis_key] = entries
            else:
                updated.pop(redis_key, None)
        self._pending_stream_entries = updated

    async def _drain_stream_key(
        self,
        redis_key: str,
        limit: int,
    ) -> tuple[RedisStreamEntry, ...]:
        if self.redis_cache is None:
            return ()
        group: Final = REDIS_SPEND_UPDATE_STREAM_GROUP
        consumer: Final = self._stream_consumer_name
        await self.redis_cache.async_ensure_stream_consumer_group(redis_key, group)
        max_count: Final = max(1, limit)
        ordered: Final[dict[str, RedisStreamEntry]] = {}
        own_pending: Final = await self.redis_cache.async_xreadgroup(
            redis_key, group, consumer, max_count, start_id="0"
        )
        for entry in own_pending:
            ordered.setdefault(entry.entry_id, entry)
        remaining: Final = max_count - len(ordered)
        if remaining > 0:
            claimed: Final = await self._reclaim_stream_entries(redis_key, group, consumer, remaining)
            for entry in claimed:
                ordered.setdefault(entry.entry_id, entry)
        remaining_after_claim: Final = max_count - len(ordered)
        if remaining_after_claim > 0:
            new_entries: Final = await self.redis_cache.async_xreadgroup(
                redis_key, group, consumer, remaining_after_claim, start_id=">"
            )
            for entry in new_entries:
                ordered.setdefault(entry.entry_id, entry)
        return tuple(ordered.values())

    async def _reclaim_stream_entries(
        self,
        redis_key: str,
        group: str,
        consumer: str,
        count: int,
    ) -> tuple[RedisStreamEntry, ...]:
        if self.redis_cache is None:
            return ()
        min_idle_ms: Final = REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS
        try:
            return await self.redis_cache.async_xautoclaim(redis_key, group, consumer, min_idle_ms, count)
        except Exception as e:  # noqa: BLE001  # degrade and log instead of crashing the spend tick
            from redis.exceptions import ResponseError

            if not isinstance(e, ResponseError) or "unknown command" not in str(e).lower():
                raise
            pending_ids: Final = await self.redis_cache.async_xpending_ids(redis_key, group, count)
            return await self.redis_cache.async_xclaim(redis_key, group, consumer, min_idle_ms, pending_ids)

    async def _restore_stream_transactions(
        self,
        redis_key: str,
        payload: str,
        *,
        replace_pending: bool,
    ) -> None:
        if self.redis_cache is None:
            return
        group: Final = REDIS_SPEND_UPDATE_STREAM_GROUP
        pending: Final = self._pending_stream_entries.get(redis_key, ())
        try:
            if replace_pending and pending:
                await self.redis_cache.async_replace_stream_entries(
                    key=redis_key,
                    group=group,
                    entry_ids=tuple(entry.entry_id for entry in pending),
                    payload=payload,
                    max_len=REDIS_SPEND_UPDATE_STREAM_MAXLEN,
                )
                self._record_pending_stream_entries({redis_key: ()})
            else:
                _ = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[RedisStreamAddOperation(key=redis_key, fields={"payload": payload})],
                    max_len=REDIS_SPEND_UPDATE_STREAM_MAXLEN,
                )
            verbose_proxy_logger.info(
                "Spend tracking - restored uncommitted transactions to Redis stream (key=%s).",
                redis_key,
            )
        except Exception as e:  # noqa: BLE001  # degrade and log instead of crashing the spend tick
            verbose_proxy_logger.error(
                "Spend tracking - failed to restore uncommitted transactions to Redis stream (key=%s). "
                "Pending stream entries remain unacknowledged for retry. Error: %s",
                redis_key,
                str(e),
            )

    @with_service_target(SPEND_QUEUE_TARGET)
    async def ack_spend_buffer_entries(self, *redis_keys: str) -> None:
        if self.redis_cache is None or not self.durable_streams_active():
            return
        group: Final = REDIS_SPEND_UPDATE_STREAM_GROUP
        keys_to_ack: Final = tuple(key for key in redis_keys if self._pending_stream_entries.get(key))
        for redis_key in keys_to_ack:
            entries = self._pending_stream_entries.get(redis_key, ())
            try:
                _ = await self.redis_cache.async_xack(
                    redis_key,
                    group,
                    tuple(entry.entry_id for entry in entries),
                )
                self._record_pending_stream_entries({redis_key: ()})
            except Exception as e:  # noqa: BLE001  # degrade and log instead of crashing the spend tick
                verbose_proxy_logger.error(
                    "Spend tracking - failed to acknowledge committed stream entries (key=%s). "
                    "They may be redelivered by reclaim. Error: %s",
                    redis_key,
                    str(e),
                )

    @staticmethod
    def should_commit_spend_updates_to_redis() -> bool:
        """
        Checks if the Pod should commit spend updates to Redis

        This setting enables buffering database transactions in Redis
        to improve reliability and reduce database contention
        """
        from litellm.proxy.proxy_server import general_settings

        _use_redis_transaction_buffer: bool | str | None = general_settings.get("use_redis_transaction_buffer", False)
        if isinstance(_use_redis_transaction_buffer, str):
            _use_redis_transaction_buffer = str_to_bool(_use_redis_transaction_buffer)
        if _use_redis_transaction_buffer is None:
            return False
        return _use_redis_transaction_buffer

    _should_commit_spend_updates_to_redis = should_commit_spend_updates_to_redis

    @with_service_target(SPEND_QUEUE_TARGET)
    async def _store_transactions_in_redis(
        self,
        transactions: Mapping[str, object] | None,
        redis_key: str,
        service_type: ServiceTypes,
        *,
        restore_on_failure: RestoreTransactions,
    ) -> None:
        """
        Helper method to store transactions in Redis and emit an event

        Args:
            transactions: The transactions to store
            redis_key: The Redis key to store under
            service_type: The service type for event emission
            restore_on_failure: Re-enqueues transactions when Redis cannot accept them
        """
        if transactions is None or len(transactions) == 0:
            return

        if self.redis_cache is None:
            await restore_on_failure()
            return

        list_of_transactions: Final = [safe_dumps(transactions)]
        current_redis_buffer_size: int
        try:
            if self.durable_streams_active():
                lengths: Final = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[RedisStreamAddOperation(key=redis_key, fields={"payload": list_of_transactions[0]})],
                    max_len=REDIS_SPEND_UPDATE_STREAM_MAXLEN,
                )
                current_redis_buffer_size = lengths[0] if lengths else 0
            else:
                current_redis_buffer_size = await self.redis_cache.async_rpush(
                    key=redis_key,
                    values=list_of_transactions,
                )
        except Exception as e:  # noqa: BLE001  # degrade and log instead of crashing the spend tick
            verbose_proxy_logger.error(
                "Spend tracking - failed to push spend updates to Redis (redis_key=%s). Error: %s",
                redis_key,
                str(e),
            )
            await restore_on_failure()
            return

        verbose_proxy_logger.debug(
            "Spend tracking - pushed spend updates to Redis buffer. redis_key=%s, buffer_size=%s",
            redis_key,
            current_redis_buffer_size,
        )
        await self._emit_new_item_added_to_redis_buffer_event(
            queue_size=current_redis_buffer_size,
            service=service_type,
        )

    @with_service_target(SPEND_QUEUE_TARGET)
    async def store_in_memory_spend_updates_in_redis(
        self,
        spend_update_queue: SpendUpdateQueue,
        daily_spend_update_queue: DailySpendUpdateQueue,
        daily_team_spend_update_queue: DailySpendUpdateQueue,
        daily_org_spend_update_queue: DailySpendUpdateQueue,
        daily_end_user_spend_update_queue: DailySpendUpdateQueue,
        daily_agent_spend_update_queue: DailySpendUpdateQueue,
        window_spend_update_queue: WindowSpendUpdateQueue | None = None,
    ):
        """
        Stores the in-memory spend updates to Redis

        Stores the following in memory data structures in Redis:
            - SpendUpdateQueue - Key, User, Team, TeamMember, Org, EndUser Spend updates
            - DailySpendUpdateQueue - Daily Spend updates Aggregate view

        For SpendUpdateQueue:
            Each transaction is a dict stored as following:
            - key is the entity id
            - value is the spend amount

                ```
                Redis List:
                key_list_transactions:
                [
                    "0929880201": 1.2,
                    "0929880202": 0.01,
                    "0929880203": 0.001,
                ]
                ```

        For DailySpendUpdateQueue:
            Each transaction is a Dict[str, DailyUserSpendTransaction] stored as following:
            - key is the daily_transaction_key
            - value is the DailyUserSpendTransaction

                ```
                Redis List:
                daily_spend_update_transactions:
                [
                    {
                        "user_keyhash_1_model_1": {
                            "spend": 1.2,
                            "prompt_tokens": 1000,
                            "completion_tokens": 1000,
                            "api_requests": 1000,
                            "successful_requests": 1000,
                        },

                    }
                ]
                ```
        """
        if self.redis_cache is None:
            verbose_proxy_logger.debug("redis_cache is None, skipping store_in_memory_spend_updates_in_redis")
            return

        # Get all transactions
        db_spend_update_transactions: Final = (
            await spend_update_queue.flush_and_get_aggregated_db_spend_update_transactions()
        )
        daily_spend_update_transactions: Final = (
            await daily_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        daily_team_spend_update_transactions: Final = (
            await daily_team_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        daily_org_spend_update_transactions: Final = (
            await daily_org_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        daily_end_user_spend_update_transactions: Final = (
            await daily_end_user_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        daily_agent_spend_update_transactions: Final = (
            await daily_agent_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        window_spend_update_transactions: Final = (
            await window_spend_update_queue.flush_and_get_aggregated_window_spend_transactions()
            if window_spend_update_queue is not None
            else ()
        )

        verbose_proxy_logger.debug("ALL DB SPEND UPDATE TRANSACTIONS: %s", db_spend_update_transactions)
        verbose_proxy_logger.debug("ALL DAILY SPEND UPDATE TRANSACTIONS: %s", daily_spend_update_transactions)

        # Build a list of rpush operations, skipping empty/None transaction sets
        _queue_configs = [
            (
                db_spend_update_transactions,
                REDIS_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_spend_update_transactions,
                REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_team_spend_update_transactions,
                REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_TEAM_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_org_spend_update_transactions,
                REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_ORG_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_end_user_spend_update_transactions,
                REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_END_USER_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_agent_spend_update_transactions,
                REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_AGENT_SPEND_UPDATE_QUEUE,
            ),
            (
                tuple(map(to_wire_payload, window_spend_update_transactions)),
                REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_WINDOW_SPEND_UPDATE_QUEUE,
            ),
        ]

        rpush_list: Final[list[RedisPipelineRpushOperation]] = []
        service_types: Final[list[ServiceTypes]] = []
        for transactions, redis_key, service_type in _queue_configs:
            if transactions is None or len(transactions) == 0:
                continue
            rpush_list.append(
                RedisPipelineRpushOperation(
                    key=redis_key,
                    values=[safe_dumps(transactions)],
                )
            )
            service_types.append(service_type)

        if len(rpush_list) == 0:
            return

        result_lengths: list[int]
        try:
            if self.durable_streams_active():
                result_lengths = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[
                        RedisStreamAddOperation(
                            key=op["key"],
                            fields={"payload": cast(  # cast-ok: rpush values are typed object but always a str JSON payload
                                str, op["values"][0]
                            )},
                        )
                        for op in rpush_list
                    ],
                    max_len=REDIS_SPEND_UPDATE_STREAM_MAXLEN,
                )
            else:
                result_lengths = await self.redis_cache.async_rpush_pipeline(
                    rpush_list=rpush_list,
                )
        except Exception as e:  # noqa: BLE001  # degrade and log instead of crashing the spend tick
            # The in-memory queues were already drained above. If we let the
            # exception propagate without restoring, the aggregated spend is
            # permanently lost. Re-enqueue so the next scheduler tick retries.
            verbose_proxy_logger.error(
                "Spend tracking - failed to push aggregated spend updates to Redis. "
                "Restoring %d transaction sets to in-memory queues for retry on next tick. "
                "Error: %s",
                len(rpush_list),
                str(e),
            )
            await self._restore_spend_updates_to_in_memory_queues(
                db_spend_update_transactions=db_spend_update_transactions,
                daily_spend_update_transactions=daily_spend_update_transactions,
                daily_team_spend_update_transactions=daily_team_spend_update_transactions,
                daily_org_spend_update_transactions=daily_org_spend_update_transactions,
                daily_end_user_spend_update_transactions=daily_end_user_spend_update_transactions,
                daily_agent_spend_update_transactions=daily_agent_spend_update_transactions,
                window_spend_update_transactions=window_spend_update_transactions,
                spend_update_queue=spend_update_queue,
                daily_spend_update_queue=daily_spend_update_queue,
                daily_team_spend_update_queue=daily_team_spend_update_queue,
                daily_org_spend_update_queue=daily_org_spend_update_queue,
                daily_end_user_spend_update_queue=daily_end_user_spend_update_queue,
                daily_agent_spend_update_queue=daily_agent_spend_update_queue,
                window_spend_update_queue=window_spend_update_queue,
            )
            return

        # Emit gauge events for each queue
        for i, queue_size in enumerate(result_lengths):
            if i < len(service_types):
                await self._emit_new_item_added_to_redis_buffer_event(
                    queue_size=queue_size,
                    service=service_types[i],
                )

    @staticmethod
    async def _restore_spend_updates_to_in_memory_queues(
        db_spend_update_transactions: DBSpendUpdateTransactions | None,
        daily_spend_update_transactions: dict[str, BaseDailySpendTransaction] | None,
        daily_team_spend_update_transactions: dict[str, BaseDailySpendTransaction] | None,
        daily_org_spend_update_transactions: dict[str, BaseDailySpendTransaction] | None,
        daily_end_user_spend_update_transactions: dict[str, BaseDailySpendTransaction] | None,
        daily_agent_spend_update_transactions: dict[str, BaseDailySpendTransaction] | None,
        window_spend_update_transactions: tuple[WindowSpendTransaction, ...] | None,
        spend_update_queue: SpendUpdateQueue,
        daily_spend_update_queue: DailySpendUpdateQueue,
        daily_team_spend_update_queue: DailySpendUpdateQueue,
        daily_org_spend_update_queue: DailySpendUpdateQueue,
        daily_end_user_spend_update_queue: DailySpendUpdateQueue,
        daily_agent_spend_update_queue: DailySpendUpdateQueue,
        window_spend_update_queue: WindowSpendUpdateQueue | None,
    ) -> None:
        """
        Put drained-but-unpushed transactions back into in-memory queues.

        Called when the Redis rpush pipeline raises. Without this, all spend
        data aggregated during the current scheduler tick is permanently lost
        because the source queues were already drained before the rpush.
        """
        if db_spend_update_transactions is not None:
            entity_entries: Final[list[tuple[Litellm_EntityType, dict[str, float] | None]]] = [
                (
                    Litellm_EntityType.USER,
                    db_spend_update_transactions.get("user_list_transactions"),
                ),
                (
                    Litellm_EntityType.END_USER,
                    db_spend_update_transactions.get("end_user_list_transactions"),
                ),
                (
                    Litellm_EntityType.KEY,
                    db_spend_update_transactions.get("key_list_transactions"),
                ),
                (
                    Litellm_EntityType.TEAM,
                    db_spend_update_transactions.get("team_list_transactions"),
                ),
                (
                    Litellm_EntityType.TEAM_MEMBER,
                    db_spend_update_transactions.get("team_member_list_transactions"),
                ),
                (
                    Litellm_EntityType.ORGANIZATION,
                    db_spend_update_transactions.get("org_list_transactions"),
                ),
                (
                    Litellm_EntityType.ORGANIZATION_MEMBER,
                    db_spend_update_transactions.get("org_member_list_transactions"),
                ),
                (
                    Litellm_EntityType.PROJECT,
                    db_spend_update_transactions.get("project_list_transactions"),
                ),
                (
                    Litellm_EntityType.TAG,
                    db_spend_update_transactions.get("tag_list_transactions"),
                ),
                (
                    Litellm_EntityType.AGENT,
                    db_spend_update_transactions.get("agent_list_transactions"),
                ),
                (
                    Litellm_EntityType.MODEL_ACCESS_GROUP,
                    db_spend_update_transactions.get("model_access_group_list_transactions"),
                ),
            ]
            for entity_type, entities in entity_entries:
                if not entities:
                    continue
                for entity_id, cost in entities.items():
                    await spend_update_queue.add_update(
                        SpendUpdateQueueItem(
                            entity_type=entity_type,
                            entity_id=entity_id,
                            response_cost=cost,
                        )
                    )

        daily_pairs: Final[list[tuple[dict[str, BaseDailySpendTransaction] | None, DailySpendUpdateQueue]]] = [
            (daily_spend_update_transactions, daily_spend_update_queue),
            (daily_team_spend_update_transactions, daily_team_spend_update_queue),
            (daily_org_spend_update_transactions, daily_org_spend_update_queue),
            (
                daily_end_user_spend_update_transactions,
                daily_end_user_spend_update_queue,
            ),
            (daily_agent_spend_update_transactions, daily_agent_spend_update_queue),
        ]
        for daily_txns, daily_queue in daily_pairs:
            if daily_txns:
                await daily_queue.update_queue.put(daily_txns)

        if window_spend_update_transactions and window_spend_update_queue is not None:
            await window_spend_update_queue.update_queue.put(window_spend_update_transactions)

    @with_service_target(SPEND_QUEUE_TARGET)
    async def restore_transactions_to_redis(
        self,
        db_spend_update_transactions: DBSpendUpdateTransactions | None = None,
        daily_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        daily_team_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        daily_org_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        daily_end_user_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        daily_agent_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        daily_tag_spend_update_transactions: Mapping[str, BaseDailySpendTransaction] | None = None,
        window_spend_update_transactions: Sequence[WindowSpendTransaction] | None = None,
        replace_pending: bool = True,
    ) -> None:
        """
        Re-push transactions that were popped from Redis but not committed to the DB.

        The leader drains the buffers with a destructive ``lpop`` before committing to
        the database. When a commit fails after its retries are exhausted, the popped
        transactions must be pushed back so a later scheduler tick can retry them;
        otherwise the aggregated spend is lost permanently. The re-pushed payloads use
        the same JSON encoding as the store path, so the next drain parses them normally.
        """
        if self.redis_cache is None:
            return

        restore_configs: Final = (
            (db_spend_update_transactions, REDIS_UPDATE_BUFFER_KEY),
            (daily_spend_update_transactions, REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY),
            (daily_team_spend_update_transactions, REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY),
            (daily_org_spend_update_transactions, REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY),
            (daily_end_user_spend_update_transactions, REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY),
            (daily_agent_spend_update_transactions, REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY),
            (daily_tag_spend_update_transactions, REDIS_DAILY_TAG_SPEND_UPDATE_BUFFER_KEY),
            (
                None
                if window_spend_update_transactions is None
                else tuple(map(to_wire_payload, window_spend_update_transactions)),
                REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
            ),
        )

        rpush_list: Final = tuple(
            RedisPipelineRpushOperation(key=redis_key, values=(safe_dumps(transactions),))
            for transactions, redis_key in restore_configs
            if transactions
        )
        if len(rpush_list) == 0:
            return

        if self.durable_streams_active():
            for op in rpush_list:
                await self._restore_stream_transactions(
                    op["key"],
                    cast(str, op["values"][0]),  # cast-ok: rpush values are typed object but always a str
                    replace_pending=replace_pending,
                )
            return

        try:
            await self.redis_cache.async_rpush_pipeline(rpush_list=rpush_list)
            verbose_proxy_logger.info(
                "Spend tracking - restored %d uncommitted transaction set(s) to Redis for retry on next tick.",
                len(rpush_list),
            )
        except RedisError as e:
            verbose_proxy_logger.error(
                "Spend tracking - failed to restore uncommitted transactions to Redis. "
                "These spend updates are lost. Error: %s",
                str(e),
            )

    @with_service_target(SPEND_QUEUE_TARGET)
    async def store_tool_discoveries_in_redis(self, tool_discovery_queue: ToolDiscoveryQueue) -> None:
        """Move this worker's pending tool rows to Redis so only the leader writes LiteLLM_ToolTable."""
        if self.redis_cache is None:
            return
        items: Final = tool_discovery_queue.flush()
        if not items:
            return
        try:
            _ = await self.redis_cache.async_rpush_pipeline(
                rpush_list=[
                    RedisPipelineRpushOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, values=[safe_dumps(items)])
                ]
            )
        except (RedisError, OSError, asyncio.TimeoutError) as e:
            verbose_proxy_logger.error(
                "Tool discovery - failed to push %d tool rows to Redis, restoring them for the next tick. Error: %s",
                len(items),
                str(e),
            )
            for item in items:
                tool_discovery_queue.add_update(item)

    @with_service_target(SPEND_QUEUE_TARGET)
    async def restore_tool_discoveries_to_redis(self, items: Sequence[ToolDiscoveryQueueItem]) -> None:
        """Put drained tool rows back for the next drain after a write that provably did not apply."""
        if self.redis_cache is None or not items:
            return
        _ = await self.redis_cache.async_rpush_pipeline(
            rpush_list=[
                RedisPipelineRpushOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, values=[safe_dumps(list(items))])
            ]
        )

    @with_service_target(SPEND_QUEUE_TARGET)
    async def get_all_tool_discoveries_from_redis_buffer(self) -> tuple[ToolDiscoveryQueueItem, ...]:
        """Drain every worker's tool rows and fold them to one row per tool_name."""
        if self.redis_cache is None:
            return ()
        popped: Final = await self.redis_cache.async_lpop_pipeline(
            lpop_list=[
                RedisPipelineLpopOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, count=MAX_REDIS_BUFFER_DEQUEUE_COUNT)
            ]
        )
        entries: Final = popped[0] if popped else None
        if not entries:
            return ()
        batches: Final = tuple(_TOOL_DISCOVERY_ITEMS.validate_json(entry) for entry in entries)
        return aggregate_tool_discoveries(chain.from_iterable(batches))

    @with_service_target(SPEND_QUEUE_TARGET)
    async def store_spend_logs_in_redis(
        self,
        rows: Sequence[SpendLogRow],
        max_rows: int = REDIS_SPEND_LOGS_BUFFER_MAX_ROWS,
    ) -> bool:
        """Park spend-log rows in Redis so they outlive this pod, dropping the oldest past ``max_rows``."""
        if self.redis_cache is None or len(rows) == 0 or not self.should_commit_spend_updates_to_redis():
            return False
        try:
            buffer_size: Final = await self.redis_cache.async_rpush_and_trim(
                key=REDIS_SPEND_LOGS_BUFFER_KEY,
                values=tuple(_encode_spend_log_row(row) for row in rows),
                max_len=max_rows,
            )
            overflow: Final = buffer_size - max_rows
            if overflow > 0:
                verbose_proxy_logger.error(
                    "Spend tracking - Redis spend log buffer is at its %d row cap; dropped the %d oldest spend logs",
                    max_rows,
                    overflow,
                )
        except Exception as e:  # noqa: BLE001  # the caller falls back to the in-memory queue on any Redis fault
            verbose_proxy_logger.error(
                "Spend tracking - failed to park %d spend log rows in Redis. Error: %s", len(rows), str(e)
            )
            return False
        verbose_proxy_logger.info("Spend tracking - parked %d spend log rows in Redis for a later flush", len(rows))
        return True

    @with_service_target(SPEND_QUEUE_TARGET)
    async def get_spend_logs_from_redis_buffer(self, limit: int) -> tuple[dict[str, object], ...]:
        """Atomically take up to ``limit`` parked spend-log rows out of Redis."""
        if self.redis_cache is None or not self.should_commit_spend_updates_to_redis():
            return ()
        popped: Final[str | list[str] | None] = await self.redis_cache.async_lpop(
            key=REDIS_SPEND_LOGS_BUFFER_KEY,
            count=limit,
        )
        if popped is None:
            return ()
        encoded_rows: Final = tuple(popped) if isinstance(popped, list) else (popped,)
        decoded_rows: Final = (_decode_spend_log_row(encoded) for encoded in encoded_rows)
        return tuple(row for row in decoded_rows if row is not None)

    @staticmethod
    def _number_of_transactions_to_store_in_redis(
        db_spend_update_transactions: DBSpendUpdateTransactions,
    ) -> int:
        """
        Gets the number of transactions to store in Redis
        """
        return sum(
            len(_entity_transactions(db_spend_update_transactions, field)) for field in _SPEND_TRANSACTION_FIELDS
        )

    @staticmethod
    def _remove_prefix_from_keys(data: Mapping[str, _ValueT], prefix: str) -> dict[str, _ValueT]:
        """
        Removes the specified prefix from the keys of a dictionary.
        """
        return {key.replace(prefix, "", 1): value for key, value in data.items()}

    @with_service_target(SPEND_QUEUE_TARGET)
    async def get_all_update_transactions_from_redis_buffer(
        self,
    ) -> DBSpendUpdateTransactions | None:
        """
        Gets all the update transactions from Redis

        On Redis we store a list of transactions as a JSON string

        eg.
            [
                DBSpendUpdateTransactions(
                    user_list_transactions={
                        "user_id_1": 1.2,
                        "user_id_2": 0.01,
                    },
                    end_user_list_transactions={},
                    key_list_transactions={
                        "0929880201": 1.2,
                        "0929880202": 0.01,
                    },
                    team_list_transactions={},
                    team_member_list_transactions={},
                    org_list_transactions={},
                ),
                DBSpendUpdateTransactions(
                    user_list_transactions={
                        "user_id_3": 1.2,
                        "user_id_4": 0.01,
                    },
                    end_user_list_transactions={},
                    key_list_transactions={
                        "key_id_1": 1.2,
                        "key_id_2": 0.01,
                    },
                    team_list_transactions={},
                    team_member_list_transactions={},
                    org_list_transactions={},
            ]
        """
        if self.redis_cache is None:
            return None
        list_of_transactions: str | Sequence[str] | None
        if self.durable_streams_active():
            stream_entries: Final = await self._drain_stream_key(
                REDIS_UPDATE_BUFFER_KEY, MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            self._record_pending_stream_entries({REDIS_UPDATE_BUFFER_KEY: stream_entries})
            list_of_transactions = tuple(entry.payload for entry in stream_entries) or None
        else:
            list_of_transactions = await self.redis_cache.async_lpop(
                key=REDIS_UPDATE_BUFFER_KEY,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
        if list_of_transactions is None:
            return None

        verbose_proxy_logger.info(
            "Spend tracking - drained %d spend update batches from Redis buffer (key=%s). "
            "They must be committed and acknowledged.",
            len(list_of_transactions) if isinstance(list_of_transactions, (list, tuple)) else 1,
            REDIS_UPDATE_BUFFER_KEY,
        )

        # Parse the list of transactions from JSON strings
        parsed_transactions: Final = self._parse_list_of_transactions(list_of_transactions)

        # If there are no transactions, return None
        if len(parsed_transactions) == 0:
            return None

        # Combine all transactions into a single transaction
        combined_transaction: Final = self._combine_list_of_transactions(parsed_transactions)

        return combined_transaction

    @with_service_target(SPEND_QUEUE_TARGET)
    async def get_all_transactions_from_redis_buffer_pipeline(
        self,
    ) -> tuple[
        DBSpendUpdateTransactions | None,
        dict[str, DailyUserSpendTransaction] | None,
        dict[str, DailyTeamSpendTransaction] | None,
        dict[str, DailyOrganizationSpendTransaction] | None,
        dict[str, DailyEndUserSpendTransaction] | None,
        dict[str, DailyAgentSpendTransaction] | None,
        tuple[WindowSpendTransaction, ...] | None,
    ]:
        """
        Drains the main 7 Redis buffer queues in a single pipeline round-trip.

        Returns a 7-tuple of parsed results in this order:
            0: DBSpendUpdateTransactions
            1: daily user spend
            2: daily team spend
            3: daily org spend
            4: daily end-user spend
            5: daily agent spend
            6: budget window spend
        """
        if self.redis_cache is None:
            return None, None, None, None, None, None, None

        raw_results: list[list[str] | None]
        if self.durable_streams_active():
            stream_results: Final = {
                key: await self._drain_stream_key(key, MAX_REDIS_BUFFER_DEQUEUE_COUNT)
                for key in _PIPELINE_SPEND_BUFFER_KEYS
            }
            self._record_pending_stream_entries(stream_results)
            raw_results = [
                [entry.payload for entry in stream_results[key]] or None for key in _PIPELINE_SPEND_BUFFER_KEYS
            ]
        else:
            lpop_list: Final[list[RedisPipelineLpopOperation]] = [
                RedisPipelineLpopOperation(key=REDIS_UPDATE_BUFFER_KEY, count=MAX_REDIS_BUFFER_DEQUEUE_COUNT),
                RedisPipelineLpopOperation(
                    key=REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
                RedisPipelineLpopOperation(
                    key=REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
                RedisPipelineLpopOperation(
                    key=REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
                RedisPipelineLpopOperation(
                    key=REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
                RedisPipelineLpopOperation(
                    key=REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
                RedisPipelineLpopOperation(
                    key=REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
                    count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                ),
            ]
            raw_results = await self.redis_cache.async_lpop_pipeline(lpop_list=lpop_list)

        # Pad with None if pipeline returned fewer results than expected
        while len(raw_results) < 7:
            raw_results.append(None)

        # Slot 0: DBSpendUpdateTransactions
        db_spend: DBSpendUpdateTransactions | None = None
        if raw_results[0] is not None:
            parsed: Final = self._parse_list_of_transactions(raw_results[0])
            if len(parsed) > 0:
                db_spend = self._combine_list_of_transactions(parsed)

        # Slots 1-5: daily spend categories
        daily_results: Final[list[dict[str, BaseDailySpendTransaction] | None]] = []
        for slot in range(1, 6):
            slot_result = raw_results[slot]
            if slot_result is None:
                daily_results.append(None)
            else:
                list_of_daily = [json.loads(t) for t in slot_result]
                aggregated = DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(list_of_daily)
                daily_results.append(aggregated)

        window_spend: Final = (
            WindowSpendUpdateQueue.get_aggregated_window_spend_transactions(
                tuple(json.loads(transaction) for transaction in raw_results[6])
            )
            if raw_results[6] is not None
            else None
        )

        return (
            db_spend,
            cast(dict[str, DailyUserSpendTransaction] | None, daily_results[0]),
            cast(dict[str, DailyTeamSpendTransaction] | None, daily_results[1]),
            cast(dict[str, DailyOrganizationSpendTransaction] | None, daily_results[2]),
            cast(dict[str, DailyEndUserSpendTransaction] | None, daily_results[3]),
            cast(dict[str, DailyAgentSpendTransaction] | None, daily_results[4]),
            window_spend,
        )

    async def store_in_memory_daily_tag_spend_updates_in_redis(
        self,
        daily_tag_spend_update_queue: DailySpendUpdateQueue,
    ) -> None:
        """
        Flush in-memory daily tag spend updates and append them to Redis.
        """
        daily_tag_spend_update_transactions: Final = (
            await daily_tag_spend_update_queue.flush_and_get_aggregated_daily_spend_update_transactions()
        )
        await self._store_transactions_in_redis(
            transactions=daily_tag_spend_update_transactions,
            redis_key=REDIS_DAILY_TAG_SPEND_UPDATE_BUFFER_KEY,
            service_type=ServiceTypes.REDIS_DAILY_TAG_SPEND_UPDATE_QUEUE,
            restore_on_failure=lambda: daily_tag_spend_update_queue.add_update(daily_tag_spend_update_transactions),
        )

    @with_service_target(SPEND_QUEUE_TARGET)
    async def _lpop_daily_spend_transactions(
        self,
        redis_key: str,
    ) -> list[dict[str, BaseDailySpendTransaction]] | None:
        """
        Drains a daily spend buffer key and parses each popped item as JSON.
        """
        if self.redis_cache is None:
            return None
        list_of_transactions: list[str] | None
        if self.durable_streams_active():
            stream_entries: Final = await self._drain_stream_key(redis_key, MAX_REDIS_BUFFER_DEQUEUE_COUNT)
            self._record_pending_stream_entries({redis_key: stream_entries})
            list_of_transactions = [entry.payload for entry in stream_entries] or None
        else:
            list_of_transactions = await self.redis_cache.async_lpop(
                key=redis_key,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
        if list_of_transactions is None:
            return None
        return [json.loads(transaction) for transaction in list_of_transactions]

    async def get_all_daily_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyUserSpendTransaction] | None:
        """
        Gets all the daily spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyUserSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def get_all_daily_team_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyTeamSpendTransaction] | None:
        """
        Gets all the daily team spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyTeamSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def get_all_daily_org_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyOrganizationSpendTransaction] | None:
        """
        Gets all the daily organization spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyOrganizationSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def get_all_daily_end_user_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyEndUserSpendTransaction] | None:
        """
        Gets all the daily end-user spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyEndUserSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def get_all_daily_agent_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyAgentSpendTransaction] | None:
        """
        Gets all the daily agent spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyAgentSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def get_all_daily_tag_spend_update_transactions_from_redis_buffer(
        self,
    ) -> dict[str, DailyTagSpendTransaction] | None:
        """
        Gets all the daily tag spend update transactions from Redis
        """
        if self.redis_cache is None:
            return None
        list_of_daily_spend_update_transactions: Final = await self._lpop_daily_spend_transactions(
            REDIS_DAILY_TAG_SPEND_UPDATE_BUFFER_KEY
        )
        if list_of_daily_spend_update_transactions is None:
            return None
        return cast(
            dict[str, DailyTagSpendTransaction],
            DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(
                list_of_daily_spend_update_transactions
            ),
        )

    async def store_in_memory_model_performance_rollup_updates_in_redis(
        self,
        model_performance_rollup_update_queue: ModelPerformanceRollupUpdateQueue,
    ) -> None:
        """
        Flush in-memory model performance rollup updates and append them to Redis.
        """
        rollup_transactions = await model_performance_rollup_update_queue.flush_and_get_aggregated_rollup_transactions()
        await self._store_transactions_in_redis(
            transactions=rollup_transactions,
            redis_key=REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
            service_type=ServiceTypes.REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_QUEUE,
            restore_on_failure=lambda: model_performance_rollup_update_queue.add_update(rollup_transactions),
        )

    async def get_all_model_performance_rollup_transactions_from_redis_buffer(
        self,
    ) -> dict[str, ModelPerformanceRollupTransaction] | None:
        """
        Gets all the model performance rollup transactions from Redis.
        """
        if self.redis_cache is None:
            return None
        list_of_transactions: Sequence[str] | None
        if self.durable_streams_active():
            stream_entries: Final = await self._drain_stream_key(
                REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY, MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            self._record_pending_stream_entries({REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY: stream_entries})
            list_of_transactions = tuple(entry.payload for entry in stream_entries) or None
        else:
            list_of_transactions = await self.redis_cache.async_lpop(
                key=REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
        if list_of_transactions is None:
            return None
        list_of_rollup_transactions = [json.loads(transaction) for transaction in list_of_transactions]
        return ModelPerformanceRollupUpdateQueue.get_aggregated_rollup_transactions(list_of_rollup_transactions)

    @staticmethod
    def _parse_list_of_transactions(
        list_of_transactions: str | Sequence[str],
    ) -> list[DBSpendUpdateTransactions]:
        """
        Parses the list of transactions from Redis
        """
        if isinstance(list_of_transactions, str):
            return [json.loads(list_of_transactions)]
        else:
            return [json.loads(transaction) for transaction in list_of_transactions]

    @staticmethod
    def _combine_list_of_transactions(
        list_of_transactions: list[DBSpendUpdateTransactions],
    ) -> DBSpendUpdateTransactions:
        """
        Combines the list of transactions into a single DBSpendUpdateTransactions object
        """
        return DBSpendUpdateTransactions(
            user_list_transactions=_merged_entity_transactions(list_of_transactions, "user_list_transactions"),
            end_user_list_transactions=_merged_entity_transactions(list_of_transactions, "end_user_list_transactions"),
            key_list_transactions=_merged_entity_transactions(list_of_transactions, "key_list_transactions"),
            team_list_transactions=_merged_entity_transactions(list_of_transactions, "team_list_transactions"),
            team_member_list_transactions=_merged_entity_transactions(
                list_of_transactions, "team_member_list_transactions"
            ),
            org_list_transactions=_merged_entity_transactions(list_of_transactions, "org_list_transactions"),
            org_member_list_transactions=_merged_entity_transactions(
                list_of_transactions, "org_member_list_transactions"
            ),
            project_list_transactions=_merged_entity_transactions(list_of_transactions, "project_list_transactions"),
            tag_list_transactions=_merged_entity_transactions(list_of_transactions, "tag_list_transactions"),
            agent_list_transactions=_merged_entity_transactions(list_of_transactions, "agent_list_transactions"),
            model_access_group_list_transactions=_merged_entity_transactions(
                list_of_transactions, "model_access_group_list_transactions"
            ),
        )

    async def _emit_new_item_added_to_redis_buffer_event(
        self,
        service: ServiceTypes,
        queue_size: int,
    ):
        asyncio.create_task(
            service_logger_obj.async_service_success_hook(
                service=service,
                duration=0,
                call_type="_emit_new_item_added_to_queue_event",
                event_metadata={
                    "gauge_labels": service,
                    "gauge_value": queue_size,
                },
            )
        )
