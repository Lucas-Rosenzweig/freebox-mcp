"""Offline tests against a fake Freebox (httpx.MockTransport)."""

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

from freebox_mcp import server
from freebox_mcp.client import FreeboxClient, TokenStore, normalize_path
from freebox_mcp.docs import DocIndex
from freebox_mcp.safety import Journal, classify

APP_TOKEN = "secret-app-token"


class FakeBox:
    def __init__(self):
        self.challenge = "chal-1"
        self.sessions = set()
        self.expire_next = False
        self.wifi = {"enabled": True, "power_saving": False}
        self.redirs = {}
        self.calls = []

    def ok(self, result=None):
        return httpx.Response(200, json={"success": True, "result": result})

    def fail(self, code, status=403):
        return httpx.Response(status, json={"success": False, "error_code": code, "msg": code})

    def handler(self, req: httpx.Request) -> httpx.Response:
        path, m = req.url.path, req.method
        self.calls.append((m, path))
        body = json.loads(req.content) if req.content else None
        if path == "/api_version":
            return httpx.Response(200, json={"api_version": "16.1", "api_base_url": "/api/", "uid": "box-1"})
        assert path.startswith("/api/v16/"), path
        p = path[len("/api/v16/"):]
        if p == "login/":
            return self.ok({"logged_in": False, "challenge": self.challenge})
        if p == "login/authorize/" and m == "POST":
            return self.ok({"app_token": APP_TOKEN, "track_id": 7})
        if p == "login/authorize/7":
            return self.ok({"status": "granted", "challenge": self.challenge})
        if p == "login/session/":
            expected = hmac.new(APP_TOKEN.encode(), self.challenge.encode(), hashlib.sha1).hexdigest()
            if body["password"] != expected:
                return self.fail("invalid_token")
            tok = f"sess-{len(self.sessions)}"
            self.sessions.add(tok)
            return self.ok({"session_token": tok, "permissions": {"settings": True}})
        if req.headers.get("X-Fbx-App-Auth") not in self.sessions:
            return self.fail("auth_required")
        if self.expire_next:
            self.expire_next = False
            self.sessions.clear()
            return self.fail("auth_required")
        if p == "wifi/config/":
            if m == "PUT":
                self.wifi.update(body)
            return self.ok(dict(self.wifi))
        if p == "fw/redir/" and m == "POST":
            rid = len(self.redirs) + 1
            self.redirs[rid] = {**body, "id": rid}
            return self.ok(self.redirs[rid])
        if p.startswith("fw/redir/") and m == "DELETE":
            self.redirs.pop(int(p.rsplit("/", 1)[1]))
            return self.ok()
        if p == "lcd/config/":
            return self.ok({"brightness": 50})
        return self.fail("invalid_request", 404)


@pytest.fixture
def box(tmp_path, monkeypatch):
    fake = FakeBox()
    c = FreeboxClient("http://fake", TokenStore(tmp_path / "token.json"), transport=httpx.MockTransport(fake.handler))
    monkeypatch.setattr(server, "_client", c)
    monkeypatch.setattr(server, "_journal", Journal(tmp_path / "journal"))
    return fake


def run(coro):
    return json.loads(asyncio.run(coro))


def test_normalize_path():
    assert normalize_path("/api/v8/fw/redir/") == "fw/redir/"
    assert normalize_path("wifi/config/") == "wifi/config/"
    with pytest.raises(Exception):
        normalize_path("../etc")


def test_classify():
    assert classify("PUT", "wifi/config/").sensitive
    assert classify("POST", "system/reboot/").sensitive
    assert classify("DELETE", "contact/1").sensitive
    assert not classify("PUT", "lcd/config/").sensitive
    assert not classify("PUT", "storage/disk/1/format/").allowed
    assert not classify("POST", "login/session/").allowed


def test_pair_then_read_with_session_renewal(box):
    assert run(server.freebox_pair(wait_seconds=0))["statut"] == "granted"
    assert run(server.freebox_get("wifi/config/")) == {"enabled": True, "power_saving": False}
    box.expire_next = True  # session expires: the client must log in again transparently
    assert run(server.freebox_get("/api/v8/wifi/config/"))["enabled"] is True


def test_sensitive_write_needs_confirm_and_can_be_undone(box):
    run(server.freebox_pair(wait_seconds=0))
    preview = run(server.freebox_write("PUT", "wifi/config/", {"enabled": False}))
    assert preview["appliqué"] is False and preview["confirmation_requise"]
    assert preview["changements"] == {"enabled": {"avant": True, "après": False}}
    assert box.wifi["enabled"] is True

    done = run(server.freebox_write("PUT", "wifi/config/", {"enabled": False}, confirm=True))
    assert done["appliqué"] and box.wifi["enabled"] is False

    undone = run(server.freebox_undo(done["journal_id"], confirm=True))
    assert undone["appliqué"] and box.wifi["enabled"] is True
    hist = run(server.freebox_history())["entrées"]
    assert hist[0]["undo_of"] == done["journal_id"]


def test_undo_post_deletes_created_object(box):
    run(server.freebox_pair(wait_seconds=0))
    created = run(server.freebox_write("POST", "fw/redir/", {"lan_port": 22}, confirm=True))
    assert 1 in box.redirs
    run(server.freebox_undo(created["journal_id"], confirm=True))
    assert box.redirs == {}


def test_non_sensitive_write_and_refusals(box):
    run(server.freebox_pair(wait_seconds=0))
    assert run(server.freebox_write("PUT", "lcd/config/", {"brightness": 50}))["appliqué"] is True
    assert "erreur" in run(server.freebox_write("PUT", "storage/disk/1/format/", {}, confirm=True))
    assert "erreur" in run(server.freebox_get("call/log/delete_all"))


def test_not_paired_error(box):
    res = run(server.freebox_get("wifi/config/"))
    assert res["code"] == "not_paired"


def test_doc_index():
    html = """<html><body><h1>Doc</h1><h6>Port Forwarding API</h6>
    <dl class="get"><dt id="get--api-v8-fw-redir-"><code>GET </code><code>/api/v8/fw/redir/</code></dt>
    <dd><p>list redirections</p></dd></dl>
    <h6>Wifi</h6><dl><dt id="put--api-v9-wifi-config-"><code>PUT </code><code>/api/v9/wifi/config/</code></dt></dl>
    <p>enabled boolean</p></body></html>"""
    d = DocIndex(html)
    eps = d.list_endpoints()
    assert any("GET    fw/redir/" in e for e in eps) and any("PUT    wifi/config/" in e for e in eps)
    assert "list redirections" in d.search("fw/redir")
    assert "Wifi" in d.search("enabled")
