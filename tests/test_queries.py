from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from job_watcher_mcp import queries as q

PARIS = ZoneInfo("Europe/Paris")
# Wednesday 2026-12-16 10:30 in Paris.
NOW = datetime(2026, 12, 16, 10, 30, tzinfo=PARIS)


def test_today_starts_at_local_midnight():
    start, end, label = q.period_bounds("today", PARIS, NOW, None, None)
    assert start == datetime(2026, 12, 16, tzinfo=PARIS) and end is None
    assert "2026-12-16" in label


def test_yesterday_is_a_closed_day():
    start, end, _ = q.period_bounds("yesterday", PARIS, NOW, None, None)
    assert start == datetime(2026, 12, 15, tzinfo=PARIS)
    assert end == datetime(2026, 12, 16, tzinfo=PARIS)


def test_this_week_starts_on_monday():
    start, _, _ = q.period_bounds("this_week", PARIS, NOW, None, None)
    assert start == datetime(2026, 12, 14, tzinfo=PARIS)


def test_period_uses_local_time_not_utc():
    # 00:30 in Paris is still the previous day in UTC.
    early = datetime(2026, 12, 16, 0, 30, tzinfo=PARIS)
    start, _, _ = q.period_bounds("today", PARIS, early, None, None)
    assert start.date().isoformat() == "2026-12-16"


def test_custom_dates_include_the_last_day():
    start, end, _ = q.period_bounds("today", PARIS, NOW, "2026-12-01", "2026-12-07")
    assert start == datetime(2026, 12, 1, tzinfo=PARIS)
    assert end == datetime(2026, 12, 8, tzinfo=PARIS)


@pytest.mark.parametrize("bad", [("2026-13-01", None), ("2026-12-10", "2026-12-01")])
def test_invalid_dates_are_rejected(bad):
    with pytest.raises(ValueError):
        q.period_bounds("today", PARIS, NOW, *bad)


def test_in_period_bounds():
    start, end, _ = q.period_bounds("yesterday", PARIS, NOW, None, None)
    assert q.in_period(start.timestamp(), start, end)
    assert not q.in_period(end.timestamp(), start, end)
    assert not q.in_period(None, start, end)
    assert q.in_period(None, None, None)


def test_java_does_not_match_javascript():
    groups = [("java", q.expand_terms("java"))]
    assert q.keyword_match({"title": "Stage Développeur Java"}, groups) == ["java"]
    assert q.keyword_match({"title": "Stage JavaScript React"}, groups) is None
    assert q.keyword_match({"title": "Backend Spring Boot"}, groups)


def test_devops_finds_equivalent_titles_and_accents_are_ignored():
    groups = [("DevOps", q.expand_terms("DevOps"))]
    assert q.keyword_match({"title": "Stage SRE (H/F)"}, groups) == ["sre"]
    assert q.keyword_match({"title": "Ingénieur CI/CD"}, groups) == ["ci/cd"]
    ia = [("IA", q.expand_terms("IA"))]
    assert q.keyword_match({"title": "Stage Intelligence Artificielle"}, ia)


def test_saved_search_name_and_synonyms_count_as_matches():
    searches = [{"name": "Paiement", "keywords": "monetique", "synonyms": ["EMV"]}]
    terms = q.expand_terms("paiement", searches)
    assert "emv" in terms and "monetique" in terms
    job = {"title": "Stage logiciel", "matched_searches": ["Paiement"]}
    assert q.keyword_match(job, [("paiement", terms)]) == ["saved search 'paiement'"]


def test_any_keyword_may_match():
    groups = [("java", q.expand_terms("java")), ("python", q.expand_terms("python"))]
    assert q.keyword_match({"title": "Stage Python Data"}, groups) == ["python"]


def test_resolve_source_accepts_names_and_keys():
    assert q.resolve_source("Welcome to the Jungle") == "wttj"
    assert q.resolve_source("linkedin") == "linkedin"
    assert q.resolve_source("France Travail") == "francetravail"


def test_compact_job_uses_label_when_publication_is_imprecise():
    job = {
        "key": "x:1",
        "title": "T",
        "source": "hellowork",
        "first_seen": NOW.timestamp(),
        "publication_sort_at": NOW.timestamp(),
        "publication_precise": False,
        "published_label": "il y a 2 jours",
    }
    item = q.compact_job(job, PARIS)
    assert item["published"] == "il y a 2 jours"
    assert item["found_at"] == "2026-12-16 10:30"
    assert item["source"] == "HelloWork"


def test_duration_formats():
    assert q.duration(30) == "30 s"
    assert q.duration(600) == "10 min"
    assert q.duration(3 * 3600) == "3.0 h"
    assert q.duration(3 * 86400) == "3.0 days"
    assert q.duration(None) is None


def test_same_offer_on_two_boards_is_merged():
    a = {
        "key": "quirecrute:1",
        "source": "QuiRecrute",
        "url": "u1",
        "_dup": q.duplicate_key(
            {"title": "Stage - Développeur Java (H/F)", "company": "Sopra Steria"}
        ),
    }
    b = {
        "key": "jobteaser:2",
        "source": "JobTeaser",
        "url": "u2",
        "_dup": q.duplicate_key({"title": "Stage – développeur java", "company": "SOPRA STERIA"}),
    }
    c = {
        "key": "linkedin:3",
        "source": "LinkedIn",
        "url": "u3",
        "_dup": q.duplicate_key({"title": "Stage Développeur Java", "company": "Capgemini"}),
    }
    merged = q.merge_duplicates([a, b, c])
    assert [m["key"] for m in merged] == ["quirecrute:1", "linkedin:3"]
    assert merged[0]["also_on"] == [{"source": "JobTeaser", "key": "jobteaser:2", "url": "u2"}]
    assert all("_dup" not in m for m in merged)
