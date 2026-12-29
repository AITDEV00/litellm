"""Behavioral tests for the rollback package and its generated restore script.

These run the ACTUAL generated `rollback.sh` under bash against a faithful
kubectl fake, so they assert what the script does, not what its source says.
The fake reproduces Kubernetes semantics that matter here: it accepts a list of
`-f <file>` inputs, fails on a malformed object (the manifest.json defect),
tracks every object identity it is asked to apply, and returns distinct exit
codes for a clean diff, a differering diff and a hard failure.

The cluster is a disposable temporary directory plus a state file; nothing
touches a real cluster.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPTS: Final = _LAYER_ROOT / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import generate_rollback_package as grm  # noqa: E402

_PACKAGE: Final = _LAYER_ROOT / "deploy" / "rollback" / "prod-live-20261229b"
_HISTORICAL_PACKAGE: Final = _LAYER_ROOT / "deploy" / "rollback" / "prod-live-20261221"

BASH: Final = shutil.which("bash")


def _require_bash() -> None:
    if BASH is None:
        pytest.skip("bash is not available")


KUBECTL_FAKE: Final = r'''#!{python}
"""A kubectl fake with the semantics the restore script depends on."""
import json
import os
import sys

state_path = os.environ["FAKE_KUBECTL_STATE"]
with open(state_path) as fh:
    state = json.load(fh)

argv = sys.argv[1:]
calls = state.setdefault("calls", [])


def record(kind, files):
    calls.append({"command": kind, "files": [os.path.basename(f) for f in files]})
    state["calls"] = calls


def manifest_of(path):
    with open(path) as fh:
        text = fh.read()
    if path.endswith(".json") or not text.lstrip().startswith(("---", "apiVersion")):
        return None
    docs = [d for d in __import__("yaml").safe_load_all(text) if isinstance(d, dict) and d]
    return docs


def fail(message, code=1):
    print(message, file=sys.stderr)
    state["calls"] = calls
    with open(state_path, "w") as fh:
        json.dump(state, fh)
    sys.exit(code)


def save():
    state["calls"] = calls
    with open(state_path, "w") as fh:
        json.dump(state, fh)


if argv and argv[0] == "config" and len(argv) > 1 and argv[1] == "current-context":
    print(state.get("context", "kubernetes-admin@adeoaiengine"))
    sys.exit(0)

# The script passes kubectl's global flags before the verb: strip -n <ns>.
def verb_of(tokens):
    skip = {"-n", "--namespace", "--kubeconfig", "-o", "--output"}
    out = []
    i = 0
    while i < len(tokens):
        if tokens[i] in skip:
            i += 2
            continue
        out.append(tokens[i])
        i += 1
    return out


verb = verb_of(argv)

if verb and verb[0] == "get":
    if len(verb) > 1 and verb[1].lower() == "nodes":
        print("node/adeo-gpu-03 Ready")
        sys.exit(0)
    ns = ""
    for i, token in enumerate(argv):
        if token in ("-n", "--namespace") and i + 1 < len(argv):
            ns = argv[i + 1]
    kind = verb[1].lower() if len(verb) > 1 else ""
    if kind == "deploy":
        kind = "deployment"
    name = verb[2] if len(verb) > 2 else None
    jsonpath = next((token.split("=", 1)[1] for token in argv if token.startswith("jsonpath=")), None)
    selector = None
    for i, token in enumerate(argv):
        if token in ("-l", "--selector") and i + 1 < len(argv):
            selector = argv[i + 1]
    if kind == "pods":
        for pod in state.get("pods", []):
            print(f"pod/{pod}")
        sys.exit(0)
    if kind == "secret":
        live = state.get("secrets", {})
        key = f"{ns}/{name}"
        if key not in live:
            if jsonpath:
                print("")
                sys.exit(0)
            print(f'Error from server (NotFound): secrets "{name}" not found', file=sys.stderr)
            sys.exit(1)
        if jsonpath and ".data." in jsonpath:
            field = jsonpath.rsplit(".data.", 1)[1].rstrip("}")
            print(live[key].get(field, ""))
            sys.exit(0)
        sys.exit(0)
    if kind in ("deployment", "statefulset"):
        workloads = state.get("workloads", {})
        key = f"{ns}/{kind}/{name}"
        if selector is not None:
            for pod in state.get("pods", []):
                print(f"pod/{pod}")
            sys.exit(0)
        if key not in workloads:
            canonical = "Deployment" if kind == "deployment" else "StatefulSet"
            if any(o == f"{canonical}/{name}" for o in state.get("objects", [])):
                sys.exit(0)
            print(f'Error from server (NotFound): {kind} "{name}" not found', file=sys.stderr)
            sys.exit(1)
        if jsonpath:
            if "readyReplicas" in jsonpath:
                print(workloads[key].get(".status.readyReplicas", ""))
                sys.exit(0)
            if "replicas" in jsonpath and "ready" not in jsonpath:
                print(workloads[key].get(".status.replicas", ""))
                sys.exit(0)
            if "containers[" in jsonpath:
                container = jsonpath.split("@.name==")[1].split("'")[1]
                images = json.loads(workloads[key].get("jsonpath-containers", "{}"))
                print(images.get(container, ""))
                sys.exit(0)
            print(workloads[key].get(jsonpath, ""))
            sys.exit(0)
        sys.exit(0)
    canonical = {
        "cluster": "Cluster",
        "configmap": "ConfigMap",
        "networkpolicy": "NetworkPolicy",
        "servicemonitor": "ServiceMonitor",
        "serviceaccount": "ServiceAccount",
        "role": "Role",
        "rolebinding": "RoleBinding",
        "cronjob": "CronJob",
        "poddisruptionbudget": "PodDisruptionBudget",
        "pdb": "PodDisruptionBudget",
        "service": "Service",
        "ingress": "Ingress",
    }.get(kind, kind)
    present = state.get("objects", [])
    if not any(o == f"{canonical}/{name}" for o in present):
        print(f'Error from server (NotFound): {kind} "{name}" not found', file=sys.stderr)
        sys.exit(1)
    if jsonpath:
        print(state.get("object_fields", {}).get(f"{canonical}/{name}", {}).get(jsonpath, ""))
    sys.exit(0)

if verb and verb[0] in ("apply", "diff"):
    command = verb[0]
    files = []
    for i, token in enumerate(argv):
        if token == "-f":
            target = argv[i + 1]
            if os.path.isdir(target):
                # kubectl expands a directory input to every file in it, which
                # is exactly why manifest.json reaches validation.
                files.extend(
                    os.path.join(target, entry) for entry in sorted(os.listdir(target)) if os.path.isfile(os.path.join(target, entry))
                )
            else:
                files.append(target)
    dry_run = "--dry-run=server" in argv
    if not files:
        fail("error: no objects passed to apply")
    identities = []
    for path in files:
        docs = manifest_of(path)
        if docs is None:
            fail(
                f'error: error validating "{os.path.basename(path)}": '
                "error validating data: [apiVersion not set, kind not set]"
            )
        for doc in docs:
            if not doc.get("apiVersion") or not doc.get("kind"):
                fail(f"error: {os.path.basename(path)}: apiVersion or kind not set")
            identities.append(f"{doc['kind']}/{doc['metadata']['name']}")
    record(command + ("-dry" if dry_run else ""), files)
    if command == "diff":
        status = state.get("diff_status", 1)
        print("--- live")
        print("+++ package")
        if status == 0:
            pass
        elif status == 1:
            print("-  image: old")
            print("+  image: new")
        elif status == 2:
            print("error: server unavailable", file=sys.stderr)
        save()
        sys.exit(status)
    if command == "apply" and not dry_run:
        if os.environ.get("FAKE_APPLY_FAIL") == "1":
            fail("error: apply failed")
        state["applied"] = identities
        save()
        sys.exit(0)
    save()
    sys.exit(0)

if verb and verb[0] == "wait":
    status = state.get("cnpg_wait_status", 0)
    if status != 0:
        fail("error: cluster did not become Ready")
    sys.exit(0)

if verb and verb[0] == "rollout":
    status = state.get("rollout_status", 0)
    if status != 0:
        fail("error: deployment did not complete within 600s")
    sys.exit(0)

if verb and verb[0] == "exec":
    if "pgrep -c" in " ".join(argv):
        print("pgrep: invalid option -- 'c'", file=sys.stderr)
        sys.exit(1)
    print("1")
    sys.exit(0)

fail("unexpected kubectl invocation: " + " ".join(argv), code=99)
'''


def _write_fake(tmp_path: Path) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    fake = bindir / "kubectl"
    # Use the interpreter running the tests so the fake sees the same yaml module.
    fake.write_text(KUBECTL_FAKE.replace("{python}", sys.executable, 1))
    fake.chmod(0o755)
    return bindir


def _state(tmp_path: Path, **overrides) -> Path:
    manifests: Final = grm.load_package(_PACKAGE)
    workloads: dict[str, dict[str, str]] = {}
    objects: list[str] = []
    for _, doc in manifests:
        kind: Final = doc["kind"]
        name: Final = doc["metadata"]["name"]
        objects.append(f"{kind}/{name}")
        if kind in ("Deployment", "StatefulSet"):
            plural: Final = "deployment" if kind == "Deployment" else "statefulset"
            namespace: Final = doc["metadata"].get("namespace", "")
            workloads[f"{namespace}/{plural}/{name}"] = {
                ".spec.replicas": "2",
                ".status.readyReplicas": "2",
                ".status.replicas": "2",
                "jsonpath-containers": json.dumps(grm.container_images(doc)),
            }
    state = {
        "context": grm.EXPECTED_CONTEXT,
        "secrets": {
            f"{spec.namespace}/{spec.name}": {key: "c3ludGhldGlj" for key in spec.required_keys}
            for spec in grm.CREDENTIAL_SETS
        },
        "workloads": workloads,
        "objects": objects,
        "pods": [f"litellm-proxy-{suffix}" for suffix in ("aaaaa", "bbbbb")],
        "diff_status": 1,
        "rollout_status": 0,
    }
    state.update(overrides)
    path = tmp_path / "fake-state.json"
    path.write_text(json.dumps(state))
    return path


def _copy_package(tmp_path: Path, source: Path = _PACKAGE) -> Path:
    target = tmp_path / "package"
    shutil.copytree(source, target)
    return target


def _run(
    package: Path,
    tmp_path: Path,
    state: Path,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    _require_bash()
    bindir = _write_fake(tmp_path)
    base_env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "FAKE_KUBECTL_STATE": str(state),
        "ROLLBACK_YES": "1",
        "ROLLBACK_API_KEY": "sk-test-key",
        "ROLLBACK_PUBLIC_BASE": _health_stub(tmp_path),
    }
    if env:
        base_env.update(env)
    return subprocess.run(
        [str(Path(BASH)), str(package / "rollback.sh")],
        capture_output=True,
        text=True,
        env=base_env,
        cwd=str(package),
        timeout=120,
    )


def _health_stub(tmp_path: Path) -> str:
    """A local HTTP server standing in for the public host, so no test hits prod."""

    if _HEALTH_URL.get("url"):
        return _HEALTH_URL["url"]
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            authorized = self.path.startswith("/v1/models")
            if authorized and not self.headers.get("Authorization", "").startswith("Bearer sk-"):
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{\"data\": []}")

        def log_message(self, *args: object) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _HEALTH_URL["url"] = f"http://127.0.0.1:{server.server_port}"
    return _HEALTH_URL["url"]


_HEALTH_URL: dict[str, str] = {}


def _applied(state: Path) -> list[str]:
    return json.loads(state.read_text()).get("applied", [])


def _calls(state: Path) -> list[dict]:
    return json.loads(state.read_text()).get("calls", [])


def _captured(directory: Path, name: str) -> dict:
    for path in grm.apply_inputs(directory):
        if path.name == name:
            return yaml.safe_load(path.read_text())
    raise AssertionError(f"{name} is not an apply input of {directory}")


class TestManifestJsonIsNeverAnApplyInput:
    """The exact defect that shipped: a directory apply feeds manifest.json to kubectl."""

    def test_generated_restore_never_passes_manifest_json(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode == 0, result.stderr

        for call in _calls(state):
            assert "manifest.json" not in call["files"], call
            assert "README.md" not in call["files"], call
            assert "SHA256SUMS" not in call["files"], call
            for name in ("apply-inputs.txt", "credentials.txt", "required-objects.txt", "expected-images.txt"):
                assert name not in call["files"], call

    def test_directory_apply_would_have_failed(self, tmp_path: Path) -> None:
        """Pin the old behavior as genuinely broken so the fix cannot regress silently."""
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        bindir: Final = _write_fake(tmp_path)
        env: Final = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_KUBECTL_STATE": str(state)}
        old: Final = subprocess.run(
            ["kubectl", "apply", "--dry-run=server", "--recursive=false", "-f", str(package)],
            capture_output=True,
            text=True,
            env=env,
        )
        assert old.returncode != 0, "the fake must reject a directory containing metadata files"
        assert "apiVersion not set, kind not set" in old.stderr


class TestFailClosedBeforeMutation:
    def test_wrong_context_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path, context="kind-dev")
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "expected" in result.stderr
        assert _applied(state) == []

    def test_modified_file_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        victim: Final = package / "deployment_litellm-proxy.yaml"
        victim.write_text(victim.read_text() + "\n# tampered\n")
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "hash mismatch" in result.stderr
        assert _applied(state) == []

    def test_missing_credential_secret_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        secrets: Final = json.loads(_state(tmp_path).read_text())["secrets"]
        del secrets["adeo-litellm/litellm-master-key"]
        state: Final = _state(tmp_path, secrets=secrets)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "litellm-master-key" in result.stderr
        assert _applied(state) == []

    def test_empty_required_credential_key_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        secrets: Final = json.loads(_state(tmp_path).read_text())["secrets"]
        secrets["adeo-litellm/litellm-salt-key"] = {"salt-key": ""}
        state: Final = _state(tmp_path, secrets=secrets)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "required key 'salt-key'" in result.stderr
        assert _applied(state) == []

    def test_missing_required_object_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path, objects=["Deployment/litellm-proxy"])
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "required object" in result.stderr
        assert _applied(state) == []

    def test_server_error_on_diff_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path, diff_status=2)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "diff failed" in result.stderr
        assert _applied(state) == []

    def test_diff_output_stays_outside_read_only_package(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        package.chmod(0o555)
        diff_file: Final = tmp_path / "review.diff"
        try:
            state: Final = _state(tmp_path)
            result: Final = _run(package, tmp_path, state, env={"ROLLBACK_DIFF_FILE": str(diff_file)})
            assert result.returncode == 0, result.stderr
            assert diff_file.is_file()
            assert not (package / "last-diff.txt").exists()
        finally:
            package.chmod(0o755)

    def test_failing_server_dry_run_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        victim: Final = package / "pdb_litellm-proxy-pdb.yaml"
        # Keep SHA256SUMS in step so the run reaches the dry-run stage.
        doc: Final = yaml.safe_load(victim.read_text())
        doc["apiVersion"] = ""
        victim.write_text(yaml.safe_dump(doc, sort_keys=True))
        sums: Final = [
            f"{grm._sha256(victim.read_text())}  {victim.name}\n" if line.split()[-1] == victim.name else line
            for line in (package / "SHA256SUMS").read_text().splitlines(keepends=True)
        ]
        (package / "SHA256SUMS").write_text("".join(sums))
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "dry-run" in result.stderr
        assert _applied(state) == []

    def test_success_requires_every_stage(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode == 0, result.stderr
        assert "rollback complete" in result.stdout
        commands: Final = [c["command"] for c in _calls(state)]
        assert "apply-dry" in commands
        assert "diff" in commands
        assert "apply" in commands


class TestApplySetIsNonSecret:
    def test_no_secret_is_an_apply_input(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        docs: Final = grm.load_package(package)
        kinds: Final = {doc["kind"] for _, doc in docs}
        assert "Secret" not in kinds

    def test_matchable_kinds_cover_the_rollback_inventory(self, tmp_path: Path) -> None:
        docs: Final = grm.load_package(_PACKAGE)
        identities: Final = {(doc["kind"], doc["metadata"]["name"], doc["metadata"].get("namespace", "")) for _, doc in docs}
        for required in (
            ("Deployment", "litellm-proxy", "adeo-litellm"),
            ("Deployment", "oicm-discovery-controller", "adeo-litellm"),
            ("Deployment", "litellm-mcp-broker", "adeo-litellm"),
            ("ServiceAccount", "oicm-discovery-controller", "adeo-litellm"),
            ("Role", "oicm-discovery-controller", "adeo"),
            ("RoleBinding", "oicm-discovery-controller", "adeo"),
            ("Ingress", "litellm-proxy", "adeo-litellm"),
            ("Ingress", "litellm-mcp-tunnel", "adeo-litellm"),
            ("StatefulSet", "litellm-redis", "redis"),
            ("Service", "litellm-redis", "redis"),
            ("ConfigMap", "litellm-redis-config", "redis"),
            ("Cluster", "adeo-litellm-postgres", "adeo-litellm"),
            ("CronJob", "spend-logs-janitor-prod", "adeo-litellm"),
            ("ServiceMonitor", "litellm-proxy-service-monitor", "adeo-litellm"),
            ("NetworkPolicy", "allow-all-from-adeo-litellm", "adeo"),
        ):
            assert required in identities, f"{required} missing from the rollback apply set"

    def test_credential_stubs_live_outside_the_apply_set(self) -> None:
        stubs: Final = sorted((_PACKAGE / grm.AUDIT_STUBS_DIRNAME).glob("*.yaml"))
        assert stubs, "expected metadata-only credential stubs for audit context"
        names: Final = {p.name for p in grm.apply_inputs(_PACKAGE)}
        assert not (names & {p.name for p in stubs})
        for stub in stubs:
            doc: Final = yaml.safe_load(stub.read_text())
            assert "data" not in doc and "stringData" not in doc


class TestStatefulObjectRestore:
    def test_cnpg_cluster_and_redis_configmap_are_applied(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode == 0, result.stderr
        applied: Final = _applied(state)
        assert "Cluster/adeo-litellm-postgres" in applied
        assert "ConfigMap/litellm-redis-config" in applied

    def test_missing_cnpg_cluster_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        objects: Final = [
            f"{doc['kind']}/{doc['metadata']['name']}"
            for _, doc in grm.load_package(_PACKAGE)
            if doc["metadata"]["name"] != "adeo-litellm-postgres"
        ]
        state: Final = _state(tmp_path, objects=objects)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "adeo-litellm-postgres" in result.stderr
        assert _applied(state) == []

    def test_missing_redis_configmap_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        objects: Final = [
            f"{doc['kind']}/{doc['metadata']['name']}"
            for _, doc in grm.load_package(_PACKAGE)
            if not (doc["kind"] == "ConfigMap" and doc["metadata"]["name"] == "litellm-redis-config")
        ]
        state: Final = _state(tmp_path, objects=objects)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "litellm-redis-config" in result.stderr
        assert _applied(state) == []

    def test_cnpg_cluster_not_ready_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path, cnpg_wait_status=1)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "adeo-litellm-postgres" in result.stderr
        assert "rollback complete" not in result.stdout


class TestRedisCredentialsAndReleaseCreatedObjects:
    def test_redis_namespace_password_secret_is_checked(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        credentials: Final = (package / "credentials.txt").read_text().splitlines()
        assert "litellm-redis-password|redis|password" in credentials

    def test_missing_redis_namespace_password_secret_aborts(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        secrets: Final = json.loads(_state(tmp_path).read_text())["secrets"]
        del secrets["redis/litellm-redis-password"]
        state: Final = _state(tmp_path, secrets=secrets)
        result: Final = _run(package, tmp_path, state)
        assert result.returncode != 0
        assert "redis/litellm-redis-password" in result.stderr
        assert _applied(state) == []

    def test_release_created_redis_objects_are_reported_and_not_applied(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        live: Final = json.loads(state.read_text())
        live["objects"] = [
            *live["objects"],
            "StatefulSet/litellm-redis-cache",
            "Service/litellm-redis-cache",
            "ConfigMap/litellm-redis-cache-config",
        ]
        state.write_text(json.dumps(live))
        result: Final = _run(package, tmp_path, state)
        assert result.returncode == 0, result.stderr
        assert "StatefulSet/litellm-redis-cache (ns redis) remains untouched" in result.stdout
        assert "Service/litellm-redis-cache (ns redis) remains untouched" in result.stdout
        assert "ConfigMap/litellm-redis-cache-config (ns redis) remains untouched" in result.stdout
        applied: Final = _applied(state)
        for identity in (
            "StatefulSet/litellm-redis-cache",
            "Service/litellm-redis-cache",
            "ConfigMap/litellm-redis-cache-config",
        ):
            assert identity not in applied, "release-created objects must never be apply inputs"
        assert all(call["command"] != "delete" for call in _calls(state))


class TestImageProvenance:
    """Broker and sidecar must be recorded by container name, not by order."""

    def test_manifest_images_are_keyed_by_container_name(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        state: Final = _state(tmp_path)
        assert _run(package, tmp_path, state).returncode == 0
        manifest: Final = json.loads((package / "manifest.json").read_text())
        broker: Final = manifest["images_by_workload"]["litellm-mcp-broker"]
        assert set(broker) == {"broker", "source-link"}
        assert broker["broker"] != broker["source-link"], "broker and sidecar image identities must differ"

    def test_manifest_matches_the_captured_broker_deployment(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        captured: Final = grm.container_images(_captured(_PACKAGE, "deployment_litellm-mcp-broker.yaml"))
        recorded: Final = manifest["images_by_workload"]["litellm-mcp-broker"]
        for container in ("broker", "source-link"):
            assert recorded[container] == captured[container], f"{container} image drifted from the captured Deployment"

    def test_dual_container_fixture_records_distinct_images(self, tmp_path: Path) -> None:
        responses: Final = _full_cluster_responses()
        responses[("-n", "adeo-litellm", "get", "deployments.apps", "litellm-mcp-broker", "-o", "yaml")] = (
            yaml.safe_dump(_dual_container_broker("broker-img:1@sha256:aaa", "sidecar-img:2@sha256:bbb"))
        )
        runner: Final = _FakeRunner(responses)
        out: Final = tmp_path / "pkg"
        assert grm.capture(output=out, runner=runner, release="test", source_commit="deadbeef") == 0
        manifest: Final = json.loads((out / "manifest.json").read_text())
        recorded: Final = manifest["images_by_workload"]["litellm-mcp-broker"]
        assert recorded["broker"] == "broker-img:1@sha256:aaa"
        assert recorded["source-link"] == "sidecar-img:2@sha256:bbb"
        assert recorded["broker"] != recorded["source-link"]

    def test_expected_images_compare_by_container_name(self) -> None:
        lines: Final = (_PACKAGE / "expected-images.txt").read_text().splitlines()
        broker: Final = [line for line in lines if "litellm-mcp-broker" in line]
        assert len(broker) == 2
        assert any("|broker|" in line for line in broker)
        assert any("|source-link|" in line for line in broker)
        assert broker[0].split("|")[4] != broker[1].split("|")[4]
        assert any(line.startswith("StatefulSet|redis|litellm-redis|redis|") for line in lines)
        assert all(len(line.split("|")) == 5 and all(line.split("|")[:4]) for line in lines)


def _dual_container_broker(broker_image: str, sidecar_image: str) -> dict:
    """The source-link container is FIRST on purpose: order-based selection must fail."""

    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": "litellm-mcp-broker", "namespace": "adeo-litellm"},
        "spec": {
            "replicas": 1,
            "template": {
                "metadata": {"labels": {"app": "litellm-mcp-broker"}},
                "spec": {
                    "containers": [
                        {"name": "source-link", "image": sidecar_image},
                        {"name": "broker", "image": broker_image},
                    ]
                },
            },
        },
    }


class _FakeRunner:
    """An injected kubectl seam backed by an in-memory response map."""

    def __init__(self, responses: dict[tuple[str, ...], str]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, args: tuple[str, ...]) -> str:
        self.calls.append(args)
        if args not in self._responses:
            if "--ignore-not-found" in args:
                return ""
            raise RuntimeError(f"kubectl {' '.join(args)} failed: not found")
        return self._responses[args]


class TestGenerationFromCluster:
    def test_capture_writes_lists_and_no_secret_in_apply_set(self, tmp_path: Path) -> None:
        runner: Final = _FakeRunner(_full_cluster_responses())
        out: Final = tmp_path / "pkg"
        assert grm.capture(output=out, runner=runner, release="test", source_commit="deadbeef") == 0
        assert (out / "apply-inputs.txt").is_file()
        docs: Final = grm.load_package(out)
        assert "Secret" not in {doc["kind"] for _, doc in docs}
        stubs: Final = list((out / grm.AUDIT_STUBS_DIRNAME).glob("*.yaml"))
        assert len(stubs) == len(grm.CREDENTIAL_SETS)

    def test_capture_refuses_an_existing_directory(self, tmp_path: Path) -> None:
        out: Final = tmp_path / "pkg"
        out.mkdir()
        runner: Final = _FakeRunner(_full_cluster_responses())
        sentinel: Final = out / "keep.txt"
        sentinel.write_text("history")
        with pytest.raises(FileExistsError):
            grm.capture(output=out, runner=runner, release="test", source_commit="deadbeef")
        assert sentinel.read_text() == "history", "an existing package directory must never be overwritten"

    def test_rebuild_preserves_capture_timestamp_and_source_commit(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        before: Final = json.loads((package / "manifest.json").read_text())
        assert grm.rebuild(package) == 0
        after: Final = json.loads((package / "manifest.json").read_text())
        assert after["captured_at_utc"] == before["captured_at_utc"]
        assert after["source_commit"] == before["source_commit"]
        assert after["release_preceding"] == before["release_preceding"]

    def test_rebuild_moves_secret_stubs_out_of_the_apply_set(self, tmp_path: Path) -> None:
        package: Final = _copy_package(tmp_path)
        for stub in (_PACKAGE / grm.AUDIT_STUBS_DIRNAME).glob("*.yaml"):
            shutil.copy(stub, package / stub.name)
        shutil.rmtree(package / grm.AUDIT_STUBS_DIRNAME)
        assert grm.rebuild(package) == 0
        assert not list(package.glob("secret_*.yaml"))
        assert len(list((package / grm.AUDIT_STUBS_DIRNAME).glob("*.yaml"))) == len(grm.CREDENTIAL_SETS)


def _full_cluster_responses() -> dict[tuple[str, ...], str]:
    """Responses for every CAPTURED object plus the credential stubs."""

    responses: dict[tuple[str, ...], str] = {}
    for plural, name, ns in grm.CAPTURED:
        group: Final = grm._group_name(plural)
        responses[("-n", ns, "get", group, name, "-o", "yaml")] = yaml.safe_dump(_object_for(plural, name, ns))
    for spec in grm.CREDENTIAL_SETS:
        responses[("-n", spec.namespace, "get", "secret", spec.name, "-o", "yaml")] = yaml.safe_dump(
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": spec.name, "namespace": spec.namespace},
                "type": "Opaque",
                "data": {key: "c3ludGhldGlj" for key in spec.required_keys},
            }
        )
    return responses


def _object_for(plural: str, name: str, ns: str) -> dict:
    containers: Final = {
        "litellm-proxy": [{"name": "litellm", "image": "gw:1"}],
        "oicm-discovery-controller": [{"name": "controller", "image": "ctl:1"}],
        "litellm-mcp-broker": [{"name": "source-link", "image": "side:1"}, {"name": "broker", "image": "brk:1"}],
        "rustfs": [{"name": "rustfs", "image": "rfs:1"}],
        "litellm-redis": [{"name": "redis", "image": "red:1"}],
    }
    if plural in ("deployment", "statefulset"):
        kind: Final = "Deployment" if plural == "deployment" else "StatefulSet"
        return {
            "apiVersion": "apps/v1",
            "kind": kind,
            "metadata": {"name": name, "namespace": ns},
            "spec": {"template": {"spec": {"containers": containers[name]}}},
        }
    if plural == "cluster":
        return {
            "apiVersion": "postgresql.cnpg.io/v1",
            "kind": "Cluster",
            "metadata": {"name": name, "namespace": ns},
            "spec": {"instances": 1, "postgresql": {"parameters": {"max_connections": "200"}}},
        }
    kind: Final = {
        "configmap": "ConfigMap",
        "service": "Service",
        "poddisruptionbudget": "PodDisruptionBudget",
        "networkpolicy": "NetworkPolicy",
        "ingress": "Ingress",
        "servicemonitor": "ServiceMonitor",
        "serviceaccount": "ServiceAccount",
        "role": "Role",
        "rolebinding": "RoleBinding",
        "cronjob": "CronJob",
    }[plural]
    return {"apiVersion": "v1", "kind": kind, "metadata": {"name": name, "namespace": ns}, "data": {}}


class TestNoDestructiveOrLeakyCommands:
    def test_script_never_deletes_or_prunes(self) -> None:
        script: Final = (_PACKAGE / "rollback.sh").read_text()
        for forbidden in ("kubectl delete", "--prune", "delete deployment", "delete service"):
            assert forbidden not in script, f"restore script must never contain {forbidden}"

    def test_script_reports_release_created_objects_without_deleting(self) -> None:
        script: Final = (_PACKAGE / "rollback.sh").read_text()
        assert "release-created.txt" in script
        assert "optional explicit cleanup only" in script

    def test_script_never_prints_secret_payloads(self) -> None:
        script: Final = (_PACKAGE / "rollback.sh").read_text()
        assert "jsonpath={.data}" not in script
        assert "get secret" in script, "the presence check must still run"
        assert "-o yaml" not in script, "the script must never dump a Secret"

    def test_no_historic_blanket_rollback_reference(self) -> None:
        script: Final = (_PACKAGE / "rollback.sh").read_text()
        assert "prod-live-20261119" not in script
        assert "gateway.yaml" not in script


class TestHistoricalBaselinePreserved:
    def test_canonical_gateway_pins_the_live_release(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        gateway: Final = manifest["images_by_workload"]["litellm-proxy"]["litellm"]
        assert "jya0-v1.108.34-prod" in gateway
        assert "d2fd30c3187539a9c0ea805e06fd582bbb8e2c5c2304923a7aa88d4a1d818451" in gateway

    def test_historical_package_remains_untouched(self) -> None:
        manifest: Final = json.loads((_HISTORICAL_PACKAGE / "manifest.json").read_text())
        assert manifest["captured_at_utc"] == "2026-12-21T13:16:02Z"
        gateway: Final = manifest["images_by_workload"]["litellm-proxy"]["litellm"]
        assert "jya0-v1.108.21-prod" in gateway
        assert "018e2eb223a079a674b899474f201de560515e22e4a989dc439d511c8f3a480a" in gateway
        assert (_HISTORICAL_PACKAGE / "rollback.sh").is_file()

    def test_metadata_matches_captured_inputs_not_current_live(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        for file_name, workload, container in (
            ("deployment_litellm-proxy.yaml", "litellm-proxy", "litellm"),
            ("deployment_oicm-discovery-controller.yaml", "oicm-discovery-controller", "controller"),
            ("deployment_litellm-mcp-broker.yaml", "litellm-mcp-broker", "broker"),
            ("deployment_litellm-mcp-broker.yaml", "litellm-mcp-broker", "source-link"),
        ):
            captured: Final = grm.container_images(_captured(_PACKAGE, file_name))[container]
            recorded: Final = manifest["images_by_workload"][workload][container]
            assert recorded == captured

    def test_capture_timestamp_is_current(self) -> None:
        manifest: Final = json.loads((_PACKAGE / "manifest.json").read_text())
        assert manifest["captured_at_utc"].startswith(("2026-12-27T", "2026-12-28T", "2026-12-29T"))
