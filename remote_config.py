"""Fail-closed OAuth configuration for the private, single-owner HTTP MCP."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping
from urllib.parse import urlsplit

from fastmcp.server.auth.auth import AccessToken
from fastmcp.server.auth.oauth_proxy import OAuthProxy
from fastmcp.server.auth.providers.github import GitHubTokenVerifier
from mcp.server.auth.provider import AuthorizationParams, AuthorizeError, RegistrationError
from mcp.shared.auth import OAuthClientInformationFull


_CHATGPT_REDIRECTS = [
    "https://chatgpt.com/connector_platform_oauth_redirect",
    "https://chatgpt.com/connector/oauth/*",
]


def _is_chatgpt_callback(uri: str) -> bool:
    url = urlsplit(uri)
    return (
        url.scheme == "https" and url.netloc == "chatgpt.com"
        and not url.query and not url.fragment
        and (url.path == "/connector_platform_oauth_redirect"
             or re.fullmatch(r"/connector/oauth/[A-Za-z0-9_-]+", url.path) is not None)
    )


class ChatGPTOnlyOAuthProxy(OAuthProxy):
    """Enforce downstream redirect restrictions at registration and authorization.

    FastMCP's proxy pattern validation can fall back to registered redirects,
    so setting allowed_client_redirect_uris alone is not a strict allowlist.
    """

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not client_info.redirect_uris or not all(
            _is_chatgpt_callback(str(uri)) for uri in client_info.redirect_uris
        ):
            raise RegistrationError("invalid_redirect_uri", "Only ChatGPT OAuth callbacks are allowed")
        await super().register_client(client_info)

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        redirect_uri = str(params.redirect_uri)
        registered = {str(uri) for uri in client.redirect_uris or []}
        if not _is_chatgpt_callback(redirect_uri) or redirect_uri not in registered:
            raise AuthorizeError("invalid_request", "Redirect URI must match the registered ChatGPT callback")
        return await super().authorize(client, params)


class OwnerGitHubTokenVerifier(GitHubTokenVerifier):
    """Validate the upstream token and authorize only the configured GitHub ID."""

    def __init__(self, owner_id: str):
        super().__init__(required_scopes=["read:user"])
        self.owner_id = owner_id

    async def verify_token(self, token: str) -> AccessToken | None:
        verified = await super().verify_token(token)
        if verified is None or (verified.claims or {}).get("sub") != self.owner_id:
            return None
        return verified


@dataclass(frozen=True)
class RemoteConfig:
    base_url: str
    client_id: str
    client_secret: str = field(repr=False)
    owner_id: str
    signing_key: str = field(repr=False)
    port: int = 8080

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> RemoteConfig:
        env = os.environ if env is None else env

        def required(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise ValueError(f"{name} is required in HTTP mode")
            return value

        base_url = required("MERCARI_PUBLIC_BASE_URL").rstrip("/")
        url = urlsplit(base_url)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.path or url.query or url.fragment):
            raise ValueError("MERCARI_PUBLIC_BASE_URL must be an HTTPS origin without /mcp")
        client_id = required("MERCARI_GITHUB_CLIENT_ID")
        client_secret = required("MERCARI_GITHUB_CLIENT_SECRET")
        owner_id = required("MERCARI_GITHUB_ALLOWED_USER_ID")
        if not owner_id.isascii() or not owner_id.isdecimal() or int(owner_id) < 1:
            raise ValueError("MERCARI_GITHUB_ALLOWED_USER_ID must be a positive numeric GitHub user ID")
        signing_key = required("MERCARI_OAUTH_SIGNING_KEY")
        if len(signing_key) < 32:
            raise ValueError("MERCARI_OAUTH_SIGNING_KEY must contain at least 32 characters")
        port = int(env.get("PORT", "8080"))
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be between 1 and 65535")
        if (env.get("RAILWAY_ENVIRONMENT") or env.get("RAILWAY_SERVICE_ID")) and env.get("RAILWAY_VOLUME_MOUNT_PATH") != "/data":
            raise ValueError("RAILWAY_VOLUME_MOUNT_PATH must be /data: attach a persistent volume before starting")
        return cls(base_url, client_id, client_secret, owner_id, signing_key, port)

    def build_auth(self) -> OAuthProxy:
        # FastMCP 2.14.7 encrypts its default DiskStore using a key derived
        # from the JWT signing key. FASTMCP_HOME is set to the mounted volume.
        return ChatGPTOnlyOAuthProxy(
            upstream_authorization_endpoint="https://github.com/login/oauth/authorize",
            upstream_token_endpoint="https://github.com/login/oauth/access_token",
            upstream_client_id=self.client_id,
            upstream_client_secret=self.client_secret,
            token_verifier=OwnerGitHubTokenVerifier(self.owner_id),
            base_url=self.base_url,
            issuer_url=self.base_url,
            allowed_client_redirect_uris=_CHATGPT_REDIRECTS,
            jwt_signing_key=self.signing_key,
            require_authorization_consent=True,
        )
