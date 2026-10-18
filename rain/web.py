"""The rain website: feed, search, settings."""
from __future__ import annotations

import html
import json
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import (HTMLResponse, JSONResponse, PlainTextResponse,
                               RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeTimedSerializer

from . import charts, config, crashpad, db, digest, mdlite, pipeline, prompts, ranking, threat

HERE = Path(__file__).parent
TEMPLATES = Jinja2Templates(directory=str(HERE / "templates"))
STATIC = HERE / "static"

COOKIE = "rain_session"
COOKIE_MAX_AGE = 400 * 24 * 3600
PAGE_SIZE = 25

app = FastAPI(title="rain", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")

_serializer: URLSafeTimedSerializer | None = None
_order_cache: dict[str, Any] = {"key": None, "order": [], "ts": 0.0}


def serializer() -> URLSafeTimedSerializer:
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(config.session_secret(), salt="rain-session")
    return _serializer


def get_conn() -> sqlite3.Connection:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


# --- auth -------------------------------------------------------------------

def is_authed(request: Request) -> bool:
    token = request.cookies.get(COOKIE)
    if not token:
        return False
    try:
        serializer().loads(token, max_age=COOKIE_MAX_AGE)
    except BadSignature:
        return False
    return True


@app.middleware("http")
async def auth_gate(request: Request, call_next):
    path = request.url.path
    public = (
        path in ("/login", "/sw.js", "/manifest.webmanifest", "/healthz")
        or path.startswith("/static/")
    )
    if not public and not is_authed(request):
        if path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return RedirectResponse("/login", status_code=303)
    response = await call_next(request)
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    elif not path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, bad: int = 0):
    if is_authed(request):
        return RedirectResponse("/", status_code=303)
    return TEMPLATES.TemplateResponse(
        request, "login.html", {"bad": bool(bad), "configured": bool(config.password_hash())}
    )


@app.post("/login")
def login(request: Request, password: str = Form("")):
    stored = config.password_hash()
    # Constant-ish time: always run the hash comparison path.
    if not stored or not config.verify_password(password, stored):
        time.sleep(1.0)
        return RedirectResponse("/login?bad=1", status_code=303)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(
        COOKIE,
        serializer().dumps({"ok": True}),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        secure=True,
        samesite="lax",
        path="/",
    )
    return response


@app.post("/logout")
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE, path="/")
    return response


# --- droplet serialisation --------------------------------------------------

def _host(url: str | None) -> str:
    if not url:
        return ""
    try:
        return re.sub(r"^www\.", "", urlsplit(url).netloc.lower())
    except ValueError:
        return ""


def _friendly_date(value: str | None) -> str:
    if not value:
        return ""
    try:
        dt = datetime.strptime(value[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return value[:10]
    today = datetime.utcnow().date()
    delta = (today - dt.date()).days
    if delta == 0:
        return "today"
    if delta == 1:
        return "yesterday"
    if delta < 7:
        return f"{delta} days ago"
    if dt.year == today.year:
        return dt.strftime("%-d %b")
    return dt.strftime("%-d %b %Y")


def serialize(row: sqlite3.Row, *, has_next: bool = False, snippet: str | None = None) -> dict:
    links = []
    try:
        links = json.loads(row["links"] or "[]")
    except (json.JSONDecodeError, TypeError):
        links = []
    body = row["body"] or ""
    return {
        "id": row["id"],
        "title": row["title"],
        "body_html": mdlite.render(body),
        "lead": mdlite.plain(body),
        "links": [l for l in links if isinstance(l, dict)],
        "priority": round(row["adj_priority"], 1),
        "raw_priority": row["priority"],
        "rank": row["rank_in_source"],
        "read": bool(row["is_read"]),
        "source": {
            "id": row["source_id"],
            "kind": row["source_kind"],
            "title": row["source_title"] or row["source_url"] or "#rain block",
            "author": row["source_author"] or "",
            "url": row["source_url"],
            "host": _host(row["source_url"]),
            "summary": row["summary"] or "",
            "block_text": row["block_text"] or "",
            "date": row["last_seen"],
            "date_label": _friendly_date(row["last_seen"]),
            "droplet_count": row["droplet_count"],
            "hidden": bool(row["source_hidden"]),
        },
        "has_next": has_next,
        "snippet": snippet,
    }


DROPLET_SELECT = """
SELECT d.id, d.title, d.body, d.priority, d.rank_in_source, d.adj_priority, d.links,
       d.source_id,
       s.kind AS source_kind, s.title AS source_title, s.url AS source_url,
       s.author AS source_author, s.summary, s.block_text, s.last_seen,
       s.hidden_at AS source_hidden,
       (SELECT COUNT(*) FROM reads r WHERE r.droplet_id = d.id) AS is_read,
       (SELECT COUNT(*) FROM droplets x WHERE x.source_id = d.source_id) AS droplet_count
FROM droplets d JOIN sources s ON s.id = d.source_id
"""


def ordered_ids(conn: sqlite3.Connection) -> list[int]:
    """Feed order, cached briefly since it is recomputed for every page."""
    counts = conn.execute(
        "SELECT (SELECT COUNT(*) FROM droplets) AS d, (SELECT MAX(id) FROM droplets) AS m, "
        "(SELECT COUNT(*) FROM feed_order) AS f, "
        "(SELECT MAX(created_at) FROM feed_order) AS fc, "
        "(SELECT COUNT(*) FROM reads) AS r, "
        "(SELECT COUNT(*) FROM sources WHERE hidden_at IS NOT NULL) AS h"
    ).fetchone()
    key = (f"{counts['d']}|{counts['m']}|{counts['f']}|{counts['fc']}"
           f"|{counts['r']}|{counts['h']}"
           f"|{ranking.gravity(conn)}|{ranking.fatigue(conn)}")
    now = time.time()
    if _order_cache["key"] == key and now - _order_cache["ts"] < 60:
        return _order_cache["order"]
    order = ranking.feed_order(conn)
    _order_cache.update(key=key, order=order, ts=now)
    return order


def invalidate_order() -> None:
    _order_cache.update(key=None, order=[], ts=0.0)


def fetch_page(conn: sqlite3.Connection, offset: int, limit: int) -> list[dict]:
    order = ordered_ids(conn)
    window = order[offset : offset + limit]
    if not window:
        return []
    rows = conn.execute(
        DROPLET_SELECT + f"WHERE d.id IN ({','.join('?' * len(window))})", window
    ).fetchall()
    by_id = {r["id"]: r for r in rows}

    # A droplet has a "next from source" if a sibling sits further down the order.
    position = {did: i for i, did in enumerate(order)}
    siblings: dict[int, list[int]] = {}
    for did in order:
        row = by_id.get(did)
        if row is not None:
            siblings.setdefault(row["source_id"], [])
    if siblings:
        sib_rows = conn.execute(
            "SELECT id, source_id FROM droplets WHERE source_id IN "
            f"({','.join('?' * len(siblings))})",
            list(siblings),
        ).fetchall()
        for r in sib_rows:
            siblings[r["source_id"]].append(r["id"])

    out = []
    for did in window:
        row = by_id.get(did)
        if row is None:
            continue
        pos = position.get(did, 0)
        has_next = any(
            position.get(sid, -1) > pos for sid in siblings.get(row["source_id"], [])
        )
        out.append(serialize(row, has_next=has_next))
    return out


# --- feed -------------------------------------------------------------------

@app.on_event("startup")
def _startup() -> None:
    """Create the schema once, rather than on every page view."""
    config.ensure_dirs()
    conn = db.connect()
    try:
        db.init(conn)
    finally:
        conn.close()


@app.get("/", response_class=HTMLResponse)
def feed(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    droplets = fetch_page(conn, 0, PAGE_SIZE)
    # The count is what the feed actually holds, so it drops as you read.
    total = len(ordered_ids(conn))
    read_count = conn.execute("SELECT COUNT(*) AS c FROM reads").fetchone()["c"]
    return TEMPLATES.TemplateResponse(
        request,
        "feed.html",
        {
            "droplets": droplets,
            "total": total,
            "read_count": read_count,
            "page_size": PAGE_SIZE,
            "version": feed_version(conn),
            "show_priority": db.get_setting(conn, "ui.show_priority", "0") == "1",
            "has_custom_order": conn.execute(
                "SELECT COUNT(*) AS c FROM feed_order"
            ).fetchone()["c"] > 0,
        },
    )


@app.get("/api/feed")
def api_feed(offset: int = 0, limit: int = PAGE_SIZE,
             conn: sqlite3.Connection = Depends(get_conn)):
    limit = max(1, min(limit, 100))
    return {"droplets": fetch_page(conn, max(0, offset), limit),
            "version": feed_version(conn)}


@app.post("/api/next/{droplet_id}")
def api_next(droplet_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    """Pin the source's next droplet directly after this one, persistently."""
    nxt = ranking.next_from_source(conn, droplet_id)
    if nxt is None:
        return {"droplet": None}
    ranking.pin_after(conn, nxt, droplet_id)
    invalidate_order()
    row = conn.execute(DROPLET_SELECT + "WHERE d.id = ?", (nxt,)).fetchone()
    order = ordered_ids(conn)
    position = {did: i for i, did in enumerate(order)}
    sibs = [
        r["id"] for r in conn.execute(
            "SELECT id FROM droplets WHERE source_id = ?", (row["source_id"],))
    ]
    has_next = any(position.get(s, -1) > position.get(nxt, 0) for s in sibs)
    return {"droplet": serialize(row, has_next=has_next)}


@app.post("/api/reset-order")
def api_reset_order(conn: sqlite3.Connection = Depends(get_conn)):
    n = ranking.reset_order(conn)
    invalidate_order()
    return {"cleared": n}


# --- read state and hidden sources ------------------------------------------
#
# Both drop things out of the feed without deleting anything: the droplets stay in the
# database and stay searchable. Each endpoint returns the new feed version so the
# calling tab does not then mistake its own edit for someone else's and reload.

@app.post("/api/read/{droplet_id}")
def api_read(droplet_id: int, dwell_ms: int = 0,
             conn: sqlite3.Connection = Depends(get_conn)):
    if conn.execute("SELECT 1 FROM droplets WHERE id = ?", (droplet_id,)).fetchone() is None:
        raise HTTPException(status_code=404, detail="no such droplet")
    conn.execute(
        "INSERT INTO reads(droplet_id, read_at, dwell_ms) VALUES (?, ?, ?) "
        "ON CONFLICT(droplet_id) DO UPDATE SET read_at = excluded.read_at, "
        "dwell_ms = MAX(reads.dwell_ms, excluded.dwell_ms)",
        (droplet_id, db.now(), max(0, dwell_ms)),
    )
    conn.commit()
    invalidate_order()
    return {"read": True, "id": droplet_id, "version": feed_version(conn)}


@app.post("/api/unread/{droplet_id}")
def api_unread(droplet_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM reads WHERE droplet_id = ?", (droplet_id,))
    conn.commit()
    invalidate_order()
    return {"read": False, "id": droplet_id, "version": feed_version(conn)}


@app.post("/api/source/{source_id}/hide")
def api_hide_source(source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    row = conn.execute("SELECT id, title, url, key FROM sources WHERE id = ?",
                       (source_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="no such source")
    conn.execute("UPDATE sources SET hidden_at = ?, updated_at = ? WHERE id = ?",
                 (db.now(), db.now(), source_id))
    conn.commit()
    invalidate_order()
    dropped = conn.execute(
        "SELECT COUNT(*) AS c FROM droplets WHERE source_id = ?", (source_id,)
    ).fetchone()["c"]
    return {"hidden": True, "id": source_id, "droplets": dropped,
            "title": row["title"] or row["url"] or row["key"],
            "version": feed_version(conn)}


@app.post("/api/source/{source_id}/unhide")
def api_unhide_source(source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("UPDATE sources SET hidden_at = NULL, updated_at = ? WHERE id = ?",
                 (db.now(), source_id))
    conn.commit()
    invalidate_order()
    return {"hidden": False, "id": source_id, "version": feed_version(conn)}


# --- search -----------------------------------------------------------------

FTS_SAFE = re.compile(r"[^\w\s'-]", re.UNICODE)


def fts_query(raw: str) -> str:
    """Turn free text into a safe FTS5 query with prefix matching on the last token."""
    cleaned = FTS_SAFE.sub(" ", raw or "").strip()
    tokens = [t for t in cleaned.split() if t]
    if not tokens:
        return ""
    parts = [f'"{t}"' for t in tokens[:-1]]
    parts.append(f'"{tokens[-1]}"*')
    return " AND ".join(parts)


@app.get("/api/search")
def api_search(q: str = "", limit: int = 40, conn: sqlite3.Connection = Depends(get_conn)):
    query = fts_query(q)
    if not query:
        return {"droplets": [], "query": q}
    limit = max(1, min(limit, 100))
    try:
        rows = conn.execute(
            DROPLET_SELECT
            + """
            JOIN droplet_fts f ON f.rowid = d.id
            WHERE droplet_fts MATCH ?
            ORDER BY bm25(droplet_fts, 8.0, 4.0, 2.0, 2.0), d.adj_priority DESC
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
    except sqlite3.OperationalError as exc:
        return {"droplets": [], "query": q, "error": str(exc)}

    # Sentinels rather than tags: the indexed text is raw model output, so it is escaped
    # first and only the highlight markers become HTML.
    snippets = {}
    try:
        for r in conn.execute(
            "SELECT rowid, snippet(droplet_fts, -1, char(2), char(3), '…', 22) AS s "
            "FROM droplet_fts WHERE droplet_fts MATCH ? LIMIT ?",
            (query, limit),
        ):
            marked = html.escape(r["s"] or "", quote=False)
            snippets[r["rowid"]] = (
                marked.replace("\x02", "<mark>").replace("\x03", "</mark>")
            )
    except sqlite3.OperationalError:
        pass

    return {
        "droplets": [serialize(r, snippet=snippets.get(r["id"])) for r in rows],
        "query": q,
    }


# --- version / caching ------------------------------------------------------

def feed_version(conn: sqlite3.Connection) -> str:
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM droplets) AS d, (SELECT MAX(id) FROM droplets) AS m, "
        "(SELECT COUNT(*) FROM feed_order) AS f, (SELECT COUNT(*) FROM reads) AS r, "
        "(SELECT COUNT(*) FROM sources WHERE hidden_at IS NOT NULL) AS h"
    ).fetchone()
    return f"{row['d']}.{row['m'] or 0}.{row['f']}.{row['r']}.{row['h']}"


@app.get("/api/version")
def api_version(conn: sqlite3.Connection = Depends(get_conn)):
    return {"version": feed_version(conn)}


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    return "ok"


@app.get("/sw.js")
def service_worker():
    body = (STATIC / "sw.js").read_text(encoding="utf-8")
    return Response(body, media_type="application/javascript",
                    headers={"Cache-Control": "no-cache"})


@app.get("/manifest.webmanifest")
def manifest():
    return JSONResponse(
        {
            "name": "rain",
            "short_name": "rain",
            "start_url": "/",
            "display": "standalone",
            "background_color": "#f7f5f0",
            "theme_color": "#f7f5f0",
            "icons": [
                {"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"}
            ],
        },
        headers={"Cache-Control": "public, max-age=86400"},
    )


# --- settings ---------------------------------------------------------------

def _prompt_rows(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for key in prompts.PROMPT_KEYS:
        stored = conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        value = stored["value"] if stored and stored["value"].strip() else prompts.DEFAULTS[key]
        meta = prompts.PROMPT_META[key]
        rows.append({
            "key": key,
            "label": meta["label"],
            "help": meta["help"],
            "placeholders": meta["placeholders"],
            "value": value,
            "is_default": value == prompts.DEFAULTS[key],
        })
    return rows


HEALTH_WINDOW_DAYS = 14


def _window_stats(conn: sqlite3.Connection, days: int = HEALTH_WINDOW_DAYS) -> dict:
    """Totals across the runs that actually happened in the window.

    These are throughput numbers, not corpus numbers: a source that was regenerated
    counts its droplets once per run.
    """
    cutoff = (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    agg = {"days": days, "runs": 0, "runs_failed": 0, "droplets": 0, "sources_ok": 0,
           "sources_failed": 0, "cost_usd": 0.0, "five_hour": 0.0, "seven_day": 0.0,
           "duration_s": 0.0, "usage_gaps": 0}
    for r in conn.execute(
        "SELECT status, duration_s, stats FROM runs WHERE started_at >= ?", (cutoff,)
    ):
        agg["runs"] += 1
        if r["status"] in ("failed", "aborted"):
            agg["runs_failed"] += 1
        agg["duration_s"] += r["duration_s"] or 0.0
        try:
            s = json.loads(r["stats"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        for key, field in (("droplets", "droplets"), ("sources_ok", "sources_ok"),
                           ("sources_failed", "sources_failed")):
            agg[key] += int(s.get(field) or 0)
        agg["cost_usd"] += float(s.get("cost_usd") or 0.0)
        if "five_hour_delta" in s:
            agg["five_hour"] += float(s.get("five_hour_delta") or 0.0)
            agg["seven_day"] += float(s.get("seven_day_delta") or 0.0)
        else:
            # No usage reading for this run, so its consumption is not counted here.
            agg["usage_gaps"] += 1
    agg["cost_usd"] = round(agg["cost_usd"], 2)
    agg["five_hour"] = round(agg["five_hour"], 1)
    agg["seven_day"] = round(agg["seven_day"], 1)
    agg["minutes"] = round(agg["duration_s"] / 60.0, 1)
    return agg


def _health(conn: sqlite3.Connection) -> dict:
    last = conn.execute(
        "SELECT * FROM runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    failed = conn.execute(
        "SELECT COUNT(*) AS c FROM sources WHERE status = 'failed'"
    ).fetchone()["c"]
    pending = conn.execute(
        "SELECT COUNT(*) AS c FROM sources WHERE status = 'pending'"
    ).fetchone()["c"]
    age = None
    if last and last["started_at"]:
        started = datetime.strptime(last["started_at"], "%Y-%m-%d %H:%M:%S")
        age = datetime.utcnow() - started

    status = "ok"
    if last is None:
        status = "unknown"
    elif last["status"] == "running":
        # A crashed process leaves the row 'running' forever, so time it out.
        status = "running" if age is not None and age < timedelta(hours=6) else "stale"
    elif last["status"] in ("failed", "aborted"):
        status = last["status"]
    elif age is None or age > timedelta(hours=36):
        status = "stale"

    progress = ""
    if status == "running":
        row = conn.execute(
            "SELECT msg FROM events WHERE run_id = ? ORDER BY id DESC LIMIT 1",
            (last["id"],),
        ).fetchone()
        progress = (row["msg"] if row else "") or "starting…"

    return {
        "status": status,
        "running": status == "running",
        "progress": progress,
        "elapsed_s": int(age.total_seconds()) if age else None,
        "last_run": dict(last) if last else None,
        "last_stats": json.loads(last["stats"]) if last and last["stats"] else {},
        "window": _window_stats(conn),
        "failed_sources": failed,
        "pending_sources": pending,
    }


@app.get("/api/run-status")
def api_run_status(conn: sqlite3.Connection = Depends(get_conn)):
    """Polled by the settings page while a run is in flight."""
    h = _health(conn)
    return {
        "status": h["status"],
        "running": h["running"],
        "progress": h["progress"],
        "elapsed_s": h["elapsed_s"],
        "droplets": conn.execute("SELECT COUNT(*) AS c FROM droplets").fetchone()["c"],
    }


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: str = "", conn: sqlite3.Connection = Depends(get_conn)):
    failing = conn.execute(
        "SELECT id, kind, url, key, error, attempts, last_seen FROM sources "
        "WHERE status = 'failed' ORDER BY updated_at DESC LIMIT 30"
    ).fetchall()
    logs = conn.execute(
        "SELECT e.ts, e.level, e.msg, e.run_id FROM events e ORDER BY e.id DESC LIMIT 120"
    ).fetchall()
    runs = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 30").fetchall()
    hidden = conn.execute(
        "SELECT id, title, url, key, hidden_at, "
        "(SELECT COUNT(*) FROM droplets d WHERE d.source_id = sources.id) AS droplets "
        "FROM sources WHERE hidden_at IS NOT NULL ORDER BY hidden_at DESC"
    ).fetchall()
    read = conn.execute(
        "SELECT r.droplet_id AS id, r.read_at, d.title, s.title AS source_title "
        "FROM reads r JOIN droplets d ON d.id = r.droplet_id "
        "JOIN sources s ON s.id = d.source_id ORDER BY r.read_at DESC LIMIT 40"
    ).fetchall()
    return TEMPLATES.TemplateResponse(
        request,
        "settings.html",
        {
            "prompts": _prompt_rows(conn),
            "settings": db.all_settings(conn),
            "hidden_sources": [dict(r) for r in hidden],
            "read_droplets": [dict(r) for r in read],
            "read_total": conn.execute("SELECT COUNT(*) AS c FROM reads").fetchone()["c"],
            "health": _health(conn),
            "charts": charts.build(conn),
            "failing": [dict(r) for r in failing],
            "logs": [dict(r) for r in logs],
            "runs": [dict(r) for r in runs],
            "saved": saved,
            "totals": {
                "droplets": conn.execute("SELECT COUNT(*) AS c FROM droplets").fetchone()["c"],
                "sources": conn.execute("SELECT COUNT(*) AS c FROM sources").fetchone()["c"],
                "ok_sources": conn.execute(
                    "SELECT COUNT(*) AS c FROM sources WHERE status='ok'").fetchone()["c"],
            },
        },
    )


@app.post("/settings/prompts")
async def save_prompts(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    form = await request.form()
    for key in prompts.PROMPT_KEYS:
        if key in form:
            db.save_prompt(conn, key, str(form[key]))
    return RedirectResponse("/settings?saved=prompts#prompts", status_code=303)


@app.post("/settings/prompt-reset")
def reset_prompt(key: str = Form(...), conn: sqlite3.Connection = Depends(get_conn)):
    if key in prompts.DEFAULTS:
        db.save_prompt(conn, key, prompts.DEFAULTS[key])
    return RedirectResponse("/settings?saved=prompts#prompts", status_code=303)


@app.post("/settings/ranking")
def save_ranking(
    gravity: float = Form(ranking.DEFAULT_GRAVITY),
    source_fatigue: float = Form(ranking.DEFAULT_SOURCE_FATIGUE),
    day_fatigue: float = Form(ranking.DEFAULT_DAY_FATIGUE),
    back: str = Form(""),
    conn: sqlite3.Connection = Depends(get_conn),
):
    # Only ever redirect within the site.
    back = back if back.startswith("/") and not back.startswith("//") else ""
    db.set_setting(conn, "rank.gravity", max(0.0, min(10.0, gravity)))
    # 1.0 means "no mixing"; below ~0.05 the feed is a shuffle, so clamp there.
    db.set_setting(conn, "rank.source_fatigue", max(0.05, min(1.0, source_fatigue)))
    db.set_setting(conn, "rank.day_fatigue", max(0.05, min(1.0, day_fatigue)))
    # Changing the ordering parameters drops the manual ordering, as specified.
    ranking.reset_order(conn)
    invalidate_order()
    return RedirectResponse(back or "/settings?saved=ranking#ranking", status_code=303)


@app.post("/settings/display")
def save_display(show_priority: str = Form(""), conn: sqlite3.Connection = Depends(get_conn)):
    """Kept separate from the ranking form so toggling it never clears the feed order."""
    db.set_setting(conn, "ui.show_priority", "1" if show_priority else "0")
    return RedirectResponse("/settings?saved=display#ranking", status_code=303)


@app.post("/settings/pipeline")
async def save_pipeline(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    form = await request.form()
    for key in ("pipeline.max_five_hour_pct", "pipeline.max_seven_day_pct",
                "pipeline.min_content_chars", "pipeline.backfill_days",
                "pipeline.daily_days", "pipeline.pause_seconds",
                "pipeline.max_sources_per_run", "pipeline.topup_target",
                "pipeline.topup_recency_ratio", "pipeline.idle_days",
                "pipeline.max_minutes"):
        if key in form:
            db.set_setting(conn, key, str(form[key]))
    db.set_setting(conn, "pipeline.make_droplets",
                   "1" if form.get("pipeline.make_droplets") else "0")
    return RedirectResponse("/settings?saved=pipeline#pipeline", status_code=303)


@app.post("/settings/unhide/{source_id}")
def settings_unhide(source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("UPDATE sources SET hidden_at = NULL, updated_at = ? WHERE id = ?",
                 (db.now(), source_id))
    conn.commit()
    invalidate_order()
    return RedirectResponse("/settings?saved=unhidden#hidden", status_code=303)


@app.post("/settings/unread/{droplet_id}")
def settings_unread(droplet_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM reads WHERE droplet_id = ?", (droplet_id,))
    conn.commit()
    invalidate_order()
    return RedirectResponse("/settings?saved=unread#read", status_code=303)


@app.post("/settings/unread-all")
def settings_unread_all(conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute("DELETE FROM reads")
    conn.commit()
    invalidate_order()
    return RedirectResponse("/settings?saved=unread-all#read", status_code=303)


@app.post("/settings/retry/{source_id}")
def retry_source(source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    conn.execute(
        "UPDATE sources SET status = 'pending', attempts = 0, error = NULL WHERE id = ?",
        (source_id,),
    )
    conn.commit()
    return RedirectResponse("/settings?saved=retry#health", status_code=303)


@app.post("/settings/run")
def trigger_run(conn: sqlite3.Connection = Depends(get_conn)):
    """Kick off a pipeline pass in the background, unless one is already in flight."""
    if _health(conn)["running"]:
        return RedirectResponse("/settings?saved=already-running#health", status_code=303)
    subprocess.Popen(
        [sys.executable, "-m", "rain.cli", "run", "--kind", "manual"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        cwd=str(config.ROOT),
    )
    return RedirectResponse("/settings?saved=run#health", status_code=303)


# --- observability ----------------------------------------------------------
#
# Two questions: did the links I saved make it in, and where do they sit in the feed?

LATEST_ENTRIES = 80


def _latest_entries(conn: sqlite3.Connection, order: list[int]) -> tuple[list[dict], str | None]:
    """The newest crashpad entries, each with what rain made of it."""
    try:
        blocks = crashpad.load()
    except (FileNotFoundError, OSError) as exc:
        return [], str(exc)
    entries: list[dict] = []
    seen: set[str] = set()
    for b in sorted(blocks, key=lambda b: b.at, reverse=True):
        items = [("url", u, u) for u in b.urls]
        if b.is_rain:
            body = crashpad.rain_block_prompt_text(b)
            if body:
                items.append(("block", f"block:{b.at}", body.splitlines()[0][:120]))
        for kind, key, label in items:
            if key in seen:
                continue
            seen.add(key)
            entries.append({"at": b.at, "kind": kind, "key": key, "label": label})
        if len(entries) >= LATEST_ENTRIES:
            break
    entries = entries[:LATEST_ENTRIES]
    if not entries:
        return [], None

    keys = [e["key"] for e in entries]
    rows = {r["key"]: r for r in conn.execute(
        "SELECT s.id, s.key, s.title, s.status, s.error, s.attempts, s.hidden_at, "
        "s.created_at, s.updated_at, "
        "(SELECT COUNT(*) FROM droplets d WHERE d.source_id = s.id) AS droplets, "
        "(SELECT COUNT(*) FROM droplets d LEFT JOIN reads r ON r.droplet_id = d.id "
        " WHERE d.source_id = s.id AND r.droplet_id IS NULL) AS unread "
        f"FROM sources s WHERE s.key IN ({','.join('?' * len(keys))})", keys)}
    position = {did: i for i, did in enumerate(order)}
    first_pos: dict[int, int] = {}
    if rows:
        ids = [r["id"] for r in rows.values()]
        for d in conn.execute(
            f"SELECT id, source_id FROM droplets WHERE source_id IN ({','.join('?' * len(ids))})",
            ids,
        ):
            p = position.get(d["id"])
            if p is not None and (d["source_id"] not in first_pos
                                  or p < first_pos[d["source_id"]]):
                first_pos[d["source_id"]] = p
    for e in entries:
        r = rows.get(e["key"])
        if r is None:
            e["state"] = "not ingested"
            e["detail"] = "rain has not picked this entry up yet"
            continue
        e["source_id"] = r["id"]
        e["title"] = r["title"]
        e["droplets"] = r["droplets"]
        e["unread"] = r["unread"]
        e["feed_pos"] = first_pos.get(r["id"])
        if r["hidden_at"]:
            e["state"], e["detail"] = "hidden", f"source removed {r['hidden_at'][:16]}"
        elif r["status"] == "ok":
            if e["feed_pos"] is not None:
                e["state"] = "in feed"
                e["detail"] = f"{r['unread']}/{r['droplets']} unread · first at #{e['feed_pos'] + 1}"
            elif r["droplets"] == 0:
                e["state"] = "letter only"
                e["detail"] = "read for the letter; no feed droplets"
            else:
                e["state"] = "all read"
                e["detail"] = f"{r['droplets']} droplets, all read"
        elif r["status"] == "pending":
            e["state"], e["detail"] = "queued", f"ingested {r['created_at'][:16]}, not processed yet"
        else:
            e["state"] = "failed"
            e["detail"] = f"{r['attempts']} attempt(s): {(r['error'] or '')[:160]}"
    return entries, None


def _order_rows(conn: sqlite3.Connection, g: float, sf: float, df: float) -> list[dict]:
    """Every feed-eligible droplet under the given parameters, in feed order."""
    raw = {r["id"]: r["score"] for r in ranking.scored_rows(conn, g)}
    preview = ranking.diversify(ranking.scored_rows(conn, g), sf, df)
    current = {did: i for i, did in enumerate(ordered_ids(conn))}
    if not preview:
        return []
    ids = [did for did, _ in preview]
    meta = {}
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for r in conn.execute(
            "SELECT d.id, d.title, d.adj_priority, d.rank_in_source, d.created_at, "
            "d.source_id, s.title AS source_title, s.url, s.kind, s.last_seen, "
            "(julianday('now') - julianday(d.created_at)) * 24.0 AS age_h "
            "FROM droplets d JOIN sources s ON s.id = d.source_id "
            f"WHERE d.id IN ({','.join('?' * len(chunk))})", chunk,
        ):
            meta[r["id"]] = r
    out = []
    for pos, (did, eff) in enumerate(preview):
        r = meta.get(did)
        if r is None:
            continue
        out.append({
            "id": did, "pos": pos, "now": current.get(did),
            "title": r["title"], "source": r["source_title"] or r["url"] or "#rain",
            "source_id": r["source_id"], "host": _host(r["url"]), "kind": r["kind"],
            "rank": r["rank_in_source"], "adj": round(r["adj_priority"], 1),
            "made": r["created_at"][:16], "saved": (r["last_seen"] or "")[:16],
            "age_h": round(r["age_h"], 1),
            "score": raw.get(did, 0.0), "eff": eff,
        })
    return out


@app.get("/observability", response_class=HTMLResponse)
def observability(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    order = ordered_ids(conn)
    entries, entries_error = _latest_entries(conn, order)
    sf, df = ranking.fatigue(conn)
    recent_sources = conn.execute(
        "SELECT id, kind, url, key, title, status, created_at, updated_at, error, "
        "(SELECT COUNT(*) FROM droplets d WHERE d.source_id = sources.id) AS droplets "
        "FROM sources ORDER BY updated_at DESC LIMIT 15"
    ).fetchall()
    runs = conn.execute("SELECT id, kind, status, started_at, duration_s, stats, error "
                        "FROM runs ORDER BY id DESC LIMIT 10").fetchall()
    run_rows = []
    for r in runs:
        try:
            st = json.loads(r["stats"] or "{}")
        except json.JSONDecodeError:
            st = {}
        run_rows.append({**dict(r), "s": st})
    counts = {}
    for e in entries:
        counts[e.get("state")] = counts.get(e.get("state"), 0) + 1
    return TEMPLATES.TemplateResponse(request, "observability.html", {
        "status": digest.pipeline_status(conn),
        "entries": entries,
        "entries_error": entries_error,
        "entry_counts": counts,
        "recent_sources": [dict(r) for r in recent_sources],
        "runs": run_rows,
        "params": {"g": ranking.gravity(conn), "sf": sf, "df": df},
        "feed_total": len(order),
        "pins": conn.execute("SELECT COUNT(*) AS c FROM feed_order").fetchone()["c"],
    })


@app.get("/api/observability/order")
def api_observability_order(g: float | None = None, sf: float | None = None,
                            df: float | None = None,
                            conn: sqlite3.Connection = Depends(get_conn)):
    cur_sf, cur_df = ranking.fatigue(conn)
    g = ranking.gravity(conn) if g is None else max(0.0, min(10.0, g))
    sf = cur_sf if sf is None else max(0.05, min(1.0, sf))
    df = cur_df if df is None else max(0.05, min(1.0, df))
    return {"params": {"g": g, "sf": sf, "df": df}, "rows": _order_rows(conn, g, sf, df)}


# --- letters ----------------------------------------------------------------

def _letter_view(conn: sqlite3.Connection, d: sqlite3.Row) -> dict:
    return {
        **dict(d),
        "body_html": mdlite.render(d["body"] or ""),
        "status_html": mdlite.render(d["status_md"] or ""),
        "vcard_html": digest.vcard_html(d),
        "sources": digest.sources_for(conn, d),
        "date_label": _friendly_date(d["created_at"]),
    }


@app.get("/letters", response_class=HTMLResponse)
def letters(request: Request, saved: str = "", conn: sqlite3.Connection = Depends(get_conn)):
    rows = conn.execute("SELECT * FROM digests ORDER BY id DESC LIMIT 200").fetchall()
    latest_daily = next((r for r in rows if r["kind"] == "daily"), None)
    latest_essay = next((r for r in rows if r["kind"] == "essay" and r["status"] == "ok"), None)
    try:
        running = subprocess.run(["pgrep", "-f", "rain.cli letter"],
                                 capture_output=True).returncode == 0
    except FileNotFoundError:
        running = False
    return TEMPLATES.TemplateResponse(request, "letters.html", {
        "latest_daily": _letter_view(conn, latest_daily) if latest_daily else None,
        "latest_essay": latest_essay and {"id": latest_essay["id"],
                                          "title": latest_essay["title"],
                                          "topic": latest_essay["topic"],
                                          "date_label": _friendly_date(latest_essay["created_at"])},
        "archive": [dict(r) for r in rows],
        "saved": saved,
        "running": running,
        "has_key": bool(config.read_secrets().get("RESEND_API_KEY")),
        "essay_due": digest.essay_due(conn),
        "settings": db.all_settings(conn),
    })


@app.get("/letters/{digest_id}", response_class=HTMLResponse)
def letter(request: Request, digest_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    d = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    if d is None:
        raise HTTPException(status_code=404, detail="no such letter")
    return TEMPLATES.TemplateResponse(request, "letter.html", {"d": _letter_view(conn, d)})


@app.post("/letters/write/{kind}")
def letters_write(kind: str):
    if kind not in ("daily", "essay"):
        raise HTTPException(status_code=400, detail="unknown kind")
    subprocess.Popen(
        [sys.executable, "-m", "rain.cli", "letter", kind, "--email"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        cwd=str(config.ROOT),
    )
    return RedirectResponse(f"/letters?saved=writing-{kind}", status_code=303)


@app.post("/letters/{digest_id}/send")
def letters_send(digest_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    ok, msg = digest.deliver(conn, digest_id)
    return RedirectResponse(f"/letters/{digest_id}?sent={'1' if ok else '0'}", status_code=303)


@app.post("/settings/letters")
async def save_letters(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    form = await request.form()
    for key in ("letters.email_to", "letters.email_from", "letters.essay_every_days",
                "letters.essay_window_days", "letters.essay_n_sources", "letters.model",
                "threat.high_tier"):
        if key in form and str(form[key]).strip():
            db.set_setting(conn, key, str(form[key]).strip())
    # May be emptied on purpose, to turn the retry off.
    if "letters.fallback_model" in form:
        db.set_setting(conn, "letters.fallback_model", str(form["letters.fallback_model"]).strip())
    for key in ("threat.feeds", "letters.feeds"):
        if key in form:
            db.set_setting(conn, key, str(form[key]).replace("\r\n", "\n").strip())
    for key in ("letters.daily_enabled", "threat.enabled"):
        db.set_setting(conn, key, "1" if form.get(key) else "0")
    return RedirectResponse("/letters?saved=settings#letter-settings", status_code=303)


# --- #rain reports and the threat watch ----------------------------------------

@app.get("/reports/{source_id}", response_class=HTMLResponse)
def report_page(request: Request, source_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    s = conn.execute("SELECT * FROM sources WHERE id = ? AND kind = 'block'",
                     (source_id,)).fetchone()
    if s is None:
        raise HTTPException(status_code=404, detail="no such report")
    droplets = conn.execute("SELECT title, body FROM droplets WHERE source_id = ? "
                            "ORDER BY rank_in_source", (source_id,)).fetchall()
    fallback = "\n\n".join(f"### {d['title']}\n{d['body']}" for d in droplets)
    return TEMPLATES.TemplateResponse(request, "report.html", {
        "s": dict(s), "question": s["block_text"] or "",
        "report_html": mdlite.render(s["report"] or fallback or "_No report yet._"),
        "has_report": bool(s["report"]),
    })


@app.get("/threat", response_class=HTMLResponse)
def threat_page(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    history = []
    for r in conn.execute("SELECT id, created_at, threat_tier, threat_json FROM digests "
                          "WHERE threat_tier IS NOT NULL ORDER BY id DESC LIMIT 60"):
        try:
            a = json.loads(r["threat_json"] or "{}")
        except json.JSONDecodeError:
            a = {}
        history.append({"id": r["id"], "date": r["created_at"][:10], "tier": r["threat_tier"],
                        "reason": a.get("tier_reason", ""), "new": len(a.get("new") or [])})
    latest = threat.previous(conn)
    return TEMPLATES.TemplateResponse(request, "threat.html", {
        "latest_html": mdlite.render(threat.markdown(latest, "")) if latest else "",
        "history": history,
        "framework": pipeline.prompt_for(conn, "threat.framework"),
        "names": threat.TIER_NAMES,
        "high": threat.high_tier(conn),
    })
