"""A tiny, safe markdown subset renderer.

Droplet bodies are model output, so everything is HTML-escaped first and only a
known set of inline markers is turned back into tags. No raw HTML passes through.
"""
from __future__ import annotations

import html
import re

_CODE = re.compile(r"`([^`\n]+)`")
_BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
_ITALIC = re.compile(r"(?<![\*\w])\*([^*\n]+)\*(?!\*)")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")
_BARE = re.compile(r"(?<![\"'=>])\b(https?://[^\s<>\"']+)")
_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")


def _inline(text: str) -> str:
    text = _CODE.sub(r"<code>\1</code>", text)
    text = _BOLD.sub(r"<strong>\1</strong>", text)
    text = _ITALIC.sub(r"<em>\1</em>", text)
    text = _LINK.sub(r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>', text)
    text = _BARE.sub(r'<a href="\1" target="_blank" rel="noopener noreferrer">\1</a>', text)
    return text


def render(markdown: str, *, breaks: bool = False) -> str:
    """`breaks` keeps single newlines inside a paragraph, as Obsidian shows them."""
    if not markdown:
        return ""
    lines = html.escape(markdown, quote=False).replace("&#x27;", "'").split("\n")

    out: list[str] = []
    para: list[str] = []
    list_tag: str | None = None
    in_quote = False

    def flush_para() -> None:
        nonlocal para
        if para:
            text = "<br>".join(_inline(l) for l in para) if breaks else _inline(" ".join(para))
            out.append("<p>" + text + "</p>")
            para = []

    def close_list() -> None:
        nonlocal list_tag
        if list_tag:
            out.append(f"</{list_tag}>")
            list_tag = None

    def close_quote() -> None:
        nonlocal in_quote
        if in_quote:
            out.append("</blockquote>")
            in_quote = False

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()

        if not stripped:
            flush_para()
            close_list()
            close_quote()
            continue

        if stripped.startswith("&gt;"):
            flush_para()
            close_list()
            if not in_quote:
                out.append("<blockquote>")
                in_quote = True
            content = stripped[4:].strip()
            if content:
                out.append("<p>" + _inline(content) + "</p>")
            continue
        close_quote()

        heading = _HEADING.match(stripped)
        if heading:
            flush_para()
            close_list()
            level = min(len(heading.group(1)) + 2, 6)
            out.append(f"<h{level}>{_inline(heading.group(2).strip())}</h{level}>")
            continue

        bullet = _BULLET.match(line)
        numbered = _NUMBERED.match(line) if not bullet else None
        if bullet or numbered:
            flush_para()
            want = "ul" if bullet else "ol"
            if list_tag != want:
                close_list()
                out.append(f"<{want}>")
                list_tag = want
            item = (bullet or numbered).group(1).strip()
            out.append("<li>" + _inline(item) + "</li>")
            continue
        close_list()

        para.append(stripped)

    flush_para()
    close_list()
    close_quote()
    return "\n".join(out)


def plain(markdown: str, limit: int = 260) -> str:
    """A short plain-text lead-in for collapsed cards."""
    text = re.sub(r"[`*_>#]", "", markdown or "")
    text = _LINK.sub(r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit * 0.6 else cut).rstrip(",;:.") + "…"
