"""Read tweets through X's public syndication endpoint, the one embeds use.

x.com itself answers scrapers with a 403, but cdn.syndication.twimg.com returns a tweet
as JSON with no key: its text, author, photos, the tweet it replies to and the tweet it
quotes. A thread is walked upwards two levels, each level's quoted tweet comes along,
images are downloaded so the letter model can look at them, and articles the tweets
link to are fetched as text.
"""
from __future__ import annotations

import json
import random
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import fetch

TWEET_HOSTS = {"x.com", "twitter.com", "mobile.twitter.com", "mobile.x.com",
               "fxtwitter.com", "vxtwitter.com", "fixupx.com"}
STATUS_RE = re.compile(r"^/(?:[^/]+|i/web)/status(?:es)?/(\d+)")
FXTWITTER = "https://api.fxtwitter.com/status/{id}"
SYNDICATION = "https://cdn.syndication.twimg.com/tweet-result?id={id}&lang=en&token={token}"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

PARENT_DEPTH = 2
MAX_IMAGES = 12
MAX_ARTICLES = 2
ARTICLE_CHARS = 30_000


def tweet_id(url: str | None) -> str | None:
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return None
    if parts.netloc.lower().removeprefix("www.") not in TWEET_HOSTS:
        return None
    m = STATUS_RE.match(parts.path)
    return m.group(1) if m else None


def _get(url: str, timeout: int = 25) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def fetch_tweet(tid: str) -> dict | None:
    """The raw syndication JSON, or None if the tweet is gone or the endpoint refuses."""
    # The token is not checked, but a fresh one helps when the endpoint sulks.
    for _ in range(2):
        try:
            data = json.loads(_get(SYNDICATION.format(id=tid, token=random.randint(1, 10**9))))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
            continue
        if isinstance(data, dict) and data.get("text") is not None:
            return data
    return None


@dataclass
class Tweet:
    id: str
    author: str
    handle: str
    date: str
    text: str
    image_urls: list[str] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    quoted: "Tweet | None" = None
    article: tuple[str, str] | None = None


def _fx(tid: str) -> dict:
    try:
        return (json.loads(_get(FXTWITTER.format(id=tid))) or {}).get("tweet") or {}
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        return {}


def full_text(tid: str) -> str | None:
    """Syndication cuts long posts at 280 characters and only hands back an id for the
    rest; the public fxtwitter API has the whole text."""
    return _fx(tid).get("text") or None


BLOCK_PREFIX = {"header-one": "## ", "header-two": "### ", "header-three": "#### ",
                "unordered-list-item": "- ", "ordered-list-item": "1. ",
                "blockquote": "> "}


def article(tid: str) -> tuple[str, str] | None:
    """An X article (long-form post) as (title, markdown).

    Its x.com/i/article page always answers 403; fxtwitter returns the body as Draft.js
    blocks, which map onto markdown line by line.
    """
    a = _fx(tid).get("article")
    if not isinstance(a, dict):
        return None
    lines = []
    for b in (a.get("content") or {}).get("blocks") or []:
        text = (b.get("text") or "").strip()
        if not text or b.get("type") == "atomic":   # atomic blocks are embedded media
            continue
        lines.append(BLOCK_PREFIX.get(b.get("type"), "") + text)
    body = "\n\n".join(lines) or (a.get("preview_text") or "")
    return (a.get("title") or "X article"), body


def _parse(d: dict) -> Tweet:
    user = d.get("user") or {}
    text = d.get("text") or ""
    images: list[str] = []
    for m in d.get("mediaDetails") or []:
        u = m.get("media_url_https")   # for a video this is its poster frame
        if u and u not in images:
            images.append(u)
    for p in d.get("photos") or []:
        if p.get("url") and p["url"] not in images:
            images.append(p["url"])
    links = []
    for u in (d.get("entities") or {}).get("urls") or []:
        exp = u.get("expanded_url") or ""
        short = u.get("url") or ""
        if short and exp:
            text = text.replace(short, exp)
        # An X article is read through fxtwitter below, not fetched as a page.
        if exp.startswith("http") and not tweet_id(exp) and "/i/article/" not in exp:
            links.append(exp)
    # Drop the trailing t.co link that points at the tweet's own media.
    text = re.sub(r"\s*https://t\.co/\w+\s*$", "", text).strip()
    if d.get("note_tweet") and d.get("id_str"):
        text = full_text(d["id_str"]) or text
    q = d.get("quoted_tweet")
    art = article(d["id_str"]) if d.get("article") and d.get("id_str") else None
    return Tweet(
        id=d.get("id_str") or "", author=user.get("name") or "",
        handle=user.get("screen_name") or "", date=(d.get("created_at") or "")[:10],
        text=text, image_urls=images, links=links,
        quoted=_parse(q) if isinstance(q, dict) and q.get("text") is not None else None,
        article=art,
    )


@dataclass
class Thread:
    tweets: list[Tweet]          # oldest first; the saved tweet is last
    markdown: str
    images: list[str]            # local paths, in the order they are cited
    title: str
    author: str


def _download(url: str, dest: Path) -> bool:
    try:
        big = url + ("&" if "?" in url else "?") + "name=medium" if "pbs.twimg.com" in url else url
        data = _get(big, timeout=30)
    except (urllib.error.URLError, TimeoutError, OSError):
        return False
    if len(data) < 500:
        return False
    dest.write_bytes(data)
    return True


def fetch_thread(url: str, media_dir: Path) -> Thread | None:
    tid = tweet_id(url)
    if not tid:
        return None
    raw = fetch_tweet(tid)
    if raw is None:
        return None
    chain = [raw]
    # `parent` is inlined one level deep; anything above it needs its own request.
    current = raw
    while len(chain) <= PARENT_DEPTH:
        parent = current.get("parent")
        if not isinstance(parent, dict) or parent.get("text") is None:
            pid = current.get("in_reply_to_status_id_str")
            parent = fetch_tweet(pid) if pid else None
        if not parent:
            break
        chain.append(parent)
        current = parent
    tweets = [_parse(d) for d in reversed(chain)]

    media_dir.mkdir(parents=True, exist_ok=True)
    images: list[str] = []
    links: list[str] = []

    def cite(t: Tweet) -> list[str]:
        refs = []
        for u in t.image_urls:
            if len(images) >= MAX_IMAGES:
                break
            ext = ".png" if ".png" in u else ".jpg"
            dest = media_dir / f"{len(images) + 1}{ext}"
            if _download(u, dest):
                images.append(str(dest))
                refs.append(f"[image {len(images)}]")
        for l in t.links:
            if l not in links:
                links.append(l)
        return refs

    def render(t: Tweet, label: str) -> str:
        head = f"**{label}** — {t.author} (@{t.handle}), {t.date}"
        refs = cite(t)
        out = f"{head}\n{t.text}" + (f"\nAttached: {' '.join(refs)}" if refs else "")
        if t.article:
            out += f"\n\nX article by @{t.handle}: {t.article[0]}\n\n{t.article[1][:ARTICLE_CHARS]}"
        if t.quoted:
            q = t.quoted
            qrefs = cite(q)
            out += (f"\n> Quoting {q.author} (@{q.handle}), {q.date}:\n> "
                    + q.text.replace("\n", "\n> ")
                    + (f"\n> Attached: {' '.join(qrefs)}" if qrefs else ""))
        return out

    labels = {0: "Saved tweet", 1: "Replying to", 2: "Which replies to"}
    n = len(tweets)
    parts = [render(t, labels.get(n - 1 - i, "Earlier")) for i, t in enumerate(tweets)]
    md = "Thread, oldest first:\n\n" + "\n\n".join(parts)

    for l in links[:MAX_ARTICLES]:
        got = fetch.fetch(l, min_chars=500)
        if got.ok:
            body = got.markdown[:ARTICLE_CHARS]
            md += f"\n\n---\nLinked article: {got.title or l}\nURL: {l}\n\n{body}"
        else:
            md += f"\n\n---\nLinked article {l} could not be read ({got.error})."

    saved = tweets[-1]
    flat = re.sub(r"\s+", " ", saved.text)
    title = f"@{saved.handle}: {flat[:90]}"
    return Thread(tweets=tweets, markdown=md, images=images, title=title,
                  author=f"{saved.author} (@{saved.handle})")
