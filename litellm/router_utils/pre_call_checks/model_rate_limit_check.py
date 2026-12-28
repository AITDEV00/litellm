"""
Enforce TPM/RPM or separate ITPM/OTPM rate limits set on model deployments.

When enabled via router_settings.optional_pre_call_checks: ["enforce_model_rate_limits"]

- tpm/rpm: combined TPM + optional RPM (legacy)
- itpm/otpm: separate input/output tokens per minute

When a deployment sets both itpm/otpm and tpm/rpm, both are enforced. A warning
is logged the first time such a deployment is seen.
"""

import contextlib
import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final, Literal

import httpx

import litellm
from litellm._internal_context import with_service_target
from litellm._logging import verbose_router_logger
from litellm.caching.dual_cache import DualCache
from litellm.caching.redis_cache import RedisCircuitBreakerOpenError
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.gemini.empty_image_response import (
    SETTLED_BY_THE_ASYNC_FAILURE_HOOK,
    billed_deployment_tokens,
    success_tokens_without_failed_image_answers,
)
from litellm.router_utils.pre_call_checks.io_token_rate_limit_check import (
    ITPM_RESERVED_KEY,
    async_io_token_pre_call_check,
    async_io_token_reconcile_success,
    async_io_token_refund_failure,
    deployment_has_io_token_limits,
    get_io_token_rate_limit_request_kwargs,
    io_token_pre_call_check,
    io_token_reconcile_success,
    io_token_refund_failure,
)
from litellm.router_utils.routing_read_batch import ROUTER_USAGE_TARGET
from litellm.types.router import RouterErrors
from litellm.types.utils import StandardLoggingPayload
from litellm.utils import get_utc_datetime

if TYPE_CHECKING:
    from opentelemetry.trace import Span as _Span

    Span = _Span
else:
    Span = Any


def _as_mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _v2_tpm_counter_active() -> bool:
    from litellm.router_strategy.lowest_tpm_rpm_v2 import LowestTPMLoggingHandler_v2

    return any(isinstance(callback, LowestTPMLoggingHandler_v2) for callback in litellm.callbacks)


class RoutingArgs:
    ttl: int = 60  # 1min (RPM/TPM expire key)


class ModelRateLimitingCheck(CustomLogger):
    """
    Pre-call check that enforces TPM/RPM or ITPM/OTPM limits on model deployments.

    This check runs before each request and raises a RateLimitError
    if the deployment has exceeded its configured TPM or RPM limits.

    Unlike the usage-based-routing strategy which uses limits for routing decisions,
    this check actively enforces those limits across ALL routing strategies.
    """

    def __init__(self, dual_cache: DualCache):
        self.dual_cache = dual_cache
        # model_ids already warned about itpm/otpm + tpm/rpm on the same deployment,
        # so the warning is logged once per deployment rather than per request.
        self._io_token_conflict_warned_ids: set[str] = set()
        self._known_model_tpm_finite: dict[str, bool] = {}  # mutable-ok: per-deployment finite-TPM lookup cache

    def _warn_io_token_and_tpm_rpm_coexist_once(self, deployment: dict) -> None:
        tpm_limit, rpm_limit = self._get_deployment_limits(deployment)
        if tpm_limit is None and rpm_limit is None:
            return
        model_id: Final = deployment.get("model_info", {}).get("id")
        # Dedup per deployment id; if there is no id (degenerate config) don't
        # collapse every such deployment onto one key - warn each time instead.
        if model_id is not None:
            if model_id in self._io_token_conflict_warned_ids:
                return
            self._io_token_conflict_warned_ids.add(str(model_id))
        verbose_router_logger.warning(
            "Deployment '%s' configures itpm/otpm alongside tpm/rpm; both limit types are enforced on this deployment",
            model_id,
        )

    def _refund_io_token_reservation_if_any(self) -> None:
        request_kwargs: Final = get_io_token_rate_limit_request_kwargs()
        if request_kwargs is not None:
            io_token_refund_failure(self.dual_cache, request_kwargs)

    async def _async_refund_io_token_reservation_if_any(
        self,
        parent_otel_span: Span | None = None,
    ) -> None:
        request_kwargs: Final = get_io_token_rate_limit_request_kwargs()
        if request_kwargs is not None:
            await async_io_token_refund_failure(
                self.dual_cache,
                request_kwargs,
                parent_otel_span=parent_otel_span,
            )

    @staticmethod
    def _deployment_limit(deployment: Mapping[str, object], field: Literal["tpm", "rpm"]) -> int | float | None:
        for container in (
            deployment,
            _as_mapping(deployment.get("litellm_params")),
            _as_mapping(deployment.get("model_info")),
        ):
            value = container.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
        return None

    def _get_deployment_limits(
        self, deployment: Mapping[str, object]
    ) -> tuple[int | float | None, int | float | None]:
        """
        Extract TPM and RPM limits from a deployment configuration.

        Checks in order:
        1. Top-level 'tpm'/'rpm' fields
        2. litellm_params.tpm/rpm
        3. model_info.tpm/rpm

        Returns:
            Tuple of (tpm_limit, rpm_limit)
        """
        return self._deployment_limit(deployment, "tpm"), self._deployment_limit(deployment, "rpm")

    @staticmethod
    def _is_finite_limit(limit: float | None) -> bool:
        return limit is not None and math.isfinite(limit)

    def _finite_deployment_limits(
        self, deployment: Mapping[str, object]
    ) -> tuple[int | float | None, int | float | None]:
        raw_tpm_limit, raw_rpm_limit = self._get_deployment_limits(deployment)
        tpm_limit: Final = raw_tpm_limit if self._is_finite_limit(raw_tpm_limit) else None
        rpm_limit: Final = raw_rpm_limit if self._is_finite_limit(raw_rpm_limit) else None
        model_id: Final = _as_mapping(deployment.get("model_info")).get("id")
        if model_id is not None:
            self._known_model_tpm_finite[str(model_id)] = tpm_limit is not None
        return tpm_limit, rpm_limit

    def _should_count_tpm(self, kwargs: Mapping[str, object]) -> bool:
        if _v2_tpm_counter_active():
            return False
        standard_logging_object: Final = kwargs.get("standard_logging_object")
        model_id: Final = (
            standard_logging_object.get("model_id")
            if isinstance(standard_logging_object, Mapping)
            else kwargs.get("model_id")
        )
        if model_id is not None:
            known: Final = self._known_model_tpm_finite.get(str(model_id))
            if known is not None:
                return known
        if not (
            "tpm" in kwargs
            or isinstance(kwargs.get("litellm_params"), Mapping)
            or isinstance(kwargs.get("model_info"), Mapping)
        ):
            return True
        return self._is_finite_limit(self._deployment_limit(kwargs, "tpm"))

    def _get_cache_keys(self, deployment: dict, current_minute: str) -> tuple[str, str]:
        """Get the cache keys for TPM and RPM tracking."""
        model_id: Final = deployment.get("model_info", {}).get("id")
        deployment_name: Final = deployment.get("litellm_params", {}).get("model")

        tpm_key: Final = f"{model_id}:{deployment_name}:tpm:{current_minute}"
        rpm_key: Final = f"{model_id}:{deployment_name}:rpm:{current_minute}"

        return tpm_key, rpm_key

    @with_service_target(ROUTER_USAGE_TARGET)
    def _get_current_tpm(self, tpm_key: str, tpm_limit: int) -> int | None:
        local_tpm: Final = self.dual_cache.get_cache(key=tpm_key, local_only=True)
        redis_cache: Final = self.dual_cache.redis_cache
        if redis_cache is None or (local_tpm is not None and local_tpm >= tpm_limit):
            return local_tpm
        try:
            return redis_cache.get_cache(key=tpm_key)
        except RedisCircuitBreakerOpenError:
            return local_tpm

    @with_service_target(ROUTER_USAGE_TARGET)
    async def _async_get_current_tpm(self, tpm_key: str, tpm_limit: int, parent_otel_span: Span | None) -> int | None:
        local_tpm: Final = await self.dual_cache.async_get_cache(key=tpm_key, local_only=True)
        redis_cache: Final = self.dual_cache.redis_cache
        if redis_cache is None or (local_tpm is not None and local_tpm >= tpm_limit):
            return local_tpm
        try:
            return await redis_cache.async_get_cache(key=tpm_key, parent_otel_span=parent_otel_span)
        except RedisCircuitBreakerOpenError:
            return local_tpm

    @with_service_target(ROUTER_USAGE_TARGET)
    def pre_call_check(self, deployment: dict) -> dict | None:
        """
        Synchronous pre-call check for model rate limits.

        Raises RateLimitError if deployment exceeds TPM/RPM limits.
        """
        try:
            io_reservation_made = False
            if deployment_has_io_token_limits(deployment):
                self._warn_io_token_and_tpm_rpm_coexist_once(deployment)
                io_token_pre_call_check(
                    self.dual_cache,
                    deployment,
                )
                io_reservation_made = True

            tpm_limit, rpm_limit = self._finite_deployment_limits(deployment)

            # If no limits are set, allow the request
            if tpm_limit is None and rpm_limit is None:
                return deployment

            from litellm.proxy.hooks.dynamic_rate_limiter_v3_htb import htb_priority

            if htb_priority.get() is not None:
                return deployment

            dt: Final = get_utc_datetime()
            current_minute: Final = dt.strftime("%H-%M")
            tpm_key, rpm_key = self._get_cache_keys(deployment, current_minute)

            model_id: Final = deployment.get("model_info", {}).get("id")
            model_name: Final = deployment.get("litellm_params", {}).get("model")
            model_group: Final = deployment.get("model_name", "")

            # Check TPM limit
            if tpm_limit is not None:
                current_tpm: Final = self._get_current_tpm(tpm_key, tpm_limit)
                if current_tpm is not None and current_tpm >= tpm_limit:
                    raise litellm.RateLimitError(
                        message=f"Model rate limit exceeded. TPM limit={tpm_limit}, current usage={current_tpm}",
                        llm_provider="",
                        model=model_name,
                        response=httpx.Response(
                            status_code=429,
                            content=f"{RouterErrors.user_defined_ratelimit_error.value} tpm limit={tpm_limit}. current usage={current_tpm}. id={model_id}, model_group={model_group}",
                            headers={"retry-after": str(60)},
                            request=httpx.Request(
                                method="model_rate_limit_check",
                                url="https://github.com/BerriAI/litellm",
                            ),
                        ),
                    )

            # Check RPM limit (atomic increment-first to avoid race conditions)
            if rpm_limit is not None:
                current_rpm: Final = self.dual_cache.increment_cache(key=rpm_key, value=1, ttl=RoutingArgs.ttl)
                if current_rpm is not None and current_rpm > rpm_limit:
                    raise litellm.RateLimitError(
                        message=f"Model rate limit exceeded. RPM limit={rpm_limit}, current usage={current_rpm}",
                        llm_provider="",
                        model=model_name,
                        response=httpx.Response(
                            status_code=429,
                            content=f"{RouterErrors.user_defined_ratelimit_error.value} rpm limit={rpm_limit}. current usage={current_rpm}. id={model_id}, model_group={model_group}",
                            headers={"retry-after": str(60)},
                            request=httpx.Request(
                                method="model_rate_limit_check",
                                url="https://github.com/BerriAI/litellm",
                            ),
                        ),
                    )

            return deployment

        except litellm.RateLimitError:
            if io_reservation_made:
                self._refund_io_token_reservation_if_any()
            raise
        except Exception as e:
            verbose_router_logger.debug("Error in ModelRateLimitingCheck.pre_call_check: %s", e)
            # Don't fail the request if rate limit check fails
            return deployment

    @with_service_target(ROUTER_USAGE_TARGET)
    async def async_pre_call_check(self, deployment: dict, parent_otel_span: Span | None = None) -> dict | None:
        """
        Async pre-call check for model rate limits.

        Raises RateLimitError if deployment exceeds TPM/RPM or ITPM/OTPM limits.
        """
        try:
            io_reservation_made = False
            if deployment_has_io_token_limits(deployment):
                self._warn_io_token_and_tpm_rpm_coexist_once(deployment)
                await async_io_token_pre_call_check(
                    self.dual_cache,
                    deployment,
                    parent_otel_span=parent_otel_span,
                )
                io_reservation_made = True

            tpm_limit, rpm_limit = self._finite_deployment_limits(deployment)

            # If no limits are set, allow the request
            if tpm_limit is None and rpm_limit is None:
                return deployment

            from litellm.proxy.hooks.dynamic_rate_limiter_v3_htb import htb_priority

            if htb_priority.get() is not None:
                return deployment

            dt: Final = get_utc_datetime()
            current_minute: Final = dt.strftime("%H-%M")
            tpm_key, rpm_key = self._get_cache_keys(deployment, current_minute)

            model_id: Final = deployment.get("model_info", {}).get("id")
            model_name: Final = deployment.get("litellm_params", {}).get("model")
            model_group: Final = deployment.get("model_name", "")

            # Check TPM limit
            if tpm_limit is not None:
                current_tpm: Final = await self._async_get_current_tpm(tpm_key, tpm_limit, parent_otel_span)
                if current_tpm is not None and current_tpm >= tpm_limit:
                    raise litellm.RateLimitError(
                        message=f"Model rate limit exceeded. TPM limit={tpm_limit}, current usage={current_tpm}",
                        llm_provider="",
                        model=model_name,
                        response=httpx.Response(
                            status_code=429,
                            content=f"{RouterErrors.user_defined_ratelimit_error.value} tpm limit={tpm_limit}. current usage={current_tpm}. id={model_id}, model_group={model_group}",
                            headers={"retry-after": str(60)},
                            request=httpx.Request(
                                method="model_rate_limit_check",
                                url="https://github.com/BerriAI/litellm",
                            ),
                        ),
                        num_retries=0,  # Don't retry - return 429 immediately
                    )

            # Check RPM limit (atomic increment-first to avoid race conditions)
            if rpm_limit is not None:
                current_rpm: Final = await self.dual_cache.async_increment_cache(
                    key=rpm_key,
                    value=1,
                    ttl=RoutingArgs.ttl,
                    parent_otel_span=parent_otel_span,
                )
                if current_rpm is not None and current_rpm > rpm_limit:
                    raise litellm.RateLimitError(
                        message=f"Model rate limit exceeded. RPM limit={rpm_limit}, current usage={current_rpm}",
                        llm_provider="",
                        model=model_name,
                        response=httpx.Response(
                            status_code=429,
                            content=f"{RouterErrors.user_defined_ratelimit_error.value} rpm limit={rpm_limit}. current usage={current_rpm}. id={model_id}, model_group={model_group}",
                            headers={"retry-after": str(60)},
                            request=httpx.Request(
                                method="model_rate_limit_check",
                                url="https://github.com/BerriAI/litellm",
                            ),
                        ),
                        num_retries=0,  # Don't retry - return 429 immediately
                    )

            return deployment

        except litellm.RateLimitError:
            if io_reservation_made:
                await self._async_refund_io_token_reservation_if_any(parent_otel_span=parent_otel_span)
            raise
        except Exception as e:
            verbose_router_logger.debug("Error in ModelRateLimitingCheck.async_pre_call_check: %s", e)
            # Don't fail the request if rate limit check fails
            return deployment

    @with_service_target(ROUTER_USAGE_TARGET)
    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        from litellm.litellm_core_utils.core_helpers import (
            get_parent_otel_span_from_kwargs,
        )

        try:
            standard_logging_object: Final[StandardLoggingPayload | None] = kwargs.get("standard_logging_object")

            # IO token reconciliation works purely from the cache keys stashed in
            # kwargs/metadata, so it must run before the model_id guard below
            # (which only the TPM-tracking path needs). Otherwise a request whose
            # standard_logging_object lacks model_id would never return its
            # reservation, leaving the counter elevated until the TTL expires.
            slo_metadata: Final = (standard_logging_object.get("metadata") or {}) if standard_logging_object else {}
            kwargs_metadata: Final = kwargs.get("metadata") or {}
            if ITPM_RESERVED_KEY in slo_metadata or ITPM_RESERVED_KEY in kwargs_metadata:
                await async_io_token_reconcile_success(
                    self.dual_cache,
                    kwargs,
                    response_obj,
                    parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
                )
                # Fall through: a deployment can also configure tpm/rpm alongside
                # itpm/otpm, and that path's pre-call check reads the tpm_key
                # counter tracked below, so it must still be incremented here.

            if standard_logging_object is None:
                return

            model_id: Final = standard_logging_object.get("model_id")
            if model_id is None:
                return

            total_tokens: Final = success_tokens_without_failed_image_answers(
                kwargs, standard_logging_object.get("total_tokens", 0)
            )
            model: Final = standard_logging_object.get("hidden_params", {}).get("litellm_model_name")

            verbose_router_logger.debug(
                "[TPM TRACKING] model_id=%s, total_tokens=%s, model=%s", model_id, total_tokens, model
            )

            if not model or not total_tokens:
                return
            if not self._should_count_tpm(kwargs):
                return

            await self._async_count_tokens(
                f"{model_id}",
                f"{model}",
                int(total_tokens),
                parent_otel_span=get_parent_otel_span_from_kwargs(kwargs),
            )

        except Exception as e:
            verbose_router_logger.debug("Error in ModelRateLimitingCheck.async_log_success_event: %s", e)

    def _tpm_key(self, model_id: str, model: str) -> str:
        return f"{model_id}:{model}:tpm:{get_utc_datetime().strftime('%H-%M')}"

    async def _async_count_tokens(
        self,
        model_id: str,
        model: str,
        tokens: int,
        parent_otel_span: Span | None = None,
    ) -> None:
        tpm_key: Final = self._tpm_key(model_id, model)
        verbose_router_logger.debug("[TPM TRACKING] Incrementing %s by %s", tpm_key, tokens)
        await self.dual_cache.async_increment_cache_post_call(
            key=tpm_key, value=tokens, ttl=RoutingArgs.ttl, parent_otel_span=parent_otel_span
        )

    def _count_tokens(self, model_id: str, model: str, tokens: int) -> None:
        self.dual_cache.increment_cache(key=self._tpm_key(model_id, model), value=tokens, ttl=RoutingArgs.ttl)

    async def async_log_failure_event(
        self, kwargs: Mapping[str, object], response_obj: object, start_time: object, end_time: object
    ) -> None:
        from litellm.litellm_core_utils.core_helpers import (
            get_parent_otel_span_from_kwargs,
        )

        # Never fail the primary logging pipeline over an io-token refund or usage error.
        with contextlib.suppress(Exception):
            parent_otel_span: Final = get_parent_otel_span_from_kwargs(kwargs)
            billed: Final = billed_deployment_tokens(kwargs)
            if billed is None:
                await async_io_token_refund_failure(self.dual_cache, kwargs, parent_otel_span=parent_otel_span)
                return
            await async_io_token_reconcile_success(self.dual_cache, kwargs, None, parent_otel_span=parent_otel_span)
            if self._should_count_tpm(kwargs):
                await self._async_count_tokens(
                    billed.deployment_id,
                    billed.deployment_name,
                    billed.tokens,
                    parent_otel_span=parent_otel_span,
                )

    @with_service_target(ROUTER_USAGE_TARGET)
    def log_success_event(self, kwargs, response_obj, start_time, end_time):
        """
        Sync version of tracking TPM usage after successful request.
        Always tracks tokens - the pre-call check handles enforcement.
        """
        try:
            standard_logging_object: Final[StandardLoggingPayload | None] = kwargs.get("standard_logging_object")
            slo_metadata: Final = (standard_logging_object.get("metadata") or {}) if standard_logging_object else {}
            kwargs_metadata: Final = kwargs.get("metadata") or {}
            if ITPM_RESERVED_KEY in slo_metadata or ITPM_RESERVED_KEY in kwargs_metadata:
                io_token_reconcile_success(
                    self.dual_cache,
                    kwargs,
                    response_obj,
                )
                # Fall through: a deployment can also configure tpm/rpm alongside
                # itpm/otpm, and that path's pre-call check reads the tpm_key
                # counter tracked below, so it must still be incremented here.

            if standard_logging_object is None:
                return

            model_id: Final = standard_logging_object.get("model_id")
            if model_id is None:
                return

            total_tokens: Final = success_tokens_without_failed_image_answers(
                kwargs, standard_logging_object.get("total_tokens", 0)
            )
            model: Final = standard_logging_object.get("hidden_params", {}).get("litellm_model_name")

            if not model or not total_tokens:
                return
            if not self._should_count_tpm(kwargs):
                return

            self._count_tokens(f"{model_id}", f"{model}", int(total_tokens))

        except Exception as e:
            verbose_router_logger.debug("Error in ModelRateLimitingCheck.log_success_event: %s", e)

    def log_failure_event(
        self, kwargs: Mapping[str, object], response_obj: object, start_time: object, end_time: object
    ) -> None:
        with contextlib.suppress(Exception):
            billed: Final = billed_deployment_tokens(kwargs)
            if billed is None:
                io_token_refund_failure(self.dual_cache, kwargs)
                return
            if kwargs.get("call_type") in SETTLED_BY_THE_ASYNC_FAILURE_HOOK:
                return
            io_token_reconcile_success(self.dual_cache, kwargs, None)
            if self._should_count_tpm(kwargs):
                self._count_tokens(billed.deployment_id, billed.deployment_name, billed.tokens)
