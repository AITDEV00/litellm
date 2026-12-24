"""The render guard must fail closed when an overlay renders an excluded object."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml
from tests.deploy.helpers import render_overlay

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "strip_excluded_objects.py"
_INVENTORY: Final = _LAYER_ROOT / "scripts" / "release_apply_inventory.py"

spec: Final = importlib.util.spec_from_file_location("strip_excluded_objects", _SCRIPT)
seo = importlib.util.module_from_spec(spec)
sys.modules["strip_excluded_objects"] = seo
spec.loader.exec_module(seo)

inv_spec: Final = importlib.util.spec_from_file_location("release_apply_inventory", _INVENTORY)
inv = importlib.util.module_from_spec(inv_spec)
sys.modules["release_apply_inventory"] = inv
inv_spec.loader.exec_module(inv)


def _doc(kind: str, name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": "adeo-litellm"},
    }


def _render(docs: list[dict]) -> str:
    return "".join("---\n" + yaml.safe_dump(doc) for doc in docs)


def _run(tmp_path: Path, rendered: str) -> tuple[int, list[dict], str]:
    src: Final = tmp_path / "rendered.yaml"
    dst: Final = tmp_path / "scoped.yaml"
    src.write_text(rendered)
    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr), pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "argv", ["strip_excluded_objects.py", str(src), str(dst)])
        rc: Final = seo.main()
    out = list(yaml.safe_load_all(dst.read_text())) if dst.exists() else []
    return rc, [doc for doc in out if doc], stderr.getvalue()


class TestRenderGuard:
    def test_clean_render_passes_through(self, tmp_path: Path) -> None:
        rc, docs, log = _run(
            tmp_path,
            _render([_doc("ConfigMap", "litellm-config"), _doc("Deployment", "litellm-proxy")]),
        )
        assert rc == 0
        assert {f"{doc['kind']}/{doc['metadata']['name']}" for doc in docs} == {
            "ConfigMap/litellm-config",
            "Deployment/litellm-proxy",
        }
        assert "no apply-excluded objects" in log

    @pytest.mark.parametrize(
        ("kind", "name"),
        (
            ("Job", "litellm-rustfs-bootstrap"),
            ("Job", "litellm-rustfs-bootstrap-dev"),
            ("ConfigMap", "oicm-service-account-provisioner"),
        ),
    )
    def test_inventory_excluded_object_fails_closed(self, tmp_path: Path, kind: str, name: str) -> None:
        excluded: Final = {(obj.kind, obj.name) for obj in inv.inventory() if obj.lifecycle == inv.EXCLUDED}
        assert (kind, name) in excluded, f"{kind}/{name} is no longer an inventory exclusion"
        rc, docs, log = _run(tmp_path, _render([_doc("ConfigMap", "litellm-config"), _doc(kind, name)]))
        assert rc == 1
        assert not docs, "the guard must not write an applyable output on failure"
        assert f"{kind}/{name}" in log

    @pytest.mark.parametrize("env", ("prod", "dev"))
    def test_main_overlay_renders_contain_no_excluded_objects(self, env: str) -> None:
        excluded: Final = {(obj.kind, obj.name) for obj in inv.inventory() if obj.lifecycle == inv.EXCLUDED}
        rendered: Final = {(str(doc["kind"]), str(doc["metadata"]["name"])) for doc in render_overlay(env)}
        assert not rendered & excluded, f"{env} overlay renders apply-excluded objects: {sorted(rendered & excluded)}"
