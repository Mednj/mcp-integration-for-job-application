"""End-to-end: the real Job Watcher app (seeded demo data) behind the MCP server.

Needs a job-watcher checkout: set JOB_WATCHER_SRC=/path/to/job-watcher and install
its requirements. Skipped otherwise. CI checks out Mednj/job-watcher for this.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

SRC = os.environ.get("JOB_WATCHER_SRC")
pytestmark = pytest.mark.skipif(not SRC, reason="JOB_WATCHER_SRC not set")
ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def live_url(tmp_path_factory):
    import uvicorn

    sys.path.insert(0, str(ROOT / "dev"))
    from demo_job_watcher import build_app

    database = tmp_path_factory.mktemp("jw") / "demo.sqlite3"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(SRC, str(database)), host="127.0.0.1", port=port, log_level="warning"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def live_settings(live_url):
    from job_watcher_mcp.config import Settings

    return Settings(url=live_url, username="admin", password="demo-password")


async def tool(settings, name, **args):
    from mcp import Client

    from job_watcher_mcp.server import create_server

    async with Client(create_server(settings)) as client:
        result = await client.call_tool(name, args)
    assert not result.is_error, result.content
    return result.structured_content


async def test_offers_by_period_and_type(live_settings):
    today = await tool(live_settings, "search_jobs", period="today")
    week = await tool(live_settings, "search_jobs", period="last_7_days")
    # Just after midnight the demo's newest offers are all from yesterday.
    assert 0 <= today["total_matching"] < week["total_matching"] == 9
    devops = await tool(live_settings, "search_jobs", period="last_30_days", keywords=["devops"])
    titles = {j["title"] for j in devops["jobs"]}
    assert "Stage SRE / Platform Engineer" in titles
    assert "Stage CI/CD & automatisation" in titles
    java = await tool(live_settings, "search_jobs", period="last_30_days", keywords=["java"])
    assert {j["company"] for j in java["jobs"]} == {
        "Banque Rhodanienne",
        "Atelier Numérique",
        "Helios Assurances",
    }


async def test_get_job_and_stats(live_settings):
    job = await tool(live_settings, "get_job", job_key="linkedin:4101")
    assert job["alert"]["status"] == "sent" and job["source"] == "LinkedIn"
    stats = await tool(live_settings, "job_stats", period="all")
    assert stats["total"] == 10 and stats["applied"] == 1


async def test_applications_against_the_real_api(live_settings):
    answer = await tool(live_settings, "list_applications")
    assert [a["key"] for a in answer["applications"]] == ["linkedin:4103"]


async def test_health_reports_the_failing_source(live_settings):
    report = await tool(live_settings, "app_health")
    # The demo runs without the scanner, which the report must say.
    assert report["overall"] == "down"
    failing = next(s for s in report["sources"] if s["source"] == "France Travail")
    assert failing["status"] == "failing"
    assert "503" in failing["last_error"]
    assert report["open_incidents"][0]["source"] == "France Travail"
    assert report["recent_events"][0]["title"] == "France Travail checks are failing"


def test_stdio_server_with_a_2025_client_handshake(live_url):
    """Launch the server as Claude Desktop does and speak raw JSON-RPC over stdio."""
    env = {
        **os.environ,
        "JOB_WATCHER_URL": live_url,
        "JOB_WATCHER_USERNAME": "admin",
        "JOB_WATCHER_PASSWORD": "demo-password",
    }
    proc = subprocess.Popen(
        [sys.executable, "-m", "job_watcher_mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )

    def send(message):
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()

    def receive():
        line = proc.stdout.readline()
        assert line, proc.stderr.read()
        return json.loads(line)

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "claude-desktop-like", "version": "1"},
                },
            }
        )
        init = receive()
        assert init["result"]["serverInfo"]["name"] == "job-watcher"
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"] for t in receive()["result"]["tools"]}
        assert "app_health" in tools
        send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "search_jobs", "arguments": {"period": "last_7_days"}},
            }
        )
        result = receive()["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["total_matching"] == 9
    finally:
        proc.stdin.close()
        proc.terminate()
        proc.wait(5)
