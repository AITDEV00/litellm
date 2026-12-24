"""An in-memory LiteLLM_UserTable that answers the queries the sign-in user lookup makes."""

import json
import re
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Final

from prisma.errors import (
    FieldNotFoundError,
    MissingRequiredValueError,
    RecordNotFoundError,
    UniqueViolationError,
)

from litellm.proxy._types import LiteLLM_UserTable

_ILIKE_TOKEN: Final = re.compile(r"\\(.)|(%)|(_)|(.)", re.DOTALL)
_JSON_COLUMNS: Final = frozenset({"metadata", "model_spend", "model_max_budget"})
_MODEL_COLUMNS: Final = frozenset(LiteLLM_UserTable.model_fields)
_RELATION_COLUMNS: Final = frozenset({"organization_memberships", "object_permission"})
_SCALAR_COLUMNS: Final = _MODEL_COLUMNS - _RELATION_COLUMNS


def _ilike_piece(escaped: str, percent: str, underscore: str, char: str) -> str:
    if escaped:
        return re.escape(escaped)
    if percent:
        return ".*"
    if underscore:
        return "."
    return re.escape(char)


def _ilike(value: str, pattern: str) -> bool:
    """Postgres ILIKE, which Prisma uses for an insensitive `equals`: `%` and `_` are wildcards, `\\` escapes."""
    regex: Final = "".join(_ilike_piece(*token) for token in _ILIKE_TOKEN.findall(pattern))
    return re.fullmatch(regex, value, flags=re.IGNORECASE | re.DOTALL) is not None


def _holds(value: object, condition: object) -> bool:
    if isinstance(condition, Mapping) and "equals" in condition:
        wanted: Final = str(condition["equals"])
        if not isinstance(value, str):
            return False
        return _ilike(value, wanted) if condition.get("mode") == "insensitive" else value == wanted
    if isinstance(condition, Mapping) and "not" in condition:
        return value != condition["not"]
    return value == condition


def _matches(row: LiteLLM_UserTable, where: Mapping[str, object]) -> bool:
    return all(_holds(getattr(row, field), condition) for field, condition in where.items())


def _field_not_found(message: str) -> FieldNotFoundError:
    return FieldNotFoundError({}, message=message)


def _validate_where(where: Mapping[str, object]) -> None:
    unknown: Final = tuple(sorted(field for field in where if field not in _SCALAR_COLUMNS))
    if unknown:
        raise _field_not_found(f"Unknown filter field(s) {', '.join(unknown)} on LiteLLM_UserTable")


def _model_values(data: Mapping[str, object]) -> dict[str, object]:
    unknown: Final = tuple(sorted(column for column in data if column not in _MODEL_COLUMNS))
    if unknown:
        raise _field_not_found(f"Unknown field(s) {', '.join(unknown)} on LiteLLM_UserTable")
    relations: Final = tuple(sorted(column for column in data if column in _RELATION_COLUMNS))
    if relations:
        raise _field_not_found(f"Relation field(s) {', '.join(relations)} cannot be written directly")
    return {
        column: json.loads(value) if column in _JSON_COLUMNS and isinstance(value, str) else value
        for column, value in data.items()
    }


def _merged_row(row: LiteLLM_UserTable, values: Mapping[str, object]) -> LiteLLM_UserTable:
    current: Final = {column: getattr(row, column) for column in LiteLLM_UserTable.model_fields}
    return LiteLLM_UserTable.model_validate({**current, **values})


def _new_row(values: Mapping[str, object]) -> LiteLLM_UserTable:
    if "user_id" not in values:
        raise MissingRequiredValueError({}, message="user_id is required to create a LiteLLM_UserTable row")
    return LiteLLM_UserTable.model_validate({"organization_memberships": [], **values})


def _require_unique(rows: Sequence[LiteLLM_UserTable]) -> None:
    ids: Final = tuple(row.user_id for row in rows)
    sso_ids: Final = tuple(row.sso_user_id for row in rows if row.sso_user_id is not None)
    if len(ids) != len(frozenset(ids)):
        raise UniqueViolationError({"user_facing_error": {"meta": {"target": ["user_id"]}}})
    if len(sso_ids) != len(frozenset(sso_ids)):
        raise UniqueViolationError({"user_facing_error": {"meta": {"target": ["sso_user_id"]}}})


class UserTable:
    def __init__(self, *rows: LiteLLM_UserTable) -> None:
        self.rows = list(rows)
        self.first_lookups: list[Mapping[str, object]] = []

    def row(self, user_id: str) -> LiteLLM_UserTable:
        return next(r for r in self.rows if r.user_id == user_id)

    def with_email(self, email: str) -> list[str]:
        return [r.user_id for r in self.rows if (r.user_email or "").casefold() == email.casefold()]

    async def find_unique(self, where: Mapping[str, object], include: object = None) -> LiteLLM_UserTable | None:
        _validate_where(where)
        return next((r for r in self.rows if _matches(r, where)), None)

    async def find_first(self, where: Mapping[str, object], include: object = None) -> LiteLLM_UserTable | None:
        _validate_where(where)
        self.first_lookups.append(where)
        return next((r for r in self.rows if _matches(r, where)), None)

    def _replace(self, row: LiteLLM_UserTable, values: Mapping[str, object]) -> LiteLLM_UserTable:
        updated: Final = _merged_row(row, values)
        _require_unique(tuple(updated if candidate is row else candidate for candidate in self.rows))
        self.rows[self.rows.index(row)] = updated
        return updated

    async def update(self, where: Mapping[str, object], data: Mapping[str, object]) -> LiteLLM_UserTable:
        _validate_where(where)
        values: Final = _model_values(data)
        row: Final = await self.find_unique(where)
        if row is None:
            raise RecordNotFoundError(
                {"user_facing_error": {"error_code": "P2025", "message": f"No LiteLLM_UserTable row matches {where}"}}
            )
        return self._replace(row, values)

    async def update_many(self, where: Mapping[str, object], data: Mapping[str, object]) -> int:
        _validate_where(where)
        values: Final = _model_values(data)
        matched_indices: Final = frozenset(index for index, row in enumerate(self.rows) if _matches(row, where))
        changed: Final = tuple(
            _merged_row(row, values) if index in matched_indices else row for index, row in enumerate(self.rows)
        )
        _require_unique(changed)
        for index in matched_indices:
            self.rows[index] = changed[index]
        return len(matched_indices)

    async def count(self, where: Mapping[str, object] | None = None) -> int:
        _validate_where(where or {})
        return sum(1 for r in self.rows if _matches(r, where or {}))

    async def upsert(
        self, where: Mapping[str, object], data: Mapping[str, object], include: object = None
    ) -> LiteLLM_UserTable:
        create_data: Final = data.get("create")
        if not isinstance(create_data, Mapping):
            raise MissingRequiredValueError({}, message="upsert requires create data")
        update_data: Final = data.get("update")
        if not isinstance(update_data, Mapping):
            raise MissingRequiredValueError({}, message="upsert requires update data")
        create_values: Final = _model_values(create_data)
        update_values: Final = _model_values(update_data)
        candidate: Final = _new_row(create_values)
        _validate_where(where)
        existing: Final = await self.find_unique(where)
        if existing is not None:
            return self._replace(existing, update_values)
        _require_unique((*self.rows, candidate))
        self.rows.append(candidate)
        return candidate

    async def create(self, data: Mapping[str, object], include: object = None) -> LiteLLM_UserTable:
        row: Final = _new_row(_model_values(data))
        _require_unique((*self.rows, row))
        self.rows.append(row)
        return row


class UserTableView:
    """One Prisma database handle over the shared rows, recording the operations it served."""

    def __init__(self, table: UserTable) -> None:
        self._table: Final = table
        self.calls: Final[list[tuple[str, Mapping[str, object] | None]]] = []

    def _record(self, operation: str, where: Mapping[str, object] | None = None) -> None:
        self.calls.append((operation, where))

    async def find_unique(self, where: Mapping[str, object], include: object = None) -> LiteLLM_UserTable | None:
        self._record("find_unique", where)
        return await self._table.find_unique(where, include)

    async def find_first(self, where: Mapping[str, object], include: object = None) -> LiteLLM_UserTable | None:
        self._record("find_first", where)
        return await self._table.find_first(where, include)

    async def update(self, where: Mapping[str, object], data: Mapping[str, object]) -> LiteLLM_UserTable | None:
        self._record("update", where)
        return await self._table.update(where, data)

    async def update_many(self, where: Mapping[str, object], data: Mapping[str, object]) -> int:
        self._record("update_many", where)
        return await self._table.update_many(where, data)

    async def count(self, where: Mapping[str, object] | None = None) -> int:
        self._record("count", where)
        return await self._table.count(where)

    async def upsert(
        self, where: Mapping[str, object], data: Mapping[str, object], include: object = None
    ) -> LiteLLM_UserTable:
        self._record("upsert", where)
        return await self._table.upsert(where, data, include)

    async def create(self, data: Mapping[str, object], include: object = None) -> LiteLLM_UserTable:
        self._record("create", None)
        return await self._table.create(data, include)


def user_row(user_id: str, email: str | None, sso_user_id: str | None = None) -> LiteLLM_UserTable:
    return LiteLLM_UserTable(
        user_id=user_id,
        user_email=email,
        sso_user_id=sso_user_id,
        user_role="internal_user",
        organization_memberships=[],
    )


def prisma_over(table: UserTable) -> SimpleNamespace:
    reader: Final = SimpleNamespace(litellm_usertable=UserTableView(table))
    writer: Final = SimpleNamespace(litellm_usertable=UserTableView(table))

    async def insert_data(data: Mapping[str, object], table_name: str, **_: object) -> LiteLLM_UserTable:
        assert table_name == "user"
        return await writer.litellm_usertable.create(data)

    return SimpleNamespace(db=reader, writer_db=writer, insert_data=insert_data, jsonify_object=dict)
