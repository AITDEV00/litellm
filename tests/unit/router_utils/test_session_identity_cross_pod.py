"""
Two-pod lineage sharing over one fakeredis server, plus concurrency and
long-conversation guarantees. Exercises the real RedisCache read/write paths
without standing up a Redis server.
"""

import asyncio
import hashlib
import json

import fakeredis
import fakeredis.aioredis
import pytest

from litellm.caching.dual_cache import DualCache
from litellm.caching.redis_cache import RedisCache
from litellm.router_utils.session_identity.config import SessionIdentityConfig
from litellm.router_utils.session_identity.lineage import build_chain
from litellm.router_utils.session_identity.resolver import SessionIdentityResolver
from litellm.router_utils.session_identity.views import project_request

MODEL = "moonshotai/Kimi-K3"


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
    assert await store.lookup(chain=chain, model_group=MODEL, scope="caller-1") is None

    await store.teach(chain=chain, session_id="sess-x", model_group=MODEL, scope="caller-1")
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="caller-1")
    assert hit is not None and hit.session_id == "sess-x"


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
    assert captured and captured[0] < len(chain2)  # wrote a suffix, not the full chain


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
    assert captured and captured[0] == len(chain)  # full teach under the new id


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
    assert hit is not None and hit.session_id == "sess-ns"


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
    assert captured and captured[0] < len(chain2)  # suffix, not the full chain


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
    assert captured and 0 < captured[0] <= 2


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
    assert hit is not None and hit.session_id == "sess-perf"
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
    assert hit is not None and hit.session_id == "sess-raw"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_mode", ["no_client", "init_raises"])
async def test_lookup_falls_back_when_raw_redis_client_unavailable(raw_mode):
    """If the raw Redis client cannot be obtained, lookup falls back to the
    connector reader's async_batch_get_cache path."""
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    class _ReaderOnly:
        def __init__(self, chain_len, chunk_size):
            self.chain_len = chain_len
            self.chunk_size = chunk_size
            self.calls = 0

        def init_async_client(self):
            if raw_mode == "init_raises":
                raise ConnectionError("no raw client")
            return object()

        def check_and_fix_namespace(self, key):
            return key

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
    assert hit is not None and hit.session_id == "sess-fallback"
    assert reader.calls == 1


@pytest.mark.asyncio
async def test_open_redis_circuit_breaker_skips_raw_network_and_fails_open():
    """S9: raw MGET and raw pipeline writes run under the RedisCache breaker.
    When the breaker is open, lookup and teach issue zero raw client calls and
    fail open."""
    from litellm.constants import REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD
    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)
    calls = []

    class _NeverTouchedClient:
        def pipeline(self, transaction=True):
            calls.append("pipeline")
            raise AssertionError("raw pipeline must not run while the breaker is open")

        async def mget(self, keys):
            calls.append("mget")
            raise AssertionError("raw mget must not run while the breaker is open")

    cache.redis_cache.init_async_client = lambda: _NeverTouchedClient()
    breaker = cache.redis_cache._circuit_breaker  # pyright: ignore[reportPrivateUsage]
    for _ in range(REDIS_CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        breaker.record_failure()
    assert breaker.is_open()

    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("breaker"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.lookup(chain=chain, model_group=MODEL, scope="s") is None
    assert await store.teach(chain=chain, session_id="sess-open", model_group=MODEL, scope="s") is False
    assert calls == []

    resolver = _resolver(cache)
    out = await _hook(resolver, {"model": MODEL, "messages": _big("breaker"), "metadata": {}})
    assert "litellm_session_id_inferred" not in out["metadata"]
    assert calls == []


@pytest.mark.asyncio
async def test_raw_mget_failure_feeds_redis_circuit_breaker():
    """S9: a connectivity failure on the raw MGET counts toward the shared
    RedisCache breaker, so the raw fast path cannot bypass failure tracking."""
    from redis.exceptions import ConnectionError as RedisConnectionError

    from litellm.router_utils.session_identity.store import SessionIdentityStore

    server = fakeredis.FakeServer()
    cache = _make_cache(server)

    class _FailingClient:
        async def mget(self, keys):
            raise RedisConnectionError("redis down")

    cache.redis_cache.init_async_client = lambda: _FailingClient()
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600, chunk_size_bytes=512)
    chain = build_chain(
        request=project_request({"messages": _big("fail"), "model": MODEL}),
        model_group=MODEL,
        cache_salt="",
        chunk_size=512,
    )
    assert await store.lookup(chain=chain, model_group=MODEL, scope="s") is None
    breaker = cache.redis_cache._circuit_breaker  # pyright: ignore[reportPrivateUsage]
    assert breaker._failure_count == 1  # pyright: ignore[reportPrivateUsage]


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

    resolver = _resolver(_make_cache(server), chunk_size_bytes=16384)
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
    assert primary is not None and primary.session_id == "sess-legacy-2048"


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
    assert await store_2048.lookup(chain=chain_2048, model_group=MODEL, scope="key:sk-test") is None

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
        assert await store_16384.lookup(chain=chain_16384, model_group=MODEL, scope="key:sk-test") is None
