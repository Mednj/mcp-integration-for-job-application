"""The MCP surface, exercised through a real MCP client connected in-process."""

import pytest
import respx
from conftest import BASE, EVENTS, PERFORMANCE, make_job, make_status
from mcp import Client

from job_watcher_mcp.server import create_server

LOGIN = {"token": "t", "user": {"id": 1, "username": "mohamed", "role": "admin"}}

JOBS = [
    make_job(
        "linkedin:1",
        "Stage DevOps Cloud AWS",
        found_hours_ago=1,
        matched_searches=["DevOps"],
        priority=True,
    ),
    make_job(
        "hellowork:2",
        "Stage SRE Kubernetes",
        found_hours_ago=2,
        matched_searches=["DevOps"],
        match_tier="possible",
    ),
    make_job(
        "linkedin:3",
        "Stage Développeur Java Spring",
        found_hours_ago=3,
        matched_searches=["Java"],
        applied=True,
    ),
    make_job("wttj:4", "Stage JavaScript React", found_hours_ago=30),
    make_job("wttj:5", "Stage Data Engineer", found_hours_ago=24 * 20),
]


@pytest.fixture
def api():
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        mock.post("/api/auth/login").respond(json=LOGIN)
        mock.get("/api/jobs").respond(json=JOBS)
        mock.get("/api/status").respond(json=make_status())
        mock.get("/api/source-performance").respond(json=PERFORMANCE)
        mock.get("/api/monitoring/events").respond(json=EVENTS)
        yield mock


async def call(settings, name, **args):
    async with Client(create_server(settings)) as client:
        return await client.call_tool(name, args)


async def test_tools_are_listed_and_read_only(settings, api):
    async with Client(create_server(settings)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        prompts = (await client.list_prompts()).prompts
    assert set(tools) == {"search_jobs", "get_job", "job_stats", "list_searches", "app_health"}
    assert all(t.annotations.read_only_hint for t in tools.values())
    assert "period" in tools["search_jobs"].input_schema["properties"]
    assert [p.name for p in prompts] == ["daily_briefing"]


async def keys(settings, **args):
    result = await call(settings, "search_jobs", **args)
    assert not result.is_error, result.content
    return [j["key"] for j in result.structured_content["jobs"]]


async def test_search_by_period(settings, api):
    assert await keys(settings, period="last_7_days") == [
        "linkedin:1",
        "hellowork:2",
        "linkedin:3",
        "wttj:4",
    ]
    assert await keys(settings, period="all") == [j["key"] for j in JOBS]


async def test_search_by_keyword_type(settings, api):
    assert await keys(settings, period="last_7_days", keywords=["devops"]) == [
        "linkedin:1",
        "hellowork:2",
    ]
    assert await keys(settings, period="last_7_days", keywords=["java"]) == ["linkedin:3"]


async def test_search_filters(settings, api):
    assert await keys(settings, period="all", source="LinkedIn") == ["linkedin:1", "linkedin:3"]
    assert await keys(settings, period="all", match="possible") == ["hellowork:2"]
    assert "linkedin:3" not in await keys(settings, period="all", include_applied=False)
    assert await keys(settings, period="all", search_name="java") == ["linkedin:3"]
    assert len(await keys(settings, period="all", limit=2)) == 2


async def test_search_result_shape(settings, api):
    result = await call(settings, "search_jobs", period="all", keywords=["devops"])
    data = result.structured_content
    first = data["jobs"][0]
    assert first["priority_company"] is True
    assert first["matched_on"] == ["devops"]
    assert "sre" in data["keyword_terms"]["devops"]
    assert data["total_matching"] == 2 and data["timezone"] == "Europe/Paris"


async def test_duplicates_across_boards_are_merged(settings, api):
    copy = make_job("wttj:9", "Stage DevOps Cloud AWS (H/F)", found_hours_ago=1.5)
    api.get("/api/jobs").respond(json=[JOBS[0], copy])
    data = (await call(settings, "search_jobs", period="all")).structured_content
    assert [j["key"] for j in data["jobs"]] == ["linkedin:1"]
    assert data["jobs"][0]["also_on"][0]["source"] == "Welcome to the Jungle"
    raw = await call(settings, "search_jobs", period="all", merge_duplicates=False)
    assert raw.structured_content["total_matching"] == 2


async def test_bad_dates_are_a_tool_error(settings, api):
    result = await call(settings, "search_jobs", date_from="14/12/2026")
    assert result.is_error
    assert "YYYY-MM-DD" in result.content[0].text


async def test_truncated_window_is_flagged(settings, api):
    many = [make_job(f"linkedin:{i}", "Stage DevOps", found_hours_ago=0.01) for i in range(500)]
    api.get("/api/jobs").respond(json=many)
    result = await call(settings, "search_jobs", period="today")
    assert "may be missing" in result.structured_content["note"]


async def test_get_job(settings, api):
    result = await call(settings, "get_job", job_key="linkedin:1")
    assert result.structured_content["title"] == "Stage DevOps Cloud AWS"
    assert result.structured_content["alert"]["status"] == "pending"
    missing = await call(settings, "get_job", job_key="linkedin:999")
    assert missing.is_error


async def test_job_stats(settings, api):
    data = (await call(settings, "job_stats", period="last_7_days")).structured_content
    assert data["total"] == 4
    assert data["per_source"] == {"LinkedIn": 2, "HelloWork": 1, "Welcome to the Jungle": 1}
    assert data["per_saved_search"] == {"DevOps": 2, "Java": 1}
    assert data["applied"] == 1 and data["priority_companies"] == 1


async def test_list_searches(settings, api):
    data = (await call(settings, "list_searches")).structured_content
    search = data["searches"][0]
    assert search["name"] == "DevOps"
    assert search["sources"] == ["LinkedIn", "HelloWork"]
    assert search["check_every"] == "5 min"
    assert search["excludes"] == ["senior"]


async def test_app_health(settings, api):
    data = (await call(settings, "app_health")).structured_content
    assert data["overall"] == "healthy"
    assert data["sources_monitored"] == 2
    assert data["sources"] == [] and len(data["healthy_sources"]) == 2
    full = (await call(settings, "app_health", detail=True)).structured_content
    assert len(full["sources"]) == 2


async def test_unreachable_app_is_a_readable_error(settings):
    import httpx

    with respx.mock(base_url=BASE) as mock:
        mock.post("/api/auth/login").mock(side_effect=httpx.ConnectError("down"))
        result = await call(settings, "app_health")
    assert result.is_error
    assert "unreachable" in result.content[0].text
