"""Turns Job Watcher's status, performance and monitoring data into one health report.

The failing/stalled verdicts come from Job Watcher itself (``source_issues`` in
/api/status), so the MCP server never disagrees with the dashboard. On top of
that it adds what an agent needs to explain the situation: how long ago each
source last succeeded compared with its configured check interval, recent
volumes, and alert delivery.
"""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

from .queries import duration, local_iso, source_label

STATUS_TEXT = {
    "ok": "OK",
    "retrying": "recent errors, retrying (below the alert threshold)",
    "failing": "failing",
    "stalled": "stalled: checks are overdue without any error",
    "cooling_down": "paused by rate-limit protection (cooldown)",
    "waiting_first_check": "not checked yet",
    "unavailable": "integration unavailable (no approved feed)",
}


def _monitored(status: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for search in status.get("searches", []):
        if not search.get("enabled"):
            continue
        for item in search.get("source_statuses", []):
            row = rows.setdefault(
                item["source"],
                {
                    "searches": [],
                    "interval": None,
                    "last_success": None,
                    "last_check": None,
                    "failures": 0,
                    "errors": [],
                    "failing_since": None,
                    "initialized": True,
                    "next_check": None,
                },
            )
            row["searches"].append(search.get("name"))
            interval = search.get("interval_seconds")
            if interval:
                row["interval"] = min(row["interval"] or interval, interval)
            for key in ("last_success", "last_check"):
                if item.get(key):
                    row[key] = max(row[key] or 0, item[key])
            if item.get("next_check"):
                row["next_check"] = min(row["next_check"] or item["next_check"], item["next_check"])
            row["failures"] += item.get("failures") or 0
            row["initialized"] = row["initialized"] and bool(item.get("initialized"))
            if item.get("error"):
                row["errors"].append(item["error"])
            if item.get("failing_since"):
                row["failing_since"] = min(
                    row["failing_since"] or item["failing_since"], item["failing_since"]
                )
    return rows


def build_report(
    status: dict[str, Any],
    performance: dict[str, Any] | None,
    events: dict[str, Any] | None,
    zone: ZoneInfo,
    detail: bool = True,
) -> dict[str, Any]:
    now = status.get("server_time")
    unavailable = set(status.get("unavailable_sources", []))
    issues = status.get("source_issues", {})
    pacing = {item["source"]: item for item in status.get("sources", [])}
    gap = status.get("source_gap_seconds") or 0
    perf = {item["source"]: item for item in (performance or {}).get("sources", [])}
    running = bool(status.get("monitor_running"))

    sources = []
    for key, row in sorted(_monitored(status).items()):
        issue = issues.get(key)
        pace = pacing.get(key, {})
        if key in unavailable:
            state = "unavailable"
        elif issue:
            state = issue["kind"]
        elif row["failures"]:
            state = "retrying"
        elif pace.get("pacing_status") == "cooling_down":
            state = "cooling_down"
        elif not row["last_check"]:
            state = "waiting_first_check"
        else:
            state = "ok"
        interval = row["interval"] or 0
        # Same tolerance idea as Job Watcher: a busy source queues its searches.
        allowed = max(2 * interval, interval + 2 * gap * len(row["searches"])) + 60
        checked_ago = now - row["last_check"] if row["last_check"] else None
        on_schedule = checked_ago is not None and checked_ago <= allowed and running
        stats = perf.get(key, {})
        entry = {
            "source": source_label(key),
            "status": state,
            "status_text": STATUS_TEXT[state],
            "searches": row["searches"],
            "check_every": duration(interval),
            "last_check": duration(checked_ago) + " ago" if checked_ago is not None else None,
            "last_success": (
                duration(now - row["last_success"]) + " ago" if row["last_success"] else None
            ),
            "on_schedule": on_schedule,
            "offers_last_7_days": stats.get("offers"),
            "offers_per_day": stats.get("offers_per_day"),
            "median_found_to_alert": duration(stats.get("median_found_to_alert_s")),
            "median_published_to_alert": duration(stats.get("median_publish_to_alert_s")),
        }
        if row["errors"]:
            entry["last_error"] = row["errors"][-1][:300]
        if issue:
            entry["problem_since"] = local_iso(issue.get("since"), zone)
            entry["problem_for"] = duration(now - issue["since"]) if issue.get("since") else None
        if row["next_check"] and row["next_check"] > now:
            entry["next_check_in"] = duration(row["next_check"] - now)
        if pace.get("pacing_status") in ("cooling_down", "recovering"):
            entry["rate_limit"] = pace["pacing_status"]
        sources.append(entry)

    summary = status.get("summary", {})
    alerts = {
        "telegram_configured": bool(status.get("telegram_configured")),
        "telegram_error": status.get("telegram_error"),
        "pending": summary.get("pending", 0),
        "failed": summary.get("failed", 0),
        "sent_total": summary.get("sent", 0),
        "median_found_to_delivery": duration(
            (summary.get("median_detection_to_delivery_ms") or 0) / 1000
            if summary.get("median_detection_to_delivery_ms") is not None
            else None
        ),
        "p95_found_to_delivery": duration(
            (summary.get("p95_detection_to_delivery_ms") or 0) / 1000
            if summary.get("p95_detection_to_delivery_ms") is not None
            else None
        ),
        "deliveries_over_5_min": summary.get("delayed_delivery_count", 0),
    }

    reasons = []
    if not running:
        reasons.append("The scanner is not running, so no source is being checked.")
    for item in sources:
        if item["status"] in ("failing", "stalled"):
            reasons.append(
                f"{item['source']} is {item['status']}"
                + (f" for {item['problem_for']}" if item.get("problem_for") else "")
                + (f": {item['last_error']}" if item.get("last_error") else ".")
            )
        elif running and item["status"] == "ok" and not item["on_schedule"]:
            reasons.append(f"{item['source']} has not been checked for {item['last_check']}.")
    if not alerts["telegram_configured"]:
        reasons.append("Telegram is not configured, so alerts are queued but not delivered.")
    elif alerts["telegram_error"]:
        reasons.append(f"Telegram delivery error: {alerts['telegram_error']}")
    if alerts["failed"]:
        reasons.append(f"{alerts['failed']} alert(s) failed to deliver.")

    if not running:
        overall = "down"
    elif reasons:
        overall = "degraded"
    else:
        overall = "healthy"

    report: dict[str, Any] = {
        "overall": overall,
        "reasons": reasons,
        "checked_at": local_iso(now, zone),
        "timezone": str(zone),
        "scanner_running": running,
        "sources_monitored": len(sources),
        "sources_ok": sum(item["status"] == "ok" for item in sources),
        "activity": {
            "new_offers_last_24h": summary.get("found_24h"),
            "last_offer_found": (
                duration(now - summary["last_found_at"]) + " ago"
                if summary.get("last_found_at")
                else None
            ),
            "offers_in_history": summary.get("jobs"),
        },
        "sources": sources,
        "alerts": alerts,
    }
    if not detail:
        healthy = [s for s in sources if s["status"] == "ok" and s["on_schedule"]]
        unavailable = [s for s in sources if s["status"] == "unavailable"]
        report["sources"] = [s for s in sources if s not in healthy and s not in unavailable]
        report["healthy_sources"] = [
            f"{s['source']} ({s['offers_last_7_days'] or 0} offers/7d)"
            for s in sorted(healthy, key=lambda s: -(s["offers_last_7_days"] or 0))
        ]
        if unavailable:
            report["unavailable_integrations"] = [s["source"] for s in unavailable]
        report["sources_note"] = (
            "Only sources needing attention are detailed; call app_health(detail=true) "
            "for every source."
        )
    if events is None:
        report["monitoring_events"] = "Not available: the configured account is not an admin."
    else:
        report["open_incidents"] = [
            {
                "source": source_label(i.get("source", "")),
                "kind": i.get("kind"),
                "since": local_iso(i.get("since"), zone),
            }
            for i in events.get("open_incidents", [])
        ]
        report["recent_events"] = [
            {
                "at": local_iso(e.get("created_at"), zone),
                "severity": e.get("severity"),
                "title": e.get("title"),
                "detail": e.get("detail"),
            }
            for e in events.get("events", [])[:5]
        ]
    return report
