"""Send letters through a Telegram bot. The bot only sends, to one fixed chat.

Telegram renders a small HTML subset and caps a message at 4096 characters, so a
letter's markdown is converted block by block and sent as several messages, split
only between blocks so that no tag is ever cut in half.
"""
from __future__ import annotations

import html
import json
import re
import socket
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from . import config

API = "https://api.telegram.org/bot{token}/sendMessage"
PHOTO_API = "https://api.telegram.org/bot{token}/sendPhoto"
RETRY_WAITS = (10, 30)          # seconds, after a network error before anything was sent
PHOTO_MAX_BYTES = 10_000_000    # Telegram's limit for a photo
# A picture in a letter is a line of its own: ![caption](path to a file rain stored).
PHOTO_RE = re.compile(r"^!\[([^\]]*)\]\(([^)\s]+)\)$")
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


def _post(token: str, payload: dict, timeout: int, retry: bool = True,
          photo: tuple[str, bytes] | None = None, tries: int = 0) -> tuple[bool, str]:
    if photo:
        # A file upload is a multipart form; the other fields ride along as text parts.
        boundary = uuid.uuid4().hex
        parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                 .encode("utf-8") for k, v in payload.items()]
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="photo"; '
                     f'filename="{photo[0]}"\r\nContent-Type: application/octet-stream'
                     f'\r\n\r\n'.encode("utf-8") + photo[1] + b"\r\n")
        req = urllib.request.Request(
            PHOTO_API.format(token=token), data=b"".join(parts) + f"--{boundary}--\r\n".encode(),
            method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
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
            return _post(token, payload, timeout, retry=False, photo=photo)
        return False, f"HTTP {exc.code}: {detail[:300]}"
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        # A failed lookup or a refused connection means nothing was sent, so trying
        # again cannot send a message twice. A timeout might have gone through: no retry.
        if isinstance(reason, (socket.gaierror, ConnectionRefusedError)) and tries < len(RETRY_WAITS):
            time.sleep(RETRY_WAITS[tries])
            return _post(token, payload, timeout, retry=retry, photo=photo, tries=tries + 1)
        # The request URL holds the bot token; the reason (an OS error) never does.
        return False, f"{type(exc).__name__}: {type(reason).__name__}: {reason}"[:200]


def stored_photo(path: str) -> Path | None:
    """The file to send for a picture line, or None. Only a file rain itself stored is
    ever sent: the path comes out of a model-written letter, and the bot must not be
    talked into posting some other file."""
    try:
        p = Path(path).resolve()
        root = config.CONTENT_DIR.resolve()
        if root in p.parents and p.is_file() and 0 < p.stat().st_size <= PHOTO_MAX_BYTES:
            return p
    except OSError:
        pass
    return None


def segments(markdown: str) -> list[tuple[str, str, str]]:
    """The letter as ("text", markdown, "") and ("photo", path, caption) in order."""
    out: list[tuple[str, str, str]] = []
    text: list[str] = []
    for block in re.split(r"\n\s*\n", markdown.strip()):
        m = PHOTO_RE.match(block.strip())
        if not m:
            text.append(block)
            continue
        if text:
            out.append(("text", "\n\n".join(text), ""))
            text = []
        out.append(("photo", m.group(2), m.group(1)))
    if text:
        out.append(("text", "\n\n".join(text), ""))
    return out


def send(markdown: str, *, timeout: int = 30) -> tuple[bool, str]:
    """Send markdown as one or more messages, its pictures in place between them.
    Returns (ok, last message id or error). A picture that cannot be sent becomes a
    line saying so: the words matter more."""
    token, chat = config.secret("TELEGRAM_BOT_TOKEN"), config.secret("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return False, "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set"
    last = "nothing to send"
    for kind, body, caption in segments(markdown):
        if kind == "photo":
            path = stored_photo(body)
            sent = False
            if path:
                fields = {"chat_id": chat, **({"caption": caption[:1000]} if caption else {})}
                sent, why = _post(token, fields, timeout * 2, photo=(path.name, path.read_bytes()))
                last = why if sent else last
            if not sent:
                ok, last = _send_text(token, chat, "*(a picture could not be sent)*", timeout)
                if not ok:
                    return False, last
            continue
        ok, last = _send_text(token, chat, body, timeout)
        if not ok:
            return False, last
    return True, last


def _send_text(token: str, chat: str, markdown: str, timeout: int) -> tuple[bool, str]:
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
