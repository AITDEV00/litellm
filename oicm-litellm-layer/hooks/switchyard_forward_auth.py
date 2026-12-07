"""Restore the caller's own gateway credential onto Switchyard-bound requests.

`adeo/auto` is a normal LiteLLM deployment pointing at an in-cluster Switchyard.
Switchyard's routes answer by calling back into this same gateway for a
concrete child model, and its `llm_client` sets `forward_auth = true`, so it
replays whatever credential arrived on the request it was given. That is what
keeps the child call billed to the originating caller instead of a router
service identity.

LiteLLM does not put the caller's raw bearer on the outbound request. It
authenticates the caller and then substitutes nothing: the outbound headers come
from the deployment's `extra_headers`, and the deployment deliberately has no
`api_key` and no static `Authorization`, so it cannot substitute a service key.
This hook is the one place that supplies the credential, and it copies the header
the caller actually sent.

Scope is an exact allowlist, not a prefix. A prefix match on `adeo/auto` would
silently also cover future groups such as `adeo/auto-expensive`, forwarding a
caller credential to a model nobody vetted for that behaviour. Literal set
membership means a new route has to be added here deliberately and reviewed.
Every other model group passes through untouched, so no other provider ever
receives a forwarded header it did not ask for.

The hook never writes a token into metadata, the request body, tags, cache keys,
or model selection. It only rewrites the outbound header map, which LiteLLM
already treats as secret and redacts in logs.

Session identity: Switchyard's stage_cascade keys tier holds and per-session
state on `x-switchyard-session-id`, so a caller that never gets one there is
stateless to the router and pays a judge consult on every turn. Callers that
send `x-litellm-session-id` are mapped as before. Callers that only send a
vendor-less `x-session-id` (opencode) fall back to that header; it is also
forwarded verbatim so the child gateway call re-adopts the same id and the
parent and child spend rows share one session.
"""

from typing import Final

from litellm.integrations.custom_logger import CustomLogger

_ROUTE_MODEL_GROUPS: Final = frozenset(
    {
        "adeo/auto",
    }
)

_AUTHORIZATION: Final = "authorization"
_CONTENT_TYPE: Final = "content-type"
_JSON_CONTENT_TYPE: Final = "application/json"
_STREAM_SESSION: Final = "x-litellm-session-id"
_CALLER_SESSION: Final = "x-session-id"
_LITELLM_TRACE: Final = "x-litellm-trace-id"
_SWITCHYARD_SESSION: Final = "x-switchyard-session-id"
_SWITCHYARD_TURN: Final = "x-switchyard-turn-id"
_SWITCHYARD_REQUEST: Final = "x-switchyard-request-id"

_CORRELATION: Final = frozenset(
    {
        "traceparent",
        "tracestate",
        "baggage",
        "x-request-id",
        _STREAM_SESSION,
        _CALLER_SESSION,
        _LITELLM_TRACE,
        _SWITCHYARD_SESSION,
        _SWITCHYARD_TURN,
        _SWITCHYARD_REQUEST,
    }
)

_HOP_BY_HOP: Final = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)

_GATEWAY_OWNED: Final = frozenset(
    {
        "host",
        "content-length",
        "cookie",
        "x-litellm-api-key",
        "x-litellm-api-key-header",
        "proxy-authorization",
    }
)

_BEARER_PREFIX: Final = "bearer "


class SwitchyardForwardAuth(CustomLogger):
    """Copies the caller bearer onto the Switchyard route groups and nothing else."""

    async def async_pre_call_deployment_hook(
        self, kwargs: dict[str, object], call_type: object
    ) -> dict[str, object] | None:
        model_group = _model_group(kwargs)
        if model_group not in _ROUTE_MODEL_GROUPS:
            return None

        inbound = _inbound_headers(kwargs)
        credential = _bearer(inbound)
        if credential is None:
            raise ValueError(
                f"{model_group} requires an authenticated caller: no bearer "
                "credential was available to forward to the router"
            )

        forwarded = {
            name: value for name, value in inbound.items() if name in _CORRELATION
        }
        session = forwarded.get(_STREAM_SESSION) or forwarded.get(_CALLER_SESSION)
        if session and _SWITCHYARD_SESSION not in forwarded:
            forwarded[_SWITCHYARD_SESSION] = session
        trace = forwarded.get(_LITELLM_TRACE)
        if trace and _SWITCHYARD_REQUEST not in forwarded:
            forwarded[_SWITCHYARD_REQUEST] = trace

        keep = {
            name: value
            for name, value in _without_credentials(_outbound_extra_headers(kwargs)).items()
            if name not in _HOP_BY_HOP and name not in _GATEWAY_OWNED
        }
        # The outbound header map is replaced wholesale, so the body's content
        # type has to be restated or the upstream rejects the request as not JSON.
        outbound = {
            _CONTENT_TYPE: _JSON_CONTENT_TYPE,
            **keep,
            **forwarded,
            _AUTHORIZATION: credential,
        }

        return {
            key: value for key, value in kwargs.items() if key != "secret_fields"
        } | {"extra_headers": outbound}


def _model_group(kwargs: dict[str, object]) -> str | None:
    for metadata_key in ("metadata", "litellm_metadata"):
        metadata = kwargs.get(metadata_key)
        if not isinstance(metadata, dict):
            continue
        model_group = metadata.get("model_group")
        if isinstance(model_group, str) and model_group:
            return model_group
    return None


def _inbound_headers(kwargs: dict[str, object]) -> dict[str, str]:
    """Lower-cased caller headers, so lookups and comparisons are case-insensitive."""
    secret_fields = kwargs.get("secret_fields")
    if not isinstance(secret_fields, dict):
        return {}
    raw = secret_fields.get("raw_headers")
    if not isinstance(raw, dict):
        return {}
    return {
        str(name).lower(): value
        for name, value in raw.items()
        if isinstance(value, str) and value
    }


def _outbound_extra_headers(kwargs: dict[str, object]) -> dict[str, str]:
    extra_headers = kwargs.get("extra_headers")
    if not isinstance(extra_headers, dict):
        return {}
    return {str(name): str(value) for name, value in extra_headers.items() if isinstance(value, str)}


def _without_credentials(headers: dict[str, str]) -> dict[str, str]:
    """Drop any static Authorization the deployment may carry.

    `extra_headers` is deployment config, so a stale `Authorization` or gateway
    key there would compete with the caller's own credential. Neither may
    survive into the merged map.
    """
    return {
        name.lower(): value
        for name, value in headers.items()
        if name.lower()
        not in {_AUTHORIZATION, "x-litellm-api-key", "x-litellm-api-key-header"}
    }


def _bearer(inbound: dict[str, str]) -> str | None:
    """Extract the token from a well-formed `Bearer <token>` header.

    Only `Bearer` followed by a single non-whitespace token is accepted. Every
    other shape is malformed rather than authenticated, so it returns None and
    the caller fails closed with no service-key fallback:

    - no header, or an empty/whitespace-only one
    - a bare token with no scheme (`sk-abc`), whose scheme we would be guessing
    - `Bearer` with nothing after it, or with only whitespace
    - any other scheme (`Basic ...`, `Token ...`)
    - a token that itself contains whitespace, which no bearer token may
    """
    credential = inbound.get(_AUTHORIZATION, "").strip()
    if not credential:
        return None
    scheme, separator, token = credential.partition(" ")
    if not separator or scheme.lower() != _BEARER_PREFIX.strip():
        return None
    token = token.strip()
    if not token or any(character.isspace() for character in token):
        return None
    return f"Bearer {token}"


switchyard_forward_auth = SwitchyardForwardAuth()
