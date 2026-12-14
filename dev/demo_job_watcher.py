"""Run a real Job Watcher instance with synthetic data, for tests and demos.

The job-watcher source code is imported from a checkout (``--job-watcher-src`` or
``JOB_WATCHER_SRC``). Scanning is disabled, so nothing is fetched from job boards:
the database is seeded with fictional offers spread over the last ten days, plus
one failing source, so every MCP tool has something to report.

    python dev/demo_job_watcher.py --job-watcher-src ../job-watcher --port 8765

Sign in with ``admin`` / ``demo-password``.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

DEMO_PASSWORD = "demo-password"

# (source, id, title, company, location, contract, days_ago, published_days_ago)
JOBS = [
    (
        "linkedin",
        "4101",
        "Stage DevOps - Cloud AWS (H/F)",
        "Nordwave Systems",
        "Lyon",
        "Stage",
        0.05,
        0.3,
    ),
    (
        "hellowork",
        "77310",
        "Stagiaire Ingénieur DevOps Kubernetes",
        "Pixel Rail",
        "Villeurbanne",
        "Stage",
        0.2,
        0.2,
    ),
    (
        "wttj",
        "abc-sre",
        "Stage SRE / Platform Engineer",
        "Kestrel Data",
        "Paris",
        "Stage",
        0.4,
        1.0,
    ),
    (
        "linkedin",
        "4102",
        "Stage Développeur Java Spring Boot",
        "Banque Rhodanienne",
        "Lyon",
        "Stage",
        0.6,
        0.6,
    ),
    (
        "francetravail",
        "FT-889",
        "Stage Ingénieur Logiciel Java (6 mois)",
        "Atelier Numérique",
        "Grenoble",
        "Stage",
        1.3,
        1.5,
    ),
    (
        "polytech",
        "P-12",
        "Stage fin d'études - Data Engineer",
        "Lumen Analytics",
        "Lyon",
        "Stage",
        2.2,
        2.5,
    ),
    (
        "linkedin",
        "4103",
        "Stage CI/CD & automatisation",
        "Orbis Paiements",
        "Paris",
        "Stage",
        3.1,
        3.4,
    ),
    (
        "quirecrute",
        "QR-5",
        "Stage Backend JEE / Microservices",
        "Helios Assurances",
        "Lyon",
        "Stage",
        4.0,
        4.2,
    ),
    (
        "wttj",
        "abc-ml",
        "Stage Machine Learning Engineer",
        "Vega Robotics",
        "Paris",
        "Stage",
        5.5,
        6.0,
    ),
    (
        "hellowork",
        "77311",
        "Stage Cloud Engineer Azure",
        "Clair Conseil",
        "Lyon",
        "Stage",
        9.0,
        9.5,
    ),
]

SEARCHES = [
    {
        "name": "DevOps",
        "sources": ["linkedin", "hellowork", "wttj"],
        "keywords": "devops",
        "synonyms": ["SRE", "Platform Engineer", "CI/CD", "Cloud Engineer"],
    },
    {
        "name": "Java",
        "sources": ["linkedin", "francetravail", "quirecrute"],
        "keywords": "java",
        "synonyms": ["Spring Boot", "JEE"],
    },
    {
        "name": "Data / IA",
        "sources": ["polytech", "wttj"],
        "keywords": "data",
        "synonyms": ["Machine Learning"],
    },
]


def seed(store, Job, SearchInput, days_ago_override: float | None = None) -> None:
    now = time.time()
    created = {}
    for spec in SEARCHES:
        config = SearchInput(contract="Stage", location="France", interval_seconds=300, **spec)
        created[spec["name"]] = (store.add_search(config), config)
    by_source = {
        "linkedin": ["DevOps", "Java"],
        "hellowork": ["DevOps"],
        "wttj": ["DevOps", "Data / IA"],
        "francetravail": ["Java"],
        "quirecrute": ["Java"],
        "polytech": ["Data / IA"],
    }
    for source, source_id, title, company, location, contract, days, published in JOBS:
        job = Job(
            source,
            source_id,
            title,
            company,
            location,
            f"https://example.org/{source}/{source_id}",
            contract=contract,
            published_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - published * 86400)),
            published_precision="exact",
        )
        for name in by_source[source]:
            search, config = created[name]
            store.record_scan(search["id"], config.for_source(source), [job], 900)
        store.db.execute(
            "UPDATE user_job_state SET detected_at=? WHERE job_key=?",
            (now - days * 86400, job.key),
        )
    # One alert delivered, one application recorded.
    store.db.execute(
        "UPDATE user_job_state SET status='sent',sent_at=detected_at+42 "
        "WHERE job_key='linkedin:4101'"
    )
    store.db.execute("UPDATE user_job_state SET applied=1 WHERE job_key='linkedin:4103'")
    store.db.commit()
    # France Travail has been failing for 25 minutes.
    java, _ = created["Java"]
    store.db.execute(
        "UPDATE search_sources SET failures=3,error=?,failing_since=?,last_check=?,"
        "last_success=?,next_check=? WHERE search_id=? AND source='francetravail'",
        (
            "HTTP 503 from api.francetravail.io",
            now - 1500,
            now - 60,
            now - 1800,
            now + 600,
            java["id"],
        ),
    )
    store.db.commit()
    store.open_incident("francetravail", "failing", now - 1500)
    store.append_event(
        {
            "kind": "source_failing",
            "severity": "critical",
            "source": "francetravail",
            "title": "France Travail checks are failing",
            "detail": "No successful check for 15 min (all searches). "
            "Last error: HTTP 503 from api.francetravail.io.",
        }
    )


def build_app(job_watcher_src: str, database: str):
    sys.path.insert(0, str(Path(job_watcher_src).resolve()))
    from app.config import Settings
    from app.main import create_app
    from app.models import Job, SearchInput
    from app.store import Store

    fresh = not Path(database).exists()
    if fresh:
        store = Store(database, DEMO_PASSWORD)
        seed(store, Job, SearchInput)
        store.close()
    settings = Settings(database=database, access_token=DEMO_PASSWORD)
    return create_app(settings, run_monitor=False)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--job-watcher-src", default=os.environ.get("JOB_WATCHER_SRC"))
    parser.add_argument("--db", default=str(Path(tempfile.gettempdir()) / "jw-demo.sqlite3"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--reset", action="store_true", help="delete the demo database first")
    args = parser.parse_args()
    if not args.job_watcher_src:
        parser.error("pass --job-watcher-src or set JOB_WATCHER_SRC")
    if args.reset and Path(args.db).exists():
        Path(args.db).unlink()
    import uvicorn

    uvicorn.run(build_app(args.job_watcher_src, args.db), host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
