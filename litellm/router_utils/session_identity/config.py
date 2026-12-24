"""
Environment-tunable knobs for session-identity inference.

All optional. Backed by pydantic-settings (a prod dependency), so values
parse/validate at callback construction with a clear error on a bad env var
instead of silently falling back. Immutable once loaded. Boolean env vars use
the same pydantic-settings parsing everywhere, including ``shadow_teach``
(``SESSION_IDENTITY_SHADOW_TEACH``).

``shadow_teach`` teaches the history of requests that carry an explicit
metadata or header session id, so a later request that drops that id recovers
the same affinity identity. It defaults to true to preserve the baseline
behavior; set ``SESSION_IDENTITY_SHADOW_TEACH=false`` to opt out.

TTL must outlive the deployment-affinity pin (86400s in the prod/dev yaml): a
shorter lineage TTL makes the resolver forget "history -> session id" while the
pin still exists, and the resumed conversation gets a NEW id while the old pin
is unreachable.

Changing ``chunk_size_bytes`` changes the chain hashes and therefore every
node key. Lineage keys and records are versioned with the format version and
``chunk_size_bytes``, so pods with different chunk sizes never interpret each
other's keys with the wrong chunking.

``legacy_dual_read`` (``SESSION_IDENTITY_LEGACY_DUAL_READ``, default false)
opts into a second lookup against pre-versioning legacy keys, for a rolling
deploy from a pod that wrote them. It is a transition-only flag: remove the
legacy dual-read path and this setting after the rollout window closes
(planned removal 2027-01-31). Conversations first taught under a new chunk
size are only visible to pods with the same chunk size, so finish the rollout
before relying on old-config pods to recover ids minted by new pods. Records
carrying a different format version or chunk size, and mismatched records on a
versioned key, are ignored.
"""

from typing import Final

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from litellm.constants import SESSION_IDENTITY_DEFAULT_TTL_SECONDS

DEFAULT_CHUNK_SIZE_BYTES: Final = 2048


class SessionIdentityConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SESSION_IDENTITY_", frozen=True)

    enabled: bool = False
    shadow_teach: bool = True
    legacy_dual_read: bool = False
    chunk_size_bytes: int = Field(default=DEFAULT_CHUNK_SIZE_BYTES, ge=256, le=16384)
    ttl_seconds: int = Field(default=SESSION_IDENTITY_DEFAULT_TTL_SECONDS, ge=60)
    cache_salt: str = ""
