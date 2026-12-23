"""Fail when the rendered spend-view migration drifts from the authoritative definitions.

Usage::

    python scripts/check_rendered_spend_view_sql.py
"""

import sys
from pathlib import Path
from typing import Final

REPO_ROOT: Final = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from scripts.render_spend_view_migration import check_migration_sql  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(check_migration_sql())
