"""Dependency/import closure audit for the upstream merge gate.

Checks that every unguarded third-party import in the OICM feature code resolves
to a distribution the built gateway environment installs, and can import the
listed custom modules inside a built gateway image with its frozen environment.
A scoped deptry pass checks the same feature sources against the exported
runtime closure as an independent second opinion. The orjson -> meteorjson
regression was invisible to the tree audit because the host venv still carried
the removed package; this closes that gap.
"""

from __future__ import annotations

import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Final

import yaml

FEATURES_YAML: Final = Path("oicm-litellm-layer/contracts/features.yaml")
DOCKER_PARSE_RE: Final = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)")
DEPTTRY_VERSION: Final = "0.25.1"
DEPTTRY_KNOWN_FIRST_PARTY: Final = ("litellm", "enterprise", "litellm_proxy_extras", "litellm_hooks")
DEPTTRY_PACKAGE_MODULE_MAP: Final = (
    "pyyaml=yaml,python-dotenv=dotenv,pyjwt=jwt,pillow=PIL,"
    "beautifulsoup4=bs4,scikit-learn=sklearn,pyroscope-io=pyroscope"
)
# Upstream features co-locate code in files with guarded optional integrations
# (enterprise, observability, cloud namespaces). The AST audit skips guarded
# imports; deptry does not, so these module names are expected here.
DEPTTRY_GUARDED_OPTIONAL_MODULES: Final = (
    "litellm",
    "enterprise",
    "litellm_enterprise",
    "opentelemetry",
    "azure",
    "proto",
    "numpydoc",
    "yaml",
    "kubernetes",
)

RUNTIME_UV_ARGS: Final[tuple[str, ...]] = (
    "export",
    "--frozen",
    "--no-dev",
    "--no-hashes",
    "--no-emit-project",
    "--no-emit-workspace",
    "--extra",
    "proxy",
    "--extra",
    "proxy-runtime",
    "--group",
    "admin-mcp",
    "--extra",
    "extra_proxy",
    "--extra",
    "semantic-router",
    "--extra",
    "saml",
    "--extra",
    "bedrock-realtime",
)

# The discovery controller is a separate image (controller/Dockerfile), so its
# runtime dependencies are not part of the gateway uv export.
CONTROLLER_DISTRIBUTIONS: Final[frozenset[str]] = frozenset(
    {"kubernetes", "httpx", "aiohttp", "pydantic", "pyyaml"}
)

IMPORT_ALIASES: Final[Mapping[str, frozenset[str]]] = {
    "yaml": frozenset({"pyyaml"}),
    "dotenv": frozenset({"python_dotenv"}),
    "jwt": frozenset({"pyjwt"}),
    "pil": frozenset({"pillow"}),
    "bs4": frozenset({"beautifulsoup4"}),
    "sklearn": frozenset({"scikit_learn"}),
}


class _TopLevelImportCollector(ast.NodeVisitor):
    """Collect unguarded, module-level absolute imports.

    TYPE_CHECKING and try/except imports are skipped: they are optional by
    construction and produce false positives on purpose-built installs.
    """

    def __init__(self) -> None:
        self.imports: set[tuple[str, str]] = set()

    def visit_Module(self, node: ast.Module) -> None:  # noqa: N802  # AST visitor name
        self._visit_block(node.body, guarded=False)

    def _visit_block(self, body: Sequence[ast.stmt], guarded: bool) -> None:
        for statement in body:
            self._visit_statement(statement, guarded=guarded)

    def _visit_statement(self, node: ast.stmt, guarded: bool) -> None:
        if isinstance(node, ast.If):
            type_checking = "TYPE_CHECKING" in ast.unparse(node.test)
            self._visit_block(node.body, guarded=guarded or type_checking)
            self._visit_block(node.orelse, guarded=guarded)
            return
        if isinstance(node, ast.Try):
            self._visit_block(node.body, guarded=True)
            for handler in node.handlers:
                self._visit_block(handler.body, guarded=True)
            self._visit_block(node.orelse, guarded=guarded)
            self._visit_block(node.finalbody, guarded=guarded)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            return
        if isinstance(node, ast.Import):
            if guarded:
                return
            for alias in node.names:
                module = alias.name.split(".", 1)[0]
                if module:
                    self.imports.add((module, "import"))
            return
        if isinstance(node, ast.ImportFrom):
            if guarded or node.level != 0 or not node.module:
                return
            module = node.module.split(".", 1)[0]
            if module:
                self.imports.add((module, "from"))


def _feature_sources(repo: Path) -> list[Path]:
    contracts = yaml.safe_load((repo / FEATURES_YAML).read_text(encoding="utf-8"))
    paths: set[Path] = set()
    for feature in contracts.get("features", []):
        for raw in feature.get("code_paths", []):
            candidate = repo / raw
            if candidate.is_dir():
                paths.update(p for p in candidate.rglob("*.py") if "__pycache__" not in p.parts)
            elif candidate.suffix == ".py":
                paths.add(candidate)
    return sorted(paths)


def _runtime_distributions(repo: Path) -> frozenset[str]:
    result = subprocess.run(
        ["uv", *RUNTIME_UV_ARGS],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"uv export failed: {result.stderr.strip() or result.stdout.strip()}")
    distributions: set[str] = set(CONTROLLER_DISTRIBUTIONS)
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")):
            continue
        match = DOCKER_PARSE_RE.match(stripped)
        if match:
            distributions.add(match.group(1).lower().replace("-", "_").replace(".", "_"))
    return frozenset(distributions)


def _runtime_requirements(repo: Path) -> tuple[str, ...]:
    result = subprocess.run(
        ["uv", *RUNTIME_UV_ARGS],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"uv export failed: {result.stderr.strip() or result.stdout.strip()}")
    names: set[str] = set(CONTROLLER_DISTRIBUTIONS)
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "-")):
            continue
        match = DOCKER_PARSE_RE.match(stripped)
        if match:
            names.add(match.group(1))
    return tuple(sorted(names, key=str.lower))


def _run_deptry(repo: Path) -> list[str]:
    requirements = _runtime_requirements(repo)
    dependencies = "".join(f'    "{name}",\n' for name in requirements)
    per_rule_ignores = ",".join(f"DEP001={module}" for module in DEPTTRY_GUARDED_OPTIONAL_MODULES)
    with tempfile.TemporaryDirectory(prefix="oicm-deptry-") as temporary:
        stage = Path(temporary)
        for source in _feature_sources(repo):
            destination = stage / source.relative_to(repo)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
        (stage / "pyproject.toml").write_text(
            '[project]\nname = "oicm-feature-audit"\nversion = "0.0.0"\ndependencies = [\n'
            + dependencies
            + "]\n",
            encoding="utf-8",
        )
        result = subprocess.run(
            [
                "uv",
                "tool",
                "run",
                "--from",
                f"deptry=={DEPTTRY_VERSION}",
                "deptry",
                ".",
                "-nb",
                "--no-ansi",
                "--ignore",
                "DEP002,DEP003,DEP004",
                "--known-first-party",
                ",".join(DEPTTRY_KNOWN_FIRST_PARTY),
                "--package-module-name-map",
                DEPTTRY_PACKAGE_MODULE_MAP,
                "--per-rule-ignores",
                per_rule_ignores,
            ],
            cwd=stage,
            check=False,
            capture_output=True,
            text=True,
            timeout=240,
        )
    if result.returncode == 0:
        return []
    detail = (result.stdout + result.stderr).strip()[-4000:]
    return [f"deptry reported dependency issues: {detail}"]


def _allowed(module: str, distributions: frozenset[str]) -> bool:
    normalized = module.lower().replace("-", "_")
    candidates = IMPORT_ALIASES.get(normalized, frozenset({normalized}))
    return normalized in distributions or bool(candidates & distributions)


def _audit_static(repo: Path) -> list[str]:
    distributions = _runtime_distributions(repo)
    stdlib = set(sys.stdlib_module_names)
    local = {"litellm", "enterprise", "litellm_proxy_extras", "litellm_hooks"}
    violations: list[str] = []
    for source in _feature_sources(repo):
        relative = str(source.relative_to(repo))
        try:
            tree = ast.parse(source.read_text(encoding="utf-8"))
        except SyntaxError as exc:
            violations.append(f"{relative}: syntax error: {exc}")
            continue
        collector = _TopLevelImportCollector()
        collector.visit(tree)
        for module, kind in sorted(collector.imports):
            if module in stdlib or module in local or _allowed(module, distributions):
                continue
            violations.append(f"{relative}: unguarded {kind} {module!r} is not in the gateway runtime dependency closure")
    return violations


def _image_imports(repo: Path) -> list[str]:
    contracts = yaml.safe_load((repo / FEATURES_YAML).read_text(encoding="utf-8"))
    modules: set[str] = set()
    for feature in contracts.get("features", []):
        modules.update(feature.get("image_imports", []))
    return sorted(modules)


def _check_image_imports(repo: Path, image: str) -> list[str]:
    modules = _image_imports(repo)
    hooks_dir = repo / "oicm-litellm-layer" / "hooks"
    script = (
        "import importlib, json, os, sys\n"
        "sys.path.insert(0, '/app/litellm_hooks')\n"
        "modules = json.loads(os.environ['OICM_IMAGE_IMPORTS'])\n"
        "failed = []\n"
        "for module in modules:\n"
        "    try:\n"
        "        importlib.import_module(module)\n"
        "    except Exception as exc:\n"
        "        failed.append(f'{module}: {type(exc).__name__}: {exc}')\n"
        "print(json.dumps(failed))\n"
        "raise SystemExit(1 if failed else 0)\n"
    )
    result = subprocess.run(
        [
            "podman",
            "run",
            "--rm",
            "--entrypoint",
            "/app/.venv/bin/python",
            "-v",
            f"{hooks_dir}:/app/litellm_hooks:ro,Z",
            "-e",
            f"OICM_IMAGE_IMPORTS={json.dumps(modules)}",
            image,
            "-c",
            script,
        ],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode == 0:
        return []
    detail = result.stdout.strip() or result.stderr.strip()
    try:
        failed = json.loads(detail)
        if isinstance(failed, list) and failed:
            return [f"built image {image}: {item}" for item in failed]
    except ValueError:
        pass
    return [f"built image import check failed for {image}: {detail[:1000]}"]


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    repo = Path.cwd()
    image: str | None = None
    image_only = False
    skip_deptry = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--repo":
            index += 1
            repo = Path(arguments[index])
        elif argument == "--image":
            index += 1
            image = arguments[index]
        elif argument == "--image-only":
            image_only = True
        elif argument == "--skip-deptry":
            skip_deptry = True
        else:
            print(f"unknown argument: {argument}", file=sys.stderr)
            return 2
        index += 1

    violations: list[str] = []
    if not image_only:
        violations.extend(_audit_static(repo))
        if not skip_deptry:
            violations.extend(_run_deptry(repo))
    if image is not None:
        violations.extend(_check_image_imports(repo, image))
    if violations:
        print("dependency audit FAILED")
        for violation in violations:
            print(f"- {violation}")
        return 1
    print("dependency audit passed")
    if image is not None:
        print(f"built-image imports passed for {image}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
