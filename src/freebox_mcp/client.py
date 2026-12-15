"""Minimal async client for the Freebox OS REST API (app pairing + sessions)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

APP_ID = "freebox-mcp"
APP_NAME = "Freebox MCP (assistant IA)"
APP_VERSION = "0.1.0"

# Errors meaning "the session is gone, log in again".
SESSION_ERRORS = {"auth_required", "invalid_session"}


class FreeboxError(Exception):
    """An API call failed. `code` is the Freebox error_code when there is one."""

    def __init__(self, message: str, code: str | None = None, payload: Any = None):
        super().__init__(message)
        self.code = code
        self.payload = payload


def home_dir() -> Path:
    return Path(os.environ.get("FREEBOX_MCP_HOME") or Path.home() / ".freebox-mcp")


@dataclass
class TokenStore:
    """Persists the app token (a secret) and pending pairing state."""

    path: Path = field(default_factory=lambda: home_dir() / "token.json")

    def load(self) -> dict[str, Any]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}

    def save(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass


def normalize_path(path: str) -> str:
    """Accept 'fw/redir/', '/fw/redir/' or '/api/v8/fw/redir/' and return 'fw/redir/'."""
    p = path.strip()
    p = re.sub(r"^https?://[^/]+", "", p)
    p = re.sub(r"^/?api/(v\d+|latest)/", "", p)
    p = p.lstrip("/")
    if not p or ".." in p.split("/"):
        raise FreeboxError(f"Chemin invalide : {path!r}")
    return p


class FreeboxClient:
    def __init__(
        self,
        base_url: str | None = None,
        store: TokenStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        ca_file: str | None = None,
    ):
        self.base_url = (base_url or os.environ.get("FREEBOX_URL") or "http://mafreebox.freebox.fr").rstrip("/")
        self.store = store or TokenStore()
        verify: Any = ca_file or os.environ.get("FREEBOX_CA_FILE") or True
        self._http = httpx.AsyncClient(base_url=self.base_url, timeout=30.0, transport=transport, verify=verify)
        self._api_info: dict[str, Any] | None = None
        self._session_token: str | None = None
        self.permissions: dict[str, bool] = {}
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---- discovery -------------------------------------------------------

    async def api_info(self) -> dict[str, Any]:
        if self._api_info is None:
            r = await self._http.get("/api_version")
            r.raise_for_status()
            self._api_info = r.json()
        return self._api_info

    async def api_prefix(self) -> str:
        info = await self.api_info()
        major = str(info.get("api_version", "8")).split(".")[0]
        base = info.get("api_base_url", "/api/").rstrip("/")
        return f"{base}/v{major}/"

    # ---- low level -------------------------------------------------------

    async def _raw(self, method: str, path: str, body: Any = None, params: dict | None = None,
                   auth: bool = True) -> Any:
        url = await self.api_prefix() + path
        headers = {}
        if auth and self._session_token:
            headers["X-Fbx-App-Auth"] = self._session_token
        kwargs: dict[str, Any] = {"headers": headers, "params": params}
        if body is not None:
            kwargs["json"] = body
        r = await self._http.request(method, url, **kwargs)
        ctype = r.headers.get("content-type", "")
        if "json" not in ctype:
            if r.status_code >= 400:
                raise FreeboxError(f"HTTP {r.status_code} sur {method} {path}", code=f"http_{r.status_code}")
            return {"_binary": True, "content_type": ctype, "size": len(r.content)}
        data = r.json()
        if not data.get("success", False):
            code = data.get("error_code")
            msg = data.get("msg") or f"HTTP {r.status_code}"
            if code == "insufficient_rights":
                missing = data.get("missing_right")
                msg += (
                    f" (droit manquant : {missing})" if missing else ""
                ) + ". Active ce droit dans Freebox OS > Paramètres > Gestion des accès > Applications."
            raise FreeboxError(f"{method} {path} : {msg}", code=code, payload=data)
        return data.get("result")

    # ---- pairing ---------------------------------------------------------

    async def start_pairing(self) -> dict[str, Any]:
        info = await self.api_info()
        result = await self._raw("POST", "login/authorize/", {
            "app_id": APP_ID,
            "app_name": APP_NAME,
            "app_version": APP_VERSION,
            "device_name": socket.gethostname()[:30] or "PC",
        }, auth=False)
        data = {
            "app_token": result["app_token"],
            "track_id": result["track_id"],
            "status": "pending",
            "uid": info.get("uid"),
            "requested_at": time.time(),
        }
        self.store.save(data)
        return data

    async def pairing_status(self) -> str:
        data = self.store.load()
        if not data.get("track_id"):
            return "none"
        result = await self._raw("GET", f"login/authorize/{data['track_id']}", auth=False)
        status = result.get("status", "unknown")
        if status != data.get("status"):
            data["status"] = status
            self.store.save(data)
        return status

    def is_paired(self) -> bool:
        data = self.store.load()
        return bool(data.get("app_token")) and data.get("status") == "granted"

    # ---- session ---------------------------------------------------------

    async def _login(self) -> None:
        data = self.store.load()
        if not data.get("app_token"):
            raise FreeboxError("Pas encore associé à la box : appelle l'outil freebox_pair.", code="not_paired")
        if data.get("status") != "granted":
            raise FreeboxError(
                f"Association non validée (statut : {data.get('status')}). Appelle freebox_pair.",
                code="not_paired",
            )
        info = await self.api_info()
        if data.get("uid") and info.get("uid") and data["uid"] != info["uid"]:
            raise FreeboxError("La box qui répond n'est pas celle qui a été associée (uid différent).",
                               code="uid_mismatch")
        challenge = (await self._raw("GET", "login/", auth=False))["challenge"]
        password = hmac.new(data["app_token"].encode(), challenge.encode(), hashlib.sha1).hexdigest()
        result = await self._raw("POST", "login/session/", {"app_id": APP_ID, "password": password}, auth=False)
        self._session_token = result["session_token"]
        self.permissions = result.get("permissions", {}) or {}

    async def ensure_session(self) -> None:
        async with self._lock:
            if not self._session_token:
                await self._login()

    async def request(self, method: str, path: str, body: Any = None, params: dict | None = None) -> Any:
        """Authenticated call. Re-opens the session once if it expired."""
        method = method.upper()
        path = normalize_path(path)
        await self.ensure_session()
        try:
            return await self._raw(method, path, body, params)
        except FreeboxError as e:
            if e.code not in SESSION_ERRORS:
                raise
            async with self._lock:
                self._session_token = None
                await self._login()
            return await self._raw(method, path, body, params)

    async def get(self, path: str, params: dict | None = None) -> Any:
        return await self.request("GET", path, params=params)

    async def fetch_doc_html(self) -> str:
        r = await self._http.get("/doc/index.html")
        r.raise_for_status()
        return r.text
