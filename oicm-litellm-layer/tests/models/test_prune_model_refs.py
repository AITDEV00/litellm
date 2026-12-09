"""Exercise prune_model_refs.sh against a stateful localhost Admin API stub.

The script edits access lists, so the failures that matter are the ones that
touch the wrong object: pruning something that was active, or emptying a list
and thereby granting all-model access. Both are asserted here, alongside the
dry-run default and the exact-match contract.
"""

import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "models" / "prune_model_refs.sh"
RETIRED = "old-model"
KEPT = "keep-model"
OTHER = "other-model"

for tool in ("bash", "curl", "jq"):
    if shutil.which(tool) is None:
        raise RuntimeError(f"{tool} is required to execute the Bash CLI tests")


@dataclass
class State:
    keys: list = field(default_factory=list)
    teams: list = field(default_factory=list)
    orgs: list = field(default_factory=list)
    spend: list = field(default_factory=list)
    requests: list = field(default_factory=list)


@pytest.fixture
def gateway():
    state = State()

    class Handler(BaseHTTPRequestHandler):
        def respond(self, body: object, status: int = 200):
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            state.requests.append({"method": "GET", "path": self.path})
            if self.path == "/organization/list":
                self.respond(state.orgs)
                return
            if self.path == "/team/list":
                self.respond(state.teams)
                return
            if self.path.startswith("/key/list"):
                self.respond({"keys": state.keys, "total_pages": 1, "total_count": len(state.keys)})
                return
            self.respond({"detail": "not found"}, 404)

        def do_POST(self):
            return self._write()

        def do_PATCH(self):
            return self._write()

        def _write(self):
            if self.headers.get("Expect", "").lower() == "100-continue":
                self.send_response_only(100)
                self.end_headers()
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            state.requests.append({"method": self.command, "path": self.path, "body": body})
            models = body.get("models", [])
            if self.path == "/key/update":
                _set(state.keys, "token", body.get("key"), models)
            elif self.path == "/team/update":
                _set(state.teams, "team_id", body.get("team_id"), models)
            elif self.path == "/organization/update":
                _set(state.orgs, "organization_id", body.get("organization_id"), models)
            else:
                self.respond({"detail": "not found"}, 404)
                return
            self.respond({"message": "updated"})

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)


def _set(rows, id_field, target, models):
    for row in rows:
        if row[id_field] == target:
            row["models"] = models


def cli(gateway, arguments):
    state, base_url = gateway
    spend_file = Path(base_url.replace("http://127.0.0.1:", "/tmp/spend-")) .with_suffix(".json")
    spend_file.write_text(json.dumps(state.spend))
    environ = {
        "PROXY_BASE_URL": base_url,
        "LITELLM_API_KEY": "test-secret",
        "PATH": os.environ["PATH"],
        "SPEND_JSON": str(spend_file),
    }
    result = subprocess.run(
        [str(SCRIPT), *arguments, "--spend-json", str(spend_file)],
        env=environ, capture_output=True, text=True, check=False,
    )
    spend_file.unlink(missing_ok=True)
    assert "test-secret" not in result.stdout
    assert "test-secret" not in result.stderr
    return result


def writes(state):
    return [r for r in state.requests if r["method"] in ("POST", "PATCH")]


def test_dry_run_writes_nothing_and_lists_the_idle_objects(gateway):
    state, _ = gateway
    state.keys = [
        {"token": "k-idle", "key_alias": "idle", "models": [RETIRED, KEPT]},
        {"token": "k-used", "key_alias": "used", "models": [RETIRED, KEPT]},
    ]
    state.spend = [{"api_key": "k-used", "team_id": None, "organization_id": None, "model_group": RETIRED}]
    result = cli(gateway, ["--model", RETIRED])
    assert result.returncode == 0, result.stderr
    assert "k-idle" in result.stdout or "idle" in result.stdout
    assert writes(state) == []
    assert state.keys[0]["models"] == [RETIRED, KEPT]


def test_apply_keeps_active_objects_and_prunes_only_the_retired_name(gateway):
    state, _ = gateway
    state.keys = [
        {"token": "k-idle", "key_alias": "idle", "models": [RETIRED, KEPT]},
        {"token": "k-used", "key_alias": "used", "models": [RETIRED, KEPT]},
    ]
    state.teams = [
        {"team_id": "t-idle", "team_alias": "t-idle", "models": [RETIRED, OTHER]},
        {"team_id": "t-used", "team_alias": "t-used", "models": [RETIRED]},
    ]
    state.spend = [
        {"api_key": "k-used", "team_id": "t-used", "organization_id": None, "model_group": RETIRED},
    ]
    result = cli(gateway, ["--model", RETIRED, "--apply"])
    assert result.returncode == 0, result.stderr
    by_token = {k["token"]: k["models"] for k in state.keys}
    assert by_token["k-idle"] == [KEPT]
    assert by_token["k-used"] == [RETIRED, KEPT]
    by_team = {t["team_id"]: t["models"] for t in state.teams}
    assert by_team["t-idle"] == [OTHER]
    assert by_team["t-used"] == [RETIRED]


def test_object_that_would_be_emptied_is_blocked_not_left_open(gateway):
    state, _ = gateway
    state.keys = [{"token": "k-only", "key_alias": "only", "models": [RETIRED]}]
    result = cli(gateway, ["--model", RETIRED, "--apply"])
    assert result.returncode != 0
    assert state.keys[0]["models"] == [RETIRED]
    assert writes(state) == []


def test_allow_empty_writes_no_default_models_rather_than_an_empty_list(gateway):
    state, _ = gateway
    state.keys = [{"token": "k-only", "key_alias": "only", "models": [RETIRED]}]
    result = cli(gateway, ["--model", RETIRED, "--allow-empty", "--apply"])
    assert result.returncode == 0, result.stderr
    assert state.keys[0]["models"] == ["no-default-models"]


def test_name_that_merely_contains_the_target_is_untouched(gateway):
    state, _ = gateway
    state.keys = [{"token": "k1", "key_alias": "k1", "models": [f"{RETIRED}-flash", KEPT]}]
    result = cli(gateway, ["--model", RETIRED, "--apply"])
    assert result.returncode == 0, result.stderr
    assert state.keys[0]["models"] == [f"{RETIRED}-flash", KEPT]
    assert writes(state) == []


def test_scope_limit_prevents_touching_other_levels(gateway):
    state, _ = gateway
    state.keys = [{"token": "k-idle", "key_alias": "idle", "models": [RETIRED, KEPT]}]
    state.teams = [{"team_id": "t-idle", "team_alias": "t-idle", "models": [RETIRED, OTHER]}]
    result = cli(gateway, ["--model", RETIRED, "--only", "teams", "--apply"])
    assert result.returncode == 0, result.stderr
    assert state.keys[0]["models"] == [RETIRED, KEPT]
    assert state.teams[0]["models"] == [OTHER]


def test_a_key_with_any_spend_in_the_file_is_treated_as_active(gateway):
    """The spend load filters by model; the script trusts what it is handed.

    Erring toward "active" is the safe direction, since a wrongly-active object
    keeps access while a wrongly-idle one loses it.
    """
    state, _ = gateway
    state.keys = [{"token": "k1", "key_alias": "k1", "models": [RETIRED, KEPT]}]
    state.spend = [{"api_key": "k1", "team_id": None, "organization_id": None, "model_group": OTHER}]
    result = cli(gateway, ["--model", RETIRED, "--apply"])
    assert result.returncode == 0, result.stderr
    assert state.keys[0]["models"] == [RETIRED, KEPT]


def test_apply_then_verification_reports_success(gateway):
    state, _ = gateway
    state.keys = [{"token": "k-idle", "key_alias": "idle", "models": [RETIRED, KEPT]}]
    result = cli(gateway, ["--model", RETIRED, "--apply"])
    assert result.returncode == 0, result.stderr
    assert "verified" in result.stdout.lower()
