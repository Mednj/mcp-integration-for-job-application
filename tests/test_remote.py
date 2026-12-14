"""Remote mode: OAuth 2.1 sign-in with Job Watcher accounts, then tools over HTTP.

A fake Job Watcher API and the remote app run in one ASGI app, driven in-process.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import httpx
from conftest import EVENTS, PERFORMANCE, make_job, make_status
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from job_watcher_mcp.remote import build_remote_app

PUBLIC = "https://jw.example.com"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


class FakeJobWatcher:
    def __init__(self):
        self.sessions = {}
        self.logins = 0
        self.writes = 0

    async def login(self, request: Request):
        self.logins += 1
        body = await request.json()
        if body == {"username": "mohamed", "password": "right"}:
            token = secrets.token_hex(8)
            self.sessions[token] = "admin"
            return JSONResponse({"token": token, "user": {"id": 1, "role": "admin"}})
        return JSONResponse({"detail": "bad"}, status_code=401)

    async def api(self, request: Request):
        if request.method != "GET":
            self.writes += 1
        token = request.headers.get("authorization", "")[7:]
        if token not in self.sessions:
            return JSONResponse({"detail": "Sign in to continue"}, status_code=401)
        path = request.url.path
        return JSONResponse(
            {
                "/api/jobs": [
                    make_job("linkedin:1", "Stage DevOps Cloud", matched_searches=["DevOps"])
                ],
                "/api/status": make_status(),
                "/api/source-performance": PERFORMANCE,
                "/api/monitoring/events": EVENTS,
                "/api/auth/me": {"id": 1, "role": self.sessions[token]},
            }[path]
        )


@asynccontextmanager
async def make_env(tmp_path):
    fake = FakeJobWatcher()
    holder = {}
    remote = build_remote_app(
        PUBLIC,
        str(tmp_path / "mcp.sqlite3"),
        transport_factory=lambda: httpx.ASGITransport(app=holder["app"]),
    )
    app = Starlette(
        routes=[
            Route("/api/auth/login", fake.login, methods=["POST"]),
            Route("/api/{rest:path}", fake.api, methods=["GET", "POST"]),
            Mount("/", app=remote.app),
        ]
    )
    holder["app"] = app
    async with remote.lifespan():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=PUBLIC
        ) as http:
            yield http, fake, remote


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


async def register(http):
    response = await http.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


async def start_sign_in(http, client_id, challenge):
    response = await http.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st4te",
            "scope": "jobwatcher.read",
            "resource": f"{PUBLIC}/mcp",
        },
    )
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(f"{PUBLIC}/mcp/sign-in?request=")
    return parse_qs(urlsplit(location).query)["request"][0]


async def sign_in(http, *, password="right"):
    client_id = await register(http)
    verifier, challenge = pkce()
    request_id = await start_sign_in(http, client_id, challenge)
    page = await http.get("/mcp/sign-in", params={"request": request_id})
    assert page.status_code == 200
    assert "read-only" in page.text and "claude.ai" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    answer = await http.post(
        "/mcp/sign-in",
        data={
            "request": request_id,
            "username": "mohamed",
            "password": password,
            "decision": "allow",
        },
    )
    return client_id, verifier, answer


async def tokens(http):
    client_id, verifier, answer = await sign_in(http)
    assert answer.status_code == 302
    query = parse_qs(urlsplit(answer.headers["location"]).query)
    assert query["state"] == ["st4te"]
    response = await http.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            "resource": f"{PUBLIC}/mcp",
        },
    )
    assert response.status_code == 200, response.text
    return client_id, query["code"][0], response.json()


async def rpc(http, token, method, params=None, id=1):
    response = await http.post(
        "/mcp",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2025-06-18",
        },
        json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}},
    )
    return response


async def test_discovery_and_401_challenge(tmp_path):
    async with make_env(tmp_path) as env:
        http, _, _ = env
        unauthenticated = await http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert unauthenticated.status_code == 401
        challenge = unauthenticated.headers["www-authenticate"]
        pointer = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
        resource = (await http.get(urlsplit(pointer).path)).json()
        assert resource["resource"] == f"{PUBLIC}/mcp"
        assert resource["authorization_servers"][0].rstrip("/") == PUBLIC
        server = (await http.get("/.well-known/oauth-authorization-server")).json()
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert server["registration_endpoint"] == f"{PUBLIC}/register"


async def test_full_flow_then_tools_over_http(tmp_path):
    async with make_env(tmp_path) as env:
        http, fake, _ = env
        _, _, issued = await tokens(http)
        assert issued["token_type"] == "Bearer" and issued["refresh_token"]
        init = await rpc(
            http,
            issued["access_token"],
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        )
        assert init.status_code == 200, init.text
        assert init.headers["content-type"].startswith("application/json")
        listed = await rpc(http, issued["access_token"], "tools/list", id=2)
        assert {t["name"] for t in listed.json()["result"]["tools"]} >= {
            "search_jobs",
            "app_health",
        }
        called = await rpc(
            http,
            issued["access_token"],
            "tools/call",
            {"name": "search_jobs", "arguments": {"period": "all"}},
            id=3,
        )
        result = called.json()["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["jobs"][0]["key"] == "linkedin:1"
        health = await rpc(
            http,
            issued["access_token"],
            "tools/call",
            {"name": "app_health", "arguments": {}},
            id=4,
        )
        assert health.json()["result"]["structuredContent"]["overall"] == "healthy"
        # Signed in once; tools reuse the stored Job Watcher session and only read.
        assert fake.logins == 1 and fake.writes == 0


async def test_wrong_password_and_deny(tmp_path):
    async with make_env(tmp_path) as env:
        http, _, _ = env
        _, _, answer = await sign_in(http, password="wrong")
        assert answer.status_code == 401
        assert "incorrect" in answer.text
        client_id = await register(http)
        _, challenge = pkce()
        request_id = await start_sign_in(http, client_id, challenge)
        denied = await http.post("/mcp/sign-in", data={"request": request_id, "decision": "deny"})
        assert denied.status_code == 302
        assert "error=access_denied" in denied.headers["location"]
        again = await http.get("/mcp/sign-in", params={"request": request_id})
        assert again.status_code == 400  # a sign-in request is single-use


async def test_codes_are_single_use_and_pkce_is_enforced(tmp_path):
    async with make_env(tmp_path) as env:
        http, _, _ = env
        client_id, code, _ = await tokens(http)
        reuse = await http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": "x" * 50,
            },
        )
        assert reuse.status_code == 400
        client_id, verifier, answer = await sign_in(http)
        code = parse_qs(urlsplit(answer.headers["location"]).query)["code"][0]
        wrong = await http.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier[:-2] + "zz",
            },
        )
        assert wrong.status_code == 400


async def test_refresh_tokens_rotate(tmp_path):
    async with make_env(tmp_path) as env:
        http, _, _ = env
        client_id, _, issued = await tokens(http)
        refreshed = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": issued["refresh_token"],
                "client_id": client_id,
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        new = refreshed.json()
        assert new["refresh_token"] != issued["refresh_token"]
        old = await http.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": issued["refresh_token"],
                "client_id": client_id,
            },
        )
        assert old.status_code == 400 and old.json()["error"] == "invalid_grant"
        ok = await rpc(http, new["access_token"], "tools/list")
        assert ok.status_code == 200


async def test_expired_job_watcher_session_revokes_the_connection(tmp_path):
    async with make_env(tmp_path) as env:
        http, fake, _ = env
        _, _, issued = await tokens(http)
        fake.sessions.clear()  # e.g. the 30-day Job Watcher session ended
        called = await rpc(
            http, issued["access_token"], "tools/call", {"name": "list_searches", "arguments": {}}
        )
        result = called.json()["result"]
        assert result["isError"] is True
        assert "Reconnect the connector" in result["content"][0]["text"]
        after = await rpc(http, issued["access_token"], "tools/list")
        assert after.status_code == 401  # Claude is asked to sign in again


async def test_tokens_are_stored_hashed(tmp_path):
    async with make_env(tmp_path) as env:
        http, _, remote = env
        _, _, issued = await tokens(http)
        dump = "\n".join(str(tuple(r)) for r in remote.store.db.execute("SELECT * FROM grants"))
        assert issued["access_token"] not in dump and issued["refresh_token"] not in dump
        assert json.loads(
            remote.store.db.execute("SELECT scopes FROM grants WHERE kind='access'").fetchone()[0]
        ) == ["jobwatcher.read"]
