"""Controller-internal status snapshot, decoupled from the OICM wire format.

The wire DTOs live in ``wire``; this is the controller's own typed view. Keeping
the two as separate types means an OICM API change only ripples as far as the
pydantic boundary and ``builder``; nothing downstream touches OICM JSON.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class DeploymentStatus(str, Enum):
    """OICM ``DeploymentStatus`` (app/repositories/deployment/definitions)."""

    PENDING = "Pending"
    DEPLOYING = "Deploying"
    AVAILABLE = "Available"
    READY = "Ready"
    STOPPED = "Stopped"
    FAILED = "Failed"
    UNDEPLOYING = "Undeploying"


@dataclass(frozen=True, slots=True)
class OicmStatusSnapshot:
    """One observed status snapshot for a single OICM model deployment.

    Sourced from the workspace-wide ``deployment_summary`` payload, which
    carries ``status`` and the per-Pod/Deployment ``status_detail`` for every
    deployment in one call. ``observed_at`` / ``status_changed_at`` are
    controller-computed; never taken from OICM ``_updated_at`` (which can
    reflect unrelated edits).

    Facts only. No presentation words ("online"/"degraded"); that mapping lives
    in LiteLLM's GatewayStateResolver. "Degraded" is ``source_status`` READY
    with ``serving_available`` False; the two are kept as separate facts so a
    consumer can decide.
    """

    workspace_id: str
    workload_id: str  # == deployment_id (proven)

    # The configured source that produced this snapshot, and the cluster its
    # deployments run in. Both are needed: `cluster` is what a model row
    # records and what a consumer keys the heartbeat lookup on, while
    # `source_name` says which configured OICM reported it.
    source_name: str
    cluster: str

    source_status: Optional[DeploymentStatus]

    desired_replicas: Optional[int]
    available_replicas: Optional[int]
    unavailable_replicas: Optional[int]

    # Serving availability computed from the status_detail entries (a Pod on a
    # node reporting ready, or a LeaderWorkerSet reporting available). False for
    # the terminal STOPPED/FAILED statuses regardless of status_detail.
    serving_available: bool

    error_msg: Optional[str]

    status_changed_at: Optional[str]
    observed_at: str

    # The operator-declared inference task (OICM ModelServerTasks). A fact, not
    # a mode: it rides the row as model_info.oicm_task and feeds the tier-0
    # mode decision, but never overwrites what the mounted surface implies.
    inference_task: Optional[str] = None
    # The operator-declared serving stack (OICM ``model_server_name`` /
    # ``model_server_tag``). Same facts-not-decisions contract as
    # inference_task: the compound NIM activation gate reads these, but no
    # provider or mode is ever derived from a name substring alone.
    model_server_name: Optional[str] = None
    model_server_tag: Optional[str] = None
    # Kubernetes namespace where this deployment runs, declared by the OICM
    # source. Kept on the snapshot so OICM-only placeholder rows use the right
    # namespace when the deployment is Stopped and the k8s watch cannot see it.
    namespace: str = ""
