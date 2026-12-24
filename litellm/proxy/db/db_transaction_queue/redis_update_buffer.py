"""
Handles buffering database `UPDATE` transactions in Redis before committing them to the database

This is to prevent deadlocks and improve reliability
"""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import reduce
from itertools import chain
from types import MappingProxyType
from typing import (
    TYPE_CHECKING,
    Any,
    Final,
    Literal,
    TypeAlias,
    TypeVar,
    cast,
)

from pydantic import TypeAdapter, ValidationError
from redis.exceptions import RedisError

from litellm._internal_context import with_service_target
from litellm._logging import verbose_proxy_logger
from litellm._uuid import uuid
from litellm.caching.redis_cache import (
    RedisCache,
    RedisPipelineCommandOutcome,
    RedisStreamClaimRequest,
    RedisStreamErrorKind,
    RedisStreamReadRequest,
    RedisStreamReadResult,
    classify_redis_stream_error,
)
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
from litellm.proxy.db.spend_update_ledger import spend_update_batch_id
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
    "async_xreadgroup_pipeline",
    "async_xack",
    "async_xautoclaim_pipeline",
    "async_xclaim",
    "async_xpending_ids",
    "async_get_stream_drain_metadata",
    "async_replace_stream_entries",
    "async_replace_stream_entries_across_streams",
    "async_mark_stream_entries_committed",
    "async_clear_stream_committed_entries",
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


def _parse_json_object_payloads(redis_key: str, payloads: Sequence[str]) -> list[dict[str, object]]:
    parsed: list[dict[str, object]] = []  # mutable-ok: skips malformed payloads while preserving order
    for payload in payloads:
        try:
            decoded: Final = json.loads(payload)
        except (json.JSONDecodeError, TypeError) as e:
            verbose_proxy_logger.error(
                "Spend tracking - discarding malformed legacy payload drained from key %s: %s",
                redis_key,
                str(e),
            )
            continue
        if not isinstance(decoded, dict):
            verbose_proxy_logger.error(
                "Spend tracking - discarding malformed legacy payload drained from key %s: expected a JSON object",
                redis_key,
            )
            continue
        parsed.append(decoded)
    return parsed


def _accumulated_spend(totals: Mapping[str, float], entities: Mapping[str, float]) -> dict[str, float]:
    return {**totals, **{entity_id: totals.get(entity_id, 0) + amount for entity_id, amount in entities.items()}}


def _entity_transactions(transaction: DBSpendUpdateTransactions, field: _SpendTransactionField) -> dict[str, float]:
    entities: Final = transaction.get(field)
    if entities is None:
        return {}
    if not isinstance(entities, dict):
        raise ValueError(f"{field} must be a JSON object or null")
    typed_entities: Final = cast(dict[str, float], entities)
    if not all(_is_json_number(amount) for amount in typed_entities.values()):
        raise ValueError(f"{field} values must be numbers")
    return typed_entities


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

_STREAM_KEY_SUFFIX: Final = ":stream"
_STREAM_COMMITTED_MARKER_TTL_SECONDS: Final = 3600
_FALLBACK_RECLAIM_SCAN_FLOOR: Final = 1000
_RESTORED_BATCH_ENVELOPE_KEY: Final = "__litellm_spend_batch"
_RESTORED_BATCH_ENVELOPE_VERSION: Final = 1
_RESTORED_BATCH_ID_FIELD: Final = "ledger_batch_id"
_RESTORED_PAYLOAD_FIELD: Final = "payload"


@dataclass(frozen=True, slots=True)
class _PendingStreamEntry:
    stream_key: str
    entry: RedisStreamEntry


def _stream_key(redis_key: str) -> str:
    return f"{redis_key}{_STREAM_KEY_SUFFIX}"


def _wrap_restored_payload(payload: str, ledger_batch_id: str | None) -> str:
    if ledger_batch_id is None:
        return payload
    return json.dumps(
        {
            _RESTORED_BATCH_ENVELOPE_KEY: _RESTORED_BATCH_ENVELOPE_VERSION,
            _RESTORED_BATCH_ID_FIELD: ledger_batch_id,
            _RESTORED_PAYLOAD_FIELD: payload,
        }
    )


def _unwrap_restored_payload(raw_payload: str) -> tuple[str, str | None]:
    try:
        decoded: Final = json.loads(raw_payload)
    except (json.JSONDecodeError, TypeError):
        return raw_payload, None
    if not isinstance(decoded, dict) or decoded.get(_RESTORED_BATCH_ENVELOPE_KEY) != _RESTORED_BATCH_ENVELOPE_VERSION:
        return raw_payload, None
    payload: Final = decoded.get(_RESTORED_PAYLOAD_FIELD)
    batch_id: Final = decoded.get(_RESTORED_BATCH_ID_FIELD)
    if not isinstance(payload, str) or not isinstance(batch_id, str):
        return raw_payload, None
    return payload, batch_id


_DAILY_SPEND_BUFFER_KEYS: Final = frozenset(
    {
        REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
        REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
        REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
        REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
        REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
        REDIS_DAILY_TAG_SPEND_UPDATE_BUFFER_KEY,
    }
)
_DAILY_REQUIRED_NUMERIC_FIELDS: Final = (
    "spend",
    "prompt_tokens",
    "completion_tokens",
    "api_requests",
    "successful_requests",
    "failed_requests",
)
_DAILY_OPTIONAL_NUMERIC_FIELDS: Final = (
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "compression_saved_tokens",
    "compression_savings_spend",
    "prompt_caching_savings_spend",
    "gateway_injected_caching_savings_spend",
    "autorouter_savings_spend",
    "total_response_time_ms",
    "timed_requests",
)
_WINDOW_REQUIRED_TEXT_FIELDS: Final = ("entity_type", "entity_id", "window_duration", "window_start")
_ROLLUP_REQUIRED_NUMERIC_FIELDS: Final = (
    "request_count",
    "completion_tokens",
    "throughput_tokens_sum",
    "ttft_seconds_sum",
    "ttft_seconds_sum_sq",
    "starts",
    "ends",
)
_ROLLUP_OPTIONAL_NUMERIC_FIELDS: Final = ("ttft_seconds_min", "ttft_seconds_max")


def _is_json_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_json_iso_timestamp(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        _ = datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


_JSON_VALUE: Final = TypeAdapter(object)


def _decode_json(payload: str) -> object | None:
    try:
        return _JSON_VALUE.validate_json(payload)
    except ValidationError:
        return None


def _json_object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return cast(dict[str, object], value)


def _json_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return cast(list[object], value)


def _is_valid_db_spend_update_category_value(value: object) -> bool:
    if value is None:
        return True
    entities: Final = _json_object(value)
    if entities is None:
        return False
    return all(_is_json_number(amount) for amount in entities.values())


def _is_valid_db_spend_update_payload(payload: str) -> bool:
    transactions: Final = _json_object(_decode_json(payload))
    if transactions is None:
        return False
    return all(_is_valid_db_spend_update_category_value(transactions.get(field)) for field in _SPEND_TRANSACTION_FIELDS)


def _is_valid_daily_spend_transaction(value: object) -> bool:
    transaction: Final = _json_object(value)
    if transaction is None:
        return False
    if not all(
        field in transaction and _is_json_number(transaction[field]) for field in _DAILY_REQUIRED_NUMERIC_FIELDS
    ):
        return False
    return all(
        field not in transaction or transaction[field] is None or _is_json_number(transaction[field])
        for field in _DAILY_OPTIONAL_NUMERIC_FIELDS
    )


def _is_valid_daily_spend_payload(payload: str) -> bool:
    transactions: Final = _json_object(_decode_json(payload))
    if transactions is None:
        return False
    return all(_is_valid_daily_spend_transaction(value) for value in transactions.values())


def _is_valid_window_spend_transaction(value: object) -> bool:
    transaction: Final = _json_object(value)
    if transaction is None:
        return False
    if not all(isinstance(transaction.get(field), str) for field in _WINDOW_REQUIRED_TEXT_FIELDS):
        return False
    if not _is_json_number(transaction.get("spend")):
        return False
    if not _is_json_iso_timestamp(transaction.get("window_start")):
        return False
    started_at: Final = transaction.get("started_at")
    return started_at is None or _is_json_iso_timestamp(started_at)


def _is_valid_window_spend_payload(payload: str) -> bool:
    transactions: Final = _json_list(_decode_json(payload))
    if transactions is None:
        return False
    return all(_is_valid_window_spend_transaction(value) for value in transactions)


def _is_valid_rollup_transaction(value: object) -> bool:
    transaction: Final = _json_object(value)
    if transaction is None:
        return False
    if not _is_json_iso_timestamp(transaction.get("bucket_start")) or not isinstance(
        transaction.get("model_group"), str
    ):
        return False
    if not all(
        field in transaction and _is_json_number(transaction[field]) for field in _ROLLUP_REQUIRED_NUMERIC_FIELDS
    ):
        return False
    if not all(
        field in transaction and (transaction[field] is None or _is_json_number(transaction[field]))
        for field in _ROLLUP_OPTIONAL_NUMERIC_FIELDS
    ):
        return False
    edges: Final = _json_list(transaction.get("ttft_histogram_edges"))
    counts: Final = _json_list(transaction.get("ttft_histogram_counts"))
    return (
        edges is not None
        and all(_is_json_number(edge) for edge in edges)
        and counts is not None
        and all(_is_json_number(count) for count in counts)
    )


def _is_valid_rollup_payload(payload: str) -> bool:
    transactions: Final = _json_object(_decode_json(payload))
    if transactions is None:
        return False
    return all(_is_valid_rollup_transaction(value) for value in transactions.values())


def _stream_payload_is_valid(redis_key: str, payload: str) -> bool:
    inner_payload, _ = _unwrap_restored_payload(payload)
    if redis_key == REDIS_UPDATE_BUFFER_KEY:
        return _is_valid_db_spend_update_payload(inner_payload)
    if redis_key in _DAILY_SPEND_BUFFER_KEYS:
        return _is_valid_daily_spend_payload(inner_payload)
    if redis_key == REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY:
        return _is_valid_window_spend_payload(inner_payload)
    if redis_key == REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY:
        return _is_valid_rollup_payload(inner_payload)
    return True


def _legacy_list_payloads(popped: object) -> tuple[str, ...]:
    if popped is None:
        return ()
    if isinstance(popped, bytes):
        return (popped.decode("utf-8"),)
    if isinstance(popped, str):
        return (popped,)
    if isinstance(popped, (list, tuple)):
        entries: Final = cast(Sequence[object], popped)  # cast-ok: RedisCache.async_lpop returns untyped payloads
        return tuple(entry.decode("utf-8") if isinstance(entry, bytes) else str(entry) for entry in entries)
    return (str(popped),)


def _merge_stream_entries(
    existing: tuple[RedisStreamEntry, ...],
    incoming: tuple[RedisStreamEntry, ...],
) -> tuple[RedisStreamEntry, ...]:
    by_id: Final = MappingProxyType({entry.entry_id: entry for entry in (*existing, *incoming)})
    return tuple(by_id.values())


def _merge_unique_ids(
    existing: tuple[str, ...],
    incoming: tuple[str, ...],
) -> tuple[str, ...]:
    return tuple(dict.fromkeys((*existing, *incoming)))


def _component_group_indices(raw_payloads: Sequence[str]) -> tuple[tuple[str | None, tuple[int, ...]], ...]:
    restored_groups: dict[str, list[int]] = {}  # mutable-ok: preserves first-seen restored batch order
    fresh_indices: list[int] = []  # mutable-ok: accumulates payloads without a restored envelope
    for index, raw_payload in enumerate(raw_payloads):
        _, batch_id = _unwrap_restored_payload(raw_payload)
        if batch_id is None:
            fresh_indices.append(index)
            continue
        restored_groups.setdefault(batch_id, []).append(index)
    ordered_groups: tuple[tuple[str | None, tuple[int, ...]], ...] = tuple(
        (batch_id, tuple(indices)) for batch_id, indices in restored_groups.items()
    )
    if not fresh_indices:
        return ordered_groups
    return (*ordered_groups, (None, tuple(fresh_indices)))


def _select_component_batch_indices(raw_payloads: Sequence[str]) -> tuple[int, ...]:
    groups: Final = _component_group_indices(raw_payloads)
    return groups[0][1] if groups else ()


def _merge_restored_main_payloads(payloads: Sequence[str]) -> str | None:
    merged: dict[str, dict[str, float]] = {}  # mutable-ok: builds union of same-batch restored rows
    for payload in payloads:
        decoded: Final = _json_object(_decode_json(payload))
        if decoded is None:
            return None
        for field in _SPEND_TRANSACTION_FIELDS:
            entities: Final = _json_object(decoded.get(field))
            if entities is None:
                continue
            target: Final = merged.setdefault(field, {})
            for entity_id, amount in entities.items():
                if not _is_json_number(amount):
                    return None
                numeric_amount: Final = float(amount)
                existing: Final = target.get(entity_id)
                if existing is None:
                    target[entity_id] = numeric_amount
                elif existing != numeric_amount:
                    verbose_proxy_logger.warning(
                        "Spend tracking - same-batch restored spend payloads disagreed on %s[%s] (%s vs %s); "
                        "keeping the first value.",
                        field,
                        entity_id,
                        existing,
                        numeric_amount,
                    )
    return safe_dumps({field: values for field, values in merged.items() if values})


def _dedupe_same_batch_restored_main_payloads(
    payloads: Sequence[str],
    batch_ids: Sequence[str | None],
) -> tuple[str, ...]:
    grouped: dict[str, list[str]] = {}  # mutable-ok: groups duplicate restored copies by batch id
    for payload, batch_id in zip(payloads, batch_ids):
        if batch_id is not None:
            grouped.setdefault(batch_id, []).append(payload)
    if not any(len(group) > 1 for group in grouped.values()):
        return tuple(payloads)
    merged_by_batch: dict[str, str] = {}  # mutable-ok: caches the merged copy per batch id
    for batch_id, group in grouped.items():
        merged_payload: Final = _merge_restored_main_payloads(group) if len(group) > 1 else None
        merged_by_batch[batch_id] = group[0] if merged_payload is None else merged_payload
    emitted: set[str] = set()  # mutable-ok: emits the merged copy at first occurrence only
    deduped: list[str] = []  # mutable-ok: preserves component order while dropping duplicates
    for payload, batch_id in zip(payloads, batch_ids):
        if batch_id is None:
            deduped.append(payload)
        elif batch_id not in emitted:
            emitted.add(batch_id)
            deduped.append(merged_by_batch[batch_id])
    return tuple(deduped)


def _pipeline_outcomes(
    results: object,
    expected_count: int,
    context: str,
) -> tuple[RedisPipelineCommandOutcome[object], ...]:
    if not isinstance(results, Sequence) or isinstance(results, (str, bytes)):
        raise ValueError(f"{context} returned {type(results).__name__}, expected {expected_count} outcomes")
    items: Final = tuple(cast(Sequence[object], results))
    if len(items) != expected_count:
        raise ValueError(f"{context} returned {len(items)} outcomes for {expected_count} commands")
    if all(isinstance(item, RedisPipelineCommandOutcome) for item in items):
        return tuple(cast(RedisPipelineCommandOutcome[object], item) for item in items)
    return tuple(
        RedisPipelineCommandOutcome(error=item)
        if isinstance(item, BaseException)
        else RedisPipelineCommandOutcome(value=item)
        for item in items
    )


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
        self._pending_stream_entries: dict[str, tuple[_PendingStreamEntry, ...]] = {}
        self._committed_stream_entry_ids: Mapping[str, frozenset[str]] = MappingProxyType({})
        self._ensured_stream_groups: frozenset[str] = frozenset()
        self._drained_batch_ids: Mapping[str, str] = MappingProxyType({})
        self._stream_claim_cursors: Mapping[str, str] = MappingProxyType({})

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

    def pending_stream_entry_ids(self, redis_key: str) -> tuple[str, ...]:
        return tuple(pending.entry.entry_id for pending in self._pending_stream_entries.get(redis_key, ()))

    def ledger_batch_id_for_key(self, redis_key: str) -> str | None:
        return self._drained_batch_ids.get(redis_key)

    def _record_drained_batch_id(self, redis_key: str, batch_id: str | None) -> None:
        updated: Final = dict(self._drained_batch_ids)
        if batch_id is None:
            updated.pop(redis_key, None)
        else:
            updated[redis_key] = batch_id
        self._drained_batch_ids = MappingProxyType(updated)

    def _claim_cursor_for(self, stream_key: str) -> str:
        return self._stream_claim_cursors.get(stream_key, "0-0")

    def _record_claim_cursor(self, stream_key: str, next_cursor: str | None) -> None:
        if next_cursor is None:
            return
        updated: Final = dict(self._stream_claim_cursors)
        if next_cursor == "0-0":
            updated.pop(stream_key, None)
        else:
            updated[stream_key] = next_cursor
        self._stream_claim_cursors = MappingProxyType(updated)

    async def _ensure_stream_consumer_groups(self, stream_keys: Sequence[str], group: str) -> None:
        cache: Final = self.redis_cache
        if cache is None:
            return
        missing: Final = tuple(key for key in stream_keys if key not in self._ensured_stream_groups)
        for stream_key in missing:
            try:
                _ = await cache.async_ensure_stream_consumer_group(stream_key, group)
            except Exception as e:  # noqa: BLE001  # isolate a bad key so the other spend categories still drain
                verbose_proxy_logger.error(
                    "Spend tracking - failed to ensure consumer group for stream %s; skipping it on this drain. Error: %s",
                    stream_key,
                    str(e),
                )
                continue
            self._ensured_stream_groups = self._ensured_stream_groups | frozenset({stream_key})

    def _record_pending_stream_entries(
        self,
        entries_by_key: Mapping[str, tuple[_PendingStreamEntry, ...]],
    ) -> None:
        updated: Final = dict(self._pending_stream_entries)
        for redis_key, entries in entries_by_key.items():
            if entries:
                updated[redis_key] = entries
            else:
                updated.pop(redis_key, None)
        self._pending_stream_entries = updated

    def _drop_pending_stream_entry_ids(self, redis_key: str, stream_key: str, entry_ids: frozenset[str]) -> None:
        if not entry_ids:
            return
        remaining: Final = tuple(
            pending
            for pending in self._pending_stream_entries.get(redis_key, ())
            if not (pending.stream_key == stream_key and pending.entry.entry_id in entry_ids)
        )
        self._record_pending_stream_entries({redis_key: remaining})

    def _record_drained_stream_entries(
        self,
        redis_key: str,
        stream_key: str,
        entries: tuple[RedisStreamEntry, ...],
    ) -> None:
        drained_keys: Final = frozenset((stream_key, entry.entry_id) for entry in entries)
        retained: Final = tuple(
            pending
            for pending in self._pending_stream_entries.get(redis_key, ())
            if (pending.stream_key, pending.entry.entry_id) not in drained_keys
        )
        new_pending: Final = tuple(_PendingStreamEntry(stream_key=stream_key, entry=entry) for entry in entries)
        self._record_pending_stream_entries({redis_key: retained + new_pending})

    def _record_committed_stream_entries(
        self,
        stream_key: str,
        entry_ids: frozenset[str],
    ) -> None:
        if not entry_ids:
            return
        existing: Final = self._committed_stream_entry_ids.get(stream_key, frozenset())
        updated: Final = MappingProxyType({**self._committed_stream_entry_ids, stream_key: existing | entry_ids})
        self._committed_stream_entry_ids = updated

    def _clear_committed_stream_entries(
        self,
        stream_key: str,
        entry_ids: frozenset[str],
    ) -> None:
        existing: Final = self._committed_stream_entry_ids.get(stream_key)
        if not existing:
            return
        remaining: Final = existing - entry_ids
        if remaining:
            self._committed_stream_entry_ids = MappingProxyType(
                {**self._committed_stream_entry_ids, stream_key: remaining}
            )
        else:
            self._committed_stream_entry_ids = MappingProxyType(
                {key: value for key, value in self._committed_stream_entry_ids.items() if key != stream_key}
            )

    async def _ack_stream_entries_on_stream(
        self,
        redis_key: str,
        stream_key: str,
        entries: Sequence[RedisStreamEntry],
    ) -> None:
        if self.redis_cache is None:
            return
        entry_ids: Final = tuple(entry.entry_id for entry in entries)
        await self.redis_cache.async_mark_stream_entries_committed(
            stream_key,
            entry_ids,
            _STREAM_COMMITTED_MARKER_TTL_SECONDS,
        )
        _ = await self.redis_cache.async_xack(
            stream_key,
            REDIS_SPEND_UPDATE_STREAM_GROUP,
            entry_ids,
        )
        try:
            await self.redis_cache.async_clear_stream_committed_entries(stream_key, entry_ids)
        except Exception as e:  # noqa: BLE001  # stale markers expire harmlessly after a successful XACK
            verbose_proxy_logger.warning(
                "Spend tracking - could not clear committed marker after XACK (redis_key=%s, stream=%s). Error: %s",
                redis_key,
                stream_key,
                str(e),
            )
        acked_ids: Final = frozenset(entry_ids)
        self._clear_committed_stream_entries(stream_key, acked_ids)
        self._drop_pending_stream_entry_ids(redis_key, stream_key, acked_ids)

    async def _retry_committed_stream_acks(self, stream_key: str) -> None:
        committed_ids: Final = self._committed_stream_entry_ids.get(stream_key, frozenset())
        if not committed_ids:
            return
        for redis_key, pending_entries in tuple(self._pending_stream_entries.items()):
            committed_pending: Final = tuple(
                pending.entry
                for pending in pending_entries
                if pending.stream_key == stream_key and pending.entry.entry_id in committed_ids
            )
            if not committed_pending:
                continue
            try:
                await self._ack_stream_entries_on_stream(redis_key, stream_key, committed_pending)
            except Exception as e:  # noqa: BLE001  # retry opportunistically; keep filtering committed entries
                verbose_proxy_logger.error(
                    "Spend tracking - retry of XACK for committed stream entries failed (redis_key=%s, stream=%s). "
                    "Committed entries stay filtered until acknowledged. Error: %s",
                    redis_key,
                    stream_key,
                    str(e),
                )

    async def _quarantine_malformed_stream_entries(
        self,
        redis_key: str,
        stream_key: str,
        malformed_entry_ids: Sequence[str],
    ) -> None:
        if self.redis_cache is None or len(malformed_entry_ids) == 0:
            return
        verbose_proxy_logger.error(
            "Spend tracking - quarantining %d malformed stream entries (redis_key=%s, stream=%s): %s",
            len(malformed_entry_ids),
            redis_key,
            stream_key,
            tuple(malformed_entry_ids),
        )
        try:
            _ = await self.redis_cache.async_xack(
                stream_key,
                REDIS_SPEND_UPDATE_STREAM_GROUP,
                malformed_entry_ids,
            )
        except Exception as e:  # noqa: BLE001  # malformed entries stay pending and are retried next drain
            verbose_proxy_logger.error(
                "Spend tracking - failed to quarantine malformed stream entries (redis_key=%s, stream=%s). Error: %s",
                redis_key,
                stream_key,
                str(e),
            )
            return
        quarantined: Final = frozenset(malformed_entry_ids)
        self._clear_committed_stream_entries(stream_key, quarantined)
        self._drop_pending_stream_entry_ids(redis_key, stream_key, quarantined)

    async def _ack_deleted_stream_entries(
        self,
        redis_key: str,
        stream_key: str,
        deleted_entry_ids: Sequence[str],
    ) -> None:
        if self.redis_cache is None or len(deleted_entry_ids) == 0:
            return
        try:
            _ = await self.redis_cache.async_xack(
                stream_key,
                REDIS_SPEND_UPDATE_STREAM_GROUP,
                deleted_entry_ids,
            )
        except Exception as e:  # noqa: BLE001  # deleted ids stay in the PEL and are retried on the next drain
            verbose_proxy_logger.error(
                "Spend tracking - failed to acknowledge deleted stream entries (redis_key=%s, stream=%s). Error: %s",
                redis_key,
                stream_key,
                str(e),
            )
            return
        self._drop_pending_stream_entry_ids(redis_key, stream_key, frozenset(deleted_entry_ids))

    async def _fallback_reclaim_stream_entries(
        self,
        request: RedisStreamClaimRequest,
    ) -> RedisStreamReadResult:
        if self.redis_cache is None:
            return RedisStreamReadResult()
        scan_count: Final = max(request.count, _FALLBACK_RECLAIM_SCAN_FLOOR)
        committed_ids: Final = self._committed_stream_entry_ids.get(request.key, frozenset())
        selected_ids: list[str] = []  # mutable-ok: accumulates uncommitted ids across pending pages
        start_id: str = "-" if request.start_id in ("0-0", "") else f"({request.start_id}"
        while len(selected_ids) < request.count:
            page_ids: Final = await self.redis_cache.async_xpending_ids(
                request.key,
                request.group,
                scan_count,
                start_id=start_id,
            )
            if len(page_ids) == 0:
                break
            for entry_id in page_ids:
                if entry_id in committed_ids:
                    continue
                selected_ids.append(entry_id)
                if len(selected_ids) >= request.count:
                    break
            if len(page_ids) < scan_count:
                break
            start_id = f"({page_ids[-1]}"
        if len(selected_ids) == 0:
            return RedisStreamReadResult()
        return await self.redis_cache.async_xclaim(
            request.key,
            request.group,
            request.consumer,
            request.min_idle_ms,
            tuple(selected_ids),
        )

    async def _drain_legacy_keys(
        self,
        redis_keys: Sequence[str],
        limit: int,
    ) -> tuple[Mapping[str, tuple[str, ...]], frozenset[str]]:
        cache: Final = self.redis_cache
        if cache is None or len(redis_keys) == 0:
            return MappingProxyType({}), frozenset()
        group: Final = REDIS_SPEND_UPDATE_STREAM_GROUP
        try:
            metadata_results: Sequence[object] = await cache.async_get_stream_drain_metadata(redis_keys, group)
        except Exception as e:  # noqa: BLE001  # fall back to per-key lpop classification
            verbose_proxy_logger.warning(
                "Spend tracking - could not classify legacy keys %s; checking each with LPOP. Error: %s",
                tuple(redis_keys),
                str(e),
            )
            metadata_results = ()
        if len(metadata_results) != len(redis_keys):
            metadata_results = ()

        stream_keys: list[str] = []  # mutable-ok: accumulates keys shown to be stream-typed
        list_keys: list[str] = []  # mutable-ok: accumulates keys confirmed as lists
        drained_lists: dict[str, tuple[str, ...]] = {}  # mutable-ok: pre-drained ambiguous list keys
        for index, redis_key in enumerate(redis_keys):
            outcome: object = metadata_results[index] if metadata_results else None
            if not isinstance(outcome, BaseException) and outcome is not None:
                stream_keys.append(redis_key)
                continue
            if isinstance(outcome, BaseException) and (
                classify_redis_stream_error(outcome) is not RedisStreamErrorKind.WRONG_TYPE
            ):
                try:
                    popped = await cache.async_lpop(  # pyright: ignore[reportUnknownMemberType]  # RedisCache.async_lpop kwargs untyped
                        key=redis_key, count=limit
                    )
                except Exception as lpop_error:  # noqa: BLE001  # wrongtype means stream; other errors skip the key
                    if classify_redis_stream_error(lpop_error) is RedisStreamErrorKind.WRONG_TYPE:
                        stream_keys.append(redis_key)
                    else:
                        verbose_proxy_logger.error(
                            "Spend tracking - legacy key %s is neither a readable list nor a stream; skipping it. Error: %s",
                            redis_key,
                            str(lpop_error),
                        )
                    continue
                drained_lists[redis_key] = _legacy_list_payloads(popped)
                continue
            list_keys.append(redis_key)

        if list_keys:
            try:
                raw_outcomes: Final = await cache.async_lpop_pipeline(
                    lpop_list=[RedisPipelineLpopOperation(key=redis_key, count=limit) for redis_key in list_keys]
                )
                outcomes: Final = _pipeline_outcomes(raw_outcomes, len(list_keys), "legacy LPOP pipeline")
                for redis_key, outcome in zip(list_keys, outcomes):
                    if outcome.error is not None:
                        if classify_redis_stream_error(outcome.error) is RedisStreamErrorKind.WRONG_TYPE:
                            stream_keys.append(redis_key)
                        else:
                            verbose_proxy_logger.error(
                                "Spend tracking - failed to drain legacy list key %s. Error: %s",
                                redis_key,
                                str(outcome.error),
                            )
                        continue
                    drained_lists[redis_key] = _legacy_list_payloads(outcome.value)
            except Exception as e:  # noqa: BLE001  # isolate a bad key rather than aborting every category
                verbose_proxy_logger.error(
                    "Spend tracking - legacy list pipeline failed for keys %s; draining each key individually. Error: %s",
                    tuple(list_keys),
                    str(e),
                )
                for redis_key in list_keys:
                    try:
                        popped = await cache.async_lpop(  # pyright: ignore[reportUnknownMemberType]  # RedisCache.async_lpop kwargs untyped
                            key=redis_key, count=limit
                        )
                    except Exception as key_error:  # noqa: BLE001  # a stream-typed legacy key is drained next tick
                        if classify_redis_stream_error(key_error) is RedisStreamErrorKind.WRONG_TYPE:
                            stream_keys.append(redis_key)
                        else:
                            verbose_proxy_logger.error(
                                "Spend tracking - failed to drain legacy list key %s. Error: %s",
                                redis_key,
                                str(key_error),
                            )
                        continue
                    drained_lists[redis_key] = _legacy_list_payloads(popped)
        return MappingProxyType(drained_lists), frozenset(stream_keys)

    async def _requeue_deferred_legacy_payloads(
        self,
        redis_key: str,
        payloads: Sequence[str],
    ) -> bool:
        cache: Final = self.redis_cache
        if cache is None or len(payloads) == 0:
            return True
        try:
            raw_outcomes: Final = await cache.async_rpush_pipeline(
                rpush_list=[RedisPipelineRpushOperation(key=redis_key, values=list(payloads))]
            )
            outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "deferred legacy requeue")
        except Exception as e:  # noqa: BLE001  # include deferred payloads rather than drop them
            verbose_proxy_logger.error(
                "Spend tracking - could not defer %d legacy payload(s) for key %s; including them in the current "
                "batch instead. Error: %s",
                len(payloads),
                redis_key,
                str(e),
            )
            return False
        if outcomes[0].error is not None:
            verbose_proxy_logger.error(
                "Spend tracking - could not defer %d legacy payload(s) for key %s; including them in the current "
                "batch instead. Error: %s",
                len(payloads),
                redis_key,
                str(outcomes[0].error),
            )
            return False
        return True

    async def _restore_legacy_payloads_after_stream_failure(
        self,
        redis_key: str,
        payloads: Sequence[str],
    ) -> None:
        cache: Final = self.redis_cache
        if cache is None or len(payloads) == 0:
            return
        try:
            raw_outcomes: Final = await cache.async_rpush_pipeline(
                rpush_list=[RedisPipelineRpushOperation(key=redis_key, values=list(payloads))]
            )
            outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "legacy restore after stream failure")
        except Exception as e:  # noqa: BLE001  # the stream error is the failure to report
            verbose_proxy_logger.error(
                "Spend tracking - could not restore %d legacy payload(s) for key %s after the stream drain "
                "failed. Error: %s",
                len(payloads),
                redis_key,
                str(e),
            )
            return
        if outcomes[0].error is not None:
            verbose_proxy_logger.error(
                "Spend tracking - could not restore %d legacy payload(s) for key %s after the stream drain "
                "failed. Error: %s",
                len(payloads),
                redis_key,
                str(outcomes[0].error),
            )

    async def _finalize_drained_payloads(
        self,
        redis_key: str,
        stream_entries: Sequence[RedisStreamEntry],
        raw_legacy_payloads: Sequence[str],
    ) -> tuple[str, ...]:
        stream_results: Final = tuple(
            (entry.entry_id, *_unwrap_restored_payload(entry.payload)) for entry in stream_entries
        )
        legacy_results: Final = tuple(_unwrap_restored_payload(raw) for raw in raw_legacy_payloads)
        if stream_results:
            stream_batch_ids: Final = frozenset(batch_id for _, _, batch_id in stream_results)
            target_batch_id: Final = next(iter(stream_batch_ids)) if len(stream_batch_ids) == 1 else None
            selected_legacy_indices: Final = tuple(
                index for index, (_, batch_id) in enumerate(legacy_results) if batch_id == target_batch_id
            )
        else:
            selected_legacy_indices = _select_component_batch_indices(raw_legacy_payloads)
        selected_legacy_set: Final = frozenset(selected_legacy_indices)
        deferred_legacy_indices: Final = tuple(
            index for index in range(len(legacy_results)) if index not in selected_legacy_set
        )
        deferred_payloads: Final = tuple(raw_legacy_payloads[index] for index in deferred_legacy_indices)
        requeue_failed: Final = len(deferred_payloads) > 0 and not await self._requeue_deferred_legacy_payloads(
            redis_key, deferred_payloads
        )
        deferred_results: Final = (
            tuple(legacy_results[index] for index in deferred_legacy_indices) if requeue_failed else ()
        )
        selected_legacy_results: Final = (
            tuple(legacy_results[index] for index in selected_legacy_indices) + deferred_results
        )
        stream_payloads: Final = tuple(payload for _, payload, _ in stream_results)
        legacy_payloads: Final = tuple(payload for payload, _ in selected_legacy_results)
        explicit_ids: Final = tuple(batch_id for _, _, batch_id in stream_results if batch_id is not None) + tuple(
            batch_id for _, batch_id in selected_legacy_results if batch_id is not None
        )
        component_count: Final = len(stream_results) + len(selected_legacy_results)
        if component_count > 0 and len(explicit_ids) == component_count and len(set(explicit_ids)) == 1:
            batch_id: str | None = explicit_ids[0]
        else:
            batch_id = spend_update_batch_id(
                redis_key,
                stream_entries=tuple((entry_id, payload) for entry_id, payload, _ in stream_results),
                legacy_payloads=legacy_payloads,
                legacy_nonce=uuid.uuid4().hex if not stream_results and legacy_payloads else None,
            )
        self._record_drained_batch_id(redis_key, batch_id)
        combined_payloads: Final = (*stream_payloads, *legacy_payloads)
        if redis_key != REDIS_UPDATE_BUFFER_KEY:
            return combined_payloads
        component_batch_ids: Final = (
            *(entry_batch_id for _, _, entry_batch_id in stream_results),
            *(legacy_batch_id for _, legacy_batch_id in selected_legacy_results),
        )
        return _dedupe_same_batch_restored_main_payloads(combined_payloads, component_batch_ids)

    async def _drain_stream_keys(
        self,
        redis_keys: Sequence[str],
        limit: int,
        legacy_stream_keys: frozenset[str] = frozenset(),
    ) -> Mapping[str, tuple[RedisStreamEntry, ...]]:
        if self.redis_cache is None or len(redis_keys) == 0:
            return MappingProxyType({})
        cache: Final = self.redis_cache
        group: Final = REDIS_SPEND_UPDATE_STREAM_GROUP
        consumer: Final = self._stream_consumer_name
        max_count: Final = max(1, limit)
        sources: Final = (
            *((redis_key, _stream_key(redis_key)) for redis_key in redis_keys),
            *((redis_key, redis_key) for redis_key in redis_keys if redis_key in legacy_stream_keys),
        )
        stream_keys: Final = tuple(stream_key for _redis_key, stream_key in sources)
        source_by_stream: Final = MappingProxyType({stream_key: redis_key for redis_key, stream_key in sources})
        await self._ensure_stream_consumer_groups(stream_keys, group)

        metadata_results: Final = await cache.async_get_stream_drain_metadata(stream_keys, group)
        if len(metadata_results) != len(stream_keys):
            raise ValueError(
                f"stream drain metadata returned {len(metadata_results)} results for {len(stream_keys)} keys"
            )
        pending_counts: Final[dict[str, int]] = {}  # mutable-ok: accumulator for per-stream metadata loop
        failed_streams: Final[set[str]] = set()  # mutable-ok: isolates keys whose metadata or decode failed
        for stream_key, metadata in zip(stream_keys, metadata_results):
            redis_key: Final = source_by_stream[stream_key]
            if isinstance(metadata, BaseException):
                if classify_redis_stream_error(metadata) is RedisStreamErrorKind.MISSING_GROUP:
                    self._ensured_stream_groups = frozenset(
                        key for key in self._ensured_stream_groups if key != stream_key
                    )
                    try:
                        await cache.async_ensure_stream_consumer_group(stream_key, group)
                    except Exception as ensure_error:  # noqa: BLE001  # isolate this key from the other categories
                        verbose_proxy_logger.error(
                            "Spend tracking - failed to ensure group for stream %s; skipping it on this drain. Error: %s",
                            stream_key,
                            str(ensure_error),
                        )
                        failed_streams.add(stream_key)
                    else:
                        self._ensured_stream_groups = self._ensured_stream_groups | frozenset({stream_key})
                    pending_counts[stream_key] = 0
                    continue
                error_kind: Final = classify_redis_stream_error(metadata)
                detail: Final = (
                    "stream key holds the wrong type; it cannot be drained as a stream"
                    if error_kind is RedisStreamErrorKind.WRONG_TYPE
                    else "stream drain metadata failed"
                )
                verbose_proxy_logger.error(
                    "Spend tracking - %s for %s (redis_key=%s); skipping it on this drain. Error: %s",
                    detail,
                    stream_key,
                    redis_key,
                    str(metadata),
                )
                failed_streams.add(stream_key)
                pending_counts[stream_key] = 0
                continue
            if metadata.committed_entry_ids:
                self._record_committed_stream_entries(stream_key, metadata.committed_entry_ids)
            pending_counts[stream_key] = metadata.pending_count
        for stream_key in stream_keys:
            if stream_key not in failed_streams:
                await self._retry_committed_stream_acks(stream_key)

        ordered_by_source: Final[dict[str, dict[str, RedisStreamEntry]]] = {
            stream_key: {} for stream_key in stream_keys
        }  # mutable-ok: dedup accumulator across stream drain pipelines
        deleted_by_source: Final[
            dict[str, tuple[str, ...]]
        ] = {  # mutable-ok: replaces per-source tuple as pipeline results merge
            stream_key: () for stream_key in stream_keys
        }
        malformed_by_source: Final[
            dict[str, tuple[str, ...]]
        ] = {  # mutable-ok: accumulates malformed entry ids to quarantine per source
            stream_key: () for stream_key in stream_keys
        }

        def logical_entries(redis_key: str) -> tuple[RedisStreamEntry, ...]:
            return tuple(
                entry
                for stream_key, entries in ordered_by_source.items()
                if source_by_stream[stream_key] == redis_key
                for entry in entries.values()
            )

        own_requests: Final = tuple(
            RedisStreamReadRequest(
                key=stream_key,
                group=group,
                consumer=consumer,
                start_id="0",
                count=max_count - len(logical_entries(source_by_stream[stream_key])),
            )
            for stream_key in stream_keys
            if stream_key not in failed_streams
            and pending_counts.get(stream_key, 0) > 0
            and max_count - len(logical_entries(source_by_stream[stream_key])) > 0
        )
        if own_requests:
            own_results: Final = await cache.async_xreadgroup_pipeline(own_requests)
            if len(own_results) != len(own_requests):
                raise ValueError(
                    f"XREADGROUP pipeline returned {len(own_results)} results for {len(own_requests)} requests"
                )
            for request, outcome in zip(own_requests, own_results):
                if isinstance(outcome, BaseException):
                    verbose_proxy_logger.error(
                        "Spend tracking - XREADGROUP pending failed for stream %s; skipping it on this drain. Error: %s",
                        request.key,
                        str(outcome),
                    )
                    failed_streams.add(request.key)
                    continue
                for entry in outcome.entries:
                    ordered_by_source[request.key].setdefault(entry.entry_id, entry)
                deleted_by_source[request.key] = _merge_unique_ids(
                    deleted_by_source[request.key], outcome.deleted_entry_ids
                )
                malformed_by_source[request.key] = _merge_unique_ids(
                    malformed_by_source[request.key], outcome.malformed_entry_ids
                )

        claim_requests: Final = tuple(
            RedisStreamClaimRequest(
                key=stream_key,
                group=group,
                consumer=consumer,
                min_idle_ms=REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS,
                count=min(
                    max_count - len(logical_entries(source_by_stream[stream_key])),
                    pending_counts.get(stream_key, 0) - len(ordered_by_source[stream_key]),
                ),
                start_id=self._claim_cursor_for(stream_key),
            )
            for stream_key in stream_keys
            if stream_key not in failed_streams
            and pending_counts.get(stream_key, 0) > len(ordered_by_source[stream_key])
            and max_count - len(logical_entries(source_by_stream[stream_key])) > 0
        )
        if claim_requests:
            claim_results: Final = await cache.async_xautoclaim_pipeline(claim_requests)
            if len(claim_results) != len(claim_requests):
                raise ValueError(
                    f"XAUTOCLAIM pipeline returned {len(claim_results)} results for {len(claim_requests)} requests"
                )
            for request, outcome in zip(claim_requests, claim_results):
                if isinstance(outcome, BaseException):
                    if classify_redis_stream_error(outcome) is RedisStreamErrorKind.UNSUPPORTED_COMMAND:
                        try:
                            result: RedisStreamReadResult = await self._fallback_reclaim_stream_entries(request)
                        except Exception as fallback_error:  # noqa: BLE001  # isolate this key from the rest
                            verbose_proxy_logger.error(
                                "Spend tracking - fallback reclaim failed for stream %s; skipping it on this drain. "
                                "Error: %s",
                                request.key,
                                str(fallback_error),
                            )
                            failed_streams.add(request.key)
                            continue
                    else:
                        verbose_proxy_logger.error(
                            "Spend tracking - XAUTOCLAIM failed for stream %s; skipping it on this drain. Error: %s",
                            request.key,
                            str(outcome),
                        )
                        failed_streams.add(request.key)
                        continue
                else:
                    result = outcome
                    self._record_claim_cursor(request.key, result.next_claim_cursor)
                for entry in result.entries:
                    ordered_by_source[request.key].setdefault(entry.entry_id, entry)
                deleted_by_source[request.key] = _merge_unique_ids(
                    deleted_by_source[request.key], result.deleted_entry_ids
                )
                malformed_by_source[request.key] = _merge_unique_ids(
                    malformed_by_source[request.key], result.malformed_entry_ids
                )

        new_requests: Final = tuple(
            RedisStreamReadRequest(
                key=stream_key,
                group=group,
                consumer=consumer,
                start_id=">",
                count=max_count - len(logical_entries(source_by_stream[stream_key])),
            )
            for stream_key in stream_keys
            if stream_key not in failed_streams and max_count - len(logical_entries(source_by_stream[stream_key])) > 0
        )
        if new_requests:
            new_results: Final = await cache.async_xreadgroup_pipeline(new_requests)
            if len(new_results) != len(new_requests):
                raise ValueError(
                    f"XREADGROUP pipeline returned {len(new_results)} results for {len(new_requests)} requests"
                )
            for request, outcome in zip(new_requests, new_results):
                if isinstance(outcome, BaseException):
                    verbose_proxy_logger.error(
                        "Spend tracking - XREADGROUP new failed for stream %s; skipping it on this drain. Error: %s",
                        request.key,
                        str(outcome),
                    )
                    failed_streams.add(request.key)
                    continue
                for entry in outcome.entries:
                    ordered_by_source[request.key].setdefault(entry.entry_id, entry)
                deleted_by_source[request.key] = _merge_unique_ids(
                    deleted_by_source[request.key], outcome.deleted_entry_ids
                )
                malformed_by_source[request.key] = _merge_unique_ids(
                    malformed_by_source[request.key], outcome.malformed_entry_ids
                )

        entries_by_stream: Final[dict[str, tuple[RedisStreamEntry, ...]]] = {}
        for stream_key in stream_keys:
            if stream_key in failed_streams:
                continue
            redis_key: Final = source_by_stream[stream_key]
            deleted_ids: Final = deleted_by_source.get(stream_key, ())
            if deleted_ids:
                await self._ack_deleted_stream_entries(redis_key, stream_key, deleted_ids)
            malformed_ids: Final = malformed_by_source.get(stream_key, ())
            if malformed_ids:
                await self._quarantine_malformed_stream_entries(redis_key, stream_key, malformed_ids)
            committed_ids: Final = self._committed_stream_entry_ids.get(stream_key, frozenset())
            ordered: Final = ordered_by_source[stream_key]
            committed_in_batch: Final = tuple(entry for entry in ordered.values() if entry.entry_id in committed_ids)
            if committed_in_batch:
                try:
                    await self._ack_stream_entries_on_stream(redis_key, stream_key, committed_in_batch)
                except Exception as e:  # noqa: BLE001  # keep filtering committed entries until XACK succeeds
                    verbose_proxy_logger.error(
                        "Spend tracking - failed to acknowledge previously committed stream entries "
                        "(redis_key=%s, stream=%s). They stay filtered until acknowledged. Error: %s",
                        redis_key,
                        stream_key,
                        str(e),
                    )
            uncommitted_entries: Final = tuple(
                entry for entry in ordered.values() if entry.entry_id not in committed_ids
            )
            invalid_entries: Final = tuple(
                entry for entry in uncommitted_entries if not _stream_payload_is_valid(redis_key, entry.payload)
            )
            if invalid_entries:
                await self._quarantine_malformed_stream_entries(
                    redis_key,
                    stream_key,
                    tuple(entry.entry_id for entry in invalid_entries),
                )
            invalid_ids: Final = frozenset(entry.entry_id for entry in invalid_entries)
            entries_by_stream[stream_key] = tuple(
                entry for entry in uncommitted_entries if entry.entry_id not in invalid_ids
            )

        selected_entries_by_stream: Final[dict[str, list[RedisStreamEntry]]] = {
            stream_key: [] for stream_key in stream_keys
        }  # mutable-ok: fills selected batch entries per stream
        for redis_key in redis_keys:
            candidates: list[tuple[str, RedisStreamEntry]] = []  # mutable-ok: orders entries across key variants
            for stream_key in stream_keys:
                if source_by_stream[stream_key] != redis_key:
                    continue
                for entry in entries_by_stream.get(stream_key, ()):
                    candidates.append((stream_key, entry))
            selected_indices: Final = _select_component_batch_indices(
                tuple(entry.payload for _stream_key, entry in candidates)
            )
            for index in selected_indices:
                stream_key, entry = candidates[index]
                selected_entries_by_stream[stream_key].append(entry)

        drained_by_key: Final[dict[str, list[RedisStreamEntry]]] = {
            redis_key: [] for redis_key in redis_keys
        }  # mutable-ok: accumulator built while draining each key
        for stream_key in stream_keys:
            selected_entries: Final = tuple(selected_entries_by_stream[stream_key])
            if not selected_entries:
                continue
            redis_key: Final = source_by_stream[stream_key]
            self._record_drained_stream_entries(redis_key, stream_key, selected_entries)
            drained_by_key[redis_key].extend(selected_entries)
        return MappingProxyType({key: tuple(entries) for key, entries in drained_by_key.items()})

    async def _drain_stream_key(
        self,
        redis_key: str,
        limit: int,
        legacy_stream_keys: frozenset[str] = frozenset(),
    ) -> tuple[RedisStreamEntry, ...]:
        drained: Final = await self._drain_stream_keys((redis_key,), limit, legacy_stream_keys)
        return drained.get(redis_key, ())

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
        stream_key: Final = _stream_key(redis_key)
        pending: Final = self._pending_stream_entries.get(redis_key, ())
        pending_by_stream: dict[str, list[RedisStreamEntry]] = {}  # mutable-ok: groups pending entries by stream
        for pending_entry in pending:
            pending_by_stream.setdefault(pending_entry.stream_key, []).append(pending_entry.entry)
        try:
            if replace_pending and pending_by_stream:
                ordered_streams: Final = tuple(pending_by_stream)
                first_stream: Final = ordered_streams[0]
                replacements: Final = tuple(
                    (
                        pending_stream,
                        tuple(entry.entry_id for entry in pending_by_stream[pending_stream]),
                    )
                    for pending_stream in ordered_streams
                )
                if len(replacements) == 1:
                    stream, entry_ids = replacements[0]
                    await self.redis_cache.async_replace_stream_entries(
                        key=stream,
                        group=group,
                        entry_ids=entry_ids,
                        payload=payload,
                    )
                else:
                    await self.redis_cache.async_replace_stream_entries_across_streams(
                        payload_key=first_stream,
                        group=group,
                        payload=payload,
                        entry_ids_by_key=replacements,
                    )
                self._record_pending_stream_entries({redis_key: ()})
                for pending_stream, entries in pending_by_stream.items():
                    self._clear_committed_stream_entries(
                        pending_stream,
                        frozenset(entry.entry_id for entry in entries),
                    )
            else:
                raw_outcomes: Final = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[RedisStreamAddOperation(key=stream_key, fields={"payload": payload})],
                    group=group,
                )
                outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "stream restore XADD")
                if outcomes[0].error is not None:
                    raise outcomes[0].error
                if replace_pending:
                    self._record_pending_stream_entries({redis_key: ()})
            verbose_proxy_logger.info(
                "Spend tracking - restored uncommitted transactions to Redis stream (key=%s).",
                redis_key,
            )
        except Exception as e:  # noqa: BLE001  # log and re-raise so callers know the restore failed
            verbose_proxy_logger.error(
                "Spend tracking - failed to restore uncommitted transactions to Redis stream (key=%s). "
                "Pending stream entries remain unacknowledged for retry. Error: %s",
                redis_key,
                str(e),
            )
            raise

    @with_service_target(SPEND_QUEUE_TARGET)
    async def ack_spend_buffer_entries(self, *redis_keys: str) -> None:
        if self.redis_cache is None or not self.durable_streams_active():
            return
        pending_groups: dict[tuple[str, str], list[RedisStreamEntry]] = {}  # mutable-ok: groups by key and stream
        for redis_key in redis_keys:
            for pending_entry in self._pending_stream_entries.get(redis_key, ()):
                pending_groups.setdefault((redis_key, pending_entry.stream_key), []).append(pending_entry.entry)
        if not pending_groups:
            return
        for (_redis_key, stream_key), entries in pending_groups.items():
            self._record_committed_stream_entries(
                stream_key,
                frozenset(entry.entry_id for entry in entries),
            )
        results: Final = await asyncio.gather(
            *(
                self._ack_stream_entries_on_stream(redis_key, stream_key, tuple(entries))
                for (redis_key, stream_key), entries in pending_groups.items()
            ),
            return_exceptions=True,
        )
        for ((redis_key, stream_key), _entries), result in zip(pending_groups.items(), results):
            if isinstance(result, BaseException):
                verbose_proxy_logger.error(
                    "Spend tracking - failed to acknowledge committed stream entries "
                    "(redis_key=%s, stream=%s). They remain pending and committed, and are retried on the next "
                    "drain. Error: %s",
                    redis_key,
                    stream_key,
                    str(result),
                )
        first_error: Final = next(
            (result for result in results if isinstance(result, BaseException)),
            None,
        )
        if first_error is not None:
            raise first_error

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
        current_redis_buffer_size: int | None
        try:
            if self.durable_streams_active():
                raw_outcomes: Final = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[
                        RedisStreamAddOperation(
                            key=_stream_key(redis_key),
                            fields={"payload": list_of_transactions[0]},
                        )
                    ],
                    group=REDIS_SPEND_UPDATE_STREAM_GROUP,
                )
                outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "single spend XADD pipeline")
                if outcomes[0].error is not None:
                    raise outcomes[0].error
                backlog_value: Final = outcomes[0].value
                current_redis_buffer_size = (
                    backlog_value if isinstance(backlog_value, int) and not isinstance(backlog_value, bool) else None
                )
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
        if current_redis_buffer_size is None:
            verbose_proxy_logger.warning(
                "Spend tracking - Redis backlog gauge unknown after push (redis_key=%s); skipping gauge event",
                redis_key,
            )
            return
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

        db_spend_wire_transactions: Final = (
            db_spend_update_transactions
            if self._number_of_transactions_to_store_in_redis(db_spend_update_transactions) > 0
            else None
        )
        queue_configs: Final = (
            (
                db_spend_wire_transactions,
                db_spend_update_transactions,
                REDIS_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_spend_update_transactions,
                daily_spend_update_transactions,
                REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_team_spend_update_transactions,
                daily_team_spend_update_transactions,
                REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_TEAM_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_org_spend_update_transactions,
                daily_org_spend_update_transactions,
                REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_ORG_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_end_user_spend_update_transactions,
                daily_end_user_spend_update_transactions,
                REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_END_USER_SPEND_UPDATE_QUEUE,
            ),
            (
                daily_agent_spend_update_transactions,
                daily_agent_spend_update_transactions,
                REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_DAILY_AGENT_SPEND_UPDATE_QUEUE,
            ),
            (
                tuple(map(to_wire_payload, window_spend_update_transactions)),
                window_spend_update_transactions,
                REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
                ServiceTypes.REDIS_WINDOW_SPEND_UPDATE_QUEUE,
            ),
        )

        rpush_list: Final[list[RedisPipelineRpushOperation]] = []
        active_configs: Final[list[tuple[object, object, str, ServiceTypes]]] = []
        for wire_transactions, restore_transactions, queue_key, service_type in queue_configs:
            if not wire_transactions:
                continue
            rpush_list.append(
                RedisPipelineRpushOperation(
                    key=queue_key,
                    values=[safe_dumps(wire_transactions)],
                )
            )
            active_configs.append((wire_transactions, restore_transactions, queue_key, service_type))

        if len(rpush_list) == 0:
            return

        try:
            if self.durable_streams_active():
                raw_outcomes: Final = await self.redis_cache.async_xadd_pipeline(
                    xadd_list=[
                        RedisStreamAddOperation(
                            key=_stream_key(op["key"]),
                            fields={
                                "payload": cast(  # cast-ok: rpush values are typed object but always a str JSON payload
                                    str, op["values"][0]
                                )
                            },
                        )
                        for op in rpush_list
                    ],
                    group=REDIS_SPEND_UPDATE_STREAM_GROUP,
                )
                outcomes: Final = _pipeline_outcomes(raw_outcomes, len(rpush_list), "spend XADD pipeline")
            else:
                raw_outcomes = await self.redis_cache.async_rpush_pipeline(
                    rpush_list=rpush_list,
                )
                outcomes = _pipeline_outcomes(raw_outcomes, len(rpush_list), "spend RPUSH pipeline")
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

        failed_restores: dict[str, object] = {}  # mutable-ok: collects only categories whose command failed
        for (_wire, restore_transactions, queue_key, service_type), outcome in zip(active_configs, outcomes):
            if outcome.error is not None:
                verbose_proxy_logger.error(
                    "Spend tracking - failed to push aggregated spend updates for Redis key %s. Error: %s",
                    queue_key,
                    str(outcome.error),
                )
                failed_restores[queue_key] = restore_transactions
                continue
            queue_size: Final = outcome.value
            if not isinstance(queue_size, int) or isinstance(queue_size, bool):
                verbose_proxy_logger.warning(
                    "Spend tracking - Redis backlog gauge unknown for key %s; skipping gauge event",
                    queue_key,
                )
                continue
            await self._emit_new_item_added_to_redis_buffer_event(
                queue_size=queue_size,
                service=service_type,
            )

        if failed_restores:
            verbose_proxy_logger.error(
                "Spend tracking - restoring %d failed transaction set(s) to in-memory queues for retry on next tick.",
                len(failed_restores),
            )
            await self._restore_spend_updates_to_in_memory_queues(
                db_spend_update_transactions=cast(
                    DBSpendUpdateTransactions | None,
                    failed_restores.get(REDIS_UPDATE_BUFFER_KEY),
                ),
                daily_spend_update_transactions=cast(
                    dict[str, BaseDailySpendTransaction] | None,
                    failed_restores.get(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY),
                ),
                daily_team_spend_update_transactions=cast(
                    dict[str, BaseDailySpendTransaction] | None,
                    failed_restores.get(REDIS_DAILY_TEAM_SPEND_UPDATE_BUFFER_KEY),
                ),
                daily_org_spend_update_transactions=cast(
                    dict[str, BaseDailySpendTransaction] | None,
                    failed_restores.get(REDIS_DAILY_ORG_SPEND_UPDATE_BUFFER_KEY),
                ),
                daily_end_user_spend_update_transactions=cast(
                    dict[str, BaseDailySpendTransaction] | None,
                    failed_restores.get(REDIS_DAILY_END_USER_SPEND_UPDATE_BUFFER_KEY),
                ),
                daily_agent_spend_update_transactions=cast(
                    dict[str, BaseDailySpendTransaction] | None,
                    failed_restores.get(REDIS_DAILY_AGENT_SPEND_UPDATE_BUFFER_KEY),
                ),
                window_spend_update_transactions=cast(
                    tuple[WindowSpendTransaction, ...] | None,
                    failed_restores.get(REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY),
                ),
                spend_update_queue=spend_update_queue,
                daily_spend_update_queue=daily_spend_update_queue,
                daily_team_spend_update_queue=daily_team_spend_update_queue,
                daily_org_spend_update_queue=daily_org_spend_update_queue,
                daily_end_user_spend_update_queue=daily_end_user_spend_update_queue,
                daily_agent_spend_update_queue=daily_agent_spend_update_queue,
                window_spend_update_queue=window_spend_update_queue,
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
        model_performance_rollup_transactions: Mapping[str, ModelPerformanceRollupTransaction] | None = None,
        window_spend_update_transactions: Sequence[WindowSpendTransaction] | None = None,
        replace_pending: bool = True,
        preserve_batch_identity: bool = True,
    ) -> None:
        """
        Re-push transactions that were popped from Redis but not committed to the DB.

        The leader drains the buffers with a destructive ``lpop`` before committing to
        the database. When a commit fails after its retries are exhausted, the popped
        transactions must be pushed back so a later scheduler tick can retry them;
        otherwise the aggregated spend is lost permanently. The re-pushed payloads use
        the same JSON encoding as the store path, so the next drain parses them normally.
        When ``preserve_batch_identity`` is set, the drained batch's ledger id travels
        with the payload so ledger-covered tables stay idempotent across the requeue.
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
            (model_performance_rollup_transactions, REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY),
            (
                None
                if window_spend_update_transactions is None
                else tuple(map(to_wire_payload, window_spend_update_transactions)),
                REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY,
            ),
        )

        rpush_list: Final = tuple(
            RedisPipelineRpushOperation(
                key=redis_key,
                values=(
                    _wrap_restored_payload(
                        safe_dumps(transactions),
                        self._drained_batch_ids.get(redis_key) if preserve_batch_identity else uuid.uuid4().hex,
                    ),
                ),
            )
            for transactions, redis_key in restore_configs
            if transactions
        )
        if len(rpush_list) == 0:
            return

        if self.durable_streams_active():
            results: Final = await asyncio.gather(
                *(
                    self._restore_stream_transactions(
                        op["key"],
                        cast(str, op["values"][0]),  # cast-ok: rpush values are typed object but always a str
                        replace_pending=replace_pending,
                    )
                    for op in rpush_list
                ),
                return_exceptions=True,
            )
            first_error: Final = next(
                (result for result in results if isinstance(result, BaseException)),
                None,
            )
            if first_error is not None:
                raise first_error
            return

        try:
            raw_outcomes: Final = await self.redis_cache.async_rpush_pipeline(rpush_list=rpush_list)
            outcomes: Final = _pipeline_outcomes(raw_outcomes, len(rpush_list), "restore RPUSH pipeline")
            failed_ops: Final = tuple(op for op, outcome in zip(rpush_list, outcomes) if outcome.error is not None)
            if failed_ops:
                for op, outcome in zip(rpush_list, outcomes):
                    if outcome.error is not None:
                        verbose_proxy_logger.error(
                            "Spend tracking - failed to restore uncommitted transactions to Redis key %s. Error: %s",
                            op["key"],
                            str(outcome.error),
                        )
                retry_outcomes: Final = _pipeline_outcomes(
                    await self.redis_cache.async_rpush_pipeline(rpush_list=list(failed_ops)),
                    len(failed_ops),
                    "restore RPUSH retry pipeline",
                )
                retry_errors: Final = tuple(outcome.error for outcome in retry_outcomes if outcome.error is not None)
                if retry_errors:
                    raise retry_errors[0]
            verbose_proxy_logger.info(
                "Spend tracking - restored %d uncommitted transaction set(s) to Redis for retry on next tick.",
                len(rpush_list),
            )
        except Exception as e:  # noqa: BLE001  # log and re-raise so callers know the restore failed
            verbose_proxy_logger.error(
                "Spend tracking - failed to restore uncommitted transactions to Redis. "
                "Restore failed and the error is propagated to the caller. Error: %s",
                str(e),
            )
            raise

    @with_service_target(SPEND_QUEUE_TARGET)
    async def store_tool_discoveries_in_redis(self, tool_discovery_queue: ToolDiscoveryQueue) -> None:
        """Move this worker's pending tool rows to Redis so only the leader writes LiteLLM_ToolTable."""
        if self.redis_cache is None:
            return
        items: Final = tool_discovery_queue.flush()
        if not items:
            return
        try:
            raw_outcomes: Final = await self.redis_cache.async_rpush_pipeline(
                rpush_list=[
                    RedisPipelineRpushOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, values=[safe_dumps(items)])
                ]
            )
            outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "tool discovery RPUSH pipeline")
            if outcomes[0].error is not None:
                raise outcomes[0].error
        except (RedisError, OSError, asyncio.TimeoutError, ValueError) as e:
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
        raw_outcomes: Final = await self.redis_cache.async_rpush_pipeline(
            rpush_list=[
                RedisPipelineRpushOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, values=[safe_dumps(list(items))])
            ]
        )
        outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "tool discovery restore RPUSH pipeline")
        if outcomes[0].error is not None:
            raise outcomes[0].error

    @with_service_target(SPEND_QUEUE_TARGET)
    async def get_all_tool_discoveries_from_redis_buffer(self) -> tuple[ToolDiscoveryQueueItem, ...]:
        """Drain every worker's tool rows and fold them to one row per tool_name."""
        if self.redis_cache is None:
            return ()
        raw_outcomes: Final = await self.redis_cache.async_lpop_pipeline(
            lpop_list=[
                RedisPipelineLpopOperation(key=REDIS_TOOL_DISCOVERY_BUFFER_KEY, count=MAX_REDIS_BUFFER_DEQUEUE_COUNT)
            ]
        )
        outcomes: Final = _pipeline_outcomes(raw_outcomes, 1, "tool discovery LPOP pipeline")
        if outcomes[0].error is not None:
            raise outcomes[0].error
        entries: Final = outcomes[0].value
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
            legacy_by_key, legacy_stream_keys = await self._drain_legacy_keys(
                (REDIS_UPDATE_BUFFER_KEY,), MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            legacy_payloads: Final = legacy_by_key.get(REDIS_UPDATE_BUFFER_KEY, ())
            try:
                stream_entries: Final = await self._drain_stream_key(
                    REDIS_UPDATE_BUFFER_KEY,
                    MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                    legacy_stream_keys,
                )
                finalized: Final = await self._finalize_drained_payloads(
                    REDIS_UPDATE_BUFFER_KEY,
                    stream_entries,
                    legacy_payloads,
                )
            except Exception:
                await self._restore_legacy_payloads_after_stream_failure(REDIS_UPDATE_BUFFER_KEY, legacy_payloads)
                raise
            list_of_transactions = finalized or None
        else:
            popped: Final = await self.redis_cache.async_lpop(
                key=REDIS_UPDATE_BUFFER_KEY,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
            raw_payloads: Final = _legacy_list_payloads(popped)
            finalized = await self._finalize_drained_payloads(REDIS_UPDATE_BUFFER_KEY, (), raw_payloads)
            list_of_transactions = finalized or None
        if list_of_transactions is None:
            return None

        verbose_proxy_logger.info(
            "Spend tracking - drained %d spend update batches from Redis buffer (key=%s). "
            "They must be committed and acknowledged.",
            len(list_of_transactions) if isinstance(list_of_transactions, (list, tuple)) else 1,
            REDIS_UPDATE_BUFFER_KEY,
        )

        try:
            parsed_transactions: Final = self._parse_list_of_transactions(list_of_transactions)
            if len(parsed_transactions) == 0:
                return None
            return self._combine_list_of_transactions(parsed_transactions)
        except Exception as e:  # noqa: BLE001  # a poison payload skips only the main spend category
            verbose_proxy_logger.error(
                "Spend tracking - could not parse drained payload for key %s; skipping it. Error: %s",
                REDIS_UPDATE_BUFFER_KEY,
                str(e),
            )
            return None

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
            legacy_by_key, legacy_stream_keys = await self._drain_legacy_keys(
                _PIPELINE_SPEND_BUFFER_KEYS, MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            legacy_pending_restore: Final[dict[str, tuple[str, ...]]] = {
                redis_key: legacy_by_key.get(redis_key, ()) for redis_key in _PIPELINE_SPEND_BUFFER_KEYS
            }  # mutable-ok: removes each key once its legacy payloads are finalized
            try:
                stream_results: Final = await self._drain_stream_keys(
                    _PIPELINE_SPEND_BUFFER_KEYS,
                    MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                    legacy_stream_keys,
                )
                raw_results = []
                for redis_key in _PIPELINE_SPEND_BUFFER_KEYS:
                    finalized: Final = await self._finalize_drained_payloads(
                        redis_key,
                        stream_results.get(redis_key, ()),
                        legacy_by_key.get(redis_key, ()),
                    )
                    legacy_pending_restore.pop(redis_key, None)
                    raw_results.append(list(finalized) if finalized else None)
            except Exception:
                for redis_key, payloads in legacy_pending_restore.items():
                    await self._restore_legacy_payloads_after_stream_failure(redis_key, payloads)
                raise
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
            raw_outcomes: Final = await self.redis_cache.async_lpop_pipeline(lpop_list=lpop_list)
            outcomes: Final = _pipeline_outcomes(raw_outcomes, len(lpop_list), "legacy LPOP drain pipeline")
            raw_results = []
            for redis_key, outcome in zip(_PIPELINE_SPEND_BUFFER_KEYS, outcomes):
                if outcome.error is not None:
                    verbose_proxy_logger.error(
                        "Spend tracking - failed to drain legacy key %s; skipping it this tick. Error: %s",
                        redis_key,
                        str(outcome.error),
                    )
                    raw_results.append(None)
                    continue
                finalized_legacy: Final = await self._finalize_drained_payloads(
                    redis_key, (), _legacy_list_payloads(outcome.value)
                )
                raw_results.append(list(finalized_legacy) if finalized_legacy else None)

        while len(raw_results) < 7:
            raw_results.append(None)

        # Slot 0: DBSpendUpdateTransactions
        db_spend: DBSpendUpdateTransactions | None = None
        if raw_results[0] is not None:
            try:
                parsed: Final = self._parse_list_of_transactions(raw_results[0])
                if len(parsed) > 0:
                    db_spend = self._combine_list_of_transactions(parsed)
            except Exception as e:  # noqa: BLE001  # a poison payload skips only this category
                verbose_proxy_logger.error(
                    "Spend tracking - could not parse drained payload for key %s; skipping it. Error: %s",
                    _PIPELINE_SPEND_BUFFER_KEYS[0],
                    str(e),
                )

        # Slots 1-5: daily spend categories
        daily_results: Final[list[dict[str, BaseDailySpendTransaction] | None]] = []
        for slot in range(1, 6):
            slot_result = raw_results[slot]
            if slot_result is None:
                daily_results.append(None)
                continue
            try:
                list_of_daily = [json.loads(t) for t in slot_result]
                aggregated = DailySpendUpdateQueue.get_aggregated_daily_spend_update_transactions(list_of_daily)
            except Exception as e:  # noqa: BLE001  # isolate a malformed entry to its own category
                verbose_proxy_logger.error(
                    "Spend tracking - could not parse drained daily payload for key %s; skipping it. Error: %s",
                    _PIPELINE_SPEND_BUFFER_KEYS[slot],
                    str(e),
                )
                daily_results.append(None)
                continue
            daily_results.append(aggregated)

        window_spend: tuple[WindowSpendTransaction, ...] | None
        if raw_results[6] is not None:
            try:
                window_spend = WindowSpendUpdateQueue.get_aggregated_window_spend_transactions(
                    tuple(json.loads(transaction) for transaction in raw_results[6])
                )
            except Exception as e:  # noqa: BLE001  # isolate a malformed entry to the window category
                verbose_proxy_logger.error(
                    "Spend tracking - could not parse drained window payload for key %s; skipping it. Error: %s",
                    _PIPELINE_SPEND_BUFFER_KEYS[6],
                    str(e),
                )
                window_spend = None
        else:
            window_spend = None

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
            legacy_by_key, legacy_stream_keys = await self._drain_legacy_keys(
                (redis_key,), MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            legacy_payloads: Final = legacy_by_key.get(redis_key, ())
            try:
                stream_entries: Final = await self._drain_stream_key(
                    redis_key, MAX_REDIS_BUFFER_DEQUEUE_COUNT, legacy_stream_keys
                )
                finalized: Final = await self._finalize_drained_payloads(
                    redis_key,
                    stream_entries,
                    legacy_payloads,
                )
            except Exception:
                await self._restore_legacy_payloads_after_stream_failure(redis_key, legacy_payloads)
                raise
            list_of_transactions = list(finalized) or None
        else:
            popped: Final = await self.redis_cache.async_lpop(
                key=redis_key,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
            raw_payloads: Final = _legacy_list_payloads(popped)
            finalized = await self._finalize_drained_payloads(redis_key, (), raw_payloads)
            list_of_transactions = list(finalized) or None
        if list_of_transactions is None:
            return None
        parsed: Final = _parse_json_object_payloads(redis_key, list_of_transactions)
        if not parsed:
            return None
        return [cast(dict[str, BaseDailySpendTransaction], item) for item in parsed]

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
            legacy_by_key, legacy_stream_keys = await self._drain_legacy_keys(
                (REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,), MAX_REDIS_BUFFER_DEQUEUE_COUNT
            )
            legacy_payloads: Final = legacy_by_key.get(REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY, ())
            try:
                stream_entries: Final = await self._drain_stream_key(
                    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
                    MAX_REDIS_BUFFER_DEQUEUE_COUNT,
                    legacy_stream_keys,
                )
                finalized: Final = await self._finalize_drained_payloads(
                    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
                    stream_entries,
                    legacy_payloads,
                )
            except Exception:
                await self._restore_legacy_payloads_after_stream_failure(
                    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY, legacy_payloads
                )
                raise
            list_of_transactions = finalized or None
        else:
            popped: Final = await self.redis_cache.async_lpop(
                key=REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
                count=MAX_REDIS_BUFFER_DEQUEUE_COUNT,
            )
            raw_payloads: Final = _legacy_list_payloads(popped)
            finalized = await self._finalize_drained_payloads(
                REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY, (), raw_payloads
            )
            list_of_transactions = finalized or None
        if list_of_transactions is None:
            return None
        parsed_rollups: Final = _parse_json_object_payloads(
            REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY, list_of_transactions
        )
        if not parsed_rollups:
            return None
        return ModelPerformanceRollupUpdateQueue.get_aggregated_rollup_transactions(
            cast(list[ModelPerformanceRollupTransaction], parsed_rollups)
        )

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
