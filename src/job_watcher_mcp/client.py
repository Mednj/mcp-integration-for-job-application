"""Small async client for the Job Watcher REST API.

It signs in once, keeps the session token in memory and signs in again only when
the server answers 401 (expired or revoked session). Job Watcher limits sign-ins
to 10 per 15 minutes, so the token is never requested per call.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .config import Settings

JOBS_WINDOW = 500  # Maximum page size accepted by GET /api/jobs.
APPLICATIONS_PAGE = 100  # largest page /api/applications accepts
MAX_PAGES = 40  # safety stop when paging through a whole account


class JobWatcherError(Exception):
    """A failure worded for the person reading the agent's answer."""


class SessionExpired(JobWatcherError):
    """The Job Watcher session behind a remote (OAuth) connection is no longer valid."""


class JobWatcherClient:
    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        token: str | None = None,
        role: str | None = None,
    ):
        """With ``token`` (remote mode), the client uses that Job Watcher session as is
        and never signs in; otherwise it signs in with the settings' credentials."""
        self.settings = settings
        self._fixed = token is not None
        self._http = httpx.AsyncClient(
            base_url=settings.url,
            timeout=settings.timeout,
            transport=transport,
            headers={"User-Agent": "job-watcher-mcp"},
        )
        self._token: str | None = token
        self._role: str | None = role
        self._lock = asyncio.Lock()

    async def aclose(self) -> None:
        await self._http.aclose()

    @property
    def is_admin(self) -> bool:
        return self._role == "admin"

    async def _login(self) -> None:
        try:
            response = await self._http.post(
                "/api/auth/login",
                json={"username": self.settings.username, "password": self.settings.password},
            )
        except httpx.HTTPError as exc:
            raise JobWatcherError(
                f"Job Watcher is unreachable at {self.settings.url} ({type(exc).__name__})."
            ) from exc
        if response.status_code == 401:
            raise JobWatcherError(
                "Job Watcher rejected the username or password configured for this MCP server."
            )
        if response.status_code == 429:
            raise JobWatcherError(
                "Job Watcher is rate-limiting sign-ins (10 per 15 minutes). Try again later."
            )
        if response.status_code >= 400:
            raise JobWatcherError(f"Sign-in failed with HTTP {response.status_code}.")
        body = response.json()
        self._token = body["token"]
        self._role = body.get("user", {}).get("role")

    async def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """GET an API path as the configured user, signing in when needed."""
        for attempt in range(2):
            async with self._lock:
                if self._token is None:
                    await self._login()
                token = self._token
            try:
                response = await self._http.get(
                    path, params=params, headers={"Authorization": f"Bearer {token}"}
                )
            except httpx.HTTPError as exc:
                raise JobWatcherError(
                    f"Job Watcher is unreachable at {self.settings.url} ({type(exc).__name__})."
                ) from exc
            if response.status_code == 401 and self._fixed:
                raise SessionExpired(
                    "The Job Watcher session behind this connector has expired. "
                    "Reconnect the connector to sign in again."
                )
            if response.status_code == 401 and attempt == 0:
                async with self._lock:
                    if self._token == token:
                        self._token = None
                continue
            if response.status_code == 403:
                raise JobWatcherError(f"Job Watcher refused access to {path} (HTTP 403).")
            if response.status_code >= 400:
                detail = ""
                try:
                    detail = str(response.json().get("detail", ""))[:200]
                except ValueError:
                    pass
                raise JobWatcherError(
                    f"Job Watcher answered HTTP {response.status_code} for {path}"
                    + (f": {detail}" if detail else ".")
                )
            return response.json()
        raise JobWatcherError("Job Watcher keeps rejecting the session after signing in again.")

    async def jobs(self, sort: str = "discovered_desc") -> list[dict[str, Any]]:
        return await self.get("/api/jobs", {"limit": JOBS_WINDOW, "sort": sort})

    async def all_jobs(self) -> list[dict[str, Any]]:
        """Every offer of this account, page by page (jobs() stops at the newest 500)."""
        jobs: dict[str, dict[str, Any]] = {}
        for page in range(MAX_PAGES):
            batch = await self.get(
                "/api/jobs",
                {"limit": JOBS_WINDOW, "offset": page * JOBS_WINDOW, "sort": "discovered_desc"},
            )
            # Offers found while paging shift the pages, so the same one can come twice.
            jobs.update((job["key"], job) for job in batch if job["key"] not in jobs)
            if len(batch) < JOBS_WINDOW:
                break
        return list(jobs.values())

    async def applications(self) -> list[dict[str, Any]]:
        """Every tracked application (status, notes, date), page by page."""
        items: dict[str, dict[str, Any]] = {}
        for page in range(MAX_PAGES):
            batch = (
                await self.get(
                    "/api/applications",
                    {"limit": APPLICATIONS_PAGE, "offset": page * APPLICATIONS_PAGE},
                )
            )["items"]
            items.update((item["job_key"], item) for item in batch if item["job_key"] not in items)
            if len(batch) < APPLICATIONS_PAGE:
                break
        return list(items.values())

    async def status(self) -> dict[str, Any]:
        return await self.get("/api/status")

    async def source_performance(self) -> dict[str, Any]:
        return await self.get("/api/source-performance")

    async def monitoring_events(self, limit: int = 10) -> dict[str, Any] | None:
        """Admin-only service events; None when this account is not an administrator."""
        if self._token is None:
            async with self._lock:
                if self._token is None:
                    await self._login()
        if self._role is None:
            self._role = (await self.get("/api/auth/me")).get("role")
        if not self.is_admin:
            return None
        return await self.get("/api/monitoring/events", {"limit": limit})
