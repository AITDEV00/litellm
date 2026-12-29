import asyncio
import logging
from collections.abc import Iterable

import httpx
from kubernetes import client
from kubernetes.client.rest import ApiException

from ..config import (
    IMPORT_NAMESPACES,
    MODEL_DEPLOYMENT_TYPE,
    REMOTE_TIMEOUT_SECONDS,
    WORKLOAD_ID_LABEL,
    WORKLOAD_TYPE_LABEL,
)
from ..models import (
    NATIVE_BASE_PROVIDERS,
    OicmModel,
    build_model,
    detect_api_surface,
    detect_mode_from_paths,
    detect_mode_from_task,
    detect_provider,
)
from .base import (
    DeclarationLookup,
    ModelSource,
    TaskLookup,
    load_kube_config,
    probe_v1_models_details,
    resolve_inference,
)
from .base import (
    probe_openapi_paths as fetch_openapi_paths,
)

logger = logging.getLogger("oicm-discovery")

LIGHTHOUSE_LABEL = "endpointslice.kubernetes.io/managed-by"
LIGHTHOUSE_VALUE = "lighthouse-agent.submariner.io"
SOURCE_CLUSTER_LABEL = "multicluster.kubernetes.io/source-cluster"
SERVICE_NAME_LABEL = "multicluster.kubernetes.io/service-name"


class SubmarinerImportSource(ModelSource):
    # Class-level defaults so instances built via __new__ in tests (which skip
    # __init__) still see "no lookups" rather than an AttributeError.
    _task_lookup: TaskLookup | None = None
    _declaration_lookup: DeclarationLookup | None = None

    def __init__(
        self,
        http_client: httpx.AsyncClient | None = None,
        task_lookup: TaskLookup | None = None,
        declaration_lookup: DeclarationLookup | None = None,
    ):
        try:
            load_kube_config()
        except Exception as e:
            logger.error("Failed to load kube config: %s", e)
            raise

        self.discovery_api = client.DiscoveryV1Api()
        self._client = http_client or httpx.AsyncClient(timeout=REMOTE_TIMEOUT_SECONDS)
        self._task_lookup = task_lookup
        self._declaration_lookup = declaration_lookup

    async def aclose(self) -> None:
        await self._client.aclose()

    async def discover(self) -> dict[str, OicmModel]:
        label_selector = (
            f"{LIGHTHOUSE_LABEL}={LIGHTHOUSE_VALUE},"
            f"{WORKLOAD_TYPE_LABEL}={MODEL_DEPLOYMENT_TYPE}"
        )

        models: dict[str, OicmModel] = {}
        for namespace in IMPORT_NAMESPACES:
            try:
                endpoint_slices = await self._list_endpoint_slices(
                    namespace, label_selector
                )
            except ApiException as e:
                if e.status == 404:
                    logger.warning(
                        "Import namespace %s not found; skipping Submariner imports there",
                        namespace,
                    )
                    continue
                raise
            self._merge_discovered(
                models, await self._discover_namespace(endpoint_slices, namespace)
            )
        return models

    async def _list_endpoint_slices(self, namespace: str, label_selector: str) -> list:
        """List every EndpointSlice page in one import namespace.

        Kubernetes list calls may be paginated through ``_continue``; following
        the token avoids silently importing only the first page when the API
        server returns one.
        """
        loop = asyncio.get_running_loop()
        items = []
        continue_token: str | None = None
        seen_tokens: set[str] = set()
        while True:
            kwargs: dict = {"namespace": namespace, "label_selector": label_selector}
            if continue_token:
                kwargs["_continue"] = continue_token
            page = await loop.run_in_executor(
                None,
                lambda kwargs=kwargs: self.discovery_api.list_namespaced_endpoint_slice(
                    **kwargs
                ),
            )
            items.extend(getattr(page, "items", None) or [])
            metadata = getattr(page, "metadata", None)
            next_token = getattr(metadata, "_continue", None) or getattr(
                metadata, "continue_", None
            )
            if not isinstance(next_token, str) or not next_token:
                break
            if next_token in seen_tokens:
                logger.warning(
                    "EndpointSlice pagination for namespace %s repeated a continue token; stopping",
                    namespace,
                )
                break
            seen_tokens.add(next_token)
            continue_token = next_token
        return items

    async def _discover_namespace(
        self, endpoint_slices: Iterable, default_namespace: str
    ) -> dict[str, OicmModel]:
        models: dict[str, OicmModel] = {}
        for endpoint_slice in endpoint_slices:
            self._merge_discovered(
                models, await self._discover_slice(endpoint_slice, default_namespace)
            )
        return models

    @staticmethod
    def _merge_discovered(
        models: dict[str, OicmModel], incoming: dict[str, OicmModel]
    ) -> None:
        for key, model in incoming.items():
            existing = models.get(key)
            if existing is not None:
                logger.warning(
                    "Duplicate Submariner import %s: namespace %s replaced by namespace %s",
                    key,
                    existing.namespace,
                    model.namespace,
                )
            models[key] = model

    async def _discover_slice(
        self, endpoint_slice, default_namespace: str
    ) -> dict[str, OicmModel]:
        metadata = getattr(endpoint_slice, "metadata", None)
        raw_labels = getattr(metadata, "labels", None) if metadata is not None else None
        labels = raw_labels if isinstance(raw_labels, dict) else {}

        addresses = self._extract_addresses(endpoint_slice)
        if not addresses:
            return {}

        port = self._extract_port(endpoint_slice)
        if port is None:
            return {}

        globalnet_ip = addresses[0]
        source_cluster = str(labels.get(SOURCE_CLUSTER_LABEL) or "unknown")
        service_name = str(labels.get(SERVICE_NAME_LABEL) or "")
        workload_id = str(labels.get(WORKLOAD_ID_LABEL) or "")
        uuid = workload_id.strip() or service_name.strip()
        if not uuid:
            return {}

        composite_uuid = f"submariner:{source_cluster}:{uuid}"
        slice_namespace = (
            getattr(metadata, "namespace", None) if metadata is not None else None
        )
        model_namespace = (
            slice_namespace.strip()
            if isinstance(slice_namespace, str) and slice_namespace.strip()
            else default_namespace
        )

        base_url = self._base_url(globalnet_ip, port)
        model_ids, owned_by, max_model_len = await self._query_v1_models(base_url)
        model_id_is_fallback = not model_ids
        if model_id_is_fallback:
            model_ids = [uuid]
            logger.warning(
                "Could not discover model_id for %s in namespace %s, using UUID as fallback",
                composite_uuid,
                model_namespace,
            )
        elif len(model_ids) > 1:
            logger.warning(
                "Imported deployment %s advertises %d model ids (%s); registering only %s. "
                "One deployment is one model, so the rest are not registered.",
                composite_uuid,
                len(model_ids),
                ", ".join(model_ids),
                model_ids[0],
            )
        model_id = model_ids[0]
        paths = await self._probe_openapi_paths(base_url)

        # The declaration lookup is the controller's StatusPoller join. It
        # strips the Submariner source prefix, so declare-time task/server
        # metadata follows the imported workload instead of being dropped.
        _, inference_task = resolve_inference(
            composite_uuid, self._declaration_lookup, self._task_lookup
        )

        # The model_name is the raw model_id from the upstream /v1/models endpoint
        # (e.g. "zai-org/GLM-5.2-FP8"). We deliberately do NOT prefix it with the
        # source cluster name. The model_id is already globally unique across clusters
        # (it comes from the HuggingFace model registry), and adding a cluster prefix
        # (e.g. "abudhabi-zai-org/GLM-5.2-FP8") would make the model name differ from
        # what clients expect, breaking compatibility with any code that references
        # models by their canonical HuggingFace IDs.
        #
        # If two clusters ever serve the same model_id, the controller will register
        # them under the same LiteLLM model name with different api_base overrides,
        # and LiteLLM's router will load-balance across them. That is the desired
        # behavior, not a collision to avoid with a prefix.
        mode = detect_mode_from_task(
            inference_task, paths
        ) or detect_mode_from_paths(paths, model_id, "")
        provider = detect_provider(owned_by or "", model_id, paths)
        api_surface = detect_api_surface(provider, paths)
        api_base_override = (
            base_url if provider in NATIVE_BASE_PROVIDERS else f"{base_url}/v1"
        )
        model = build_model(
            uuid=composite_uuid,
            model_id=model_id,
            ready_replicas=1,
            total_replicas=1,
            mode=mode,
            provider=provider,
            source=f"submariner:{source_cluster}",
            cluster=source_cluster,
            api_base_override=api_base_override,
            api_surface=api_surface,
            namespace=model_namespace,
            max_model_len=max_model_len,
            inference_task=inference_task,
            model_id_is_fallback=model_id_is_fallback,
        )
        logger.info(
            "Discovered Submariner import: %s (cluster=%s, namespace=%s, ip=%s)",
            model.model_name,
            source_cluster,
            model_namespace,
            globalnet_ip,
        )
        return {model.deployment_id: model}

    def _extract_addresses(self, endpoint_slice) -> list[str]:
        addresses = []
        for endpoint in getattr(endpoint_slice, "endpoints", None) or []:
            if endpoint is None:
                continue
            for address in getattr(endpoint, "addresses", None) or []:
                if isinstance(address, str) and address.strip():
                    addresses.append(address.strip())
        return addresses

    def _extract_port(self, endpoint_slice) -> int | None:
        for port_entry in getattr(endpoint_slice, "ports", None) or []:
            port = getattr(port_entry, "port", None) if port_entry is not None else None
            if isinstance(port, int) and not isinstance(port, bool) and port > 0:
                return port
        return None

    @staticmethod
    def _base_url(globalnet_ip: str, port: int) -> str:
        host = (
            f"[{globalnet_ip}]"
            if ":" in globalnet_ip and not globalnet_ip.startswith("[")
            else globalnet_ip
        )
        return f"http://{host}:{port}"

    async def _query_v1_models(
        self, base_url: str
    ) -> tuple[list[str], str | None, int | None]:
        url = f"{base_url}/v1/models"
        try:
            model_ids, owned_by, max_model_len, _ = await probe_v1_models_details(
                self._client, url
            )
            return model_ids, owned_by, max_model_len
        except Exception as e:
            logger.warning("Could not query %s: %s", url, e)
            return [], None, None

    async def _probe_openapi_paths(self, base_url: str) -> frozenset[str]:
        url = f"{base_url}/openapi.json"
        try:
            return await fetch_openapi_paths(self._client, url)
        except Exception as e:
            logger.debug("Failed to probe /openapi.json for %s: %s", url, e)
            return frozenset()
