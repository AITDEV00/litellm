import os
from abc import ABC, abstractmethod
from collections.abc import Callable

import httpx
from kubernetes import config

from ..models import InferenceDeclaration, OicmModel, parse_model_list

# Where discovery reads the operator's declared inference task for a
# deployment. Injected by the controller (a snapshot lookup), so a source
# itself stays free of poller knowledge and a test can pin the task directly.
TaskLookup = Callable[[str], str | None]

# The full declared-fact lookup (task + serving-stack identity). Same
# injection contract as TaskLookup: the controller passes its snapshot join,
# a test pins the declaration directly.
DeclarationLookup = Callable[[str], InferenceDeclaration | None]


def load_kube_config() -> None:
    """Load kube config from KUBECONFIG, in-cluster, or the default path.

    Shared by every source so the three-way fallback lives in one place.
    """
    kubeconfig_path = os.getenv("KUBECONFIG")
    if kubeconfig_path:
        config.load_kube_config(config_file=kubeconfig_path)
        return
    try:
        config.load_incluster_config()
    except config.ConfigException:
        config.load_kube_config()


def resolve_inference(
    workload_id: str,
    declaration_lookup: Callable[[str], InferenceDeclaration | None] | None,
    task_lookup: Callable[[str], str | None] | None,
) -> tuple[InferenceDeclaration | None, str | None]:
    """Resolve the declared inference task with declaration precedence.

    The full declaration wins when the source has it; otherwise the narrower
    task lookup is used. Shared by both discovery sources so the precedence
    cannot drift between local and imported models.
    """
    declaration = declaration_lookup(workload_id) if declaration_lookup else None
    inference_task = (
        declaration.inference_task
        if declaration is not None
        else (task_lookup(workload_id) if task_lookup else None)
    )
    return declaration, inference_task


def parse_v1_models_payload(
    payload: object,
) -> tuple[list[str], str | None, int | None, frozenset[str]]:
    """Parse a ``/v1/models`` payload into ids plus first-entry metadata.

    Shared by both discovery sources so the OpenAI/Triton shapes and metadata
    extraction stay in one place. Returns ``(model_ids, owned_by,
    max_model_len, served_task_types)``.
    """
    if not isinstance(payload, dict):
        return [], None, None, frozenset()
    model_ids = parse_model_list(payload)
    owned_by: str | None = None
    max_model_len: int | None = None
    task_types: frozenset[str] = frozenset()
    openai_data = payload.get("data")
    if (
        isinstance(openai_data, list)
        and openai_data
        and isinstance(openai_data[0], dict)
    ):
        first = openai_data[0]
        owned_by = first.get("owned_by", "")
        raw_len = first.get("max_model_len")
        if isinstance(raw_len, int) and not isinstance(raw_len, bool) and raw_len > 0:
            max_model_len = raw_len
        raw_tasks = first.get("supported_task_types")
        if isinstance(raw_tasks, list):
            task_types = frozenset(t for t in raw_tasks if isinstance(t, str))
    return model_ids, owned_by, max_model_len, task_types


async def probe_v1_models_details(
    client: httpx.AsyncClient, url: str
) -> tuple[list[str], str | None, int | None, frozenset[str]]:
    """Fetch ``/v1/models`` and return ids plus metadata; 405 is an empty answer."""
    resp = await client.get(url)
    if resp.status_code == 405:
        return [], None, None, frozenset()
    resp.raise_for_status()
    return parse_v1_models_payload(resp.json())


async def probe_openapi_paths(client: httpx.AsyncClient, url: str) -> frozenset[str]:
    """Fetch ``openapi.json`` and return its path set; non-200 yields empty."""
    resp = await client.get(url)
    if resp.status_code != 200:
        return frozenset()
    payload = resp.json()
    if not isinstance(payload, dict):
        return frozenset()
    paths = payload.get("paths")
    if not isinstance(paths, dict):
        return frozenset()
    return frozenset(str(p) for p in paths)


class ModelSource(ABC):
    @abstractmethod
    async def discover(self) -> dict[str, OicmModel]:
        ...

    async def aclose(self) -> None:
        """Release transport resources. Default no-op for stateless sources."""
        return
