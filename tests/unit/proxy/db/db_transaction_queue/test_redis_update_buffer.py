import json
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Final, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from redis.exceptions import RedisError

from litellm._service_logger import ServiceLogging
from litellm.caching.redis_cache import (
    RedisCache,
    RedisCircuitBreaker,
    RedisStreamClaimRequest,
    RedisStreamReadRequest,
    RedisStreamReadResult,
)
from litellm.constants import (
    REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
    REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY,
    REDIS_SPEND_UPDATE_STREAM_GROUP,
    REDIS_UPDATE_BUFFER_KEY,
)
from litellm.proxy._types import (
    BaseDailySpendTransaction,
    DailyTagSpendTransaction,
    DBSpendUpdateTransactions,
    Litellm_EntityType,
    ModelPerformanceRollupTransaction,
)
from litellm.proxy.db.db_spend_update_writer import DBSpendUpdateWriter
from litellm.proxy.db.db_transaction_queue.daily_spend_update_queue import DailySpendUpdateQueue
from litellm.proxy.db.db_transaction_queue.model_performance_rollup_update_queue import (
    ModelPerformanceRollupUpdateQueue,
    ttft_histogram_edges,
)
from litellm.proxy.db.db_transaction_queue.redis_update_buffer import (
    _PIPELINE_SPEND_BUFFER_KEYS,
    RedisUpdateBuffer,
)
from litellm.proxy.db.db_transaction_queue.spend_update_queue import SpendUpdateQueue
from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import WindowSpendUpdateQueue
from litellm.proxy.proxy_server import ProxyStartupEvent
from litellm.types.caching import RedisStreamAddOperation

_UPDATE_STREAM_KEY: Final = f"{REDIS_UPDATE_BUFFER_KEY}:stream"


@pytest.fixture
def mock_redis_cache():
    """Create a mock RedisCache instance"""
    mock = AsyncMock()
    return mock


@pytest.fixture
def redis_update_buffer(mock_redis_cache):
    """Create a RedisUpdateBuffer with a mock RedisCache"""
    return RedisUpdateBuffer(redis_cache=mock_redis_cache)


@pytest.mark.asyncio
async def test_store_in_memory_spend_updates_uses_pipeline(redis_update_buffer, mock_redis_cache):
    """
    Verify store_in_memory_spend_updates_in_redis calls async_rpush_pipeline once
    with the correct operations and skips empty queues.
    """
    mock_redis_cache.async_rpush_pipeline = AsyncMock(return_value=[3, 5, 2])

    # Create mock queues - only 3 of 6 have data
    spend_update_queue = AsyncMock()
    spend_update_queue.flush_and_get_aggregated_db_spend_update_transactions = AsyncMock(
        return_value={"key_list_transactions": {"key1": 1.0}}
    )

    daily_spend_queue = AsyncMock()
    daily_spend_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(
        return_value={"user_key1": {"spend": 1.0}}
    )

    daily_team_queue = AsyncMock()
    daily_team_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(
        return_value={"team_key1": {"spend": 2.0}}
    )

    # Empty queues
    daily_org_queue = AsyncMock()
    daily_org_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value={})

    daily_end_user_queue = AsyncMock()
    daily_end_user_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value=None)

    daily_agent_queue = AsyncMock()
    daily_agent_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value={})

    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=spend_update_queue,
        daily_spend_update_queue=daily_spend_queue,
        daily_team_spend_update_queue=daily_team_queue,
        daily_org_spend_update_queue=daily_org_queue,
        daily_end_user_spend_update_queue=daily_end_user_queue,
        daily_agent_spend_update_queue=daily_agent_queue,
    )

    # Should be called exactly once (pipeline)
    mock_redis_cache.async_rpush_pipeline.assert_called_once()

    # Verify only 3 operations were included (empty ones skipped)
    call_args = mock_redis_cache.async_rpush_pipeline.call_args
    rpush_list = call_args.kwargs["rpush_list"]
    assert len(rpush_list) == 3


@pytest.mark.asyncio
async def test_store_in_memory_spend_updates_restores_on_rpush_failure(redis_update_buffer, mock_redis_cache):
    """
    If async_rpush_pipeline raises, the already-drained transactions must be
    put back into the in-memory queues so the next scheduler tick retries.
    Without this, any transient Redis hiccup silently loses spend data.
    """
    from litellm.proxy._types import Litellm_EntityType
    from litellm.proxy.db.db_transaction_queue.daily_spend_update_queue import (
        DailySpendUpdateQueue,
    )
    from litellm.proxy.db.db_transaction_queue.spend_update_queue import (
        SpendUpdateQueue,
    )

    mock_redis_cache.async_rpush_pipeline = AsyncMock(side_effect=ConnectionError("redis went away"))

    spend_queue = SpendUpdateQueue()
    daily_user_queue = DailySpendUpdateQueue()
    daily_team_queue = DailySpendUpdateQueue()
    daily_org_queue = DailySpendUpdateQueue()
    daily_end_user_queue = DailySpendUpdateQueue()
    daily_agent_queue = DailySpendUpdateQueue()

    # Seed real queues with data so flush_and_get_aggregated returns it
    await spend_queue.add_update(
        {
            "entity_type": Litellm_EntityType.KEY,
            "entity_id": "key-abc",
            "response_cost": 1.5,
        }
    )
    await spend_queue.add_update(
        {
            "entity_type": Litellm_EntityType.TEAM,
            "entity_id": "team-xyz",
            "response_cost": 2.5,
        }
    )
    await daily_user_queue.add_update(
        {
            "user1_day_model": {
                "spend": 1.0,
                "prompt_tokens": 10,
                "completion_tokens": 20,
            }
        }
    )

    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=spend_queue,
        daily_spend_update_queue=daily_user_queue,
        daily_team_spend_update_queue=daily_team_queue,
        daily_org_spend_update_queue=daily_org_queue,
        daily_end_user_spend_update_queue=daily_end_user_queue,
        daily_agent_spend_update_queue=daily_agent_queue,
    )

    # After restore, the main spend queue should hold one item per
    # (entity_type, entity_id) pair with the aggregated cost
    restored_spend = await spend_queue.flush_and_get_aggregated_db_spend_update_transactions()
    assert restored_spend["key_list_transactions"] == {"key-abc": 1.5}
    assert restored_spend["team_list_transactions"] == {"team-xyz": 2.5}

    # Daily user queue should hold the same aggregated dict
    restored_daily = await daily_user_queue.flush_and_get_aggregated_daily_spend_update_transactions()
    assert restored_daily == {
        "user1_day_model": {
            "spend": 1.0,
            "prompt_tokens": 10,
            "completion_tokens": 20,
        }
    }


@pytest.mark.asyncio
async def test_store_in_memory_spend_updates_all_empty_returns_early(redis_update_buffer, mock_redis_cache):
    """
    When all queues are empty, pipeline should never be called.
    """
    mock_redis_cache.async_rpush_pipeline = AsyncMock()

    # All queues return empty
    empty_queue = AsyncMock()
    empty_queue.flush_and_get_aggregated_db_spend_update_transactions = AsyncMock(return_value={})
    empty_daily_queue = AsyncMock()
    empty_daily_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value={})

    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=empty_queue,
        daily_spend_update_queue=empty_daily_queue,
        daily_team_spend_update_queue=empty_daily_queue,
        daily_org_spend_update_queue=empty_daily_queue,
        daily_end_user_spend_update_queue=empty_daily_queue,
        daily_agent_spend_update_queue=empty_daily_queue,
    )

    mock_redis_cache.async_rpush_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_get_all_transactions_from_redis_buffer_pipeline(redis_update_buffer, mock_redis_cache):
    """
    Verify get_all_transactions_from_redis_buffer_pipeline correctly parses
    and aggregates results from async_lpop_pipeline.
    """
    # Simulate pipeline results: slot 0 = spend updates, slots 1-5 = daily categories,
    # slot 6 = budget window spend
    db_spend_json = json.dumps(
        {
            "key_list_transactions": {"key1": 1.0, "key2": 2.0},
            "user_list_transactions": {"user1": 0.5},
            "end_user_list_transactions": {},
            "team_list_transactions": {},
            "team_member_list_transactions": {},
            "org_list_transactions": {},
            "tag_list_transactions": {},
        }
    )
    daily_user_json = json.dumps({"user_key1": {"spend": 1.0, "api_requests": 1}})
    daily_team_json = json.dumps({"team_key1": {"spend": 2.0, "api_requests": 2}})
    window_spend_json = json.dumps(
        [
            {
                "entity_type": "key",
                "entity_id": "hashed-token",
                "window_duration": "30d",
                "window_start": "2026-08-01T00:00:00.000000",
                "spend": 3.0,
                "started_at": None,
            }
        ]
    )

    mock_redis_cache.async_lpop_pipeline = AsyncMock(
        return_value=[
            [db_spend_json],  # slot 0: db spend updates
            [daily_user_json],  # slot 1: daily user
            [daily_team_json],  # slot 2: daily team
            None,  # slot 3: daily org (empty)
            None,  # slot 4: daily end-user (empty)
            None,  # slot 5: daily agent (empty)
            [window_spend_json, window_spend_json],  # slot 6: budget window spend
        ]
    )

    result = await redis_update_buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert len(result) == 7
    (
        db_spend,
        daily_user,
        daily_team,
        daily_org,
        daily_end_user,
        daily_agent,
        window_spend,
    ) = result

    # Budget window spend from two pods is summed per window, not overwritten.
    assert window_spend is not None
    assert len(window_spend) == 1
    assert window_spend[0]["spend"] == 6.0
    assert window_spend[0]["entity_id"] == "hashed-token"

    # Verify db spend was parsed correctly
    assert db_spend is not None
    assert db_spend["key_list_transactions"]["key1"] == 1.0
    assert db_spend["key_list_transactions"]["key2"] == 2.0
    assert db_spend["user_list_transactions"]["user1"] == 0.5

    # Verify daily user was parsed
    assert daily_user is not None
    assert daily_user["user_key1"]["spend"] == 1.0

    # Verify daily team was parsed
    assert daily_team is not None
    assert daily_team["team_key1"]["spend"] == 2.0

    # Verify empty slots
    assert daily_org is None
    assert daily_end_user is None
    assert daily_agent is None

    # Verify pipeline was called once with correct keys
    mock_redis_cache.async_lpop_pipeline.assert_called_once()
    from litellm.constants import REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY

    popped_keys = [op["key"] for op in mock_redis_cache.async_lpop_pipeline.call_args.kwargs["lpop_list"]]
    assert popped_keys[6] == REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY


@pytest.mark.asyncio
async def test_org_member_spend_is_summed_across_pods_and_restored_on_rpush_failure(
    redis_update_buffer: RedisUpdateBuffer, mock_redis_cache: AsyncMock
):
    from litellm.proxy._types import Litellm_EntityType
    from litellm.proxy.db.db_transaction_queue.daily_spend_update_queue import (
        DailySpendUpdateQueue,
    )
    from litellm.proxy.db.db_transaction_queue.spend_update_queue import (
        SpendUpdateQueue,
    )

    member_key: Final = "organization_id::org-1::user_id::user-1"
    pod_json: Final = json.dumps({"org_member_list_transactions": {member_key: 0.25}})
    mock_redis_cache.async_lpop_pipeline = AsyncMock(
        return_value=[[pod_json, pod_json], None, None, None, None, None, None]
    )

    (db_spend, *_rest) = await redis_update_buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert db_spend is not None
    assert db_spend["org_member_list_transactions"] == {member_key: 0.5}

    mock_redis_cache.async_rpush_pipeline = AsyncMock(side_effect=ConnectionError("redis went away"))
    spend_queue: Final = SpendUpdateQueue()
    await spend_queue.add_update(
        {
            "entity_type": Litellm_EntityType.ORGANIZATION_MEMBER,
            "entity_id": member_key,
            "response_cost": 1.5,
        }
    )
    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=spend_queue,
        daily_spend_update_queue=DailySpendUpdateQueue(),
        daily_team_spend_update_queue=DailySpendUpdateQueue(),
        daily_org_spend_update_queue=DailySpendUpdateQueue(),
        daily_end_user_spend_update_queue=DailySpendUpdateQueue(),
        daily_agent_spend_update_queue=DailySpendUpdateQueue(),
    )

    restored_spend: Final = await spend_queue.flush_and_get_aggregated_db_spend_update_transactions()
    assert restored_spend["org_member_list_transactions"] == {member_key: 1.5}


@pytest.mark.asyncio
async def test_get_all_transactions_from_redis_buffer_pipeline_no_redis():
    """When redis_cache is None, should return all Nones"""
    buffer = RedisUpdateBuffer(redis_cache=None)
    result = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert result == (None, None, None, None, None, None, None)


@pytest.mark.asyncio
async def test_restore_transactions_to_redis_pushes_only_provided(redis_update_buffer, mock_redis_cache):
    """
    restore_transactions_to_redis re-pushes only the transaction sets it was
    given, to their matching buffer keys, so uncommitted spend can be retried.
    """
    from litellm.constants import REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY, REDIS_UPDATE_BUFFER_KEY

    mock_redis_cache.async_rpush_pipeline = AsyncMock(return_value=[1, 1])

    db_spend = {"key_list_transactions": {"key1": 1.0}}
    daily_user = {"user_key1": {"spend": 1.0}}

    await redis_update_buffer.restore_transactions_to_redis(
        db_spend_update_transactions=db_spend,
        daily_spend_update_transactions=daily_user,
    )

    mock_redis_cache.async_rpush_pipeline.assert_called_once()
    rpush_list = mock_redis_cache.async_rpush_pipeline.call_args.kwargs["rpush_list"]
    pushed_keys = {op["key"] for op in rpush_list}
    assert pushed_keys == {
        REDIS_UPDATE_BUFFER_KEY,
        REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY,
    }
    # Payloads round-trip through the same JSON encoding used on the store path
    payloads = {op["key"]: json.loads(op["values"][0]) for op in rpush_list}
    assert payloads[REDIS_UPDATE_BUFFER_KEY] == db_spend
    assert payloads[REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY] == daily_user


@pytest.mark.asyncio
async def test_restored_window_spend_transactions_drain_back_unchanged(redis_update_buffer, mock_redis_cache):
    """A window commit that fails after the destructive lpop must be re-pushed
    in the store path's encoding, so the next drain returns the same increments."""
    from litellm.constants import REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY
    from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
        build_window_spend_transaction,
    )

    window_transactions = (
        build_window_spend_transaction(
            entity_type="key",
            entity_id="hashed-token",
            window_duration="30d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=3.0,
            started_at=datetime(2026, 8, 10, 12, 0, tzinfo=timezone.utc),
        ),
    )
    mock_redis_cache.async_rpush_pipeline = AsyncMock(return_value=[1])

    await redis_update_buffer.restore_transactions_to_redis(window_spend_update_transactions=window_transactions)

    rpush_list = mock_redis_cache.async_rpush_pipeline.call_args.kwargs["rpush_list"]
    assert [op["key"] for op in rpush_list] == [REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY]

    mock_redis_cache.async_lpop_pipeline = AsyncMock(
        return_value=[None, None, None, None, None, None, list(rpush_list[0]["values"])]
    )
    drained = await redis_update_buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert drained[6] == window_transactions


@pytest.mark.asyncio
async def test_restore_transactions_to_redis_noop_when_empty(redis_update_buffer, mock_redis_cache):
    """Nothing to restore -> no Redis call."""
    mock_redis_cache.async_rpush_pipeline = AsyncMock()
    await redis_update_buffer.restore_transactions_to_redis()
    mock_redis_cache.async_rpush_pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_restore_transactions_to_redis_propagates_redis_error(redis_update_buffer, mock_redis_cache):
    """A Redis failure during restore must propagate so callers know transactions were not restored."""
    mock_redis_cache.async_rpush_pipeline = AsyncMock(side_effect=RedisError("redis down"))

    with pytest.raises(RedisError):
        await redis_update_buffer.restore_transactions_to_redis(
            db_spend_update_transactions={"key_list_transactions": {"key1": 1.0}},
        )

    mock_redis_cache.async_rpush_pipeline.assert_called_once()


def test_validate_redis_transaction_buffer_raises_without_redis():
    """
    When use_redis_transaction_buffer=true but no Redis cache is configured,
    the proxy should refuse to start with a clear error message.
    """
    with pytest.raises(ValueError, match="use_redis_transaction_buffer"):
        ProxyStartupEvent._validate_redis_transaction_buffer_config(
            general_settings={"use_redis_transaction_buffer": True},
            redis_usage_cache=None,
        )


def test_validate_redis_transaction_buffer_passes_with_redis():
    """
    When use_redis_transaction_buffer=true and Redis cache is configured,
    validation should pass without error.
    """
    # Should not raise
    ProxyStartupEvent._validate_redis_transaction_buffer_config(
        general_settings={"use_redis_transaction_buffer": True},
        redis_usage_cache=MagicMock(),
    )


def test_validate_redis_transaction_buffer_passes_when_disabled():
    """
    When use_redis_transaction_buffer is not set or false,
    validation should pass regardless of Redis configuration.
    """
    # Should not raise even without Redis
    ProxyStartupEvent._validate_redis_transaction_buffer_config(
        general_settings={},
        redis_usage_cache=None,
    )


def test_get_transaction_buffer_redis_cache_builds_from_env(monkeypatch):
    """
    When use_redis_transaction_buffer=true, a standalone RedisCache is built from
    REDIS_* environment variables so the buffer works without a Redis cache backend.
    """
    monkeypatch.setenv("REDIS_HOST", "localhost")
    monkeypatch.setenv("REDIS_PORT", "6379")

    with patch("litellm.proxy.proxy_server.RedisCache") as mock_redis_cache:
        result = ProxyStartupEvent._get_transaction_buffer_redis_cache(
            general_settings={"use_redis_transaction_buffer": True},
        )

    mock_redis_cache.assert_called_once()
    assert mock_redis_cache.call_args.kwargs["host"] == "localhost"
    assert result is mock_redis_cache.return_value


def test_get_transaction_buffer_redis_cache_none_when_disabled():
    """When use_redis_transaction_buffer is not enabled, no standalone cache is built."""
    result = ProxyStartupEvent._get_transaction_buffer_redis_cache(
        general_settings={},
    )
    assert result is None


def test_get_transaction_buffer_redis_cache_none_without_redis_env():
    """
    When use_redis_transaction_buffer=true but no REDIS_* env vars are set,
    no standalone cache is built (startup validation then raises the config error).
    """
    with patch("litellm._redis._redis_kwargs_from_environment", return_value={}):
        result = ProxyStartupEvent._get_transaction_buffer_redis_cache(
            general_settings={"use_redis_transaction_buffer": True},
        )
    assert result is None


def test_get_transaction_buffer_redis_cache_none_without_host_or_url():
    """
    A REDIS_* var that is not a connection target (e.g. REDIS_SOCKET_TIMEOUT) must not
    trigger a build. Without a host or url, get_redis_client raises, so return None and
    let startup validation surface the config error instead of crashing.
    """
    with patch(
        "litellm._redis._redis_kwargs_from_environment",
        return_value={"socket_timeout": 5.0},
    ):
        result = ProxyStartupEvent._get_transaction_buffer_redis_cache(
            general_settings={"use_redis_transaction_buffer": True},
        )
    assert result is None


def test_get_transaction_buffer_redis_cache_parses_string_flag(monkeypatch):
    """
    use_redis_transaction_buffer accepts a string value (e.g. from env/YAML); "true"
    is parsed to a bool before the standalone cache is built.
    """
    monkeypatch.setenv("REDIS_HOST", "localhost")

    with patch("litellm.proxy.proxy_server.RedisCache") as mock_redis_cache:
        result = ProxyStartupEvent._get_transaction_buffer_redis_cache(
            general_settings={"use_redis_transaction_buffer": "true"},
        )

    mock_redis_cache.assert_called_once()
    assert result is mock_redis_cache.return_value


@pytest.mark.asyncio
async def test_store_in_memory_spend_updates_pushes_budget_window_spend(redis_update_buffer, mock_redis_cache):
    """The budget window queue has to ride the same rpush as the daily queues,
    otherwise multi-pod deployments never persist per-window spend."""
    from datetime import datetime, timezone

    from litellm.constants import REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY
    from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
        WindowSpendUpdateQueue,
        build_window_spend_transaction,
    )

    mock_redis_cache.async_rpush_pipeline = AsyncMock(return_value=[1])

    empty_queue = AsyncMock()
    empty_queue.flush_and_get_aggregated_db_spend_update_transactions = AsyncMock(return_value={})
    empty_daily_queue = AsyncMock()
    empty_daily_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value={})

    window_queue = WindowSpendUpdateQueue()
    await window_queue.add_update(
        build_window_spend_transaction(
            entity_type="key",
            entity_id="hashed-token",
            window_duration="30d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=1.25,
            started_at=datetime(2026, 8, 10, 12, 0, 0, tzinfo=timezone.utc),
        )
    )

    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=empty_queue,
        daily_spend_update_queue=empty_daily_queue,
        daily_team_spend_update_queue=empty_daily_queue,
        daily_org_spend_update_queue=empty_daily_queue,
        daily_end_user_spend_update_queue=empty_daily_queue,
        daily_agent_spend_update_queue=empty_daily_queue,
        window_spend_update_queue=window_queue,
    )

    rpush_list = mock_redis_cache.async_rpush_pipeline.call_args.kwargs["rpush_list"]
    assert len(rpush_list) == 1
    assert rpush_list[0]["key"] == REDIS_WINDOW_SPEND_UPDATE_BUFFER_KEY
    pushed = json.loads(rpush_list[0]["values"][0])
    assert pushed == [
        {
            "entity_type": "key",
            "entity_id": "hashed-token",
            "window_duration": "30d",
            "window_start": "2026-08-01T00:00:00.000000",
            "spend": 1.25,
            "started_at": "2026-08-10T12:00:00.000000",
            "request_ids": [],
        }
    ]


@pytest.mark.asyncio
async def test_budget_window_payloads_keep_request_ids_for_older_workers(redis_update_buffer, mock_redis_cache):
    """A leader from before the field was dropped indexes request_ids while
    merging what it popped, and the pop is destructive, so a payload without
    the key would cost a rolling deploy those increments."""
    from datetime import datetime, timezone

    from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
        WindowSpendUpdateQueue,
        build_window_spend_transaction,
    )

    mock_redis_cache.async_rpush_pipeline = AsyncMock(return_value=[1])
    window_queue = WindowSpendUpdateQueue()
    await window_queue.add_update(
        build_window_spend_transaction(
            entity_type="key",
            entity_id="hashed-token",
            window_duration="30d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=1.25,
        )
    )

    await redis_update_buffer.restore_transactions_to_redis(
        window_spend_update_transactions=await window_queue.flush_and_get_aggregated_window_spend_transactions(),
    )

    rpush_list = mock_redis_cache.async_rpush_pipeline.call_args.kwargs["rpush_list"]
    restored = json.loads(rpush_list[0]["values"][0])
    assert [payload["request_ids"] for payload in restored] == [[]]


@pytest.mark.asyncio
async def test_store_in_memory_spend_updates_restores_budget_window_spend_on_rpush_failure(
    redis_update_buffer, mock_redis_cache
):
    """The window queue is drained before the rpush, so a Redis hiccup would
    silently drop per-window spend without the restore."""
    from datetime import datetime, timezone

    from litellm.proxy.db.db_transaction_queue.window_spend_update_queue import (
        WindowSpendUpdateQueue,
        build_window_spend_transaction,
    )

    mock_redis_cache.async_rpush_pipeline = AsyncMock(side_effect=ConnectionError("redis went away"))

    empty_queue = AsyncMock()
    empty_queue.flush_and_get_aggregated_db_spend_update_transactions = AsyncMock(return_value={})
    empty_daily_queue = AsyncMock()
    empty_daily_queue.flush_and_get_aggregated_daily_spend_update_transactions = AsyncMock(return_value={})

    window_queue = WindowSpendUpdateQueue()
    await window_queue.add_update(
        build_window_spend_transaction(
            entity_type="team",
            entity_id="team-1",
            window_duration="7d",
            window_start=datetime(2026, 8, 1, tzinfo=timezone.utc),
            spend=4.0,
        )
    )

    await redis_update_buffer.store_in_memory_spend_updates_in_redis(
        spend_update_queue=empty_queue,
        daily_spend_update_queue=empty_daily_queue,
        daily_team_spend_update_queue=empty_daily_queue,
        daily_org_spend_update_queue=empty_daily_queue,
        daily_end_user_spend_update_queue=empty_daily_queue,
        daily_agent_spend_update_queue=empty_daily_queue,
        window_spend_update_queue=window_queue,
    )

    restored = await window_queue.flush_and_get_aggregated_window_spend_transactions()
    assert [payload["spend"] for payload in restored] == [4.0]
    assert [payload["entity_id"] for payload in restored] == ["team-1"]


class _ListRedis:
    def __init__(self) -> None:
        self.rows: list[str] = []

    async def async_rpush_and_trim(self, key: str, values: list[str], max_len: int) -> int:
        self.rows.extend(values)
        pushed_len = len(self.rows)
        del self.rows[:-max_len]
        return pushed_len

    async def async_lpop(self, key: str, count: int | None = None, **kwargs: object) -> list[str] | None:
        if not self.rows:
            return None
        popped = self.rows[:count]
        del self.rows[:count]
        return popped


@pytest.mark.asyncio
async def test_store_spend_logs_in_redis_drops_oldest_rows_past_the_cap():
    redis = _ListRedis()
    buffer = RedisUpdateBuffer(redis_cache=redis)
    buffer.should_commit_spend_updates_to_redis = MagicMock(return_value=True)

    assert await buffer.store_spend_logs_in_redis([{"request_id": "old"}, {"request_id": "mid"}], max_rows=2) is True
    assert await buffer.store_spend_logs_in_redis([{"request_id": "new"}], max_rows=2) is True

    parked = await buffer.get_spend_logs_from_redis_buffer(limit=10)
    assert [row["request_id"] for row in parked] == ["mid", "new"]
    assert await buffer.get_spend_logs_from_redis_buffer(limit=10) == ()


@pytest.mark.asyncio
async def test_store_spend_logs_in_redis_reports_failure_without_redis():
    buffer = RedisUpdateBuffer(redis_cache=None)

    assert await buffer.store_spend_logs_in_redis([{"request_id": "a"}]) is False
    assert await buffer.get_spend_logs_from_redis_buffer(limit=10) == ()


@pytest.mark.asyncio
async def test_store_spend_logs_in_redis_is_off_unless_transaction_buffering_is_enabled():
    redis = _ListRedis()
    buffer = RedisUpdateBuffer(redis_cache=redis)
    buffer.should_commit_spend_updates_to_redis = MagicMock(return_value=False)

    assert await buffer.store_spend_logs_in_redis([{"request_id": "a"}]) is False
    assert redis.rows == []


@pytest.mark.asyncio
async def test_tool_discoveries_go_back_on_the_queue_when_the_redis_push_fails():
    from litellm.proxy.db.db_transaction_queue.tool_discovery_queue import ToolDiscoveryQueue

    redis_cache = MagicMock()
    redis_cache.async_rpush_pipeline = AsyncMock(side_effect=ConnectionError("redis down"))
    queue = ToolDiscoveryQueue()
    queue.add_update({"tool_name": "get_weather", "origin": "user_defined"})
    queue.add_update({"tool_name": "get_weather", "origin": "user_defined"})

    await RedisUpdateBuffer(redis_cache=redis_cache).store_tool_discoveries_in_redis(queue)

    assert queue.flush() == [{"tool_name": "get_weather", "origin": "user_defined", "call_count": 2}]


_ROLLUP_BUCKET_KEY: Final = "gpt-4o::2026-12-21T16:00:00"


def _rollup_transaction(*, request_count: int) -> ModelPerformanceRollupTransaction:
    edges: Final = ttft_histogram_edges()
    return {
        "model_group": "gpt-4o",
        "bucket_start": "2026-12-21T16:00:00",
        "request_count": request_count,
        "completion_tokens": 0,
        "throughput_tokens_sum": 0.0,
        "ttft_seconds_sum": 0.0,
        "ttft_seconds_sum_sq": 0.0,
        "ttft_seconds_min": None,
        "ttft_seconds_max": None,
        "ttft_histogram_edges": edges,
        "ttft_histogram_counts": [0] * len(edges),
        "starts": 0,
        "ends": 0,
    }


def _daily_tag_transaction(*, spend: float) -> DailyTagSpendTransaction:
    return {
        "date": "2026-12-21",
        "api_key": "key-1",
        "model": "gpt-4o",
        "model_group": None,
        "mcp_namespaced_tool_name": None,
        "custom_llm_provider": "openai",
        "endpoint": "/chat/completions",
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cache_read_input_tokens": 0,
        "cache_creation_input_tokens": 0,
        "compression_saved_tokens": 0,
        "compression_savings_spend": 0.0,
        "prompt_caching_savings_spend": 0.0,
        "gateway_injected_caching_savings_spend": 0.0,
        "spend": spend,
        "api_requests": 1,
        "successful_requests": 1,
        "failed_requests": 0,
        "request_id": "req-1",
        "tag": "tag-1",
    }


@pytest.mark.asyncio
async def test_store_in_memory_model_performance_rollup_restores_on_rpush_failure(
    redis_update_buffer,
    mock_redis_cache,
):
    mock_redis_cache.async_rpush = AsyncMock(
        side_effect=RedisError("MISCONF Errors writing to the AOF file: No space left on device")
    )
    queue: Final = ModelPerformanceRollupUpdateQueue()
    await queue.add_update({_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=1)})
    await queue.add_update({_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=2)})

    await redis_update_buffer.store_in_memory_model_performance_rollup_updates_in_redis(queue)

    await queue.add_update({_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=4)})
    restored: Final = await queue.flush_and_get_aggregated_rollup_transactions()
    assert restored[_ROLLUP_BUCKET_KEY]["request_count"] == 7


@pytest.mark.asyncio
async def test_store_in_memory_daily_tag_spend_restores_on_rpush_failure(
    redis_update_buffer,
    mock_redis_cache,
):
    mock_redis_cache.async_rpush = AsyncMock(side_effect=RedisError("MISCONF Errors writing to the AOF file"))
    queue: Final = DailySpendUpdateQueue()
    await queue.add_update({"daily-tag-key": _daily_tag_transaction(spend=0.01)})
    await queue.add_update({"daily-tag-key": _daily_tag_transaction(spend=0.02)})

    await redis_update_buffer.store_in_memory_daily_tag_spend_updates_in_redis(queue)

    await queue.add_update({"daily-tag-key": _daily_tag_transaction(spend=0.04)})
    restored: Final = await queue.flush_and_get_aggregated_daily_spend_update_transactions()
    assert restored["daily-tag-key"]["spend"] == pytest.approx(0.07)
    assert restored["daily-tag-key"]["api_requests"] == 3


@pytest.mark.asyncio
async def test_store_in_memory_model_performance_rollup_keeps_updates_without_redis():
    buffer: Final = RedisUpdateBuffer(redis_cache=None)
    queue: Final = ModelPerformanceRollupUpdateQueue()
    await queue.add_update({_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=2)})

    await buffer.store_in_memory_model_performance_rollup_updates_in_redis(queue)

    restored: Final = await queue.flush_and_get_aggregated_rollup_transactions()
    assert restored[_ROLLUP_BUCKET_KEY]["request_count"] == 2


@pytest.mark.asyncio
async def test_store_in_memory_model_performance_rollup_does_not_requeue_after_successful_push(
    redis_update_buffer,
    mock_redis_cache,
):
    mock_redis_cache.async_rpush = AsyncMock(return_value=1)
    queue: Final = ModelPerformanceRollupUpdateQueue()
    await queue.add_update({_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=2)})

    await redis_update_buffer.store_in_memory_model_performance_rollup_updates_in_redis(queue)

    mock_redis_cache.async_rpush.assert_awaited_once()
    assert await queue.flush_and_get_aggregated_rollup_transactions() == {}


class _DurableRedisCache(RedisCache):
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


async def _store_key_spend(buffer: RedisUpdateBuffer, entity_id: str, response_cost: float) -> None:
    spend_queue: Final = SpendUpdateQueue()
    await spend_queue.add_update(
        {
            "entity_type": Litellm_EntityType.KEY,
            "entity_id": entity_id,
            "response_cost": response_cost,
        }
    )
    empty: Final = DailySpendUpdateQueue()
    await buffer.store_in_memory_spend_updates_in_redis(
        spend_queue,
        empty,
        empty,
        empty,
        empty,
        empty,
        WindowSpendUpdateQueue(),
    )


async def _store_one_key_spend(buffer: RedisUpdateBuffer) -> None:
    await _store_key_spend(buffer, "key-stream-1", 1.5)


async def _pending_stream_ids(client: FakeAsyncRedis, key: str) -> tuple[str, ...]:
    cache: Final = _DurableRedisCache(client)
    return await cache.async_xpending_ids(key, REDIS_SPEND_UPDATE_STREAM_GROUP, 10)


async def _key_type(client: FakeAsyncRedis, key: str) -> bytes:
    return cast(  # cast-ok: fakeredis stubs return untyped bytes
        bytes,
        await client.type(key),  # pyright: ignore[reportUnknownMemberType]  # fakeredis stubs lack typed type()
    )


@pytest.mark.asyncio
async def test_durable_stream_keeps_entries_pending_until_acknowledged():
    """Draining a stream leaves entries pending; acknowledging them prevents redelivery."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)

    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert drained[0] is not None
    assert drained[0]["key_list_transactions"] == {"key-stream-1": 1.5}
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1

    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)

    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()
    redrained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert redrained == (None, None, None, None, None, None, None)


@pytest.mark.asyncio
async def test_unacked_stream_entries_are_reclaimed_by_a_new_leader_without_loss(monkeypatch):
    """A crashed consumer's pending entries are reclaimed and applied once by the new leader."""
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    crashed: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(crashed)
    first_drain: Final = await crashed.get_all_transactions_from_redis_buffer_pipeline()
    assert first_drain[0]["key_list_transactions"] == {"key-stream-1": 1.5}

    new_leader: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    reclaimed: Final = await new_leader.get_all_transactions_from_redis_buffer_pipeline()
    assert reclaimed[0]["key_list_transactions"] == {"key-stream-1": 1.5}

    await new_leader.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    next_leader: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    assert await next_leader.get_all_transactions_from_redis_buffer_pipeline() == (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_reclaim_and_own_pending_dedupe_same_entry(monkeypatch):
    """Reading own pending entries and autoclaiming them in one tick must not double-count."""
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)

    first: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    second: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert first[0]["key_list_transactions"] == {"key-stream-1": 1.5}
    assert second[0]["key_list_transactions"] == {"key-stream-1": 1.5}
    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    assert await buffer.get_all_transactions_from_redis_buffer_pipeline() == (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_restore_replaces_pending_stream_entry_without_duplicating():
    """Requeueing a failed commit replaces the entry atomically instead of adding a second copy."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    await buffer.restore_transactions_to_redis(db_spend_update_transactions=drained[0])

    retried: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert retried[0]["key_list_transactions"] == {"key-stream-1": 1.5}
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1

    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    assert await buffer.get_all_transactions_from_redis_buffer_pipeline() == (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_durable_stream_falls_back_to_lists_when_disabled(monkeypatch):
    """Disabling the stream flag keeps the legacy list path working."""
    monkeypatch.setenv("LITELLM_SPEND_BUFFER_USE_REDIS_STREAMS", "false")
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))

    assert buffer.durable_streams_active() is False
    await _store_one_key_spend(buffer)

    assert await _key_type(client, REDIS_UPDATE_BUFFER_KEY) == b"list"
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0]["key_list_transactions"] == {"key-stream-1": 1.5}


@pytest.mark.asyncio
async def test_writer_acknowledges_stream_entry_only_after_the_db_commit_succeeds():
    """The writer must leave the stream entry pending during commit and XACK it only once the commit lands."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    writer: Final = DBSpendUpdateWriter(redis_cache=_DurableRedisCache(client))
    writer.pod_lock_manager = AsyncMock()
    writer.pod_lock_manager.acquire_lock = AsyncMock(return_value=True)
    writer.pod_lock_manager.release_lock = AsyncMock()
    await writer.spend_update_queue.add_update(
        {
            "entity_type": Litellm_EntityType.KEY,
            "entity_id": "key-stream-1",
            "response_cost": 1.5,
        }
    )

    pending_during_commit: list[int] = []

    async def commit_spend_updates(**_kwargs: object) -> None:
        pending_during_commit.append(len(await _pending_stream_ids(client, _UPDATE_STREAM_KEY)))

    writer._commit_spend_updates_to_db = AsyncMock(side_effect=commit_spend_updates)

    await writer._commit_spend_updates_to_db_with_redis(
        prisma_client=MagicMock(),
        n_retry_times=0,
        proxy_logging_obj=MagicMock(),
    )

    assert pending_during_commit == [1]
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()
    next_leader: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    assert await next_leader.get_all_transactions_from_redis_buffer_pipeline() == (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


class _RecordingStreamKeysRedisCache(_DurableRedisCache):
    def __init__(self, client: FakeAsyncRedis) -> None:
        super().__init__(client)
        self.recorded_stream_calls: tuple[tuple[str, str], ...] = ()

    def _record(self, operation: str, key: str) -> None:
        self.recorded_stream_calls = (*self.recorded_stream_calls, (operation, key))

    async def async_xadd_pipeline(
        self,
        xadd_list: Sequence[RedisStreamAddOperation],
        max_len: int | None = None,
        group: str | None = None,
    ) -> list[int]:  # mutable-ok: override must match RedisCache.async_xadd_pipeline
        for op in xadd_list:
            self._record("xadd", op["key"])
        return await super().async_xadd_pipeline(xadd_list, max_len, group)

    async def async_ensure_stream_consumer_group(self, key: str, group: str) -> bool:
        self._record("ensure_group", key)
        return await super().async_ensure_stream_consumer_group(key, group)

    async def async_xreadgroup_pipeline(
        self,
        requests: Sequence[RedisStreamReadRequest],
    ) -> tuple[RedisStreamReadResult | BaseException, ...]:
        for request in requests:
            self._record("xreadgroup", request.key)
        return await super().async_xreadgroup_pipeline(requests)

    async def async_xack(self, key: str, group: str, entry_ids: Sequence[str]) -> int:
        self._record("xack", key)
        return await super().async_xack(key, group, entry_ids)

    async def async_xautoclaim_pipeline(
        self,
        requests: Sequence[RedisStreamClaimRequest],
    ) -> tuple[RedisStreamReadResult | BaseException, ...]:
        for request in requests:
            self._record("xautoclaim", request.key)
        return await super().async_xautoclaim_pipeline(requests)

    async def async_xpending_ids(self, key: str, group: str, count: int) -> tuple[str, ...]:
        self._record("xpending_ids", key)
        return await super().async_xpending_ids(key, group, count)

    async def async_xclaim(
        self,
        key: str,
        group: str,
        consumer: str,
        min_idle_ms: int,
        entry_ids: Sequence[str],
    ) -> RedisStreamReadResult:
        self._record("xclaim", key)
        return await super().async_xclaim(key, group, consumer, min_idle_ms, entry_ids)

    async def async_replace_stream_entries(
        self,
        key: str,
        group: str,
        entry_ids: Sequence[str],
        payload: str,
        max_len: int,
    ) -> None:
        self._record("replace", key)
        await super().async_replace_stream_entries(key, group, entry_ids, payload, max_len)


@pytest.mark.asyncio
async def test_stream_mode_drains_legacy_list_and_stream_keys_pipeline():
    """A rolling deploy can have list-writing pods and stream-writing pods at once."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)
    legacy_db_payload: Final = json.dumps({"key_list_transactions": {"legacy-key": 2.5}})
    legacy_daily_payload: Final = json.dumps({"legacy-day": {"spend": 0.75, "api_requests": 1}})
    await client.rpush(REDIS_UPDATE_BUFFER_KEY, legacy_db_payload)
    await client.rpush(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY, legacy_daily_payload)

    assert await _key_type(client, REDIS_UPDATE_BUFFER_KEY) == b"list"
    assert await _key_type(client, _UPDATE_STREAM_KEY) == b"stream"

    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()

    assert drained[0] is not None
    assert drained[0]["key_list_transactions"] == {"key-stream-1": 1.5, "legacy-key": 2.5}
    assert drained[1] is not None
    assert drained[1]["legacy-day"]["spend"] == 0.75
    assert await client.llen(REDIS_UPDATE_BUFFER_KEY) == 0
    assert await client.llen(REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY) == 0
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1


@pytest.mark.asyncio
async def test_stream_mode_drains_legacy_list_and_stream_keys_single_key():
    """Single-key drains also combine stream payloads with leftover legacy list entries."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)
    legacy_payload: Final = json.dumps({"key_list_transactions": {"legacy-key": 2.5}})
    await client.rpush(REDIS_UPDATE_BUFFER_KEY, legacy_payload)

    drained: Final = await buffer.get_all_update_transactions_from_redis_buffer()

    assert drained is not None
    assert drained["key_list_transactions"] == {"key-stream-1": 1.5, "legacy-key": 2.5}
    assert await client.llen(REDIS_UPDATE_BUFFER_KEY) == 0
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1


@pytest.mark.asyncio
async def test_stream_operations_use_the_distinct_stream_key():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _RecordingStreamKeysRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)

    await _store_one_key_spend(buffer)
    first_drain: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert first_drain[0] is not None
    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    await _store_one_key_spend(buffer)
    second_drain: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert second_drain[0] is not None
    await buffer.restore_transactions_to_redis(db_spend_update_transactions=second_drain[0])

    recorded_keys: Final = {key for _operation, key in cache.recorded_stream_calls}
    recorded_operations: Final = {operation for operation, _key in cache.recorded_stream_calls}
    assert recorded_keys == {f"{key}:stream" for key in _PIPELINE_SPEND_BUFFER_KEYS}
    assert REDIS_UPDATE_BUFFER_KEY not in recorded_keys
    assert {
        "ensure_group",
        "xadd",
        "xreadgroup",
        "xack",
        "replace",
    }.issubset(recorded_operations)
    assert await _key_type(client, REDIS_UPDATE_BUFFER_KEY) == b"none"
    assert await _key_type(client, _UPDATE_STREAM_KEY) == b"stream"


@pytest.mark.asyncio
async def test_failed_xack_raises_and_committed_entries_are_not_reapplied():
    """After a failed XACK the committed entry is filtered until a later XACK succeeds."""
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    original_xack: Final = cache.async_xack
    cache.async_xack = AsyncMock(side_effect=RedisError("xack down"))
    with pytest.raises(RedisError):
        await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)

    not_reapplied: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert not_reapplied == (None, None, None, None, None, None, None)
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1

    cache.async_xack = original_xack
    retried: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert retried == (None, None, None, None, None, None, None)
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()

    await _store_key_spend(buffer, "key-new", 0.25)
    after_retry: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert after_retry[0] is not None
    assert after_retry[0]["key_list_transactions"] == {"key-new": 0.25}
    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    assert await buffer.get_all_transactions_from_redis_buffer_pipeline() == (
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


@pytest.mark.asyncio
async def test_new_uncommitted_entries_drain_while_committed_entry_is_filtered():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    cache.async_xack = AsyncMock(side_effect=RedisError("xack down"))
    with pytest.raises(RedisError):
        await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)

    await _store_key_spend(buffer, "key-new", 0.25)
    while_committed_filtered: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert while_committed_filtered[0] is not None
    assert while_committed_filtered[0]["key_list_transactions"] == {"key-new": 0.25}


@pytest.mark.asyncio
async def test_committed_marker_survives_process_crash_until_xack_succeeds(monkeypatch):
    """A new consumer reclaiming an entry committed before an XACK failure must not reapply it."""
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    original_xack: Final = cache.async_xack
    cache.async_xack = AsyncMock(side_effect=RedisError("xack down"))
    with pytest.raises(RedisError):
        await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    cache.async_xack = original_xack

    crashed_leader: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    reclaimed: Final = await crashed_leader.get_all_transactions_from_redis_buffer_pipeline()
    assert reclaimed == (None, None, None, None, None, None, None)
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()


@pytest.mark.asyncio
async def test_restore_stream_replace_failure_raises_and_keeps_pending_entries():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    original_replace: Final = cache.async_replace_stream_entries
    cache.async_replace_stream_entries = AsyncMock(side_effect=RedisError("replace down"))
    with pytest.raises(RedisError):
        await buffer.restore_transactions_to_redis(db_spend_update_transactions=drained[0])

    assert len(await _pending_stream_ids(client, _UPDATE_STREAM_KEY)) == 1

    cache.async_replace_stream_entries = original_replace
    await buffer.restore_transactions_to_redis(db_spend_update_transactions=drained[0])
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()
    retried: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert retried[0] is not None
    assert retried[0]["key_list_transactions"] == {"key-stream-1": 1.5}


@pytest.mark.asyncio
async def test_restore_stream_xadd_failure_raises_and_keeps_pending_entries():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None

    cache.async_xadd_pipeline = AsyncMock(side_effect=RedisError("xadd down"))
    with pytest.raises(RedisError):
        await buffer.restore_transactions_to_redis(
            db_spend_update_transactions=drained[0],
            replace_pending=False,
        )

    assert len(await _pending_stream_ids(client, _UPDATE_STREAM_KEY)) == 1
    await buffer.restore_transactions_to_redis(db_spend_update_transactions=drained[0])
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()


@pytest.mark.asyncio
async def test_restore_stream_attempts_all_keys_and_raises_first_error():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    original_xadd: Final = cache.async_xadd_pipeline

    async def fail_main_key(
        xadd_list: Sequence[RedisStreamAddOperation],
        max_len: int | None = None,
        group: str | None = None,
    ) -> Sequence[int]:
        if any(op["key"] == _UPDATE_STREAM_KEY for op in xadd_list):
            raise RedisError("main restore failed")
        return await original_xadd(xadd_list, max_len, group)

    cache.async_xadd_pipeline = AsyncMock(side_effect=fail_main_key)
    db_transactions: Final = cast(  # cast-ok: partial transaction payload for restore routing
        DBSpendUpdateTransactions, {"key_list_transactions": {"key1": 1.0}}
    )
    daily_transactions: Final = cast(  # cast-ok: partial daily transaction payload for restore routing
        Mapping[str, BaseDailySpendTransaction], {"user_key1": {"spend": 1.0}}
    )
    with pytest.raises(RedisError):
        await buffer.restore_transactions_to_redis(
            db_spend_update_transactions=db_transactions,
            daily_spend_update_transactions=daily_transactions,
        )

    daily_stream_key: Final = f"{REDIS_DAILY_SPEND_UPDATE_BUFFER_KEY}:stream"
    assert await client.xlen(daily_stream_key) == 1


@pytest.mark.asyncio
async def test_restore_model_performance_rollup_transactions_uses_stream_key():
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    rollups: Final = {_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=3)}

    await buffer.restore_transactions_to_redis(model_performance_rollup_transactions=rollups)

    rollup_stream_key: Final = f"{REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY}:stream"
    assert await client.xlen(rollup_stream_key) == 1
    restored: Final = await buffer.get_all_model_performance_rollup_transactions_from_redis_buffer()
    assert restored is not None
    assert restored[_ROLLUP_BUCKET_KEY]["request_count"] == 3


@pytest.mark.asyncio
async def test_restore_model_performance_rollup_transactions_uses_list_key_when_streams_disabled():
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    rollups: Final = {_ROLLUP_BUCKET_KEY: _rollup_transaction(request_count=3)}

    with patch.dict("os.environ", {"LITELLM_SPEND_BUFFER_USE_REDIS_STREAMS": "false"}):
        assert buffer.durable_streams_active() is False
        await buffer.restore_transactions_to_redis(model_performance_rollup_transactions=rollups)

    assert await _key_type(client, REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY) == b"list"
    rollup_stream_key: Final = f"{REDIS_MODEL_PERFORMANCE_ROLLUP_UPDATE_BUFFER_KEY}:stream"
    assert await _key_type(client, rollup_stream_key) == b"none"
    restored: Final = await buffer.get_all_model_performance_rollup_transactions_from_redis_buffer()
    assert restored is not None
    assert restored[_ROLLUP_BUCKET_KEY]["request_count"] == 3


@pytest.mark.asyncio
async def test_stream_xadd_gauge_reports_pending_backlog_not_history():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _DurableRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    emit = AsyncMock()
    buffer._emit_new_item_added_to_redis_buffer_event = emit
    await _store_one_key_spend(buffer)
    first: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert first[0] is not None

    emit.reset_mock()
    await _store_key_spend(buffer, "key-stream-2", 0.5)
    assert [call.kwargs["queue_size"] for call in emit.await_args_list] == [2]
    assert await client.xlen(_UPDATE_STREAM_KEY) == 2
    assert len(await _pending_stream_ids(client, _UPDATE_STREAM_KEY)) == 1

    second: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert second[0] is not None
    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    assert await client.xlen(_UPDATE_STREAM_KEY) == 0
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()

    emit.reset_mock()
    await _store_key_spend(buffer, "key-stream-3", 0.25)
    assert [call.kwargs["queue_size"] for call in emit.await_args_list] == [1]


@pytest.mark.asyncio
async def test_stream_maxlen_never_trims_pending_entries(monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_MAXLEN",
        1,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_key_spend(buffer, "key-stream-1", 1.0)
    await _store_key_spend(buffer, "key-stream-2", 2.0)
    await _store_key_spend(buffer, "key-stream-3", 3.0)

    assert await client.xlen(_UPDATE_STREAM_KEY) == 3
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None
    assert drained[0]["key_list_transactions"] == {
        "key-stream-1": 1.0,
        "key-stream-2": 2.0,
        "key-stream-3": 3.0,
    }


@pytest.mark.asyncio
async def test_deleted_stream_entry_is_acknowledged_and_not_redelivered(monkeypatch):
    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(buffer)
    drained: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert drained[0] is not None
    pending_ids: Final = await _pending_stream_ids(client, _UPDATE_STREAM_KEY)
    assert len(pending_ids) == 1
    await client.xdel(_UPDATE_STREAM_KEY, pending_ids[0])

    after_delete: Final = await buffer.get_all_transactions_from_redis_buffer_pipeline()
    assert after_delete == (None, None, None, None, None, None, None)
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()


@pytest.mark.asyncio
async def test_stream_consumer_groups_are_created_once_and_drains_are_batched():
    client: Final = FakeAsyncRedis(server=FakeServer())
    cache: Final = _RecordingStreamKeysRedisCache(client)
    buffer: Final = RedisUpdateBuffer(redis_cache=cache)
    await _store_one_key_spend(buffer)
    await buffer.get_all_transactions_from_redis_buffer_pipeline()
    await buffer.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    await _store_one_key_spend(buffer)
    await buffer.get_all_transactions_from_redis_buffer_pipeline()

    for redis_key in _PIPELINE_SPEND_BUFFER_KEYS:
        stream_key: Final = f"{redis_key}:stream"
        assert cache.recorded_stream_calls.count(("ensure_group", stream_key)) == 1


@pytest.mark.asyncio
async def test_xautoclaim_unsupported_error_falls_back_to_xpending_and_xclaim(monkeypatch):
    from redis.exceptions import ResponseError

    monkeypatch.setattr(
        "litellm.proxy.db.db_transaction_queue.redis_update_buffer.REDIS_SPEND_UPDATE_STREAM_CLAIM_IDLE_MS",
        0,
    )
    client: Final = FakeAsyncRedis(server=FakeServer())
    crashed: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    await _store_one_key_spend(crashed)
    first: Final = await crashed.get_all_transactions_from_redis_buffer_pipeline()
    assert first[0] is not None

    cache: Final = _DurableRedisCache(client)
    original_pipeline = cache.async_xautoclaim_pipeline

    async def unsupported_pipeline(
        requests: Sequence[RedisStreamClaimRequest],
    ) -> tuple[RedisStreamReadResult | BaseException, ...]:
        _ = await original_pipeline(requests)
        return tuple(ResponseError("ERR unknown subcommand 'XAUTOCLAIM'") for _request in requests)

    cache.async_xautoclaim_pipeline = unsupported_pipeline  # mutable-ok: test override for server refusal
    new_leader: Final = RedisUpdateBuffer(redis_cache=cache)
    reclaimed: Final = await new_leader.get_all_transactions_from_redis_buffer_pipeline()
    assert reclaimed[0] is not None
    assert reclaimed[0]["key_list_transactions"] == {"key-stream-1": 1.5}
    await new_leader.ack_spend_buffer_entries(REDIS_UPDATE_BUFFER_KEY)
    assert await _pending_stream_ids(client, _UPDATE_STREAM_KEY) == ()


@pytest.mark.asyncio
async def test_stream_key_type_mismatch_raises_instead_of_being_swallowed():
    from redis.exceptions import ResponseError

    client: Final = FakeAsyncRedis(server=FakeServer())
    await client.set(_UPDATE_STREAM_KEY, "not-a-stream")
    buffer: Final = RedisUpdateBuffer(redis_cache=_DurableRedisCache(client))
    with pytest.raises(ResponseError, match="WRONGTYPE"):
        await buffer.get_all_transactions_from_redis_buffer_pipeline()
