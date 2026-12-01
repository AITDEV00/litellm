"""The Switchyard dev config and hook are each duplicated; nothing may drift.

Switchyard's routing TOML exists once as a file and again inside the ConfigMap
the pod mounts. The deployment hook exists once as importable source and again
inside the shared hooks ConfigMap. In both cases the second copy is what runs, so
a review that reads the first copy can approve code that never ships.

These tests pin the generator's contract: the copies are byte-exact
regenerations of their sources, and ``--check`` reports staleness. The generator
itself is proven lossless against the committed HEAD bytes, so the tests assert
the round-trip rather than merely comparing two strings.

The shared hooks ConfigMap also carries three older hooks whose embedded copies
predate this generator and are not byte-equal to their sources. Those are
recorded as a known baseline below: the point of the baseline is that this work
cannot silently add drift, while not rewriting unrelated pre-existing hooks.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Final

import pytest
import yaml

_LAYER_ROOT: Final = Path(__file__).resolve().parents[2]
_SCRIPT: Final = _LAYER_ROOT / "scripts" / "sync_switchyard_dev_config.py"

spec: Final = importlib.util.spec_from_file_location("sync_switchyard_dev_config", _SCRIPT)
sync: Final = importlib.util.module_from_spec(spec)
sys.modules["sync_switchyard_dev_config"] = sync
spec.loader.exec_module(sync)

# Hooks whose embedded copy is NOT byte-equal to its source file, and which this
# change did not touch. Each is pre-existing debt: the embedded body still parses
# and is behaviourally compatible where checked, but a reader of the source file
# is not reading the deployed bytes. To remove an entry, regenerate that hook
# through the generator and delete its line here in the same commit.
_PRE_EXISTING_DRIFT: Final = frozenset(
    {
        "vllm_param_injector.py",
        "priority_bridge.py",
        "keda_metrics.py",
    }
)


def _configmap_data(path: Path) -> dict[str, str]:
    return yaml.safe_load(path.read_text())["data"]


class TestSwitchyardTomlIsGenerated:
    def test_embedded_toml_equals_the_canonical_file(self) -> None:
        """The ConfigMap body must be exactly the TOML file, or the pod runs other config."""
        canonical = sync.TOML_SOURCE.read_text()
        embedded = _configmap_data(sync.TOML_CONFIGMAP)[sync.TOML_KEY]

        assert embedded == canonical

    def test_check_mode_accepts_the_committed_tree(self) -> None:
        """`--check` is what CI and a pre-rollout gate run; it must pass as committed."""
        assert sync.main(["--check"]) == 0


class TestHookIsGenerated:
    def test_embedded_hook_equals_the_importable_source(self) -> None:
        """The gateway imports the ConfigMap copy, so byte equality is the real contract."""
        canonical = sync.HOOK_SOURCE.read_text()
        embedded = _configmap_data(sync.HOOKS_CONFIGMAP)[sync.HOOK_KEY]

        assert embedded == canonical

    def test_embedded_hook_is_valid_python(self) -> None:
        """A YAML re-indent that broke syntax would only surface as a gateway boot failure."""
        embedded = _configmap_data(sync.HOOKS_CONFIGMAP)[sync.HOOK_KEY]
        compile(embedded, "switchyard_forward_auth.py", "exec")


class TestGeneratorIsLossless:
    def test_reencoding_a_freshly_embedded_block_is_a_fixed_point(self) -> None:
        """The generator must be idempotent, or every run rewrites already-correct bytes."""
        text = sync.HOOKS_CONFIGMAP.read_text()
        header, body = sync.expected_hook_block()

        rewritten = sync.rewrite_block(text, sync.HOOK_KEY, body, header)

        assert rewritten == text

    def test_encode_preserves_every_line_verbatim(self) -> None:
        source = 'a = 1\n\n    indented = 2\n\n"""doc\nline"""\n'
        encoded = sync.encode_block_scalar(source)

        assert encoded == "    a = 1\n\n        indented = 2\n\n    \"\"\"doc\n    line\"\"\"\n"

    def test_encode_does_not_strip_meaningful_trailing_whitespace(self) -> None:
        """Trailing spaces would be silently dropped by a naive implementation."""
        source = "value = 1  \n"

        assert sync.encode_block_scalar(source) == "    value = 1  \n"

    def test_decode_round_trips_through_yaml(self) -> None:
        """Only YAML's own block-scalar semantics may collapse the indent."""
        source = "import os\n\n\nclass X:\n    pass\n"
        document = f"data:\n  mod.py: |\n{sync.encode_block_scalar(source)}"

        assert yaml.safe_load(document)["data"]["mod.py"] == source


class TestTrailingNewlineRoundTrip:
    """`|` clips trailing newlines, so the header has to track the source.

    A source ending in a blank line loses that blank line under plain `|`. The
    generator therefore switches to `|+` when the source ends with two newlines
    and keeps `|` otherwise. Getting this wrong is silent: the parsed file is
    merely one newline shorter, which no compiler or YAML parser complains about.
    """

    def test_single_trailing_newline_uses_the_clipping_header(self) -> None:
        assert sync._header("a = 1\n") == "|"

    def test_blank_line_at_end_switches_to_the_keep_header(self) -> None:
        assert sync._header("a = 1\n\n") == "|+"

    @pytest.mark.parametrize("trailing", ["\n", "\n\n"])
    def test_embedded_form_parses_back_to_the_byte_exact_source(
        self, trailing: str
    ) -> None:
        source = f"schema_version = 1{trailing}"
        document = (
            f"data:\n  c.toml: {sync._header(source)}\n{sync.encode_block_scalar(source)}"
        )

        assert yaml.safe_load(document)["data"]["c.toml"] == source

    def test_committed_toml_survives_a_yaml_parse_unchanged(self) -> None:
        """The file that actually ships, not a fixture: this is the regression."""
        source = sync.TOML_SOURCE.read_text()
        parsed = _configmap_data(sync.TOML_CONFIGMAP)[sync.TOML_KEY]

        assert parsed == source
        assert parsed.endswith(source[-2:])


class TestDriftBaseline:
    def test_no_new_hook_drift_beyond_the_recorded_baseline(self) -> None:
        """Staleness may shrink but must never grow; this is the ratchet."""
        embedded = _configmap_data(sync.HOOKS_CONFIGMAP)

        drifted = {
            name
            for name, body in embedded.items()
            if (sync._LAYER_ROOT / "hooks" / name).exists()
            and body != (sync._LAYER_ROOT / "hooks" / name).read_text()
        }

        assert drifted <= _PRE_EXISTING_DRIFT, (
            "a hook's embedded copy does not match its source and is not in the "
            f"recorded baseline: {sorted(drifted - _PRE_EXISTING_DRIFT)}"
        )

    @pytest.mark.parametrize("name", sorted(_PRE_EXISTING_DRIFT))
    def test_pre_existing_drift_is_still_parseable_python(self, name: str) -> None:
        """Recorded debt must at least be valid code, not a broken embed."""
        body = _configmap_data(sync.HOOKS_CONFIGMAP)[name]

        compile(body, name, "exec")
