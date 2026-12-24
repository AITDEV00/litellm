"""Redis-backed lineage store.

Reads are Redis-authoritative when Redis is attached: the DualCache's own batch
path throttles repeated fetches of *missing* keys (~10s), which would let one
pod's stale "this hash does not exist" answer hide another pod's fresh teach.
Without Redis the DualCache degrades to per-pod in-memory. No local backfill:
with Redis attached every lookup goes to Redis, so a backfilled value is never read.

When a raw async Redis client is available, lookups issue MGET through it
directly, bypassing the service-logged cache helper while keeping the same
128-key reverse windows and falling back to the cache reader otherwise. Both
that MGET and the authoritative write pipeline run under the RedisCache circuit
breaker, so an open breaker skips the network call and fails open.

Keys and records carry the lineage format version and chunk size, and lookups
can also read the unversioned keys written by a pre-versioning pod during a
rolling deploy.

Lookups search the chain newest-to-oldest in ``_LOOKUP_BATCH`` windows, so a
normal continuation is one small MGET rather than a full-history one. Writes are
a single authoritative pipeline; teaching is best-effort, failures are logged.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Final, Protocol, TypeAlias, TypeVar, cast

import meteorjson
from pydantic import ConfigDict, TypeAdapter, ValidationError
from typing_extensions import ReadOnly, TypedDict

from litellm.caching.redis_cache import (
    RedisCache,
    RedisCircuitBreaker,
    RedisCircuitBreakerOpenError,
    _run_under_circuit_breaker,  # pyright: ignore[reportPrivateUsage]  # same health signal as every RedisCache method
)
from litellm.constants import SESSION_IDENTITY_CACHE_KEY_PREFIX
from litellm.router_utils.session_identity.config import DEFAULT_CHUNK_SIZE_BYTES
from litellm.router_utils.session_identity.lineage import LINEAGE_FORMAT_VERSION, LineageMatch
from litellm.router_utils.session_identity.views import (
    CacheBatchResult,
    LineageCacheReader,
    parse_lineage_record,
)

if TYPE_CHECKING:
    from litellm.caching.dual_cache import DualCache

verbose_logger: Final = logging.getLogger("litellm")

_DEFAULT_TTL: Final = 86_400  # 24h idle, aligned with deployment_affinity_ttl_seconds
_LOOKUP_BATCH: Final = 128  # reverse-search window

_T: Final = TypeVar("_T")

WriteEntry: TypeAlias = tuple[str, object, str]


class _LineageRecordV2(TypedDict):
    session_id: ReadOnly[str]
    chain_len: ReadOnly[int]
    format_version: ReadOnly[int]
    chunk_size_bytes: ReadOnly[int]

    __pydantic_config__ = ConfigDict(extra="forbid")


_LINEAGE_RECORD_ADAPTER: Final = TypeAdapter(_LineageRecordV2)


class _AsyncPipeline(Protocol):
    async def __aenter__(self) -> _AsyncPipeline: ...

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None: ...

    def set(self, name: str, value: str, ex: int) -> object: ...

    async def execute(self) -> Sequence[object]: ...


class _AsyncRedisClient(Protocol):
    def pipeline(self, transaction: bool = True) -> _AsyncPipeline: ...

    async def mget(self, keys: Sequence[str]) -> Sequence[object] | None: ...


class _RedisBackend(Protocol):
    def init_async_client(self) -> _AsyncRedisClient: ...

    def check_and_fix_namespace(self, key: str) -> str: ...

    async def async_batch_get_cache(self, cache_keys: Sequence[str]) -> CacheBatchResult: ...


class _MemoryBackend(Protocol):
    async def async_set_cache_pipeline(
        self, cache_list: Sequence[tuple[str, object]], ttl: int | None = None
    ) -> object: ...

    async def async_batch_get_cache(self, cache_keys: Sequence[str]) -> CacheBatchResult: ...


class SessionIdentityStore:
    def __init__(
        self,
        cache: DualCache,
        ttl_seconds: int = _DEFAULT_TTL,
        chunk_size_bytes: int = DEFAULT_CHUNK_SIZE_BYTES,
    ):
        self.cache: Final = cache
        # Both read AND write go to the concrete backend, never the DualCache:
        # DualCache.async_set_cache_pipeline catches backend exceptions and logs
        # them without re-raising, so a write through it cannot prove it
        # persisted. teach().persisted must be truthful, so writes bypass it.
        self._redis: Final[_RedisBackend | None] = (
            cast(  # cast-ok: runtime-injected cache backend narrowed by the protocol
                "_RedisBackend | None", cache.redis_cache
            )
        )
        self._memory: Final[_MemoryBackend | None] = (
            cast(  # cast-ok: runtime-injected cache backend narrowed by the protocol
                "_MemoryBackend | None", cache.in_memory_cache
            )
        )
        self._breaker: Final[RedisCircuitBreaker | None] = (
            self._redis._circuit_breaker  # pyright: ignore[reportPrivateUsage]  # same breaker RedisCache's own methods use
            if isinstance(self._redis, RedisCache)
            else None
        )
        self.ttl_seconds = ttl_seconds
        self.chunk_size_bytes = chunk_size_bytes

    @staticmethod
    def _namespace_hash(model_group: str, scope: str) -> str:
        # hash the model/scope namespace so key length is bounded and the
        # separator can never be ambiguous, regardless of what either contains.
        return hashlib.blake2b(
            model_group.encode() + b"\x00" + scope.encode(), digest_size=16, person=b"litellm-sid"
        ).hexdigest()

    @staticmethod
    def _versioned_key_prefix(namespace: str, chunk_size_bytes: int) -> str:
        return f"{SESSION_IDENTITY_CACHE_KEY_PREFIX}:f{LINEAGE_FORMAT_VERSION}:c{chunk_size_bytes}:{namespace}"

    @staticmethod
    def _legacy_key_prefix(namespace: str) -> str:
        return f"{SESSION_IDENTITY_CACHE_KEY_PREFIX}:{namespace}"

    @staticmethod
    def _key_for_prefix(prefix: str, node_hex: str) -> str:
        return f"{prefix}:{node_hex}"

    def _reader(self) -> LineageCacheReader | None:
        return self._redis if self._redis is not None else self._memory

    async def _under_breaker(self, name: str, call: Callable[[], Awaitable[_T]]) -> _T:
        breaker: Final = self._breaker
        if breaker is None:
            return await call()
        return await _run_under_circuit_breaker(breaker, name, call)

    def _raw_mget_client(self) -> _AsyncRedisClient | None:
        redis_cache: Final = self._redis
        if redis_cache is None:
            return None
        try:
            init_client: Final = redis_cache.init_async_client
            check_namespace: Final = redis_cache.check_and_fix_namespace
        except AttributeError:  # test doubles may not expose the raw client path
            return None
        if not callable(init_client) or not callable(check_namespace):
            return None
        try:
            client: Final = init_client()
        except Exception:  # noqa: BLE001  # fall back to the cache reader path
            return None
        if not callable(getattr(client, "mget", None)) and not callable(getattr(client, "mget_nonatomic", None)):
            return None
        return client

    @staticmethod
    async def _raw_mget(client: _AsyncRedisClient, keys: Sequence[str]) -> Sequence[object] | None:
        cluster_mget: Final = getattr(client, "mget_nonatomic", None)
        if callable(cluster_mget):
            return await cast(  # cast-ok: cluster client mget_nonatomic is looked up dynamically
                "Callable[..., Awaitable[Sequence[object] | None]]", cluster_mget
            )(keys=keys)
        return await client.mget(keys=keys)

    async def _write_redis(self, cache_list: tuple[WriteEntry, ...]) -> None:
        redis_cache: Final = self._redis
        if redis_cache is None:
            raise RuntimeError("session_identity: no redis backend to teach to")
        client: Final = redis_cache.init_async_client()
        async with client.pipeline(transaction=False) as pipe:
            for key, _value, serialized_value in cache_list:
                # match the read path: RedisCache applies its namespace to
                # reads, so writes must too or teach/lookup disagree on keys.
                pipe.set(
                    name=redis_cache.check_and_fix_namespace(key=key),
                    value=serialized_value,
                    ex=self.ttl_seconds,
                )
            results: Final = await pipe.execute()
        for r in results:
            if isinstance(r, Exception):
                raise r

    async def _write(self, cache_list: tuple[WriteEntry, ...]) -> None:
        """Persist ``cache_list`` to the active backend, raising on failure.

        Redis: raw client pipeline under the cache's circuit breaker, raising on
        any per-command error. In-memory: its own pipeline, which propagates.
        Either path surfaces failure, unlike the DualCache wrapper."""
        if self._redis is not None:
            await self._under_breaker("session_identity_write", lambda: self._write_redis(cache_list))
        elif self._memory is not None:
            await self._memory.async_set_cache_pipeline(
                cache_list=[(key, value) for key, value, _serialized in cache_list], ttl=self.ttl_seconds
            )
        else:
            raise RuntimeError("session_identity: no cache backend to teach to")

    def _parse_v2_record(self, value: object) -> _LineageRecordV2 | None:
        try:
            raw: Final = meteorjson.loads(value) if isinstance(value, (str, bytes)) else value
            record: Final = _LINEAGE_RECORD_ADAPTER.validate_python(raw)
        except (meteorjson.JSONDecodeError, ValidationError):
            return None
        if record["format_version"] != LINEAGE_FORMAT_VERSION or record["chunk_size_bytes"] != self.chunk_size_bytes:
            return None
        return record

    async def _lookup_with_prefix(
        self, chain: tuple[bytes, ...], prefix: str, reader: LineageCacheReader | None = None, *, legacy: bool = False
    ) -> LineageMatch | None:
        active_reader: Final = reader if reader is not None else self._reader()
        if active_reader is None or not chain:
            return None
        raw_client: Final = self._raw_mget_client()
        redis_cache: Final = self._redis
        total: Final = len(chain)
        for hi in range(total, 0, -_LOOKUP_BATCH):
            lo = max(0, hi - _LOOKUP_BATCH)
            keys = [self._key_for_prefix(prefix, node.hex()) for node in reversed(chain[lo:hi])]
            try:
                if raw_client is not None and redis_cache is not None:
                    fixed_keys = [redis_cache.check_and_fix_namespace(key=key) for key in keys]
                    raw_values = await self._under_breaker(
                        "session_identity_mget", lambda: self._raw_mget(raw_client, fixed_keys)
                    )
                    values = list(raw_values) if raw_values is not None else []
                else:
                    raw = await active_reader.async_batch_get_cache(keys)
                    if not raw:
                        continue
                    values = [raw.get(k) for k in keys] if isinstance(raw, Mapping) else list(raw)
            except RedisCircuitBreakerOpenError:
                return None
            except Exception as e:  # noqa: BLE001  # fail-open: a cache miss routes normally
                verbose_logger.warning("session_identity: lineage lookup failed: %s", e)
                return None
            if not values:
                continue
            # Redis returns a Mapping keyed by key; in-memory returns a positional list.
            for offset, value in enumerate(values):
                if value is None:
                    continue
                record = parse_lineage_record(value) if legacy else self._parse_v2_record(value)
                if record is None:
                    continue
                matched = hi - offset  # offset 0 is the deepest node in this window
                return LineageMatch(
                    session_id=record["session_id"], matched_depth=matched, taught_chain_len=record["chain_len"]
                )
        return None

    async def lookup(self, chain: tuple[bytes, ...], model_group: str, scope: str) -> LineageMatch | None:
        reader: Final = self._reader()
        if reader is None or not chain:
            return None
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._versioned_key_prefix(namespace, self.chunk_size_bytes)
        return await self._lookup_with_prefix(chain, prefix, reader)

    async def lookup_legacy(self, chain: tuple[bytes, ...], model_group: str, scope: str) -> LineageMatch | None:
        """Read lineage written by a pre-versioning pod under the unversioned key
        prefix. The caller builds ``chain`` with the legacy chunk size."""
        reader: Final = self._reader()
        if reader is None or not chain:
            return None
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._legacy_key_prefix(namespace)
        return await self._lookup_with_prefix(chain, prefix, reader, legacy=True)

    async def _teach_with_prefix(
        self, chain: tuple[bytes, ...], session_id: str, prefix: str, start_index: int = 0
    ) -> bool:
        if not chain or not session_id:
            return True
        payload: Final = {
            "session_id": session_id,
            "chain_len": len(chain),
            "format_version": LINEAGE_FORMAT_VERSION,
            "chunk_size_bytes": self.chunk_size_bytes,
        }
        payload_json: Final = json.dumps(payload)
        cache_list: Final = tuple(
            (self._key_for_prefix(prefix, node.hex()), payload, payload_json) for node in chain[start_index:]
        )
        if not cache_list:
            return True
        try:
            await self._write(cache_list)
            return True
        except RedisCircuitBreakerOpenError:
            return False
        except Exception as e:  # noqa: BLE001  # fail-open: caller decides if an unpersisted lineage is fatal
            verbose_logger.warning("session_identity: lineage teach failed (%d keys): %s", len(cache_list), e)
            return False

    async def teach(
        self, chain: tuple[bytes, ...], session_id: str, model_group: str, scope: str, start_index: int = 0
    ) -> bool:
        """Write chain nodes -> session. Returns True when persisted (or nothing
        to write), False when the backend write failed. Failures are logged, not
        raised: the caller decides whether an unpersisted lineage is fatal."""
        if not chain or not session_id:
            return True
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._versioned_key_prefix(namespace, self.chunk_size_bytes)
        return await self._teach_with_prefix(chain, session_id, prefix, start_index)

    async def teach_authoritative(
        self, chain: tuple[bytes, ...], session_id: str, model_group: str, scope: str
    ) -> bool:
        """Teach an authoritative (explicit/header) id's grown history without
        rewriting the whole lineage each turn.

        Looks up existing lineage once. Same id + append-only continuation writes
        only the appended suffix; an exact repeat refreshes the deepest node's
        TTL. A different id, a fork/compaction, or no match rewrites the full
        chain under the authoritative id (it supersedes any prior lineage)."""
        if not chain:
            return True
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._versioned_key_prefix(namespace, self.chunk_size_bytes)
        match: Final = await self._lookup_with_prefix(chain, prefix)
        start_index = 0  # rebind-ok: narrowed to the continuation suffix when one is found
        if match is not None and match.session_id == session_id and match.is_continuation():
            start_index = match.matched_depth  # rebind-ok: narrowed to the continuation suffix
            if start_index >= len(chain):
                # exact repeat: refresh the last CONTENT node plus the terminal,
                # since the content node is the bridge a later continuation needs.
                start_index = max(0, len(chain) - 2)  # rebind-ok: refresh the tail nodes
        return await self._teach_with_prefix(chain, session_id, prefix, start_index)
