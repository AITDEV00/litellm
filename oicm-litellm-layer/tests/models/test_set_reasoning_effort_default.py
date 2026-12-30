"""Exercise set_reasoning_effort_default.sh against a stateful localhost Admin API stub.

`/model/info` returns one row per model-group alias pointing at the same
deployment id, so an id can match several rows while naming one deployment.
The CLI must still resolve it, patch it once, and verify it; a model name
shared by several distinct deployments must be refused.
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

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "models" / "set_reasoning_effort_default.sh"
DEEPSEEK = "deepseek-ai/DeepSeek-V4.1-Flash"
ALIASES = ("zai-org/GLM-5.3-Flash", "deepseek-ai/DeepSeek-V4-Flash-0731")

for tool in ("bash", "curl", "jq"):
    if shutil.which(tool) is None:
        raise RuntimeError(f"{tool} is required to execute the Bash CLI tests")


@dataclass
class Deployment:
    model_id: str
    model_name: str
    reasoning_effort: str | None = None

    def info_row(self, model_name: str | None = None) -> dict:
        litellm_params: dict = {"model": f"hosted_vllm/{self.model_name}"}
        if self.reasoning_effort is not None:
            litellm_params["reasoning_effort"] = self.reasoning_effort
        return {
            "model_name": model_name or self.model_name,
            "litellm_params": litellm_params,
            "model_info": {"id": self.model_id},
        }


@dataclass
class State:
    deployments: list[Deployment]
    patches: list[dict] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)

    def model_info_rows(self) -> list[dict]:
        rows = []
        for deployment in self.deployments:
            rows.append(deployment.info_row())
            if deployment.model_name == DEEPSEEK:
                rows.extend(deployment.info_row(alias) for alias in ALIASES)
        return rows


@pytest.fixture
def gateway():
    state = State(
        deployments=[
            Deployment(model_id="dep-local-1", model_name=DEEPSEEK),
            Deployment(model_id="dep-local-2", model_name=DEEPSEEK),
        ]
    )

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
            if self.path == "/model/info":
                self.respond({"data": state.model_info_rows()})
                return
            self.respond({"detail": "not found"}, 404)

        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
            state.requests.append({"method": "PATCH", "path": self.path, "body": body})
            prefix, suffix = "/model/", "/update"
            if not (self.path.startswith(prefix) and self.path.endswith(suffix)):
                self.respond({"detail": "not found"}, 404)
                return
            model_id = self.path[len(prefix):-len(suffix)]
            deployment = next((d for d in state.deployments if d.model_id == model_id), None)
            if deployment is None:
                self.respond({"detail": "model not found"}, 404)
                return
            deployment.reasoning_effort = body["litellm_params"]["reasoning_effort"]
            state.patches.append({"path": self.path, "body": body})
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


def cli(gateway, arguments):
    _, base_url = gateway
    environ = {
        "PROXY_BASE_URL": base_url,
        "LITELLM_API_KEY": "test-secret",
        "PATH": os.environ["PATH"],
        "LITELLM_SETTLE_SECONDS": "0",
    }
    result = subprocess.run([str(SCRIPT), *arguments], env=environ, capture_output=True, text=True, check=False)
    assert "test-secret" not in result.stdout
    assert "test-secret" not in result.stderr
    return result


def test_id_resolves_and_verifies_when_alias_rows_share_the_id(gateway):
    state, _ = gateway
    result = cli(gateway, ["dep-local-1", "max", "--apply"])
    assert result.returncode == 0, result.stderr
    assert "verified reasoning_effort='max'" in result.stdout
    assert state.deployments[0].reasoning_effort == "max"
    assert state.deployments[1].reasoning_effort is None
    assert state.patches == [
        {
            "path": "/model/dep-local-1/update",
            "body": {"litellm_params": {"reasoning_effort": "max"}},
        }
    ]


def test_model_name_shared_by_several_deployments_is_refused(gateway):
    state, _ = gateway
    result = cli(gateway, [DEEPSEEK, "max", "--apply"])
    assert result.returncode != 0
    assert "ambiguous" in result.stderr
    assert state.patches == []


def test_dry_run_reports_without_writing(gateway):
    state, _ = gateway
    result = cli(gateway, ["dep-local-1", "max"])
    assert result.returncode == 0, result.stderr
    assert "dry-run only" in result.stdout
    assert state.patches == []
