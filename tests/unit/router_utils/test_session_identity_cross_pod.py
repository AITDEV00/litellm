"""
Two-pod lineage sharing over one fakeredis server, plus concurrency and
long-conversation guarantees. Exercises the real RedisCache read/write paths
without standing up a Redis server.
"""

import asyncio
import hashlib
import json
from typing import Final

import fakeredis
import fakeredis.aioredis
import pytest

from litellm.caching.dual_cache import DualCache
from litellm.caching.redis_batch import request_redis_batch_scope
from litellm.caching.redis_cache import RedisCache
from litellm.router_utils.session_identity.config import SessionIdentityConfig
from litellm.router_utils.session_identity.lineage import (
    LineageLookupHit,
    LineageLookupMiss,
    LineageLookupUnavailable,
    LineageMatch,
    build_chain,
)
from litellm.router_utils.session_identity.resolver import SessionIdentityResolver
from litellm.router_utils.session_identity.views import project_request

MODEL = "moonshotai/Kimi-K3"


def _hit(result) -> LineageMatch:
    assert isinstance(result, LineageLookupHit)
    return result.match


def _config(**overrides) -> SessionIdentityConfig:
    defaults = dict(enabled=True, chunk_size_bytes=512, ttl_seconds=3600, cache_salt="")
    defaults.update(overrides)
    return SessionIdentityConfig(**defaults)


def _make_cache(server) -> DualCache:
    rc = RedisCache(host="fake", port=6379)
    rc.init_async_client = lambda: fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    return DualCache(redis_cache=rc)


def _resolver(cache, **cfg) -> SessionIdentityResolver:
    return SessionIdentityResolver(config=_config(**cfg), cache=cache)


async def _hook(resolver, data, key=None):
    class K:
        api_key = "sk-test"

    return await resolver.async_pre_call_hook(
        user_api_key_dict=key or K(), cache=resolver._store.cache, data=data, call_type="acompletion"
    )


def _big(seed: str):
    return [
        {"role": "system", "content": f"system prompt {seed} " * 120},
        {"role": "user", "content": f"user question {seed} " * 120},
    ]


@pytest.mark.asyncio
async def test_lineage_shared_across_pods():
    """Reviewer case #9: pod A teaches; pod B (empty local tier) recovers the
    same id immediately from shared Redis."""
    server = fakeredis.FakeServer()
    resolver_a = _resolver(_make_cache(server))
    resolver_b = _resolver(_make_cache(server))

    # pod A's pre-call hook teaches its lineage synchronously
    out_a = await _hook(resolver_a, {"model": MODEL, "messages": _big("p"), "metadata": {}})
    sid_a = out_a["metadata"]["session_id"]

    grown = _big("p") + [
        {"role": "assistant", "content": "answer " * 120},
        {"role": "user", "content": "follow up " * 120},
    ]
    out_b = await _hook(resolver_b, {"model": MODEL, "messages": grown, "metadata": {}})
    assert out_b["metadata"]["session_id"] == sid_a


@pytest.mark.asyncio
async def test_fresh_teach_visible_immediately_no_stale_miss(dual_cache):
    """A lookup that misses must not cache the miss and hide a subsequent teach
    (DualCache negative-miss throttle would)."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("q"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert isinstance(await store.lookup(chain=chain, model_group=MODEL, scope="caller-1"), LineageLookupMiss)

    await store.teach(chain=chain, session_id="sess-x", model_group=MODEL, scope="caller-1")
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="caller-1")
    assert _hit(hit).session_id == "sess-x"


@pytest.mark.asyncio
async def test_concurrent_requests_no_depth_exchange(dual_cache):
    """Reviewer case #3: two concurrent requests sharing one resolver resolve
    independently — no shared mutable matcher state leaks between them."""
    resolver = _resolver(dual_cache)
    out1 = await _hook(resolver, {"model": MODEL, "messages": _big("c"), "metadata": {}})
    sid = out1["metadata"]["session_id"]

    grown = _big("c") + [{"role": "assistant", "content": "answer " * 120}, {"role": "user", "content": "next " * 120}]

    out_a, out_b = await asyncio.gather(
        _hook(resolver, {"model": MODEL, "messages": grown, "metadata": {}}),
        _hook(resolver, {"model": MODEL, "messages": _big("c"), "metadata": {}}),
    )
    # the grown conversation continues the same lineage; the identical resend
    # hits the lineage the first request taught, both recovering the same id
    assert out_a["metadata"]["session_id"] == sid
    assert out_b["metadata"]["session_id"] == sid


@pytest.mark.asyncio
async def test_long_conversation_beyond_old_cap():
    """Reviewer case #8: with no node cap, content beyond 256 nodes still
    changes the lineage (the old implementation truncated at 256)."""
    # ~300 messages, each large enough to span multiple chunk nodes
    messages = []
    for i in range(300):
        messages.append({"role": "user" if i % 2 == 0 else "assistant", "content": f"turn {i} " * 40})
    chain = build_chain(
        request=project_request({"messages": messages, "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert len(chain) > 256

    # a conversation identical for 299 turns but different on the 300th differs
    messages2 = list(messages[:-1]) + [{"role": "assistant", "content": "different last turn " * 40}]
    chain2 = build_chain(
        request=project_request({"messages": messages2, "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert chain != chain2


@pytest.mark.asyncio
async def test_redis_write_failure_means_not_persisted():
    """The DualCache swallows backend write errors, so teach() must write to the
    concrete Redis backend directly. When that backend's pipeline raises, a
    synthesized request must receive NO inferred id (fail-open), not a falsely
    claimed-persisted one."""
    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    resolver = _resolver(cache)

    class _Boom:
        def pipeline(self, transaction=False):
            raise ConnectionError("redis down")

        async def execute(self):
            raise ConnectionError("redis down")

    # poison the raw client the store will obtain from the redis backend
    cache.redis_cache.init_async_client = lambda: _Boom()

    out = await _hook(resolver, {"model": MODEL, "messages": _big("boom"), "metadata": {}})
    assert "litellm_session_id_inferred" not in out["metadata"]  # fail-open: no inferred id


@pytest.mark.asyncio
async def test_teach_authoritative_incremental_suffix(dual_cache):
    """A growing conversation under the same id writes only the appended suffix,
    not the whole lineage each turn."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain1 = build_chain(
        request=project_request({"messages": _big("t1"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.teach_authoritative(chain=chain1, session_id="sess-t", model_group=MODEL, scope="s")

    grown = _big("t1") + [{"role": "assistant", "content": "answer " * 120}, {"role": "user", "content": "next " * 120}]
    chain2 = build_chain(
        request=project_request({"messages": grown, "model": MODEL}), model_group=MODEL, cache_salt="", chunk_size=512
    )

    captured: list = []
    original_write = store._write

    async def _spy(cache_list):
        captured.append(len(cache_list))
        return await original_write(cache_list)

    store._write = _spy
    assert await store.teach_authoritative(chain=chain2, session_id="sess-t", model_group=MODEL, scope="s")
    assert captured == [len(chain2) - (len(chain1) - 1)]  # exact appended suffix only


@pytest.mark.asyncio
async def test_teach_authoritative_sid_switch_full_teach(dual_cache):
    """A different authoritative id over the same history rewrites the FULL
    lineage under the new id (it supersedes any prior lineage)."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("t2"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.teach_authoritative(chain=chain, session_id="synthetic-old", model_group=MODEL, scope="s")

    captured: list = []
    original_write = store._write

    async def _spy(cache_list):
        captured.append(len(cache_list))
        return await original_write(cache_list)

    store._write = _spy
    assert await store.teach_authoritative(chain=chain, session_id="real-new", model_group=MODEL, scope="s")
    assert captured == [len(chain)]  # full teach under the new id


@pytest.mark.asyncio
async def test_redis_namespace_teach_lookup_consistent():
    """With a Redis namespace configured, teach writes and lookup reads must use
    the SAME namespaced key, or the lineage is invisible to reads."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    rc = RedisCache(host="fake", port=6379, namespace="test-namespace")
    rc.init_async_client = lambda: fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    cache = DualCache(redis_cache=rc)
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)

    chain = build_chain(
        request=project_request({"messages": _big("ns"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.teach(chain=chain, session_id="sess-ns", model_group=MODEL, scope="s")
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert _hit(hit).session_id == "sess-ns"


@pytest.mark.asyncio
async def test_jwt_users_isolated_scopes(dual_cache):
    """Two no-key JWT users (different user_id) must NOT share a lineage scope:
    identical history from each resolves to different synthesized ids."""
    resolver = _resolver(dual_cache)

    class JWTAlice:
        api_key = None
        user_id = "alice"

    class JWTBob:
        api_key = None
        user_id = "bob"

    out_a = await _hook(resolver, {"model": MODEL, "messages": _big("jwt"), "metadata": {}}, key=JWTAlice())
    out_b = await _hook(resolver, {"model": MODEL, "messages": _big("jwt"), "metadata": {}}, key=JWTBob())
    assert out_a["metadata"]["session_id"] != out_b["metadata"]["session_id"]


@pytest.mark.asyncio
async def test_declared_conversation_incremental_teach(dual_cache):
    """A growing declared (prompt_cache_key) conversation writes only the
    appended suffix each turn, not the whole lineage (the O(n^2) fix)."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    resolver = _resolver(dual_cache)
    resolver._store = store

    chain1 = build_chain(
        request=project_request({"messages": _big("dc"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    await _hook(resolver, {"model": MODEL, "messages": _big("dc"), "prompt_cache_key": "chat-1", "metadata": {}})
    grown = _big("dc") + [{"role": "assistant", "content": "answer " * 120}, {"role": "user", "content": "next " * 120}]
    chain2 = build_chain(
        request=project_request({"messages": grown, "model": MODEL}), model_group=MODEL, cache_salt="", chunk_size=512
    )

    captured: list = []
    original_write = store._write

    async def _spy(cache_list):
        captured.append(len(cache_list))
        return await original_write(cache_list)

    store._write = _spy
    await _hook(resolver, {"model": MODEL, "messages": grown, "prompt_cache_key": "chat-1", "metadata": {}})
    assert captured == [len(chain2) - (len(chain1) - 1)]  # exact appended suffix only


@pytest.mark.asyncio
async def test_exact_repeat_refreshes_content_and_terminal(dual_cache):
    """An exact-repeat request refreshes the last CONTENT node plus the terminal,
    so the content bridge a later continuation needs keeps its TTL."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("er"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.teach(chain=chain, session_id="sess-er", model_group=MODEL, scope="s")

    captured: list = []
    original_write = store._write

    async def _spy(cache_list):
        captured.append(len(cache_list))
        return await original_write(cache_list)

    store._write = _spy
    assert await store.teach_authoritative(chain=chain, session_id="sess-er", model_group=MODEL, scope="s")
    # exact repeat: refreshes the tail (last content + terminal), a small non-empty write
    assert captured == [2]


def _long_chain():
    payload = "x" * (140 * 512 + 1000)
    return build_chain(
        request=project_request({"messages": [{"role": "user", "content": payload}], "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )


@pytest.mark.asyncio
async def test_blake2b_prefix_computed_once_per_store_operation(dual_cache, monkeypatch):
    """Namespace hashing is cached once per lookup/teach/teach_authoritative,
    not recomputed per chain node."""
    from litellm.router_utils.session_identity import store as store_module
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    real_blake2b = store_module.hashlib.blake2b
    calls = []

    def counting_blake2b(*args, **kwargs):
        calls.append(args)
        return real_blake2b(*args, **kwargs)

    monkeypatch.setattr(store_module.hashlib, "blake2b", counting_blake2b)
    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = _long_chain()
    assert len(chain) > 128

    before = len(calls)
    assert await store.teach(chain=chain, session_id="sess-perf", model_group=MODEL, scope="s")
    assert len(calls) - before == 1

    before = len(calls)
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert _hit(hit).session_id == "sess-perf"
    assert len(calls) - before == 1

    before = len(calls)
    assert await store.teach_authoritative(chain=chain, session_id="sess-perf", model_group=MODEL, scope="s")
    assert len(calls) - before == 1


@pytest.mark.asyncio
async def test_payload_serialized_once_per_teach(monkeypatch):
    """The lineage payload JSON is serialized once per teach, not per node."""
    from litellm.router_utils.session_identity import store as store_module
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    store = SessionIdentityStore(cache=_make_cache(server), ttl_seconds=3600, chunk_size_bytes=512)
    chain = _long_chain()
    assert len(chain) > 3

    real_dumps = store_module.json.dumps
    payload_dumps = []

    def counting_dumps(value, *args, **kwargs):
        if isinstance(value, dict) and "session_id" in value:
            payload_dumps.append(value)
        return real_dumps(value, *args, **kwargs)

    monkeypatch.setattr(store_module.json, "dumps", counting_dumps)
    assert await store.teach(chain=chain, session_id="sess-json", model_group=MODEL, scope="s")
    assert len(payload_dumps) == 1


@pytest.mark.asyncio
async def test_lookup_bypasses_service_logged_redis_batch_path():
    """When the raw async Redis client is available, lookup uses its MGET
    directly and never calls redis_cache.async_batch_get_cache."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = _long_chain()
    assert await store.teach(chain=chain, session_id="sess-raw", model_group=MODEL, scope="s")

    calls = []

    async def _forbidden(*args, **kwargs):
        calls.append((args, kwargs))
        raise AssertionError("lookup must bypass redis_cache.async_batch_get_cache")

    cache.redis_cache.async_batch_get_cache = _forbidden
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert _hit(hit).session_id == "sess-raw"
    assert calls == []


@pytest.mark.asyncio
async def test_lookup_rides_the_request_pipeline_when_one_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a request scope, lineage lookup joins the request batch's MGET
    instead of issuing its own raw read."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = _long_chain()
    assert await store.teach(chain=chain, session_id="sess-batch", model_group=MODEL, scope="s")

    async def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("lineage lookup must join the request batch")

    assert cache.redis_cache is not None
    monkeypatch.setattr(cache.redis_cache, "async_raw_mget", _forbidden)
    with request_redis_batch_scope():
        hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")

    assert _hit(hit).session_id == "sess-batch"


@pytest.mark.asyncio
async def test_teach_rides_the_request_pipeline_when_one_is_open(monkeypatch: pytest.MonkeyPatch) -> None:
    """Inside a request scope, lineage writes join the request batch's SET pipeline
    instead of issuing their own raw write."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = _long_chain()

    async def _forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("lineage write must join the request batch")

    assert cache.redis_cache is not None
    monkeypatch.setattr(cache.redis_cache, "async_raw_set_pipeline", _forbidden)
    with request_redis_batch_scope():
        assert await store.teach(chain=chain, session_id="sess-batch-write", model_group=MODEL, scope="s")

    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert _hit(hit).session_id == "sess-batch-write"


@pytest.mark.asyncio
async def test_lookup_falls_back_to_reader_for_cache_without_raw_api():
    """Test doubles and non-Redis caches without the public raw methods use the
    typed cache reader path."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    class _ReaderOnly:
        def __init__(self, chain_len, chunk_size):
            self.chain_len = chain_len
            self.chunk_size = chunk_size
            self.calls = 0

        async def async_batch_get_cache(self, keys):
            self.calls += 1
            return {
                key: {
                    "session_id": "sess-fallback",
                    "chain_len": self.chain_len,
                    "format_version": 2,
                    "chunk_size_bytes": self.chunk_size,
                }
                for key in keys
            }

    chain = _long_chain()
    reader = _ReaderOnly(len(chain), 512)
    store = SessionIdentityStore(cache=DualCache(redis_cache=reader), ttl_seconds=3600, chunk_size_bytes=512)
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert _hit(hit).session_id == "sess-fallback"
    assert reader.calls == 1


async def _trip_breaker_with_failures(cache, chain) -> None:
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    class _FailingClient:
        async def mget(self, keys):
            raise RedisConnectionError("redis down")

    cache.redis_cache.init_async_client = lambda: _FailingClient()
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        result = await store.lookup(chain=chain, model_group=MODEL, scope="s")
        assert isinstance(result, LineageLookupUnavailable)
        assert result.reason == "lookup_error"


@pytest.mark.asyncio
async def test_open_redis_circuit_breaker_skips_raw_network_and_fails_open():
    """S9: raw MGET and raw pipeline writes run under the RedisCache breaker.
    When the breaker is open, lookup and teach issue zero raw client calls and
    fail open."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    chain = build_chain(
        request=project_request({"messages": _big("breaker"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    await _trip_breaker_with_failures(cache, chain)
    calls = []

    class _NeverTouchedClient:
        def pipeline(self, transaction=True):
            calls.append("pipeline")
            raise AssertionError("raw pipeline must not run while the breaker is open")

        async def mget(self, keys):
            calls.append("mget")
            raise AssertionError("raw mget must not run while the breaker is open")

    cache.redis_cache.init_async_client = lambda: _NeverTouchedClient()
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    lookup_result = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert isinstance(lookup_result, LineageLookupUnavailable)
    assert lookup_result.reason == "breaker_open"
    assert await store.teach(chain=chain, session_id="sess-open", model_group=MODEL, scope="s") is False
    assert await store.teach_authoritative(chain=chain, session_id="sess-open", model_group=MODEL, scope="s") is False
    assert calls == []

    resolver = _resolver(cache)
    data = {"model": MODEL, "messages": _big("breaker"), "metadata": {}}
    out = await _hook(resolver, data)
    assert out is data
    assert "litellm_session_id_inferred" not in out["metadata"]
    assert calls == []


@pytest.mark.asyncio
async def test_raw_mget_failure_feeds_redis_circuit_breaker():
    """S9: connectivity failures on the raw MGET count toward the shared
    RedisCache breaker, so the raw fast path cannot bypass failure tracking:
    once the threshold is crossed the next lookup is breaker_open without
    touching the client again."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    mget_calls = []

    class _FailingClient:
        async def mget(self, keys):
            mget_calls.append(keys)
            raise RedisConnectionError("redis down")

    cache.redis_cache.init_async_client = lambda: _FailingClient()
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("fail"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        lookup_result = await store.lookup(chain=chain, model_group=MODEL, scope="s")
        assert isinstance(lookup_result, LineageLookupUnavailable)
        assert lookup_result.reason == "lookup_error"
    calls_before_open: Final = len(mget_calls)
    assert calls_before_open == REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD
    open_result = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert isinstance(open_result, LineageLookupUnavailable)
    assert open_result.reason == "breaker_open"
    assert len(mget_calls) == calls_before_open


def _legacy_prefix(model_group: str, scope: str) -> str:
    from litellm.constants import SESSION_IDENTITY_CACHE_KEY_PREFIX

    namespace = hashlib.blake2b(
        model_group.encode() + b"\x00" + scope.encode(), digest_size=16, person=b"litellm-sid"
    ).hexdigest()
    return f"{SESSION_IDENTITY_CACHE_KEY_PREFIX}:{namespace}"


@pytest.mark.asyncio
async def test_new_16384_pod_reads_legacy_2048_lineage():
    """S10: a pre-versioning 2048-byte pod wrote unversioned keys and records.
    A new 16384-byte pod dual-reads that lineage so the conversation keeps its
    session id through a rolling deploy, then teaches under the versioned key."""
    from litellm.router_utils.session_identity.lineage import LEGACY_LINEAGE_CHUNK_SIZE_BYTES

    server = fakeredis.FakeServer()
    legacy_chain = build_chain(
        request=project_request({"messages": _big("rollout"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
    )
    legacy_prefix = _legacy_prefix(MODEL, "key:sk-test")
    writer = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    legacy_payload = json.dumps({"session_id": "sess-legacy-2048", "chain_len": len(legacy_chain)})
    for node in legacy_chain:
        await writer.set(f"{legacy_prefix}:{node.hex()}", legacy_payload, ex=3600)

    resolver = _resolver(_make_cache(server), chunk_size_bytes=16384, legacy_dual_read=True)
    grown = _big("rollout") + [
        {"role": "assistant", "content": "answer " * 120},
        {"role": "user", "content": "follow up " * 120},
    ]
    out = await _hook(resolver, {"model": MODEL, "messages": grown, "metadata": {}})
    assert out["metadata"]["session_id"] == "sess-legacy-2048"
    assert out["metadata"]["_session_identity_source"] == "history"

    new_chain = build_chain(
        request=project_request({"messages": grown, "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=16384,
    )
    store = resolver._store
    assert store is not None
    primary = await store.lookup(chain=new_chain, model_group=MODEL, scope="key:sk-test")
    assert _hit(primary).session_id == "sess-legacy-2048"


@pytest.mark.asyncio
async def test_mixed_chunk_configs_refuse_versioned_lineage_cleanly():
    """S10: versioned keys separate chunk-size configs. A 2048 pod and a 16384
    pod never misread each other's versioned lineage; the mismatch is a clean
    miss (no wrong session id), and records carrying another chunk size or
    format version under a versioned key are ignored."""
    from litellm.constants import SESSION_IDENTITY_CACHE_KEY_PREFIX
    from litellm.router_utils.session_identity.lineage import (
        LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
        LINEAGE_FORMAT_VERSION,
    )
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    resolver_16384 = _resolver(_make_cache(server), chunk_size_bytes=16384)
    out = await _hook(resolver_16384, {"model": MODEL, "messages": _big("isolated"), "metadata": {}})
    sid = out["metadata"]["session_id"]

    chain_2048 = build_chain(
        request=project_request({"messages": _big("isolated"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
    )
    store_2048 = SessionIdentityStore(
        cache=_make_cache(server), ttl_seconds=3600, chunk_size_bytes=LEGACY_LINEAGE_CHUNK_SIZE_BYTES
    )
    assert isinstance(
        await store_2048.lookup(chain=chain_2048, model_group=MODEL, scope="key:sk-test"), LineageLookupMiss
    )

    resolver_2048 = _resolver(_make_cache(server), chunk_size_bytes=LEGACY_LINEAGE_CHUNK_SIZE_BYTES)
    out_2048 = await _hook(resolver_2048, {"model": MODEL, "messages": _big("isolated"), "metadata": {}})
    assert out_2048["metadata"]["session_id"] != sid

    chain_16384 = build_chain(
        request=project_request({"messages": _big("isolated"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=16384,
    )
    namespace = hashlib.blake2b(
        MODEL.encode() + b"\x00" + b"key:sk-test", digest_size=16, person=b"litellm-sid"
    ).hexdigest()
    prefix = f"{SESSION_IDENTITY_CACHE_KEY_PREFIX}:f{LINEAGE_FORMAT_VERSION}:c16384:{namespace}"
    writer = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    for bad_record in (
        {
            "session_id": "wrong-chunk",
            "chain_len": len(chain_16384),
            "format_version": LINEAGE_FORMAT_VERSION,
            "chunk_size_bytes": LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
        },
        {
            "session_id": "wrong-format",
            "chain_len": len(chain_16384),
            "format_version": LINEAGE_FORMAT_VERSION - 1,
            "chunk_size_bytes": 16384,
        },
        {"session_id": "unversioned", "chain_len": len(chain_16384)},
    ):
        for node in chain_16384:
            await writer.set(f"{prefix}:{node.hex()}", json.dumps(bad_record), ex=3600)
        store_16384 = SessionIdentityStore(cache=_make_cache(server), ttl_seconds=3600, chunk_size_bytes=16384)
        assert isinstance(
            await store_16384.lookup(chain=chain_16384, model_group=MODEL, scope="key:sk-test"), LineageLookupMiss
        )


def _counting_cache(server):
    inner = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)

    class _CountingClient:
        def __init__(self):
            self.mget_calls = 0
            self.pipeline_calls = 0

        async def mget(self, keys):
            self.mget_calls += 1
            return await inner.mget(keys)

        def pipeline(self, transaction=True):
            self.pipeline_calls += 1
            return inner.pipeline(transaction=transaction)

    client = _CountingClient()
    cache = _make_cache(server)
    cache.redis_cache.init_async_client = lambda: client
    return cache, client


@pytest.mark.asyncio
async def test_read_failure_then_write_success_preserves_original_lineage():
    """CS-12: a transient read failure must be treated as unavailable, not a
    miss; even with writes healthy the resolver must not synthesize or teach
    over the original lineage."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    original = build_chain(
        request=project_request({"messages": _big("read-fail"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    writer_store = SessionIdentityStore(cache=_make_cache(server), ttl_seconds=3600, chunk_size_bytes=512)
    assert await writer_store.teach(chain=original, session_id="sess-original", model_group=MODEL, scope="key:sk-test")

    inner = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)

    class _ReadFailingClient:
        def __init__(self):
            self.mget_calls = 0
            self.pipeline_calls = 0

        async def mget(self, keys):
            self.mget_calls += 1
            raise RedisConnectionError("transient read failure")

        def pipeline(self, transaction=True):
            self.pipeline_calls += 1
            return inner.pipeline(transaction=transaction)

    client = _ReadFailingClient()
    flaky_cache = _make_cache(server)
    flaky_cache.redis_cache.init_async_client = lambda: client
    resolver = _resolver(flaky_cache, legacy_dual_read=True)

    grown = _big("read-fail") + [
        {"role": "assistant", "content": "answer " * 120},
        {"role": "user", "content": "next " * 120},
    ]
    data = {"model": MODEL, "messages": grown, "metadata": {}}
    out = await _hook(resolver, data)
    assert out is data
    assert client.mget_calls == 1  # unavailable primary short-circuits the legacy read
    assert client.pipeline_calls == 0  # no synthesized teach overwrite

    flaky_store = SessionIdentityStore(cache=flaky_cache, ttl_seconds=3600, chunk_size_bytes=512)
    grown_chain = build_chain(
        request=project_request({"messages": grown, "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert (
        await flaky_store.teach_authoritative(
            chain=grown_chain, session_id="sess-other", model_group=MODEL, scope="key:sk-test"
        )
        is False
    )
    assert client.mget_calls == 2
    assert client.pipeline_calls == 0

    check_store = SessionIdentityStore(cache=_make_cache(server), ttl_seconds=3600, chunk_size_bytes=512)
    hit = await check_store.lookup(chain=grown_chain, model_group=MODEL, scope="key:sk-test")
    assert _hit(hit).session_id == "sess-original"


@pytest.mark.asyncio
async def test_legacy_dual_read_is_gated_and_reuses_chain(monkeypatch):
    """CS-13: legacy compatibility is opt-in. With the flag off a versioned miss
    makes exactly one MGET and one chain build; with it on a chunk mismatch adds
    exactly one legacy build and one legacy MGET, and a matching chunk size
    reuses the already-built chain."""
    from litellm.router_utils.session_identity import resolver as resolver_module

    build_calls: list[int] = []
    real_build = resolver_module.build_chain

    def counting_build(*args, **kwargs):
        build_calls.append(kwargs.get("chunk_size"))
        return real_build(*args, **kwargs)

    monkeypatch.setattr(resolver_module, "build_chain", counting_build)

    cache_off, client_off = _counting_cache(fakeredis.FakeServer())
    resolver_off = _resolver(cache_off)
    assert resolver_off.config.legacy_dual_read is False
    await _hook(resolver_off, {"model": MODEL, "messages": _big("gate-off"), "metadata": {}})
    assert client_off.mget_calls == 1
    assert client_off.pipeline_calls == 1
    assert build_calls == [512]

    build_calls.clear()
    cache_on, client_on = _counting_cache(fakeredis.FakeServer())
    resolver_on = _resolver(cache_on, legacy_dual_read=True)
    await _hook(resolver_on, {"model": MODEL, "messages": _big("gate-on"), "metadata": {}})
    assert client_on.mget_calls == 2
    assert client_on.pipeline_calls == 1
    assert build_calls == [512, 2048]

    build_calls.clear()
    cache_same, client_same = _counting_cache(fakeredis.FakeServer())
    resolver_same = _resolver(cache_same, chunk_size_bytes=2048, legacy_dual_read=True)
    await _hook(resolver_same, {"model": MODEL, "messages": _big("gate-same"), "metadata": {}})
    assert client_same.mget_calls == 2
    assert client_same.pipeline_calls == 1
    assert build_calls == [2048]


@pytest.mark.asyncio
async def test_fallback_reader_failure_returns_unavailable_not_miss():
    """A failing fallback cache reader is uncertain lineage, never a miss."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    class _FailingReader:
        async def async_batch_get_cache(self, keys):
            _ = keys
            raise ConnectionError("cache reader down")

    chain = _long_chain()
    store = SessionIdentityStore(cache=DualCache(redis_cache=_FailingReader()), ttl_seconds=3600, chunk_size_bytes=512)
    lookup_result = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert isinstance(lookup_result, LineageLookupUnavailable)
    assert lookup_result.reason == "lookup_error"


@pytest.mark.asyncio
async def test_legacy_dual_read_failure_defers_without_synthesizing_or_teaching():
    """F-4/CS-12: when the optional legacy read fails, the resolver must defer
    (no synthesized id, no overwrite teach) instead of treating it as a miss."""

    class _LegacyFailingReader:
        def __init__(self):
            self.calls = 0

        async def async_batch_get_cache(self, keys):
            _ = keys
            self.calls += 1
            if self.calls == 1:
                return {}
            raise ConnectionError("legacy read failed")

    reader: Final = _LegacyFailingReader()
    resolver = _resolver(DualCache(redis_cache=reader), legacy_dual_read=True)
    data = {"model": MODEL, "messages": _big("legacy-fail"), "metadata": {}}
    out = await _hook(resolver, data)
    assert out is data
    assert "litellm_session_id_inferred" not in out["metadata"]
    assert reader.calls == 2


@pytest.mark.asyncio
async def test_legacy_dual_read_chain_build_failure_defers_without_teaching(monkeypatch):
    from litellm.router_utils.session_identity import resolver as resolver_module

    class _MissReader:
        def __init__(self):
            self.calls = 0

        async def async_batch_get_cache(self, keys):
            _ = keys
            self.calls += 1
            return {}

    reader: Final = _MissReader()
    resolver = _resolver(DualCache(redis_cache=reader), legacy_dual_read=True)
    real_build = resolver_module.build_chain
    build_calls = {"count": 0}

    def building(*args, **kwargs):
        build_calls["count"] += 1
        if build_calls["count"] == 2:
            raise RuntimeError("legacy chain build failed")
        return real_build(*args, **kwargs)

    monkeypatch.setattr(resolver_module, "build_chain", building)
    data = {"model": MODEL, "messages": _big("legacy-chain-fail"), "metadata": {}}
    out = await _hook(resolver, data)
    assert out is data
    assert reader.calls == 1  # primary miss only, legacy chain never built
    assert "litellm_session_id_inferred" not in out["metadata"]
