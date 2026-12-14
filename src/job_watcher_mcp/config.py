"""Settings read from environment variables (set them in the MCP client's config)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class Settings:
    url: str
    username: str
    password: str
    timezone: str = "Europe/Paris"
    timeout: float = 20.0

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        env = dict(os.environ if env is None else env)
        missing = [
            name
            for name in ("JOB_WATCHER_URL", "JOB_WATCHER_USERNAME", "JOB_WATCHER_PASSWORD")
            if not env.get(name, "").strip()
        ]
        if missing:
            raise ValueError("Missing environment variable(s): " + ", ".join(missing))
        timezone = env.get("JOB_WATCHER_TIMEZONE", "").strip() or "Europe/Paris"
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown time zone in JOB_WATCHER_TIMEZONE: {timezone}") from None
        return cls(
            url=env["JOB_WATCHER_URL"].strip().rstrip("/"),
            username=env["JOB_WATCHER_USERNAME"].strip(),
            password=env["JOB_WATCHER_PASSWORD"],
            timezone=timezone,
            timeout=float(env.get("JOB_WATCHER_TIMEOUT", "") or 20),
        )
