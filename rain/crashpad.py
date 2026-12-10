"""Dated blocks, their URLs and their #rain and #vcard tags.

Upstream rain parses one Obsidian note here. In this fork the blocks come from
Readeck (`readeck.blocks`) and the daily log (`dailylog.load`); the block type, URL
handling and tag helpers are shared by both."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import urlsplit, urlunsplit


# A block starts at a line like "2026-08-11 @ 14:29" and runs to the next such line.
HEADER_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) @ (\d{1,2}:\d{2})[ \t]*$", re.MULTILINE)

# #rain, but not #rainbow or #rain/sub
RAIN_TAG_RE = re.compile(r"#rain(?![\w/-])", re.IGNORECASE)

# #vcard: a short note of the reader's values, shown atop a daily letter.
VCARD_TAG_RE = re.compile(r"#vcard(?![\w/-])", re.IGNORECASE)

MD_LINK_RE = re.compile(r"\[([^\]]*)\]\((https?://[^\s()]+(?:\([^\s()]*\))?[^\s()]*)\)")
BARE_URL_RE = re.compile(r"(?<![\(\]<])\bhttps?://[^\s<>\"'\)\]}]+")

TRAILING_JUNK = ".,;:!?…\"'`*_>)]}"

# Hosts that never produce a readable article; recorded but not fetched.
SKIP_HOSTS = {
    "localhost", "127.0.0.1", "0.0.0.0",
}


@dataclass
class Block:
    date: str           # YYYY-MM-DD
    time: str           # HH:MM
    text: str           # body, without the header line
    urls: list[str] = field(default_factory=list)
    is_rain: bool = False
    uid: str = ""       # set when the time alone does not identify the block

    @property
    def key(self) -> str:
        """What a #rain block is stored under."""
        return f"block:{self.date}:{self.uid}" if self.uid else f"block:{self.at}"

    @property
    def at(self) -> str:
        return f"{self.date} {self.time.zfill(5)}"

    @property
    def dt(self) -> datetime:
        return datetime.strptime(self.at, "%Y-%m-%d %H:%M")

    @property
    def text_hash(self) -> str:
        return hashlib.sha256(self.text.strip().encode("utf-8")).hexdigest()[:16]


def normalize_url(url: str) -> str | None:
    """Trim trailing punctuation and normalize scheme/host. None if unusable."""
    url = url.strip().rstrip(TRAILING_JUNK)
    # Balance parentheses picked up from prose like "(see https://x.com/a)".
    while url.endswith(")") and url.count(")") > url.count("("):
        url = url[:-1]
    if not url or len(url) < 12:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    host = parts.netloc.lower()
    if host.split(":")[0] in SKIP_HOSTS:
        return None
    # Drop the fragment; keep the query (it can select the actual content).
    return urlunsplit((parts.scheme.lower(), host, parts.path or "/", parts.query, ""))


def extract_urls(text: str) -> list[str]:
    """URLs in a block, markdown links first, de-duplicated in order."""
    found: list[str] = []
    seen: set[str] = set()
    consumed_spans: list[tuple[int, int]] = []
    for m in MD_LINK_RE.finditer(text):
        consumed_spans.append(m.span())
        u = normalize_url(m.group(2))
        if u and u not in seen:
            seen.add(u)
            found.append(u)
    for m in BARE_URL_RE.finditer(text):
        if any(s <= m.start() < e for s, e in consumed_spans):
            continue
        u = normalize_url(m.group(0))
        if u and u not in seen:
            seen.add(u)
            found.append(u)
    return found


def parse(text: str) -> list[Block]:
    """Split the crashpad into blocks. Order follows the file (newest first)."""
    blocks: list[Block] = []
    matches = list(HEADER_RE.finditer(text))
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip("\n")
        date, time = m.group(1), m.group(2)
        # Guard against malformed timestamps like "2026-08-11 @ 25:00".
        try:
            datetime.strptime(f"{date} {time.zfill(5)}", "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        blocks.append(
            Block(
                date=date,
                time=time,
                text=body,
                urls=extract_urls(body),
                is_rain=bool(RAIN_TAG_RE.search(body)),
            )
        )
    return blocks


def vcards(blocks: list[Block]) -> list[Block]:
    return [b for b in blocks if VCARD_TAG_RE.search(b.text)]


def vcard_text(block: Block) -> str:
    """The whole block as written, without the #vcard tag."""
    return VCARD_TAG_RE.sub("", block.text).strip()


def rain_block_prompt_text(block: Block) -> str:
    """The block body with the #rain tag stripped, for use as a prompt."""
    return RAIN_TAG_RE.sub("", block.text).strip()
