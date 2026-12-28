import asyncio
import gc
import math
import sys
import time
import types
from collections.abc import Iterator
from datetime import timedelta
from typing import Final, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import litellm
from litellm._service_logger import ServiceLogging
from litellm.caching.redis_cache import RedisCache, RedisCircuitBreakerOpenError
from litellm.types.caching import RedisStreamAddOperation


@pytest.fixture
def redis_no_ping():
    """Patch RedisCache initialization to prevent async ping tasks from being created"""
    with patch("asyncio.get_running_loop") as mock_get_loop:
        # Either raise an exception or return a mock that will handle the task creation
        mock_get_loop.side_effect = RuntimeError("No running event loop")
        yield


@pytest.fixture
def sync_batch_redis_cache(redis_no_ping):
    with patch(  # test-quality-ok: RedisCache.__init__ builds its client eagerly, with no injection point
        "litellm._redis.get_redis_client", return_value=MagicMock()
    ) as get_client:
        cache = RedisCache(host="127.0.0.1", port=6379)
        cache.redis_client.mget.side_effect = OSError("redis unavailable")
        get_client.assert_called_once()
        yield cache


@pytest.mark.parametrize(
    ("namespace", "key", "expected"),
    [
        ("litellm", "litellm_spend_update_buffer", "litellm:litellm_spend_update_buffer"),
        ("litellm", "litellm_config:param:general_settings", "litellm:litellm_config:param:general_settings"),
        ("litellm", "litellm:3997c4abcdef", "litellm:3997c4abcdef"),
        ("litellm", "spend:key:3997c4abcdef", "litellm:spend:key:3997c4abcdef"),
        (None, "litellm_spend_update_buffer", "litellm_spend_update_buffer"),
        ("", "litellm_spend_update_buffer", "litellm_spend_update_buffer"),
    ],
)
def test_check_and_fix_namespace_prefixes_keys_sharing_the_namespace_prefix(
    namespace, key, expected, monkeypatch, redis_no_ping
):
    """A key whose name merely begins with the namespace string (e.g.
    litellm_spend_update_buffer under namespace "litellm") is not namespaced
    yet and must still get the "namespace:" prefix; only a key already carrying
    the delimited prefix is left alone. Without this, spend update buffers and
    litellm_config:param:* keys reach Redis unprefixed and NOPERM under an ACL
    scoped to the namespace pattern."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    assert redis_cache.check_and_fix_namespace(key=key) == expected


@pytest.mark.parametrize("namespace", [None, "litellm"])
@pytest.mark.asyncio
async def test_async_delete_cache_applies_namespace(namespace, monkeypatch, redis_no_ping):
    """async_delete_cache must prefix keys with the namespace, matching every
    other cache operation. Without this, Redis NOPERM errors occur when an
    ACL restricts DEL to the litellm:* pattern."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()

    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.async_delete_cache(key="3997c4abcdef")

    expected_key = "litellm:3997c4abcdef" if namespace else "3997c4abcdef"
    mock_redis_instance.delete.assert_awaited_once_with(expected_key)


@pytest.mark.parametrize("namespace", [None, "litellm"])
def test_delete_cache_applies_namespace(namespace, monkeypatch, redis_no_ping):
    """delete_cache must prefix keys with the namespace, matching every other
    cache operation."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_client = MagicMock()
    redis_cache.redis_client = mock_redis_client

    redis_cache.delete_cache(key="3997c4abcdef")

    expected_key = "litellm:3997c4abcdef" if namespace else "3997c4abcdef"
    mock_redis_client.delete.assert_called_once_with(expected_key)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redis_config",
    [
        pytest.param({"host": "my-fake-host"}, id="host_port"),
        pytest.param({"url": "redis://my-fake-host:6379"}, id="url"),
    ],
)
async def test_redis_client_init_with_socket_timeout(monkeypatch, redis_no_ping, redis_config):
    """socket_timeout has to reach the connection however Redis was configured.

    A url config used to drop every connection kwarg, so redis-py was left with
    socket_timeout (and socket_connect_timeout, which falls back to it) unset. A
    Redis host that drops packets instead of refusing them then blocks each caller
    indefinitely, and the circuit breaker never trips because no call ever returns.
    """
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_HOST", raising=False)
    redis_cache = RedisCache(socket_timeout=1.0, **redis_config)
    assert redis_cache.redis_kwargs["socket_timeout"] == 1.0
    client = redis_cache.init_async_client()
    assert client is not None
    assert client.connection_pool.connection_kwargs["socket_timeout"] == 1.0


class _ClosableAsyncClient:
    def __init__(self) -> None:
        self.closed = False

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_redis_async_client_is_cached_for_worker_lifetime_and_closed_after_eviction(monkeypatch):
    from litellm.caching.evicted_client_closer import EvictedClientCloser
    from litellm.caching.llm_caching_handler import LLMClientCache

    client = _ClosableAsyncClient()
    pool = MagicMock()
    client_cache = LLMClientCache(
        max_size_in_memory=1,
        evicted_client_closer=EvictedClientCloser(grace_seconds=0),
    )
    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", client_cache)
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")

    with (
        patch("litellm._redis.get_redis_client", return_value=MagicMock()),
        patch("litellm._redis.get_redis_connection_pool", return_value=pool),
        patch("litellm._redis.get_redis_async_client", return_value=client) as get_async_client,
    ):
        redis_cache = RedisCache()
        assert redis_cache.init_async_client() is client
        assert redis_cache.init_async_client() is client

    get_async_client.assert_called_once()
    (ttl_expiry,) = client_cache.ttl_dict.values()
    assert math.isinf(ttl_expiry)

    client_cache.set_cache("other", object(), loop_bound=False, ttl=1)
    await asyncio.sleep(0.05)
    assert client.closed is True


@pytest.mark.asyncio
async def test_lua_script_executor_is_cached_for_worker_lifetime(monkeypatch):
    from litellm.caching.llm_caching_handler import LLMClientCache

    client_cache = LLMClientCache(max_size_in_memory=10)
    monkeypatch.setattr(litellm, "in_memory_llm_clients_cache", client_cache)
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")

    registered_script = AsyncMock(return_value="ok")
    mock_client = MagicMock()
    mock_client.register_script = MagicMock(return_value=registered_script)
    with (
        patch("litellm._redis.get_redis_client", return_value=MagicMock()),
        patch.object(RedisCache, "_setup_health_pings"),
    ):
        redis_cache = RedisCache()
        with patch.object(redis_cache, "init_async_client", return_value=mock_client):
            script = redis_cache.async_register_script("return 'worker lifetime'")
            assert await script(keys=["k"], args=[1]) == "ok"
            assert await script(keys=["k"], args=[1]) == "ok"

    mock_client.register_script.assert_called_once_with("return 'worker lifetime'")
    (ttl_expiry,) = client_cache.ttl_dict.values()
    assert math.isinf(ttl_expiry)


def test_lua_script_sha1_caches_by_source(monkeypatch):
    from litellm.caching import redis_cache as redis_cache_module

    redis_cache_module.lua_script_sha1.cache_clear()
    real_sha1 = redis_cache_module.hashlib.sha1
    calls = 0

    def counting_sha1(data: bytes):
        nonlocal calls
        calls += 1
        return real_sha1(data)

    monkeypatch.setattr(redis_cache_module.hashlib, "sha1", counting_sha1)
    try:
        first = redis_cache_module.lua_script_sha1("return 1")
        assert redis_cache_module.lua_script_sha1("return 1") == first
        assert redis_cache_module.lua_script_sha1("return 2") != first
    finally:
        redis_cache_module.lua_script_sha1.cache_clear()
    assert calls == 2


@pytest.mark.asyncio
async def test_async_cache_call_skips_service_telemetry_without_callbacks(monkeypatch):
    from litellm.caching import redis_cache as redis_cache_module

    monkeypatch.setattr(litellm, "service_callback", [])
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    fake_client = AsyncMock()
    fake_client.get = AsyncMock(return_value=None)

    def _boom(*args, **kwargs):
        raise AssertionError("disabled telemetry must not walk the call stack or schedule a task")

    with (
        patch("litellm._redis.get_redis_client", return_value=MagicMock()),
        patch.object(RedisCache, "_setup_health_pings"),
    ):
        redis_cache = RedisCache()
        redis_cache.service_logger_obj = ServiceLogging()
        monkeypatch.setattr(redis_cache_module, "_get_call_stack_info", _boom)
        monkeypatch.setattr(redis_cache_module.asyncio, "create_task", _boom)
        with patch.object(redis_cache, "init_async_client", return_value=fake_client):
            assert await redis_cache.async_get_cache("k") is None


@pytest.mark.asyncio
async def test_async_cache_call_emits_service_event_when_callback_configured(monkeypatch):
    monkeypatch.setattr(litellm, "service_callback", [object()])
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    fake_client = AsyncMock()
    fake_client.get = AsyncMock(return_value=None)
    events: list[dict[str, object]] = []

    async def record(**kwargs: object) -> None:
        events.append(kwargs)

    with (
        patch("litellm._redis.get_redis_client", return_value=MagicMock()),
        patch.object(RedisCache, "_setup_health_pings"),
    ):
        redis_cache = RedisCache()
        service_logger = redis_cache.service_logger_obj
        service_logger.async_service_success_hook = record  # pyright: ignore[reportAttributeAccessIssue]  # fake
        with patch.object(redis_cache, "init_async_client", return_value=fake_client):
            assert await redis_cache.async_get_cache("k") is None
    await asyncio.gather(*(t for t in asyncio.all_tasks() if t is not asyncio.current_task()))

    (event,) = events
    assert event["call_type"] == "async_get_cache"
    assert event["caller"] == "test_async_cache_call_emits_service_event_when_callback_configured"


@pytest.mark.asyncio
async def test_handle_lpop_count_for_older_redis_versions(monkeypatch):
    """Test the helper method that handles LPOP with count for Redis versions < 7.0"""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    # Create RedisCache instance
    redis_cache = RedisCache()

    # Create a mock pipeline
    mock_pipeline = AsyncMock()
    # Set up execute to return different values each time
    mock_pipeline.execute.side_effect = [
        [b"value1"],  # First execute returns first value
        [b"value2"],  # Second execute returns second value
    ]

    # Test the helper method
    result = await redis_cache.handle_lpop_count_for_older_redis_versions(pipe=mock_pipeline, key="test_key", count=2)

    # Verify results
    assert result == [b"value1", b"value2"]
    assert mock_pipeline.lpop.call_count == 2
    assert mock_pipeline.execute.call_count == 2


@pytest.mark.asyncio
async def test_async_rpush_pipeline_empty_list_returns_empty(monkeypatch, redis_no_ping):
    """Empty rpush_list should return empty list without touching Redis"""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache()

    mock_redis_instance = AsyncMock()

    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        result = await redis_cache.async_rpush_pipeline(rpush_list=[])

    assert result == ()
    mock_redis_instance.pipeline.assert_not_called()


@pytest.mark.asyncio
async def test_async_lpop_pipeline_empty_list(monkeypatch, redis_no_ping):
    """Empty lpop_list should return no outcomes without touching Redis"""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache()

    mock_redis_instance = AsyncMock()

    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        result = await redis_cache.async_lpop_pipeline(lpop_list=[])

    assert result == ()
    mock_redis_instance.pipeline.assert_not_called()


# LIT-3374: the namespace must be applied uniformly across every key-taking
# Redis operation, not just get/set/increment. Before the fix these paths wrote
# or read raw keys, so with a namespace configured the prefixed keys other
# operations created were silently missed.


@pytest.mark.parametrize(
    "namespace, raw_keys, expected_keys",
    [
        (None, ["{k:v}:tokens", "{k:v}:requests"], ["{k:v}:tokens", "{k:v}:requests"]),
        (
            "litellm_sandbox",
            ["{k:v}:tokens", "{k:v}:requests"],
            ["litellm_sandbox:{k:v}:tokens", "litellm_sandbox:{k:v}:requests"],
        ),
    ],
)
@pytest.mark.asyncio
async def test_async_register_script_namespaces_keys(namespace, raw_keys, expected_keys, monkeypatch, redis_no_ping):
    """The callable returned by async_register_script (used by the rate limiter
    Lua scripts, pod-lock release, and budget limiters) must namespace every key
    it is invoked with. The hash tag is preserved so cluster slotting is intact."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)

    registered_script = AsyncMock(return_value="ok")
    mock_redis_instance = MagicMock()
    mock_redis_instance.register_script = MagicMock(return_value=registered_script)

    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        script = redis_cache.async_register_script("return 1")
        result = await script(keys=raw_keys, args=[60])

    assert result == "ok"
    registered_script.assert_awaited_once_with(keys=tuple(expected_keys), args=[60], client=None)


# LIT-3298: rate limits tripped at ~40M instead of 80M. async_register_script
# registered the Lua script once at startup and stored the object on the
# limiter, so a request running on a different event loop awaited a script bound
# to the startup loop's connection -> "got Future attached to a different loop".
# The limiter then fell back to a pipeline that reset the window TTL, so two
# minutes of tokens piled into one window. The script must instead be registered
# lazily against the calling loop's client and cached per loop.


@pytest.mark.parametrize("namespace", [None, "litellm_sandbox"])
def test_async_register_script_binds_per_event_loop(namespace, monkeypatch):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)

    clients_built = []

    def make_client():
        client = MagicMock()
        client.register_script = MagicMock(return_value=AsyncMock(return_value="ok"))
        clients_built.append(client)
        return client

    unique_script = "return 'lit3298'"

    with patch.object(redis_cache, "init_async_client", side_effect=make_client):
        script = redis_cache.async_register_script(unique_script)

        # Registration is deferred: no client is touched until the script runs.
        assert clients_built == []

        # Two loops kept alive at once so their ids can't be recycled into one
        # cache key. The buggy version reuses the first loop's bound object.
        loop_a = asyncio.new_event_loop()
        loop_b = asyncio.new_event_loop()
        try:
            result_a = loop_a.run_until_complete(script(keys=["{k:v}:tokens"], args=[60]))
            result_b = loop_b.run_until_complete(script(keys=["{k:v}:tokens"], args=[60]))
        finally:
            loop_a.close()
            loop_b.close()

    assert result_a == "ok"
    assert result_b == "ok"
    assert len(clients_built) == 2
    for client in clients_built:
        client.register_script.assert_called_once_with(unique_script)


@pytest.mark.asyncio
async def test_async_register_script_not_shared_across_namespaces(monkeypatch, redis_no_ping):
    """Two caches with different namespaces registering the SAME script must
    each run against their own client and key prefix. A content-only executor
    cache would let the second cache reuse the first's executor and namespace."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    cache_a = RedisCache(namespace="ns_a")
    cache_b = RedisCache(namespace="ns_b")

    reg_a = AsyncMock(return_value="a")
    client_a = MagicMock()
    client_a.register_script = MagicMock(return_value=reg_a)
    reg_b = AsyncMock(return_value="b")
    client_b = MagicMock()
    client_b.register_script = MagicMock(return_value=reg_b)

    same_script = "return redis.call('GET', KEYS[1])"
    with (
        patch.object(cache_a, "init_async_client", return_value=client_a),
        patch.object(cache_b, "init_async_client", return_value=client_b),
    ):
        script_a = cache_a.async_register_script(same_script)
        script_b = cache_b.async_register_script(same_script)
        result_a = await script_a(keys=["k"], args=[])
        result_b = await script_b(keys=["k"], args=[])

    assert (result_a, result_b) == ("a", "b")
    reg_a.assert_awaited_once_with(keys=("ns_a:k",), args=[], client=None)
    reg_b.assert_awaited_once_with(keys=("ns_b:k",), args=[], client=None)


@pytest.mark.asyncio
async def test_async_register_script_cluster_path_uses_evalsha(monkeypatch, redis_no_ping):
    """Redis Cluster exposes script_load/evalsha rather than register_script.
    The script is loaded once and invoked via evalsha with namespaced keys."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")

    cluster_client = MagicMock(spec=["script_load", "evalsha"])
    cluster_client.script_load = MagicMock(return_value="sha123")
    cluster_client.evalsha = AsyncMock(return_value="cluster-ok")

    with patch.object(redis_cache, "init_async_client", return_value=cluster_client):
        script = redis_cache.async_register_script("return 'cluster'")
        result = await script(keys=["{k:v}:tokens"], args=[5, 60])

    assert result == "cluster-ok"
    cluster_client.script_load.assert_called_once_with("return 'cluster'")
    cluster_client.evalsha.assert_awaited_once_with("sha123", 1, "ns:{k:v}:tokens", 5, 60)


@pytest.mark.asyncio
async def test_async_register_script_raises_for_unsupported_client(monkeypatch, redis_no_ping):
    """A client exposing neither register_script nor script_load fails loudly
    rather than silently returning a no-op callable."""
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache()
    bad_client = MagicMock(spec=[])

    with patch.object(redis_cache, "init_async_client", return_value=bad_client):
        script = redis_cache.async_register_script("return 'x'")
        with pytest.raises(ValueError, match="does not support Lua script"):
            await script(keys=["k"], args=[1])


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
@pytest.mark.asyncio
async def test_async_delete_cache_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.async_delete_cache("k")
    mock_redis_instance.delete.assert_awaited_once_with(expected)


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
@pytest.mark.asyncio
async def test_delete_cache_keys_namespaces_keys(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.delete_cache_keys(["k"])
    mock_redis_instance.delete.assert_awaited_once_with(expected)


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
@pytest.mark.asyncio
async def test_async_get_ttl_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()
    mock_redis_instance.ttl = AsyncMock(return_value=42)
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        ttl = await redis_cache.async_get_ttl("k")
    assert ttl == 42
    mock_redis_instance.ttl.assert_awaited_once_with(expected)


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
@pytest.mark.asyncio
async def test_async_lpop_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()
    mock_redis_instance.lpop = AsyncMock(return_value=b"value")
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.async_lpop(key="k")
    mock_redis_instance.lpop.assert_awaited_once_with(expected, None)


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
@pytest.mark.asyncio
async def test_async_rpush_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_redis_instance = AsyncMock()
    mock_redis_instance.rpush = AsyncMock(return_value=1)
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.async_rpush("k", ["v"])
    mock_redis_instance.rpush.assert_awaited_once_with(expected, "v")


@pytest.mark.parametrize("namespace, expected_match", [(None, "k*"), ("ns", "ns:k*")])
@pytest.mark.asyncio
async def test_async_scan_iter_namespaces_pattern(namespace, expected_match, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)

    captured = {}

    def scan_iter(match, count):
        captured["match"] = match

        async def gen():
            for _ in ():
                yield _

        return gen()

    mock_redis_instance = MagicMock()
    mock_redis_instance.scan_iter = scan_iter
    with patch.object(redis_cache, "init_async_client", return_value=mock_redis_instance):
        await redis_cache.async_scan_iter(pattern="k")
    assert captured["match"] == expected_match


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
def test_increment_cache_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_client = MagicMock()
    mock_client.incr.return_value = 5
    mock_client.ttl.return_value = 100
    redis_cache.redis_client = mock_client
    redis_cache.increment_cache(key="k", value=1)
    mock_client.incr.assert_called_once_with(name=expected, amount=1)


@pytest.mark.parametrize("namespace, expected", [(None, "k"), ("ns", "ns:k")])
def test_delete_cache_namespaces_key(namespace, expected, monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace=namespace)
    mock_client = MagicMock()
    redis_cache.redis_client = mock_client
    redis_cache.delete_cache(key="k")
    mock_client.delete.assert_called_once_with(expected)


def _closed_port() -> int:
    """A port with nothing listening, so Redis calls fail fast and deterministically."""
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call_method",
    [
        pytest.param(lambda c: c.async_get_cache("lit4930"), id="async_get_cache"),
        pytest.param(lambda c: c.async_batch_get_cache(["lit4930"]), id="async_batch_get_cache"),
        pytest.param(lambda c: c.async_set_cache("lit4930", "v"), id="async_set_cache"),
        pytest.param(lambda c: c.async_get_ttl("lit4930"), id="async_get_ttl"),
    ],
)
async def test_circuit_breaker_opens_when_method_swallows_redis_failure(call_method):
    """A guarded method that swallows its own Redis error must still count as a failure.

    These methods catch connection errors and return a default so callers degrade instead
    of failing, which is correct. But that returns cleanly through the circuit breaker
    guard, and counting it as a success reset the failure streak on every call, so the
    breaker could never open. An unreachable Redis then stayed in the pool and every
    request kept paying the full socket timeout on it.
    """
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    cache = await asyncio.to_thread(RedisCache, host="127.0.0.1", port=_closed_port(), socket_timeout=0.5)

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        await call_method(cache)

    with pytest.raises(Exception, match="circuit breaker is open"):
        await call_method(cache)


def test_circuit_breaker_open_makes_sync_batch_get_cache_fast_fail(sync_batch_redis_cache, caplog):
    """Once the breaker is open the sync batch read refuses with the typed error instead of a miss.

    Swallowing the refusal into `{}` made every sync batch read on an open breaker emit an ERROR
    log and a service failure event per call, and the DualCache caller could not tell the
    refusal from a dead Redis, so it dropped its in-memory hits too.
    """
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        assert sync_batch_redis_cache.batch_get_cache(key_list=["lit6729"]) == {}

    caplog.clear()
    with caplog.at_level("INFO"):
        with pytest.raises(RedisCircuitBreakerOpenError):
            sync_batch_redis_cache.batch_get_cache(key_list=["lit6729"])
    sync_batch_redis_cache.redis_client.mget.assert_called()
    assert caplog.records == []


def test_sync_get_cache_failure_feeds_the_breaker_and_logs_a_well_formed_record(sync_batch_redis_cache, caplog):
    """The sync get path swallowed its Redis error without recording it, and its log call was malformed.

    `verbose_logger.error("...: ", e)` passes the exception as a format argument to a message
    with no placeholder, so the record carried no error text. Nothing fed the breaker either,
    so a dead Redis read through this path never opened it.
    """
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    sync_batch_redis_cache.redis_client.get.side_effect = OSError("redis unavailable")

    with caplog.at_level("ERROR"):
        for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
            assert sync_batch_redis_cache.get_cache("lit7468") is None

    assert all("redis unavailable" in record.getMessage() for record in caplog.records)
    assert len(caplog.records) == REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD
    assert sync_batch_redis_cache._circuit_breaker.is_open() is True
    with pytest.raises(RedisCircuitBreakerOpenError):
        sync_batch_redis_cache.get_cache("lit7468")


def test_batch_get_counts_raises_where_batch_get_cache_reports_a_miss(sync_batch_redis_cache):
    """A caller that must fall back when Redis is unreachable needs the failure, not zeros.

    The batch read answers a dead Redis with an empty dict, which a counting caller cannot tell
    apart from "every counter is unset". Least-busy routing read that as an idle deployment and
    kept sending traffic to it instead of falling back to this worker's own in-flight counts.
    """
    assert sync_batch_redis_cache.batch_get_cache(key_list=["lit7039"]) == {}

    with pytest.raises(OSError, match="redis unavailable"):
        sync_batch_redis_cache.batch_get_counts(["lit7039"])


@pytest.mark.asyncio
async def test_async_batch_get_counts_raises_where_async_batch_get_cache_reports_a_miss(redis_no_ping: None):
    """Async twin: the async batch read hides the same failure behind an empty dict."""
    failing_client = AsyncMock()
    failing_client.mget.side_effect = OSError("redis unavailable")
    with patch(  # test-quality-ok: RedisCache.__init__ builds its client eagerly, with no injection point
        "litellm._redis.get_redis_client", return_value=MagicMock()
    ):
        cache = RedisCache(host="127.0.0.1", port=6379)

    with patch.object(cache, "init_async_client", return_value=failing_client):
        assert await cache.async_batch_get_cache(key_list=["lit7039"]) == {}

        with pytest.raises(OSError, match="redis unavailable"):
            await cache.async_batch_get_counts(["lit7039"])


@pytest.mark.parametrize("stored", [b"3", "3"])
def test_batch_get_counts_reads_counters_in_order_and_keeps_unset_keys_apart(stored, redis_no_ping: None):
    """Counters come back positionally, so an unset key has to stay a hole rather than shift the
    rest of the row onto the wrong deployments, and a count has to survive whether the client
    hands it back as bytes or as text."""
    with patch(  # test-quality-ok: RedisCache.__init__ builds its client eagerly, with no injection point
        "litellm._redis.get_redis_client", return_value=MagicMock()
    ):
        cache = RedisCache(host="127.0.0.1", port=6379)
    cache.redis_client.mget.return_value = [stored, None, b"0"]

    assert cache.batch_get_counts(["dep-a", "dep-b", "dep-c"]) == (3, None, 0)


@pytest.fixture
def sync_batch_cache_with_service_logger(redis_no_ping: None) -> Iterator[tuple[RedisCache, ServiceLogging]]:
    service_logger = ServiceLogging(mock_testing=True)
    failing_client = MagicMock()
    failing_client.mget.side_effect = OSError("redis unavailable")
    with patch(  # test-quality-ok: RedisCache.__init__ builds its client eagerly, with no injection point
        "litellm._redis.get_redis_client", return_value=failing_client
    ):
        cache = RedisCache(host="127.0.0.1", port=6379, service_logger_obj=service_logger)
    yield cache, service_logger


@pytest.mark.asyncio
async def test_sync_batch_get_cache_reports_a_failed_read_from_a_running_loop(
    sync_batch_cache_with_service_logger: tuple[RedisCache, ServiceLogging],
):
    """A swallowed Redis failure must still be reported as a service failure event.

    The routing strategies call this blocking read from inside the request's event loop,
    and the read hides the Redis error by returning an empty dict. Without an emitted
    failure event, litellm_redis_failed_requests_total stops moving during a Redis
    outage while the success path keeps reporting, so the dashboards read healthy.
    """
    cache, service_logger = sync_batch_cache_with_service_logger
    tasks_before_read = asyncio.all_tasks()

    assert cache.batch_get_cache(key_list=["lit6729"]) == {}
    await asyncio.wait_for(asyncio.gather(*(asyncio.all_tasks() - tasks_before_read)), timeout=5)

    assert service_logger.mock_testing_sync_failure_hook == 1
    assert service_logger.mock_testing_async_failure_hook == 1


def test_sync_batch_get_cache_reports_a_failed_read_from_a_worker_thread(
    sync_batch_cache_with_service_logger: tuple[RedisCache, ServiceLogging],
):
    """The same report must reach the async hook when the caller has no event loop at all."""
    from concurrent.futures import ThreadPoolExecutor

    cache, service_logger = sync_batch_cache_with_service_logger

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(cache.batch_get_cache, key_list=["lit6729"]).result() == {}

    assert service_logger.mock_testing_async_failure_hook == 1


def test_sync_batch_get_cache_reports_a_failed_read_on_an_idle_event_loop(
    sync_batch_cache_with_service_logger: tuple[RedisCache, ServiceLogging],
):
    """The report must also go out when the caller holds an open loop that is not running."""
    cache, service_logger = sync_batch_cache_with_service_logger
    loop = asyncio.new_event_loop()
    try:
        asyncio.set_event_loop(loop)
        assert cache.batch_get_cache(key_list=["lit6729"]) == {}
    finally:
        asyncio.set_event_loop(None)
        loop.close()

    assert service_logger.mock_testing_async_failure_hook == 1


def test_sync_batch_get_cache_survives_a_service_callback_that_raises(
    sync_batch_cache_with_service_logger: tuple[RedisCache, ServiceLogging],
    monkeypatch: pytest.MonkeyPatch,
):
    """A failing service callback must not replace the swallowed Redis failure.

    A misconfigured callback raises while emitting (a datadog callback with no
    DD_API_KEY raises at construction), and the failure event is emitted from inside
    the except block that swallows the Redis error. If that exception escapes, a Redis
    outage surfaces to routing as a callback error and the circuit breaker never
    records the failed read.
    """
    from concurrent.futures import ThreadPoolExecutor

    import litellm
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    cache, service_logger = sync_batch_cache_with_service_logger
    monkeypatch.setattr(litellm, "service_callback", ["prometheus_system"])
    monkeypatch.setattr(
        service_logger,
        "init_prometheus_services_logger_if_none",
        AsyncMock(side_effect=Exception("callback is misconfigured")),
    )

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(cache.batch_get_cache, key_list=["lit6729"]).result() == {}

    with pytest.raises(RedisCircuitBreakerOpenError):
        cache.batch_get_cache(key_list=["lit6729"])


def test_call_stack_info_skips_breaker_guard_frames():
    """Guarded methods must still report their real callers in service-log call_type.

    The breaker guards put their own frames between a method body and its caller, so
    without skipping them every guarded method logged the guard machinery instead of
    who actually issued the Redis call.
    """
    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        _get_call_stack_info,
        _redis_circuit_breaker_guard_sync,
    )

    class Guarded:
        _circuit_breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)

        @_redis_circuit_breaker_guard_sync
        def probe(self):
            return _get_call_stack_info()

    def caller_one():
        return Guarded().probe()

    def caller_two():
        return caller_one()

    assert caller_two() == "caller_one <- caller_two"


@pytest.mark.parametrize("num_frames", [0, 1, 2, -1])
def test_call_stack_info_does_not_retain_caller_payload(num_frames: int) -> None:
    from litellm.caching.redis_cache import _get_call_stack_info

    def cache_method(_payload: object) -> str:
        return _get_call_stack_info(num_frames)

    payload: Final = object()
    references_before: Final = sys.getrefcount(payload)
    cache_method(payload)
    assert sys.getrefcount(payload) == references_before


def test_call_stack_info_skips_guard_frames_when_deployed_without_sources(monkeypatch):
    """Guard-frame skipping must survive a bytecode-only deployment.

    Shipping `.pyc` files without their `.py` sources leaves the module's `__file__` pointing
    at the compiled file while every frame still carries the compile-time source path, so a
    check comparing those two paths stops skipping and the service log then names the guard
    machinery instead of the real caller.
    """
    from litellm.caching import redis_cache as redis_cache_module
    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        _get_call_stack_info,
        _redis_circuit_breaker_guard_sync,
    )

    monkeypatch.setattr(redis_cache_module, "__file__", redis_cache_module.__file__ + "c")

    class Guarded:
        _circuit_breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)

        @_redis_circuit_breaker_guard_sync
        def probe(self):
            return _get_call_stack_info()

    def caller_one():
        return Guarded().probe()

    def caller_two():
        return caller_one()

    assert caller_two() == "caller_one <- caller_two"


@pytest.mark.asyncio
async def test_circuit_breaker_success_still_resets_the_failure_streak():
    """A reachable Redis must keep the breaker closed, however many earlier calls failed.

    The guard now records success only when nothing failed while the method ran, so this
    pins the other half of that contract: a call that genuinely reaches Redis has to clear
    the streak, or a healthy Redis would eventually be evicted from the pool.
    """
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    cache = await asyncio.to_thread(RedisCache, host="127.0.0.1", port=_closed_port(), socket_timeout=0.5)

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD - 1):
        await cache.async_get_cache("lit4930")
    assert cache._circuit_breaker.is_open() is False

    reachable_redis = AsyncMock()
    reachable_redis.get.return_value = None
    with patch.object(cache, "init_async_client", return_value=reachable_redis):
        await cache.async_get_cache("lit4930")

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD - 1):
        await cache.async_get_cache("lit4930")

    assert cache._circuit_breaker.is_open() is False, "one success must clear the streak"


@pytest.mark.asyncio
async def test_circuit_breaker_covers_lua_script_execution():
    """Lua script execution must feed the breaker like every other Redis call.

    The v3 rate limiter issues all of its Redis traffic through async_register_script, so
    leaving that path unguarded meant the coordination calls during an outage never
    counted toward taking Redis out of the pool and kept paying a full socket timeout
    each, which is the traffic the outage hurts most.
    """
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD

    cache = await asyncio.to_thread(RedisCache, host="127.0.0.1", port=_closed_port(), socket_timeout=0.5)
    run_script = cache.async_register_script("return 1")

    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        with pytest.raises(RedisConnectionError):
            await run_script(keys=["lit4930"], args=[1])

    with pytest.raises(Exception, match="circuit breaker is open"):
        await run_script(keys=["lit4930"], args=[1])


@pytest.mark.asyncio
async def test_concurrent_success_is_not_cancelled_by_another_calls_failure():
    """One caller's failure must not discard a different caller's success.

    A breaker is shared by every concurrent caller, so tracking "did this call fail" on the
    breaker itself cannot tell my failure from someone else's. A Redis that is still
    answering would then be evicted from the pool by unrelated in-flight failures, which is
    the opposite of the outage this guard exists to handle.
    """
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        _record_swallowed_redis_failure,
        _run_under_circuit_breaker,
    )

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)

    # The failure has to land after both calls are already in flight, which is the only
    # ordering where a shared counter confuses the two. Failing before the healthy call
    # starts would leave its snapshot correct and prove nothing.
    async def run_one_round() -> None:
        healthy_call_in_flight = asyncio.Event()
        failure_recorded = asyncio.Event()

        async def swallows_a_failure() -> None:
            await asyncio.wait_for(healthy_call_in_flight.wait(), timeout=5)
            _record_swallowed_redis_failure(breaker, RedisConnectionError("redis unreachable"))
            failure_recorded.set()

        async def succeeds_while_the_other_fails() -> str:
            healthy_call_in_flight.set()
            await asyncio.wait_for(failure_recorded.wait(), timeout=5)
            return "ok"

        await asyncio.gather(
            _run_under_circuit_breaker(breaker, "failing", swallows_a_failure),
            _run_under_circuit_breaker(breaker, "healthy", succeeds_while_the_other_fails),
        )

    rounds = breaker.failure_threshold + 1
    for _ in range(rounds):
        await run_one_round()

    assert breaker._failure_count < breaker.failure_threshold, "the healthy call must clear the streak"
    assert breaker.is_open() is False, "a Redis answering every round must stay in the pool"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error, opens_breaker",
    [
        pytest.param("ConnectionError", True, id="connection_refused_is_unhealthy"),
        pytest.param("TimeoutError", False, id="timeout_burst_is_ambiguous"),
        pytest.param("BusyLoadingError", True, id="loading_is_unhealthy"),
        pytest.param("ResponseError", False, id="wrong_type_command_is_not"),
        pytest.param("DataError", False, id="bad_data_is_not"),
    ],
)
async def test_only_connectivity_failures_open_the_breaker(error, opens_breaker):
    """Command and data errors must not count against Redis health.

    They say nothing about connectivity, and a caller able to provoke them (an INCR against
    a non-numeric value, say) could otherwise trip the shared breaker on demand and drop
    rate limiting to per-process counters, which spreading traffic across replicas outruns.

    A rapid burst of timeouts is ambiguous too: the async timeout includes event-loop
    scheduling delay, so a loop stall times out every queued call at once against a
    healthy Redis. It must not open the breaker until the streak spans a minimum duration.
    """
    import redis.exceptions

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    raised = getattr(redis.exceptions, error)("boom")

    async def failing_call():
        raise raised

    for _ in range(breaker.failure_threshold):
        with pytest.raises(type(raised)):
            await _run_under_circuit_breaker(breaker, "op", failing_call)

    with pytest.raises(Exception, match="circuit breaker is open" if opens_breaker else "boom"):
        await _run_under_circuit_breaker(breaker, "op", failing_call)

    assert breaker.is_open() is opens_breaker


@pytest.mark.asyncio
async def test_event_loop_stall_timeout_burst_keeps_breaker_closed():
    """One blocking stall of the worker event loop must not trip the breaker.

    Every operation already waiting on the loop times out together when the loop resumes,
    so a purely consecutive threshold is satisfied instantly even though the Redis on the
    other end (here an in-process fake that answers immediately) is healthy.

    The fake checks its own client deadline against the clock, the way a client library
    does, rather than wrapping the call in asyncio.wait_for: before 3.12 wait_for returns
    the inner result when the inner future also completed during the stall, so the burst
    never materialises and the test cannot exercise the duration gate.
    """
    import time as time_mod

    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=5.0)

    async def healthy_redis_call_with_client_timeout():
        deadline = time_mod.monotonic() + 0.05
        await asyncio.sleep(0.001)
        if time_mod.monotonic() > deadline:
            raise RedisTimeoutError("read timed out")
        return "ok"

    async def stall_the_loop():
        await asyncio.sleep(0)
        time_mod.sleep(0.2)

    results = await asyncio.gather(
        *(_run_under_circuit_breaker(breaker, "op", healthy_redis_call_with_client_timeout) for _ in range(8)),
        stall_the_loop(),
        return_exceptions=True,
    )
    timeouts = [r for r in results if isinstance(r, RedisTimeoutError)]
    assert len(timeouts) >= breaker.failure_threshold, "the stall must time out a full burst"

    assert breaker.is_open() is False, "a healthy Redis behind one loop stall must stay in the pool"
    assert await _run_under_circuit_breaker(breaker, "op", healthy_redis_call_with_client_timeout) == "ok"


@pytest.mark.asyncio
async def test_persistent_timeouts_still_open_the_breaker():
    """A real outage that surfaces only as timeouts must still open the breaker.

    Once the timeout-only streak spans the minimum duration with no success in between,
    Redis is genuinely unusable from this worker and protection has to kick in.
    """
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=0.1)

    async def timing_out_call():
        raise RedisTimeoutError("read timed out")

    for _ in range(breaker.failure_threshold):
        with pytest.raises(RedisTimeoutError):
            await _run_under_circuit_breaker(breaker, "op", timing_out_call)
    assert breaker.is_open() is False, "the burst has not spanned the minimum duration yet"

    await asyncio.sleep(0.12)
    with pytest.raises(RedisTimeoutError):
        await _run_under_circuit_breaker(breaker, "op", timing_out_call)

    assert breaker.is_open() is True


@pytest.mark.asyncio
async def test_stale_timeout_does_not_let_sub_threshold_hard_failures_open_the_breaker():
    """Hard connectivity failures below the threshold must not open the breaker just
    because an old timeout already started the streak and the duration has elapsed.

    Each class has to earn the open on its own terms: hard failures by reaching the
    threshold, timeouts by reaching the threshold and spanning the minimum duration.
    """
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching.redis_cache import RedisCircuitBreaker, is_redis_timeout_failure

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=0.05)

    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisTimeoutError("read timed out")))
    await asyncio.sleep(0.06)
    for _ in range(breaker.failure_threshold - 1):
        breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisConnectionError("refused")))
    assert breaker.is_open() is False, "2 hard failures and 1 stale timeout are below both thresholds"

    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisConnectionError("refused")))
    assert breaker.is_open() is True, "the threshold-th hard failure must still open it"


@pytest.mark.asyncio
async def test_hard_failure_resets_timeout_streak_so_a_later_burst_must_earn_its_own_duration():
    """A stale timeout followed by hard failures must not pre-age the duration gate:
    a later short timeout burst has to span timeout_min_duration on its own.
    """
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching.redis_cache import RedisCircuitBreaker, is_redis_timeout_failure

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=0.05)

    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisTimeoutError("read timed out")))
    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisConnectionError("refused")))
    await asyncio.sleep(0.06)
    for _ in range(breaker.failure_threshold):
        breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisTimeoutError("read timed out")))
    assert breaker.is_open() is False, "the burst is instantaneous, so the duration gate must hold it closed"

    await asyncio.sleep(0.06)
    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisTimeoutError("read timed out")))
    assert breaker.is_open() is True, "the same run of timeouts persisting past the duration must open it"


@pytest.mark.asyncio
async def test_breaker_metrics_track_state_and_failure_class(monkeypatch):
    """Breaker accounting must be observable: failure class, transitions, and state."""
    from prometheus_client import REGISTRY
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm._service_logger import ServiceLogging
    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        is_redis_timeout_failure,
        redis_breaker_state_counts,
    )

    monkeypatch.setattr(litellm, "service_callback", ["prometheus_system"])
    service_logger: Final = ServiceLogging()

    def sample(name, labels=None):
        return REGISTRY.get_sample_value(name, labels) or 0.0

    gc.collect()
    timeout_before: Final = sample("litellm_redis_circuit_breaker_failures_total", {"failure_class": "timeout"})
    hard_before: Final = sample("litellm_redis_circuit_breaker_failures_total", {"failure_class": "connectivity"})
    opened_before: Final = sample("litellm_redis_circuit_breaker_transitions_total", {"state": "open"})
    state_counts_before: Final = redis_breaker_state_counts()
    open_gauge_before: Final = state_counts_before.get(RedisCircuitBreaker.OPEN, 0)
    closed_gauge_before: Final = state_counts_before.get(RedisCircuitBreaker.CLOSED, 0)

    breaker: Final = RedisCircuitBreaker(
        failure_threshold=2, recovery_timeout=60, timeout_min_duration=5.0, service_logger=service_logger
    )
    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisTimeoutError("t")))
    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisConnectionError("refused")))
    breaker.record_failure(is_timeout=is_redis_timeout_failure(RedisConnectionError("refused")))

    assert sample("litellm_redis_circuit_breaker_failures_total", {"failure_class": "timeout"}) == timeout_before + 1
    assert sample("litellm_redis_circuit_breaker_failures_total", {"failure_class": "connectivity"}) == hard_before + 2
    assert sample("litellm_redis_circuit_breaker_transitions_total", {"state": "open"}) == opened_before + 1
    assert sample("litellm_redis_circuit_breaker_state", {"state": "open"}) == open_gauge_before + 1
    assert sample("litellm_redis_circuit_breaker_state", {"state": "closed"}) == closed_gauge_before

    breaker._opened_at = time.time() - 9999
    assert breaker.is_open() is False
    breaker.record_success()
    assert sample("litellm_redis_circuit_breaker_state", {"state": "open"}) == open_gauge_before
    assert sample("litellm_redis_circuit_breaker_state", {"state": "closed"}) == closed_gauge_before + 1


def test_prometheus_services_logger_starts_from_the_breakers_already_built(monkeypatch):
    """A breaker built before prometheus_system is on shows up in the state gauge once the services logger starts."""
    from prometheus_client import REGISTRY

    from litellm._service_logger import ServiceLogging
    from litellm.caching.redis_cache import RedisCircuitBreaker, redis_breaker_state_counts

    monkeypatch.setattr(litellm, "service_callback", [])
    early: Final = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, service_logger=ServiceLogging())
    assert early.is_open() is False

    monkeypatch.setattr(litellm, "service_callback", ["prometheus_system"])
    gc.collect()
    ServiceLogging()
    assert (
        REGISTRY.get_sample_value("litellm_redis_circuit_breaker_state", {"state": "closed"})
        == (redis_breaker_state_counts()["closed"])
    )


def test_sync_guard_counts_a_timeout_as_a_timeout():
    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker_sync

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=5.0)

    def timing_out_call() -> str:
        raise RedisTimeoutError("read timed out")

    for _ in range(6):
        with pytest.raises(RedisTimeoutError):
            _run_under_circuit_breaker_sync(breaker, "op", timing_out_call)

    assert breaker.is_open() is False


def test_success_admitted_before_the_breaker_opened_cannot_close_it():
    """A stale in-flight success must not close a breaker that opened while it ran.

    Calls admitted while the breaker was still closed finish after later failures opened it.
    Recording their success unconditionally closed the breaker again, skipping the recovery
    timeout and the single half-open probe, so the breaker flapped between open and closed
    on every straggler while Redis was still down.
    """
    from litellm.caching.redis_cache import RedisCircuitBreaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    for _ in range(3):
        breaker.record_failure()
    assert breaker._state == breaker.OPEN

    breaker.record_success()

    assert breaker._state == breaker.OPEN
    assert breaker.is_open() is True


def test_recovery_probe_still_closes_the_breaker():
    from litellm.caching.redis_cache import RedisCircuitBreaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    for _ in range(3):
        breaker.record_failure()
    breaker._opened_at = time.time() - 9999
    assert breaker.is_open() is False
    assert breaker._state == breaker.HALF_OPEN

    breaker.record_success()

    assert breaker._state == breaker.CLOSED
    assert breaker.is_open() is False


@pytest.mark.asyncio
async def test_stale_success_during_the_recovery_probe_leaves_the_breaker_to_the_probe():
    """A call admitted before the trip that finishes while HALF_OPEN must not close the breaker.

    Only the one call designated as the recovery probe has actually reached Redis after the
    outage, so closing on the straggler's success resumed full Redis traffic before the probe
    had proven anything.
    """
    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    stale_admitted = asyncio.Event()
    stale_release = asyncio.Event()
    probe_admitted = asyncio.Event()
    probe_release = asyncio.Event()

    async def stale_call() -> str:
        stale_admitted.set()
        await stale_release.wait()
        return "stale"

    async def probe_call() -> str:
        probe_admitted.set()
        await probe_release.wait()
        return "probe"

    stale = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "op", stale_call))
    await stale_admitted.wait()
    for _ in range(3):
        breaker.record_failure()
    assert breaker._state == breaker.OPEN
    breaker._opened_at = time.time() - 9999
    probe = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "op", probe_call))
    await probe_admitted.wait()
    assert breaker._state == breaker.HALF_OPEN

    stale_release.set()
    assert await stale == "stale"

    assert breaker._state == breaker.HALF_OPEN, "the straggler must not close the breaker for the probe"
    assert breaker.is_open() is True

    probe_release.set()
    assert await probe == "probe"

    assert breaker._state == breaker.CLOSED
    assert breaker.is_open() is False


@pytest.mark.asyncio
async def test_a_probe_overtaken_by_a_later_outage_leaves_the_breaker_to_the_new_probe():
    """A probe still in flight when a late failure reopens the breaker must not close it for the next probe.

    Once the breaker has reopened, only the probe admitted after that outage has reached
    Redis, so the older probe's success no longer says anything about whether Redis recovered.
    """
    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    old_probe_admitted = asyncio.Event()
    old_probe_release = asyncio.Event()
    new_probe_admitted = asyncio.Event()
    new_probe_release = asyncio.Event()

    async def old_probe_call() -> str:
        old_probe_admitted.set()
        await old_probe_release.wait()
        return "old probe"

    async def new_probe_call() -> str:
        new_probe_admitted.set()
        await new_probe_release.wait()
        return "new probe"

    for _ in range(3):
        breaker.record_failure()
    breaker._opened_at = time.time() - 9999
    old_probe = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "op", old_probe_call))
    await old_probe_admitted.wait()
    assert breaker._state == breaker.HALF_OPEN

    breaker.record_failure()
    assert breaker._state == breaker.OPEN
    breaker._opened_at = time.time() - 9999
    new_probe = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "op", new_probe_call))
    await new_probe_admitted.wait()
    assert breaker._state == breaker.HALF_OPEN

    old_probe_release.set()
    assert await old_probe == "old probe"

    assert breaker._state == breaker.HALF_OPEN, "the overtaken probe must not close the breaker for the new probe"
    assert breaker.is_open() is True

    new_probe_release.set()
    assert await new_probe == "new probe"
    assert breaker._state == breaker.CLOSED


def test_timeouts_during_a_blip_log_once_per_interval_not_once_per_call(sync_batch_redis_cache, caplog, monkeypatch):
    """A timeout streak logs its first failure plus one summary per interval; other failures log per call."""
    import logging

    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching import redis_cache as redis_cache_module
    from litellm.caching.redis_cache import _RedisTimeoutLogThrottle

    clock = MagicMock(return_value=1_000.0)
    monkeypatch.setattr(
        redis_cache_module, "_redis_timeout_log_throttle", _RedisTimeoutLogThrottle(interval=5.0, clock=clock)
    )
    sync_batch_redis_cache.redis_client.get.side_effect = RedisTimeoutError("Timeout reading from 127.0.0.1:6379")
    sync_batch_redis_cache.redis_client.mget.side_effect = RedisTimeoutError("Timeout reading from 127.0.0.1:6379")

    with caplog.at_level(logging.DEBUG, logger="LiteLLM"):
        for _ in range(200):
            assert sync_batch_redis_cache.get_cache("lit7520") is None
        assert sync_batch_redis_cache.batch_get_cache(key_list=["lit7520"]) == {}

    timeout_records = [r for r in caplog.records if "Timeout reading from" in r.getMessage()]
    assert len(timeout_records) == 201, "every timeout must stay visible at DEBUG"
    assert [r.getMessage() for r in timeout_records if r.levelno >= logging.WARNING] == [
        "litellm.caching.caching: get() - Got exception from REDIS: Timeout reading from 127.0.0.1:6379"
    ]
    assert timeout_records[0].levelno == logging.ERROR
    assert timeout_records[0].filename == "redis_cache.py"
    assert timeout_records[0].lineno != timeout_records[-1].lineno, "the record must point at the cache operation"

    caplog.clear()
    clock.return_value += 5.0
    with caplog.at_level(logging.DEBUG, logger="LiteLLM"):
        assert sync_batch_redis_cache.batch_get_cache(key_list=["lit7520"]) == {}
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (
            logging.ERROR,
            "Error occurred in batch get cache: Timeout reading from 127.0.0.1:6379"
            " (200 more Redis timeouts since the previous Redis timeout line were logged at DEBUG)",
        )
    ]

    caplog.clear()
    sync_batch_redis_cache.redis_client.get.side_effect = OSError("redis unavailable")
    with caplog.at_level(logging.DEBUG, logger="LiteLLM"):
        for _ in range(3):
            assert sync_batch_redis_cache.get_cache("lit7520") is None
    assert [r.levelno for r in caplog.records if "redis unavailable" in r.getMessage()] == [logging.ERROR] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call_method",
    [
        pytest.param(lambda c: c.async_set_cache_pipeline([("lit7520", "v")]), id="async_set_cache_pipeline"),
        pytest.param(
            lambda c: c.async_set_cache_pipeline_with_ttls([("lit7520", "v", 60.0)]),
            id="async_set_cache_pipeline_with_ttls",
        ),
        pytest.param(lambda c: c.async_set_cache_sadd("lit7520", ["v"], ttl=None), id="async_set_cache_sadd"),
        pytest.param(lambda c: c.async_increment("lit7520", 1.0), id="async_increment"),
        pytest.param(
            lambda c: c.async_increment_pipeline([{"key": "lit7520", "increment_value": 1.0, "ttl": 60}]),
            id="async_increment_pipeline",
        ),
        pytest.param(lambda c: c.async_rpush("lit7520", ["v"]), id="async_rpush"),
        pytest.param(
            lambda c: c.async_rpush_pipeline([{"key": "lit7520", "values": ["v"]}]), id="async_rpush_pipeline"
        ),
        pytest.param(lambda c: c.async_lpop("lit7520"), id="async_lpop"),
        pytest.param(lambda c: c.async_lpop_pipeline([{"key": "lit7520", "count": 1}]), id="async_lpop_pipeline"),
    ],
)
async def test_write_path_timeouts_inside_the_interval_stay_at_debug(call_method, caplog, monkeypatch, redis_no_ping):
    """A write or list operation timing out mid-streak is counted by the throttle instead of logging its own ERROR."""
    import contextlib
    import logging

    from redis.exceptions import TimeoutError as RedisTimeoutError

    from litellm.caching import redis_cache as redis_cache_module
    from litellm.caching.redis_cache import _RedisTimeoutLogThrottle

    clock = MagicMock(return_value=1_000.0)
    throttle = _RedisTimeoutLogThrottle(interval=5.0, clock=clock)
    assert throttle.admit() == 0
    monkeypatch.setattr(redis_cache_module, "_redis_timeout_log_throttle", throttle)

    timeout = RedisTimeoutError("Timeout reading from 127.0.0.1:6379")
    client = MagicMock()
    client.pipeline.return_value.__aenter__.side_effect = timeout
    client.sadd = AsyncMock(side_effect=timeout)
    client.incrbyfloat = AsyncMock(side_effect=timeout)
    client.rpush = AsyncMock(side_effect=timeout)
    client.lpop = AsyncMock(side_effect=timeout)
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    cache = RedisCache()

    with (
        patch.object(cache, "init_async_client", return_value=client),
        caplog.at_level(logging.DEBUG, logger="LiteLLM"),
    ):
        with contextlib.suppress(RedisTimeoutError):
            await call_method(cache)

    timeout_records = [r for r in caplog.records if "Timeout reading from" in r.getMessage()]
    assert [(r.levelno, r.filename) for r in timeout_records] == [(logging.DEBUG, "redis_cache.py")]
    clock.return_value += 5.0
    assert throttle.admit() == 1


@pytest.mark.asyncio
async def test_pool_wait_timeout_is_a_timeout_failure_not_hard_connectivity():
    """A saturated blocking pool must not open the breaker before the timeout minimum duration.

    redis-py's async BlockingConnectionPool gives up waiting for a free connection by raising
    ConnectionError("No connection available.") chained from asyncio.TimeoutError. Redis itself
    is healthy in that case, so the failure has to be classed as a timeout and stay behind the
    duration gate instead of being counted as a hard connectivity failure.
    """
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeConnection
    from redis.asyncio import BlockingConnectionPool, Redis
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    pool = BlockingConnectionPool(connection_class=FakeConnection, server=FakeServer(), max_connections=1, timeout=0.01)
    client = Redis(connection_pool=pool)
    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=5.0)

    busy_connection = await pool.get_connection()
    try:
        for _ in range(breaker.failure_threshold * 2):
            with pytest.raises(RedisConnectionError, match="No connection available"):
                await _run_under_circuit_breaker(breaker, "op", lambda: client.get("k"))
    finally:
        await pool.release(busy_connection)

    assert breaker.is_open() is False, "a busy pool is a timeout gated on duration, not a dead Redis"
    assert await _run_under_circuit_breaker(breaker, "op", lambda: client.get("k")) is None
    await client.aclose()


@pytest.mark.asyncio
async def test_cluster_pool_exhaustion_is_a_timeout_failure_not_hard_connectivity():
    """The async cluster client has no blocking pool: a node whose max_connections are all busy raises
    MaxConnectionsError at once. That is the cluster shape of a busy pool, so it must sit behind the
    timeout duration gate like the standalone pool's wait timeout instead of opening the breaker."""
    from redis import exceptions as redis_exceptions

    max_connections_error = cast(  # cast-ok: types-redis 4.6 stubs predate MaxConnectionsError
        "type[Exception]",
        redis_exceptions.MaxConnectionsError,  # pyright: ignore[reportAttributeAccessIssue]  # old stubs
    )

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60, timeout_min_duration=5.0)

    async def pool_exhausted() -> None:
        raise max_connections_error()

    for _ in range(breaker.failure_threshold * 2):
        with pytest.raises(max_connections_error):
            await _run_under_circuit_breaker(breaker, "op", pool_exhausted)

    assert breaker.is_open() is False, "an exhausted client-side pool is a timeout, not a dead Redis"


def test_idle_server_close_is_not_a_redis_health_failure() -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import _is_redis_health_failure

    assert _is_redis_health_failure(RedisConnectionError("Connection closed by server.")) is False
    assert _is_redis_health_failure(RedisConnectionError("Connection refused")) is True


def test_timeout_classification_follows_the_explicit_cause_chain_only():
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import is_redis_timeout_failure

    def raise_chained_from_timeout() -> None:
        try:
            raise asyncio.TimeoutError()
        except asyncio.TimeoutError as err:
            raise RedisConnectionError("No connection available.") from err

    def raise_while_handling_timeout() -> None:
        try:
            raise asyncio.TimeoutError()
        except asyncio.TimeoutError:
            raise RedisConnectionError("refused")

    with pytest.raises(RedisConnectionError) as chained:
        raise_chained_from_timeout()
    with pytest.raises(RedisConnectionError) as contextual:
        raise_while_handling_timeout()

    assert is_redis_timeout_failure(chained.value) is True
    assert is_redis_timeout_failure(contextual.value) is False
    assert is_redis_timeout_failure(RedisConnectionError("refused")) is False


class _RoundTripCountingRedis:
    """Fake redis.asyncio client: one round trip per awaited command or pipeline execute."""

    def __init__(self, ttl: int) -> None:
        self.values: dict[str, float] = {}
        self.ttls: dict[str, int] = {}
        self.round_trips = 0
        self._initial_ttl = ttl

    async def incrbyfloat(self, name: str, amount: float) -> float:
        self.round_trips += 1
        return self._incr(name, amount)

    async def expire(self, name: str, time: int) -> bool:
        self.round_trips += 1
        self.ttls[name] = time
        return True

    def _incr(self, name: str, amount: float) -> float:
        self.values[name] = self.values.get(name, 0.0) + amount
        self.ttls.setdefault(name, self._initial_ttl)
        return self.values[name]

    def pipeline(self, transaction: bool) -> "_RoundTripCountingRedis._Pipeline":
        return _RoundTripCountingRedis._Pipeline(self)

    class _Pipeline:
        def __init__(self, client: "_RoundTripCountingRedis") -> None:
            self._client = client
            self._commands: list[tuple[str, tuple[object, ...]]] = []

        async def __aenter__(self) -> "_RoundTripCountingRedis._Pipeline":
            return self

        async def __aexit__(self, *exc_info: object) -> None:
            return None

        def incrbyfloat(self, name: str, amount: float) -> None:
            self._commands.append(("incrbyfloat", (name, amount)))

        def expire(self, name: str, time: int) -> None:
            self._commands.append(("expire", (name, time)))

        def ttl(self, name: str) -> None:
            self._commands.append(("ttl", (name,)))

        async def execute(self) -> list[object]:
            self._client.round_trips += 1
            results: list[object] = []
            for command, args in self._commands:
                if command == "incrbyfloat":
                    results.append(self._client._incr(str(args[0]), float(args[1])))  # pyright: ignore[reportArgumentType]  # fake stores str/float
                elif command == "expire":
                    self._client.ttls[str(args[0])] = int(args[1])  # pyright: ignore[reportArgumentType]  # fake stores int
                    results.append(True)
                else:
                    results.append(self._client.ttls.get(str(args[0]), -2))
            return results


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refresh_ttl", "existing_ttl", "expected_round_trips", "expected_ttl"),
    [
        pytest.param(True, 100, 2, 60, id="refresh_ttl: INCRBYFLOAT+EXPIRE in one round trip each"),
        pytest.param(False, 100, 2, 100, id="keep ttl: INCRBYFLOAT+TTL in one round trip each, no EXPIRE"),
        pytest.param(False, -1, 3, 60, id="unexpiring key: INCRBYFLOAT+TTL then EXPIRE once, 1 trip after"),
    ],
)
async def test_async_increment_pipelines_the_ttl_command(
    monkeypatch, redis_no_ping, refresh_ttl, existing_ttl, expected_round_trips, expected_ttl
):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    client = _RoundTripCountingRedis(ttl=existing_ttl)

    with patch.object(redis_cache, "init_async_client", return_value=client):
        first = await redis_cache.async_increment(key="spend:key:k", value=1.5, ttl=60, refresh_ttl=refresh_ttl)
        second = await redis_cache.async_increment(key="spend:key:k", value=2.0, ttl=60, refresh_ttl=refresh_ttl)

    assert (first, second) == (1.5, 3.5)
    assert client.values == {"ns:spend:key:k": 3.5}
    assert client.ttls == {"ns:spend:key:k": expected_ttl}
    assert client.round_trips == expected_round_trips


class _SetRecordingPipeline:
    def __init__(self) -> None:
        self.sets: list[tuple[str, str, timedelta | None]] = []
        self.executes = 0

    async def __aenter__(self) -> "_SetRecordingPipeline":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def set(self, name: str, value: str, ex: timedelta | None) -> None:
        self.sets.append((name, value, ex))

    async def execute(self) -> list[bool]:
        self.executes += 1
        return [True] * len(self.sets)


@pytest.mark.asyncio
async def test_async_set_cache_pipeline_with_ttls_keeps_each_entry_ttl(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    monkeypatch.setattr(litellm, "default_redis_ttl", 300)
    redis_cache = RedisCache(namespace="ns")
    pipe = _SetRecordingPipeline()
    client = MagicMock()
    client.pipeline = MagicMock(return_value=pipe)

    with patch.object(redis_cache, "init_async_client", return_value=client):
        await redis_cache.async_set_cache_pipeline_with_ttls(
            (("team_id:t1", {"team_id": "t1"}, 60), ("u1", {"user_id": "u1"}, 7), ("org_id:o1", {"a": 1}, None))
        )

    client.pipeline.assert_called_once_with(transaction=False)
    assert pipe.executes == 1
    assert pipe.sets == [
        ("ns:team_id:t1", '{"team_id": "t1"}', timedelta(seconds=60)),
        ("ns:u1", '{"user_id": "u1"}', timedelta(seconds=7)),
        ("ns:org_id:o1", '{"a": 1}', timedelta(seconds=300)),
    ]


class _ListPipeline:
    def __init__(self, rows: list[str]) -> None:
        self.rows = rows
        self.queued: list[tuple[str, ...]] = []

    async def __aenter__(self) -> "_ListPipeline":
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    def rpush(self, key: str, *values: str) -> None:
        self.queued.append(("rpush", key, *values))

    def ltrim(self, key: str, start: int, end: int) -> None:
        self.queued.append(("ltrim", key, str(start), str(end)))

    async def execute(self) -> list[object]:
        results: list[object] = []
        for op in self.queued:
            if op[0] == "rpush":
                self.rows.extend(op[2:])
                results.append(len(self.rows))
            else:
                start = int(op[2])
                del self.rows[: max(len(self.rows) + start, 0) if start < 0 else start]
                results.append(True)
        return results


@pytest.mark.asyncio
async def test_async_rpush_and_trim_runs_push_and_trim_in_one_transaction(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    rows = ["a", "b"]
    pipe = _ListPipeline(rows)
    client = MagicMock()
    client.pipeline = MagicMock(return_value=pipe)

    with patch.object(redis_cache, "init_async_client", return_value=client):
        pushed_len = await redis_cache.async_rpush_and_trim(key="buf", values=["c", "d"], max_len=3)

    client.pipeline.assert_called_once_with(transaction=True)
    assert pushed_len == 4
    assert rows == ["b", "c", "d"]
    assert pipe.queued == [("rpush", "ns:buf", "c", "d"), ("ltrim", "ns:buf", "-3", "-1")]


def test_call_stack_info_skips_generic_cache_facade_frames():
    """A read through ``DualCache.async_get_cache`` -> ``RedisCache.async_get_cache`` used to
    report ``async_get_cache <- async_get_cache``; the chain names the code that wanted the
    read, skipping the facade verbs and the batch retry wrappers in between."""
    from litellm.caching.redis_cache import _get_call_stack_info

    def probe():  # the RedisCache method that sets call_type
        return _get_call_stack_info()

    def async_get_cache():  # a facade's generic verb
        return probe()

    def run_alone():  # the batch retry wrapper
        return async_get_cache()

    def _retrieve_from_cache():
        return run_alone()

    def _async_get_cache():
        return _retrieve_from_cache()

    assert _async_get_cache() == "_retrieve_from_cache <- _async_get_cache"


def test_call_stack_info_stops_at_the_event_loop():
    """Event-loop frames are not callers, so a read issued straight from a task names the
    task's coroutine alone rather than padding the chain with asyncio internals."""
    from litellm.caching.redis_cache import _get_call_stack_info

    def probe():
        return _get_call_stack_info()

    async def _lookup():
        return probe()

    assert asyncio.run(_lookup()) == "_lookup"


def test_call_stack_info_reports_the_threaded_caller_when_only_wrappers_are_found():
    """A batch op retried on the flush runs in a task of its own, so above its wrappers there
    is only the event loop; the chain is the one its declaring code threaded through
    ``service_caller``, never the wrapper names (``run_alone <- _settle_alone`` says nothing)."""
    from litellm._internal_context import service_caller
    from litellm.caching.redis_cache import _get_call_stack_info

    def probe():
        return _get_call_stack_info()

    def run_alone():
        return probe()

    async def _settle_alone():
        return run_alone()

    async def flush():
        with service_caller("prefetch_auth_objects <- user_api_key_auth"):
            task = asyncio.create_task(_settle_alone())
        return await task

    assert asyncio.run(flush()) == "prefetch_auth_objects <- user_api_key_auth"


def test_call_stack_info_is_unknown_when_only_wrappers_are_found_and_nothing_was_threaded():
    import threading

    from litellm.caching.redis_cache import _get_call_stack_info

    def probe():
        return _get_call_stack_info()

    def run_alone():
        return probe()

    def _settle_alone():
        return run_alone()

    seen: list[str] = []
    worker = threading.Thread(target=lambda: seen.append(_settle_alone()))
    worker.start()
    worker.join()
    assert seen == ["unknown"]


def _native_probe():
    from litellm.caching.redis_cache import _get_call_stack_info

    return _get_call_stack_info()


def _settle():
    return _native_probe()


def drive():
    return _settle()


def test_call_stack_info_skips_native_execution_frames():
    """The Rust execution awaits the response-cache coroutine from ``execution._settle`` inside
    ``drive``; those frames forward every native suspension, so the chain names the code that
    started the native call instead of ``_settle <- drive``."""
    execution_globals = {"__name__": "litellm.rust_bridge.execution", "_native_probe": _native_probe}
    native_settle = types.FunctionType(_settle.__code__, execution_globals, "_settle")
    native_drive = types.FunctionType(drive.__code__, {**execution_globals, "_settle": native_settle}, "drive")

    def anthropic_messages():
        return native_drive()

    assert anthropic_messages() == "anthropic_messages <- test_call_stack_info_skips_native_execution_frames"


class _FormatCountingStr(str):
    format_calls = 0

    def __format__(self, spec: str) -> str:
        _FormatCountingStr.format_calls += 1
        return super().__format__(spec)


@pytest.mark.asyncio
async def test_async_set_cache_pipeline_does_not_format_cached_values_for_logging(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache()
    pipe = _SetRecordingPipeline()
    client = MagicMock()
    client.pipeline = MagicMock(return_value=pipe)

    _FormatCountingStr.format_calls = 0
    with patch.object(redis_cache, "init_async_client", return_value=client):
        await redis_cache.async_set_cache_pipeline([("k1", _FormatCountingStr("embedding"))], ttl=60)

    assert _FormatCountingStr.format_calls == 0
    assert pipe.sets == [("k1", '"embedding"', timedelta(seconds=60))]


@pytest.mark.asyncio
async def test_cancelled_half_open_probe_reopens_breaker_and_allows_a_later_probe():
    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        RedisCircuitBreakerOpenError,
        _run_under_circuit_breaker,
    )

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    for _ in range(3):
        breaker.record_failure()
    breaker._opened_at = time.time() - 9999
    probe_started = asyncio.Event()

    async def hanging_probe() -> str:
        probe_started.set()
        await asyncio.sleep(60)
        return "never"

    task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "probe", hanging_probe))
    await asyncio.wait_for(probe_started.wait(), timeout=5)
    assert breaker._state == breaker.HALF_OPEN
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert breaker._state == breaker.OPEN
    assert breaker.is_open() is True
    with pytest.raises(RedisCircuitBreakerOpenError):
        await _run_under_circuit_breaker(breaker, "probe", AsyncMock(return_value="too early"))

    breaker._opened_at = time.time() - 9999
    assert await _run_under_circuit_breaker(breaker, "probe", AsyncMock(return_value="ok")) == "ok"
    assert breaker._state == breaker.CLOSED


@pytest.mark.asyncio
async def test_non_health_response_error_during_half_open_probe_reopens_breaker():
    from redis.exceptions import ResponseError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    for _ in range(3):
        breaker.record_failure()
    breaker._opened_at = time.time() - 9999

    async def failing_probe() -> str:
        raise ResponseError("WRONGTYPE Operation against a key holding the wrong kind of value")

    with pytest.raises(ResponseError):
        await _run_under_circuit_breaker(breaker, "probe", failing_probe)

    assert breaker._state == breaker.OPEN
    breaker._opened_at = time.time() - 9999
    assert await _run_under_circuit_breaker(breaker, "probe", AsyncMock(return_value="ok")) == "ok"
    assert breaker._state == breaker.CLOSED


@pytest.mark.asyncio
async def test_stale_failure_admitted_before_the_breaker_opened_does_not_refresh_recovery_timer():
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    stale_started = asyncio.Event()
    stale_release = asyncio.Event()

    async def stale_call() -> str:
        stale_started.set()
        await stale_release.wait()
        raise RedisConnectionError("redis unreachable")

    stale_task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "stale", stale_call))
    await asyncio.wait_for(stale_started.wait(), timeout=5)
    for _ in range(3):
        breaker.record_failure()
    opened_at = breaker._opened_at
    assert breaker._state == breaker.OPEN

    stale_release.set()
    with pytest.raises(RedisConnectionError):
        await stale_task

    assert breaker._state == breaker.OPEN
    assert breaker._opened_at == opened_at
    assert breaker._failure_count == 3


@pytest.mark.asyncio
async def test_stale_failure_during_the_recovery_probe_does_not_resolve_it():
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import RedisCircuitBreaker, _run_under_circuit_breaker

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    stale_started = asyncio.Event()
    stale_release = asyncio.Event()

    async def stale_call() -> str:
        stale_started.set()
        await stale_release.wait()
        raise RedisConnectionError("redis unreachable")

    stale_task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "stale", stale_call))
    await asyncio.wait_for(stale_started.wait(), timeout=5)
    for _ in range(3):
        breaker.record_failure()
    breaker._opened_at = time.time() - 9999
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def probe_call() -> str:
        probe_started.set()
        await probe_release.wait()
        return "probe"

    probe_task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "probe", probe_call))
    await asyncio.wait_for(probe_started.wait(), timeout=5)
    assert breaker._state == breaker.HALF_OPEN
    opened_at = breaker._opened_at

    stale_release.set()
    with pytest.raises(RedisConnectionError):
        await stale_task

    assert breaker._state == breaker.HALF_OPEN
    assert breaker._opened_at == opened_at
    probe_release.set()
    assert await probe_task == "probe"
    assert breaker._state == breaker.CLOSED


def test_decode_stream_message_rejects_malformed_payloads():
    from litellm.caching.redis_cache import RedisCache, RedisStreamDecodeError

    with pytest.raises(RedisStreamDecodeError, match="missing its payload field"):
        RedisCache._decode_stream_message((b"1-0", {b"other": b"x"}))
    with pytest.raises(RedisStreamDecodeError, match="payload is not valid UTF-8"):
        RedisCache._decode_stream_message((b"1-0", {b"payload": b"\xff\xfe"}))
    with pytest.raises(RedisStreamDecodeError, match="payload must be text"):
        RedisCache._decode_stream_message((b"1-0", {b"payload": 5}))
    with pytest.raises(RedisStreamDecodeError, match="duplicate payload fields"):
        RedisCache._decode_stream_message((b"1-0", {b"payload": b"a", "payload": b"b"}))
    with pytest.raises(RedisStreamDecodeError, match="malformed stream message with 1 fields"):
        RedisCache._decode_stream_message((b"1-0",))
    with pytest.raises(RedisStreamDecodeError, match="stream id is not valid UTF-8"):
        RedisCache._decode_stream_message((b"\xff", {b"payload": b"x"}))
    with pytest.raises(RedisStreamDecodeError, match="expected a sequence"):
        RedisCache._decode_stream_message(42)

    deleted = RedisCache._decode_stream_message((b"2-0", None))
    assert deleted.deleted_entry_id == "2-0"
    assert RedisCache._decode_stream_message((None, None)).unidentifiable_deleted is True


def test_decode_stream_id_rejects_bad_ids():
    from litellm.caching.redis_cache import RedisCache, RedisStreamDecodeError

    assert RedisCache._decode_stream_id(b"1-0", "context") == "1-0"
    assert RedisCache._decode_stream_id("1-0", "context") == "1-0"
    with pytest.raises(RedisStreamDecodeError, match="stream id is not valid UTF-8"):
        RedisCache._decode_stream_id(b"\xff", "context")
    with pytest.raises(RedisStreamDecodeError, match="expected a stream id"):
        RedisCache._decode_stream_id(42, "context")


def test_decode_stream_group_backlog_rejects_malformed_group_responses():
    from litellm.caching.redis_cache import RedisCache, RedisStreamDecodeError

    assert RedisCache._decode_stream_group_backlog([], "group", 4, "key") == 4
    assert (
        RedisCache._decode_stream_group_backlog(
            [{b"name": b"group", b"pending": b"2", b"lag": b"3"}], "group", 99, "key"
        )
        == 5
    )
    assert RedisCache._decode_stream_group_backlog(None, None, 7, "key") == 7
    assert RedisCache._decode_stream_group_backlog([{b"name": b"group", b"pending": b"2"}], "group", 99, "key") == 2
    assert (
        RedisCache._decode_stream_group_backlog(
            [{b"name": b"group", b"pending": b"2", b"lag": b"-1"}], "group", 99, "key"
        )
        == 99
    )
    with pytest.raises(RedisStreamDecodeError, match="missing pending count"):
        RedisCache._decode_stream_group_backlog([{b"name": b"group", b"lag": b"3"}], "group", 99, "key")
    with pytest.raises(RedisStreamDecodeError, match="stream id is not valid UTF-8"):
        RedisCache._decode_stream_group_backlog(
            [{b"name": b"\xff", b"pending": b"2", b"lag": b"0"}], "group", 99, "key"
        )
    with pytest.raises(RedisStreamDecodeError, match="expected a sequence"):
        RedisCache._decode_stream_group_backlog({b"name": b"group"}, "group", 99, "key")


def test_decode_pending_and_read_responses_reject_malformed_shapes():
    from litellm.caching.redis_cache import RedisCache, RedisStreamDecodeError

    with pytest.raises(RedisStreamDecodeError, match="XPENDING summary is empty"):
        RedisCache._decode_xpending_count([])
    with pytest.raises(RedisStreamDecodeError, match="expected an integer, got bytes"):
        RedisCache._decode_xpending_count([b"not-a-count"])
    with pytest.raises(RedisStreamDecodeError, match="missing message_id"):
        RedisCache._decode_xpending_range_item({b"consumer": b"consumer"})
    with pytest.raises(RedisStreamDecodeError, match="must contain a key and entries"):
        RedisCache._decode_xreadgroup_response([["key"]])
    with pytest.raises(RedisStreamDecodeError, match="expected a sequence"):
        RedisCache._decode_xreadgroup_response({b"stream": b"entries"})
    with pytest.raises(RedisStreamDecodeError, match="must contain a next id and entries"):
        RedisCache._decode_xautoclaim_response([])
    with pytest.raises(RedisStreamDecodeError, match="expected a stream id"):
        RedisCache._decode_xautoclaim_response([b"0-0", [], [42]])


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            "WRONGTYPE Operation against a key holding the wrong kind of value",
            "wrong_type",
            id="wrong_type_without_error_prefix",
        ),
        pytest.param(
            "ERR WRONGTYPE Operation against a key holding the wrong kind of value",
            "wrong_type",
            id="wrong_type_with_error_prefix",
        ),
        pytest.param(
            "NOGROUP No such key 'buf:stream' or consumer group 'g' in XREADGROUP with GROUP option",
            "missing_group",
            id="missing_group",
        ),
        pytest.param(
            "ERR unknown command 'XAUTOCLAIM', with args beginning with: 'key'",
            "unsupported_command",
            id="redis_6_unknown_command",
        ),
        pytest.param("ERR unknown subcommand 'XAUTOCLAIM'", "unsupported_command", id="unknown_subcommand"),
        pytest.param(
            "ERR Unknown subcommand or wrong number of arguments for 'XAUTOCLAIM'. Try XAUTOCLAIM HELP.",
            "unsupported_command",
            id="older_unknown_subcommand",
        ),
        pytest.param("ERR unsupported command 'XAUTOCLAIM'", "unsupported_command", id="unsupported_command"),
        pytest.param("ERR payload contains unsupported bytes", "other", id="false_positive_unsupported_substring"),
        pytest.param("ERR key name has WRONGTYPE in its payload", "other", id="false_positive_wrong_type_substring"),
        pytest.param("ERR wrong type of argument", "other", id="false_positive_wrong_type_space"),
        pytest.param("ERR value contains NOGROUP", "other", id="false_positive_nogroup_substring"),
    ],
)
def test_classify_redis_stream_error_matches_known_prefixes_only(message, expected):
    from redis.exceptions import ResponseError

    from litellm.caching.redis_cache import classify_redis_stream_error

    assert classify_redis_stream_error(ResponseError(message)).value == expected


def test_classify_redis_stream_error_returns_other_for_non_response_errors():
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import RedisStreamErrorKind, classify_redis_stream_error

    assert (
        classify_redis_stream_error(RedisConnectionError("WRONGTYPE Operation against a key"))
        is RedisStreamErrorKind.OTHER
    )


@pytest.mark.asyncio
async def test_async_xreadgroup_raises_decode_error_for_malformed_response(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisStreamDecodeError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache()
    client = MagicMock()
    client.xreadgroup = AsyncMock(return_value=[["stream-key"]])

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(RedisStreamDecodeError, match="must contain a key and entries"):
            await redis_cache.async_xreadgroup("stream-key", "group", "consumer", count=10)


class _StreamPipeline:
    def __init__(self, execute_result: object) -> None:
        self.commands: tuple[tuple[object, ...], ...] = ()
        self.execute_kwargs: tuple[dict[str, object], ...] = ()
        self._execute_result = execute_result

    async def __aenter__(self) -> "_StreamPipeline":
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None

    def _record(self, *command: object) -> None:
        self.commands = (*self.commands, command)

    def xadd(self, name: str, fields: dict[str, str]) -> None:
        self._record("xadd", name, tuple(fields.items()))

    def xack(self, name: str, group: str, *entry_ids: str) -> None:
        self._record("xack", name, group, *entry_ids)

    def xdel(self, name: str, *entry_ids: str) -> None:
        self._record("xdel", name, *entry_ids)

    def xinfo_groups(self, name: str) -> None:
        self._record("xinfo_groups", name)

    def xlen(self, name: str) -> None:
        self._record("xlen", name)

    def smembers(self, name: str) -> None:
        self._record("smembers", name)

    def xpending(self, name: str, group: str) -> None:
        self._record("xpending", name, group)

    def rpush(self, name: str, *values: object) -> None:
        self._record("rpush", name, *values)

    def lpop(self, name: str, count: int | None = None) -> None:
        self._record("lpop", name, count)

    def xautoclaim(
        self,
        name: str,
        group: str,
        consumer: str,
        min_idle_time: int,
        start_id: str,
        count: int,
    ) -> None:
        self._record("xautoclaim", name, group, consumer, min_idle_time, start_id, count)

    def set(self, name: str, value: str, ex: int | None) -> None:
        self._record("set", name, value, ex)

    async def execute(self, **kwargs: object) -> object:
        self.execute_kwargs = (*self.execute_kwargs, kwargs)
        return self._execute_result


class _StreamPipelineClient:
    def __init__(self, pipelines: tuple[_StreamPipeline, ...]) -> None:
        self._pipelines = pipelines
        self.pipeline_transactions: tuple[bool, ...] = ()

    def pipeline(self, transaction: bool = True) -> _StreamPipeline:
        self.pipeline_transactions = (*self.pipeline_transactions, transaction)
        return self._pipelines[len(self.pipeline_transactions) - 1]


@pytest.mark.asyncio
async def test_async_xadd_pipeline_survives_malformed_gauge_responses_after_writing(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([b"1-0"])
    gauge_pipe = _StreamPipeline([[{b"name": b"group", b"pending": b"not-an-int"}], [b"not-a-length"]])
    client = _StreamPipelineClient((write_pipe, gauge_pipe))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xadd_pipeline(
            [RedisStreamAddOperation(key="stream", fields={"payload": "{}"})],
            group="group",
        )

    assert len(outcomes) == 1
    assert outcomes[0].error is None
    assert outcomes[0].value is None
    assert write_pipe.commands == (("xadd", "ns:stream", (("payload", "{}"),)),)
    assert write_pipe.execute_kwargs == ({"raise_on_error": False},)
    assert gauge_pipe.commands == (("xinfo_groups", "ns:stream"), ("xlen", "ns:stream"))
    assert client.pipeline_transactions == (False, False)


@pytest.mark.asyncio
async def test_async_xadd_pipeline_falls_back_to_xlen_when_group_info_is_unavailable(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([b"1-0"])
    gauge_pipe = _StreamPipeline([ResponseError("ERR unknown command 'XINFO'"), 4])
    client = _StreamPipelineClient((write_pipe, gauge_pipe))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xadd_pipeline(
            [RedisStreamAddOperation(key="stream", fields={"payload": "{}"})],
            group="group",
        )

    assert outcomes[0].error is None
    assert outcomes[0].value == 4


@pytest.mark.asyncio
async def test_async_xadd_pipeline_reports_failed_write_command_in_its_outcome(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([ResponseError("WRONGTYPE Operation against a key")])
    gauge_pipe = _StreamPipeline([])
    client = _StreamPipelineClient((write_pipe, gauge_pipe))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xadd_pipeline(
            [RedisStreamAddOperation(key="stream", fields={"payload": "{}"})],
            group="group",
        )

    assert len(outcomes) == 1
    assert isinstance(outcomes[0].error, ResponseError)
    assert outcomes[0].value is None


@pytest.mark.asyncio
async def test_async_replace_stream_entries_across_streams_raises_for_malformed_response(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisStreamDecodeError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline(42)
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(RedisStreamDecodeError, match="expected a sequence"):
            await redis_cache.async_replace_stream_entries_across_streams(
                "stream", "group", "{}", (("stream", ("1-0", "2-0")),)
            )

    assert pipe.commands == (
        ("xadd", "ns:stream", (("payload", "{}"),)),
        ("xack", "ns:stream", "group", "1-0", "2-0"),
        ("xdel", "ns:stream", "1-0", "2-0"),
    )
    assert client.pipeline_transactions == (True,)


@pytest.mark.asyncio
async def test_async_get_stream_drain_metadata_returns_decode_error_per_key(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisStreamDecodeError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline([[b"1-0"], {b"pending": b"not-an-int"}])
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_get_stream_drain_metadata(["stream"], "group")

    assert len(outcomes) == 1
    assert isinstance(outcomes[0], RedisStreamDecodeError)
    assert pipe.commands == (
        ("smembers", "ns:stream:committed"),
        ("xpending", "ns:stream", "group"),
    )


@pytest.mark.asyncio
async def test_async_rpush_pipeline_reports_each_command_outcome(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline([2, ResponseError("WRONGTYPE Operation against a key")])
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_rpush_pipeline(
            rpush_list=[
                {"key": "good", "values": ["a"]},
                {"key": "bad", "values": ["b"]},
            ]
        )

    assert len(outcomes) == 2
    assert outcomes[0].error is None
    assert outcomes[0].value == 2
    assert outcomes[1].value is None
    assert isinstance(outcomes[1].error, ResponseError)
    assert pipe.commands == (("rpush", "ns:good", "a"), ("rpush", "ns:bad", "b"))
    assert pipe.execute_kwargs == ({"raise_on_error": False},)


@pytest.mark.asyncio
async def test_async_lpop_pipeline_reports_each_command_outcome(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline([[b"a"], ResponseError("WRONGTYPE Operation against a key")])
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_lpop_pipeline(
            lpop_list=[{"key": "good", "count": 1}, {"key": "bad", "count": 1}]
        )

    assert len(outcomes) == 2
    assert outcomes[0].error is None
    assert outcomes[0].value == ["a"]
    assert outcomes[1].value is None
    assert isinstance(outcomes[1].error, ResponseError)
    assert pipe.commands == (("lpop", "ns:good", 1), ("lpop", "ns:bad", 1))
    assert pipe.execute_kwargs == ({"raise_on_error": False},)


@pytest.mark.asyncio
async def test_async_xadd_pipeline_reports_mixed_write_outcomes(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([b"1-0", ResponseError("WRONGTYPE Operation against a key")])
    gauge_pipe = _StreamPipeline([[{b"name": b"group", b"pending": b"2", b"lag": b"1"}], 5])
    client = _StreamPipelineClient((write_pipe, gauge_pipe))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xadd_pipeline(
            [
                RedisStreamAddOperation(key="good", fields={"payload": "{}"}),
                RedisStreamAddOperation(key="bad", fields={"payload": "{}"}),
            ],
            group="group",
        )

    assert len(outcomes) == 2
    assert outcomes[0].error is None
    assert outcomes[0].value == 3
    assert outcomes[1].value is None
    assert isinstance(outcomes[1].error, ResponseError)
    assert gauge_pipe.commands == (("xinfo_groups", "ns:good"), ("xlen", "ns:good"))


@pytest.mark.asyncio
async def test_async_xadd_pipeline_raises_for_malformed_write_response(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisStreamDecodeError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([])
    client = _StreamPipelineClient((write_pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(RedisStreamDecodeError, match="XADD pipeline returned 0 results for 1 commands"):
            await redis_cache.async_xadd_pipeline(
                [RedisStreamAddOperation(key="stream", fields={"payload": "{}"})],
                group="group",
            )


@pytest.mark.asyncio
async def test_async_xadd_pipeline_reports_unknown_backlog_when_gauge_pipeline_response_is_short(
    monkeypatch, redis_no_ping
):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    write_pipe = _StreamPipeline([b"1-0"])
    gauge_pipe = _StreamPipeline([])
    client = _StreamPipelineClient((write_pipe, gauge_pipe))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xadd_pipeline(
            [RedisStreamAddOperation(key="stream", fields={"payload": "{}"})],
            group="group",
        )

    assert outcomes[0].error is None
    assert outcomes[0].value is None


def test_decode_stream_messages_isolates_malformed_entries(caplog):
    from litellm.caching.redis_cache import RedisCache

    with caplog.at_level("ERROR"):
        result = RedisCache._decode_xreadgroup_response(
            [
                [
                    b"stream",
                    [
                        (b"1-0", {b"payload": b"healthy"}),
                        (b"2-0", {b"unexpected": b"not-a-payload"}),
                        (b"3-0", None),
                    ],
                ]
            ]
        )

    assert [entry.entry_id for entry in result.entries] == ["1-0"]
    assert result.entries[0].payload == "healthy"
    assert result.deleted_entry_ids == ("3-0",)
    assert result.malformed_entry_ids == ("2-0",)
    assert any("malformed XREADGROUP stream entry 2-0" in record.message for record in caplog.records)


@pytest.mark.asyncio
async def test_async_xautoclaim_pipeline_passes_start_cursor_and_returns_next_cursor(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisStreamClaimRequest, RedisStreamReadResult

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline(([b"5-0", [[b"1-0", {b"payload": b"{}"}]], []],))
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        outcomes = await redis_cache.async_xautoclaim_pipeline(
            [
                RedisStreamClaimRequest(
                    key="stream",
                    group="group",
                    consumer="consumer",
                    min_idle_ms=0,
                    count=2,
                    start_id="3-0",
                )
            ]
        )

    assert len(outcomes) == 1
    assert isinstance(outcomes[0], RedisStreamReadResult)
    assert outcomes[0].next_claim_cursor == "5-0"
    assert [entry.entry_id for entry in outcomes[0].entries] == ["1-0"]
    assert pipe.commands == (("xautoclaim", "ns:stream", "group", "consumer", 0, "3-0", 2),)


@pytest.mark.asyncio
async def test_async_xpending_ids_uses_exclusive_start_cursor(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    client = MagicMock(spec=["xpending_range"])
    client.xpending_range = AsyncMock(return_value=[{b"message_id": b"2-0"}])

    with patch.object(redis_cache, "init_async_client", return_value=client):
        ids = await redis_cache.async_xpending_ids("stream", "group", 2, start_id="(1-0)")

    assert ids == ("2-0",)
    client.xpending_range.assert_awaited_once_with("ns:stream", "group", min="(1-0)", max="+", count=2)


@pytest.mark.asyncio
async def test_swallowed_stale_failure_during_recovery_probe_cannot_reopen_it():
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import (
        RedisCircuitBreaker,
        _record_swallowed_redis_failure,
        _run_under_circuit_breaker,
    )

    breaker = RedisCircuitBreaker(failure_threshold=3, recovery_timeout=60)
    stale_started = asyncio.Event()
    stale_release = asyncio.Event()

    async def stale_swallowed_call() -> str:
        stale_started.set()
        await stale_release.wait()
        try:
            raise RedisConnectionError("redis unreachable")
        except RedisConnectionError as e:
            _record_swallowed_redis_failure(breaker, e)
            return "swallowed"

    stale_task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "stale", stale_swallowed_call))
    await asyncio.wait_for(stale_started.wait(), timeout=5)
    for _ in range(3):
        breaker.record_failure()
    assert breaker._state == breaker.OPEN
    breaker._opened_at = time.time() - 9999
    probe_started = asyncio.Event()
    probe_release = asyncio.Event()

    async def probe_call() -> str:
        probe_started.set()
        await probe_release.wait()
        return "probe"

    probe_task = asyncio.ensure_future(_run_under_circuit_breaker(breaker, "probe", probe_call))
    await asyncio.wait_for(probe_started.wait(), timeout=5)
    assert breaker._state == breaker.HALF_OPEN
    failures_before = breaker._failure_count
    opened_at = breaker._opened_at

    stale_release.set()
    assert await stale_task == "swallowed"

    assert breaker._state == breaker.HALF_OPEN
    assert breaker._failure_count == failures_before
    assert breaker._opened_at == opened_at
    probe_release.set()
    assert await probe_task == "probe"
    assert breaker._state == breaker.CLOSED


@pytest.mark.asyncio
async def test_async_raw_mget_uses_namespace_and_cluster_mget_nonatomic(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    client = MagicMock()
    client.mget_nonatomic = AsyncMock(return_value=[b"v"])

    with patch.object(redis_cache, "init_async_client", return_value=client):
        values = await redis_cache.async_raw_mget(("a", "ns:b"))

    assert values == [b"v"]
    client.mget_nonatomic.assert_awaited_once_with(keys=("ns:a", "ns:b"))
    client.mget.assert_not_called()


@pytest.mark.asyncio
async def test_async_raw_mget_uses_mget_when_cluster_method_absent(monkeypatch, redis_no_ping):
    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    client = MagicMock(spec=["mget"])
    client.mget = AsyncMock(return_value=[None])

    with patch.object(redis_cache, "init_async_client", return_value=client):
        values = await redis_cache.async_raw_mget(("a",))

    assert values == [None]
    client.mget.assert_awaited_once_with(keys=("ns:a",))


@pytest.mark.asyncio
async def test_async_raw_mget_propagates_backend_error_and_opens_breaker(monkeypatch, redis_no_ping):
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.caching.redis_cache import RedisCircuitBreaker

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    redis_cache._circuit_breaker = RedisCircuitBreaker(failure_threshold=1, recovery_timeout=60)
    client = MagicMock(spec=["mget"])
    client.mget = AsyncMock(side_effect=RedisConnectionError("redis unreachable"))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(RedisConnectionError):
            await redis_cache.async_raw_mget(("a",))
        with pytest.raises(RedisCircuitBreakerOpenError):
            await redis_cache.async_raw_mget(("a",))

    assert client.mget.await_count == 1


@pytest.mark.asyncio
async def test_async_raw_set_pipeline_namespaces_entries_and_raises_failed_command(monkeypatch, redis_no_ping):
    from redis.exceptions import ResponseError

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    pipe = _StreamPipeline([True, ResponseError("WRONGTYPE Operation against a key")])
    client = _StreamPipelineClient((pipe,))

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(ResponseError, match="WRONGTYPE"):
            await redis_cache.async_raw_set_pipeline((("a", "v1", 60), ("b", "v2", 30)))

    assert pipe.commands == (("set", "ns:a", "v1", 60), ("set", "ns:b", "v2", 30))
    assert pipe.execute_kwargs == ({"raise_on_error": False},)
    assert client.pipeline_transactions == (False,)


@pytest.mark.asyncio
async def test_async_raw_set_pipeline_raises_breaker_open_without_touching_redis(monkeypatch, redis_no_ping):
    from litellm.caching.redis_cache import RedisCircuitBreaker

    monkeypatch.setenv("REDIS_HOST", "https://my-test-host")
    redis_cache = RedisCache(namespace="ns")
    breaker = RedisCircuitBreaker(failure_threshold=1, recovery_timeout=60)
    breaker.record_failure()
    redis_cache._circuit_breaker = breaker
    client = MagicMock()

    with patch.object(redis_cache, "init_async_client", return_value=client):
        with pytest.raises(RedisCircuitBreakerOpenError):
            await redis_cache.async_raw_set_pipeline((("a", "v", 60),))

    client.pipeline.assert_not_called()
