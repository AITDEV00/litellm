"""Redis-backed lineage store.

Reads are Redis-authoritative when Redis is attached: the DualCache's own batch
path throttles repeated fetches of *missing* keys (~10s), which would let one
pod's stale "this hash does not exist" answer hide another pod's fresh teach.
Without Redis the DualCache degrades to per-pod in-memory. No local backfill:
with Redis attached every lookup goes to Redis, so a backfilled value is never read.

Lookups use RedisCache's public guarded raw MGET path when the backend offers
it, bypassing the service-logged cache helper while keeping the same 128-key
reverse windows. The public raw pipeline path is likewise used for
authoritative writes. Both are namespace-, cluster-, and circuit-breaker-guarded
by RedisCache; breaker-open and backend failures raise, which this store maps
to an explicit ``unavailable`` lookup result (or a failed teach) rather than a
cache miss, so callers never synthesize over uncertain reads. Test doubles and
non-Redis caches fall back to the typed cache reader.

Keys and records carry the lineage format version and chunk size. Legacy
unversioned keys written by a pre-versioning pod are read only when the
resolver's ``legacy_dual_read`` rollout flag is enabled.

Lookups search the chain newest-to-oldest in ``_LOOKUP_BATCH`` windows, so a
normal continuation is one small MGET rather than a full-history one. Writes are
a single authoritative pipeline; teaching is best-effort, failures are logged.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Final, Protocol, TypeAlias, cast, runtime_checkable

import meteorjson
from pydantic import ConfigDict, TypeAdapter, ValidationError
from typing_extensions import ReadOnly, TypedDict

from litellm.caching.redis_batch import RedisBatch, active_request_redis_batch
from litellm.caching.redis_cache import RedisCache, RedisCircuitBreakerOpenError
from litellm.caching.redis_cluster_cache import RedisClusterCache
from litellm.constants import SESSION_IDENTITY_CACHE_KEY_PREFIX
from litellm.router_utils.session_identity.config import DEFAULT_CHUNK_SIZE_BYTES
from litellm.router_utils.session_identity.lineage import (
    LINEAGE_FORMAT_VERSION,
    LineageLookupHit,
    LineageLookupMiss,
    LineageLookupResult,
    LineageLookupUnavailable,
    LineageMatch,
)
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

WriteEntry: TypeAlias = tuple[str, object, str]
RawWriteEntry: TypeAlias = tuple[str, str, int]


class _LineageRecordV2(TypedDict):
    session_id: ReadOnly[str]
    chain_len: ReadOnly[int]
    format_version: ReadOnly[int]
    chunk_size_bytes: ReadOnly[int]

    __pydantic_config__ = ConfigDict(extra="forbid")


_LINEAGE_RECORD_ADAPTER: Final = TypeAdapter(_LineageRecordV2)


@runtime_checkable
class _RawRedisReader(Protocol):
    async def async_raw_mget(self, keys: Sequence[str]) -> Sequence[object] | None: ...


@runtime_checkable
class _RawRedisWriter(Protocol):
    async def async_raw_set_pipeline(self, entries: Sequence[RawWriteEntry]) -> None: ...


class _RedisBackend(Protocol):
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
        self._raw_redis_reader: Final[_RawRedisReader | None] = (
            self._redis if isinstance(self._redis, _RawRedisReader) else None
        )
        self._raw_redis_writer: Final[_RawRedisWriter | None] = (
            self._redis if isinstance(self._redis, _RawRedisWriter) else None
        )
        self._memory: Final[_MemoryBackend | None] = (
            cast(  # cast-ok: runtime-injected cache backend narrowed by the protocol
                "_MemoryBackend | None", cache.in_memory_cache
            )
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

    def _request_batch(self) -> RedisBatch | None:
        if isinstance(self._redis, RedisCache) and not isinstance(self._redis, RedisClusterCache):
            return active_request_redis_batch(self._redis)
        return None

    async def _write(self, cache_list: tuple[WriteEntry, ...]) -> None:
        """Persist ``cache_list`` to the active backend, raising on failure.

        Redis: the request batch's SET pipeline when one is open (standalone
        clients only, where per-command errors surface), else the raw client
        pipeline, both under the cache's circuit breaker. In-memory: its own
        pipeline, which propagates. Either path surfaces failure, unlike the
        DualCache wrapper."""
        raw_writer: Final = self._raw_redis_writer
        if raw_writer is not None:
            request_batch: Final = self._request_batch()
            if request_batch is not None:
                await asyncio.gather(
                    *(
                        request_batch.set(key, value, ttl=self.ttl_seconds)
                        for key, value, _serialized in cache_list
                    )
                )
                return
            entries: Final = tuple((key, serialized, self.ttl_seconds) for key, _value, serialized in cache_list)
            await raw_writer.async_raw_set_pipeline(entries=entries)
        elif self._redis is not None:
            raise RuntimeError("session_identity: redis backend cannot persist lineage without raw pipeline API")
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
    ) -> LineageLookupResult:
        active_reader: Final = reader if reader is not None else self._reader()
        if active_reader is None or not chain:
            return LineageLookupMiss()
        raw_reader: Final = self._raw_redis_reader
        request_batch: Final = self._request_batch() if active_reader is self._redis else None
        total: Final = len(chain)
        for hi in range(total, 0, -_LOOKUP_BATCH):
            lo = max(0, hi - _LOOKUP_BATCH)
            keys = [self._key_for_prefix(prefix, node.hex()) for node in reversed(chain[lo:hi])]
            try:
                if request_batch is not None:
                    values_by_key = await request_batch.mget(keys)
                    values = [values_by_key.get(key) for key in keys]
                elif raw_reader is not None:
                    raw_values = await raw_reader.async_raw_mget(keys=keys)
                    values = list(raw_values) if raw_values is not None else []
                else:
                    raw = await active_reader.async_batch_get_cache(keys)
                    if not raw:
                        continue
                    values = [raw.get(k) for k in keys] if isinstance(raw, Mapping) else list(raw)
            except RedisCircuitBreakerOpenError:
                return LineageLookupUnavailable(reason="breaker_open")
            except Exception as e:  # noqa: BLE001  # model the failure; callers must not treat it as a miss
                verbose_logger.warning("session_identity: lineage lookup failed: %s", e)
                return LineageLookupUnavailable(reason="lookup_error")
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
                return LineageLookupHit(
                    match=LineageMatch(
                        session_id=record["session_id"], matched_depth=matched, taught_chain_len=record["chain_len"]
                    )
                )
        return LineageLookupMiss()

    async def lookup(self, chain: tuple[bytes, ...], model_group: str, scope: str) -> LineageLookupResult:
        reader: Final = self._reader()
        if reader is None or not chain:
            return LineageLookupMiss()
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._versioned_key_prefix(namespace, self.chunk_size_bytes)
        return await self._lookup_with_prefix(chain, prefix, reader)

    async def lookup_legacy(self, chain: tuple[bytes, ...], model_group: str, scope: str) -> LineageLookupResult:
        """Read lineage written by a pre-versioning pod under the unversioned key
        prefix. The caller builds ``chain`` with the legacy chunk size."""
        reader: Final = self._reader()
        if reader is None or not chain:
            return LineageLookupMiss()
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
        TTL. A different id, a fork/compaction, or a clean miss rewrites the full
        chain under the authoritative id (it supersedes any prior lineage). An
        unavailable lookup writes nothing, so an uncertain read can never
        overwrite existing lineage."""
        if not chain:
            return True
        namespace: Final = self._namespace_hash(model_group, scope)
        prefix: Final = self._versioned_key_prefix(namespace, self.chunk_size_bytes)
        lookup_result: Final = await self._lookup_with_prefix(chain, prefix)
        if isinstance(lookup_result, LineageLookupUnavailable):
            verbose_logger.warning(
                "session_identity: authoritative teach skipped; lineage lookup unavailable (%s)",
                lookup_result.reason,
            )
            return False
        match: Final = lookup_result.match if isinstance(lookup_result, LineageLookupHit) else None
        start_index = 0  # rebind-ok: narrowed to the continuation suffix when one is found
        if match is not None and match.session_id == session_id and match.is_continuation():
            start_index = match.matched_depth  # rebind-ok: narrowed to the continuation suffix
            if start_index >= len(chain):
                # exact repeat: refresh the last CONTENT node plus the terminal,
                # since the content node is the bridge a later continuation needs.
                start_index = max(0, len(chain) - 2)  # rebind-ok: refresh the tail nodes
        return await self._teach_with_prefix(chain, session_id, prefix, start_index)
