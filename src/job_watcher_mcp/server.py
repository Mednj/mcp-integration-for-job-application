"""MCP server exposing Job Watcher to AI agents (read-only).

Tools: search_jobs, get_job, list_applications, job_stats, list_searches, app_health.
Run with ``job-watcher-mcp`` (stdio) once JOB_WATCHER_URL, JOB_WATCHER_USERNAME and
JOB_WATCHER_PASSWORD are set.
"""

from __future__ import annotations

import asyncio
import sys
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from . import queries as q
from .client import JOBS_WINDOW, JobWatcherClient, JobWatcherError, SessionExpired
from .config import Settings
from .health import build_report

Period = Literal["today", "yesterday", "this_week", "last_7_days", "last_30_days", "all"]
DateField = Literal["found", "published"]
ApplicationStatus = Literal[
    "applied", "interviewing", "offer_received", "accepted", "rejected", "withdrawn"
]

INSTRUCTIONS = """\
Read-only access to the user's Job Watcher, an app that monitors job boards
(LinkedIn, HelloWork, Welcome to the Jungle, France Travail, JobTeaser, career
sites...) for the user's saved searches and sends Telegram alerts.

- Offers: search_jobs answers "today's offers", "this week's DevOps offers",
  "Java internships from LinkedIn". Periods use the user's time zone. Keywords
  match job titles with common equivalents (devops also finds SRE and CI/CD,
  java also finds Spring/JEE) and the saved search of the same name.
- get_job gives the full record of one offer by its key.
- list_applications lists everything the user applied to, whatever its age, with
  the tracked status (applied, interviewing, rejected...).
- job_stats counts offers per source, saved search, day and match quality.
- list_searches shows what is being monitored and how often.
- app_health answers "is the app healthy?": scanner state, each source's last
  successful check against its interval, errors, volumes and alert delivery.

Job Watcher stores titles, companies, locations and links, not full job
descriptions: open the url when the description is needed. When ranking offers
for the user, explain the ranking, and keep job keys so the user can refer to
"the second one" later.
"""

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)


class _CurrentClient:
    """Resolves the Job Watcher client for the current request: one shared client in
    local mode, one per signed-in user in remote mode."""

    def __init__(self, factory: Callable[[], JobWatcherClient]):
        self._factory = factory

    def __getattr__(self, name):
        return getattr(self._factory(), name)


def create_server(
    settings: Settings,
    client: JobWatcherClient | None = None,
    *,
    client_factory: Callable[[], JobWatcherClient] | None = None,
    on_session_expired: Callable[[], None] | None = None,
    **server_options: Any,
) -> MCPServer:
    """Build the MCP server.

    Local (stdio) mode uses one client that signs in with the configured account.
    Remote mode passes ``client_factory``, which returns the signed-in user's client
    for the current request, plus the MCPServer auth options.
    """
    if client_factory is None:
        shared = client or JobWatcherClient(settings)
        client_factory = lambda: shared  # noqa: E731
    api = _CurrentClient(client_factory)
    zone = settings.zone
    server = MCPServer(
        name="job-watcher", instructions=INSTRUCTIONS, version="0.2.0", **server_options
    )

    async def call(coro):
        try:
            return await coro
        except SessionExpired as exc:
            if on_session_expired:
                on_session_expired()
            raise ToolError(str(exc)) from exc
        except JobWatcherError as exc:
            raise ToolError(str(exc)) from exc

    def now() -> datetime:
        return datetime.now(UTC)

    async def jobs_in_period(period, date_field, date_from, date_to):
        try:
            start, end, label = q.period_bounds(period, zone, now(), date_from, date_to)
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        sort = "published_desc" if date_field == "published" else "discovered_desc"
        jobs = await call(api.jobs(sort))
        selected = [j for j in jobs if q.in_period(q.job_time(j, date_field), start, end)]
        # The API returns the newest JOBS_WINDOW offers; if the window is full and its
        # oldest offer is still inside the period, older offers may be missing.
        oldest = q.job_time(jobs[-1], date_field) if jobs else None
        truncated = len(jobs) >= JOBS_WINDOW and (
            start is None or (oldest is not None and oldest >= start.timestamp())
        )
        return selected, label, truncated

    @server.tool(annotations=READ_ONLY)
    async def search_jobs(
        period: Period = "today",
        keywords: list[str] | None = None,
        source: str | None = None,
        search_name: str | None = None,
        match: Literal["any", "strong", "possible"] = "any",
        include_applied: bool = True,
        date_field: DateField = "found",
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 25,
        merge_duplicates: bool = True,
    ) -> dict[str, Any]:
        """List job offers found by Job Watcher, newest first.

        Args:
            period: today, yesterday, this_week (since Monday), last_7_days,
                last_30_days or all. Ignored when date_from/date_to are given.
            keywords: job types or technologies, e.g. ["devops"] or ["java", "spring"].
                An offer matches if its title contains any keyword or an equivalent
                term, or if it was found by the saved search with that name.
            source: a board, e.g. "LinkedIn", "HelloWork", "Welcome to the Jungle".
            search_name: only offers found by this saved search.
            match: "strong" (all search terms in the title), "possible" (looser
                match) or "any".
            include_applied: false hides offers the user marked as applied.
            date_field: "found" (when Job Watcher discovered it) or "published"
                (publication date on the board, when known).
            date_from: first day, YYYY-MM-DD, in the user's time zone.
            date_to: last day included, YYYY-MM-DD.
            limit: maximum offers returned (1-100).
            merge_duplicates: show an offer posted on several boards once, with
                the other boards under "also_on".
        """
        limit = max(1, min(limit, 100))
        jobs, label, truncated = await jobs_in_period(period, date_field, date_from, date_to)
        searches: list[dict[str, Any]] = []
        if keywords:
            searches = (await call(api.status())).get("searches", [])
        groups = [(k, q.expand_terms(k, searches)) for k in (keywords or []) if k.strip()]
        wanted_source = q.resolve_source(source) if source else None
        results = []
        for job in jobs:
            if wanted_source and job.get("source") != wanted_source:
                continue
            if search_name and q.fold(search_name) not in {
                q.fold(s) for s in job.get("matched_searches", [])
            }:
                continue
            if match != "any" and (job.get("match_tier") or "strong") != match:
                continue
            if not include_applied and job.get("applied"):
                continue
            item = q.compact_job(job, zone)
            if merge_duplicates:
                item["_dup"] = q.duplicate_key(job)
            if groups:
                hits = q.keyword_match(job, groups)
                if not hits:
                    continue
                item["matched_on"] = hits
            results.append(item)
        if merge_duplicates:
            results = q.merge_duplicates(results)
        answer: dict[str, Any] = {
            "period": label,
            "date_field": date_field,
            "timezone": settings.timezone,
            "total_matching": len(results),
            "returned": min(len(results), limit),
            "jobs": results[:limit],
        }
        if groups:
            answer["keyword_terms"] = {k: terms for k, terms in groups}
        if truncated:
            answer["note"] = (
                f"Only the newest {JOBS_WINDOW} offers are available through the API; "
                "older offers in this period may be missing."
            )
        return answer

    @server.tool(annotations=READ_ONLY)
    async def get_job(job_key: str) -> dict[str, Any]:
        """Full record of one offer, by the key returned by search_jobs
        (e.g. "linkedin:4101"): dates, match quality, saved searches, alert
        delivery and application status, and the link to the offer."""
        jobs = await call(api.jobs())
        job = next((j for j in jobs if j.get("key") == job_key.strip()), None)
        if job is None:
            raise ToolError(f"No offer with key '{job_key}' among the newest {JOBS_WINDOW} offers.")
        item = q.compact_job(job, zone)
        item.update(
            {
                "alert": {
                    "status": job.get("status"),
                    "sent_at": q.local_iso(job.get("sent_at"), zone),
                    "error": job.get("error"),
                },
                "opened_at": q.local_iso(job.get("opened_at"), zone),
                "tracked_application": bool(job.get("tracked")),
                "last_seen_on_board": q.local_iso(job.get("last_seen"), zone),
                "published_raw": job.get("published_at"),
                "note": "Job Watcher does not store the job description; open the url for it.",
            }
        )
        return item

    @server.tool(annotations=READ_ONLY)
    async def list_applications(
        status: ApplicationStatus | None = None,
        limit: int = 200,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Offers the user applied to, whatever their age, newest first, with the
        status of the application. An offer marked as applied but never added to
        tracking has "tracked": false and no status.

        Args:
            status: only tracked applications with this status.
            limit: maximum applications returned (1-500).
            offset: applications to skip, to read the next page.
        """
        limit, offset = max(1, min(limit, 500)), max(0, offset)
        tracked, jobs = await asyncio.gather(call(api.applications()), call(api.all_jobs()))
        items = q.applications(tracked, jobs, zone)
        counts = Counter(i["status"] or "not_tracked" for i in items)
        if status:
            items = [i for i in items if i["status"] == status]
        page = items[offset : offset + limit]
        return {
            "timezone": settings.timezone,
            "total": len(items),
            "returned": len(page),
            "offset": offset,
            "per_status": dict(counts.most_common()),
            "applications": page,
        }

    @server.tool(annotations=READ_ONLY)
    async def job_stats(
        period: Period = "this_week",
        date_field: DateField = "found",
        date_from: str | None = None,
        date_to: str | None = None,
    ) -> dict[str, Any]:
        """Counts of offers in a period: per day, per source, per saved search,
        per match quality, plus how many were applied to and alerted."""
        jobs, label, truncated = await jobs_in_period(period, date_field, date_from, date_to)
        per_day = Counter(
            (q.local_iso(q.job_time(j, date_field), zone) or "unknown")[:10] for j in jobs
        )
        per_search = Counter(s for j in jobs for s in j.get("matched_searches", []))
        answer = {
            "period": label,
            "date_field": date_field,
            "total": len(jobs),
            "per_day": dict(sorted(per_day.items())),
            "per_source": dict(
                Counter(q.source_label(j.get("source", "")) for j in jobs).most_common()
            ),
            "per_saved_search": dict(per_search.most_common()),
            "per_match": dict(Counter(j.get("match_tier") or "strong" for j in jobs)),
            "applied": sum(bool(j.get("applied")) for j in jobs),
            "alerts_sent": sum(j.get("status") == "sent" for j in jobs),
            "priority_companies": sum(bool(j.get("priority")) for j in jobs),
        }
        if truncated:
            answer["note"] = f"Counted within the newest {JOBS_WINDOW} offers only."
        return answer

    @server.tool(annotations=READ_ONLY)
    async def list_searches() -> dict[str, Any]:
        """The saved searches Job Watcher runs: keywords, equivalent terms,
        exclusions, contract, location, boards, check interval and last result."""
        status = await call(api.status())
        now_ts = status.get("server_time")
        items = []
        for s in status.get("searches", []):
            items.append(
                {
                    "name": s.get("name"),
                    "enabled": s.get("enabled"),
                    "keywords": s.get("keywords"),
                    "also_matches": s.get("synonyms", []),
                    "excludes": s.get("exclude_keywords", []),
                    "contract": s.get("contract"),
                    "experience": s.get("experience"),
                    "location": s.get("location"),
                    "sources": [q.source_label(x) for x in s.get("sources", [])],
                    "check_every": q.duration(s.get("interval_seconds")),
                    "last_success": (
                        q.duration(now_ts - s["last_success"]) + " ago"
                        if s.get("last_success") and now_ts
                        else None
                    ),
                    "offers_in_last_check": s.get("last_count"),
                    "errors": s.get("error"),
                }
            )
        return {"searches": items}

    @server.tool(annotations=READ_ONLY)
    async def app_health(detail: bool = False) -> dict[str, Any]:
        """Health of Job Watcher: overall verdict with reasons, whether the scanner
        runs, each monitored source's status (OK, retrying, failing, stalled,
        cooldown), last successful check versus its interval, recent errors and
        7-day volumes, Telegram alert delivery, and recent monitoring events.

        Args:
            detail: false (default) details only sources that need attention and
                lists healthy ones by name with their 7-day volume; true details
                every source.
        """
        status, performance, events = await asyncio.gather(
            call(api.status()), call(api.source_performance()), call(api.monitoring_events(5))
        )
        return build_report(status, performance, events, zone, detail=detail)

    @server.prompt()
    def daily_briefing() -> str:
        """Today's relevant offers plus a one-line health check."""
        return (
            "Use the Job Watcher tools. First call app_health and summarise it in one line. "
            "Then call search_jobs for today and rank the offers by relevance to my profile "
            "(strong matches and priority companies first, applied ones last). Give each "
            "offer's title, company, location, source and why it ranks there, numbered so I "
            "can refer to them."
        )

    return server


def main() -> None:
    import logging

    # stdout carries the MCP protocol; keep library chatter off stderr too.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"job-watcher-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    create_server(settings).run("stdio")


if __name__ == "__main__":
    main()
