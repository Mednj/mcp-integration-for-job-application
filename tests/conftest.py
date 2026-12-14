"""Fixtures shaped like real Job Watcher API responses (captured from a live instance)."""

from __future__ import annotations

import time
from typing import Any

import pytest

from job_watcher_mcp.config import Settings

BASE = "http://jw.test"


@pytest.fixture
def settings() -> Settings:
    return Settings(url=BASE, username="mohamed", password="secret")


def make_job(key: str, title: str, *, found_hours_ago: float = 1, **extra: Any) -> dict:
    source, source_id = key.split(":", 1)
    now = time.time()
    job = {
        "key": key,
        "source": source,
        "source_id": source_id,
        "title": title,
        "company": extra.pop("company", "Acme"),
        "location": "Lyon",
        "url": f"https://example.org/{source_id}",
        "contract": "Stage",
        "first_seen": now - found_hours_ago * 3600,
        "publication_sort_at": now - (found_hours_ago + 2) * 3600,
        "published_at": None,
        "published_precision": "exact",
        "published_label": "",
        "publication_precise": True,
        "last_seen": now,
        "status": "pending",
        "sent_at": None,
        "error": None,
        "applied": False,
        "opened_at": None,
        "match_tier": "strong",
        "priority": False,
        "tracked": False,
        "matched_searches": [],
    }
    job.update(extra)
    return job


def make_status(**overrides: Any) -> dict:
    now = time.time()
    status = {
        "user": {"id": 1, "username": "mohamed", "role": "admin"},
        "server_time": now,
        "monitor_running": True,
        "telegram_configured": True,
        "telegram_error": None,
        "source_gap_seconds": 15,
        "unavailable_sources": ["apec", "glassdoor", "indeed", "monster"],
        "source_issues": {},
        "summary": {
            "found_24h": 3,
            "last_found_at": now - 600,
            "jobs": 40,
            "pending": 0,
            "sent": 38,
            "failed": 0,
            "median_detection_to_delivery_ms": 4000,
            "p95_detection_to_delivery_ms": 9000,
            "delayed_delivery_count": 0,
        },
        "searches": [
            {
                "id": 1,
                "name": "DevOps",
                "keywords": "devops",
                "synonyms": ["SRE", "Platform Engineer"],
                "exclude_keywords": ["senior"],
                "sources": ["linkedin", "hellowork"],
                "location": "France",
                "contract": "Stage",
                "experience": "any",
                "interval_seconds": 300,
                "enabled": True,
                "last_success": now - 120,
                "last_count": 12,
                "error": None,
                "source_statuses": [
                    {
                        "source": "linkedin",
                        "initialized": True,
                        "last_check": now - 120,
                        "last_success": now - 120,
                        "next_check": now + 180,
                        "failures": 0,
                        "error": None,
                        "failing_since": None,
                    },
                    {
                        "source": "hellowork",
                        "initialized": True,
                        "last_check": now - 100,
                        "last_success": now - 100,
                        "next_check": now + 200,
                        "failures": 0,
                        "error": None,
                        "failing_since": None,
                    },
                ],
            }
        ],
        "sources": [
            {
                "source": "linkedin",
                "gap_seconds": 15,
                "cooldown_until": 0,
                "pacing_status": "normal",
                "next_request": now,
            },
            {
                "source": "hellowork",
                "gap_seconds": 15,
                "cooldown_until": 0,
                "pacing_status": "normal",
                "next_request": now,
            },
        ],
    }
    status.update(overrides)
    return status


PERFORMANCE = {
    "days": 7,
    "sources": [
        {
            "source": "linkedin",
            "offers": 21,
            "offers_per_day": 3.0,
            "median_found_to_alert_s": 5.0,
            "median_publish_to_alert_s": 1800.0,
        },
        {
            "source": "hellowork",
            "offers": 7,
            "offers_per_day": 1.0,
            "median_found_to_alert_s": 6.0,
            "median_publish_to_alert_s": None,
        },
    ],
}

EVENTS = {"events": [], "open_incidents": [], "last_id": 0}
