"""Pure functions behind the job tools: periods, keyword matching and formatting.

Kept free of I/O so they can be unit-tested without a server.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

PERIODS = ("today", "yesterday", "this_week", "last_7_days", "last_30_days", "all")

SOURCE_NAMES = {
    "linkedin": "LinkedIn",
    "hellowork": "HelloWork",
    "wttj": "Welcome to the Jungle",
    "francetravail": "France Travail",
    "jobteaser": "JobTeaser",
    "polytech": "Career Polytech",
    "quirecrute": "QuiRecrute",
    "apec": "APEC",
    "glassdoor": "Glassdoor",
    "indeed": "Indeed",
    "monster": "Monster",
}

# Families of equivalent terms. Asking for any member also finds titles with the
# others; e.g. "devops" finds "SRE" and "CI/CD" titles. Matching is on whole words,
# so "java" never matches "javascript".
TOPICS: dict[str, list[str]] = {
    "devops": [
        "devops",
        "devsecops",
        "sre",
        "site reliability",
        "platform engineer",
        "ci/cd",
        "cicd",
        "ci cd",
        "mlops",
        "gitops",
    ],
    "cloud": ["cloud", "aws", "azure", "gcp", "google cloud"],
    "java": ["java", "jee", "j2ee", "jakarta", "spring", "spring boot"],
    "python": ["python", "django", "fastapi", "flask"],
    "javascript": [
        "javascript",
        "typescript",
        "node",
        "nodejs",
        "node.js",
        "react",
        "angular",
        "vue",
    ],
    "data": [
        "data",
        "etl",
        "big data",
        "data engineer",
        "data engineering",
        "analytics",
        "business intelligence",
        "bi",
        "dataops",
    ],
    "ai": [
        "ia",
        "ai",
        "intelligence artificielle",
        "artificial intelligence",
        "machine learning",
        "ml",
        "deep learning",
        "llm",
        "genai",
        "ia generative",
        "data science",
        "data scientist",
    ],
    "security": [
        "cybersecurite",
        "cybersecurity",
        "securite",
        "security",
        "secops",
        "soc",
        "pentest",
    ],
    "backend": ["backend", "back-end", "back end", "api", "microservices"],
    "fullstack": ["fullstack", "full stack", "full-stack"],
    "frontend": ["frontend", "front-end", "front end"],
    "embedded": ["embarque", "embedded", "c++", "firmware"],
    "network": ["reseau", "reseaux", "network", "networking", "telecom"],
}
ALIASES = {
    "ia": "ai",
    "devsecops": "devops",
    "sre": "devops",
    "spring": "java",
    "cyber": "security",
    "cybersecurity": "security",
    "securite": "security",
    "back": "backend",
    "front": "frontend",
    "full stack": "fullstack",
}


def fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).casefold()


def source_label(key: str) -> str:
    return SOURCE_NAMES.get(key, key.replace("-", " ").replace("_", " ").title())


def resolve_source(value: str) -> str:
    wanted = fold(value).strip()
    for key, name in SOURCE_NAMES.items():
        if wanted in (key, fold(name)):
            return key
    return re.sub(r"\s+", "-", wanted)


def expand_terms(keyword: str, searches: Iterable[dict[str, Any]] = ()) -> list[str]:
    """The keyword, its topic family, and the synonyms of a saved search named like it."""
    word = fold(keyword).strip()
    terms = {word}
    topic = ALIASES.get(word, word)
    if topic in TOPICS:
        terms.update(fold(t) for t in TOPICS[topic])
    else:
        for members in TOPICS.values():
            if word in (fold(m) for m in members):
                terms.update(fold(m) for m in members)
    for search in searches:
        if fold(search.get("name", "")) == word or fold(search.get("keywords", "")) == word:
            terms.update(fold(s) for s in search.get("synonyms", []))
            terms.add(fold(search.get("keywords", "")))
    return sorted(t for t in terms if t)


def _pattern(term: str) -> re.Pattern[str]:
    return re.compile(r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9])")


def keyword_match(job: dict[str, Any], groups: list[tuple[str, list[str]]]) -> list[str] | None:
    """Terms that matched, one per requested keyword (any keyword may match), or None.

    A job matches when its title contains a term of any requested keyword, or when
    it was found by a saved search whose name is that keyword.
    """
    title = fold(job.get("title", ""))
    searches = {fold(s) for s in job.get("matched_searches", [])}
    hits = []
    for keyword, terms in groups:
        hit = next((t for t in terms if _pattern(t).search(title)), None)
        if hit is None and fold(keyword) in searches:
            hit = f"saved search '{keyword}'"
        if hit:
            hits.append(hit)
    return hits or None


def period_bounds(
    period: str, zone: ZoneInfo, now: datetime, date_from: str | None, date_to: str | None
) -> tuple[datetime | None, datetime | None, str]:
    """[start, end) of the requested period in local time, and a readable label."""
    local = now.astimezone(zone)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    if date_from or date_to:
        start = _day(date_from, zone) if date_from else None
        end = _day(date_to, zone) + timedelta(days=1) if date_to else None
        if start and end and end <= start:
            raise ValueError("date_to must be on or after date_from")
        label = f"{date_from or 'beginning'} to {date_to or 'now'}"
        return start, end, label
    if period == "today":
        return midnight, None, f"today ({midnight.date().isoformat()})"
    if period == "yesterday":
        start = midnight - timedelta(days=1)
        return start, midnight, f"yesterday ({start.date().isoformat()})"
    if period == "this_week":
        start = midnight - timedelta(days=midnight.weekday())
        return start, None, f"this week (since Monday {start.date().isoformat()})"
    if period == "last_7_days":
        return local - timedelta(days=7), None, "the last 7 days"
    if period == "last_30_days":
        return local - timedelta(days=30), None, "the last 30 days"
    if period == "all":
        return None, None, "all available offers"
    raise ValueError(f"Unknown period '{period}'. Use one of: {', '.join(PERIODS)}")


def _day(value: str, zone: ZoneInfo) -> datetime:
    try:
        return datetime.combine(date.fromisoformat(value), datetime.min.time(), zone)
    except ValueError:
        raise ValueError(f"Dates must be YYYY-MM-DD, got '{value}'") from None


def job_time(job: dict[str, Any], field: str) -> float | None:
    if field == "published":
        return job.get("publication_sort_at")
    return job.get("first_seen")


def in_period(ts: float | None, start: datetime | None, end: datetime | None) -> bool:
    if ts is None:
        return start is None and end is None
    if start and ts < start.timestamp():
        return False
    if end and ts >= end.timestamp():
        return False
    return True


def local_iso(ts: float | None, zone: ZoneInfo) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, zone).strftime("%Y-%m-%d %H:%M")


def duplicate_key(job: dict[str, Any]) -> str:
    """Same offer on several boards: same title and company, ignoring case, accents,
    punctuation and gender markers such as (H/F)."""
    title = re.sub(
        r"\((?:h|f|m|x)(?:\s*/\s*(?:h|f|m|x))+\)|\b(?:h|f)\s*/\s*(?:h|f)\b",
        " ",
        fold(job.get("title", "")),
    )
    words = re.findall(r"[a-z0-9+#]+", title)
    company = " ".join(re.findall(r"[a-z0-9]+", fold(job.get("company", ""))))
    return " ".join(words) + "|" + company


def merge_duplicates(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the first (newest) copy of each offer and list the other boards on it."""
    kept: dict[str, dict[str, Any]] = {}
    result = []
    for item in items:
        key = item.pop("_dup", None)
        first = kept.get(key) if key else None
        if first is None:
            if key:
                kept[key] = item
            result.append(item)
            continue
        first.setdefault("also_on", [])
        first["also_on"].append({"source": item["source"], "key": item["key"], "url": item["url"]})
    return result


def compact_job(job: dict[str, Any], zone: ZoneInfo) -> dict[str, Any]:
    """The fields an agent needs to present and rank an offer, nothing more."""
    precise = job.get("publication_precise")
    published = (
        local_iso(job.get("publication_sort_at"), zone)
        if precise
        else (job.get("published_label") or None)
    )
    item = {
        "key": job["key"],
        "title": job.get("title"),
        "company": job.get("company"),
        "location": job.get("location"),
        "contract": job.get("contract"),
        "source": source_label(job.get("source", "")),
        "found_at": local_iso(job.get("first_seen"), zone),
        "published": published,
        "match": job.get("match_tier") or "strong",
        "saved_searches": job.get("matched_searches", []),
        "priority_company": bool(job.get("priority")),
        "applied": bool(job.get("applied")),
        "url": job.get("url"),
    }
    return item


def applications(
    tracked: list[dict[str, Any]], jobs: list[dict[str, Any]], zone: ZoneInfo
) -> list[dict[str, Any]]:
    """Tracked applications plus offers only marked as applied, newest offer first."""
    by_key = {job["key"]: job for job in jobs if job.get("applied")}
    states = {item["job_key"]: item for item in tracked}
    result = []
    for key in by_key.keys() | states.keys():
        state, job = states.get(key), by_key.get(key, {})
        offer = state or job
        result.append(
            {
                "key": key,
                "title": offer.get("title"),
                "company": offer.get("company"),
                "location": offer.get("location"),
                "source": source_label(offer.get("source", "")),
                "tracked": state is not None,
                "status": state["status"] if state else None,
                "applied_on": state.get("applied_on") if state else None,
                "found_at": local_iso(job.get("first_seen"), zone),
                "updated_at": local_iso(state.get("updated_at"), zone) if state else None,
                "url": offer.get("url"),
            }
        )
    result.sort(key=lambda i: (i["found_at"] or i["updated_at"] or "", i["key"]), reverse=True)
    return result


def duration(seconds: float | None) -> str | None:
    if seconds is None:
        return None
    seconds = max(0, seconds)
    if seconds < 90:
        return f"{round(seconds)} s"
    minutes = round(seconds / 60)
    if minutes < 90:
        return f"{minutes} min"
    hours = seconds / 3600
    if hours < 48:
        return f"{hours:.1f} h"
    return f"{hours / 24:.1f} days"
