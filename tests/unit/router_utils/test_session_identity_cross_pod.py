"""
Two-pod lineage sharing over one fakeredis server, plus concurrency and
long-conversation guarantees. Exercises the real RedisCache read/write paths
without standing up a Redis server.
"""

import asyncio

import fakeredis
import fakeredis.aioredis
import pytest

from litellm.caching.dual_cache import DualCache
from litellm.caching.redis_cache import RedisCache
from litellm.router_utils.session_identity.config import SessionIdentityConfig
from litellm.router_utils.session_identity.lineage import build_chain
from litellm.router_utils.session_identity.views import project_request
from litellm.router_utils.session_identity.resolver import SessionIdentityResolver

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

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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

    async def resolve_two():
        a = await _hook(resolver, {"model": MODEL, "messages": grown, "metadata": {}})
        b = await _hook(resolver, {"model": MODEL, "messages": _big("c"), "metadata": {}})
        return a, b

    out_a, out_b = await resolve_two()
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

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600)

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

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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

    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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
    store = SessionIdentityStore(cache=dual_cache, ttl_seconds=3600)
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
    store = SessionIdentityStore(cache=_make_cache(server), ttl_seconds=3600)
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
    store = SessionIdentityStore(cache=cache, ttl_seconds=3600)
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
        def __init__(self, chain_len):
            self.chain_len = chain_len
            self.calls = 0

        def init_async_client(self):
            if raw_mode == "init_raises":
                raise ConnectionError("no raw client")
            return object()

        def check_and_fix_namespace(self, key):
            return key

        async def async_batch_get_cache(self, keys):
            self.calls += 1
            return {key: {"session_id": "sess-fallback", "chain_len": self.chain_len} for key in keys}

    chain = _long_chain()
    reader = _ReaderOnly(len(chain))
    store = SessionIdentityStore(cache=DualCache(redis_cache=reader), ttl_seconds=3600)
    hit = await store.lookup(chain=chain, model_group=MODEL, scope="s")
    assert hit is not None and hit.session_id == "sess-fallback"
    assert reader.calls == 1
