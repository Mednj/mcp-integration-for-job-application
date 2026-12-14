"""Remote mode: the same tools over Streamable HTTP, protected by OAuth 2.1.

Used when an MCP client that is not on the user's computer (claude.ai on the web
or the mobile apps) must reach Job Watcher. The flow:

1. Claude calls ``/mcp`` without a token and gets ``401`` with a pointer to the
   protected-resource metadata, which names this server as the authorization server.
2. Claude registers itself (Dynamic Client Registration) and opens ``/authorize``
   (PKCE S256). The SDK validates the request; :meth:`OAuthProvider.authorize`
   sends the browser to this module's sign-in page.
3. The user signs in with their **Job Watcher** username and password. They are
   checked by Job Watcher's own ``/api/auth/login`` (and its rate limit); the
   resulting Job Watcher session is kept server-side and never sent to Claude.
4. Claude receives an opaque access token (1 h) and a rotating refresh token
   (30 days, the life of a Job Watcher session). Every tool call then reads Job
   Watcher's API as that user, with GET requests only.

Everything is stored hashed in a small SQLite file next to Job Watcher's data,
so tokens survive redeployments.
"""

from __future__ import annotations

import hashlib
import html
import json
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.transport_security import TransportSecuritySettings
from mcp.shared.auth import OAuthClientInformationFull
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .client import JobWatcherClient
from .config import Settings
from .server import create_server

SCOPE = "jobwatcher.read"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 86400  # A Job Watcher session lasts 30 days.
CODE_TTL = 300
PENDING_TTL = 600
LOGIN_PATH = "/mcp/sign-in"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class TokenStore:
    """Clients, pending sign-ins, codes and tokens. Secrets are stored as SHA-256."""

    def __init__(self, path: str):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock, self.db:
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS clients(
                    client_id TEXT PRIMARY KEY, info TEXT NOT NULL, created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS pending(
                    id_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL, params TEXT NOT NULL,
                    expires_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS grants(
                    kind TEXT NOT NULL, token_hash TEXT NOT NULL, client_id TEXT NOT NULL,
                    session TEXT NOT NULL, role TEXT, scopes TEXT NOT NULL, resource TEXT,
                    data TEXT, expires_at REAL NOT NULL, PRIMARY KEY(kind, token_hash));
                CREATE INDEX IF NOT EXISTS grants_session ON grants(session);
                """
            )

    def _purge(self) -> None:
        now = time.time()
        self.db.execute("DELETE FROM pending WHERE expires_at<=?", (now,))
        self.db.execute("DELETE FROM grants WHERE expires_at<=?", (now,))

    # Clients (Dynamic Client Registration)
    def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.db.execute("SELECT info FROM clients WHERE client_id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    def save_client(self, client: OAuthClientInformationFull) -> None:
        with self.lock, self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO clients VALUES (?,?,?)",
                (client.client_id, client.model_dump_json(), time.time()),
            )

    # Sign-in requests waiting for the user
    def add_pending(self, client_id: str, params: AuthorizationParams) -> str:
        request_id = secrets.token_urlsafe(32)
        with self.lock, self.db:
            self._purge()
            self.db.execute(
                "INSERT INTO pending VALUES (?,?,?,?)",
                (_hash(request_id), client_id, params.model_dump_json(), time.time() + PENDING_TTL),
            )
        return request_id

    def get_pending(self, request_id: str) -> tuple[str, AuthorizationParams] | None:
        row = self.db.execute(
            "SELECT client_id, params FROM pending WHERE id_hash=? AND expires_at>?",
            (_hash(request_id), time.time()),
        ).fetchone()
        if not row:
            return None
        return row["client_id"], AuthorizationParams.model_validate_json(row["params"])

    def drop_pending(self, request_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM pending WHERE id_hash=?", (_hash(request_id),))

    # Codes and tokens
    def add_grant(
        self,
        kind: str,
        client_id: str,
        session: str,
        role: str | None,
        scopes: list[str],
        resource: str | None,
        ttl: float,
        data: dict[str, Any] | None = None,
    ) -> tuple[str, float]:
        token = secrets.token_urlsafe(40)
        expires = time.time() + ttl
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO grants VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    _hash(token),
                    client_id,
                    session,
                    role,
                    json.dumps(scopes),
                    resource,
                    json.dumps(data or {}),
                    expires,
                ),
            )
        return token, expires

    def get_grant(self, kind: str, token: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM grants WHERE kind=? AND token_hash=? AND expires_at>?",
            (kind, _hash(token), time.time()),
        ).fetchone()

    def take_grant(self, kind: str, token: str) -> sqlite3.Row | None:
        """Read and delete in one step (codes and refresh tokens are single-use)."""
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT * FROM grants WHERE kind=? AND token_hash=? AND expires_at>?",
                (kind, _hash(token), time.time()),
            ).fetchone()
            self.db.execute(
                "DELETE FROM grants WHERE kind=? AND token_hash=?", (kind, _hash(token))
            )
        return row

    def revoke_session(self, session: str) -> None:
        with self.lock, self.db:
            self.db.execute("DELETE FROM grants WHERE session=?", (session,))

    def revoke(self, token: str) -> None:
        with self.lock, self.db:
            row = self.db.execute(
                "SELECT session FROM grants WHERE token_hash=?", (_hash(token),)
            ).fetchone()
            if row:
                self.db.execute(
                    "DELETE FROM grants WHERE session=? AND kind IN ('access','refresh')",
                    (row["session"],),
                )

    def close(self) -> None:
        self.db.close()


class OAuthProvider:
    """OAuth authorization server backed by Job Watcher accounts."""

    def __init__(self, store: TokenStore, issuer: str):
        self.store = store
        self.issuer = issuer.rstrip("/")

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.get_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.save_client(client_info)

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        request_id = self.store.add_pending(client.client_id, params)
        return f"{self.issuer}{LOGIN_PATH}?request={request_id}"

    async def load_authorization_code(self, client, authorization_code: str):
        row = self.store.get_grant("code", authorization_code)
        if not row or row["client_id"] != client.client_id:
            return None
        data = json.loads(row["data"])
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes"]),
            expires_at=row["expires_at"],
            client_id=row["client_id"],
            code_challenge=data["code_challenge"],
            redirect_uri=data["redirect_uri"],
            redirect_uri_provided_explicitly=data["redirect_uri_provided_explicitly"],
            resource=row["resource"],
        )

    def _issue(
        self,
        client_id: str,
        session: str,
        role: str | None,
        scopes: list[str],
        resource: str | None,
    ):
        from mcp.shared.auth import OAuthToken

        access, _ = self.store.add_grant(
            "access", client_id, session, role, scopes, resource, ACCESS_TTL
        )
        refresh, _ = self.store.add_grant(
            "refresh", client_id, session, role, scopes, resource, REFRESH_TTL
        )
        return OAuthToken(
            access_token=access,
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=" ".join(scopes),
        )

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode):
        row = self.store.take_grant("code", authorization_code.code)
        if not row:
            raise TokenError("invalid_grant", "Authorization code already used or expired")
        return self._issue(
            client.client_id,
            row["session"],
            row["role"],
            authorization_code.scopes,
            authorization_code.resource,
        )

    async def load_refresh_token(self, client, refresh_token: str):
        row = self.store.get_grant("refresh", refresh_token)
        if not row or row["client_id"] != client.client_id:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
        )

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes):
        row = self.store.take_grant("refresh", refresh_token.token)  # rotation
        if not row:
            raise TokenError("invalid_grant", "Refresh token already used or expired")
        return self._issue(
            client.client_id,
            row["session"],
            row["role"],
            scopes or refresh_token.scopes,
            refresh_token.resource,
        )

    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.get_grant("access", token)
        if not row:
            return None
        return AccessToken(
            token=token,
            client_id=row["client_id"],
            scopes=json.loads(row["scopes"]),
            expires_at=int(row["expires_at"]),
            resource=row["resource"],
        )

    async def revoke_token(self, token) -> None:
        self.store.revoke(token.token)

    def session_for(self, access_token: str) -> tuple[str, str | None] | None:
        row = self.store.get_grant("access", access_token)
        return (row["session"], row["role"]) if row else None


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect to Job Watcher</title>
<style>
 body{{font:16px/1.5 system-ui,sans-serif;background:#f4f4f5;color:#18181b;margin:0;
   display:flex;min-height:100vh;align-items:center;justify-content:center}}
 main{{background:#fff;border-radius:12px;padding:28px;max-width:380px;width:90%;
   box-shadow:0 2px 12px #0001}}
 h1{{font-size:20px;margin:0 0 8px}} p{{margin:0 0 16px;color:#52525b;font-size:14px}}
 label{{display:block;font-size:14px;margin:12px 0 4px}}
 input{{width:100%;box-sizing:border-box;padding:10px;border:1px solid #d4d4d8;
   border-radius:8px;font:inherit}}
 .row{{display:flex;gap:8px;margin-top:20px}}
 button{{flex:1;padding:10px;border-radius:8px;border:0;font:inherit;cursor:pointer}}
 .ok{{background:#16a34a;color:#fff}} .no{{background:#e4e4e7}}
 .err{{color:#b91c1c;font-size:14px;margin-top:12px}}
</style></head><body><main>
<h1>Connect to Job Watcher</h1>
<p><b>{client}</b> wants <b>read-only</b> access to your Job Watcher offers, searches and
health. You will be sent back to <b>{host}</b>.</p>
<form method="post" action="{action}">
<input type="hidden" name="request" value="{request}">
<label for="u">Job Watcher username</label>
<input id="u" name="username" autocomplete="username" required>
<label for="p">Password</label>
<input id="p" name="password" type="password" autocomplete="current-password" required>
{error}
<div class="row"><button class="no" name="decision" value="deny" formnovalidate>Deny</button>
<button class="ok" name="decision" value="allow">Sign in and allow</button></div>
</form></main></body></html>"""

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
    "form-action 'self' https:; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


@dataclass
class RemoteApp:
    app: Any
    server: Any
    provider: OAuthProvider
    store: TokenStore

    @asynccontextmanager
    async def lifespan(self):
        async with self.server.session_manager.run():
            yield


def build_remote_app(
    public_url: str,
    token_db: str,
    transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    api_url: str | None = None,
    timezone: str = "Europe/Paris",
) -> RemoteApp:
    """A Starlette app serving ``/mcp``, the OAuth endpoints and the sign-in page.

    Args:
        public_url: the browser-visible origin, e.g. ``https://job-watcher.example.com``.
            It is the OAuth issuer; the MCP endpoint is ``{public_url}/mcp``.
        token_db: path of the SQLite file holding OAuth clients and hashed tokens.
        transport_factory: how to reach Job Watcher's API. Job Watcher passes an
            in-process ASGI transport; a standalone deployment passes None.
        api_url: Job Watcher's base URL when no transport is given.
    """
    public_url = public_url.rstrip("/")
    base = api_url or "http://job-watcher.internal"
    settings = Settings(url=base, username="", password="", timezone=timezone)
    store = TokenStore(token_db)
    provider = OAuthProvider(store, public_url)
    clients: OrderedDict[str, JobWatcherClient] = OrderedDict()

    def client_for_request() -> JobWatcherClient:
        token = get_access_token()
        found = provider.session_for(token.token) if token else None
        if not found:
            from .client import SessionExpired

            raise SessionExpired("This connection is not signed in. Reconnect the connector.")
        session, role = found
        client = clients.get(session)
        if client is None:
            client = JobWatcherClient(
                settings,
                transport=transport_factory() if transport_factory else None,
                token=session,
                role=role,
            )
            clients[session] = client
            while len(clients) > 32:
                clients.popitem(last=False)
        clients.move_to_end(session)
        return client

    def session_expired() -> None:
        token = get_access_token()
        found = provider.session_for(token.token) if token else None
        if found:
            store.revoke_session(found[0])
            clients.pop(found[0], None)

    server = create_server(
        settings,
        client_factory=client_for_request,
        on_session_expired=session_expired,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=public_url,
            resource_server_url=f"{public_url}/mcp",
            required_scopes=[SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE, "offline_access"], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,
        ),
    )

    def page(
        request_id: str,
        client: OAuthClientInformationFull,
        params: AuthorizationParams,
        error: str = "",
        status: int = 200,
    ) -> HTMLResponse:
        name = client.client_name or "An MCP client"
        host = urlsplit(str(params.redirect_uri)).hostname or "?"
        body = PAGE.format(
            client=html.escape(name),
            host=html.escape(host),
            action=LOGIN_PATH,
            request=html.escape(request_id),
            error=f'<div class="err">{html.escape(error)}</div>' if error else "",
        )
        return HTMLResponse(body, status_code=status, headers=SECURITY_HEADERS)

    def expired() -> HTMLResponse:
        return HTMLResponse(
            "<p>This sign-in link has expired. Start the connection again from Claude.</p>",
            status_code=400,
            headers=SECURITY_HEADERS,
        )

    @server.custom_route(LOGIN_PATH, methods=["GET", "POST"])
    async def sign_in(request: Request) -> Response:
        if request.method == "GET":
            request_id = request.query_params.get("request", "")
        else:
            form = await request.form()
            request_id = str(form.get("request", ""))
        pending = store.get_pending(request_id) if request_id else None
        if not pending:
            return expired()
        client_id, params = pending
        client = store.get_client(client_id)
        if client is None:
            return expired()
        if request.method == "GET":
            return page(request_id, client, params)

        def back(**query: str | None) -> RedirectResponse:
            store.drop_pending(request_id)
            url = construct_redirect_uri(str(params.redirect_uri), state=params.state, **query)
            return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})

        if form.get("decision") != "allow":
            return back(error="access_denied", error_description="The user denied access")
        username = str(form.get("username", "")).strip()
        password = str(form.get("password", ""))
        async with httpx.AsyncClient(
            base_url=base,
            transport=transport_factory() if transport_factory else None,
            timeout=15,
        ) as http:
            try:
                answer = await http.post(
                    "/api/auth/login", json={"username": username, "password": password}
                )
            except httpx.HTTPError:
                return page(request_id, client, params, "Job Watcher is unreachable.", 502)
        if answer.status_code == 429:
            return page(
                request_id,
                client,
                params,
                "Too many sign-in attempts. Try again in 15 minutes.",
                429,
            )
        if answer.status_code != 200:
            return page(request_id, client, params, "Username or password is incorrect.", 401)
        body = answer.json()
        code, _ = store.add_grant(
            "code",
            client_id,
            body["token"],
            body.get("user", {}).get("role"),
            params.scopes or [SCOPE],
            params.resource,
            CODE_TTL,
            data={
                "code_challenge": params.code_challenge,
                "redirect_uri": str(params.redirect_uri),
                "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            },
        )
        return back(code=code)

    app = server.streamable_http_app(
        json_response=True,  # plain JSON responses: nothing for a CDN to buffer
        stateless_http=True,
        # DNS-rebinding protection guards unauthenticated local servers. This endpoint
        # requires an OAuth bearer token, and behind a reverse proxy the Host header
        # may be the origin's LAN address, so host/origin pinning would only break it.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return RemoteApp(app=app, server=server, provider=provider, store=store)
