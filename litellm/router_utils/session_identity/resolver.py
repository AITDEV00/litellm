"""SessionIdentityResolver: infer a stable session id when the client sends none.

A CustomLogger pre-call callback, run before route_request -> Router.acompletion
-> DeploymentAffinityCheck. Whatever it stamps into ``metadata["session_id"]``
is what the affinity machinery pins on. LiteLLM stays the only router.

Precedence (highest first):
1. explicit ``metadata.session_id``          client-owned, pass through
2. declared ``prompt_cache_key`` / ``conversation``, resolved WITHOUT Redis
3. history lineage                            recover a previously taught id
4. synthesized                                fresh id for a new conversation

A policy-generated id is treated as absent (DeploymentAffinityCheck ignores
marked ids): the value is preserved under a side key, the marker removed, and an
inferred id stamped in its place.

Lineage is TAUGHT in this pre-call hook, synchronously, not in the success
callback: success logging is deferred off the request-critical path
(GLOBAL_LOGGING_WORKER), so a fast client could send turn 2 before turn 1's
teach lands, miss the lookup, and get a new id — defeating the pin. Teaching
here adds one Redis pipeline before routing but makes turn 1's lineage visible
to turn 2. The success callback is therefore unnecessary and removed.

Explicit/header ids short-circuit before request projection and chain building
so the common case does no hashing work. Shadow teaching of their history is
controlled by ``SessionIdentityConfig.shadow_teach`` (from
``SESSION_IDENTITY_SHADOW_TEACH``, default on to preserve baseline id recovery).

The hook never mutates ``data``: it returns a new dict carrying the updated
metadata bucket (copy-on-write). Covers only the OpenAI chat surface
(``completion``/``acompletion``); ``/v1/messages`` and Responses bypass this hook.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, cast

from litellm.constants import SESSION_ID_GENERATED_METADATA_KEY
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.core_helpers import get_metadata_variable_name_from_kwargs
from litellm.router_utils.session_identity.config import SessionIdentityConfig
from litellm.router_utils.session_identity.lineage import (
    LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
    IdentityResolution,
    LineageLookupHit,
    LineageLookupMiss,
    LineageLookupResult,
    LineageLookupUnavailable,
    LookupUnavailableReason,
    build_chain,
    declared_id,
    scoped_declared_session_id,
    synthesized_session_id,
)
from litellm.router_utils.session_identity.store import SessionIdentityStore
from litellm.router_utils.session_identity.views import RequestView, project_request

if TYPE_CHECKING:
    from litellm.caching.dual_cache import DualCache
    from litellm.proxy._types import UserAPIKeyAuth

verbose_logger: Final = logging.getLogger("litellm")

_SUPPORTED_CALL_TYPES: Final = frozenset({"completion", "acompletion"})

_META_SCOPE: Final = "_session_identity_scope"
_META_MODEL_GROUP: Final = "_session_identity_model_group"
_META_SOURCE: Final = "_session_identity_source"
_META_DECLARED: Final = "litellm_session_identity_declared"
_META_INFERRED: Final = "litellm_session_id_inferred"
_META_POLICY_GENERATED: Final = "litellm_session_id_policy_generated"

_GENERATED_KEYS: Final = frozenset({"session_id", SESSION_ID_GENERATED_METADATA_KEY})

# explicit/header ids larger than this are not shadow-taught into lineage
_MAX_TEACH_ID_LEN: Final = 4096


def _header_session_id(data: Mapping[str, object]) -> str | None:
    normalized: Final = data.get("litellm_session_id")
    if isinstance(normalized, str) and normalized:
        return normalized
    raw_header: Final = data.get("x-litellm-session-id")
    return raw_header if isinstance(raw_header, str) and raw_header else None


@dataclass(frozen=True, slots=True)
class _ResolutionDeferred:
    """Lineage state is uncertain; fail open without synthesizing or teaching."""

    reason: LookupUnavailableReason


class SessionIdentityResolver(CustomLogger):
    def __init__(self, config: SessionIdentityConfig | None = None, cache: "DualCache | None" = None):
        self.config: Final = config or SessionIdentityConfig()
        self._store: SessionIdentityStore | None = (
            SessionIdentityStore(
                cache=cache,
                ttl_seconds=self.config.ttl_seconds,
                chunk_size_bytes=self.config.chunk_size_bytes,
            )
            if cache is not None
            else None
        )

    def _store_for(self, cache: "DualCache") -> SessionIdentityStore | None:
        if not self.config.enabled or cache is None:
            return None
        if self._store is None or self._store.cache is not cache:
            self._store = SessionIdentityStore(
                cache=cache,
                ttl_seconds=self.config.ttl_seconds,
                chunk_size_bytes=self.config.chunk_size_bytes,
            )
        return self._store

    @staticmethod
    def _model_group(request: RequestView) -> str:
        model: Final = request.get("model")
        return model if isinstance(model, str) and model else "unknown"

    @staticmethod
    def _caller_scope(user_api_key_dict: "UserAPIKeyAuth") -> str:
        # Scope by virtual key, else authenticated JWT user id (matching
        # DeploymentAffinityCheck's caller identity), else anonymous. Without the
        # user_id fallback, two no-key JWT users would share one lineage scope.
        api_key: Final = getattr(user_api_key_dict, "api_key", None)
        if api_key:
            return f"key:{api_key}"
        user_id: Final = getattr(user_api_key_dict, "user_id", None)
        if user_id:
            return f"user:{user_id}"
        return "anonymous"

    async def _shadow_teach(
        self, store: SessionIdentityStore, chain: tuple[bytes, ...], model_group: str, scope: str, session_id: str
    ) -> None:
        """Record an explicit/header id's grown history (incremental, best-effort),
        so a later request that drops the id recovers the same affinity identity.
        Absurdly large ids are skipped: each lineage node would store a copy."""
        if len(session_id) > _MAX_TEACH_ID_LEN:
            return
        try:
            await store.teach_authoritative(chain=chain, session_id=session_id, model_group=model_group, scope=scope)
        except Exception as e:  # noqa: BLE001  # fail-open: teaching must never block a request
            verbose_logger.warning("session_identity: shadow teach failed: %s", e)

    async def _shadow_teach_explicit(
        self,
        store: SessionIdentityStore,
        data: Mapping[str, object],
        session_id: str,
        user_api_key_dict: "UserAPIKeyAuth",
    ) -> None:
        try:
            request: Final = project_request(data)
            model_group: Final = self._model_group(request)
            scope: Final = self._caller_scope(user_api_key_dict)
            chain: Final = build_chain(
                request=request,
                model_group=model_group,
                cache_salt=self.config.cache_salt,
                chunk_size=self.config.chunk_size_bytes,
            )
        except Exception as e:  # noqa: BLE001  # fail-open: inference must never block a request
            verbose_logger.warning("session_identity: shadow teach preparation failed: %s", e)
            return
        if chain:
            await self._shadow_teach(store, chain, model_group, scope, session_id)

    async def _lookup_legacy(
        self, store: SessionIdentityStore, request: RequestView, model_group: str, scope: str, chain: tuple[bytes, ...]
    ) -> LineageLookupResult:
        try:
            legacy_chain: Final = (
                chain
                if self.config.chunk_size_bytes == LEGACY_LINEAGE_CHUNK_SIZE_BYTES
                else build_chain(
                    request=request,
                    model_group=model_group,
                    cache_salt=self.config.cache_salt,
                    chunk_size=LEGACY_LINEAGE_CHUNK_SIZE_BYTES,
                )
            )
        except Exception as e:  # noqa: BLE001  # model the failure; callers must not synthesize over it
            verbose_logger.warning("session_identity: legacy chain build failed: %s", e)
            return LineageLookupUnavailable(reason="chain_build_error")
        if not legacy_chain:
            return LineageLookupMiss()
        try:
            return await store.lookup_legacy(chain=legacy_chain, model_group=model_group, scope=scope)
        except Exception as e:  # noqa: BLE001  # model the failure; callers must not synthesize over it
            verbose_logger.warning("session_identity: legacy lineage lookup failed: %s", e)
            return LineageLookupUnavailable(reason="lookup_error")

    async def _resolve(
        self, store: SessionIdentityStore, request: RequestView, chain: tuple[bytes, ...], model_group: str, scope: str
    ) -> IdentityResolution | _ResolutionDeferred | None:
        declared: Final = declared_id(request)
        if declared is not None:
            return IdentityResolution(
                session_id=scoped_declared_session_id(declared, model_group, scope),
                matched_depth=0,
                source="declared",
                declared=declared,
            )
        if not chain:
            return None
        try:
            lookup_result: Final = await store.lookup(chain=chain, model_group=model_group, scope=scope)
        except Exception as e:  # noqa: BLE001  # model the failure; callers must not synthesize over it
            verbose_logger.warning("session_identity: lineage lookup failed: %s", e)
            return _ResolutionDeferred(reason="lookup_error")
        if isinstance(lookup_result, LineageLookupUnavailable):
            verbose_logger.warning(
                "session_identity: lineage lookup unavailable (%s); routing without inference", lookup_result.reason
            )
            return _ResolutionDeferred(reason=lookup_result.reason)
        if isinstance(lookup_result, LineageLookupMiss) and self.config.legacy_dual_read:
            legacy_result: Final = await self._lookup_legacy(store, request, model_group, scope, chain)
            if isinstance(legacy_result, LineageLookupUnavailable):
                verbose_logger.warning(
                    "session_identity: legacy lineage lookup unavailable (%s); routing without inference",
                    legacy_result.reason,
                )
                return _ResolutionDeferred(reason=legacy_result.reason)
            if isinstance(legacy_result, LineageLookupHit) and legacy_result.match.is_continuation():
                # matched depth is in legacy-chain units; teach the full current chain
                return IdentityResolution(session_id=legacy_result.match.session_id, matched_depth=0, source="history")
        if isinstance(lookup_result, LineageLookupHit) and lookup_result.match.is_continuation():
            return IdentityResolution(
                session_id=lookup_result.match.session_id,
                matched_depth=lookup_result.match.matched_depth,
                source="history",
            )
        return IdentityResolution(
            session_id=synthesized_session_id(chain=chain, model_group=model_group, scope=scope),
            matched_depth=0,
            source="synthesized",
        )

    async def _teach_resolution(
        self,
        store: SessionIdentityStore,
        chain: tuple[bytes, ...],
        resolution: IdentityResolution,
        model_group: str,
        scope: str,
    ) -> bool:
        if resolution.source == "declared":
            return await store.teach_authoritative(
                chain=chain, session_id=resolution.session_id, model_group=model_group, scope=scope
            )
        start_index: Final = (
            min(resolution.matched_depth, max(0, len(chain) - 2)) if resolution.source == "history" else 0
        )
        return await store.teach(
            chain=chain,
            session_id=resolution.session_id,
            model_group=model_group,
            scope=scope,
            start_index=start_index,
        )

    async def async_pre_call_hook(
        self,
        user_api_key_dict: "UserAPIKeyAuth",
        cache: "DualCache",
        data: dict[str, object],  # mutable-ok: CustomLogger callback contract supplies/expects a request dict
        call_type: str,
    ) -> dict[str, object]:  # mutable-ok: CustomLogger callback returns a request dict
        if call_type not in _SUPPORTED_CALL_TYPES:
            return data
        store: Final = self._store_for(cache)
        if store is None:
            return data

        request_data: Final[Mapping[str, object]] = data
        metadata_key: Final = get_metadata_variable_name_from_kwargs(request_data)
        raw_metadata: Final = request_data.get(metadata_key)
        metadata: Final[Mapping[str, object]] = (
            cast(Mapping[str, object], raw_metadata)  # cast-ok: isinstance(Mapping) erases key/value types
            if isinstance(raw_metadata, Mapping)
            else {}
        )
        existing: Final = metadata.get("session_id")
        generated: Final = bool(metadata.get(SESSION_ID_GENERATED_METADATA_KEY))
        header_id: Final = _header_session_id(request_data)

        explicit_id: Final = existing if isinstance(existing, str) and existing and not generated else header_id
        if isinstance(explicit_id, str) and explicit_id:
            if self.config.shadow_teach:
                await self._shadow_teach_explicit(
                    store=store, data=request_data, session_id=explicit_id, user_api_key_dict=user_api_key_dict
                )
            return data

        try:
            request: Final = project_request(request_data)
        except Exception as e:  # noqa: BLE001  # fail-open: inference must never block a request
            verbose_logger.warning("session_identity: request projection failed, routing normally: %s", e)
            return data
        model_group: Final = self._model_group(request)
        scope: Final = self._caller_scope(user_api_key_dict)

        # Build the chain once and thread it through resolution and teaching.
        try:
            chain: Final = build_chain(
                request=request,
                model_group=model_group,
                cache_salt=self.config.cache_salt,
                chunk_size=self.config.chunk_size_bytes,
            )
        except Exception as e:  # noqa: BLE001  # fail-open: inference must never block a request
            verbose_logger.warning("session_identity: chain build failed, routing normally: %s", e)
            return data

        try:
            resolution: Final = await self._resolve(
                store=store, request=request, chain=chain, model_group=model_group, scope=scope
            )
        except Exception as e:  # noqa: BLE001  # fail-open: inference must never block a request
            verbose_logger.warning("session_identity: resolution failed, routing normally: %s", e)
            return data

        if isinstance(resolution, _ResolutionDeferred):
            return data
        if resolution is None or not resolution.session_id:
            return data

        # Teach synchronously so the next request's pre-call lookup sees it. A
        # fresh synthesized identity is only recoverable if this write persists;
        # if it doesn't, fail open rather than pin an unrecoverable session id.
        if chain:
            try:
                persisted: Final = await self._teach_resolution(
                    store=store, chain=chain, resolution=resolution, model_group=model_group, scope=scope
                )
                if resolution.source == "synthesized" and not persisted:
                    verbose_logger.warning(
                        "session_identity: synthesized lineage not persisted; routing without an inferred id"
                    )
                    return data
            except Exception as e:  # noqa: BLE001  # fail-open: teaching must never block a request
                verbose_logger.warning("session_identity: teach failed: %s", e)
                if resolution.source == "synthesized":
                    return data

        removals: Final = _GENERATED_KEYS if generated else frozenset()
        new_metadata: Final = {
            **{k: v for k, v in metadata.items() if k not in removals},
            "session_id": resolution.session_id,
            _META_INFERRED: True,
            _META_SCOPE: scope,
            _META_MODEL_GROUP: model_group,
            _META_SOURCE: resolution.source,
            **({_META_DECLARED: resolution.declared} if resolution.declared else {}),
            **({_META_POLICY_GENERATED: existing} if generated and isinstance(existing, str) else {}),
        }
        return {**data, metadata_key: new_metadata}


# Proxy callback loader entry point: litellm_settings.callbacks dotted paths
# must resolve to a CustomLogger instance, not a class. Constructed with no
# cache; the real DualCache is bound per-request in _store_for, and config
# (SESSION_IDENTITY_ENABLED, TTL, ...) is read from env at import.
proxy_handler_instance: Final = SessionIdentityResolver()
