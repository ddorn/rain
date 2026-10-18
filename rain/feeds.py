"""Feeds you follow (RSS or Atom): new posts become sources for the daily letter.

A post is ingested like a link you saved, stamped with its publication time as the
"saved" time so the letter picks it up the same way, and marked with the feed it came
from so the letter can give it its own section. Only posts published in the last few
days are taken: adding a feed never floods the next letter with its whole archive.
"""
from __future__ import annotations

import html
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from . import config, crashpad, db

LOOKBACK_DAYS = 3
UA = f"rain/0.1 (+{config.SITE})"

def _text(pattern: str, blob: str) -> str:
    m = re.search(pattern, blob, re.S)
    if not m:
        return ""
    value = re.sub(r"^<!\[CDATA\[|\]\]>$", "", m.group(1).strip())
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


def _when(raw: str) -> datetime | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        dt = parsedate_to_datetime(raw)                       # RSS: RFC 822
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))   # Atom: ISO 8601
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse(xml: str) -> tuple[str, list[dict]]:
    """(feed title, entries) for RSS and Atom alike, newest first as the feed lists them."""
    head = xml.split("<item", 1)[0].split("<entry", 1)[0]
    feed_title = _text(r"<title[^>]*>(.*?)</title>", head)
    entries = []
    for m in re.finditer(r"<(entry|item)\b(.*?)</\1>", xml, re.S):
        e = m.group(2)
        link = (re.search(r'<link[^>]*rel="alternate"[^>]*href="([^"]+)"', e)
                or re.search(r'<link[^>]*href="([^"]+)"', e)
                or re.search(r"<link>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</link>", e, re.S))
        url = html.unescape(link.group(1).strip()) if link else ""
        guid = _text(r"<(?:guid|id)[^>]*>(.*?)</(?:guid|id)>", e) or url
        entries.append({
            "title": _text(r"<title[^>]*>(.*?)</title>", e),
            "url": url,
            "guid": guid,
            "published": _when(_text(r"<(?:published|pubDate|updated|dc:date)>(.*?)</", e)),
        })
    return feed_title, entries


def fetch_feed(url: str, timeout: int = 30) -> tuple[str, list[dict]]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse(resp.read().decode("utf-8", "replace"))


def feed_urls(conn: sqlite3.Connection, key: str = "letters.feeds") -> list[str]:
    return [u.strip() for u in (db.get_setting(conn, key, "") or "").split()
            if u.strip().startswith("http")]


def ingest(conn: sqlite3.Connection, lookback_days: int = LOOKBACK_DAYS) -> dict:
    """Turn new posts from followed feeds into pending sources. Idempotent."""
    from . import pipeline

    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    stats = {"feeds": 0, "feed_posts": 0, "feed_errors": []}
    for furl in feed_urls(conn):
        try:
            title, entries = fetch_feed(furl)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            stats["feed_errors"].append(f"{furl}: {exc}")
            continue
        stats["feeds"] += 1
        name = title or furl
        for e in entries:
            if not e["guid"] or conn.execute("SELECT 1 FROM feed_items WHERE guid = ?",
                                             (e["guid"],)).fetchone():
                continue
            url = crashpad.normalize_url(e["url"]) if e["url"] else None
            fresh = e["published"] is not None and e["published"] >= cutoff
            source_id = None
            if fresh and url:
                at = e["published"].strftime("%Y-%m-%d %H:%M")
                created = pipeline._upsert_source(conn, kind="url", key=url, url=url,
                                                  block_text=None, text_hash=None, at=at)
                pipeline._add_mention(conn, url, at)
                row = conn.execute("SELECT id FROM sources WHERE key = ?", (url,)).fetchone()
                source_id = row["id"]
                if created:
                    conn.execute("UPDATE sources SET origin = ? WHERE id = ?",
                                 (name[:120], source_id))
                    stats["feed_posts"] += 1
            # Old posts are recorded too, so they are never picked up later.
            conn.execute(
                "INSERT INTO feed_items(guid, feed_url, url, title, published, source_id,"
                " created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (e["guid"], furl, url, e["title"][:300],
                 e["published"].strftime("%Y-%m-%d %H:%M") if e["published"] else None,
                 source_id, db.now()))
    conn.commit()
    return stats
