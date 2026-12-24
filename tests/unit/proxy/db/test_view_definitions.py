"""Drift guards for the single spend-view definition set.

Three surfaces must render the same seven view DDL: the boot bootstrap
(`litellm/proxy/db/create_views.py`), the operator script
(`db_scripts/create_views.py`), and the guarded Prisma migration. The migration
file is generated from `spend_view_definitions.py` by
`scripts/render_spend_view_migration.py`; these tests fail when any surface
stops rendering from the authoritative module or when a definition edit missed
the regeneration step.
"""

from pathlib import Path

import pytest

from litellm.proxy.db.spend_view_definitions import (
    SPEND_VIEW_DDL,
    SPEND_VIEW_NAMES,
    SpendViewDefinition,
    spend_view_ddl,
    spend_view_names,
)

REPO_ROOT: Path = Path(__file__).resolve().parents[4]
MIGRATIONS_DIR: Path = REPO_ROOT / "litellm-proxy-extras" / "litellm_proxy_extras" / "migrations"
MIGRATION_PATH: Path = MIGRATIONS_DIR / "20261224130000_spend_view_model_rollup_replace" / "migration.sql"
HISTORICAL_MIGRATION_PATH: Path = MIGRATIONS_DIR / "20261223120000_spend_view_model_rollup" / "migration.sql"

from scripts.render_spend_view_migration import (  # noqa: E402
    MIGRATION_PATH as RENDERER_MIGRATION_PATH,
)
from scripts.render_spend_view_migration import (  # noqa: E402
    render_migration_sql,
)

EXPECTED_VIEWS: frozenset[str] = frozenset(
    {
        "MonthlyGlobalSpend",
        "Last30dKeysBySpend",
        "Last30dModelsBySpend",
        "MonthlyGlobalSpendPerKey",
        "MonthlyGlobalSpendPerUserPerKey",
        "DailyTagSpend",
        "Last30dTopEndUsersSpend",
    }
)


def test_the_seven_spend_views_are_exactly_the_expected_set():
    assert set(spend_view_names()) == EXPECTED_VIEWS
    assert len(SPEND_VIEW_NAMES) == len(EXPECTED_VIEWS)


def test_unknown_view_name_raises_instead_of_inventing_ddl():
    with pytest.raises(KeyError):
        spend_view_ddl("LiteLLM_VerificationTokenView")


def test_daily_tag_and_end_users_views_are_the_only_drop_recreate_views():
    """Both the tag and end-user views changed their historical column contract, so
    they may need a drop/recreate when the legacy shape is incompatible; every
    other view has a stable column list."""
    drop_recreate = {name for name in SPEND_VIEW_NAMES if not SPEND_VIEW_DDL[name].allow_replace}
    assert drop_recreate == {"DailyTagSpend", "Last30dTopEndUsersSpend"}


def test_migration_file_matches_the_authoritative_definitions():
    """The shipped migration.sql must be exactly what the renderer produces today.

    Failing here means someone edited a view definition (or the migration) without
    rerunning `python scripts/render_spend_view_migration.py`.
    """
    assert MIGRATION_PATH.is_file(), f"missing migration: {MIGRATION_PATH}"
    on_disk: str = MIGRATION_PATH.read_text()
    assert on_disk == render_migration_sql()


def _view_block(rendered: str, name: str) -> str:
    block: str = rendered.split(f"    -- {name}: ", 1)[1]
    block = block.split("\n    -- ", 1)[0]
    return block.split("\nEND\n$$;", 1)[0]


def test_renderer_targets_only_the_new_superseding_migration():
    """The already-applied 20261223120000 migration is immutable; regeneration must
    write the new dated migration instead of rewriting history in place."""
    assert MIGRATION_PATH == RENDERER_MIGRATION_PATH
    assert MIGRATION_PATH.parent.name > HISTORICAL_MIGRATION_PATH.parent.name
    assert HISTORICAL_MIGRATION_PATH.is_file()


def test_historical_migration_keeps_its_pre_fix_absent_only_guard():
    """20261223120000 was already applied in environments, so its SQL must stay the
    pre-fix version whose DDL only runs when the view is absent."""
    historical: str = HISTORICAL_MIGRATION_PATH.read_text()
    assert historical != render_migration_sql()
    for name in SPEND_VIEW_NAMES:
        if not SPEND_VIEW_DDL[name].allow_replace:
            continue
        block: str = _view_block(historical, name)
        assert "    IF object_kind IS NULL THEN" in block
        assert "    ELSE\n" not in block


def test_migration_renders_every_view_and_no_others():
    rendered: str = render_migration_sql()
    for name in SPEND_VIEW_NAMES:
        definition: SpendViewDefinition = SPEND_VIEW_DDL[name]
        assert definition.ddl.strip() in rendered, f"{name} DDL missing from the migration"
    assert 'CREATE VIEW "LiteLLM_VerificationTokenView"' not in rendered


def test_every_replaceable_view_declares_create_or_replace_view():
    """Any view marked allow_replace must be replaceable in place on a database
    where an earlier migration already created the same-owner copy."""
    for name in SPEND_VIEW_NAMES:
        definition: SpendViewDefinition = SPEND_VIEW_DDL[name]
        if not definition.allow_replace:
            continue
        assert definition.ddl.strip().startswith(f'CREATE OR REPLACE VIEW "{name}"'), (
            f"{name} is marked allow_replace but its DDL cannot replace an existing view"
        )


def test_migration_runs_replace_ddl_for_existing_same_owner_views():
    """An existing same-owner view has object_kind='v' and object_owner=current_user,
    so the refusal guards must fall through and run the replacement DDL once."""
    rendered: str = render_migration_sql()
    for name in SPEND_VIEW_NAMES:
        definition: SpendViewDefinition = SPEND_VIEW_DDL[name]
        if not definition.allow_replace:
            continue
        ddl: str = definition.ddl.strip()
        block: str = _view_block(rendered, name)
        assert block.count(ddl) == 1, f"{name} must run its DDL exactly once"
        assert "object_kind IS NOT NULL AND object_kind <> 'v'" in block
        assert "object_owner IS NOT NULL AND object_owner <> current_role" in block
        assert "refusing to borrow another owner" in block
        assert block.index("refusing to borrow another owner") < block.index(ddl)
        assert block.endswith(ddl), f"{name} DDL must run unconditionally after the guards"
        assert "DROP VIEW" not in block, f"{name} must never be dropped while its column shape is compatible"


def test_drop_recreate_is_conditional_on_incompatible_column_shape():
    """DailyTagSpend is first replaced in place so compatible shapes keep their OID,
    ACL grants, comments, and dependents. Only PostgreSQL's incompatible-shape error
    (invalid_table_definition) falls back to dropping and recreating it, after both
    ownership refusal guards have already passed."""
    rendered: str = render_migration_sql()
    for name in SPEND_VIEW_NAMES:
        definition: SpendViewDefinition = SPEND_VIEW_DDL[name]
        block: str = _view_block(rendered, name)
        ddl: str = definition.ddl.strip()
        if definition.allow_replace:
            continue
        drop: str = f'DROP VIEW "{name}";'
        exception: str = "    EXCEPTION WHEN invalid_table_definition THEN"
        begin: str = "    BEGIN\n"
        assert block.count(drop) == 1
        assert block.count(ddl) == 2, f"{name} must attempt replacement once, then retry after a drop"
        assert "refusing to borrow another owner" in block[: block.index(begin)]
        first_attempt: int = block.index(ddl)
        second_attempt: int = block.index(ddl, first_attempt + len(ddl))
        assert block.index(begin) < first_attempt
        assert first_attempt < block.index(exception) < block.index(drop) < second_attempt
        assert block.endswith("    END;")


def test_migration_refuses_instead_of_borrowing_ownership():
    """The guarded block must fail-closed on foreign owners and non-view objects.

    These assertions pin the refusal semantics: the DO block compares the recorded
    owner against current_user and raises; it never SET ROLE and never repairs.
    """
    rendered: str = render_migration_sql()
    executable_lines: list[str] = [line for line in rendered.splitlines() if not line.lstrip().startswith("--")]
    import re

    assert not any(re.search(r"\bSET\s+ROLE\b", line) for line in executable_lines)
    assert "refusing to borrow another owner" in rendered
    assert "expected a view (relkind v)" in rendered
    assert "ALTER VIEW" not in rendered
    # The refusal message must name the operator path, so the on-call fixes the
    # environment instead of hunting through migration source.
    assert "spend-view-legacy-repair" in rendered


def test_migration_sets_bounded_locks_and_no_row_writes():
    rendered: str = render_migration_sql()
    assert "SET LOCAL lock_timeout" in rendered
    assert "SET LOCAL idle_in_transaction_session_timeout" in rendered
    forbidden = ("UPDATE ", "DELETE FROM", "INSERT INTO", "MERGE ")
    upper: str = rendered.upper()
    for statement in forbidden:
        assert statement not in upper, f"row-rewrite statement {statement!r} must never appear in the migration"


def test_last30d_models_by_spend_reads_the_rollup_with_the_same_30_day_window_and_columns():
    """The model view must aggregate the daily rollup, keep its two output columns,
    and use the calendar-date counterpart of the raw 30-day predicate."""
    models: str = spend_view_ddl("Last30dModelsBySpend")
    assert '"LiteLLM_DailyModelUsage"' in models
    assert '"LiteLLM_SpendLogs"' not in models
    assert 'SUM("spend") AS total_spend' in models
    assert "AND \"model\" != ''" in models
    assert "\"date\" >= TO_CHAR(CURRENT_DATE - INTERVAL '30 days', 'YYYY-MM-DD')" in models
    assert "ORDER BY\ntotal_spend DESC" in models


def test_last30d_keys_by_spend_keeps_its_raw_30_day_predicate():
    """The keys view still reads raw spend logs until daily key rollup completeness is resolved."""
    keys: str = spend_view_ddl("Last30dKeysBySpend")
    assert '"LiteLLM_SpendLogs"' in keys
    assert "CURRENT_DATE - INTERVAL '30 days'" in keys


def test_daily_tag_spend_contract_has_four_columns():
    ddl: str = spend_view_ddl("DailyTagSpend")
    for column in ("individual_request_tag", "spend_date", "log_count", "total_spend"):
        assert column in ddl
