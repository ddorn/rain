"""Send letters through a Telegram bot. The bot only sends, to one fixed chat.

Telegram renders a small HTML subset and caps a message at 4096 characters, so a
letter's markdown is converted block by block and sent as several messages, split
only between blocks so that no tag is ever cut in half.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.request

from . import config

API = "https://api.telegram.org/bot{token}/sendMessage"
LIMIT = 4000        # under Telegram's 4096, counting the tags

LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^\s()]+(?:\([^\s()]*\))?[^\s()]*)\)")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
ITALIC_RE = re.compile(r"(?<![\w*])\*([^*\n]+?)\*(?![\w*])")
CODE_RE = re.compile(r"`([^`\n]+)`")


def _inline(text: str) -> str:
    """Escape first, then turn the few markdown marks Telegram can show into tags."""
    out = html.escape(text, quote=False)
    # Links are set aside while emphasis is marked, so a * in a URL stays a *.
    links: list[str] = []

    def keep(m: re.Match) -> str:
        links.append(f'<a href="{m.group(2).replace(chr(34), "%22")}">')
        return f"\x00{len(links) - 1}\x00{m.group(1)}</a>"

    out = LINK_RE.sub(keep, out)
    out = CODE_RE.sub(r"<code>\1</code>", out)
    out = BOLD_RE.sub(r"<b>\1</b>", out)
    out = ITALIC_RE.sub(r"<i>\1</i>", out)
    return re.sub(r"\x00(\d+)\x00", lambda m: links[int(m.group(1))], out)


def _block(block: str) -> str:
    lines = block.splitlines()
    if all(l.lstrip().startswith(">") for l in lines):
        inner = "\n".join(_inline(l.lstrip()[1:].lstrip()) for l in lines)
        return f"<blockquote>{inner}</blockquote>"
    out = []
    for line in lines:
        heading = re.match(r"^#{1,6}\s+(.*)$", line)
        bullet = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if heading:
            out.append(f"<b>{_inline(heading.group(1))}</b>")
        elif bullet:
            out.append(f"{bullet.group(1)}• {_inline(bullet.group(2))}")
        else:
            out.append(_inline(line))
    return "\n".join(out)


def messages(markdown: str) -> list[str]:
    """The markdown as Telegram HTML, in as few messages as fit."""
    parts: list[str] = []
    for block in re.split(r"\n\s*\n", markdown.strip()):
        if not block.strip():
            continue
        rendered = _block(block)
        if len(rendered) <= LIMIT:
            parts.append(rendered)
            continue
        # One block longer than a message: send it as plain text, cut on line ends.
        plain = html.escape(block, quote=False)
        while plain:
            cut = plain.rfind("\n", 0, LIMIT) if len(plain) > LIMIT else len(plain)
            cut = cut if cut > 0 else LIMIT
            # Never cut through an escaped character such as "&amp;".
            amp = plain.rfind("&", max(0, cut - 6), cut)
            if amp != -1 and ";" not in plain[amp:cut]:
                cut = amp
            parts.append(plain[:cut])
            plain = plain[cut:].lstrip("\n")
    out: list[str] = []
    for part in parts:
        if out and len(out[-1]) + 2 + len(part) <= LIMIT:
            out[-1] += "\n\n" + part
        else:
            out.append(part)
    return out


def _post(token: str, payload: dict, timeout: int, retry: bool = True) -> tuple[bool, str]:
    req = urllib.request.Request(
        API.format(token=token), data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
        return bool(body.get("ok")), str((body.get("result") or {}).get("message_id") or "sent")
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8", "replace")).get("description", "")
        except (json.JSONDecodeError, AttributeError):
            detail = ""
        if exc.code == 429 and retry:
            # Telegram says how long to wait; a letter and its reports can come in a burst.
            time.sleep(min(int(exc.headers.get("Retry-After") or 5), 60))
            return _post(token, payload, timeout, retry=False)
        return False, f"HTTP {exc.code}: {detail[:300]}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # The request URL holds the bot token, so only the kind of error is reported.
        return False, type(exc).__name__


def send(markdown: str, *, timeout: int = 30) -> tuple[bool, str]:
    """Send markdown as one or more messages. Returns (ok, last message id or error)."""
    token, chat = config.secret("TELEGRAM_BOT_TOKEN"), config.secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set"
    last = "nothing to send"
    for text in messages(markdown):
        base = {"chat_id": chat, "link_preview_options": {"is_disabled": True}}
        ok, last = _post(token, {**base, "text": text, "parse_mode": "HTML"}, timeout)
        if not ok and last.startswith("HTTP 400"):
            # Telegram refused the markup: the words matter more than the formatting.
            plain = re.sub(r'<a href="([^"]*)">(.*?)</a>', r"\2 (\1)", text, flags=re.S)
            plain = html.unescape(re.sub(r"<[^>]+>", "", plain))
            ok, last = _post(token, {**base, "text": plain}, timeout)
        if not ok:
            return False, last
    return True, last
