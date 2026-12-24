"""Dev must be the same shape as prod, differing only where dev says it does.

The dev and prod gateways are built from one base, so the only ways they can
diverge are the dev overlay's patches. This test renders both overlays and
asserts that the differences are exactly the ones the patches declare, so a
change that reaches only one environment fails here instead of in production.

It reads the rendered output of `kubectl kustomize`, which is what the Makefile
applies, so it tests the real artifact rather than the source files.

Run with the controller's test extra:

    cd oicm-litellm-layer && uv run --extra test --python 3.13 \
        python -m pytest tests/deploy/test_dev_prod_parity.py
"""

from __future__ import annotations

import base64
import re
from pathlib import Path
from typing import Final
from urllib.parse import urlparse

import pytest
import yaml
from tests.deploy.helpers import by_key, render_overlay

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_OVERLAYS: Final = _LAYER_ROOT / "deploy" / "overlays"

# Names that intentionally differ between the two environments. Everything the
# overlays produce must be either an identical object, or a dev object whose name
# is the prod name plus "-dev".
_DEV_SUFFIX: Final = "-dev"

# Objects both environments share on purpose, so they must render byte-identical
# and must NOT be suffixed. A dev-only edit to one of these would change prod.
#
# Only the genuinely shared secrets and config live here. The RustFS object
# store is NOT shared: it is per-environment, so dev renders it suffixed and is
# checked by the rustfs-specific tests below, not by these shared lists.
_SHARED_UNSUFFIXED: Final = (
    "ConfigMap/litellm-hooks",
    "Secret/litellm-redis-password",
)

# Env keys whose value is expected to differ, with the reason. Anything else that
# differs is a drift bug.
_EXPECTED_ENV_DIFFS: Final = frozenset(
    {
        "LITELLM_MASTER_KEY",  # dev has its own master key Secret
        "UI_PASSWORD",  # follows the master key
        "LITELLM_SALT_KEY",  # dev has its own salt key Secret
        "DRAIN_ENDPOINT_TOKEN",  # dev: litellm-drain-token-dev Secret with its own token
        # Client-distribution slice: per-environment store and base URL.
        "RUSTFS_ENDPOINT_URL",  # dev: rustfs-dev, prod: rustfs
        "RUSTFS_ACCESS_KEY",  # dev: litellm-rustfs-credentials-dev
        "RUSTFS_SECRET_KEY",  # dev: litellm-rustfs-credentials-dev
        "RUSTFS_BUCKET",  # dev: litellm-client-mirror-dev
        "LITELLM_PUBLIC_BASE_URL",  # dev: localhost:14001, prod: litellm.ecouncil.ae
        # MCP source broker: same wiring, per-environment Service and Secret.
        "MCP_SOURCE_BROKER_DATA_PLANE_URL",  # dev: litellm-mcp-broker-dev
        "MCP_SOURCE_BROKER_PEPPER",  # dev: litellm-mcp-source-broker-dev Secret
        "MCP_SOURCE_BROKER_SERVICE_TOKEN",  # dev: litellm-mcp-source-broker-dev Secret
        # Microsoft Entra OIDC for Admin UI SSO. Same keys in both overlays, but
        # each environment points at its own Entra app and Secret, and the
        # redirect origin differs because only prod has an ingress host.
        "PROXY_BASE_URL",  # dev: localhost:14001, prod: litellm.ecouncil.ae
        "MICROSOFT_CLIENT_ID",  # dev and prod are separate Entra app registrations
        "MICROSOFT_CLIENT_SECRET",  # dev: litellm-microsoft-sso-dev Secret
        "MICROSOFT_TENANT",  # dev: litellm-microsoft-sso-dev Secret
        # JWT bearer auth: same keys both sides, but each environment validates
        # against its own Entra app registration, so the audience differs. The
        # JWKS and issuer are the same tenant.
        "JWT_AUDIENCE",  # dev: staging app id, prod: prod app id
    }
)

# Env vars dev declares that prod does not, with the reason. Prod pins one
# `DATABASE_URL`; dev sets the discrete `DATABASE_*` vars LiteLLM assembles a URL
# from instead, so it can read CNPG's per-field keys rather than the Secret's
# `uri` key (whose embedded password is stale).
#
# The broker vars used to live here when only dev ran a broker. Prod now ships
# one too (overlays/prod/mcp-source-broker), so both environments declare them
# and they are no longer a dev-only allowance.
_DEV_ONLY_ENV_VARS: Final = frozenset(
    {
        "DATABASE_HOST",
        "DATABASE_USERNAME",
        "DATABASE_PASSWORD",
        "DATABASE_NAME",
        # Dev shares prod's Redis instance; DB 1 keeps dev's cache, rate
        # limits, pod locks, and transaction buffers out of prod's keyspace.
        "REDIS_DB",
        "HAMSA_API_KEY",
        # The collector sidecar is dev-only until prod opt-in, so its producer
        # settings exist only on the dev gateway.
        "LITELLM_COLLECTOR_ENABLED",
        "LITELLM_COLLECTOR_ADDRESS",
        "LITELLM_COLLECTOR_BUFFER_SIZE",
        "LITELLM_COLLECTOR_ON_UNAVAILABLE",
        "LITELLM_COLLECTOR_DRAIN_TIMEOUT_SECONDS",
    }
)

# Env vars prod declares that dev does not, with the reason.
_PROD_ONLY_ENV_VARS: Final = frozenset({"DATABASE_URL"})

# Objects prod declares that dev must NOT have a copy of.
#
# `litellm-db-credentials` holds the prod connection string. `nameSuffix` would
# clone it into dev as `litellm-db-credentials-dev`, and dev would then connect
# to the prod database, which is what happened before this was deleted. Dev
# reads CNPG's own `adeo-litellm-postgres-dev-app` Secret instead.
_PROD_ONLY_OBJECTS: Final = frozenset({"Secret/litellm-db-credentials"})

# The RustFS object store is per-environment, so its objects come in a prod and
# a dev copy whose names differ by `-dev` and whose labels, credentials, and
# buckets are scoped to their own environment. These sets drive the checks that
# the split stays real and never leaks a prod value into dev.
_STORE_OBJECT_SETS: Final = {
    "StatefulSet/rustfs": "rustfs-dev",
    "Service/rustfs": "rustfs-dev",
    "NetworkPolicy/rustfs": "rustfs-dev",
    "Secret/litellm-rustfs-credentials": "rustfs-dev",
    "ConfigMap/litellm-rustfs-bootstrap": "rustfs-dev",
    "Job/litellm-rustfs-bootstrap": "rustfs-dev",
}

# Bucket names per environment. Dev uses its own so a dev sync cannot write a
# prod bucket.
_PROD_BUCKETS: Final = ("litellm-client-mirror", "litellm-logs")
_DEV_BUCKETS: Final = ("litellm-client-mirror-dev", "litellm-logs-dev")

# The Secret CNPG creates for the dev cluster. It is not part of the kustomize
# render because the operator owns it, so it is named here to assert what dev
# points at instead of the prod connection string.
_DEV_CNPG_SECRET: Final = "adeo-litellm-postgres-dev-app"

# The dev cluster's read-write Service. Prod must never point at it.
_DEV_DB_HOST: Final = "adeo-litellm-postgres-dev-rw.adeo-litellm"

# The env vars dev sets to reach its own database. LiteLLM assembles a URL from
# these when DATABASE_URL is unset.
_DEV_DB_ENV_VARS: Final = (
    "DATABASE_HOST",
    "DATABASE_USERNAME",
    "DATABASE_PASSWORD",
    "DATABASE_NAME",
)

# Config keys under `general_settings` expected to differ, with the reason.
# Empty: prod now carries `user_url_allowed_hosts` in the base config because the
# SSRF guard blocks the source broker's loopback catalog URL (`127.0.0.1:4000`)
# and an OpenAPI source is silently dropped from the registry without it. Dev
# always had it; base having it too means neither environment differs. When a
# dev-only knob is re-introduced, declare it here with its reason.
_EXPECTED_CONFIG_DIFFS: Final = frozenset()

# Top-level config paths expected to differ. The KEDA gauge callback ships in
# the shared hooks ConfigMap for both environments, but only dev activates it:
# prod follows after the dev burn-in proves the metric drives autoscaling
# correctly.
_EXPECTED_TOP_LEVEL_CONFIG_DIFFS: Final = frozenset(
    {
        "litellm_settings.callbacks",
    }
)


def _render(overlay: str) -> dict[str, dict]:
    """Render one overlay the way the Makefile applies it."""
    return by_key(render_overlay(overlay))


@pytest.fixture(scope="module")
def prod() -> dict[str, dict]:
    return _render("prod")


@pytest.fixture(scope="module")
def dev() -> dict[str, dict]:
    return _render("dev")


def _container(doc: dict) -> dict:
    return doc["spec"]["template"]["spec"]["containers"][0]


def _env_sources(doc: dict) -> dict[str, object]:
    """Map each env var to where its value comes from, so a source swap is caught."""
    out: dict[str, object] = {}
    for entry in _container(doc).get("env", []):
        value_from = entry.get("valueFrom") or {}
        if "secretKeyRef" in value_from:
            ref = value_from["secretKeyRef"]
            out[entry["name"]] = ("secret", ref["name"], ref["key"])
        elif "configMapKeyRef" in value_from:
            ref = value_from["configMapKeyRef"]
            out[entry["name"]] = ("configmap", ref["name"], ref["key"])
        else:
            out[entry["name"]] = ("value", entry.get("value"))
    return out


def test_every_prod_object_has_a_dev_counterpart(prod: dict[str, dict], dev: dict[str, dict]):
    """Prod and dev must declare the same kinds and names, dev suffixed.

    The broker is part of both environments now, so it needs no special case: it
    arrives already suffixed from the prod set. The only exception is a rename.
    The rustfs broker policy puts the environment marker before the shared tail
    (`litellm-rustfs-dev-source-broker`) so it reads as one phrase; the generic
    suffix would make it `litellm-rustfs-source-broker-dev`.
    """
    expected = {
        key if key in _SHARED_UNSUFFIXED else f"{key.split('/')[0]}/{key.split('/')[1]}{_DEV_SUFFIX}"
        for key in prod
        if key not in _PROD_ONLY_OBJECTS
    }
    # The rustfs broker policy puts the environment marker before the shared tail
    # (`litellm-rustfs-dev-source-broker`) so it reads as one phrase; the generic
    # suffix would make it `litellm-rustfs-source-broker-dev`.
    renamed = {"NetworkPolicy/litellm-rustfs-dev-source-broker"}
    expected -= {"NetworkPolicy/litellm-rustfs-source-broker-dev"}
    assert set(dev) == expected | renamed, (
        "dev must match prod plus its explicitly renamed objects.\n"
        f"missing from dev: {sorted(expected - set(dev))}\n"
        f"unexpected in dev: {sorted(set(dev) - expected - renamed)}"
    )


def test_prod_only_objects_are_absent_from_dev(prod: dict[str, dict], dev: dict[str, dict]):
    """The objects dev deliberately drops must be gone, not renamed.

    `litellm-db-credentials` carries prod's connection string. If it is renamed
    into dev rather than deleted, the dev gateway connects to the prod database.
    """
    for key in _PROD_ONLY_OBJECTS:
        assert key in prod, f"{key} must still be declared in prod"
        suffixed = f"{key.split('/')[0]}/{key.split('/')[1]}{_DEV_SUFFIX}"
        assert suffixed not in dev, f"{suffixed} must not exist; dev reads CNPG's own Secret"


def test_shared_objects_are_identical(prod: dict[str, dict], dev: dict[str, dict]):
    """The shared ConfigMap and Redis Secret must render identically.

    These are the objects dev mounts from prod on purpose. If one diverges, a
    dev-only edit has silently changed what prod serves.
    """
    for key in _SHARED_UNSUFFIXED:
        assert key in prod, f"{key} must be declared in prod"
        assert key in dev, f"{key} must be shared into dev unsuffixed"
        assert prod[key] == dev[key], f"{key} differs between prod and dev"


def test_rustfs_store_is_per_environment(prod: dict[str, dict], dev: dict[str, dict]):
    """The object store must be a dev/prod pair, not a shared one.

    Dev and prod share one namespace, so a single unsuffixed store would give
    both environments the same StatefulSet, PVC, credentials, and buckets. Each
    prod store object must have a suffixed dev counterpart carrying the store's
    own dev label, and the dev credentials and buckets must differ from prod's,
    so dev cannot write prod's buckets.
    """
    for key, label in _STORE_OBJECT_SETS.items():
        kind, name = key.split("/", 1)
        assert key in prod, f"prod must declare {key}"
        dev_key = f"{kind}/{name}{_DEV_SUFFIX}"
        assert dev_key in dev, f"dev must declare its own store object {dev_key}"
        assert dev_key != key, "the dev store object must not collide with prod's"
        # The store's StatefulSet and Service must carry and select the store's
        # own label so they cannot select prod's pods. The NetworkPolicy's own
        # label is irrelevant; what it SELECTS is checked by the next test.
        if kind in ("StatefulSet", "Service"):
            own = (dev[dev_key].get("metadata") or {}).get("labels") or {}
            assert own.get("app") == label, (
                f"{dev_key} must carry app={label!r} so it cannot select prod's pods, got {own.get('app')!r}"
            )
    dev_creds = _secret_value(dev["Secret/litellm-rustfs-credentials-dev"], "access-key")
    prod_creds = _secret_value(prod["Secret/litellm-rustfs-credentials"], "access-key")
    assert dev_creds and prod_creds and dev_creds != prod_creds, "dev and prod must hold different RustFS credentials"
    dev_script = dev["ConfigMap/litellm-rustfs-bootstrap-dev"]["data"]["bootstrap.sh"]
    prod_script = prod["ConfigMap/litellm-rustfs-bootstrap"]["data"]["bootstrap.sh"]

    def _has_bucket(script: str, bucket: str) -> bool:
        # Whole-word match: `litellm-client-mirror` must not match inside
        # `litellm-client-mirror-dev`.
        return re.search(rf"(?<![\w-]){re.escape(bucket)}(?![\w-])", script) is not None

    for bucket in _DEV_BUCKETS:
        assert _has_bucket(dev_script, bucket), f"dev bootstrap must create its own bucket {bucket}"
        assert not _has_bucket(prod_script, bucket), f"prod bootstrap must not touch dev bucket {bucket}"
    for bucket in _PROD_BUCKETS:
        assert not _has_bucket(dev_script, bucket), f"dev bootstrap must not touch prod bucket {bucket}"
        assert _has_bucket(prod_script, bucket), f"prod bootstrap must create its own bucket {bucket}"
    # The store's NetworkPolicy must select its own environment's store and
    # allow only that environment's gateway plus the store's own (store + Job)
    # pods, never the other environment's.
    np = dev["NetworkPolicy/rustfs-dev"]["spec"]
    assert np["podSelector"]["matchLabels"]["app"] == "rustfs-dev"
    allowed = {src["podSelector"]["matchLabels"]["app"] for src in np["ingress"][0]["from"]}
    assert allowed == {"litellm-proxy-dev", "rustfs-dev"}, f"dev store policy must allow only dev pods, got {allowed}"


def test_deployment_env_keys_match(prod: dict[str, dict], dev: dict[str, dict]):
    """The two Deployments must set the same env vars, bar the declared swaps."""
    prod_env = set(_env_sources(prod["Deployment/litellm-proxy"]))
    dev_env = set(_env_sources(dev[f"Deployment/litellm-proxy{_DEV_SUFFIX}"]))
    assert prod_env - dev_env == _PROD_ONLY_ENV_VARS, (
        f"env vars only in prod: {sorted((prod_env - dev_env) - _PROD_ONLY_ENV_VARS)}"
    )
    assert dev_env - prod_env == _DEV_ONLY_ENV_VARS, (
        f"env vars only in dev: {sorted((dev_env - prod_env) - _DEV_ONLY_ENV_VARS)}"
    )


def test_deployment_env_diff_is_only_the_expected_values(prod: dict[str, dict], dev: dict[str, dict]):
    """Every env difference must be one the dev overlay declares."""
    prod_env = _env_sources(prod["Deployment/litellm-proxy"])
    dev_env = _env_sources(dev[f"Deployment/litellm-proxy{_DEV_SUFFIX}"])
    differing = {name for name in prod_env if name in dev_env and prod_env[name] != dev_env[name]}
    unexpected = differing - _EXPECTED_ENV_DIFFS
    assert not unexpected, f"env vars differ without being declared in the dev overlay: {sorted(unexpected)}"
    stale = _EXPECTED_ENV_DIFFS - differing
    assert not stale, f"the dev overlay declares env diffs that no longer differ: {sorted(stale)}"


def test_deployment_image_and_probe_shape_match(prod: dict[str, dict], dev: dict[str, dict]):
    """Image, ports, probes, mounts, and resources must match, so dev runs prod's path.

    Command and replicas are deliberately excluded because the dev overlay
    declares its own debug surface. The `config` volume's source is also
    expected to differ, because dev mounts its own ConfigMap.
    """
    prod_container = _container(prod["Deployment/litellm-proxy"])
    dev_container = _container(dev[f"Deployment/litellm-proxy{_DEV_SUFFIX}"])
    for field in ("ports", "readinessProbe", "livenessProbe", "resources", "lifecycle"):
        assert prod_container.get(field) == dev_container.get(field), (
            f"container field {field!r} differs between prod and dev"
        )
    # Image: same repository, separate channel tags. Prod must be digest-pinned
    # so a rebuild of its tag can never silently change what production runs.
    # Dev floats on the rebuildable -dev channel tag, which is how the dev
    # channel picks up a new build, and the tag suffix must stay explicit so
    # no manifest ever names the bare branch tag again.
    prod_image = prod_container.get("image", "")
    dev_image = dev_container.get("image", "")
    prod_repo, _, prod_ref = prod_image.partition("@")
    dev_repo, _, _dev_ref = dev_image.partition("@")
    assert prod_repo.rsplit(":", 1)[0] == dev_repo.rsplit(":", 1)[0], (
        f"prod and dev must run the same image repository, got {prod_repo!r} and {dev_repo!r}"
    )
    assert prod_ref.startswith("sha256:"), f"prod image must be digest-pinned, got {prod_image!r}"
    prod_tag = prod_repo.rsplit(":", 1)[-1]
    dev_tag = dev_repo.rsplit(":", 1)[-1]
    assert prod_tag.endswith("-prod"), (
        f"prod image must run the -prod channel tag, got {prod_tag!r}. "
        "A bare branch tag follows a dev rebuild and is never reproducible."
    )
    assert dev_tag.endswith("-dev"), (
        f"dev image must run the -dev channel tag, got {dev_tag!r}. "
        "The bare branch tag is not a channel; publishing it must stay impossible."
    )
    dev_mounts = [mount for mount in dev_container.get("volumeMounts", []) if mount.get("name") != "collector-socket"]
    assert prod_container.get("volumeMounts") == dev_mounts, (
        "the two Deployments must mount the same volumes at the same paths bar the dev-only collector socket"
    )

    prod_volumes = {v["name"]: v for v in prod["Deployment/litellm-proxy"]["spec"]["template"]["spec"]["volumes"]}
    dev_volumes = {
        v["name"]: v
        for v in dev[f"Deployment/litellm-proxy{_DEV_SUFFIX}"]["spec"]["template"]["spec"]["volumes"]
        if v["name"] != "collector-socket"
    }
    assert set(prod_volumes) == set(dev_volumes), "the two Deployments must declare the same volume names"

    # The shared volumes must be byte-identical; only `config` points elsewhere.
    for name in set(prod_volumes) - {"config"}:
        assert prod_volumes[name] == dev_volumes[name], f"volume {name!r} differs between prod and dev"
    prod_source = prod_volumes["config"]["configMap"]["name"]
    dev_source = dev_volumes["config"]["configMap"]["name"]
    assert dev_source == f"{prod_source}{_DEV_SUFFIX}", (
        f"the config volume must point at the dev copy: expected {prod_source}{_DEV_SUFFIX}, got {dev_source}"
    )


def _parsed_config(configmap: dict) -> dict:
    return yaml.safe_load(configmap["data"]["config.yaml"])


def test_config_diff_is_only_the_expected_keys(prod: dict[str, dict], dev: dict[str, dict]):
    """Every config difference must be one the dev overlay declares.

    This is what catches a config value changed in one environment only, which is
    the failure mode that would make a prod deploy behave unlike the dev run that
    was tested.
    """
    prod_config = _parsed_config(prod["ConfigMap/litellm-config"])
    dev_config = _parsed_config(dev[f"ConfigMap/litellm-config{_DEV_SUFFIX}"])

    prod_flat = _flatten(prod_config)
    dev_flat = _flatten(dev_config)

    # Dev may add keys (the cleanup knobs prod delegates to its janitor) and may
    # change values, but only for the keys the overlay declares.
    declared = {f"general_settings.{name}" for name in _EXPECTED_CONFIG_DIFFS}
    declared |= _EXPECTED_TOP_LEVEL_CONFIG_DIFFS
    differing = {k for k in prod_flat if dev_flat.get(k) != prod_flat[k]}
    differing |= {k for k in dev_flat if k not in prod_flat}
    unexpected = differing - declared
    assert not unexpected, f"config keys differ without being declared in the dev overlay: {sorted(unexpected)}"
    stale = declared - differing
    assert not stale, f"the dev overlay declares config diffs that no longer differ: {sorted(stale)}"


def _flatten(document: object, prefix: str = "") -> dict[str, object]:
    out: dict[str, object] = {}
    if isinstance(document, dict):
        for key, value in document.items():
            out.update(_flatten(value, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(document, list):
        out[prefix] = tuple(document)
    else:
        out[prefix] = document
    return out


# The pod label each environment's own pods carry. The base hardcodes the prod
# value, and `nameSuffix` renames objects but never rewrites a selector, so a dev
# object left at the base value selects the PROD pods.
_PROD_POD_LABEL: Final = "litellm-proxy"
_DEV_POD_LABEL: Final = "litellm-proxy-dev"


def _selector_labels(document: dict) -> tuple[str, ...]:
    """Every pod-label value this object selects on, from any selector site.

    Covers both selector shapes (Service's flat `selector`, the others'
    `matchLabels`) and the Deployment's topology spread constraint, which is a
    third place the pod label appears and which a Service selector bug hides in.
    """
    spec = document.get("spec") or {}
    found: list[str] = []
    selector = spec.get("selector")
    if isinstance(selector, dict):
        if isinstance(selector.get("matchLabels"), dict):
            found.extend(str(v) for v in selector["matchLabels"].values())
        found.extend(str(v) for v in selector.values() if isinstance(v, str))
    template_spec = (spec.get("template") or {}).get("spec") or {}
    for constraint in template_spec.get("topologySpreadConstraints") or []:
        match_labels = (constraint.get("labelSelector") or {}).get("matchLabels") or {}
        found.extend(str(v) for v in match_labels.values())
    return tuple(found)


def test_dev_selectors_never_target_prod_pods(dev: dict[str, dict]):
    """No dev object may select a prod pod label.

    This is the regression guard for the dev Service (and PDB) selecting
    `app: litellm-proxy`, the prod pod label. With that selector the dev Service's
    endpoints were the prod replicas, so the dev discovery controller read and
    wrote PRODUCTION. A selector value is a pod label, so a dev object naming the
    prod label is always a routing bug, never a coincidence.
    """
    offenders = {key: _selector_labels(doc) for key, doc in dev.items() if _PROD_POD_LABEL in _selector_labels(doc)}
    assert not offenders, (
        f"dev objects select the prod pod label {_PROD_POD_LABEL!r}, so they route to production: {offenders}"
    )


def test_dev_pods_carry_the_dev_label(dev: dict[str, dict]):
    """Dev pods must be labeled with the dev value, not the base's prod value.

    The pod label is what a Service selects on. If it stays at the base value,
    the prod Service selects the dev pod and sends production traffic to it.
    """
    labels = dev["Deployment/litellm-proxy-dev"]["spec"]["template"]["metadata"]["labels"]
    assert labels.get("app") == _DEV_POD_LABEL, f"dev pods must carry app={_DEV_POD_LABEL!r}, got {labels.get('app')!r}"


def test_dev_label_is_declared_in_one_place(dev: dict[str, dict], prod: dict[str, dict]):
    """Every dev gateway object's own labels and selectors agree on the dev value.

    The overlay declares the pod label once (a `labels` transformer), so all five
    sites that must agree are rewritten together. This pins that they do, which is
    what stops a future edit from setting one site by hand and letting the others
    drift back to the base value.

    Scoped to the suffixed gateway objects: the shared `litellm-hooks` ConfigMap
    and `litellm-redis-password` Secret are pulled in one level up and are
    deliberately unsuffixed and unlabeled, so they are not part of this contract.
    """
    store_names = {f"{k}/{n}{_DEV_SUFFIX}" for k, n in (s.split("/", 1) for s in _STORE_OBJECT_SETS)}
    broker_names = {
        "Deployment/litellm-mcp-broker-dev",
        "Service/litellm-mcp-broker-dev",
        "NetworkPolicy/litellm-mcp-broker-dev",
        "NetworkPolicy/litellm-rustfs-dev-source-broker",
        "Ingress/litellm-mcp-tunnel-dev",
    }
    gateway = {
        key: doc for key, doc in dev.items() if key.endswith(_DEV_SUFFIX) and key not in store_names | broker_names
    }
    assert gateway, "expected the suffixed gateway objects in the dev render"
    for key, doc in gateway.items():
        own = (doc.get("metadata") or {}).get("labels") or {}
        assert own.get("app") == _DEV_POD_LABEL, (
            f"{key} must carry app={_DEV_POD_LABEL!r} on its own labels, got {own.get('app')!r}"
        )
        assert _PROD_POD_LABEL not in _selector_labels(doc), f"{key} still selects the prod pod label"
    for key in ("Service/litellm-proxy", "PodDisruptionBudget/litellm-proxy-pdb"):
        assert _PROD_POD_LABEL in _selector_labels(prod[key]), f"prod {key} must still select app={_PROD_POD_LABEL!r}"


def _secret_value(secret: dict, key: str) -> str:
    """Read one key from a rendered Secret, from either `data` or `stringData`."""
    if key in (secret.get("stringData") or {}):
        return str(secret["stringData"][key])
    raw = (secret.get("data") or {}).get(key)
    return base64.b64decode(raw).decode() if raw else ""


def _env_secret_source(deployment: dict, env_name: str) -> tuple[str, str]:
    """Where one env var comes from, as (secretName, key). Fails if it is inline."""
    for entry in _container(deployment).get("env", []):
        if entry["name"] != env_name:
            continue
        ref = (entry.get("valueFrom") or {}).get("secretKeyRef")
        assert ref, f"{env_name} must come from a Secret, never an inline value"
        return ref["name"], ref["key"]
    raise AssertionError(f"no {env_name} env var on the Deployment")


def test_dev_database_env_never_reads_a_prod_shaped_secret(dev: dict[str, dict]):
    """Dev's DB credentials must not come from a Secret that carries prod's values.

    This is the regression that put the dev gateway on the prod database: the
    base `litellm-db-credentials` Secret holds PROD's connection string, and
    `nameSuffix` cloned it into dev as `litellm-db-credentials-dev`, so dev
    connected to prod and wrote spend logs and model rows there.

    Dev reads CNPG's own `adeo-litellm-postgres-dev-app` Secret instead. Any
    Secret named `litellm-db-credentials*` is a prod connection string by
    construction, so referencing one from dev is always wrong.
    """
    deployment = dev["Deployment/litellm-proxy-dev"]
    for env_name in _DEV_DB_ENV_VARS:
        name, key = _env_secret_source(deployment, env_name)
        assert not name.startswith("litellm-db-credentials"), (
            f"dev {env_name} reads {name!r}, which carries prod's connection string; "
            "use CNPG's adeo-litellm-postgres-dev-app Secret"
        )
        assert key, f"{env_name} must name a key in the Secret"


def test_dev_database_env_does_not_use_the_stale_cnpg_uri_key(dev: dict[str, dict]):
    """Dev must read CNPG's discrete fields, not the `uri` key.

    CNPG's `adeo-litellm-postgres-dev-app` Secret carries a 32-char `password`
    that authenticates and a 64-char password embedded in `uri` that does not,
    so pointing DATABASE_URL at `uri` fails startup with `P1000: Authentication
    failed`. The discrete fields plus `password` are the ones that work.
    """
    deployment = dev["Deployment/litellm-proxy-dev"]
    for env_name in _DEV_DB_ENV_VARS:
        _, key = _env_secret_source(deployment, env_name)
        assert key != "uri", (
            f"dev {env_name} reads the Secret's `uri` key, whose embedded password "
            "is stale; use the discrete host/username/password/dbname fields"
        )


def test_dev_and_prod_database_urls_target_different_hosts(prod: dict[str, dict], dev: dict[str, dict]):
    """Whatever dev points at, it must not be the host prod points at.

    The two gateways run the same workload. If they share a database, dev traffic
    lands in prod spend logs and model tables, and the dev janitor has nothing
    real to archive.
    """
    prod_url = _secret_value(prod["Secret/litellm-db-credentials"], "DATABASE_URL")
    prod_host = urlparse(prod_url).hostname
    assert prod_host, f"could not parse a host out of the prod DATABASE_URL: {prod_url!r}"

    name, key = _env_secret_source(dev["Deployment/litellm-proxy-dev"], "DATABASE_HOST")
    assert name != "litellm-db-credentials", f"dev must not read prod's {name!r} Secret"

    # Dev reads a Secret CNPG owns, so it is not in the render. The name is the
    # dev cluster's managed Secret, which is per-environment by construction.
    assert name == _DEV_CNPG_SECRET, (
        f"dev DATABASE_HOST reads {name!r}, which is neither declared in the dev "
        f"overlay nor the dev cluster's managed Secret {_DEV_CNPG_SECRET!r}"
    )
    assert key == "host", f"dev DATABASE_HOST must read the Secret's `host` key, got {key!r}"
    assert prod_host != f"{_DEV_CNPG_SECRET}", "prod must not point at the dev cluster"
    assert _DEV_DB_HOST not in prod_url, f"prod DATABASE_URL points at the dev host {_DEV_DB_HOST!r}: {prod_url!r}"


def _container_named(doc: dict, name: str) -> dict:
    return next(container for container in doc["spec"]["template"]["spec"]["containers"] if container["name"] == name)


def _env_sources_for(doc: dict, container_name: str) -> dict[str, object]:
    """Map one container's env vars to where their values come from."""
    out: dict[str, object] = {}
    for entry in _container_named(doc, container_name).get("env", []):
        value_from = entry.get("valueFrom") or {}
        if "secretKeyRef" in value_from:
            ref = value_from["secretKeyRef"]
            out[entry["name"]] = ("secret", ref["name"], ref["key"])
        elif "configMapKeyRef" in value_from:
            ref = value_from["configMapKeyRef"]
            out[entry["name"]] = ("configmap", ref["name"], ref["key"])
        else:
            out[entry["name"]] = ("value", entry.get("value"))
    return out


def test_collector_sidecar_is_dev_only(prod: dict[str, dict], dev: dict[str, dict]) -> None:
    """The collector sidecar is scoped to dev; prod must not gain a collector container."""
    prod_names = {
        container["name"] for container in prod["Deployment/litellm-proxy"]["spec"]["template"]["spec"]["containers"]
    }
    dev_deployment = dev["Deployment/litellm-proxy-dev"]
    dev_names = {container["name"] for container in dev_deployment["spec"]["template"]["spec"]["containers"]}
    assert "collector" not in prod_names
    assert "collector" in dev_names
    dev_collector = _container_named(dev_deployment, "collector")
    dev_gateway = _container_named(dev_deployment, "litellm")
    assert dev_collector["image"] == dev_gateway["image"]


_COLLECTOR_DATA_PLANE_ENV: Final = frozenset(
    {
        "LITELLM_MASTER_KEY",
        "LITELLM_SALT_KEY",
        "DATABASE_HOST",
        "DATABASE_USERNAME",
        "DATABASE_PASSWORD",
        "DATABASE_NAME",
        "LITELLM_PGBOUNCER_ENABLED",
        "REDIS_HOST",
        "REDIS_PORT",
        "REDIS_DB",
        "REDIS_PASSWORD",
        "REDIS_CONNECTION_POOL_TIMEOUT",
        "STORE_MODEL_IN_DB",
        "LITELLM_COLLECTOR_ENABLED",
        "LITELLM_COLLECTOR_ADDRESS",
        "LITELLM_COLLECTOR_BUFFER_SIZE",
        "LITELLM_COLLECTOR_ON_UNAVAILABLE",
        "LITELLM_COLLECTOR_DRAIN_TIMEOUT_SECONDS",
        "MALLOC_ARENA_MAX",
        "MALLOC_TRIM_THRESHOLD_",
        "MALLOC_MMAP_THRESHOLD_",
    }
)
_COLLECTOR_ONLY_ENV: Final = frozenset({"CONFIG_FILE_PATH", "LITELLM_JOB_ROLE"})


def test_dev_collector_env_matches_gateway_env(dev: dict[str, dict]) -> None:
    """The dev collector must never see a different DB, Redis, or secret source than the dev gateway."""
    deployment = dev["Deployment/litellm-proxy-dev"]
    gateway = _env_sources_for(deployment, "litellm")
    collector = _env_sources_for(deployment, "collector")
    assert set(collector) - set(gateway) == _COLLECTOR_ONLY_ENV
    assert _COLLECTOR_DATA_PLANE_ENV <= set(collector), "collector is missing required data-plane env"
    assert _COLLECTOR_DATA_PLANE_ENV <= set(gateway), "gateway is missing shared data-plane env"
    for key, source in collector.items():
        if key in _COLLECTOR_ONLY_ENV:
            continue
        assert gateway[key] == source, f"collector {key} differs from the gateway's source: {source} != {gateway[key]}"
    assert "DRAIN_ENDPOINT_TOKEN" not in collector
    assert "PROXY_BASE_URL" not in collector
