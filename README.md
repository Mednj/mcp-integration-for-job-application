# MCP integration for job application

An [MCP](https://modelcontextprotocol.io) server that lets an AI agent (Claude Desktop,
Claude Code or any MCP client) query my **[Job Watcher](https://github.com/Mednj/job-watcher)**
app in plain language: today's offers, this week's DevOps internships, Java offers from
LinkedIn, how many offers each board produced, and whether the app itself is healthy.

An illustrative exchange (fictional companies):

```text
You:    How healthy is Job Watcher right now?
Agent:  Degraded. The scanner is running and 5 of 6 sources are on schedule, but
        France Travail has been failing for 28 min (HTTP 503 from its API), so its
        Java search is not being refreshed. Telegram delivery is fine: median 4 s
        from discovery to alert, no failed deliveries.

You:    Show me this week's DevOps internships, best first.
Agent:  1. Stage DevOps - Cloud AWS, Nordwave Systems, Lyon (LinkedIn, today)
        2. Stagiaire Ingénieur DevOps Kubernetes, Pixel Rail, Villeurbanne (HelloWork)
        3. Stage SRE / Platform Engineer, Kestrel Data, Paris (WTTJ, matched via "SRE")
```

The agent decides which tools to call and how to present the results; the app stays
unchanged and unaware of the agent.

## Architecture

```mermaid
flowchart LR
    U[User] -- natural language --> A[AI agent<br/>Claude Desktop / Claude Code]
    A -- "MCP over stdio<br/>(tools, JSON results)" --> M[job-watcher-mcp<br/>this repo, runs locally]
    M -- "HTTPS REST + Bearer session<br/>read-only GET calls" --> J[Job Watcher<br/>FastAPI + SQLite, home server]
    J -- scrapes --> B[(Job boards<br/>LinkedIn, HelloWork, WTTJ,<br/>France Travail, JobTeaser...)]
    J -- alerts --> T[Telegram]
```

- **The MCP server is a thin, read-only adapter.** It signs in to Job Watcher's existing
  REST API with a normal user account, so the app needed **no code change and no
  redeployment**.
- **The same tools run locally or remotely.** Locally over stdio; remotely over
  Streamable HTTP with OAuth 2.1, mounted inside Job Watcher (see below).
- **Logic is split from I/O.** `queries.py` (periods, keyword matching, formatting) and
  `health.py` (health verdicts) are pure functions; `client.py` handles HTTP and
  sessions; `server.py` only wires tools.

## Tools

| Tool | Answers | Notes |
|---|---|---|
| `search_jobs` | "today's offers", "this week's DevOps offers", "Java internships from LinkedIn" | Periods `today`, `yesterday`, `this_week`, `last_7_days`, `last_30_days`, `all` or explicit dates, computed in the user's time zone. Filters by keyword, board, saved search, match quality, applied or not. The same offer posted on several boards is shown once, with the other boards under `also_on`. |
| `get_job` | "tell me more about the second one" | Full record by job key: dates, match tier, alert delivery, application status, link. |
| `job_stats` | "how many offers this week, from which boards?" | Counts per day, board, saved search and match tier. |
| `list_searches` | "what am I monitoring, and how often?" | Keywords, equivalent terms, exclusions, boards, interval, last result. |
| `app_health` | "is the app healthy?" | Overall verdict with reasons, scanner state, per-source status, alert delivery, monitoring events. By default only sources needing attention are detailed (healthy ones are listed by name), which keeps the answer small with dozens of sources; `detail=true` returns every source. |

There is also a `daily_briefing` prompt: health in one line, then today's offers ranked.

All tools carry the MCP `readOnlyHint` annotation, and the server only issues `GET`
requests after signing in.

### How "type" matching works

Job Watcher stores titles, not full descriptions, so keywords match **job titles**
on whole words, ignoring case and accents (`java` never matches `JavaScript`).
Each keyword expands to a small family of equivalents: `devops` also finds *SRE*,
*Platform Engineer*, *CI/CD*; `java` also finds *Spring*, *JEE*; `ia`/`ai` also
finds *Machine Learning*, *LLM*. If the keyword is the name of a saved search,
offers found by that search and its own synonyms count too. Each result says which
term matched (`matched_on`), so the agent can explain its answer.

### How health is judged

`app_health` reuses Job Watcher's own failure and stall detection (the
`source_issues` the dashboard shows), so the agent never contradicts the app. For
each monitored board it adds:

- status: `ok`, `retrying` (recent errors below the alert threshold), `failing`,
  `stalled` (overdue with no error), `cooling_down` (rate-limit protection);
- last check and last success compared with the search's interval (`on_schedule`);
- 7-day volume and median delays (published to alert, found to alert).

It also covers the scanner itself (`down` if it is not running), the Telegram alert
queue (pending, failed, median and p95 delivery time) and, for admin accounts, open
incidents and recent monitoring events. The verdict is `healthy`, `degraded` or
`down`, always with human-readable reasons.

## Two ways to run it

| | Local (stdio) | Remote (Streamable HTTP + OAuth) |
|---|---|---|
| Where it runs | Launched by Claude Desktop / Claude Code on your computer | Inside Job Watcher on the home server, at `https://<job-watcher>/mcp` |
| Usable from | That computer only | claude.ai on the web, Claude Desktop and the **mobile apps**, as a custom connector |
| Sign-in | Username/password in the client config | OAuth 2.1: you sign in once with your Job Watcher account; Claude only ever holds opaque tokens |
| Code | `job_watcher_mcp.server` | `job_watcher_mcp.remote`, same tools |

### Remote mode in detail

```mermaid
sequenceDiagram
    participant C as Claude (Anthropic cloud)
    participant M as /mcp + OAuth (inside Job Watcher)
    participant J as Job Watcher API
    C->>M: POST /mcp (no token)
    M-->>C: 401 + resource metadata pointer
    C->>M: register client (DCR), /authorize with PKCE S256
    M-->>C: redirect to sign-in page
    Note over C,M: user signs in with their Job Watcher account
    M->>J: POST /api/auth/login (Job Watcher's own checks + rate limit)
    M-->>C: code, then access token (1 h) + rotating refresh token (30 days)
    C->>M: tools/call with Bearer token
    M->>J: GET /api/... as that user (in-process, read-only)
```

- **Job Watcher accounts are the identity provider.** The sign-in page checks the
  username and password with Job Watcher's own login endpoint (and its rate limit).
  The Job Watcher session stays on the server; Claude only receives opaque tokens.
- **Tokens:** access 1 h, refresh 30 days (the life of a Job Watcher session),
  rotated on every use; codes are single-use, PKCE S256 is mandatory, and all
  secrets are stored as SHA-256 hashes in a separate SQLite file.
- **Per-user data:** each person who connects sees only their own searches and offers.
- **Expired sessions disconnect cleanly:** if Job Watcher rejects the session, the
  connector's tokens are revoked, so Claude asks to sign in again.
- **CDN-friendly:** plain JSON responses and stateless HTTP, so a proxy such as
  Cloudflare has nothing to buffer.
- **In-process:** Job Watcher mounts the app and passes an ASGI transport, so the
  tools call its REST API without a network hop. `build_remote_app(api_url=...)`
  runs the same code as a separate service.

To add it in Claude: **Customize → Connectors → Add custom connector**, URL
`https://<your-job-watcher>/mcp`, then **Connect** and sign in. It then works in the
mobile apps too.

## Install locally (Claude Desktop)

Requires Python 3.11+.

```powershell
git clone https://github.com/Mednj/mcp-integration-for-job-application
cd mcp-integration-for-job-application
python -m venv .venv
.venv\Scripts\python -m pip install -e .
```

In Claude Desktop, open **Settings → Developer → Edit Config** and add the server
(see [`examples/claude_desktop_config.json`](examples/claude_desktop_config.json)):

```json
{
  "mcpServers": {
    "job-watcher": {
      "command": "C:\\path\\to\\mcp-integration-for-job-application\\.venv\\Scripts\\python.exe",
      "args": ["-m", "job_watcher_mcp"],
      "env": {
        "JOB_WATCHER_URL": "https://job-watcher.example.com",
        "JOB_WATCHER_USERNAME": "your-user",
        "JOB_WATCHER_PASSWORD": "your-password",
        "JOB_WATCHER_TIMEZONE": "Europe/Paris"
      }
    }
  }
}
```

Restart Claude Desktop; the tools appear under the connectors menu. For Claude Code:
`claude mcp add job-watcher -e JOB_WATCHER_URL=... -e JOB_WATCHER_USERNAME=... -e JOB_WATCHER_PASSWORD=... -- python -m job_watcher_mcp`.

| Variable | Required | Meaning |
|---|---|---|
| `JOB_WATCHER_URL` | yes | Base URL of the Job Watcher instance |
| `JOB_WATCHER_USERNAME` / `JOB_WATCHER_PASSWORD` | yes | Account whose searches and offers are read |
| `JOB_WATCHER_TIMEZONE` | no | Time zone for "today"/"this week" (default `Europe/Paris`) |
| `JOB_WATCHER_TIMEOUT` | no | HTTP timeout in seconds (default 20) |

**Security note:** the password sits in the MCP client's config file on your
machine. The server keeps the session token in memory only, signs in again only on
expiry (Job Watcher allows 10 sign-ins per 15 minutes) and never writes to the app.
Remote mode avoids this entirely: you sign in through OAuth and no password is stored.

## Try it without a real instance

`dev/demo_job_watcher.py` starts the **real Job Watcher code** with synthetic offers
(ten fictional internships over the last ten days, one failing board, one incident)
and scanning disabled, so nothing is fetched from real job boards:

```bash
git clone https://github.com/Mednj/job-watcher ../job-watcher
pip install -r ../job-watcher/requirements.txt -e ".[dev]"
python dev/demo_job_watcher.py --job-watcher-src ../job-watcher --port 8765
# then point the MCP server at http://127.0.0.1:8765 with admin / demo-password
```

The demo reports the app as `down` because its scanner is deliberately off.

## Tests

```bash
pip install -e ".[dev]"
pytest                                    # unit + MCP-level tests (mocked HTTP)
JOB_WATCHER_SRC=../job-watcher pytest     # + end-to-end against the real app
```

- **Remote mode:** the full OAuth flow in-process (discovery and 401 challenge,
  registration, PKCE, sign-in, deny, single-use codes, refresh rotation, revocation
  when the Job Watcher session expires, hashed storage) and tools over HTTP.
- **Unit tests:** periods in local time (midnight, Monday, UTC offsets), keyword
  matching, health verdicts for healthy, failing, retrying, stalled, cooldown and
  stopped-scanner cases, session handling (single sign-in, re-sign-in on 401,
  readable errors).
- **MCP tests:** a real MCP client connected in-process lists and calls every tool.
- **End-to-end:** the seeded Job Watcher app runs in-process, the MCP server is
  launched as a **stdio subprocess** exactly like Claude Desktop does, and raw
  JSON-RPC (2025-06-18 handshake) checks `initialize`, `tools/list` and `tools/call`.

GitHub Actions runs lint (ruff) and all tests, including the end-to-end suite
against the current `Mednj/job-watcher` code, on every push.

## Limits

- Job Watcher does not store job descriptions; the agent opens the offer's link
  when it needs one.
- The API returns the newest 500 offers per call; a result says so when an older
  part of the requested period may be cut off.
- Read-only by design: marking offers as applied stays in the dashboard or Telegram.

## Roadmap

- A second MCP server for my CV PDF Maker (extract an offer's skills, take my
  selection, generate the tailored PDF), so one agent can go from "today's best
  offer" to a tailored CV, with each app unaware of the other.

## License

MIT
