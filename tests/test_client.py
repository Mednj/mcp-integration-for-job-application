import httpx
import pytest
import respx
from conftest import BASE

from job_watcher_mcp.client import JobWatcherClient, JobWatcherError

LOGIN = {"token": "t1", "user": {"id": 1, "username": "mohamed", "role": "user"}}


@respx.mock
async def test_signs_in_once_and_reuses_the_token(settings):
    login = respx.post(f"{BASE}/api/auth/login").respond(json=LOGIN)
    status = respx.get(f"{BASE}/api/status").respond(json={"ok": True})
    client = JobWatcherClient(settings)
    await client.status()
    await client.status()
    assert login.call_count == 1
    assert status.calls[0].request.headers["authorization"] == "Bearer t1"
    await client.aclose()


@respx.mock
async def test_signs_in_again_when_the_session_expired(settings):
    respx.post(f"{BASE}/api/auth/login").mock(
        side_effect=[
            httpx.Response(200, json=LOGIN),
            httpx.Response(200, json={**LOGIN, "token": "t2"}),
        ]
    )
    respx.get(f"{BASE}/api/status").mock(
        side_effect=[
            httpx.Response(401, json={"detail": "Sign in to continue"}),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    client = JobWatcherClient(settings)
    assert await client.status() == {"ok": True}
    await client.aclose()


@respx.mock
async def test_wrong_credentials_are_explained(settings):
    respx.post(f"{BASE}/api/auth/login").respond(401, json={"detail": "nope"})
    client = JobWatcherClient(settings)
    with pytest.raises(JobWatcherError, match="rejected the username or password"):
        await client.status()
    await client.aclose()


@respx.mock
async def test_unreachable_server_is_explained(settings):
    respx.post(f"{BASE}/api/auth/login").mock(side_effect=httpx.ConnectError("refused"))
    client = JobWatcherClient(settings)
    with pytest.raises(JobWatcherError, match="unreachable"):
        await client.status()
    await client.aclose()


@respx.mock
async def test_monitoring_events_skipped_for_non_admins(settings):
    respx.post(f"{BASE}/api/auth/login").respond(json=LOGIN)
    events = respx.get(f"{BASE}/api/monitoring/events")
    client = JobWatcherClient(settings)
    assert await client.monitoring_events() is None
    assert not events.called
    await client.aclose()


@respx.mock
async def test_api_errors_carry_the_detail(settings):
    respx.post(f"{BASE}/api/auth/login").respond(json=LOGIN)
    respx.get(f"{BASE}/api/jobs").respond(422, json={"detail": "bad sort"})
    client = JobWatcherClient(settings)
    with pytest.raises(JobWatcherError, match="HTTP 422.*bad sort"):
        await client.jobs()
    await client.aclose()
