"""Offline checks for remote configuration and access control."""
from __future__ import annotations

import asyncio
import importlib
from unittest.mock import AsyncMock

import pytest
from fastmcp import Client, settings
from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from starlette.testclient import TestClient

from remote_config import RemoteConfig, OwnerGitHubTokenVerifier, _is_chatgpt_callback

ENV = {
    "MERCARI_PUBLIC_BASE_URL": "https://example.up.railway.app",
    "MERCARI_GITHUB_CLIENT_ID": "test-client-id",
    "MERCARI_GITHUB_CLIENT_SECRET": "test-client-secret",
    "MERCARI_GITHUB_ALLOWED_USER_ID": "12345",
    "MERCARI_OAUTH_SIGNING_KEY": "x" * 48,
    "PORT": "8080",
}


@pytest.mark.parametrize("name", [*ENV.keys()][:-1])
def test_missing_config_fails_closed(name):
    env = dict(ENV)
    del env[name]
    with pytest.raises(ValueError, match=name):
        RemoteConfig.from_env(env)


@pytest.mark.parametrize("value", ["http://example.com", "https://example.com/mcp", "https://a:b@example.com", "https://example.com?x=1"])
def test_https_origin_required(value):
    with pytest.raises(ValueError, match="MERCARI_PUBLIC_BASE_URL"):
        RemoteConfig.from_env(dict(ENV, MERCARI_PUBLIC_BASE_URL=value))


@pytest.mark.parametrize("uri", [
    "https://chatgpt.com.evil.example/connector/oauth/test",
    "https://chatgpt.com/connector/oauth/test/extra",
    "https://chatgpt.com/connector/oauth/test?redirect=evil",
    "http://chatgpt.com/connector_platform_oauth_redirect",
])
def test_reject_non_chatgpt_callback(uri):
    assert not _is_chatgpt_callback(uri)


def test_railway_must_have_volume():
    with pytest.raises(ValueError, match="RAILWAY_VOLUME_MOUNT_PATH"):
        RemoteConfig.from_env(dict(ENV, RAILWAY_ENVIRONMENT="production"))


@pytest.mark.parametrize("user_id,allowed", [("12345", True), ("54321", False), (None, False)])
def test_owner_token_verifier(monkeypatch, user_id, allowed):
    token = AccessToken(token="test", client_id="test", scopes=["read:user"],
                        claims=({"sub": user_id} if user_id else {}))
    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", AsyncMock(return_value=token))
    verified = asyncio.run(OwnerGitHubTokenVerifier("12345").verify_token("test"))
    assert (verified is not None) is allowed


def test_invalid_token_is_denied(monkeypatch):
    monkeypatch.setattr(GitHubTokenVerifier, "verify_token", AsyncMock(return_value=None))
    assert asyncio.run(OwnerGitHubTokenVerifier("12345").verify_token("invalid")) is None


def test_http_rejects_unauthenticated_mcp_requests(monkeypatch, tmp_path):
    import server
    with monkeypatch.context() as m:
        m.setattr(settings, "home", tmp_path / "oauth")
        for key, value in ENV.items():
            m.setenv(key, value)
        m.setenv("MERCARI_MCP_TRANSPORT", "http")
        importlib.reload(server)
        with TestClient(server.mcp.http_app(path="/mcp", stateless_http=True, json_response=True)) as c:
            assert c.get("/healthz").status_code == 200
            response = c.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Accept": "application/json, text/event-stream"},
            )
            assert response.status_code == 401
            assert "bearer" in response.headers.get("www-authenticate", "").lower()
            resource = c.get("/.well-known/oauth-protected-resource/mcp")
            assert resource.status_code == 200
            assert resource.json()["resource"] == ENV["MERCARI_PUBLIC_BASE_URL"] + "/mcp"
            auth_metadata = c.get("/.well-known/oauth-authorization-server").json()
            assert "S256" in auth_metadata["code_challenge_methods_supported"]
            assert auth_metadata["registration_endpoint"].endswith("/register")
            registration = {
                "client_name": "Test", "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"], "token_endpoint_auth_method": "none",
            }
            assert c.post("/register", json={
                **registration, "redirect_uris": ["https://chatgpt.com/connector/oauth/test"]
            }).status_code == 201
            registered = c.post("/register", json={
                **registration, "redirect_uris": ["https://chatgpt.com/connector_platform_oauth_redirect"]
            })
            assert registered.status_code == 201
            client_id = registered.json()["client_id"]
            request = c.get("/authorize", params={
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": "https://chatgpt.com/connector_platform_oauth_redirect",
                "code_challenge": "a" * 43,
                "code_challenge_method": "S256",
                "scope": "read:user",
                "resource": ENV["MERCARI_PUBLIC_BASE_URL"] + "/mcp",
                "state": "test-state",
            }, follow_redirects=False)
            assert request.status_code in (302, 303, 307)
            assert "/consent" in request.headers["location"]
            assert c.post("/register", json={
                **registration, "redirect_uris": ["https://attacker.example/callback"]
            }).status_code == 400
        # A new provider can recover registered clients after a restart.
        config = RemoteConfig.from_env()
        restarted = config.build_auth()
        assert asyncio.run(restarted.get_client(client_id)) is not None
    importlib.reload(server)


def test_stdio_preserves_all_tools(monkeypatch, tmp_path):
    import server
    monkeypatch.delenv("MERCARI_MCP_TRANSPORT", raising=False)
    monkeypatch.setenv("MERCARI_MCP_DATA_DIR", str(tmp_path))
    importlib.reload(server)

    async def run():
        async with Client(server.mcp) as c:
            tools = {t.name: t for t in await c.list_tools()}
            assert set(tools) == {
                "search_mercari_jp", "search_summary", "get_item_detail",
                "seller_check", "price_check", "watch_add", "watch_list",
                "watch_remove", "watch_check",
            }
            assert tools["search_mercari_jp"].annotations.readOnlyHint is True
            assert tools["watch_list"].annotations.readOnlyHint is True
            assert tools["watch_remove"].annotations.destructiveHint is True
            assert tools["watch_check"].annotations.readOnlyHint is False
            out = await c.call_tool("watch_list", {})
            assert not out.is_error

    asyncio.run(run())
