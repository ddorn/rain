"""Letters: the daily newsletter and the occasional essay, written by Claude Opus.

The daily letter reads the full text of everything saved since the last one and writes
a commentary that makes the sources talk to each other. It always ends with the links
that did not resolve and the state of the pipeline, so a broken sync or a skipped run
shows up in your inbox rather than as a feed that quietly stops changing.

The essay runs every few days: Opus reads the summaries of the last months, picks a
handful of sources that circle one niche question, then reads them in full and writes an
essay across them. Past topics are fed back so it does not repeat itself.
"""
from __future__ import annotations

import html
import json
import random
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import (claudecli, config, crashpad, dailylog, db, mdlite, pipeline, prompts, readeck,
               telegram, usage)

SITE = config.SITE

# How far back the daily letter looks for sources it has not covered yet. A letter
# normally covers the last day; this only matters after an outage, and keeps the first
# letter after a long gap about recent material rather than a month of backlog.
DAILY_LOOKBACK_DAYS = 4     # daily-log blocks are dated at midnight, so 4 covers 3 whole days
SOURCE_CHARS = 60_000        # per source in the daily letter
TOTAL_CHARS = 450_000        # whole daily prompt budget for source text
ESSAY_SOURCE_CHARS = 90_000  # per source in the essay
CRASHPAD_STALE_DAYS = 3
MAX_LETTER_IMAGES = 40       # images passed to one letter-writing call
MAX_PLACED_IMAGES = 2        # pictures one letter section may show


def _utcnow() -> datetime:
    return datetime.utcnow()


def _host(url: str | None) -> str:
    try:
        return urlsplit(url or "").netloc.lower().removeprefix("www.")
    except ValueError:
        return ""


def _model(conn: sqlite3.Connection) -> str:
    return db.get_setting(conn, "letters.model", "claude-opus-5-5") or "claude-opus-5-5"


PROBE_TIMEOUT = 600
PROBE_SUFFIX = ("\n\n---\nThis is only a pre-check of the material above: do not do the "
                'task. Reply with exactly {"ok": true}')


@dataclass
class Guarded:
    res: claudecli.ClaudeResult
    kept: list
    dropped: list               # items the safeguards refused, left out of the call
    model: str
    cost: float

    @property
    def note(self) -> str:
        """A line for the reader when the letter is not what was asked for."""
        if self.dropped:
            return ""           # listed in their own section
        return f"*Written by {self.model}: the usual model's safeguards refused today's material.*" \
            if self.model else ""


def guarded_run(conn: sqlite3.Connection, run_id: int | None, kind: str, items: list,
                render, *, timeout: int) -> Guarded:
    """One letter-writing call over `items`, surviving a safeguard refusal.

    The safeguards judge the prompt as a whole, so one source - a paper about extracting
    model reasoning, say - refuses a letter about twenty. On a refusal the same prompt is
    tried once more, then on the fallback model; if that refuses too, the items are
    bisected with cheap probes on the usual model, the ones that trip it are dropped, and
    the call is made without them. `render(items)` returns the prompt and its images.
    """
    model = _model(conn)
    # How hard the letter models think. Empty leaves it to the CLI's default.
    effort = (db.get_setting(conn, "letters.effort", "high") or "").strip() or None
    cost = 0.0

    def call(subset: list, m: str, probe: bool = False) -> claudecli.ClaudeResult:
        nonlocal cost
        prompt, images = render(subset)
        if probe:
            res = claudecli.run_json(prompt + PROBE_SUFFIX, model=m, timeout=PROBE_TIMEOUT)
        else:
            res = claudecli.run_json(prompt, model=m, timeout=timeout, images=images or None,
                                     effort=effort)
        pipeline._record_call(conn, run_id, None, kind, res)
        cost += res.cost_usd or 0.0
        return res

    res = call(items, model)
    if not claudecli.refused_by_safeguards(res):
        return Guarded(res, items, [], "", cost)
    # The classifier is not deterministic near its threshold: the exact prompt that
    # refused letter 15 went through when replayed. So first, simply ask again.
    res = call(items, model)
    if not claudecli.refused_by_safeguards(res):
        return Guarded(res, items, [], "", cost)
    fallback = (db.get_setting(conn, "letters.fallback_model", "") or "").strip()
    if fallback and fallback != model:
        retry = call(items, fallback)
        if not claudecli.refused_by_safeguards(retry):
            return Guarded(retry, items, [], fallback, cost)

    dropped: list = []

    def bisect(subset: list) -> None:
        if not subset or not claudecli.refused_by_safeguards(call(subset, model, probe=True)):
            return
        if len(subset) == 1:
            dropped.append(subset[0])
            return
        half = len(subset) // 2
        bisect(subset[:half])
        bisect(subset[half:])

    half = len(items) // 2
    bisect(items[:half])
    bisect(items[half:])
    kept = [i for i in items if i not in dropped]
    if not dropped or not kept:
        # Refused only in combination, or nothing left: report the original refusal.
        res.error = f"{res.error} (fallback {fallback or 'off'} also refused; " \
                    f"{'no single source isolated' if not dropped else 'every source refused'})"
        return Guarded(res, items, dropped, "", cost)
    return Guarded(call(kept, model), kept, dropped, "", cost)


def _dropped_markdown(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> str:
    if not rows:
        return ""
    lines = ["## Left out",
             "Read, but Claude's safeguards refused to write about these, so they are not "
             "in the commentary above."]
    for s in rows:
        label = s["title"] or s["url"] or (s["block_text"] or "")[:80]
        lines.append(f"- [{label}]({readeck.link(conn, s['url'])})" if s["url"] else f"- {label}")
    return "\n".join(lines)


def _limits_block(conn: sqlite3.Connection) -> str | None:
    """Why a letter should not spend tokens right now, or None."""
    u = usage.read()
    if not u.ok:
        return None
    max_5h = db.get_float(conn, "pipeline.max_five_hour_pct", 85.0)
    max_7d = db.get_float(conn, "pipeline.max_seven_day_pct", 92.0)
    if u.five_hour is not None and u.five_hour >= max_5h:
        return f"5-hour limit at {u.five_hour:.0f}% (cap {max_5h:.0f}%)"
    if u.seven_day is not None and u.seven_day >= max_7d:
        return f"weekly limit at {u.seven_day:.0f}% (cap {max_7d:.0f}%)"
    return None


def _read_content(source: sqlite3.Row, limit: int) -> str:
    path = source["content_path"]
    if not path:
        return ""
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return ""
    if len(text) > limit:
        text = text[:limit] + "\n\n[... truncated ...]"
    return text


def _block_answer(conn: sqlite3.Connection, source_id: int) -> str:
    """A #rain block has no page: its content is the research already done for it."""
    parts = []
    for d in conn.execute(
        "SELECT title, body, links FROM droplets WHERE source_id = ? ORDER BY rank_in_source",
        (source_id,),
    ):
        links = []
        try:
            links = [f"[{l.get('title') or l['url']}]({l['url']})"
                     for l in json.loads(d["links"] or "[]") if l.get("url")]
        except (json.JSONDecodeError, TypeError, AttributeError):
            pass
        parts.append(f"### {d['title']}\n{d['body']}"
                     + (f"\nSources: {', '.join(links)}" if links else ""))
    return "\n\n".join(parts)


def _source_doc(conn: sqlite3.Connection, s: sqlite3.Row, limit: int) -> str:
    if s["kind"] == "block":
        answer = s["report"] or _block_answer(conn, s["id"])
        return (f'<resource kind="#rain note" saved="{s["last_seen"]}">\n'
                f"Question: {s['block_text']}\n\nAnswer:\n{answer[:limit]}\n"
                "</resource>")
    read = ' already_read="yes"' if s["key"] in readeck.read_urls(conn) else ""
    pub = readeck.published(conn, s["key"])
    pub = f' published="{pub}"' if pub else ""
    # first_seen is the day the reader saved it; last_seen moves when rain picks it up.
    return (f'<resource url="{readeck.link(conn, s["url"])}" saved="{s["first_seen"][:10]}"'
            f'{pub}{read}>\n'
            f"Title: {s['title'] or s['url']}\nAuthor: {s['author'] or 'unknown'}\n\n"
            f"{_read_content(s, limit)}\n</resource>")


# --- pipeline status ----------------------------------------------------------

LOGIN_WARN_DAYS = 14


def claude_login_expiry() -> datetime | None:
    """When the Claude credential dies: the setup-token token's stated last day, or an
    interactive login's refresh token. After this date every call fails."""
    if config.CLAUDE_TOKEN_EXPIRES:
        try:
            return datetime.strptime(config.CLAUDE_TOKEN_EXPIRES, "%Y-%m-%d")
        except ValueError:
            return None
    try:
        o = json.loads(config.CLAUDE_CREDENTIALS.read_text(encoding="utf-8"))["claudeAiOauth"]
        return datetime.utcfromtimestamp(int(o["refreshTokenExpiresAt"]) / 1000)
    except (OSError, KeyError, TypeError, ValueError):
        return None


def pipeline_status(conn: sqlite3.Connection) -> dict:
    """What the last run did and whether the crashpad is actually moving."""
    last = conn.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    stats = {}
    if last and last["stats"]:
        try:
            stats = json.loads(last["stats"])
        except json.JSONDecodeError:
            stats = {}
    fresh = stats.get("crashpad") or readeck.freshness()
    problems = []
    if last is None:
        problems.append("the pipeline has never run")
    else:
        if last["status"] in ("failed", "aborted"):
            problems.append(f"the last run {last['status']}: {last['error'] or ''}".strip())
        started = datetime.strptime(last["started_at"], "%Y-%m-%d %H:%M:%S")
        if _utcnow() - started > timedelta(hours=36):
            problems.append(f"no run since {last['started_at'][:16]} UTC")
    if stats.get("daily_log_error"):
        problems.append(f"the daily log could not be read: {stats['daily_log_error']}")
    if stats.get("usage_unavailable"):
        problems.append("plan usage could not be read, so the usage caps were not enforced")
    newest = fresh.get("newest_block")
    if fresh.get("exists") is False:
        problems.append(f"Readeck could not be read: {fresh.get('error', '')}".strip())
    elif newest:
        age = _utcnow() - datetime.strptime(newest, "%Y-%m-%d %H:%M")
        if age > timedelta(days=CRASHPAD_STALE_DAYS):
            problems.append(f"the newest Readeck item is from {newest} ({age.days} days "
                            "ago) - is Miniflux still pushing?")
    login_expiry = claude_login_expiry()
    if login_expiry and login_expiry - _utcnow() < timedelta(days=LOGIN_WARN_DAYS):
        problems.append(f"the Claude token expires {login_expiry:%Y-%m-%d} - make a new "
                        "one with `claude setup-token` before then")
    calls = conn.execute("SELECT ok, error FROM claude_calls ORDER BY id DESC LIMIT 5").fetchall()
    if calls and not any(c["ok"] for c in calls):
        problems.append(f"the last {len(calls)} Claude calls all failed: "
                        f"{(calls[0]['error'] or '')[:200]}")
    backlog = conn.execute(
        "SELECT COUNT(*) AS c FROM sources WHERE status = 'pending' "
        "OR (status = 'failed' AND attempts < ?)", (pipeline.MAX_ATTEMPTS,)
    ).fetchone()["c"]
    unread = conn.execute(
        "SELECT COUNT(*) AS c FROM droplets d JOIN sources s ON s.id = d.source_id "
        "LEFT JOIN reads r ON r.droplet_id = d.id "
        "WHERE s.hidden_at IS NULL AND r.droplet_id IS NULL"
    ).fetchone()["c"]
    return {"ok": not problems, "problems": problems, "last": dict(last) if last else None,
            "stats": stats, "crashpad": fresh, "backlog": backlog, "unread": unread,
            "login_expiry": login_expiry}


def status_markdown(st: dict) -> str:
    lines = ["## Pipeline"]
    if st["ok"]:
        lines.append("✅ Everything ran.")
    else:
        lines.append("⚠️ **Something needs attention:**")
        lines += [f"- {p}" for p in st["problems"]]
        lines.append("")
    last, s = st["last"], st["stats"]
    if last:
        lines.append(
            f"- Last run: {last['status']} at {last['started_at'][:16]} UTC · "
            f"{s.get('sources_ok', 0)} sources done, {s.get('sources_failed', 0)} failed, "
            f"{s.get('droplets', 0)} droplets"
            + (f" · {s['new_url_sources']} new links found"
               if "new_url_sources" in s else ""))
    c = st["crashpad"]
    if c.get("exists"):
        lines.append(f"- Newest Readeck item: {c.get('newest_block') or '?'} UTC")
    # Only worth a line once it is close; by then it is also listed as a problem.
    if st.get("login_expiry") and st["login_expiry"] - _utcnow() < timedelta(days=LOGIN_WARN_DAYS):
        lines.append(f"- Claude token valid until {st['login_expiry']:%Y-%m-%d}")
    if st["backlog"]:
        lines.append(f"- Waiting to be processed: {st['backlog']}")
    return "\n".join(lines)


# --- vcard --------------------------------------------------------------------

def _vcard_history(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT vcard_json FROM digests WHERE kind = 'daily' "
                          "AND vcard_json IS NOT NULL ORDER BY id DESC"):
        try:
            out.append(json.loads(r["vcard_json"]))
        except (json.JSONDecodeError, TypeError):
            continue
    return out


def pick_vcard(conn: sqlite3.Connection, blocks: list[crashpad.Block] | None = None,
               rng: random.Random | None = None) -> dict | None:
    """Today's #vcard: a shuffle without repeats, then a fresh round once all are shown.

    Rounds are numbered in what is stored, so a round's end is never guessed from the
    order of past picks. A vcard written mid-round simply joins the cards left to draw.
    """
    if blocks is None:
        try:
            blocks = dailylog.load()
        except (OSError, UnicodeDecodeError):
            return None
    cards = {f"{b.at} {b.text_hash}": {"text": crashpad.vcard_text(b), "date": b.date}
             for b in crashpad.vcards(blocks) if crashpad.vcard_text(b)}
    return _draw(conn, cards, rng)


def _highlight_link(conn: sqlite3.Connection, h: dict) -> str:
    """The reader's Readeck copy of the bookmark a highlight is from, else its page."""
    if config.READECK_LINK_URL and h.get("bookmark_id"):
        return f"{config.READECK_LINK_URL}/bookmarks/{h['bookmark_id']}"
    url = h.get("bookmark_url") or ""
    return readeck.link(conn, crashpad.normalize_url(url) or url)


def pick_highlight(conn: sqlite3.Connection, rng: random.Random | None = None) -> dict | None:
    """One Readeck highlight, resurfaced: the same shuffle without repeats as vcards."""
    # A card is a nicety: no shape of answer from Readeck may cost the letter.
    try:
        cards = {f"hl:{h['id']}": {"text": h["text"].strip(), "date": (h.get("created") or "")[:10],
                                   "title": (h.get("bookmark_title") or "").strip(),
                                   "url": _highlight_link(conn, h)}
                 for h in readeck.highlights() if h.get("id") and h.get("text", "").strip()}
    except Exception:
        return None
    return _draw(conn, cards, rng)


def _draw(conn: sqlite3.Connection, cards: dict[str, dict],
          rng: random.Random | None = None) -> dict | None:
    if not cards:
        return None
    history = _vcard_history(conn)
    rnd = int(history[0].get("round", 1)) if history else 1
    shown = {h.get("key") for h in history if h.get("round") == rnd}
    left = [k for k in cards if k not in shown]
    if not left:
        rnd += 1
        # Start the new round anywhere but on yesterday's card.
        left = [k for k in cards if k != history[0].get("key")] or list(cards)
    key = (rng or random).choice(sorted(left))
    return {**cards[key], "key": key, "round": rnd}


def _vcard(d: sqlite3.Row | dict) -> dict | None:
    try:
        raw = d["vcard_json"]
    except (KeyError, IndexError):
        return None
    try:
        v = json.loads(raw) if raw else None
    except (json.JSONDecodeError, TypeError):
        return None
    return v if isinstance(v, dict) and v.get("text") else None


def vcard_date(v: dict) -> str:
    try:
        dt = datetime.strptime(v.get("date") or "", "%Y-%m-%d")
    except ValueError:
        return v.get("date") or ""
    return f"{dt.day} {dt.strftime('%B %Y')}"


def vcard_html(d: sqlite3.Row | dict) -> str:
    """The vcard block atop a letter, for the email and the site alike."""
    v = _vcard(d)
    if not v:
        return ""
    return (f'<div class="vcard"><div class="vcard-text">{mdlite.render(v["text"], breaks=True)}</div>'
            f'<div class="vcard-date">{html.escape(vcard_date(v))}</div></div>')


# --- daily letter -------------------------------------------------------------

def _covered_ids(conn: sqlite3.Connection, again: bool = False) -> set[int]:
    """Sources a daily letter has already covered. `again` forgets the latest letter,
    so it can be written a second time from the same material."""
    out: set[int] = set()
    rows = conn.execute("SELECT source_ids FROM digests WHERE kind = 'daily' "
                        "AND status IN ('ok', 'empty') ORDER BY id DESC").fetchall()
    for r in rows[1:] if again else rows:
        try:
            out.update(int(i) for i in json.loads(r["source_ids"] or "[]"))
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return out


def daily_candidates(conn: sqlite3.Connection, lookback_days: int = DAILY_LOOKBACK_DAYS,
                     again: bool = False) -> list[sqlite3.Row]:
    """Recently saved sources that no daily letter has covered yet, newest first."""
    since = (_utcnow() - timedelta(days=lookback_days)).strftime("%Y-%m-%d %H:%M")
    covered = _covered_ids(conn, again)
    rows = conn.execute(
        "SELECT * FROM sources WHERE hidden_at IS NULL AND id IN "
        "(SELECT source_id FROM mentions WHERE crashpad_at >= ?) ORDER BY last_seen DESC",
        (since,),
    ).fetchall()
    return [r for r in rows if r["id"] not in covered]


def _unresolved_markdown(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> str:
    if not rows:
        return ""
    lines = ["## Links that didn't resolve",
             "Saved, but rain could not read them, so they are not in the commentary "
             "above."]
    for s in rows:
        label = s["url"] or (s["block_text"] or s["key"])[:80]
        if s["status"] == "pending":
            why = "not processed yet (queued for the next run)"
        elif s["attempts"] < pipeline.MAX_ATTEMPTS:
            why = f"retrying ({s['attempts']}/{pipeline.MAX_ATTEMPTS}): {s['error'] or ''}"
        else:
            why = f"gave up after {s['attempts']} attempts: {s['error'] or ''}"
        link = f"[{label}]({readeck.link(conn, s['url'])})" if s["url"] else label
        lines.append(f"- {link} — {why.strip()[:200]}")
    return "\n".join(lines)


def _store(conn: sqlite3.Connection, **fields) -> int:
    fields.setdefault("created_at", db.now())
    cols = ", ".join(fields)
    cur = conn.execute(f"INSERT INTO digests({cols}) VALUES ({', '.join('?' * len(fields))})",
                       list(fields.values()))
    conn.commit()
    return int(cur.lastrowid)


def _source_images(s: sqlite3.Row) -> list[str]:
    try:
        return [p for p in json.loads(s["images"] or "[]") if Path(p).exists()]
    except (json.JSONDecodeError, TypeError, IndexError, KeyError):
        return []


IMAGE_REF_RE = re.compile(r"\[image (\d+)\]")


def _cite(doc: str, own: list[str], images: list[str]) -> str:
    """Renumber one source's "[image N]" so the number is unique across the prompt,
    adding the files it cites to `images`. A source numbers its own from 1; a picture
    cut away with truncated text, or past the letter's limit, is not passed."""
    numbers: dict[int, int] = {}

    def renumber(m: re.Match) -> str:
        n = int(m.group(1))
        if n not in numbers:
            if not 1 <= n <= len(own) or len(images) >= MAX_LETTER_IMAGES:
                return "[image not included]"
            images.append(own[n - 1])
            numbers[n] = len(images)
        return f"[image {numbers[n]}]"

    return IMAGE_REF_RE.sub(renumber, doc)


def _letter_docs(conn: sqlite3.Connection, rows: list[sqlite3.Row],
                 per: int) -> tuple[str, list[str]]:
    """The resources for the letter prompt, and the images they cite in order."""
    docs, images = [], []
    for s in rows:
        docs.append(_cite(_source_doc(conn, s, per), _source_images(s), images))
    return "\n\n".join(docs), images


def place_images(body: str, images: list[str], limit: int = MAX_PLACED_IMAGES) -> str:
    """The letter may show a picture by putting its "[image N]" on a line of its own.
    That line becomes a markdown picture of the stored file, which Telegram sends in
    place; any other mention of an image number is taken out."""
    placed: list[str] = []
    out = []
    for block in re.split(r"\n\s*\n", body):
        m = re.fullmatch(r"\s*\[image (\d+)\]\s*", block)
        if m:
            n = int(m.group(1))
            if 1 <= n <= len(images) and images[n - 1] not in placed and len(placed) < limit:
                placed.append(images[n - 1])
                out.append(f"![]({images[n - 1]})")
            continue
        block = re.sub(r"[ \t]*\(?\[image (?:\d+|not included)\]\)?", "", block)
        if block.strip():
            out.append(block)
    return "\n\n".join(out)


def rain_section(rows: list[sqlite3.Row]) -> str:
    """Your #rain questions answered since the last letter: summary and report link."""
    if not rows:
        return ""
    lines = ["## Your #rain questions"]
    for s in rows:
        q = (s["block_text"] or "").strip()
        first = q.splitlines()[0][:160] if q else "#rain"
        summary = pipeline.report_summary(s["report"]) or (s["summary"] or "")
        lines.append(f"### {first}")
        if summary:
            lines.append(summary)
        lines.append("*The full report follows this letter.*")
        lines.append("")
    return "\n".join(lines).strip()


FEED_POST_CHARS = 100_000    # a weekly roundup runs to 70-80k; half of it is not the roundup


def feeds_section(conn: sqlite3.Connection, rows: list[sqlite3.Row],
                  run_id: int | None) -> tuple[str, float]:
    """The 'From your feeds' section, and what it cost."""
    def render(subset: list[sqlite3.Row]) -> tuple[str, list[str]]:
        images: list[str] = []
        docs = "\n\n".join(
            f'<post feed="{s["origin"]}" url="{readeck.link(conn, s["url"])}" '
            f'published="{readeck.published(conn, s["key"]) or s["first_seen"][:10]}">\n'
            f"Title: {s['title'] or s['url']}\n\n"
            f"{_cite(_read_content(s, FEED_POST_CHARS), _source_images(s), images)}\n</post>"
            for s in subset)
        return prompts.render(
            pipeline.prompt_for(conn, "prompt.feeds"),
            profile=pipeline.prompt_for(conn, "profile"), n_posts=len(subset), posts=docs,
        ), images

    g = guarded_run(conn, run_id, "feeds", rows, render, timeout=1500)
    res = g.res
    body = ((res.data or {}).get("body") or "").strip() if res.ok and isinstance(res.data, dict) else ""
    body = place_images(body, render(g.kept)[1])
    if body and g.dropped:
        body += "\n\nLeft out (refused by Claude's safeguards): " + ", ".join(
            f"[{s['title'] or s['url']}]({readeck.link(conn, s['url'])})" for s in g.dropped)
    elif body and g.note:
        body += f"\n\n{g.note}"
    if not body:
        # The posts are still worth listing when the summary fails.
        body = "\n".join(f"- [{s['title'] or s['url']}]({readeck.link(conn, s['url'])}) — "
                         f"*{s['origin']}*"
                         for s in rows)
        body += f"\n\n(Summaries unavailable: {(res.error or 'empty response')[:150]})"
    return "## From your feeds\n\n" + body, g.cost


def write_daily(conn: sqlite3.Connection, run_id: int | None = None,
                again: bool = False) -> int:
    """Write today's letter. Returns the digest id (status ok, empty or failed)."""
    now = _utcnow()
    rows = daily_candidates(conn, again=again)
    ok = [r for r in rows if r["status"] == "ok"]
    unresolved = [r for r in rows if r["status"] != "ok"]
    # #rain answers get their own section with a link to the full report; the
    # commentary is about what you saved to read.
    blocks = [r for r in ok if r["kind"] == "block"]
    # Posts from followed feeds get their own section; the commentary is about what
    # you chose to save.
    # A feed post already read in Readeck needs no summary; it still counts as covered.
    done = readeck.read_urls(conn)
    followed = [r for r in ok if r["kind"] != "block" and r["origin"] and r["key"] not in done]
    reading = [r for r in ok if r["kind"] != "block" and not r["origin"]]
    # Only settled sources count as covered. One still being retried shows up again in
    # a later letter, either in the commentary or again as unresolved.
    settled = ok + [r for r in unresolved
                    if r["status"] == "failed" and r["attempts"] >= pipeline.MAX_ATTEMPTS]
    st = pipeline_status(conn)
    # A note of your own values opens the letter when the log has any; until then,
    # a highlight from the archive does.
    vcard = pick_vcard(conn) or pick_highlight(conn)

    status_md = "\n\n".join(x for x in (_unresolved_markdown(conn, unresolved),
                                        status_markdown(st)) if x)
    period_start = min((r["last_seen"] for r in rows), default=None)
    period_end = max((r["last_seen"] for r in rows), default=None)
    base = dict(kind="daily", status_md=status_md, period_start=period_start,
                period_end=period_end, run_id=run_id,
                source_ids=json.dumps([r["id"] for r in settled]),
                vcard_json=json.dumps(vcard) if vcard else None)
    cost = 0.0

    feeds_md = ""
    if followed and not _limits_block(conn):
        feeds_md, feeds_cost = feeds_section(conn, followed, run_id)
        cost += feeds_cost

    def compose(commentary: str) -> str:
        return "\n\n".join(p for p in (commentary, feeds_md, rain_section(blocks)) if p)

    def title_for(default: str) -> str:
        return default

    if not reading:
        title = ("From your feeds" if feeds_md else "Your #rain answers" if blocks else
                 "Nothing new today" if st["ok"] else
                 "Nothing new today — and the pipeline needs a look")
        return _store(conn, status="ok" if blocks or feeds_md else "empty",
                      title=title_for(title),
                      body=compose(""), cost_usd=cost or None, **base)

    blocked = _limits_block(conn)
    if blocked:
        return _store(conn, status="failed", title=title_for("Letter not written"),
                      error=f"skipped: {blocked}", body=compose(""),
                      **{**base, "source_ids": "[]"})

    period = (f"{period_start} to {period_end}" if period_start != period_end
              else str(period_start))

    def render(subset: list[sqlite3.Row]) -> tuple[str, list[str]]:
        per = max(8_000, min(SOURCE_CHARS, TOTAL_CHARS // len(subset)))
        docs, images = _letter_docs(conn, subset, per)
        return prompts.render(
            pipeline.prompt_for(conn, "prompt.newsletter"),
            profile=pipeline.prompt_for(conn, "profile"),
            date=now.strftime("%Y-%m-%d"), period=period, n_sources=len(subset), sources=docs,
        ), images

    g = guarded_run(conn, run_id, "daily", reading, render, timeout=1800)
    res = g.res
    cost += g.cost
    data = res.data if res.ok and isinstance(res.data, dict) else {}
    body = place_images((data.get("body") or "").strip(), render(g.kept)[1])
    if not body:
        err = res.error or "no body in the response"
        return _store(conn, status="failed", title=title_for("Letter failed"),
                      error=err[:1000], body=compose(""), cost_usd=cost,
                      **{**base, "source_ids": "[]"})
    if g.note:
        body += f"\n\n{g.note}"
    # A dropped source counts as covered: it would only be refused again tomorrow.
    status_md = "\n\n".join(x for x in (_dropped_markdown(conn, g.dropped), status_md) if x)
    return _store(conn, status="ok",
                  title=title_for((data.get("title") or "Today").strip()[:200]),
                  body=compose(body), cost_usd=cost, **{**base, "status_md": status_md})


# --- essay --------------------------------------------------------------------

def essay_due(conn: sqlite3.Connection) -> bool:
    every = db.get_float(conn, "letters.essay_every_days", 7)
    if every <= 0:
        return False
    # An essay is weekend reading: only on its day, however long since the last one.
    weekday = db.get_int(conn, "letters.essay_weekday", 5)
    if weekday >= 0 and _utcnow().weekday() != weekday:
        return False
    last = conn.execute("SELECT created_at FROM digests WHERE kind = 'essay' "
                        "AND status = 'ok' ORDER BY id DESC LIMIT 1").fetchone()
    if last is None:
        return True
    age = _utcnow() - datetime.strptime(last["created_at"], "%Y-%m-%d %H:%M:%S")
    # A little slack so a run landing a few minutes early does not slip a whole day.
    return age >= timedelta(days=every) - timedelta(hours=2)


def essay_catalogue(conn: sqlite3.Connection, window_days: int) -> list[sqlite3.Row]:
    since = (_utcnow() - timedelta(days=window_days)).strftime("%Y-%m-%d %H:%M")
    return conn.execute(
        "SELECT * FROM sources WHERE status = 'ok' AND hidden_at IS NULL "
        "AND kind = 'url' AND summary IS NOT NULL AND summary != '' AND last_seen >= ? "
        "ORDER BY last_seen DESC", (since,),
    ).fetchall()


def past_topics(conn: sqlite3.Connection) -> list[str]:
    return [f"- {r['topic']} (\"{r['title']}\", {r['created_at'][:10]})"
            for r in conn.execute("SELECT topic, title, created_at FROM digests "
                                  "WHERE kind = 'essay' AND status = 'ok' ORDER BY id")]


def write_essay(conn: sqlite3.Connection, run_id: int | None = None) -> int:
    window = db.get_int(conn, "letters.essay_window_days", 180)
    n = db.get_int(conn, "letters.essay_n_sources", 5)
    cat = essay_catalogue(conn, window)
    if len(cat) < 3:
        return _store(conn, kind="essay", status="failed", title="Essay not written",
                      error=f"only {len(cat)} summarised sources in the last {window} days",
                      run_id=run_id)
    blocked = _limits_block(conn)
    if blocked:
        return _store(conn, kind="essay", status="failed", title="Essay not written",
                      error=f"skipped: {blocked}", run_id=run_id)

    by_id = {r["id"]: r for r in cat}
    catalogue = "\n\n".join(
        f"[{r['id']}] {r['title'] or r['url']} — {r['author'] or 'unknown'} "
        f"({_host(r['url'])}, saved {r['last_seen'][:10]})\n{r['summary']}" for r in cat)
    topics = past_topics(conn)
    profile = pipeline.prompt_for(conn, "profile")
    model = _model(conn)
    pick = claudecli.run_json(prompts.render(
        pipeline.prompt_for(conn, "prompt.essay_pick"),
        profile=profile, n_sources=n, window_days=window,
        past_topics="\n".join(topics) or "(none yet)", catalogue=catalogue,
    ), model=model, timeout=1200)
    pipeline._record_call(conn, run_id, None, "essay", pick)
    choice = pick.data if pick.ok and isinstance(pick.data, dict) else {}
    ids = []
    for i in choice.get("source_ids") or []:
        try:
            if int(i) in by_id and int(i) not in ids:
                ids.append(int(i))
        except (TypeError, ValueError):
            continue
    topic = (choice.get("topic") or "").strip()
    angle = (choice.get("angle") or "").strip()
    if len(ids) < 2 or not topic:
        return _store(conn, kind="essay", status="failed", title="Essay not written",
                      error=(pick.error or f"bad pick: {pick.raw[:300]}")[:1000],
                      cost_usd=pick.cost_usd, run_id=run_id)

    def render(subset: list[int]) -> tuple[str, list[str]]:
        docs = "\n\n".join(_source_doc(conn, by_id[i], ESSAY_SOURCE_CHARS) for i in subset)
        return prompts.render(
            pipeline.prompt_for(conn, "prompt.essay_write"),
            profile=profile, topic=topic, angle=angle, sources=docs,
        ), []

    g = guarded_run(conn, run_id, "essay", ids, render, timeout=1800)
    res, ids = g.res, g.kept
    cost = (pick.cost_usd or 0) + g.cost
    data = res.data if res.ok and isinstance(res.data, dict) else {}
    body = (data.get("body") or "").strip()
    if body and g.note:
        body += f"\n\n{g.note}"
    if not body:
        return _store(conn, kind="essay", status="failed", title="Essay failed",
                      topic=topic, error=(res.error or "no body")[:1000],
                      source_ids=json.dumps(ids), cost_usd=cost, run_id=run_id)
    return _store(conn, kind="essay", status="ok",
                  title=(data.get("title") or topic).strip()[:200], topic=topic,
                  body=f"*{angle}*\n\n{body}" if angle else body,
                  source_ids=json.dumps(ids), cost_usd=cost, run_id=run_id)


# --- delivery -----------------------------------------------------------------

def full_markdown(d: sqlite3.Row | dict) -> str:
    return "\n\n".join(x for x in (d["body"] or "", d["status_md"] or "") if x)


def sources_for(conn: sqlite3.Connection, d: sqlite3.Row | dict) -> list[dict]:
    try:
        ids = [int(i) for i in json.loads(d["source_ids"] or "[]")]
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT id, kind, url, title, author, status, last_seen, block_text FROM sources "
        f"WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()
    order = {i: n for n, i in enumerate(ids)}
    return sorted((dict(r) for r in rows), key=lambda r: order.get(r["id"], 0))


def card_markdown(d: sqlite3.Row | dict) -> str:
    """The vcard or resurfaced highlight that opens a letter, as markdown."""
    v = _vcard(d)
    if not v:
        return ""
    quote = "\n".join(f"> {line}" for line in v["text"].splitlines() if line.strip())
    if v.get("title") and str(v.get("url", "")).startswith("http"):
        where = f"[{v['title']}]({v['url']})"
    else:
        where = v.get("title") or ""
    when = vcard_date(v)
    credit = ", ".join(x for x in (where, f"highlighted {when}" if where and when else when) if x)
    return quote + (f"\n\n*{credit}*" if credit else "")


def letter_markdown(d: sqlite3.Row | dict) -> str:
    """The whole letter as it is sent: title, opening card, body, status."""
    kind = "essay" if d["kind"] == "essay" else "letter"
    head = f"# 🌧 {d['title'] or kind}\n\n*rain {kind} · {d['created_at'][:10]}*"
    error = f"⚠️ {d['error']}" if d["error"] else ""
    return "\n\n".join(x for x in (head, card_markdown(d), error, d["body"] or "",
                                    d["status_md"] or "") if x)


def reports_for(conn: sqlite3.Connection, d: sqlite3.Row | dict) -> list[str]:
    """The full #rain reports a letter summarises, each as its own message."""
    out = []
    for s in sources_for(conn, d):
        row = conn.execute("SELECT block_text, report FROM sources WHERE id = ? "
                           "AND kind = 'block' AND report IS NOT NULL", (s["id"],)).fetchone()
        if row and row["report"].strip():
            first = (row["block_text"] or "#rain").strip().splitlines()[0][:160]
            out.append(f"# {first}\n\n{row['report'].strip()}")
    return out


def deliver(conn: sqlite3.Connection, digest_id: int) -> tuple[bool, str]:
    d = conn.execute("SELECT * FROM digests WHERE id = ?", (digest_id,)).fetchone()
    if d is None:
        return False, "no such letter"
    ok, msg = telegram.send(letter_markdown(d))
    if ok:
        for report in reports_for(conn, d):
            sent, why = telegram.send(report)
            if not sent:
                ok, msg = False, f"letter sent, a #rain report was not: {why}"
                break
    # The columns keep upstream's names; "emailed" here means sent to Telegram.
    conn.execute("UPDATE digests SET emailed_at = ?, email_error = ? WHERE id = ?",
                 (db.now() if ok else None, None if ok else msg[:500], digest_id))
    conn.commit()
    return ok, msg


def after_run(conn: sqlite3.Connection, run_id: int | None) -> dict:
    """Called at the end of the daily job: today's letter, and the essay when due."""
    out: dict = {}
    if db.get_setting(conn, "letters.daily_enabled", "1") == "1":
        did = write_daily(conn, run_id)
        out["daily"] = did
        out["daily_email"] = deliver(conn, did)
        out["daily_status"] = conn.execute(
            "SELECT status FROM digests WHERE id = ?", (did,)).fetchone()["status"]
    if essay_due(conn):
        eid = write_essay(conn, run_id)
        out["essay"] = eid
        row = conn.execute("SELECT status FROM digests WHERE id = ?", (eid,)).fetchone()
        if row and row["status"] == "ok":
            out["essay_email"] = deliver(conn, eid)
    return out
