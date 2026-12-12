"""Read Claude plan-limit utilisation from the OAuth usage endpoint."""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import config, db

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


@dataclass
class Usage:
    ok: bool
    five_hour: float | None = None       # % of the 5-hour limit
    seven_day: float | None = None       # % of the weekly limit
    five_hour_reset: str | None = None
    seven_day_reset: str | None = None
    error: str | None = None


def _access_token() -> str | None:
    # A `claude setup-token` token lives in the environment, not in a file.
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    try:
        creds = json.loads(config.CLAUDE_CREDENTIALS.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return (creds.get("claudeAiOauth") or {}).get("accessToken")


def read(retries: int = 3) -> Usage:
    """Current plan utilisation.

    Retried, because the endpoint intermittently refuses right after a burst of API
    work - which is exactly when a run finishes and wants its 'after' reading. A
    missing reading silently drops that run from the usage graphs.
    """
    if not config.USAGE_CAPS:
        return Usage(ok=False, error="off (set RAIN_USAGE_CAPS=1 to read plan usage)")
    last = "unknown error"
    for attempt in range(retries):
        token = _access_token()   # re-read: the CLI may have refreshed it mid-run
        if not token:
            last = "no Claude OAuth token found"
        else:
            req = urllib.request.Request(
                USAGE_URL,
                headers={
                    "Authorization": f"Bearer {token}",
                    "anthropic-beta": "oauth-2025-04-20",
                    "User-Agent": "rain/0.1",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                five = payload.get("five_hour") or {}
                seven = payload.get("seven_day") or {}
                return Usage(
                    ok=True,
                    five_hour=five.get("utilization"),
                    seven_day=seven.get("utilization"),
                    five_hour_reset=five.get("resets_at"),
                    seven_day_reset=seven.get("resets_at"),
                )
            except urllib.error.HTTPError as exc:
                last = f"HTTP {exc.code}"
                if exc.code == 429:
                    # Asked to wait, often for most of an hour: asking again within
                    # seconds cannot help and may lengthen the wait.
                    wait = exc.headers.get("Retry-After")
                    return Usage(ok=False, error=last + (f", retry after {wait}s" if wait else ""))
            except (urllib.error.URLError, TimeoutError, OSError,
                    json.JSONDecodeError) as exc:
                last = f"{type(exc).__name__}: {exc}"
        if attempt < retries - 1:
            time.sleep(3 * (attempt + 1))
    return Usage(ok=False, error=last)


def snapshot(conn: sqlite3.Connection, phase: str, run_id: int | None = None) -> Usage:
    """Record current utilisation. A failure is logged rather than passing unnoticed."""
    u = read()
    if u.ok:
        conn.execute(
            "INSERT INTO usage_snapshots(ts, phase, run_id, five_hour, seven_day, "
            "five_hour_reset, seven_day_reset) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (db.now(), phase, run_id, u.five_hour, u.seven_day,
             u.five_hour_reset, u.seven_day_reset),
        )
        conn.commit()
    elif config.USAGE_CAPS:
        db.log(conn, run_id, "warn",
               f"could not read plan usage ({phase}): {u.error} - "
               "this run will be missing from the usage graphs")
    return u


def latest(conn: sqlite3.Connection, run_id: int) -> Usage | None:
    """The most recent stored reading for a run, whatever its phase."""
    row = conn.execute(
        "SELECT five_hour, seven_day FROM usage_snapshots WHERE run_id = ? "
        "ORDER BY id DESC LIMIT 1", (run_id,)
    ).fetchone()
    if row is None:
        return None
    return Usage(ok=True, five_hour=row["five_hour"], seven_day=row["seven_day"])
