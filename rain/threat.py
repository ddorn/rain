"""A daily, factual watch on the Russian military threat to Estonia.

Opus searches the news against an editable framework of tiers and signals, and returns
facts - each one dated, sourced and tagged with the tier of the signal it matches. The
wording of the letter section is produced here from that structure, not by the model,
so it stays a list of facts with a tier rather than drifting into commentary.
"""
from __future__ import annotations

import json
import sqlite3
import urllib.error
from datetime import datetime

from . import claudecli, db, feeds, pipeline, prompts

TIER_NAMES = {1: "Baseline", 2: "Elevated", 3: "Serious", 4: "Severe", 5: "Critical"}
FEED_ITEMS = 15


def high_tier(conn: sqlite3.Connection) -> int:
    return db.get_int(conn, "threat.high_tier", 3)


def previous(conn: sqlite3.Connection) -> dict | None:
    row = conn.execute("SELECT threat_json FROM digests WHERE threat_json IS NOT NULL "
                       "ORDER BY id DESC LIMIT 1").fetchone()
    try:
        data = json.loads(row["threat_json"]) if row else None
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) and data.get("tier") else None


REPORTED_DAYS = 7


def reported(conn: sqlite3.Connection, days: int = REPORTED_DAYS) -> list[dict]:
    """Every fact the letters showed in the last `days`, new or ongoing."""
    out = []
    for r in conn.execute("SELECT created_at, threat_json FROM digests WHERE threat_json "
                          "IS NOT NULL AND created_at >= datetime('now', ?) ORDER BY id",
                          (f"-{days} days",)):
        try:
            a = json.loads(r["threat_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        for f in (a.get("new") or []) + (a.get("ongoing") or []):
            out.append({**f, "reported": r["created_at"][:10]})
    return out


def _feed_items(conn: sqlite3.Connection) -> str:
    """Titles and links from the reader's alert feeds (e.g. Google Alerts as RSS)."""
    out = []
    for url in feeds.feed_urls(conn, "threat.feeds"):
        try:
            _, entries = feeds.fetch_feed(url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            out.append(f"(feed {url} could not be read: {exc})")
            continue
        for e in entries[:FEED_ITEMS]:
            when = e["published"].strftime("%Y-%m-%d") if e["published"] else ""
            out.append(f"- {e['title']} ({when}) {e['url']}")
    return "\n".join(out) or "(no alert feeds configured)"


def assess(conn: sqlite3.Connection, run_id: int | None = None) -> dict:
    """Run today's assessment. Returns the parsed result, or {"error": ...}."""
    prev = previous(conn)
    seen = reported(conn)
    prompt = prompts.render(
        pipeline.prompt_for(conn, "prompt.threat"),
        framework=pipeline.prompt_for(conn, "threat.framework"),
        date=datetime.utcnow().strftime("%Y-%m-%d"),
        previous=json.dumps(prev, ensure_ascii=False, indent=1) if prev else "",
        reported="\n".join(
            f"- [{f['reported']}] Tier {f.get('tier')}: {f.get('fact')} "
            + " ".join(l.get("url", "") for l in f.get("links") or [])
            for f in seen) or "(nothing yet)",
        feeds=_feed_items(conn),
    )
    model = db.get_setting(conn, "letters.model", "claude-opus-5-5")
    res = claudecli.run_json(prompt, model=model, allowed_tools=["WebSearch", "WebFetch"],
                             timeout=1800)
    pipeline._record_call(conn, run_id, None, "threat", res)
    data = res.data if res.ok and isinstance(res.data, dict) else None
    try:
        tier = int(data["tier"]) if data else 0
    except (KeyError, TypeError, ValueError):
        tier = 0
    if not 1 <= tier <= 5:
        return {"error": res.error or f"no valid tier in the response: {res.raw[:300]}"}

    def facts(key: str) -> list[dict]:
        out = []
        for f in data.get(key) or []:
            if not isinstance(f, dict) or not (f.get("fact") or "").strip():
                continue
            try:
                ft = max(1, min(5, int(f.get("tier") or 1)))
            except (TypeError, ValueError):
                ft = 1
            links = [l for l in (f.get("links") or [])
                     if isinstance(l, dict) and (l.get("url") or "").startswith("http")]
            out.append({"fact": f["fact"].strip(), "tier": ft,
                        "date": (f.get("date") or f.get("since") or "")[:10], "links": links})
        # Highest tier first, newest first within a tier.
        out.sort(key=lambda f: f["date"], reverse=True)
        return sorted(out, key=lambda f: -f["tier"])

    # Backstops for the prompt's rules. A "new" fact citing only articles the reader was
    # already shown is the same story again; an update brings its own article. Ongoing
    # items are there to justify a raised tier, so Tier 1 background never belongs.
    seen_urls = {l.get("url") for f in seen for l in f.get("links") or []}
    new = [f for f in facts("new")
           if not f["links"] or not all(l["url"] in seen_urls for l in f["links"])]
    ongoing = [f for f in facts("ongoing") if f["tier"] >= 2]
    return {"tier": tier, "tier_reason": (data.get("tier_reason") or "").strip(),
            "new": new, "ongoing": ongoing,
            "previous_tier": prev.get("tier") if prev else None,
            "cost_usd": res.cost_usd}


def _fact_line(f: dict) -> str:
    links = ", ".join(f"[{(l.get('title') or 'source')[:60]}]({l['url']})" for l in f["links"][:3])
    date = f" ({f['date']})" if f["date"] else ""
    return f"- {f['fact']} — **Tier {f['tier']}**{date}" + (f" · {links}" if links else "")


def markdown(a: dict, site: str) -> str:
    if a.get("error"):
        return ("## Russia → Estonia watch\n"
                f"⚠️ Today's assessment failed: {a['error'][:300]}. Check the sources "
                f"directly - [framework and sources]({site}/threat).")
    t = a["tier"]
    change = ""
    if a.get("previous_tier") and a["previous_tier"] != t:
        change = f" (was Tier {a['previous_tier']})"
    lines = [f"## Russia → Estonia: Tier {t} of 5 — {TIER_NAMES.get(t, '')}{change}"]
    if a.get("tier_reason"):
        lines.append(a["tier_reason"])
    lines.append("")
    lines.append("**New since the last letter**")
    lines += [_fact_line(f) for f in a["new"]] or ["- Nothing new matching a signal."]
    if a["ongoing"]:
        lines.append("")
        lines.append(f"**Why the tier is at {t}**")
        lines += [_fact_line(f) for f in a["ongoing"]]
    lines.append("")
    lines.append(f"[Tiers, signals and sources]({site}/threat)")
    return "\n".join(lines)


def headline(a: dict) -> str:
    """Title for a letter led by a high tier: the tier and its most serious new fact."""
    top = max(a["new"] or a["ongoing"] or [{"fact": ""}], key=lambda f: f.get("tier", 0))
    fact = top["fact"].rstrip(".")
    return f"⚠️ Tier {a['tier']}: {fact}"[:200] if fact else f"⚠️ Russia → Estonia at Tier {a['tier']}"
