"""OICM-backed ``StatusSource``.

Owns the OICM REST transport (auth, token lifecycle, connection reuse) and
validates responses into the typed ``wire`` models at the boundary. Everything
OICM-specific, the tenant-realm auth recipe, the URL layout, the wire field
names, is confined here; swap this one class to change backends.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Optional

import httpx

from ..sources_config import OicmSourceConfig
from .base import StatusSource
from .wire import OicmDeploymentSummary

# Refresh the token this many seconds before its stated expiry.
_TOKEN_REFRESH_MARGIN_SECONDS = 30.0


class _OicmTokenAuth(httpx.Auth):
    """Keycloak password-grant bearer auth with proactive refresh + one 401 retry.

    Implements the httpx.Auth contract: attaches the cached bearer token, and on
    a 401 refreshes once and re-issues the request. Keeps token plumbing out of
    the request path. Never logs the token or password.
    """

    requires_response_body = True

    def __init__(
        self,
        *,
        auth_url: str,
        realm: str,
        client_id: str,
        username: str,
        password: str,
        grant_type: str,
        timeout: float,
        verify: bool,
    ):
        self._token_url = f"{auth_url}/realms/{realm}/protocol/openid-connect/token"
        self._payload = {
            "client_id": client_id,
            "username": username,
            "password": password,
            "grant_type": grant_type,
            "scope": "openid",
        }
        self._client = httpx.AsyncClient(timeout=timeout, verify=verify)
        self._token: Optional[str] = None
        self._token_expiry: float = 0.0
        self._lock = asyncio.Lock()

    async def _fetch_token(self) -> str:
        async with self._lock:
            if self._token and time.monotonic() < self._token_expiry:
                return self._token
            resp = await self._client.post(self._token_url, data=self._payload)
            resp.raise_for_status()
            body = resp.json()
            token = body.get("access_token")
            if not token:
                raise RuntimeError("OICM auth response missing access_token")
            self._token = token
            self._token_expiry = (
                time.monotonic() + float(body.get("expires_in", 300)) - _TOKEN_REFRESH_MARGIN_SECONDS
            )
            return token

    async def aclose(self) -> None:
        await self._client.aclose()

    async def token(self) -> str:
        """Return a valid bearer token, refreshing when near expiry."""
        return await self._fetch_token()

    async def async_auth_flow(self, request: httpx.Request):
        request.headers["Authorization"] = f"Bearer {await self._fetch_token()}"
        response = yield request
        if response.status_code != 401:
            return
        # Refresh once and retry the request with the new token.
        self._token = None
        request.headers["Authorization"] = f"Bearer {await self._fetch_token()}"
        yield request


class OicmStatusSource(StatusSource):
    """One OICM instance, described entirely by its ``OicmSourceConfig``.

    The config carries the endpoints, realm, workspace, and credentials, so
    pointing the controller at another instance is a config change rather than a
    subclass. Both OICM versions the controller talks to (Al Ain ``1.15.19`` and
    Abu Dhabi ``1.7.1``) share this transport; they differ only in the shape of
    ``status_detail``, which the shared availability logic handles.
    """

    def __init__(
        self,
        config: OicmSourceConfig,
        username: str = "",
        password: str = "",
    ):
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self._semaphore = asyncio.Semaphore(config.concurrency)
        self.auth = _OicmTokenAuth(
            auth_url=config.auth_url.rstrip("/"),
            realm=config.realm,
            client_id=config.client_id,
            username=username,
            password=password,
            grant_type=config.grant_type,
            timeout=config.timeout,
            verify=config.verify_tls,
        )
        self._client = httpx.AsyncClient(
            timeout=config.timeout, verify=config.verify_tls, auth=self.auth
        )

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def cluster(self) -> str:
        return self.config.cluster

    @property
    def workspace_id(self) -> str:
        return self.config.workspace_id

    @property
    def namespace(self) -> str:
        return self.config.namespace

    async def _get(self, path: str, params: Optional[dict[str, str]] = None) -> Any:
        async with self._semaphore:
            resp = await self._client.get(f"{self.base_url}{path}", params=params)
            resp.raise_for_status()
            return resp.json()

    async def aclose(self) -> None:
        await self._client.aclose()
        await self.auth.aclose()

    async def summaries(self) -> tuple[OicmDeploymentSummary, ...]:
        """Every deployment in this source's workspace, with its status.

        One call replaces the former get_deployment + get_deployment_health +
        get_workload_run fan-out: the payload already carries ``status``,
        ``error_msg``, ``replicas``, and the per-Pod/Deployment ``status_detail``
        that availability is derived from.
        """
        raw = await self._get(
            f"/api/v1/workspaces/{self.workspace_id}/deployment_summary"
        )
        # A genuinely empty workspace answers {"items": []}. Anything else, a
        # renamed key, an HTML error page with a 200, a bare list, is an
        # unknown shape, and treating it as "no deployments" would strip every
        # Stopped placeholder for this source on the next sync. Raising here
        # marks the source failed, which retains its last snapshots and
        # suppresses deletes instead.
        if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
            raise ValueError(
                f"unexpected deployment_summary payload from {self.name}: "
                f"expected an object with an items list, got {type(raw).__name__}"
            )
        return tuple(OicmDeploymentSummary.model_validate(item) for item in raw["items"])
