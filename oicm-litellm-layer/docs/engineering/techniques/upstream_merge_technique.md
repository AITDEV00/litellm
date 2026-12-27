# Upstream Merge Technique — Reliable & Repeatable (v1.97.0 +)

> **The dev LiteLLM gateway has no ingress. `kubectl port-forward` is how you test it.**
>
> `litellm-proxy-dev` is not exposed outside the cluster. The public host `litellm.ecouncil.ae`
> fronts prod (`litellm-proxy`) and the dev broker's gRPC tunnel path, not the dev gateway, so a
> dev gateway REST call over the public host lands on prod. That is why every dev proof runs
> through a forward: `kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000`,
> re-run it after a dev rollout, and test against that forward, not the public host.

> **Note on versions**: this doc was written during the v1.97.0 merge, so the
> worked examples reference v1.97.0 hashes and files. The sequence itself is
> version-independent: substitute the tag you are merging. Per-merge lessons
> live in their own sections at the bottom (v1.99.1 → v1.102.0 is there too).
>
> **Read the v1.108.5 case study before your next merge.** That merge resolved
> conflicts by bulk side-taking instead of line-level merging and reverted 18
> non-conflicted files to upstream content, silently dropping every OOM-bounding
> fix the branch carried. The `merge_content_audit.py` gate now exists to make
> that loss class fail loudly; it must run before any merge is pushed.

> **Problem**: The OICM fork carries custom work on a long-lived branch
> (`jya0-v<X>.0`). The custom work is deliberately **refactored into co-located
> vertical slices** so upstream merges touch as few custom lines as possible. But
> every upstream release still produces a large set of conflicts, and a botched
> resolution silently drops a custom feature (a dropped argument, a deleted
> slice, a lost re-export) that only surfaces later in tests or at runtime.

> **Solution (current pipeline):** A deterministic three-layer workflow. The
> merge-content gate is `scripts/merge_content_audit.py`, which compares the
> custom branch and the merge result beyond same-path blobs, follows renames,
> compares patch IDs, checks custom lines, added symbols, deletions, and
> dependency lockfiles, and emits JSON for CI. The static gate is
> `scripts/merge_dependency_audit.py` plus the declarative registry in
> `oicm-litellm-layer/contracts/`: it checks the runtime dependency closure,
> unguarded imports, a scoped deptry pass, built-image frozen-environment
> imports, drop-detection tests, controller classification, and every model and
> feature contract. The live gate is `scripts/merge_dev_verify.py` (also
> `make -C oicm-litellm-layer merge-verify-dev`): it builds/rolls the dev
> gateway, rebuilds the MCP broker when its gateway base image changes, runs the
> complete matrix and feature/compute contracts through port-forwards with a
> temporary scoped key, checks the broker and controller, verifies prod images
> stayed unchanged, and writes `.git/upstream-merge-verification.json`.
>
> The single orchestrator, `scripts/upstream_merge.py`, preflights the branch,
> weave driver, rerere, and zdiff3, invokes `git merge` without a pipe, leaves
> conflicts in progress, runs `weave check`, the static gate, and `--verify-cmd`,
> applies a reviewed resolution record, creates and verifies the two-parent merge
> commit with the custom tip first, then runs or reads the dev verification report
> and refuses to complete without a matching `passed` report. Emergency bypass
> requires a non-empty reason and is recorded in
> `.git/upstream-merge-dev-gate-bypass.json`. `scripts/install_weave.sh` installs
> weave v0.7.1 with checksum verification; `scripts/install_merge_tools.sh`
> installs the pinned complements.
>
> **Static gates prove the tree; the live dev gate proves the deployed artifact.**
> Steps 0-6 and the static gate prove the tree; only the built image and dev
> deployment prove the gateway. A merge is not done until every model/API
> contract and custom feature contract passes against dev and the report for the
> merge commit says `passed`.

---

## Merge direction (read this first)

The upstream merge runs **in the opposite direction** from a classic
"branch-off-tag" flow:

```
                       ef84494d (upstream tag v1.97.0)
                             \
              2690149502  ──── \  merge commit 6530e04544 ──▶ HEAD
              (ours: jya0-v1.97.0,  │
               custom branch)      /
                             ←  merge v1.97.0 INTO the custom branch
```

- The custom branch is **kept and rebased forward** by merging the new tag into it.
- The merge commit's **first parent is ours** (`2690149502`), the **second parent
  is the upstream tag** (`ef84494d`). Order matters: `--ours`/`--theirs` in
  conflict resolution are resolved relative to these parents.
- Do **not** delete the branch and recreate it from the tag. That loses the
  merge-parent history that lets CI and future merges see exactly what was custom.

**Correct — exactly this:**

```bash
git checkout jya0-v1.102.0        # the CUSTOM branch, checked out
git merge v1.102.0                # merge the upstream TAG into it
```

**Wrong — either of these produced the v1.102.0 clobber:**

```bash
git checkout -b tmp v1.102.0      # starting FROM the upstream tag ...
git merge jya0-v1.102.0           # ... then merging the custom branch in
```

...or deleting/recreating `jya0-v1.102.0` from the tag. Both put the upstream
commit in the first-parent slot: `--ours`/`--theirs` then mean the opposite of
what the resolver assumes, so every conflict resolved on autopilot takes the
wrong side (that is how the v1.102.0 merge clobbered hamsa's `api_surface` and
the UI Model Performance mounts; see the case study for why the OCR gate and
the 13 test files were lost regardless of direction).

Verify the direction at two moments — the commands differ because mid-merge
`HEAD` is still the pre-merge tip (a merge commit's parents do not exist until
you commit):

```bash
# While the merge is in progress (conflicts unresolved or resolved, NOT yet committed):
git rev-parse HEAD         # must equal the pre-merge custom tip ($OLD_CUSTOM_HEAD)
git rev-parse MERGE_HEAD   # must be the upstream tag

# After the merge commit exists:
git show --no-patch --format="%P" HEAD   # <ours> <upstream-tag>
git rev-parse HEAD^1                     # must print $OLD_CUSTOM_HEAD
```

First parent must be the **custom** tip and second the **upstream** tag. Use
`HEAD^1` for the post-commit check: `git merge-base HEAD <old-head>` always
prints `<old-head>` even when the direction is flipped, because both parents
are ancestors of the merge, so it proves nothing. If the first parent resolves
to an upstream/BerriAI commit, the direction flipped: stop and redo the merge
from the custom branch before resolving anything.

---

## Deterministic pipeline (current)

### Components

| Component | Path | Purpose |
|---|---|---|
| Merge driver | `scripts/install_weave.sh` | Downloads weave v0.7.1 from the pinned release URL, verifies the published SHA-256 for the platform archive, and installs `weave` plus `weave-driver` into `~/.local/bin` unless `WEAVE_INSTALL_DIR` overrides it. |
| Merge attributes | `.gitattributes` plus local git config | `weave setup` writes `merge=weave` for supported source and config types. `merge.weave.driver` invokes `weave-driver %O %A %B %L %P`. Missing or stale drivers are refused in preflight because Git falls back to line merge without warning. |
| Conflict helper config | `git config rerere.enabled true`, `merge.conflictstyle zdiff3` | `rerere` replays a reviewed conflict resolution on the next identical conflict; `zdiff3` shows the base revision inside the hunk so the resolution is reviewable. Both are required by preflight. |
| Merge gate | `scripts/merge_content_audit.py` | Rename-aware and symbol-aware audit with Class A hard failure, Class B review list, partial loss, deletions, dependency lockfile loss, patch ID comparison, JSON output (`--json`), strict mode (`--strict`), and merge-commit mode (`--commit`). |
| Contract registry | `oicm-litellm-layer/contracts/features.yaml`, `models.yaml`, `catalog_exceptions.yaml` | Source of truth for every custom feature, every gateway model/API surface and direct-service compute contract, and reviewed temporary catalog exceptions. Static validation fails if a feature, guide, model, or exception is missing or malformed. |
| Dependency/import audit | `scripts/merge_dependency_audit.py` | Exports the gateway runtime dependency closure with `uv export --frozen`, AST-checks unguarded feature imports, runs a scoped deptry 0.25.1 pass, and checks every feature `image_imports` entry inside the built gateway image with its frozen interpreter. |
| Merge orchestrator | `scripts/upstream_merge.py` | Preflight, unpiped `git merge`, direction check, `weave check`, content audit, static gate, resolution record, commit message, parent verification, and mandatory dev gate. |
| Dev verifier | `scripts/merge_dev_verify.py` | Post-commit dev build/roll, built-image import check, conditional broker/sidecar/controller rebuild, gateway/compute/broker port-forwards, temporary scoped key lifecycle, full model/feature/compute smoke matrix, prod-image immutability check, and `.git/upstream-merge-verification.json` report. |
| Merge tools | `scripts/install_merge_tools.sh` | Pinned weave complements: oasdiff 1.46.0 and Mergiraf 0.20.0 binaries with pinned SHA-256 checksums, plus exact-version deptry 0.25.1 and Schemathesis 4.36.4 through uv. |
| CI gate | `.github/workflows/upstream-merge-audit.yml` | On pushes to `jya0-v**`, finds every new two-parent merge commit and runs content audit, dependency audit, Python/UI drop detection, contract registry validation, and controller model tests. Class A findings fail the job. |

### Quick start

```bash
scripts/install_weave.sh
export PATH="$HOME/.local/bin:$PATH"
weave setup

.venv/bin/python scripts/upstream_merge.py \
  --custom-branch jya0-v1.108.21 \
  --upstream-tag v1.108.28

# resolve the conflicts it leaves, using weave explain and weave check,
# then stage the resolved files and finish:
.venv/bin/python scripts/upstream_merge.py \
  --custom-branch jya0-v1.108.21 \
  --upstream-tag v1.108.28 \
  --continue \
  --record /tmp/merge-resolution.json \
  --verify-cmd 'make smoke-fast'
```

`--record` is a JSON array of accepted findings:

```json
[
  {
    "kind": "class_b",
    "path": "tests/test_example.py",
    "reason": "upstream renamed this test and its replacement covers the same contract"
  }
]
```

The allowed kinds are `class_a`, `class_b`, `partial_loss`, `deletion`, and
`symbol_loss`. Every entry needs a non-empty reason. The orchestrator writes the
accepted findings into the merge commit body before it commits.

### What the orchestrator enforces

- Preflight refuses a dirty tree, the wrong checked-out branch, a missing
  `weave` or `weave-driver` binary, a weave version other than `weave 0.7.1`,
  a missing `merge.weave.driver` config, a tracked `.py` file not assigned
  `merge=weave`, and rerere or conflict style not set as required.
- It records the custom tip, upstream tag, and merge base in
  `.git/upstream-merge-state.json`, then invokes
  `git merge --no-commit --no-ff <upstream-tag>` without a pipe.
- While the merge is in progress it asserts `HEAD` is the recorded custom tip and
  `MERGE_HEAD` is the recorded upstream tag. Unresolved paths leave the merge in
  progress and return exit code 2.
- `--continue` refuses while unmerged paths remain, then runs `weave check`,
  stages the tree, runs the static gate (dependency/import audit, Python/UI drop
  detection, contract registry validation, controller model classification),
  runs `--verify-cmd` when given, and audits the staged tree as a tree object
  with `merge_content_audit.py`.
- The audit must leave no finding outside the resolution record, or the merge is
  refused before commit.
- The merge commit gets the custom tip as first parent and upstream as second
  parent; the orchestrator verifies both parents after committing. It then
  requires a `passed` dev verification report for that commit; when the report is
  missing or stale it runs `scripts/merge_dev_verify.py` itself. A failed or
  missing report blocks completion and leaves the state file in place so the run
  can be retried with `--continue` after the fix. Only a matching passing report
  (or explicit reason-bearing `--skip-dev-gate --skip-dev-gate-reason`) clears the
  state file and returns success.

### Audit report classes

| Kind | Meaning | Gate behavior |
|---|---|---|
| `class_a` | A file upstream never changed since the base was resolved to upstream's blob. | Hard failure in every mode. |
| `class_b` | Both sides changed a file, or upstream renamed it, and the merge result took upstream's blob wholesale. | Needs a resolution record entry with a reason. |
| `partial_loss` | The result differs from both sides but has lost custom added lines. | Needs a resolution record entry with a reason. |
| `deletion` | A file changed on the custom side is absent from the result. | Needs a resolution record entry with a reason. |
| `symbol_loss` | A function, class, type, or constant added on the custom side is absent from the result. | Needs a resolution record entry with a reason. |

The audit follows renames through `git diff -M`, compares stable patch IDs
between the pre-merge and post-merge diffs, checks significant added lines and
symbol declarations, and treats `uv.lock`, `pyproject.toml`, `Cargo.toml`, and
`Cargo.lock` as ordinary in-scope files. It skips generated
`litellm/proxy/_experimental/out/` paths.

### Branch hygiene

- Keep one live custom branch per fork line. Delete merge and handoff branches as
  soon as their work is recovered, rather than leaving two custom tips that can be
  merged from the wrong base.
- Fetch all refs and prune before starting:
  `git fetch --all --tags --prune`. Give the live custom branch an upstream with
  `git branch --set-upstream-to origin/<branch>` when it lacks one.
- Verify before deleting an obsolete branch that no non-merge fork work exists only
  on it:
  `git log --no-merges <live>..<obsolete>` and
  `git log --no-merges <obsolete>..<live>`, plus
  `git diff <live>..<obsolete>` for the merge-only delta.
- Delete both local and remote refs, prune, and remove any stale worktree. Never
  delete a branch that still has uncommitted work or unique custom commits.

---

## Why the Merge Keeps Going Wrong

| Root Cause | Example | Step That Catches It |
|---|---|---|
| Piped `git merge` aborts via SIGPIPE | `git merge \| head` kills git mid-merge (exit 141; git rolls the whole merge back cleanly, but any resolution done before the abort is lost) | Step 2: never pipe a merge |
| `out/` re-imports every merge | Upstream keeps shipping new `litellm/proxy/_experimental/out/` files; a merge adds the ones that are new since last time even when the branch untracked them (173 were tracked again at `jya0-v1.102.0` HEAD after the v1.102.0 merge) | Step 3: bulk `git rm` + re-commit the untrack |
| `git checkout --ours` on a modify/delete conflict | Out/ paths have no "ours" stage, so it errors with "does not have our version"; `git rm` is the resolution | Step 3: resolve by conflict class |
| Took the wrong side of a shared-file conflict | Dropped `Final:` annotation, dropped a custom handler block | Step 4: py_compile + re-diff |
| Multi-line edit lost leading indentation | `Final:` annotation re-edit dropped 8/12 spaces | Step 4: py_compile every resolved file |
| Slice wiring silently dropped by the merge | Mount line / re-export / callback registration deleted | Step 4: `test_oicm_drop_detection.py` |
| **Dashboard slice deleted by an upstream UI refactor** | v1.108.5 removed the whole Model Performance component dir, its hook, the `LineChart` hover/click options and the `networking.tsx` re-export, and the Usage tab trigger with them; every Python test still passed | Step 4: `npm run test:drop-detection` |
| Upstream deletes a file the branch still carries | Upstream's `test: drop static cost-map value assertions` removed 13 test/source paths; any merge (even correctly directioned) deletes them without a conflict | Step 5: deletion audit |
| Custom-only file deleted outright | Merge removed a file that existed only on the custom side, or one carrying custom edits | Step 5: drop audit |
| Non-linear upstream history makes Git pick the wrong merge base | A fork that merged a staging snapshot with rebased release commits need not share an ancestor with the named tag. Taking the complete custom side drops newer upstream helper functions, while taking the upstream side silences newer custom slices | Find the last merge's first parent and divide custom work by that integration snapshot, then inspect late-start wiring and old co-located slices |
| **A documented behavior changed but the suite still asserts the old contract** | Upstream renames a response field, changes an error status, or moves a route; the tree imports fine and every unit test passes | Step 7: update `tests/smoke/` alongside the merge, then run it against dev |
| **The merge compiles but the container is broken** | `uv.lock` reverted, a dependency dropped, a startup import missing; `import litellm` passes but the gateway will not boot | Step 7: deploy to dev and `make smoke` |
| **A merge regression that no unit test covers** | Dropped mount, lost re-export, changed route path; only visible over HTTP against a real gateway | Step 7: `make smoke-fast` |
| **Wholesale side-taking during conflict resolution** | The v1.108.5 merge took the upstream blob wholesale for 302 conflicted files and explicitly checked out 18 more that never conflicted, dropping behavioral fixes (scan caps, client disconnects, `dispose()`-style guards) that lived in upstream-owned files — and their per-file regression tests died in the same resolution, so every gate stayed green | Step 4.5: `scripts/merge_content_audit.py`; Step 3 ban on bulk side-taking |
| Hosting environment lacks native artifacts | A virtualenv with a stale `_native` extension can fail on imports or tests absent from the Python merge. Full `uv sync --frozen` and the source image's Rust toolchain are the relevant checks, not a system `python` import | Run the complete image build before deploy and do not patch source to accommodate an incomplete host venv |
| Lint budget left stale after merge | Merge adds errors but budgets weren't ratcheted; no automation ratchets this branch | Step 6: `make lint-budget-update` |
| **`uv.lock` reverted as a "local artifact"** | `uv.lock` carries **OICM-only deps** (`openrouter`, and its transitive `jsonpath-python`); reverting it silently drops them → Docker `uv sync --frozen` can't install → `ModuleNotFoundError: openrouter` at runtime | Step 4 / deploy smoke test |

---

## The Sequence

Set these once before starting; every later step references them:

```bash
NEW_TAG=v1.103.0                                          # upstream tag being merged in
CUSTOM_BRANCH=jya0-v1.102.0                               # the custom branch merging INTO
git fetch upstream --tags
OLD_CUSTOM_HEAD=$(git rev-parse $CUSTOM_BRANCH)           # pre-merge custom tip
UPSTREAM_BASE=$(git merge-base $CUSTOM_BRANCH $NEW_TAG)   # common ancestor
```

`OLD_CUSTOM_HEAD` and `UPSTREAM_BASE` are inputs to the Step 5 drop audit and
cannot be reconstructed reliably after the merge. Record them (or keep the
terminal open) before going further.

### Step 0 — Make generated `out/` trivially resolvable (commit once; re-apply after every merge)

Upstream tracks `litellm/proxy/_experimental/out/`; the custom branch
gitignores it. Without an explicit deletion on our side, every merge floods
400+ conflicts that are *content* conflicts — all three stages present, the
worktree littered with `<<<<<<<` markers — and each one looks like it needs a
manual resolution. After a deliberate untrack commit, our side has an explicit
deletion, so the same paths come back each merge as *modify/delete* conflicts
(only stages 1 and 3, no "ours" content) that one bulk `git rm` clears:

```bash
git rm -r --cached litellm/proxy/_experimental/out
git commit -m "chore: untrack generated litellm/proxy/_experimental/out build artifacts"
```

What this commit does **not** do (both were believed at some point, both are
wrong):

- It does **not** remove the out/ conflicts from later merges. The v1.97.0
  merge still hit 489 out/ paths (518 conflicted paths total) and the v1.99.1
  merge still hit 442 — all as modify/delete, all cleared by `git rm` (Step 3).
- It does **not** make out/ paths "resolve as take-ours automatically". They
  conflict every single merge and `git checkout --ours` **fails** on them with
  `error: path ... does not have our version`, because a modify/delete
  conflict has no stage-2 entry. `git rm` is the resolution.

> **Re-import trap:** the merge silently *re-adds* every out/ path that is new
> since the previous merge (upstream keeps shipping fresh build artifacts).
> After the v1.102.0 merge, 173 out/ files were tracked again on a branch that
> had an untrack commit. Re-run the `git rm -r --cached` after resolving and
> fold it into the merge commit, or out/ creeps back one merge at a time.

> Rule of thumb: if a conflict is a **regenerable artifact** (build output,
> generated code), resolve for deletion (`git rm`) and move on. If it is **real
> source**, it needs a real resolution.
>
> **⚠️ Lockfile exception — `uv.lock` is NOT safe to revert.** Unlike `out/`, the
> OICM branch's `uv.lock` deliberately **adds** dependencies that upstream does
> not ship: `openrouter` (which pulls in `jsonpath-python` transitively) and a
> `pydantic` pin that tracks what the installed openrouter SDK requires. The
> merge can show `uv.lock` as a conflict or an "unintended local artifact".
> **Do NOT revert it.** Taking the upstream version (or deleting it) silently
> drops the OICM deps; the Docker `uv sync --frozen` build then fails or
> produces an image that crashes with `ModuleNotFoundError: No module named
> 'openrouter'`. Keep the OICM lockfile; if it must be regenerated, merge the
> OICM deps back in and confirm all three are present before committing:
> `openrouter` (currently 1.3.22; pyproject pins `>=1.2.0,<2.0`),
> `jsonpath-python` (1.1.6), `pydantic` (2.12.5). These move: check
> `uv.lock` + `pyproject.toml` at the branch tip for the current values
> instead of trusting the numbers printed here.

### Step 1 — Refresh `litellm_internal_staging` from upstream (only if the ref still exists)

```bash
git fetch upstream --tags
git checkout litellm_internal_staging
git merge --ff-only upstream/litellm_internal_staging
```

`upstream/litellm_internal_staging` existed when this sequence was written but
**BerriAI has since deleted it** (archived locally as tag
`archive/litellm_internal_staging`; `git fetch upstream litellm_internal_staging`
fails with `couldn't find remote ref`). If the remote-tracking ref is gone,
skip the ff-only refresh — the local/origin `litellm_internal_staging` branch
is still an ancestor of `upstream/main` and purely a convenience mirror, not an
input the merge depends on. Verify before relying on it:

```bash
git rev-parse -q --verify upstream/litellm_internal_staging \
  || echo "ref gone upstream; skip the staging refresh"
```

### Step 2 — Merge the target tag into the custom branch

```bash
git checkout $CUSTOM_BRANCH
git merge $NEW_TAG         # merge the TAG in; ours = $CUSTOM_BRANCH
```

While the merge is in progress (conflicts present), confirm the direction has
not flipped — `HEAD` must still be the custom tip and `MERGE_HEAD` the tag:

```bash
git rev-parse HEAD         # must equal $OLD_CUSTOM_HEAD
git rev-parse MERGE_HEAD   # must be the upstream tag
```

If either is wrong, `git merge --abort` and restart from `$CUSTOM_BRANCH`.
Resolving a flipped merge inverts `--ours`/`--theirs`, so conflicts resolved on
autopilot take the wrong side — that is what clobbered three custom features in
v1.102.0 (see the case study at the bottom).

> **Trap — never pipe a `git merge`.** `git merge $NEW_TAG | head` kills git with
> SIGPIPE (exit 141) and git rolls the whole merge back: `MERGE_HEAD` gone,
> index clean. That is safer than it sounds, but any resolution you already made
> in that invocation is lost and the merge must restart from zero. If you must
> view partial output, redirect to a file:
> `git merge $NEW_TAG > /tmp/merge.log 2>&1`.

> Expect hundreds of conflicts even with the Step 0 untrack commit. The out/
> paths still conflict (as modify/delete — our side deleted them, upstream
> regenerated them); one bulk `git rm` in Step 3 clears all of them. What is
> left is the real set: 29 unique paths in v1.97.0 and in v1.99.1, of which
> roughly 20 are hand-resolved source files and the rest are budgets,
> `.gitignore`, `pyproject.toml`, `uv.lock`, and UI lock/build artifacts.

### Step 3 — Resolve conflicts by class

Get the full list first:

```bash
git status --short
git ls-files -u | wc -l          # unmerged count — should reach 0
git diff --check                 # catch stray whitespace / conflict markers
```

Classify each conflict:

> **Ban on bulk side-taking (v1.108.5 lesson).** Resolving a directory's
> conflicts with `git checkout MERGE_HEAD -- litellm/proxy/` (or `--ours`
> en masse) is forbidden. Whole-file side-taking is a reconstruction that
> drops every custom line in the taken files, and in the v1.108.5 merge it
> also swept in 18 files that had no conflict at all (see the case study).
> The only sanctioned wholesale resolutions are the generated-`out/` class
> below and a *named supersede*, where the upstream change genuinely
> replaces our custom behavior and the merge record names the superseding
> symbol. Everything else is resolved per-file with the custom lines
> visibly carried.

- **Generated `out/` artifacts (modify/delete)** — our side deleted them, so
  there is no "ours" content and `git checkout --ours -- <path>` **errors**
  with `path ... does not have our version`. Resolve for deletion instead:
  ```bash
  git ls-files -u | awk '{print $4}' | grep '_experimental/out/' \
    | sort -u | xargs git rm -q --
  ```
  (489 paths in v1.97.0, 442 in v1.99.1. After resolving, note the merge has
  also *staged additions* of out/ paths that are new upstream — end Step 3 by
  re-running `git rm -r --cached litellm/proxy/_experimental/out` so they do
  not creep back into the tree; see the re-import trap in Step 0.)
- **Lint budget files** (`basedpyright-code-budget.json`,
  `ruff-strict-budget.json`, `type-discipline-budget.json`,
  `test-quality-budget.json`) — take ours, then ratchet in Step 6. Taking ours
  keeps the ceilings the branch already earned; the ratchet is a separate,
  deliberate commit.
- **Real source files** — merge line by line, **always keeping the OICM custom
  logic** and carrying the upstream structural/typing changes across. The full
  list of custom-kept resolutions in v1.97.0 (paths as they were at that
  merge; several have since moved upstream — e.g. `dual_cache.py` is now
  `litellm/caching/dual_cache.py`, `user_api_key_cache.py` is now
  `litellm/proxy/common_utils/user_api_key_cache.py`,
  `model_rate_limit_check.py` is now
  `litellm/router_utils/pre_call_checks/model_rate_limit_check.py` — the table
  is a historical record, not a current path map):

  | File | What OICM kept vs what upstream changed |
  |---|---|
  | `dual_cache.py` | kept `and not effective_skip` (cross-pod staleness fix) + upstream `Final:` |
  | `prometheus.py` | kept OICM `llm_provider` fallback to `custom_llm_provider` |
  | `prometheus_api.py` | kept OICM `Optional`/`Dict`/`timezone` imports + upstream `Final:` |
  | `litellm_logging.py` | kept OICM `dynamic_rate_limiter_v3_htb` handler block |
  | `llm_http_handler.py` | kept `Dict` (still used) + upstream `Final:` |
  | `main.py` | dropped unused `Dict`, took upstream `Final` import |
  | `_types.py` | kept `List`/`Optional`/`Union` (all used) + upstream `Final:` |
  | `handle_jwt.py` | kept `skip_in_memory=False` in all 3 cache calls + upstream `Final:` |
  | `user_api_key_cache.py` | kept `skip_in_memory=skip_in_memory` arg + upstream `Final:` |
  | `db_spend_update_writer.py` | kept `Dict`/`List`/`Optional` + upstream `MappingProxyType`/`Final:` |
  | `redis_update_buffer.py` | kept `Dict`/`Optional` + upstream `Final:` |
  | `_health_endpoints.py` | dropped unused `Union`; took upstream version |
  | `litellm_pre_call_utils.py` | added upstream `Mapping` import (used 4x) |
  | `team_endpoints.py` | kept BOTH `team_cache_invalidation` (OICM) + `team_metadata_validation` (upstream) |
  | `proxy_server.py` | kept OICM `update_model_performance_rollup` scheduler + upstream SGR `flush_gateway_requests` job |
  | `utils.py` | took upstream `valid_fallback_types: Final = [...]` (list) + `Final:` |
  | `router.py` | took upstream `voice: str` (no `= None` default), `model_name: Final:` |
  | `model_rate_limit_check.py` | kept OICM `htb_priority` check (2 blocks) |
  | `test_user_api_key_auth.py` | kept BOTH OICM team-cache test AND upstream JWT tests |

> The dominant theme: **upstream adds `Final:` annotations and structural typing
> changes; OICM adds custom behavior (staleness fixes, handlers, scheduler jobs,
> cache invalidation).** Resolution = keep the custom logic, adopt the upstream
> typing.

### Step 4 — Verify: compile, markers, drop-detection

After resolution:

```bash
# Capture the resolved file list BEFORE clearing the unmerged index —
# `git ls-files -u` prints nothing once every conflict is resolved, so
# deriving the list inside the loop is a no-op at that point.
git ls-files -u | awk '{print $4}' | sort -u > /tmp/resolved-files.txt

# Every resolved file must compile (catches lost indentation from re-edits)
while read -r f; do python3 -m py_compile "$f"; done < /tmp/resolved-files.txt

# No conflict markers / whitespace
git diff --check

# Import chain intact
python -c "import litellm"
python -c "from litellm.proxy import proxy_server"

# Slice wiring intact (the merge-specific safety net)
python -m pytest tests/unit/proxy/test_oicm_drop_detection.py -q

# Dashboard slice wiring intact (the UI safety net)
cd ui/litellm-dashboard && npm run test:drop-detection
```

> **Safety-net caveat:** drop-detection covers the *wired* slices (voice
> routes mount, HTB callback registration, provider dispatch, team-cache
> invalidation, prometheus ledger). It does not cover hamsa's `api_surface`
> passthrough kwargs or the OCR `_RUST_OCR_PROVIDERS` gate — the v1.102.0
> merge clobbered those without failing a single test. Wiring that lives
> outside `test_oicm_drop_detection.py` is unprotected; check the merge diff
> for it manually, and add a drop-detection case when you add a slice.
>
> **The UI Model Performance mounts are now covered, after being lost twice.**
> The v1.102.0 merge dropped them, `1b75323dcf` restored them, and the v1.108.5
> merge dropped them again: upstream deleted the whole
> `components/UsagePage/components/ModelPerformance/` slice along with its hook,
> the `LineChart` `highlightOnHover`/`onPointClick` options, the
> `ChartLegendContent` hover callbacks, and the `networking.tsx` re-export. The
> same merge also deleted the Usage page's tab trigger. Only the global Usage
> page was re-covered at first (`f83299fc97e`), then the entity drill-down
> mount was restored the same day. `npm run test:drop-detection` in
> `ui/litellm-dashboard` now asserts every one of those wiring points, and both
> `UsagePageView.test.tsx` and `EntityUsage.test.tsx` assert their page renders
> the tab, so neither mount can be dropped silently again.

> **Lost-indentation trap:** multi-line edit tools often trim the leading spaces
> off the first line of the replaced block, producing a silent `IndentationError`.
> This bit ~10 files in v1.97.0 (`dual_cache.py`, `prometheus.py` x2,
> `prometheus_api.py`, `handle_jwt.py` x2, `user_api_key_cache.py` x2,
> `proxy.py`, `router.py`). **Always run `py_compile` on every touched file.**

### Step 4.5 — Content-reversion audit (mandatory; the gate that fails loudly)

Step 5 below catches files the merge *deleted*. It is structurally blind to a
file the merge *kept* while reverting its content to upstream's version — a
loss class that prints nothing in any `git diff --name-status`, raises no
conflict, and in the v1.108.5 merge silently dropped every OOM-bounding fix
the branch carried. This step mechanizes the blob comparison the tooling
survey recommended in 2026-10 and that was never built until that failure:

```bash
python3 scripts/merge_content_audit.py \
  --base   $UPSTREAM_BASE \
  --ours   $OLD_CUSTOM_HEAD \
  --theirs $NEW_TAG \
  --result HEAD
```

It reports two classes:

- **Class A** — files upstream never touched since the base whose result
  content is exactly upstream's/base's. Git's auto-merge provably keeps our
  side for these (verify with a scratch-worktree rehearsal if in doubt), so a
  hit means an explicit upstream checkout reverted a custom edit. **The gate
  exits non-zero while any Class A file is unhandled.** There is no legitimate
  Class A hit: restoring our content, or reverting it in a visible commit,
  are the only resolutions.
- **Class B** — both sides edited, the result content is exactly upstream's
  blob, and our lines were lost. Whole-side resolution of a genuinely
  conflicted file can be correct (a supersede), so this is the mandatory
  classification list, not an automatic failure: every entry is resolved as
  *restored*, *superseded* (name the superseding symbol), or *moved by an
  upstream rename*, and the classification lands in the merge record.

Run it after resolving conflicts (against the staged index) and again after
committing (against `HEAD`); re-run it in the days after the merge, because
late "commit remaining validated source" catch-alls have the same blind spot.
If upstream restructured paths between the tags (the v1.106
`tests/test_litellm/` -> `tests/unit/` move), a rename hides takeovers from a
path-keyed audit: re-run from the old path spelling, or `--follow` the moved
files manually.

### Step 5 — Drop audit: files the merge deleted (mandatory post-merge)

Conflict resolution cannot catch whole files the merge removed without
conflicting — either because both sides touched the same paths, or because
upstream deleted a file our side never modified (git resolves that silently
to "deleted" in *any* merge direction; a rehearsal of the v1.102.0 pair in
the correct direction deletes the same 13 files the flipped merge did). Run
all three checks before committing (they also work after the merge commit by
adding `HEAD` to the diff):

```bash
# 1. Every file that exists pre-merge but is gone post-merge — the raw list
git diff --name-status $OLD_CUSTOM_HEAD -- litellm/ tests/ ui/ oicm-litellm-layer/ \
  | grep '^D' | cut -f2 > /tmp/deleted.txt

# 2. Which of those never existed upstream (pure custom additions)
while read -r f; do
  git cat-file -e "$UPSTREAM_BASE:$f" 2>/dev/null || echo "CUSTOM-ONLY FILE DELETED: $f"
done < /tmp/deleted.txt

# 3. Which of those carried custom edits over the base
while read -r f; do
  git cat-file -e "$UPSTREAM_BASE:$f" 2>/dev/null || continue
  git diff --quiet $UPSTREAM_BASE $OLD_CUSTOM_HEAD -- "$f" || \
    echo "DELETED WITH CUSTOM EDITS: $f"
done < /tmp/deleted.txt
```

**Check 1 is the one that matters and must not be skipped.** It was
check-1-style listing that surfaced the 13 files lost in v1.102.0 — checks 2
and 3 print nothing for them, because those files were upstream-authored,
upstream-deleted, and byte-identical on our side. If you only run 2 and 3 you
will conclude "nothing was lost" exactly when everything was. Every file from
check 1 that you do not deliberately accept needs a classification before you
act:

> **This audit's blind spot is Step 4.5's reason to exist.** A deleted file is
> at least *visible* here. A file kept in the tree with its content reverted
> to upstream prints nothing at all in check 1/2/3 — that is exactly how the
> v1.108.5 merge dropped the OOM caps, their tests, and the ENFORCE guard
> with a green `git status` and a green CI. Deletion audit and content audit
> are complements; running one does not discharge the other.

- **Subject still exists** (the feature, pricing entry, or helper the test
  imports survived) → restore from `$OLD_CUSTOM_HEAD`
  (`git checkout $OLD_CUSTOM_HEAD -- <path>`), adapting imports for any module
  that moved.
- **Upstream superseded it** (module renamed/restructured, replacement covers
  the same assertions) → do **not** restore; note the replacement in the merge
  PR so the deletion is a decision, not an accident.

Blind-restoring a superseded test fails against current behavior; several of
the 13 v1.102.0 losses were in that class (see Lessons Learned at the bottom).
That audit restored five (their subjects still exist), retired the embedding
`extra_body` patch, and deliberately dropped the rest as superseded — the
decision record is commit `104fcbcf2a` and its CHANGELOG entry.

### Step 6 — Lint budget ratchet (mandatory post-merge on the custom branch)

`CLAUDE.md` forbids editing or committing the four `*-budget.json` files on a
**PR branch** and forbids running `make lint-budget-update` there, because a
hosted Devin automation ratchets the repository default branch in its own PR
and concurrent PRs would otherwise fight over the same `"limit"` lines. That
rule does not cover this workflow: the `jya0-v<X>.0` branch is long-lived, work
lands on it as direct commits (no PR merge commits authored by us), and the
automation targets `litellm_internal_staging` on the fork, not this branch. No
automation has ever ratcheted a budget here, so if this step is skipped the
ceilings never come down.

Check whether a ratchet is actually due before running it. The gates measure
head violations against `merge-base($BASE_REF, HEAD)`, so a merge that already
landed upstream counts as a base shift rather than as head improvement:

```bash
git log --oneline -3 -- '*budget.json'    # last ratchet commit
BASE=$(python3 scripts/default_branch.py --base '')
git diff --stat "$(git merge-base "$BASE" HEAD)" HEAD -- '*budget.json'
```

Run once on a clean working tree:

```bash
make lint-budget-update
```

This runs four gates (the basedpyright one takes ~8 minutes; it provisions a
`.venv-typecheck` and runs head+base passes):
- `make lint-ruff-budget-update` (ruff-strict)
- `make lint-type-discipline-budget-update` (type-discipline)
- `make lint-test-quality-budget-update` (test-quality)
- `make lint-basedpyright-budget-update` (basedpyright, slowest)

Each reports a ratchet, e.g. "Ratcheted basedpyright limits down by 2416 errors
this branch fixed across 48 rules". Commit the budgets separately:

```bash
git add ruff-strict-budget.json type-discipline-budget.json \
  test-quality-budget.json basedpyright-code-budget.json
git commit -m "chore(lint): ratchet budgets after v1.102.0 merge"
```

> **The ratchet can write limits below the current count. Read the diff.**
> Every gate's `ratcheted_budget` is
> `max(0, limit - max(0, base - current))`, which assumes `limit >= base`.
> On this branch that assumption fails: the merge-base with the fork default is
> ~7200 commits back, so `base` is often far above the stored `limit`, and
> subtracting the whole delta overshoots past `current`. Measured on the
> v1.102.0 tip, one ruff-strict run takes `ANN401` from `1156` to `434` while
> head has `573`, and a second run takes it to `0`. Breaching rules go 22 to 26
> after one run and 33 after two, so the ratchet is not idempotent and repeated
> runs destroy the budget. It does not turn the gate red immediately, because
> `evaluate` also requires `total > base`, and the stale base hides the
> overshoot. It corrupts the next merge's baseline instead.
>
> After any ratchet, diff every rule against the live count and restore the
> ones that landed low:
>
> ```bash
> git diff -- ruff-strict-budget.json
> PATH="$PWD/.venv/bin:$PATH" ruff check litellm --config ruff-strict.toml \
>   --output-format json | python3 -c 'import json,sys,collections; \
> c=collections.Counter(i["code"] for i in json.load(sys.stdin)); \
> [print(f"{k} head={v}") for k,v in sorted(c.items())]'
> ```
>
> A correct ratchet is one run, reviewed, with no limit below head.
> Do not run it twice.

CI enforces the ratchet direction separately and non-gating:
`scripts/budget_ratchet_check.py` runs in `test-linting.yml` and turns red if
any `limit` rises, a rule is dropped, or a budget file is deleted. It is
deliberately not a required check, so a justified bump can still merge once a
human accepts the red.

> **Budget gotcha:** if the working tree contains unrelated changes (e.g. an
> uncommitted image-tag bump), the ratchet measures them too. Commit the merge
> resolution to a clean tree, or stash the unrelated change, before running.

> **State at the v1.102.0 tip:** the last ratchet is `ec2070034e` (2026-09-02,
> after the v1.99.1 merge). The v1.102.0 merge itself preserved the custom
> budgets byte for byte and no ratchet followed it, so one is overdue.
>
> The ruff-strict gate is already red at this tip: 22 rules sit above their
> stored limit (largest gaps `TID251` 1126 over 0, `F401` 281 over 23, `RET504`
> 175 over 0, `RUF012` 240 over 168). That is a pre-existing state, not a
> ratchet result, and it means a passing gate is not the bar for Step 6. Do not
> try to "fix" it by ratcheting: a ratchet only lowers ceilings, it never
> removes violations, and here it would push several limits further below head.
> Clear the violations or accept the red explicitly.

### Step 7 — Update the registry and contracts, then run the live dev gate (mandatory)

The smoke suite is the only check that exercises the **deployed** gateway
instead of the source tree. It lives in `tests/smoke/` and runs via the
`smoke-*` make targets. The declarative registry in
`oicm-litellm-layer/contracts/` is the source of truth it reads:

- `models.yaml` lists every gateway model group and API surface (chat, vision,
  audio-in-chat, systemone, embeddings, transcription, speech, image generation,
  OCR, diarization) plus direct-service compute contracts such as presight.
- `features.yaml` lists every OICM custom feature, its code paths, image import
  list, owner doc, guides, drop tests, smoke contracts, and origin headings.
- `catalog_exceptions.yaml` lists reviewed temporary exceptions (owner, reason,
  review date, issue) for model groups that are expected unavailable. Any live
  `/model/info` group that matches neither a model contract nor an exception
  fails coverage.

**7a — Update the registry and suite for anything the merge changed.** Do this
before deploying, while the diff is in front of you. For each conflict you
resolved or file the merge rewrote, ask whether a documented behavior changed:

- A model was added, removed, or changed its surface or payload -> update
  `contracts/models.yaml` (or add a reviewed exception with an owner and review
  date in `contracts/catalog_exceptions.yaml`).
- A new OICM feature landed or a path moved -> update
  `contracts/features.yaml` and its drop-detection/smoke contract.
- A route was renamed or disappeared, or a response field/status changed ->
  update the matching contract in `docs/guides/models-and-voice/` and the test.
- A feature was retired -> delete its contract, test, and doc together.

The registry test enforces that every model guide under
`docs/guides/models-and-voice/`, every origin heading in
`additional-features-origin.md`, every declared code path, and every declared
image import is present and well-formed:

```bash
.venv/bin/python -m pytest oicm-litellm-layer/tests/contracts/test_contract_registry.py -q
.venv/bin/python scripts/merge_dependency_audit.py --repo .
.venv/bin/python -m pytest oicm-litellm-layer/tests/controller/test_models.py -q
```

**7b — Run the automated dev verifier.** This is the executable gate. It builds
and rolls the merged image to **dev only**, runs the built-image frozen import
check, rebuilds the MCP broker when its gateway base image changed, rolls the
controller when controller inputs changed, opens temporary port-forwards to the
gateway, presight compute service, and MCP broker, mints and deletes a temporary
scoped `llm_api` key, runs the complete model matrix + feature/compute contracts,
checks broker health/peers and controller readiness, compares all prod images to
the pre-run baseline, and writes `.git/upstream-merge-verification.json`:

```bash
make -C oicm-litellm-layer merge-verify-dev
```

`scripts/upstream_merge.py --continue` runs this automatically after creating
the merge commit when no matching report exists. The standalone target is for
rerunning after a fix; rerun `--continue` to consume the new report and clear
the merge state.

For a quick manual read-only probe against an existing dev port-forward (use
`kubectl port-forward`, never the public dev host, because the dev gateway has
no ingress):

```bash
kubectl -n adeo-litellm port-forward svc/litellm-proxy-dev 14001:4000 &
make -C oicm-litellm-layer smoke-matrix      # all gateway models + compute + feature contracts
make -C oicm-litellm-layer smoke-compute      # presight direct-service compute contract
make -C oicm-litellm-layer smoke-fast         # Tier A contract only
```

`smoke-matrix` and `smoke-models` require a scoped `KEY`; the verifier mints and
deletes one automatically. `make smoke` remains the full read-only suite;
`smoke-leaks-mutate` is dev-only and remains opt-in.

The tooling complements are opt-in and pinned:

```bash
scripts/install_merge_tools.sh                      # oasdiff, Mergiraf, deptry, Schemathesis
make -C oicm-litellm-layer merge-openapi-snapshot   # capture dev /openapi.json
make -C oicm-litellm-layer merge-openapi-diff BASE_SPEC=/tmp/before.json HEAD_SPEC=/tmp/after.json
make -C oicm-litellm-layer smoke-openapi            # deterministic GET-only Schemathesis pass
```

**7c — A failure here is a merge blocker.** Distinguish a real regression from a
pre-existing failure with the two worktree baselines in the next section. If the
behavior changed on purpose, the fix is to update the test, contract, and doc
that documents it, not to loosen the assertion.

> **`smoke-leaks-mutate` never runs against prod.** It writes a live router
> setting, and `POST /config/update` persists to the DB. The read-only targets
> are safe on prod; this one is not, and the Makefile excludes it from every
> target except its own for that reason.

> **The registry and suite must not rot.** Adding a documented gateway behavior
> without adding its contract here means the next merge can drop it silently.
> When you add a feature, add the contract and test in the same PR; when you
> retire one, delete both.

### Step 8 — Commit the merge & push

```bash
# Re-apply a stashed debug-manifest image-tag bump if any
git stash pop            # e.g. 'bump debug manifest to jya0-v1.102.0'

# Commit the merge. Do NOT accept the bare auto-generated message: the
# commit body is the merge record. It must carry:
#   - the resolution strategy actually used (line-level merges; any
#     wholesale side-takings and why; any explicit upstream checkouts)
#   - every Class A/Class B line from Step 4.5 with its resolution:
#     restored / superseded (name the superseding symbol) / moved
#   - files left for follow-up restores, with the ticket or commit that
#     will carry them
git add -A
git commit               # parents: <ours> <upstream-tag>

git push origin $CUSTOM_BRANCH
```

Verify the final state — the parent order one last time:

```bash
git show --no-patch --format="%P" HEAD    # first parent MUST be $OLD_CUSTOM_HEAD
git rev-parse HEAD^1                      # same check, machine-comparable
git log --oneline -5                      # merge, then budget/manifest commits
git rev-parse HEAD origin/$CUSTOM_BRANCH  # must be identical (fully pushed)
git status --short                        # clean tree
```

If `HEAD^1` is not `$OLD_CUSTOM_HEAD`, the direction flipped; see the
Merge direction section above and redo before pushing.

If Step 7 changed anything, include those changes in the merge commit (or a
follow-up commit on the same push) and make sure `git status --short` is empty
before you call the merge done.

If this merge was created manually instead of through `upstream_merge.py`, run
`make -C oicm-litellm-layer merge-verify-dev` and confirm
`.git/upstream-merge-verification.json` has `head` equal to the merge commit and
`status: passed` before pushing. A failure or missing report is a merge blocker;
an emergency bypass must be recorded with a reason.

---

## Distinguishing Merge Regressions from Pre-existing Failures

A failing test in the merged tree is not automatically your fault. Confirm it is
a regression you introduced before hunting it:

```bash
# baseline A: does it fail on the tag you merged from?
git worktree add /tmp/base $NEW_TAG
cd /tmp/base && python -m pytest <test> -q

# baseline B: does it fail on the pre-merge custom branch?
git worktree add /tmp/old $OLD_CUSTOM_HEAD
cd /tmp/old && python -m pytest <test> -q

git worktree remove /tmp/base --force && git worktree remove /tmp/old --force && git worktree prune
```

- Fails on neither baseline → merge regression, fix it.
- Fails on both → pre-existing (often a brittle test). Not a merge blocker.

---

## Lessons Learned (v1.97.0)

- **The out/ untrack commit changes the conflict *class*, not the count.**
  It does not stop the conflicts (489 out/ paths conflicted in v1.97.0 and
  442 in v1.99.1), but it turns them from content conflicts with markers
  into modify/delete conflicts that one bulk `git rm` clears. It also must be
  re-applied after every merge: each merge re-imports the out/ paths that are
  new upstream.
- **Merge INTO the custom branch**, keeping first-parent = ours. Recreating from
  the tag loses the merge-parent lineage.
- **Never pipe a merge.** SIGPIPE (exit 141) makes git roll the merge back
  cleanly, losing any resolution already done in that invocation.
- **Keep custom logic, adopt upstream typing.** The dominant conflict pattern is
  upstream adding `Final:`/typing discipline while OICM carries concrete logic.
- **`py_compile` every touched file.** Silent indentation loss from multi-line
  edits is the top source of "compiles upstream but not after the merge". Build
  the file list *before* resolving the last conflict; `git ls-files -u` is
  empty once the index is clean.
- **Ratchet the lint budgets on the custom branch.** Four separate budget
  files; run `make lint-budget-update` on a clean tree. The `CLAUDE.md` ban on
  budget edits targets PR branches because a hosted automation ratchets the
  repository default branch; that automation has never touched this branch, so
  skipping the ratchet here leaves the ceilings stale indefinitely.
- **Drop-detection tests are your safety net — with limits.** The OICM slice
  refactors are covered by `tests/unit/proxy/test_oicm_drop_detection.py`;
  a future merge that drops a mount/re-export/callback fails a test instead of
  of production. The dashboard slice wiring has its own counterpart,
  `npm run test:drop-detection` in `ui/litellm-dashboard`. Kwargs lists still
  have no drop-detection coverage and must be checked in the diff.
- **Production stays on the last known-good tag.** Merge and validate the debug
  gateway on the new image; never deploy the merged image to production.
- **Never revert a lockfile that adds an OICM dependency.** `uv.lock` is a
  first-class part of the OICM diff, not a local artifact. Reverting it in a
  merge drops `openrouter` (and its transitive `jsonpath-python`) and unpins
  the `pydantic` the SDK needs, so the image fails to import `openrouter_compat`
  at startup. If the lockfile looks "wrong" after a merge, diff it against
  the pre-merge branch (`git diff <old-branch> -- uv.lock`) before touching it;
  the extra packages are intentional OICM additions. The versions move over
  time (openrouter is past 1.3.x now, pydantic pin tracked the SDK
  requirement) — read the current pins out of `uv.lock`/`pyproject.toml` at
  the branch tip, not out of this doc.
- **Audit startup guards at their call sites, not just their helpers.** During v1.108.5 the FIPS verdict helper survived but the boot call and mandatory FIPS password migration vanished, and the priority-context deployment-limit bypass was dropped. An initial whole-file resolution had acquired the helper but lost the wiring. Compare the custom integration snapshot's behavior-driving imports and call sites after every multi-stage reconstruction. `test_enforce_model_rate_limits.py` asserts priority requests do not consult general TPM/RPM limits, and the real proxy integration test must refuse a non-enforcing FIPS runtime

- **Smoke-test the image, not just the tree.** `python -c "import litellm"` and
  the drop-detection tests prove the Python tree, but they do not prove the
  **container** has the right deps. After building, verify the merged image
  actually boots the debug gateway and serves a model request with the master
  key before considering the merge done. The `openrouter` crash only surfaced at
  gateway startup, not in any import test.
- **The smoke suite is part of the merge, not an afterthought.** Step 7 runs
  `make smoke` against the dev deployment of the merged image. That is the only
  step that tests what customers will actually hit. Skipping it means every
  other step passed on a tree that does not behave.
- **Update the smoke suite in the same merge that changes behavior.** A merge
  that renames a field or moves a route leaves `tests/smoke/` asserting the old
  contract. Fix the test and the doc that documents the behavior together; a
  stale suite fails for the wrong reason and gets ignored.
- **Never point the mutating leak probe at prod.** `make smoke-leaks-mutate`
  writes `routing_strategy_args` through `POST /config/update`, which persists
  to the DB. It restores what it changes, but a crash mid-run leaves prod
  altered. The read-only targets (`smoke`, `smoke-fast`, `smoke-models`,
  `smoke-leaks`) are safe on prod; this one is dev-only.

---

## How the v1.102.0 merge went wrong (case study)

The v1.99.1 → v1.102.0 merge was performed with the direction reversed: merge
commit `82e738ccf9` carries the upstream tag as **first** parent and the old
custom branch as second. What that actually cost, verified by re-running the
same merge pair in both directions in scratch worktrees, splits into two
distinct loss classes that need different fixes:

- **`--ours`/`--theirs` meant the opposite of what the resolver assumed.**
  Content conflicts resolved on autopilot took the wrong side. That is how
  hamsa's `api_surface` kwargs and the UI Model Performance mounts were
  clobbered — both files *conflict* in a correct-direction rehearsal, so a
  properly directioned merge forces a human decision exactly where the
  flipped merge let autopilot take the wrong side. The restore commits
  (`147a4e93b6` hamsa, `1b75323dcf` UI mounts) each fixed one of these, days
  later.
- **The OCR `_RUST_OCR_PROVIDERS` gate was lost in *either* direction.** Our
  `ocr/main.py` was byte-identical to the merge base; upstream's native
  lifecycle rework gutted the file (-705 lines) and removed the gate. Since
  our side never touched the file, git silently takes upstream's rewrite in
  the correct direction too. Restoring it (`031043b779`) was a deliberate
  re-port of custom behavior onto upstream's new structure — the class of
  loss the Step 5 audit + "subject still exists" classification exists for,
  not a direction failure.
- **The 13 lost test/source files were NOT caused by the flip.** All of them
  were upstream-authored, deleted upstream between the tags (e.g. `test: drop
  static cost-map value assertions`), and byte-identical on our side. A
  correct-direction rehearsal of the same pair deletes the exact same 13 files,
  silently and without conflict — that is plain git behavior for
  "upstream deleted, we never touched it". The flip made them *easier to
  miss* (they hid among ~280 staged deletions of out/ churn), but the lesson
  is that any merge, done perfectly, still needs the Step 5 deletion audit.

## Lessons Learned (v1.99.1 → v1.102.0)

- **Direction violation is recoverable but expensive.** The flipped merge
  landed upstream-first; `--ours`/`--theirs` then meant the opposite of what
  the resolver assumed, and every conflict resolved on autopilot took the
  wrong side.
- **"Upstream deleted it, we never modified it" is invisible in every
  direction.** The file losses that prompted the Step 5 audit were not flip
  artifacts at all; git silently takes upstream's deletion whether the merge
  is directioned correctly or not. The audit that matters is the *raw
  deletion list* (Step 5, check 1), not just the custom-only/custom-edit
  subclasses (checks 2 and 3), which print nothing for this loss class.
- **A silent deletion still shows in `git status`** as a staged `D` — but only
  if someone reads it. It drowns in the ~280 out/ deletions staged at the
  same time. Bulk-resolve out/ first, then read what is left.
- **Superseded custom tests should be dropped, not restored.** Upstream rewrote
  `test_tool_call_streaming_transformation.py` (fc_ item-id prefix behavior),
  the rust OCR bridge (lifecycle/configuration split), and the autoroute
  settings module (merge_claude_settings refactor); restoring the old tests
  against the new code fails. Verify coverage exists in the upstream
  replacement first. The final classification lives in commit `104fcbcf2a`:
  five restored, the rest accepted as superseded.
- **Embedding `extra_body` patch is retired.** Upstream now passes vLLM
  embedding `extra_body` through `get_optional_params_embeddings` natively;
  `patches/embedding-extra-body.patch` no longer applies and was removed.
- **Re-verify every post-merge restore commit.** The three "fix(...): restore"
  commits after this merge were all merge clobbers found days later in
  production or code review. The Step 5 drop audit exists so the next merge
  finds them on merge day.

## Lessons Learned (v1.106.1 → v1.106.6, first run of the full 8-step process)

- **An inherited-broken file surfaced only because Step 4 py_compiles every
  resolved file.** `tests/unit/rust_bridge/test_catalog.py` had carried nested
  conflict markers (`<<<<<<<< HEAD:tests/test_litellm/...`) since the v1.106.0
  merge — the markers came from *that* merge's rename, never resolved, never
  parsed. It conflicted again here and taking upstream's clean version
  (`git checkout --theirs`) was correct: our side's parametrize blocks
  referenced `Delivery`/`LoggerContext`, symbols upstream had already removed
  from `litellm/rust_bridge/catalog.py`. Step 4 catches what a green
  `git status` hides.
- **The drop audit's silent-delete check can be structurally empty, and that is
  correct.** All 162 files upstream deleted between the tags were
  `_experimental/out/` build artifacts, which our tree does not track, so the
  staged-tree diff shows 0 deletions of every kind. Sanity-check that the audit
  *can* see the class (compare `git ls-tree` of `_experimental/` on both sides)
  before trusting a zero.
- **github.com and codeload.github.com are DNS sinkholes on the build box.**
  The image build downloads the pinned OpenSSL source from `github.com`
  (`docker/build_prisma_openssl.sh`) and the liteadmin tarball from
  `codeload.github.com`; either fetch fails with `curl: (7) ... Could not
  connect` when the host resolves to the sinkhole. Pass both addresses from the
  layer Makefile header:
  `make litellm-src-build LITELLM_SRC_BUILD_ARGS="--add-host=github.com:20.233.83.145 --add-host=codeload.github.com:20.233.83.150"`.
  `20.233.83.145` is the real `github.com`, `20.233.83.150` is
  `codeload.github.com`; check them with `getent hosts`/`curl --resolve` if the
  edge changes. The cached layers make the retry cheap.
- **Step 7a earns its keep when the merge changes a documented contract.**
  v1.106.6 hardened multipart `metadata` parsing (lone surrogate escapes now
  400 like the JSON path, `_parse_form_metadata` in
  `litellm/proxy/common_utils/http_parsing_utils.py`). The suite gained
  `test_multipart_metadata_lone_surrogate_400` in the same merge that
  introduced the behavior, so the contract is pinned from birth.
- **The mutating router test is safe by construction, and the restore held.**
  After `make smoke-leaks-mutate` on dev, `/router/settings` returned
  `routing_strategy_args: {}` and `routing_strategy: usage-based-routing-v2`,
  byte-identical to pre-merge state. Write only DB-owned keys, restore in
  `finally`, re-assert after restore.
- **Step 6 (lint budget ratchet) is obsolete in its current form.** The four
  budget files were deleted from the tree; the gates now compare each rule's
  codebase count against the merge-base (see AGENTS.md). Do not run
  `make lint-budget-update` on a merge branch; skip straight from Step 5 to
  Step 7 when following the numbered sequence.

## How the v1.108.5 merge went wrong (case study, forensically verified 2026-11-26)

The v1.108.5 merge (`b46288fadaa`, parents `57602594f13` ours + `2a61f2114d4`
tag, 2026-11-11) passed every step of the sequence as written at the time and
still dropped working production fixes. This is the failure that motivated the
content audit gate; the mechanism matters more than the specific files.

**What happened.** A blob-level three-way audit of every `litellm/` and
`tests/` file the branch had edited since the merge base found:

- **18 files reverted to upstream content that git's auto-merge would have
  kept ours for** (Class A). For these, upstream's blob equals the merge base,
  so they did not conflict and cannot lose our side without an explicit
  `git checkout MERGE_HEAD -- <path>`-style action over them.
- **302 both-sides-edited files resolved wholesale to upstream's exact blob**
  (Class B), 191 of them losing real custom lines (~8,700 lines), against only
  26 resolved as genuine line-level merges.
- The resolution also took the upstream blob for each fix's **test file in the
  same action** that took the source, so the regression tests were deleted
  together with the code they pinned. A green CI run after this merge proved
  nothing: the only tests that could have failed were themselves casualties.

A rehearsal of the identical merge pair in a scratch worktree, left on
auto-merge, keeps the caps and the tests: `customer_endpoints.py` does not even
conflict. The drops were therefore not a git failure but a resolution strategy —
resolve by bulk side-taking, then re-apply the custom slices the resolver
remembers — and the fixes that died were precisely the ones nobody remembered.

**What it dropped.** All the prisma-engine OOM bounding work: the September
fix `229a288d39d` (bounded `SELECT DISTINCT end_user`, and the GROUPING-SETS
per-level cap re-port in `daily_activity_sql.py`, leaving
`MAX_ROWS_PER_GROUPING_LEVEL` in `constants.py` as an unreferenced tombstone)
and the October fix `6de7d2c9ec1` (`_END_USER_ALIAS_SCAN_CAP`, the
`/global/spend/refresh` client disconnect). It also reverted large parts of
the 2026-09-30 task-leak fix in `base_routing_strategy.py` (the
`dispose()` method, the in-memory key cap, the get-and-reset sync loop) while
`router.py` kept its `getattr`-guarded `dispose()` call sites, which then
silently no-op. Production OOMKilled on both replicas two weeks later; the
recurrence investigation is
`operations/performance/analytics-reads-prisma-engine-oom-LOGIC-MAP.md`
section 7.

**Why no gate fired.** Step 5 lists deletions (`git diff --name-status | grep
'^D'`); a file reverted in content while surviving in the tree is invisible to
it. Drop-detection asserts slice *wiring* (mounts, re-exports, callbacks); a
`take=` cap, a SQL `LIMIT`, a `disconnect()` are behavior inside upstream-owned
files with no mount to assert on. What got restored same-day (Model Performance
UI mounts, prometheus gauges, FIPS wiring) was exactly what those guards cover;
the memory caps had no guard, so nobody noticed. The tooling survey's item #1,
the `fork_guard.py audit` hash comparison "that would have caught the prisma
regression on merge day", had been recommended on 2026-10-21 and was never
built.

**Classification discipline.** Two apparent losses were legitimate
supersedes, and the audit's raw list does not distinguish them: upstream's
`prisma_migration.py` made always-exit the only behavior (the flag is now an
ignored compatibility shim, so our `ENFORCE_PRISMA_MIGRATION_CHECK` opt-out
env var, first lost in the v1.106.0 merge and re-added since, is dead code
against upstream's version), and upstream's `retire()` supersedes our
`dispose()` for the selector task (the task-leak fix's regression tests pass
against upstream's mechanism). A Class A/B hit is a flag, not a verdict:
every entry must be resolved as *restore*, *superseded
(with the superseding symbol named)*, or *moved by an upstream rename* — in
the merge record, with evidence.

**One more trap this merge exposed.** The task-leak regression test file
survived the merge untouched at its `tests/test_litellm/` path, but upstream's
test restructure had moved the collected suite to `tests/unit/`, and no Make
target or CI workflow collects the old tree. A test can be green and mute at
the same time. When a restructure lands, re-home the surviving custom test
files into the collected tree or they protect nothing.

## Lessons Learned (v1.106.6 → v1.108.5)

- **Never bulk-checkout a directory's conflicts to one side.** Every conflict
  on an upstream-owned file is resolved per-file, with the custom lines
  visibly carried and any supersede named in the merge record. `git checkout
  MERGE_HEAD -- litellm/proxy/` is a reconstruction, not a resolution.
- **Run `scripts/merge_content_audit.py` as a merge gate (Step 4.5), not as
  an archaeology tool afterwards.** It exits non-zero while any Class A hit
  is unhandled; run it again against `HEAD` days later to catch late
  reverts, and when a restructure renamed paths, run it from both path
  spellings.
- **A fix in an upstream-owned file is not protected until a test outside
  that file's blast radius pins its symbol.** The per-feature test file dies
  with the source in a wholesale takeover. Pin behavioral fixes in
  `test_oicm_drop_detection.py`-style symbol checks (the cap constant exists,
  the `LIMIT` appears in the SQL the endpoint builds) so at least one
  surviving test screams.
- **The merge commit message must record the resolution strategy.** The
  v1.108.5 merge commit says only `chore: merge upstream v1.108.5`; with 320
  files resolved by side-taking and no per-file record, the loss was
  unauditable after the fact. List every file resolved wholesale, and every
  Class B file's restore/supersede/moved classification.
- **Supersedes must be adopted forward, not assumed.** Upstream genuinely
  superseded two of our fixes in this merge (prisma always-exit, `retire()`),
  and wholesale side-taking happened to be right for those files. That is
  luck, not method: the correct resolution reads the upstream change, names
  the supersede, and deletes the superseded custom test deliberately, with
  the superseding symbol recorded.

## Tooling survey: what can be automated, and what cannot (2026-10-21)

This section records what was researched while looking for a less brute-force
merge process. The conclusion up front: **no tool makes an upstream merge both
AI-assisted and deterministic.** The workable split is *deterministic collection,
AI proposal, deterministic verification*: the model is never the thing that
decides whether it was right.

### Syntax-aware merge drivers (deterministic, no LLM)

**[Mergiraf](https://mergiraf.org)** (Codeberg, Rust, GPLv3) is the closest match
to "deterministic structural merge". It parses both sides into syntax trees and
merges at function/class granularity instead of line granularity, so the very
common "both branches added different things to the same region" case resolves
cleanly instead of producing a conflict. It is a drop-in git merge driver
(`.gitattributes` + `git config`), works with `merge`, `rebase` and
`cherry-pick`, and, importantly for this repo, deliberately leaves conflict
markers behind when it is not confident rather than guessing. Python is
supported. It also has a standalone `mergiraf solve <file>` mode that operates on
a file already carrying conflict markers, which means it can be trialled on a
finished merge without changing any configuration.

Caveat before adopting: GPLv3. It is a build/developer tool rather than a linked
dependency, but confirm that is acceptable before wiring it into anything that
ships.

**weave** is a tree-sitter based entity-level merge driver. Its author reports
31/31 clean merges versus git's 15/31 on a benchmark of concurrent-edit
scenarios. Less mature than Mergiraf; worth knowing about, not worth depending
on yet.

Neither tool understands *intent*. They reduce false conflicts. They do not know
that `ENFORCE_PRISMA_MIGRATION_CHECK` is load-bearing, so they cannot stop the
loss class that actually bit us.

### `git rerere` (built in, unused here)

`rerere` records how a conflict was resolved and replays that resolution the next
time the identical conflict appears. It is one config line
(`git config rerere.enabled true`) and costs nothing to run. This repo merges
incrementally every release and the same handful of files conflict repeatedly
(`proxy_server.py`, `uv.lock`, `custom_httpx/llm_http_handler.py`), so the value
compounds over time. It is not a substitute for the drop audit; it only helps
where a human already resolved the same hunk before.

Related: `merge.conflictStyle=zdiff3` produces better conflict display than the
default, and Mergiraf requires the base revision to be visible, so zdiff3 is the
right setting if Mergiraf is adopted.

### LLM-based merge tools (non-deterministic)

GitKraken (V11.2+) and GitLens 18.2 both offer AI conflict resolution with
confidence levels, and `merde.ai` is a dedicated service. Treat all of them as
proposal engines, never as gates.

The most useful data point found: the `merde.ai` authors built a benchmark from
real-world conflicts, started with the obvious "feed the conflict to an LLM and
ask it to resolve" approach, and **scored single digits**. It only became useful
after substantial engineering to let the model dig through surrounding context
before answering. The lesson is not that LLM merging is useless, it is that a
conflict hunk in isolation is nearly always insufficient context, which is the
same reason our Step 5 audit exists.

**jj (jujutsu)** models conflicts as first-class committable objects rather than
a blocking state. A genuinely better model for this workflow, but it is a
different VCS and a large migration. Not justified here.

### Why comments cannot protect custom code

A comment saying "IMPORTANT: do not remove" sits on a line that upstream can
freely delete. Git's merge is line-based and has no concept of intent, so the
comment disappears with the code and provides zero protection. This is precisely
how `ENFORCE_PRISMA_MIGRATION_CHECK` vanished in the v1.106.0 merge: no conflict,
no marker, no warning. What caught it was the post-merge hash audit, not any
in-file annotation.

Comments *are* useful to a script. A structured marker gives deterministic
tooling an anchor:

```python
# fork-guard:begin id=oicm-otel-span-rename
return get_parent_otel_span_from_kwargs(kwargs)
# fork-guard:end id=oicm-otel-span-rename
```

A small script can then assert post-merge that every registered region still
exists and still contains the expected symbol. That converts an unenforceable
comment into a real gate. Apply it only to the hot upstream-owned files, not
repo-wide: marking everything recreates the noise problem.

### Measured conflict surface (v1.106.1)

Measured rather than estimated, against `v1.106.1`:

| Category | Files | Added / Deleted |
|---|---|---|
| Custom features in fork-only files (upstream has no such path) | many | `voice_routes.py` +708, `client_distribution/routes.py` +586, `session_identity/resolver.py` +240, `oicm_routes.py` +188, `diarization_routes.py` +188 |
| Production files we edit that **upstream owns** | **65** | **+2596 / -281** |

The second row is the entire risk surface, and it is concentrated: the top ten
files hold roughly 75% of it (`llm_http_handler.py` +453,
`db_spend_update_writer.py` +355, `prometheus_api.py` +257, `router.py` +240,
`proxy_server.py` +120, and five smaller ones).

The important finding is that the feature architecture is already right: OICM
features live in their own files, which upstream cannot conflict with. The
weakness is that 65 upstream-owned files carry unmarked edits, so nothing
signals when one is silently reverted.

### Recommended additions, in order of value

> **Status update (2026-11-26):** item 1 shipped as
> `scripts/merge_content_audit.py` and is a mandatory merge gate (Step 4.5),
> after the v1.108.5 merge proved the loss class it covers is real: it was
> recommended on 2026-10-21, left unbuilt, and the OOM fixes were silently
> reverted six weeks later. When this list claims a check "would have caught"
> something, building the check is the follow-through; a recommended gate
> that is not wired into the sequence is a postmortem waiting for its
> incident.

1. **~~`fork_guard.py audit --base <pre-merge-ref>`~~ — SHIPPED as
   `scripts/merge_content_audit.py`** (Step 4.5): the blob comparison,
   mechanised into a failing gate with Class A (hard fail) and Class B
   (mandatory classification). No new dependencies.
2. **`fork_guard.py inventory`**: classify every changed file as fork-only
   (safe) or upstream-owned (risk), and print the ranked table above. Makes the
   risk surface visible before a merge starts.
3. **`fork_guard.py report`**: collect every conflict into one reviewable file
   grouped by feature, so conflicts are evaluated as a batch after the merge
   stops instead of resolved blind in the middle.
4. **`git config rerere.enabled true`** and `merge.conflictStyle=zdiff3`, free.
5. **Mergiraf as a merge driver**: the largest win on false conflicts, but the
   GPLv3 question should be settled first.

Items 2-5 need no new dependencies and no licensing decision beyond Mergiraf.

## Overhaul status (2026-12-21)

The 2026-12-21 overhaul wired deterministic verification around the existing
content audit:

- **weave 0.7.1 stays the primary merge driver.** `merge_content_audit.py`
  remains the only gate that catches dropped custom work; no third-party merge
  tool was found that understands custom intent.
- **Mergiraf 0.20.0 is installed for a trial, not enabled.** Trial it with
  `mergiraf solve <file>` in a disposable worktree on the next real upstream
  merge and compare conflict counts and lost lines against weave before
  considering `.gitattributes` changes. GPL-3.0 acceptance is still required.
- **oasdiff 1.46.0** compares pre/post OpenAPI snapshots through
  `make merge-openapi-diff`.
- **Schemathesis 4.36.4** runs in deterministic mode
  (`--generation-deterministic`, fixed seed, safe metadata GET routes only) via
  `make smoke-openapi`; it complements, never replaces, the explicit per-model
  pytest matrix.
- **deptry 0.25.1** runs inside `scripts/merge_dependency_audit.py` against a
  staging tree of feature sources with the exported runtime closure.
- **uv** remains the lockfile/runtime closure authority (`uv export --frozen`);
  the built-image frozen-environment import check catches host-venv drift such
  as a dependency removed upstream but still present in `.venv`.
- **Not adopted:** fork-sync tools that hard-reset or only target default
  branches (`wei/pull`, `gh repo sync --force`), archival/dormant merge tools,
  and LLM-based merge tools as gates.
