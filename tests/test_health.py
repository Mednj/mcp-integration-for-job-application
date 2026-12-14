from zoneinfo import ZoneInfo

from conftest import EVENTS, PERFORMANCE, make_status

from job_watcher_mcp.health import build_report

PARIS = ZoneInfo("Europe/Paris")


def test_healthy_app():
    report = build_report(make_status(), PERFORMANCE, EVENTS, PARIS)
    assert report["overall"] == "healthy"
    assert report["reasons"] == []
    assert report["sources_ok"] == report["sources_monitored"] == 2
    linkedin = next(s for s in report["sources"] if s["source"] == "LinkedIn")
    assert linkedin["on_schedule"] is True
    assert linkedin["offers_last_7_days"] == 21
    assert linkedin["median_found_to_alert"] == "5 s"
    assert linkedin["check_every"] == "5 min"


def test_failing_source_uses_job_watchers_own_verdict():
    status = make_status()
    now = status["server_time"]
    row = status["searches"][0]["source_statuses"][0]
    row.update(failures=4, error="HTTP 429", failing_since=now - 1800)
    status["source_issues"] = {
        "linkedin": {"kind": "failing", "since": now - 1800, "error": "HTTP 429"}
    }
    report = build_report(status, PERFORMANCE, EVENTS, PARIS)
    assert report["overall"] == "degraded"
    linkedin = next(s for s in report["sources"] if s["source"] == "LinkedIn")
    assert linkedin["status"] == "failing"
    assert linkedin["problem_for"] == "30 min"
    assert "LinkedIn is failing for 30 min: HTTP 429" in report["reasons"]


def test_recent_errors_below_threshold_are_retrying_not_failing():
    status = make_status()
    status["searches"][0]["source_statuses"][1].update(failures=1, error="timeout")
    report = build_report(status, PERFORMANCE, EVENTS, PARIS)
    hellowork = next(s for s in report["sources"] if s["source"] == "HelloWork")
    assert hellowork["status"] == "retrying"
    assert report["overall"] == "healthy"


def test_late_source_is_reported():
    status = make_status()
    now = status["server_time"]
    status["searches"][0]["source_statuses"][0].update(
        last_check=now - 7200, last_success=now - 7200
    )
    report = build_report(status, PERFORMANCE, EVENTS, PARIS)
    assert report["overall"] == "degraded"
    assert any("LinkedIn has not been checked for 2.0 h" in r for r in report["reasons"])


def test_stopped_scanner_is_down():
    report = build_report(make_status(monitor_running=False), PERFORMANCE, EVENTS, PARIS)
    assert report["overall"] == "down"
    assert all(not s["on_schedule"] for s in report["sources"])


def test_alert_delivery_problems():
    report = build_report(make_status(telegram_configured=False), PERFORMANCE, EVENTS, PARIS)
    assert any("Telegram is not configured" in r for r in report["reasons"])
    status = make_status()
    status["summary"]["failed"] = 2
    assert "2 alert(s) failed to deliver." in build_report(status, None, EVENTS, PARIS)["reasons"]


def test_cooldown_and_disabled_searches():
    status = make_status()
    status["sources"][0]["pacing_status"] = "cooling_down"
    status["searches"].append(
        {
            **status["searches"][0],
            "name": "Old",
            "enabled": False,
            "source_statuses": [{"source": "wttj", "failures": 9, "error": "x"}],
        }
    )
    report = build_report(status, PERFORMANCE, EVENTS, PARIS)
    assert {s["source"] for s in report["sources"]} == {"LinkedIn", "HelloWork"}
    linkedin = next(s for s in report["sources"] if s["source"] == "LinkedIn")
    assert linkedin["status"] == "cooling_down"


def test_events_only_for_admins():
    report = build_report(make_status(), PERFORMANCE, None, PARIS)
    assert "not an admin" in report["monitoring_events"]
    events = {
        "events": [
            {
                "created_at": 1797205000,
                "severity": "critical",
                "title": "LinkedIn checks are failing",
                "detail": "...",
            }
        ],
        "open_incidents": [{"source": "linkedin", "kind": "failing", "since": 1797204000}],
    }
    report = build_report(make_status(), PERFORMANCE, events, PARIS)
    assert report["recent_events"][0]["title"] == "LinkedIn checks are failing"
    assert report["open_incidents"][0]["source"] == "LinkedIn"


def test_compact_report_details_only_sources_needing_attention():
    status = make_status()
    now = status["server_time"]
    status["searches"][0]["source_statuses"][0].update(
        failures=4, error="HTTP 429", failing_since=now - 1800
    )
    status["source_issues"] = {"linkedin": {"kind": "failing", "since": now - 1800}}
    report = build_report(status, PERFORMANCE, EVENTS, PARIS, detail=False)
    assert [s["source"] for s in report["sources"]] == ["LinkedIn"]
    assert report["healthy_sources"] == ["HelloWork (7 offers/7d)"]
    assert "detail=true" in report["sources_note"]
