"""The daily rain job: sync, parse, fetch, generate droplets, store."""
from __future__ import annotations

import difflib
import json
import random
import sqlite3
import time
import traceback
from datetime import datetime, timedelta
from typing import Any

from . import (claudecli, config, crashpad, dailylog, db, fetch, prompts, ranking, readeck,
               twitter, usage)

EXCERPT_BASE = 3
EXCERPT_CHARS_PER_EXTRA = 30_000
MAX_ATTEMPTS = 3
BLOCK_DROPLETS_TARGET = 5

# A quiet crashpad would otherwise mean a run with nothing to say. When the window
# yields fewer than this many sources, the rest are drawn from entries rain has never
# looked at, however far back they sit.
TOPUP_TARGET = 5
# How much likelier the newest never-seen entry is to be drawn than the oldest one.
TOPUP_RECENCY_RATIO = 10.0
FEED_WEIGHT = 1 / 3         # a feed post in the top-up draw, against a hand-saved item


class Aborted(Exception):
    """Raised when the run stops early, e.g. against a plan limit."""


def prompt_for(conn: sqlite3.Connection, key: str) -> str:
    """The user's edited prompt if there is one, otherwise the built-in default."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row and row["value"].strip():
        return row["value"]
    return prompts.DEFAULTS[key]


# --- ingest -----------------------------------------------------------------

def ingest_crashpad(conn: sqlite3.Connection, blocks: list[crashpad.Block],
                    since: str | None) -> dict[str, int]:
    """Upsert sources and mentions from parsed blocks. Idempotent."""
    stats = {"blocks_scanned": 0, "new_url_sources": 0, "new_block_sources": 0,
             "new_mentions": 0}
    present = {b.key for b in blocks}
    for block in blocks:
        if since and block.date < since:
            continue
        stats["blocks_scanned"] += 1

        for url in block.urls:
            created = _upsert_source(
                conn, kind="url", key=url, url=url, block_text=None,
                text_hash=None, at=block.at,
            )
            stats["new_url_sources"] += int(created)
            stats["new_mentions"] += int(_add_mention(conn, url, block.at))

        if block.is_rain:
            body = crashpad.rain_block_prompt_text(block)
            if not body:
                continue
            key = block.key
            if _is_edit(conn, block, body, present):
                stats["edited_blocks"] = stats.get("edited_blocks", 0) + 1
                continue
            created = _upsert_source(
                conn, kind="block", key=key, url=None, block_text=body,
                text_hash=block.text_hash, at=block.at,
            )
            stats["new_block_sources"] += int(created)
            stats["new_mentions"] += int(_add_mention(conn, key, block.at))
    conn.commit()
    return stats


def _is_edit(conn: sqlite3.Connection, block: crashpad.Block, body: str,
             present: set[str]) -> bool:
    """A #rain block that replaces one already taken that day.

    Daily-log blocks are keyed by their wording, so fixing a typo in a request would
    otherwise read as a new request and buy a second research run. It is an edit only
    when the earlier wording has gone from the log: two similar requests that both
    stand are two requests.
    """
    for row in conn.execute(
            "SELECT key, block_text FROM sources WHERE kind = 'block' AND first_seen LIKE ?",
            (f"{block.date}%",)):
        if row["key"] == block.key:
            return False
        if row["key"] not in present and difflib.SequenceMatcher(
                None, row["block_text"] or "", body).ratio() >= 0.8:
            return True
    return False


def _upsert_source(conn: sqlite3.Connection, *, kind: str, key: str, url: str | None,
                   block_text: str | None, text_hash: str | None, at: str) -> bool:
    """Insert a source or widen its seen-window. Returns True when newly created."""
    row = conn.execute(
        "SELECT id, first_seen, last_seen FROM sources WHERE key = ?", (key,)
    ).fetchone()
    ts = db.now()
    if row is None:
        conn.execute(
            "INSERT INTO sources(kind, key, url, block_text, text_hash, status, "
            "first_seen, last_seen, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
            (kind, key, url, block_text, text_hash, at, at, ts, ts),
        )
        return True
    first = min(row["first_seen"] or at, at)
    last = max(row["last_seen"] or at, at)
    if first != row["first_seen"] or last != row["last_seen"]:
        conn.execute(
            "UPDATE sources SET first_seen = ?, last_seen = ?, updated_at = ? WHERE id = ?",
            (first, last, ts, row["id"]),
        )
    return False


def _add_mention(conn: sqlite3.Connection, key: str, at: str) -> bool:
    row = conn.execute("SELECT id FROM sources WHERE key = ?", (key,)).fetchone()
    if row is None:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO mentions(source_id, crashpad_at, created_at) VALUES (?, ?, ?)",
        (row["id"], at, db.now()),
    )
    return cur.rowcount > 0


def pending_sources(conn: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    """Sources that still owe droplets, newest crashpad mention first.

    Deliberately *not* filtered by the run's date window. The window governs which
    blocks get ingested; once a source exists it stays eligible until it succeeds or
    exhausts its attempts. Otherwise a source ingested today would be stranded
    unprocessed forever if the job stopped running for longer than the window.
    """
    return conn.execute(
        "SELECT * FROM sources "
        "WHERE status = 'pending' OR (status = 'failed' AND attempts < ?) "
        "ORDER BY last_seen DESC LIMIT ?",
        (MAX_ATTEMPTS, limit),
    ).fetchall()


# --- archive top-up ---------------------------------------------------------

def unseen_candidates(conn: sqlite3.Connection,
                      blocks: list[crashpad.Block]) -> list[dict]:
    """Crashpad entries rain has never ingested, newest mention first.

    Not bounded by any date window: this is what the whole archive still holds.
    An entry repeated across blocks appears once, carrying every timestamp that
    mentions it so a later ingest records the full history.
    """
    known = {r["key"] for r in conn.execute("SELECT key FROM sources")}
    cands: dict[str, dict] = {}
    present = {b.key for b in blocks}

    def note(kind: str, key: str, at: str, **fields) -> None:
        if key in known:
            return
        c = cands.get(key)
        if c is None:
            cands[key] = {"kind": kind, "key": key, "ats": [at], **fields}
        else:
            c["ats"].append(at)

    for block in blocks:
        for url in block.urls:
            note("url", url, block.at, url=url, block_text=None, text_hash=None)
        if block.is_rain:
            body = crashpad.rain_block_prompt_text(block)
            if body and not _is_edit(conn, block, body, present):
                note("block", block.key, block.at, url=None,
                     block_text=body, text_hash=block.text_hash)

    for c in cands.values():
        c["at"] = max(c["ats"])          # the most recent mention dates the entry
    # Timestamps are zero-padded 'YYYY-MM-DD HH:MM', so string order is time order.
    return sorted(cands.values(), key=lambda c: c["at"], reverse=True)


def recency_weights(candidates: list[dict],
                    ratio: float = TOPUP_RECENCY_RATIO) -> list[float]:
    """Sampling weights decaying `ratio` → 1 exponentially with calendar age.

    weight = ratio ** (1 - age_fraction), so the newest candidate is `ratio` times
    as likely to be drawn as the oldest and the midpoint of the span sits at its
    geometric mean (sqrt(ratio) for the default 10). Decay follows real dates, not
    list position, so a burst of links on one day does not crowd out an older month.
    """
    if not candidates:
        return []
    ts = [datetime.strptime(c["at"], "%Y-%m-%d %H:%M").timestamp() for c in candidates]
    newest, oldest = max(ts), min(ts)
    span = newest - oldest
    ratio = max(1.0, ratio)
    if span <= 0:
        return [1.0] * len(candidates)
    return [ratio ** (1.0 - (newest - t) / span) for t in ts]


def sample_unseen(candidates: list[dict], n: int,
                  rng: random.Random | None = None,
                  ratio: float = TOPUP_RECENCY_RATIO,
                  light: set[str] | None = None) -> list[dict]:
    """Draw up to n distinct candidates, weighted towards recent ones. Those whose key
    is in `light` count for FEED_WEIGHT of what their date alone would give them."""
    rng = rng or random.Random()
    pool = list(candidates)
    weights = [w * (FEED_WEIGHT if light and c["key"] in light else 1.0)
               for c, w in zip(pool, recency_weights(pool, ratio))]
    picked: list[dict] = []
    while pool and len(picked) < n:
        # Weighted draw without replacement: take one, then remove it from the pool.
        i = rng.choices(range(len(pool)), weights=weights, k=1)[0]
        picked.append(pool.pop(i))
        weights.pop(i)
    return picked


def topup_from_archive(conn: sqlite3.Connection, blocks: list[crashpad.Block], n: int,
                       rng: random.Random | None = None,
                       ratio: float = TOPUP_RECENCY_RATIO, revisit: int = 0) -> list[dict]:
    """Ingest never-seen crashpad entries so a quiet run still has work: up to n the
    reader has not read, and `revisit` more that they have.

    Unread comes first when filling a thin run, hand-saved more often than feed posts; something finished or archived in
    Readeck only fills what the unread pile cannot. The revisits are separate and are
    drawn whatever else the run holds, from the whole archive evenly: an old thing
    coming back is the point of them.
    """
    cands = unseen_candidates(conn, blocks)
    done = readeck.read_urls(conn)
    # A feed post already read is left out of the letter, so it is never picked here.
    feed = {r["url"] for r in conn.execute("SELECT url FROM readeck_items WHERE is_feed = 1")}
    read = [c for c in cands if c["key"] in done and c["key"] not in feed]
    back = sample_unseen(read, max(0, revisit), rng, 1.0)
    # One draw over everything unread, by recency; a feed post weighs less than
    # something the reader saved by hand, so more of the saved ones come up.
    picked = sample_unseen([c for c in cands if c["key"] not in done], max(0, n), rng, ratio,
                           light=feed)
    if len(picked) < n:
        taken = {c["key"] for c in back}
        picked += sample_unseen([c for c in read if c["key"] not in taken],
                                n - len(picked), rng, ratio)
    picked += back
    for c in picked:
        for at in sorted(c["ats"]):
            _upsert_source(conn, kind=c["kind"], key=c["key"], url=c["url"],
                           block_text=c["block_text"], text_hash=c["text_hash"], at=at)
            _add_mention(conn, c["key"], at)
        # The letter covers what was mentioned in the last few days. A link pulled from
        # the archive keeps its own dates, so it also gets a mention now: that is the
        # day it became new to the reader.
        _add_mention(conn, c["key"], db.now()[:16])
    conn.commit()
    return picked


# --- droplet generation -----------------------------------------------------

def _store_droplets(conn: sqlite3.Connection, source_id: int, run_id: int,
                    items: list[dict]) -> list[int]:
    """Replace a source's droplets with a fresh set and reindex it."""
    old = [r["id"] for r in conn.execute(
        "SELECT id FROM droplets WHERE source_id = ?", (source_id,))]
    for did in old:
        conn.execute("DELETE FROM droplet_fts WHERE rowid = ?", (did,))
    conn.execute("DELETE FROM droplets WHERE source_id = ?", (source_id,))

    usable = []
    for item in items:
        title = (item.get("title") or "").strip() or "Untitled"
        body = (item.get("body") or "").strip()
        if not body:
            continue
        try:
            priority: float | None = max(1.0, min(10.0, float(item.get("priority"))))
        except (TypeError, ValueError):
            priority = None
        usable.append({"title": title, "body": body, "priority": priority,
                       "links": item.get("links") or []})

    # The model sometimes omits priorities, or gives every droplet the same number.
    # Its output order still encodes its ranking, so fall back to a 10 → 1 spread.
    given = [u["priority"] for u in usable if u["priority"] is not None]
    if len(set(given)) <= 1 and len(usable) > 1:
        n = len(usable)
        for i, u in enumerate(usable):
            u["priority"] = round(10.0 - 9.0 * i / max(1, n - 1), 3)
    else:
        for u in usable:
            if u["priority"] is None:
                u["priority"] = 5.0

    ids: list[int] = []
    for item in usable:
        title, body = item["title"], item["body"]
        priority = item["priority"]
        links = item["links"]
        cur = conn.execute(
            "INSERT INTO droplets(source_id, title, body, priority, rank_in_source, "
            "adj_priority, links, run_id, created_at) VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?)",
            (source_id, title[:300], body, priority, json.dumps(links), run_id, db.now()),
        )
        ids.append(int(cur.lastrowid))
    conn.commit()
    ranking.recompute_source(conn, source_id)
    db.fts_upsert(conn, ids)
    return ids


def _record_call(conn: sqlite3.Connection, run_id: int, source_id: int, kind: str,
                 res: claudecli.ClaudeResult) -> None:
    conn.execute(
        "INSERT INTO claude_calls(run_id, source_id, ts, kind, model, ok, duration_ms, "
        "cost_usd, input_tokens, output_tokens, thinking_tokens, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, source_id, db.now(), kind, res.model, int(res.ok), res.duration_ms,
         res.cost_usd, res.input_tokens, res.output_tokens, res.thinking_tokens,
         res.error),
    )
    conn.commit()


def make_droplets(conn: sqlite3.Connection) -> bool:
    """Off = letters only: sources are still read, for the letter, but not turned into
    feed droplets, which saves every Sonnet call."""
    return db.get_setting(conn, "pipeline.make_droplets", "1") == "1"


def _mark_ok(conn: sqlite3.Connection, source_id: int, **fields) -> None:
    fields.update(status="ok", error=None, updated_at=db.now())
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE sources SET {sets}, attempts = attempts + 1 WHERE id = ?",
                 [*fields.values(), source_id])
    conn.commit()


def process_tweet_source(conn: sqlite3.Connection, source: sqlite3.Row, run_id: int) -> dict:
    """A tweet is read through syndication - thread, quotes, images, linked articles -
    and kept for the letter. It never becomes feed droplets: a tweet is too short to cut."""
    media = config.CONTENT_DIR / f"source-{source['id']}"
    thread = twitter.fetch_thread(source["url"], media)
    if thread is None:
        _fail(conn, source["id"], "tweet: syndication returned nothing (deleted or private?)")
        return {"status": "failed", "reason": "tweet unavailable"}
    path = config.CONTENT_DIR / f"source-{source['id']}.md"
    path.write_text(thread.markdown, encoding="utf-8")
    _mark_ok(conn, source["id"], title=thread.title[:300], author=thread.author[:200],
             content_chars=len(thread.markdown), content_path=str(path),
             images=json.dumps(thread.images))
    return {"status": "ok", "droplets": 0}


def process_url_source(conn: sqlite3.Connection, source: sqlite3.Row, run_id: int) -> dict:
    """Fetch a URL as markdown and turn it into summary + excerpt droplets."""
    url = source["url"]
    if twitter.tweet_id(url):
        return process_tweet_source(conn, source, run_id)
    min_chars = db.get_int(conn, "pipeline.min_content_chars", 1500)
    item = readeck.lookup(conn, url)
    media = config.CONTENT_DIR / f"source-{source['id']}"
    got = (readeck.article(item, min_chars=min_chars, media_dir=media) if item
           else fetch.Fetched(ok=False))
    if not got.ok:
        # Readeck has only a stub (a paywall, a JS-only page): try rain's own readers.
        got = fetch.fetch_any(url, min_chars=min_chars)
    elif fetch.paper_pdf_url(url):
        # An abstract page: Readeck has the abstract, the paper is one known URL away.
        got = fetch.attach_paper(url, got, min_chars=min_chars)
    paper = got.paper_url
    if got.paper_missing:
        got, paper = find_paper_mirror(conn, source, run_id, got, min_chars)
    if not got.ok:
        reason = f"fetch: {got.error}" + (f" ({paper})" if paper else "")
        _fail(conn, source["id"], reason)
        return {"status": "failed", "reason": reason}

    path = config.CONTENT_DIR / f"source-{source['id']}.md"
    path.write_text(got.markdown, encoding="utf-8")

    # The readable text has no byline; Readeck kept it when it read the page.
    meta = readeck.meta(item) if item else fetch.PageMeta()

    if not make_droplets(conn):
        author = got.author or ", ".join(meta.authors[:2]) or None
        _mark_ok(conn, source["id"], title=(got.title or url)[:300], author=author,
                 content_chars=got.chars, content_path=str(path),
                 images=json.dumps(got.images))
        return {"status": "ok", "droplets": 0, "paper": paper}

    n_excerpts = int(got.chars / EXCERPT_CHARS_PER_EXTRA) + EXCERPT_BASE
    prompt = prompts.render(
        prompt_for(conn, "prompt.url_droplets"),
        profile=prompt_for(conn, "profile"),
        url=url,
        title=got.title or url,
        byline_hint=meta.as_hint() or "(no metadata found)",
        n_excerpts=n_excerpts,
        seen_on=source["last_seen"],
        content=got.markdown,
    )
    res = claudecli.run_json(prompt, model="sonnet", images=got.images or None)
    _record_call(conn, run_id, source["id"], "url", res)
    _abort_on_auth(res)
    if not res.ok:
        _fail(conn, source["id"], f"claude: {res.error}{_raw_hint(res)}")
        return {"status": "failed", "reason": f"claude: {res.error}"}

    data = res.data if isinstance(res.data, dict) else {}
    excerpts = data.get("excerpts") or []
    if not isinstance(excerpts, list) or not excerpts:
        _fail(conn, source["id"], "claude returned no excerpts")
        return {"status": "failed", "reason": "no excerpts"}

    items = [
        {"title": e.get("title"), "body": e.get("text") or e.get("body"),
         "priority": e.get("priority"), "links": []}
        for e in excerpts if isinstance(e, dict)
    ]
    ids = _store_droplets(conn, source["id"], run_id, items)
    # The model reads the title off the document; the scraper's title is only a fallback,
    # since it often carries site furniture ("- YouTube") or is empty.
    title = (data.get("resource_title") or "").strip() or got.title or url
    author = (data.get("author") or "").strip()
    conn.execute(
        "UPDATE sources SET status = 'ok', error = NULL, title = ?, author = ?, "
        "summary = ?, content_chars = ?, content_path = ?, images = ?, "
        "attempts = attempts + 1, updated_at = ? WHERE id = ?",
        (title[:300], author[:200] or None, (data.get("summary") or "").strip(),
         got.chars, str(path), json.dumps(got.images), db.now(), source["id"]),
    )
    conn.commit()
    return {"status": "ok", "droplets": len(ids), "truncated": got.truncated,
            "cost_usd": res.cost_usd, "paper": paper}


MIRROR_TIMEOUT = 600


def find_paper_mirror(conn: sqlite3.Connection, source: sqlite3.Row, run_id: int,
                      page: fetch.Fetched, min_chars: int) -> tuple[fetch.Fetched, str]:
    """The paper behind a landing page is bot-walled: have Claude find another copy.

    Returns the page with the paper appended when a copy checks out (otherwise the page
    unchanged), and a one-line note on what happened, for the run stats.
    """
    prompt = prompts.render(
        prompt_for(conn, "prompt.paper_mirror"),
        url=source["url"],
        title=page.paper_title or "(unknown)",
        reason=page.paper_missing,
        page=page.markdown[:4000] if page.ok else "(unreadable)",
    )
    res = claudecli.run_json(prompt, model="sonnet", allowed_tools=["WebSearch"],
                             timeout=MIRROR_TIMEOUT)
    _record_call(conn, run_id, source["id"], "url", res)
    _abort_on_auth(res)
    data = res.data if res.ok and isinstance(res.data, dict) else {}
    mirror = str(data.get("url") or "").strip()
    if not mirror.startswith("http"):
        return page, f"paper blocked, no mirror: {data.get('note') or res.error or 'none found'}"[:300]

    # The landing page's title can be a bot-wall's ("Verifying your browser"), so the
    # model's reading of the title is accepted too - but the text must match one of them.
    titles = [t for t in (page.paper_title, str(data.get("title") or "")) if t]
    pdf = mirror if fetch.is_pdf_url(mirror) else fetch.paper_pdf_url(mirror) or mirror
    for candidate in dict.fromkeys((pdf, mirror)):
        copy = fetch.fetch(candidate, min_chars=min_chars)
        if copy.ok and any(fetch.same_paper(t, copy.markdown) for t in titles):
            return fetch.combine(page, copy, candidate), f"mirror: {candidate}"
    return page, f"paper blocked, mirror unreadable or a different paper: {mirror}"[:300]


REPORT_TIMEOUT = 2400


def report_summary(report: str | None) -> str:
    """The report's opening `## Summary` section, which is what the letter quotes."""
    if not report:
        return ""
    lines = report.strip().splitlines()
    out, inside = [], False
    for line in lines:
        if line.lstrip().startswith("#"):
            if inside:
                break
            inside = "summary" in line.lower()
            continue
        if inside:
            out.append(line)
    text = "\n".join(out).strip()
    if not text:  # no Summary heading: fall back to the first paragraph
        text = next((p.strip() for p in report.split("\n\n")
                     if p.strip() and not p.lstrip().startswith("#")), "")
    return text


def process_block_source(conn: sqlite3.Connection, source: sqlite3.Row, run_id: int) -> dict:
    """Research a #rain block with Opus and web access, keep the report, and (unless
    droplets are paused) cut it into droplets with Sonnet."""
    prompt = prompts.render(
        prompt_for(conn, "prompt.block_report"),
        profile=prompt_for(conn, "profile"),
        block_text=source["block_text"],
        block_date=source["last_seen"],
    )
    model = db.get_setting(conn, "letters.model", "claude-opus-5-5")
    res = claudecli.run(prompt, model=model, allowed_tools=["WebSearch", "WebFetch"],
                        timeout=REPORT_TIMEOUT, expect_json=False)
    _record_call(conn, run_id, source["id"], "block", res)
    _abort_on_auth(res)
    report = (res.data or "").strip() if res.ok else ""
    if not report:
        _fail(conn, source["id"], f"claude: {res.error or 'empty report'}{_raw_hint(res)}")
        return {"status": "failed", "reason": f"claude: {res.error or 'empty report'}"}

    title = (source["block_text"] or "").strip().splitlines()[0][:120] or "#rain"
    cost = res.cost_usd or 0.0
    n = 0
    if make_droplets(conn):
        cut = claudecli.run_json(prompts.render(
            prompt_for(conn, "prompt.report_droplets"),
            block_text=source["block_text"], report=report, n_droplets=BLOCK_DROPLETS_TARGET,
        ), model="sonnet", timeout=900)
        _record_call(conn, run_id, source["id"], "block", cut)
        _abort_on_auth(cut)
        cost += cut.cost_usd or 0.0
        raw = cut.data.get("droplets") if cut.ok and isinstance(cut.data, dict) else None
        items = []
        for d in raw if isinstance(raw, list) else []:
            if not isinstance(d, dict):
                continue
            body = (d.get("body") or "").strip()
            excerpt = (d.get("excerpt") or "").strip()
            if excerpt:
                body = f"{body}\n\n> {excerpt}" if body else f"> {excerpt}"
            links = [l for l in (d.get("links") or [])
                     if isinstance(l, dict) and (l.get("url") or "").startswith("http")]
            items.append({"title": d.get("title"), "body": body,
                          "priority": d.get("priority"), "links": links})
        # A failed cut still leaves a good report; the letter and report page need no
        # droplets, so the source is not failed over it.
        n = len(_store_droplets(conn, source["id"], run_id, items)) if items else 0

    _mark_ok(conn, source["id"], title=title, report=report,
             summary=report_summary(report)[:2000])
    return {"status": "ok", "droplets": n, "cost_usd": cost}


AUTH_ERRORS = ("failed to authenticate", "oauth session expired", "invalid api key",
               "please run /login", "not logged in")


def _abort_on_auth(res: claudecli.ClaudeResult) -> None:
    """A logged-out CLI fails every call identically. Stop the run instead of charging
    each source an attempt for it - three such runs would park every new link."""
    text = f"{res.error or ''} {res.raw or ''}".lower()
    if not res.ok and any(k in text for k in AUTH_ERRORS):
        raise Aborted(f"Claude is not logged in on the server: {(res.raw or res.error or '')[:200]}")


def _raw_hint(res: claudecli.ClaudeResult) -> str:
    """A slice of what the model actually said, so failures are diagnosable later."""
    if not res.raw:
        return ""
    return " | model said: " + res.raw[:400].replace("\n", " ")


def _fail(conn: sqlite3.Connection, source_id: int, error: str) -> None:
    conn.execute(
        "UPDATE sources SET status = 'failed', error = ?, attempts = attempts + 1, "
        "updated_at = ? WHERE id = ?",
        (error[:1000], db.now(), source_id),
    )
    conn.commit()


# --- the run ----------------------------------------------------------------

def idle_skip_reason(conn: sqlite3.Connection, kind: str) -> str | None:
    """Why this run should skip the archive top-up, or None to allow it.

    Topping up is pointless when nothing has been read for a while and unread
    droplets are still waiting: it would only spend tokens deepening a backlog.
    Manual and backfill runs are explicit requests and always go ahead, and an
    empty feed also always runs — nothing was read because there was nothing.
    """
    if kind != "daily":
        return None
    idle_days = db.get_int(conn, "pipeline.idle_days", 2)
    if idle_days <= 0:
        return None
    cutoff = (datetime.utcnow() - timedelta(days=idle_days)).strftime("%Y-%m-%d %H:%M:%S")
    recent = conn.execute(
        "SELECT COUNT(*) AS c FROM reads WHERE read_at >= ?", (cutoff,)
    ).fetchone()["c"]
    if recent:
        return None
    unread = conn.execute(
        """
        SELECT COUNT(*) AS c FROM droplets d
        JOIN sources s ON s.id = d.source_id
        LEFT JOIN reads r ON r.droplet_id = d.id
        WHERE s.hidden_at IS NULL AND r.droplet_id IS NULL
        """
    ).fetchone()["c"]
    if unread == 0:
        return None
    return (f"nothing read in the last {idle_days} day(s) and "
            f"{unread} unread droplet(s) already waiting")


def _check_limits(conn: sqlite3.Connection, run_id: int) -> None:
    """Stop the run rather than burn through the plan limit."""
    max_5h = db.get_float(conn, "pipeline.max_five_hour_pct", 85.0)
    max_7d = db.get_float(conn, "pipeline.max_seven_day_pct", 92.0)
    u = usage.read()
    if not u.ok:
        return
    if u.five_hour is not None and u.five_hour >= max_5h:
        raise Aborted(f"5-hour limit at {u.five_hour:.0f}% (cap {max_5h:.0f}%)")
    if u.seven_day is not None and u.seven_day >= max_7d:
        raise Aborted(f"weekly limit at {u.seven_day:.0f}% (cap {max_7d:.0f}%)")


def load_blocks(conn: sqlite3.Connection, stats: dict[str, Any]) -> list[crashpad.Block]:
    """Everything rain can draw on: Readeck's bookmarks and the daily log's tagged blocks."""
    items = readeck.bookmarks()
    readeck.remember(conn, items)
    stats["crashpad"] = readeck.freshness(items)
    try:
        log = dailylog.load()
    except (OSError, UnicodeDecodeError) as exc:
        # The links still deserve their run; the letter's status block reports this.
        stats["daily_log_error"] = f"{type(exc).__name__}: {exc}"[:300]
        log = []
    return readeck.blocks(items) + log


def run(kind: str = "daily", *, days: int | None = None, limit: int | None = None,
        conn: sqlite3.Connection | None = None) -> dict:
    """Execute a full pass. Returns the run stats."""
    config.ensure_dirs()
    owns_conn = conn is None
    conn = conn or db.connect()
    db.init(conn)
    run_id = db.start_run(conn, kind)
    stats: dict[str, Any] = {"sources_ok": 0, "sources_failed": 0, "droplets": 0,
                             "cost_usd": 0.0}

    # Idleness used to skip the whole run, which also stranded every link saved in the
    # meantime. Now it only holds back the archive top-up: links you actually saved
    # are always processed, but rain does not dig up old ones nobody is reading.
    idle = idle_skip_reason(conn, kind)
    if idle:
        db.log(conn, run_id, "info", f"no archive top-up: {idle}")
        stats["idle"] = idle

    status = "ok"
    error: str | None = None
    before = usage.Usage(ok=False)

    try:
        before = usage.snapshot(conn, "before", run_id)
        if before.ok:
            db.log(conn, run_id, "info",
                   f"usage before: 5h {before.five_hour:.0f}%, 7d {before.seven_day:.0f}%")

        claudecli.verify_lockdown()
        blocks = load_blocks(conn, stats)
        db.log(conn, run_id, "info", f"loaded {len(blocks)} blocks from Readeck and the daily log")
        if stats.get("daily_log_error"):
            db.log(conn, run_id, "error", f"daily log unreadable: {stats['daily_log_error']}")

        if days is None:
            # A daily run looks at a recent window only. Without this it would sweep in
            # every URL the crashpad has ever held and build a permanent backlog.
            days = db.get_int(
                conn,
                "pipeline.backfill_days" if kind == "backfill" else "pipeline.daily_days",
                30 if kind == "backfill" else 14,
            )
        since = (
            (datetime.utcnow() - timedelta(days=days)).strftime("%Y-%m-%d")
            if days else None
        )
        db.log(conn, run_id, "info",
               "ingest window: "
               + ("all time" if not days else f"last {days} days (since {since})"))

        ingest = ingest_crashpad(conn, blocks, since)
        stats.update(ingest)
        db.log(conn, run_id, "info",
               f"ingest: {ingest['new_url_sources']} new URLs, "
               f"{ingest['new_block_sources']} new #rain blocks, "
               f"{ingest['new_mentions']} mentions")

        # Sources created just now get their feed origin, which the letter sorts by.
        readeck.mark_feed_origins(conn)

        if limit is None:
            limit = db.get_int(conn, "pipeline.max_sources_per_run", 40)
        todo = pending_sources(conn, limit)

        # A thin run means the crashpad has been quiet, not that there is nothing to
        # read: top it up from entries rain has never looked at, favouring recent ones.
        target = 0 if idle else min(db.get_int(conn, "pipeline.topup_target",
                                                TOPUP_TARGET), limit)
        stats["topup_sampled"] = 0
        # A link being retried is not something new to read, so it does not count
        # towards the target. One thing already read comes back each day regardless.
        fresh = sum(1 for s in todo if not s["attempts"])
        revisit = 0 if idle else db.get_int(conn, "pipeline.revisit_per_run", 1)
        if fresh < target or revisit:
            ratio = db.get_float(conn, "pipeline.topup_recency_ratio",
                                 TOPUP_RECENCY_RATIO)
            picked = topup_from_archive(conn, blocks, target - fresh, ratio=ratio,
                                        revisit=revisit)
            stats["topup_sampled"] = len(picked)
            if picked:
                db.log(conn, run_id, "info",
                       f"{fresh} new source(s) queued; sampled {len(picked)} "
                       "never-seen from the archive (oldest "
                       f"{min(c['at'] for c in picked)[:10]})")
                for c in sorted(picked, key=lambda c: c["at"], reverse=True):
                    db.log(conn, run_id, "info",
                           f"  + {c['at']} {c['kind']}: {(c['url'] or c['key'])[:140]}")
                todo = pending_sources(conn, limit)
            else:
                db.log(conn, run_id, "info",
                       f"only {len(todo)} source(s) queued and the archive holds "
                       "nothing unseen")

        backlog = conn.execute(
            "SELECT COUNT(*) AS c FROM sources WHERE status = 'pending' "
            "OR (status = 'failed' AND attempts < ?)", (MAX_ATTEMPTS,)
        ).fetchone()["c"]
        stats["sources_selected"] = len(todo)
        stats["backlog"] = backlog
        db.log(conn, run_id, "info",
               f"{len(todo)} sources to process"
               + (f" ({backlog - len(todo)} more left for the next run)"
                  if backlog > len(todo) else ""))

        pause = db.get_float(conn, "pipeline.pause_seconds", 5.0)
        max_minutes = db.get_float(conn, "pipeline.max_minutes", 50.0)
        started = time.monotonic()
        for i, source in enumerate(todo, start=1):
            # The letter goes out after the run, so a daily run must not overrun it.
            if kind == "daily" and max_minutes > 0 \
                    and time.monotonic() - started > max_minutes * 60:
                left = len(todo) - i + 1
                stats["deferred"] = left
                db.log(conn, run_id, "info",
                       f"time limit of {max_minutes:.0f} min reached; {left} source(s) "
                       "left for the next run")
                break
            _check_limits(conn, run_id)
            label = source["url"] or source["key"]
            db.log(conn, run_id, "info", f"[{i}/{len(todo)}] {source['kind']}: {label[:160]}")
            try:
                if source["kind"] == "url":
                    result = process_url_source(conn, source, run_id)
                else:
                    result = process_block_source(conn, source, run_id)
            except Aborted:
                raise
            except Exception as exc:  # one bad source must not kill the run
                _fail(conn, source["id"], f"{type(exc).__name__}: {exc}")
                db.log(conn, run_id, "error", f"{label[:120]}: {type(exc).__name__}: {exc}")
                stats["sources_failed"] += 1
                continue

            if result["status"] == "ok":
                stats["sources_ok"] += 1
                stats["droplets"] += result.get("droplets", 0)
                stats["cost_usd"] += result.get("cost_usd") or 0.0
                db.log(conn, run_id, "info",
                       f"  → {result.get('droplets')} droplets")
                if result.get("paper"):
                    db.log(conn, run_id, "info", f"  → full paper: {result['paper']}"[:400])
            else:
                stats["sources_failed"] += 1
                db.log(conn, run_id, "warn", f"  → skipped: {result.get('reason')}")
            if i < len(todo) and pause:
                time.sleep(pause)

    except (Aborted, claudecli.LockdownError) as exc:
        status, error = "aborted", str(exc)
        db.log(conn, run_id, "warn", f"aborted: {exc}")
    except Exception as exc:
        status, error = "failed", f"{type(exc).__name__}: {exc}"
        db.log(conn, run_id, "error", traceback.format_exc()[:4000])

    # Taken outside the try so an aborted or failed run still reports what it consumed.
    after = usage.snapshot(conn, "after", run_id)
    if after.ok and after.five_hour is not None:
        db.log(conn, run_id, "info",
               f"usage after: 5h {after.five_hour:.0f}%, 7d {after.seven_day:.0f}%")
    if (after.ok and before.ok and before.five_hour is not None
            and after.five_hour is not None):
        # The 5-hour window can roll over mid-run, which reads as a negative delta.
        stats["five_hour_delta"] = max(0.0, round(after.five_hour - before.five_hour, 2))
        stats["seven_day_delta"] = max(0.0, round(after.seven_day - before.seven_day, 2))
    elif config.USAGE_CAPS:
        stats["usage_unavailable"] = True

    stats["cost_usd"] = round(stats["cost_usd"], 4)
    db.finish_run(conn, run_id, status, stats, error)
    if owns_conn:
        conn.close()
    return {"run_id": run_id, "status": status, "error": error, **stats}
