import json
import os
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode
from urllib.request import getproxies
import httpx

from i18n import tr

OAUTH_CONFIG_FILE = Path(__file__).resolve().parent / "oauth_config.json"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
SCOPES = [
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
]


def _load_oauth_credentials() -> Tuple[str, str]:
    client_id = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ANTIGRAVITY_OAUTH_CLIENT_SECRET", "").strip()
    if OAUTH_CONFIG_FILE.is_file():
        try:
            cfg = json.loads(OAUTH_CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                client_id = client_id or str(cfg.get("client_id") or "").strip()
                client_secret = client_secret or str(cfg.get("client_secret") or "").strip()
        except Exception:
            pass
    if (
        not client_id
        or not client_secret
        or client_id.startswith("YOUR_")
        or client_secret.startswith("YOUR_")
    ):
        raise RuntimeError(
            tr(
                "未配置 OAuth 凭据：请将 oauth_config.example.json 复制为 oauth_config.json 并填入 client_id 与 client_secret，"
                "或设置环境变量 ANTIGRAVITY_OAUTH_CLIENT_ID / ANTIGRAVITY_OAUTH_CLIENT_SECRET。",
                "OAuth credentials not configured: please copy oauth_config.example.json to oauth_config.json and fill in client_id & client_secret, "
                "or set ANTIGRAVITY_OAUTH_CLIENT_ID / ANTIGRAVITY_OAUTH_CLIENT_SECRET environment variables.",
            )
        )
    return client_id, client_secret


def create_async_client(timeout: float = 20.0) -> httpx.AsyncClient:
    """Create httpx.AsyncClient honoring HTTP/HTTPS proxies while avoiding
    httpx 0.24.x crashing on IPv6 entries like '::1' in NO_PROXY."""
    sys_proxies = getproxies()
    proxies: Dict[str, str] = {}
    for scheme in ("http", "https"):
        val = sys_proxies.get(scheme) or sys_proxies.get("all")
        if val:
            if "://" not in val:
                val = f"http://{val}"
            proxies[f"{scheme}://"] = val
    return httpx.AsyncClient(
        timeout=timeout,
        proxies=proxies or None,
        trust_env=False,
    )


def build_auth_url(redirect_uri: str, state: str) -> str:
    client_id, _ = _load_oauth_credentials()
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(params)}"


async def exchange_code_for_tokens(code: str, redirect_uri: str) -> Dict[str, Any]:
    client_id, client_secret = _load_oauth_credentials()
    async with create_async_client(timeout=20.0) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        resp.raise_for_status()
        return resp.json()


async def refresh_access_token(refresh_token: str) -> Dict[str, Any]:
    client_id, client_secret = _load_oauth_credentials()
    async with create_async_client(timeout=20.0) as client:
        resp = await client.post(
            TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
                "grant_type": "refresh_token",
            },
        )
        resp.raise_for_status()
        return resp.json()


async def fetch_user_email(access_token: str) -> Optional[str]:
    async with create_async_client(timeout=15.0) as client:
        resp = await client.get(
            USERINFO_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        return data.get("email")
