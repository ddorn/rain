"""Readeck as rain's source of links, article text and highlights.

Readeck already holds everything worth reading: links saved by hand carry no label,
and posts Miniflux pushed from the followed feeds carry the label `feed`. Each bookmark
becomes a crashpad block with one URL, dated by when it was saved, so the rest of rain
(ingest window, archive top-up, mentions) works on it unchanged.
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from . import config, crashpad, db
from .fetch import MAX_CHARS, Fetched, PageMeta

PAGE = 100
FEED_LABEL = "feed"
MAX_IMAGES = 6              # per article, the first ones big enough to be content
MIN_IMAGE_SIDE = 200        # px; smaller is an icon, an avatar or a spacer
MAX_IMAGE_BYTES = 3_500_000
IMAGE_MAGIC = ((b"\xff\xd8\xff", ".jpg"), (b"\x89PNG\r\n\x1a\n", ".png"), (b"GIF8", ".gif"))


class ReadeckError(RuntimeError):
    pass


def _get(path: str, *, timeout: int = 60) -> object:
    """GET an API path. JSON is parsed; anything else comes back as text."""
    token = config.secret("READECK_TOKEN")
    if not token:
        raise ReadeckError("READECK_TOKEN is not set")
    req = urllib.request.Request(
        f"{config.READECK_URL}/api{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/html"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            is_json = "json" in resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        raise ReadeckError(f"GET {path}: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ReadeckError(f"GET {path}: {type(exc).__name__}: {exc}") from None
    return json.loads(raw) if is_json and raw else raw


def _all(path: str) -> list[dict]:
    """Every row of a paginated list."""
    out: list[dict] = []
    sep = "&" if "?" in path else "?"
    while True:
        page = _get(f"{path}{sep}limit={PAGE}&offset={len(out)}")
        if not isinstance(page, list):
            raise ReadeckError(f"GET {path}: expected a list")
        # An endpoint that ignores `offset` would repeat its first page forever.
        if page and out and page[0].get("id") == out[0].get("id"):
            return out
        if not page:
            return out
        out += page


def bookmarks() -> list[dict]:
    return _all("/bookmarks")


def highlights() -> list[dict]:
    return _all("/bookmarks/annotations")


def _when(raw: str | None) -> datetime | None:
    try:
        dt = datetime.fromisoformat((raw or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _site(item: dict) -> str:
    host = urlsplit(item.get("url") or "").netloc.lower().removeprefix("www.")
    return (item.get("site_name") or item.get("site") or host or "").strip()


def blocks(items: list[dict]) -> list[crashpad.Block]:
    """One block per bookmark, newest first, as the crashpad lists them."""
    out = []
    for item in items:
        url = crashpad.normalize_url(item.get("url") or "")
        when = _when(item.get("created"))
        if url and when:
            out.append(crashpad.Block(date=when.strftime("%Y-%m-%d"),
                                      time=when.strftime("%H:%M"), text="", urls=[url]))
    if items and not out:
        # Not one usable row: the API changed shape, which must not look like a quiet day.
        raise ReadeckError("no bookmark has both a url and a created date")
    return sorted(out, key=lambda b: b.at, reverse=True)


def is_read(item: dict) -> bool:
    """Finished in Readeck, or archived, which is how its reader files a thing as done."""
    try:
        return int(item.get("read_progress") or 0) >= 100 or bool(item.get("is_archived"))
    except (TypeError, ValueError):
        return bool(item.get("is_archived"))


def link(conn: sqlite3.Connection, url: str | None) -> str:
    """Where a letter should send the reader for `url`: their Readeck copy when there
    is one, since that is where they read and highlight; else the page itself."""
    item = lookup(conn, url) if url and config.READECK_LINK_URL else None
    return f"{config.READECK_LINK_URL}/bookmarks/{item['bookmark_id']}" if item else (url or "")


def published(conn: sqlite3.Connection, url: str | None) -> str:
    """The day the page was published, when Readeck knows it; else ""."""
    row = conn.execute("SELECT published FROM readeck_items WHERE url = ?", (url,)).fetchone()
    return (row["published"] or "") if row else ""


def read_urls(conn: sqlite3.Connection) -> set[str]:
    return {r["url"] for r in conn.execute("SELECT url FROM readeck_items WHERE is_read = 1")}


def remember(conn: sqlite3.Connection, items: list[dict]) -> None:
    """Keep what the pipeline needs to read a bookmark later: its id and its byline."""
    for item in items:
        url = crashpad.normalize_url(item.get("url") or "")
        if not url or not item.get("id"):
            continue
        authors = item.get("authors") or []
        authors = [authors] if isinstance(authors, str) else authors
        published = _when(item.get("published"))
        conn.execute(
            "INSERT INTO readeck_items(url, bookmark_id, title, authors, site, is_feed,"
            " has_article, is_read, published, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET bookmark_id = excluded.bookmark_id,"
            " title = excluded.title, authors = excluded.authors, site = excluded.site,"
            " is_feed = excluded.is_feed, has_article = excluded.has_article,"
            " is_read = excluded.is_read, published = excluded.published,"
            " updated_at = excluded.updated_at",
            (url, str(item["id"]), (item.get("title") or "")[:300],
             "; ".join(a for a in authors if isinstance(a, str))[:300], _site(item)[:120],
             int(FEED_LABEL in (item.get("labels") or [])),
             int(bool(item.get("has_article", True))), int(is_read(item)),
             published.strftime("%Y-%m-%d") if published else None, db.now()))
    mark_feed_origins(conn)


def mark_feed_origins(conn: sqlite3.Connection) -> None:
    """A feed post gets the letter's "From your feeds" section, by its origin."""
    conn.execute(
        "UPDATE sources SET origin = (SELECT site FROM readeck_items r WHERE r.url = sources.key) "
        "WHERE origin IS NULL AND kind = 'url' "
        "AND key IN (SELECT url FROM readeck_items WHERE is_feed = 1)")
    conn.commit()


def lookup(conn: sqlite3.Connection, url: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM readeck_items WHERE url = ?", (url,)).fetchone()


def meta(item: sqlite3.Row) -> PageMeta:
    return PageMeta(authors=[a for a in (item["authors"] or "").split("; ") if a],
                    title=item["title"] or "", site_name=item["site"] or "")


class _Text(HTMLParser):
    """Readeck's article HTML as plain markdown-ish text: enough structure for a model
    to read, and nothing that needs a dependency."""

    BLOCK = {"p", "div", "section", "article", "ul", "ol", "table", "tr", "figure",
             "figcaption", "pre", "hr", "br", "h1", "h2", "h3", "h4", "h5", "h6",
             "li", "blockquote"}
    SKIP = {"script", "style", "svg", "noscript", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self.skip = 0
        self.quote = 0
        self.imgs: list[dict] = []

    def _break(self) -> None:
        self.out.append("\n\n" + ("> " if self.quote else ""))

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            if tag == "blockquote":
                self.quote += 1
            self._break()
            if tag[0] == "h" and tag[1:].isdigit():
                self.out.append("#" * int(tag[1]) + " ")
            elif tag == "li":
                self.out.append("- ")
        elif tag == "img" and not self.skip:
            # Kept as a mark in the text; article() decides which ones become [image N].
            self.imgs.append(dict(attrs))
            self.out.append(f"\n\n\x00{len(self.imgs) - 1}\x00\n\n")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self.BLOCK:
            if tag == "blockquote":
                self.quote = max(0, self.quote - 1)
            self._break()

    def handle_data(self, data):
        if not self.skip:
            self.out.append(re.sub(r"\s+", " ", data))


IMG_MARK_RE = re.compile(r"\x00(\d+)\x00")


def _parse(html: str) -> tuple[str, list[dict]]:
    """The text, with a mark where each picture stood, and the pictures' attributes."""
    parser = _Text()
    parser.feed(html)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.out).splitlines()]
    text, blank = [], False
    for line in lines:
        if line in ("", "-", ">", "> -"):
            blank = True
            continue
        if blank and text:
            text.append("")
        text.append(line)
        blank = False
    return "\n".join(text), parser.imgs


def html_to_text(html: str) -> str:
    text, _ = _parse(html)
    return re.sub(r"\n{3,}", "\n\n", IMG_MARK_RE.sub("", text)).strip()


def _side(img: dict, key: str) -> int:
    try:
        return int(float(img.get(key) or 0))
    except ValueError:
        return 0


def _fetch_image(src: str, dest: Path) -> str | None:
    """Store one of Readeck's own copies of a picture; the path, or None. Only Readeck
    is ever asked: the article names the address, and rain must not be sent elsewhere."""
    if not src.startswith(f"{config.READECK_URL}/bm/"):
        return None
    try:
        with urllib.request.urlopen(src, timeout=30) as resp:
            if not resp.url.startswith(f"{config.READECK_URL}/bm/"):
                return None         # redirected away from Readeck
            data = resp.read(MAX_IMAGE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        ext = ".webp"
    else:
        ext = next((e for magic, e in IMAGE_MAGIC if data.startswith(magic)), "")
    if not ext or not 500 < len(data) <= MAX_IMAGE_BYTES:
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    path = dest.with_suffix(ext)
    path.write_bytes(data)
    return str(path)


def _cite_images(text: str, imgs: list[dict], media_dir: Path | None) -> tuple[str, list[str]]:
    """Turn the first few real pictures into "[image N]" and store their files."""
    paths: list[str] = []

    def cite(m: re.Match) -> str:
        img = imgs[int(m.group(1))]
        w, h = _side(img, "width"), _side(img, "height")
        alt = " ".join((img.get("alt") or "").split())[:200]
        if media_dir is None or (w and w < MIN_IMAGE_SIDE) or (h and h < MIN_IMAGE_SIDE):
            return ""
        got = (_fetch_image(img.get("src") or "", media_dir / str(len(paths) + 1))
               if len(paths) < MAX_IMAGES else None)
        if not got:
            return f"[image not included{': ' + alt if alt else ''}]"
        paths.append(got)
        return f"[image {len(paths)}]" + (f" ({alt})" if alt else "")

    text = IMG_MARK_RE.sub(cite, text).replace("\x00", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip(), paths


def article(item: sqlite3.Row, *, min_chars: int = 1500,
            media_dir: Path | None = None) -> Fetched:
    """The bookmark's text as Readeck extracted it, or why it is not usable. With
    `media_dir`, its first few pictures are stored there and cited as [image N]."""
    if not item["has_article"]:
        return Fetched(ok=False, title=item["title"] or "", error="Readeck has no article text")
    try:
        html = _get(f"/bookmarks/{item['bookmark_id']}/article")
    except ReadeckError as exc:
        return Fetched(ok=False, title=item["title"] or "", error=str(exc))
    marked, imgs = _parse(html if isinstance(html, str) else "")
    plain = IMG_MARK_RE.sub("", marked)
    if len(plain) < min_chars:
        return Fetched(ok=False, title=item["title"] or "", chars=len(plain),
                       error=f"only {len(plain)} chars of readable text in Readeck (needs {min_chars})")
    # Pictures past the cut are not fetched: the mark is cut away with the text.
    truncated = len(marked) > MAX_CHARS
    text, images = _cite_images(marked[:MAX_CHARS], imgs, media_dir)
    return Fetched(ok=True, markdown=text, title=item["title"] or "", chars=len(text),
                   truncated=truncated, author=", ".join(meta(item).authors[:2]), images=images)


def freshness(items: list[dict] | None = None) -> dict:
    """Whether Readeck answers, and its newest bookmark. If Miniflux stops pushing or
    Readeck goes away, this is the sign: the newest item stops moving."""
    try:
        items = bookmarks() if items is None else items
    except ReadeckError as exc:
        return {"exists": False, "error": str(exc)}
    newest = max((b.at for b in blocks(items)), default=None)
    return {"exists": True, "newest_block": newest, "items": len(items)}
