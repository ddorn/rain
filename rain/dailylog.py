"""#rain requests and #vcard notes from the daily log.

The log is one markdown file of day entries under `## YYYY-MM-DD Weekday` headings,
newest first, with no timestamps inside a day. Only tagged blocks are read: a tagged
bullet with the bullets nested under it, or the paragraph around a tagged line. Links
in the log are not ingested; they go through Readeck.
"""
from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from . import config, crashpad

# "## 2026-12-10 Thursday", and the variants the file has: no "## ", a comma.
DAY_RE = re.compile(r"^(?:#{1,3} )?(\d{4}-\d{2}-\d{2})(?:,?\s+\w+)?\s*$")
# A tag stands alone as a word: not "#rainbow", not the fragment of a URL.
TAG_RE = re.compile(r"(?<!\S)#(?:rain|vcard)(?![\w/-])", re.IGNORECASE)
BULLET_RE = re.compile(r"^(\s*)[-*+] ")
HEADING_RE = re.compile(r"^\s*#{1,6}\s")
FENCE_RE = re.compile(r"^\s*(```|~~~)")


def _is_date(raw: str) -> bool:
    try:
        date.fromisoformat(raw)
    except ValueError:
        return False
    return True


def _indent(line: str) -> int:
    return len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip())


def _block(lines: list[str], i: int) -> tuple[int, int]:
    """The [start, end) span of the tagged block around line i of one day."""
    if BULLET_RE.match(lines[i]):
        own, end = _indent(lines[i]), i + 1
        while end < len(lines) and lines[end].strip() and _indent(lines[end]) > own:
            end += 1
        return i, end
    start = i
    while start > 0 and lines[start - 1].strip() and not BULLET_RE.match(lines[start - 1]) \
            and not HEADING_RE.match(lines[start - 1]):
        start -= 1
    end = i + 1
    while end < len(lines) and lines[end].strip() and not BULLET_RE.match(lines[end]) \
            and not HEADING_RE.match(lines[end]):
        end += 1
    return start, end


def parse(text: str) -> list[crashpad.Block]:
    """Tagged blocks, in file order. A day can appear more than once in the file."""
    days: list[tuple[str, list[str]]] = []
    fenced = False
    for line in text.splitlines():
        if FENCE_RE.match(line):
            fenced = not fenced
        m = None if fenced else DAY_RE.match(line)
        if m and _is_date(m.group(1)):
            days.append((m.group(1), []))
        elif days:
            # Lines inside a code fence are kept for context but can never carry a tag.
            days[-1][1].append("" if fenced or FENCE_RE.match(line) else line)

    blocks: list[crashpad.Block] = []
    for day, lines in days:
        done = -1
        for i, line in enumerate(lines):
            if i < done or not TAG_RE.search(line):
                continue
            start, done = _block(lines, i)
            body = "\n".join(lines[start:done]).strip()
            block = crashpad.Block(date=day, time="00:00", text=body,
                                   is_rain=bool(crashpad.RAIN_TAG_RE.search(body)))
            # The log has no time of day, so two requests on one day would share a
            # key. The wording tells them apart.
            block.uid = block.text_hash
            blocks.append(block)
    return blocks


def load(path: Path | None = None) -> list[crashpad.Block]:
    """Blocks from the configured daily log; none when no log is configured."""
    p = path or config.DAILY_LOG
    if p is None:
        return []
    return parse(Path(p).read_text(encoding="utf-8"))
