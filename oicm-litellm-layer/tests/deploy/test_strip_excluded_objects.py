"""The scoped-apply filter must strip exactly the excluded bootstrap Jobs."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "strip_excluded_objects.py"

spec: Final = importlib.util.spec_from_file_location("strip_excluded_objects", _SCRIPT)
seo = importlib.util.module_from_spec(spec)
sys.modules["strip_excluded_objects"] = seo
spec.loader.exec_module(seo)


def _doc(kind: str, name: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": kind,
        "metadata": {"name": name, "namespace": "adeo-litellm"},
    }


def _render(docs: list[dict]) -> str:
    parts = ["---\n" + yaml.safe_dump(d) for d in docs]
    return "".join(parts)


def _run(tmp_path: Path, rendered: str) -> tuple[list[dict], str]:
    src: Final = tmp_path / "rendered.yaml"
    dst: Final = tmp_path / "scoped.yaml"
    src.write_text(rendered)
    import contextlib
    import io

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr), pytest.MonkeyPatch.context() as mp:
        mp.setattr(sys, "argv", ["strip_excluded_objects.py", str(src), str(dst)])
        rc: Final = seo.main()
    assert rc == 0
    out = list(yaml.safe_load_all(dst.read_text()))
    return [d for d in out if d], stderr.getvalue()


class TestStripExcludedObjects:
    def test_bootstrap_jobs_are_stripped(self, tmp_path: Path) -> None:
        docs, log = _run(
            tmp_path,
            _render(
                [
                    _doc("ConfigMap", "litellm-config"),
                    _doc("Job", "litellm-rustfs-bootstrap"),
                    _doc("Job", "litellm-rustfs-bootstrap-dev"),
                    _doc("Deployment", "litellm-proxy"),
                ]
            ),
        )
        names = {f"{d['kind']}/{d['metadata']['name']}" for d in docs}
        assert "Job/litellm-rustfs-bootstrap" not in names
        assert "Job/litellm-rustfs-bootstrap-dev" not in names
        assert "ConfigMap/litellm-config" in names
        assert "Deployment/litellm-proxy" in names
        assert "litellm-rustfs-bootstrap" in log

    def test_a_renamed_bootstrap_job_is_not_stripped(self, tmp_path: Path) -> None:
        """Matching is by kind+name: a renamed Job survives and therefore shows
        up in the apply diff loudly, rather than being silently dropped."""
        docs, _ = _run(tmp_path, _render([_doc("Job", "some-new-bootstrap-job")]))
        assert len(docs) == 1
        assert docs[0]["metadata"]["name"] == "some-new-bootstrap-job"

    def test_the_strip_list_matches_the_inventory_exclusion(self) -> None:
        """Keep this filter and the apply inventory in sync: every Job the
        inventory excludes must be stripped here, or a scoped apply recreates it."""
        inv_spec = importlib.util.spec_from_file_location(
            "release_apply_inventory",
            _LAYER_ROOT / "scripts" / "release_apply_inventory.py",
        )
        inv = importlib.util.module_from_spec(inv_spec)
        sys.modules["release_apply_inventory"] = inv
        inv_spec.loader.exec_module(inv)
        excluded_jobs = {
            (obj.kind, obj.name)
            for obj in inv.inventory()
            if obj.kind == "Job" and obj.lifecycle == inv.EXCLUDED and "bootstrap" in obj.name
        }
        assert excluded_jobs, "the inventory stopped declaring excluded bootstrap Jobs"
        assert excluded_jobs <= seo.STRIPPED, (
            f"inventory-excluded Jobs missing from the strip filter: {excluded_jobs - seo.STRIPPED}"
        )
