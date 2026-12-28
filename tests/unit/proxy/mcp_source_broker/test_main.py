import os
import urllib.parse
from typing import Final
from unittest.mock import patch

import pytest

from litellm.proxy.mcp_source_broker.main import (
    MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT,
    configure_broker_database_url,
)


def _query(url: str) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)


@pytest.fixture
def isolated_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(os, "environ", dict(os.environ))


def test_configure_broker_database_url_applies_limit_to_existing_url(
    isolated_environ: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.internal:5432/litellm?schema=public")
    monkeypatch.delenv("IAM_TOKEN_DB_AUTH", raising=False)
    monkeypatch.delenv("AZURE_POSTGRESQL_AUTH", raising=False)

    url: Final = configure_broker_database_url()

    assert urllib.parse.urlsplit(url).netloc == "u:p@db.internal:5432"
    assert urllib.parse.urlsplit(url).path == "/litellm"
    assert _query(url)["schema"] == ["public"]
    assert _query(url)["connection_limit"] == [str(MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT)]


def test_configure_broker_database_url_assembles_discrete_fields_with_limit(
    isolated_environ: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DATABASE_URL",
        "DIRECT_URL",
        "DATABASE_URL_READ_REPLICA",
        "DATABASE_HOST_READ_REPLICA",
        "IAM_TOKEN_DB_AUTH",
        "AZURE_POSTGRESQL_AUTH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DATABASE_HOST", "db.internal")
    monkeypatch.setenv("DATABASE_USER", "svc%40corp")
    monkeypatch.setenv("DATABASE_PASSWORD", "p@ss")
    monkeypatch.setenv("DATABASE_NAME", "litellm")
    monkeypatch.setenv("DATABASE_SCHEMA", "public")

    url: Final = configure_broker_database_url()

    parsed: Final = urllib.parse.urlsplit(url)
    assert parsed.hostname == "db.internal"
    assert parsed.path == "/litellm"
    assert _query(url)["schema"] == ["public"]
    assert _query(url)["connection_limit"] == [str(MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT)]
    assert parsed.password is not None and "p%40ss" in parsed.password


def test_configure_broker_database_url_preserves_minted_token_auth(
    isolated_environ: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("DATABASE_URL", "DATABASE_HOST", "DATABASE_USER", "DATABASE_NAME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("IAM_TOKEN_DB_AUTH", "true")
    monkeypatch.setenv("AZURE_POSTGRESQL_AUTH", "")
    monkeypatch.setenv("DATABASE_HOST", "writer.example.com")
    monkeypatch.setenv("DATABASE_USER", "litellm")
    monkeypatch.setenv("DATABASE_NAME", "litellm_db")

    with patch(
        "litellm.proxy.auth.rds_iam_token.generate_iam_auth_token",
        return_value="MINTED_TOKEN",
    ):
        url: Final = configure_broker_database_url()

    parsed: Final = urllib.parse.urlsplit(url)
    assert parsed.hostname == "writer.example.com"
    assert parsed.password == "MINTED_TOKEN"
    assert _query(url)["connection_limit"] == [str(MCP_SOURCE_BROKER_DATABASE_CONNECTION_LIMIT)]


def test_configure_broker_database_url_requires_a_database(
    isolated_environ: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "DATABASE_URL",
        "DATABASE_HOST",
        "DATABASE_USER",
        "DATABASE_NAME",
        "IAM_TOKEN_DB_AUTH",
        "AZURE_POSTGRESQL_AUTH",
    ):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(RuntimeError, match="database environment is not configured"):
        configure_broker_database_url()
