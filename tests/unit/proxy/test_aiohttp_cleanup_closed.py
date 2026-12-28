import asyncio
from unittest.mock import MagicMock, patch

import pytest


def test_initialize_shared_aiohttp_session_sets_enable_cleanup_closed_when_needed(
    monkeypatch,
):
    from litellm.proxy import proxy_server as proxy_server_module

    connector_mock = MagicMock(name="connector")
    session_mock = MagicMock(name="session")
    monkeypatch.setattr(proxy_server_module, "AIOHTTP_NEEDS_CLEANUP_CLOSED", True)

    with patch("aiohttp.TCPConnector", return_value=connector_mock) as mock_tcp_connector:
        with patch("aiohttp.ClientSession", return_value=session_mock):
            asyncio.run(proxy_server_module._initialize_shared_aiohttp_session())

    assert mock_tcp_connector.call_args.kwargs["enable_cleanup_closed"] is True


def test_initialize_shared_aiohttp_session_omits_enable_cleanup_closed_when_not_needed(
    monkeypatch,
):
    from litellm.proxy import proxy_server as proxy_server_module

    connector_mock = MagicMock(name="connector")
    session_mock = MagicMock(name="session")
    monkeypatch.setattr(proxy_server_module, "AIOHTTP_NEEDS_CLEANUP_CLOSED", False)

    with patch("aiohttp.TCPConnector", return_value=connector_mock) as mock_tcp_connector:
        with patch("aiohttp.ClientSession", return_value=session_mock):
            asyncio.run(proxy_server_module._initialize_shared_aiohttp_session())

    assert "enable_cleanup_closed" not in mock_tcp_connector.call_args.kwargs


@pytest.mark.parametrize(("limit", "per_host"), [(640, 320), (0, 0)])
def test_shared_aiohttp_session_connector_limits(  # test-quality-ok: constructor kwargs are the contract
    monkeypatch: pytest.MonkeyPatch, limit: int, per_host: int
) -> None:
    from litellm.proxy import proxy_server as proxy_server_module

    connector_mock = MagicMock(name="connector")
    session_mock = MagicMock(name="session")
    monkeypatch.setattr(proxy_server_module, "AIOHTTP_NEEDS_CLEANUP_CLOSED", False)
    monkeypatch.setattr(proxy_server_module, "AIOHTTP_CONNECTOR_LIMIT", limit)
    monkeypatch.setattr(proxy_server_module, "AIOHTTP_CONNECTOR_LIMIT_PER_HOST", per_host)

    with (
        patch("aiohttp.TCPConnector", return_value=connector_mock) as mock_tcp_connector,
        patch("aiohttp.ClientSession", return_value=session_mock),
    ):
        asyncio.run(proxy_server_module._initialize_shared_aiohttp_session())

    assert mock_tcp_connector.call_args.kwargs["limit"] == limit
    assert mock_tcp_connector.call_args.kwargs["limit_per_host"] == per_host
