"""Fetch the markdown rendering of a URL through r.jina.ai, plus its byline metadata."""
from __future__ import annotations

import html as html_mod
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

JINA = "https://r.jina.ai/"
UA = "rain/0.1 (personal feed builder)"

# 1M tokens, using the conventional ~4 chars/token estimate.
MAX_CHARS = 4_000_000


@dataclass
class Fetched:
    ok: bool
    markdown: str = ""
    title: str = ""
    chars: int = 0
    truncated: bool = False
    error: str | None = None
    author: str = ""
    paper_url: str = ""         # the PDF whose full text was appended to the page
    paper_missing: str = ""     # a paper sits behind this page but could not be read: why
    paper_title: str = ""       # the landing page's own title for that paper


def _parse_header(markdown: str) -> tuple[str, str]:
    """r.jina.ai prefixes 'Title:', 'URL Source:', etc. before 'Markdown Content:'."""
    title = ""
    body = markdown
    marker = "Markdown Content:"
    idx = markdown.find(marker)
    if idx != -1:
        head = markdown[:idx]
        body = markdown[idx + len(marker):].lstrip("\n")
        for line in head.splitlines():
            if line.startswith("Title:"):
                title = line[len("Title:"):].strip()
                break
    return title, body


BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

META_TAG_RE = re.compile(r"<meta\s+([^>]+?)/?>", re.IGNORECASE | re.DOTALL)
ATTR_RE = re.compile(r"""(\w[\w:.-]*)\s*=\s*["']([^"']*)["']""")
JSONLD_AUTHOR_OBJ_RE = re.compile(
    r'"author"\s*:\s*\{[^{}]*?"name"\s*:\s*"([^"]{2,80})"', re.IGNORECASE)
JSONLD_AUTHOR_STR_RE = re.compile(r'"author"\s*:\s*"([^"]{2,80})"', re.IGNORECASE)

# Metadata keys that carry a byline, most specific first.
AUTHOR_KEYS = ("citation_author", "author", "article:author", "dc.creator",
               "dcterms.creator", "parsely-author", "sailthru.author")
TITLE_KEYS = ("citation_title", "og:title", "twitter:title")


@dataclass
class PageMeta:
    authors: list[str] = field(default_factory=list)
    title: str = ""
    site_name: str = ""

    @property
    def empty(self) -> bool:
        return not (self.authors or self.title or self.site_name)

    def as_hint(self) -> str:
        """A compact block to drop into the prompt. Empty string when nothing was found."""
        lines = []
        if self.authors:
            lines.append("authors: " + "; ".join(self.authors))
        if self.title:
            lines.append("title: " + self.title)
        if self.site_name:
            lines.append("site: " + self.site_name)
        return "\n".join(lines)


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", html_mod.unescape(value or "")).strip()


def fetch_page_meta(url: str, *, timeout: int = 25) -> PageMeta:
    """Read byline metadata straight from the page's HTML.

    r.jina.ai returns readable prose but drops the byline, so the author has to come
    from the original markup. Failures are silent: this is a hint, not a requirement.
    """
    # arXiv PDFs carry no metadata; the abstract page for the same ID does.
    probe = re.sub(r"/pdf/([^/?#]+?)(v\d+)?(\.pdf)?$", r"/abs/\1\2", url) \
        if "arxiv.org/pdf/" in url else url
    raw = _fetch_html(probe, timeout=timeout)
    return parse_page_meta(raw) if raw else PageMeta()


def _fetch_html(url: str, *, timeout: int = 25, limit: int = 600_000) -> str:
    """The page's raw HTML straight from the site, or "" on any failure or non-HTML."""
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": BROWSER_UA, "Accept": "text/html,*/*"}
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "html" not in ctype:
                return ""
            # Capped so a huge page stays cheap; the head and body links are near the top.
            return resp.read(limit).decode("utf-8", errors="replace")
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError,
            ValueError):
        return ""


def parse_page_meta(raw: str) -> PageMeta:
    """Pull byline metadata out of raw HTML."""
    meta = PageMeta()
    found: dict[str, list[str]] = {}
    for tag in META_TAG_RE.finditer(raw):
        attrs = {k.lower(): v for k, v in ATTR_RE.findall(tag.group(1))}
        key = (attrs.get("name") or attrs.get("property") or "").lower()
        content = _clean(attrs.get("content", ""))
        if key and content:
            found.setdefault(key, []).append(content)

    for key in AUTHOR_KEYS:
        if found.get(key):
            meta.authors = found[key]
            break
    if not meta.authors:
        names = JSONLD_AUTHOR_OBJ_RE.findall(raw) or JSONLD_AUTHOR_STR_RE.findall(raw)
        meta.authors = [_clean(n) for n in names]

    # Drop URLs, empties and duplicates while keeping document order.
    seen: set[str] = set()
    cleaned: list[str] = []
    for a in meta.authors:
        if not a or a.startswith("http") or a.lower() in seen or len(a) > 90:
            continue
        seen.add(a.lower())
        cleaned.append(a)
    meta.authors = cleaned[:12]

    for key in TITLE_KEYS:
        if found.get(key):
            meta.title = found[key][0]
            break
    if found.get("og:site_name"):
        meta.site_name = found["og:site_name"][0]
    return meta


FORUM_HOSTS = {"www.lesswrong.com", "lesswrong.com", "www.alignmentforum.org",
               "alignmentforum.org", "forum.effectivealtruism.org"}
FORUM_POST_RE = re.compile(r"/(?:posts|p)/([A-Za-z0-9]{17})(?:/|$)")
FORUM_QUERY = """{ post(input: {selector: {_id: "%s"}}) { result {
  title user { displayName } coauthors { displayName } contents { markdown } } } }"""


def fetch_forum(url: str, *, timeout: int = 60) -> Fetched | None:
    """LessWrong and its sister forums, through their public GraphQL API.

    The scraper intermittently gets a 403 from them; the API hands back the post's own
    markdown and its authors, with nothing to strip. None when the URL is not a forum
    post, so the caller falls back to the scraper.
    """
    from urllib.parse import urlsplit
    import json

    parts = urlsplit(url)
    host = parts.netloc.lower()
    m = FORUM_POST_RE.search(parts.path)
    if host not in FORUM_HOSTS or not m:
        return None
    body = json.dumps({"query": FORUM_QUERY % m.group(1)}).encode("utf-8")
    req = urllib.request.Request(f"https://{host}/graphql", data=body, method="POST",
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            post = json.loads(resp.read().decode("utf-8"))["data"]["post"]["result"]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, TypeError) as exc:
        return Fetched(ok=False, error=f"forum API: {type(exc).__name__}: {exc}")
    if not post or not (post.get("contents") or {}).get("markdown"):
        return Fetched(ok=False, error="forum API: post has no content")
    names = [(post.get("user") or {}).get("displayName")] + [
        c.get("displayName") for c in post.get("coauthors") or []]
    names = [n for n in names if n]
    author = (names[0] if len(names) == 1 else " and ".join(names) if len(names) == 2
              else f"{names[0]} et al." if names else "")
    md = post["contents"]["markdown"][:MAX_CHARS]
    return Fetched(ok=True, markdown=md, title=post.get("title") or "", chars=len(md),
                   author=author)


PDF_PATH_RE = re.compile(r"\.pdf$", re.IGNORECASE)
HREF_RE = re.compile(r"""<a\s[^>]*?href\s*=\s*["']([^"'#]+)["']""", re.IGNORECASE)
TITLE_WORD_RE = re.compile(r"[a-z0-9]{4,}")
# Bot walls title their challenge page; that is never the paper's title.
WALL_TITLE_RE = re.compile(r"verifying your browser|just a moment|attention required|"
                           r"access denied|are you a robot|captcha|forbidden", re.IGNORECASE)


def is_pdf_url(url: str) -> bool:
    from urllib.parse import urlsplit
    parts = urlsplit(url)
    return bool(PDF_PATH_RE.search(parts.path)) or "arxiv.org/pdf/" in url \
        or (parts.netloc.endswith("openreview.net") and parts.path == "/pdf")


def paper_pdf_url(url: str) -> str | None:
    """The PDF behind an abstract page on a host whose URL scheme rain knows.

    These are trusted: the PDF is the paper by construction, so no title check is needed.
    """
    from urllib.parse import parse_qs, urlsplit

    parts = urlsplit(url)
    host, path, qs = parts.netloc.lower(), parts.path, parse_qs(parts.query)
    m = re.match(r"/(?:abs|html)/([^?#]+?)/?$", path)
    if host.endswith(("arxiv.org", "alphaxiv.org")) and m:
        return f"https://arxiv.org/pdf/{m.group(1)}"
    if host.endswith("openreview.net") and path.startswith("/forum") and qs.get("id"):
        return f"https://openreview.net/pdf?id={qs['id'][0]}"
    if host.endswith(("biorxiv.org", "medrxiv.org")) and "/content/" in path:
        base = re.sub(r"(\.full|\.abstract)?/?$", "", path)
        return f"https://{host}{base}.full.pdf"
    if host == "aclanthology.org" and re.match(r"/[\w.-]+/?$", path):
        return f"https://aclanthology.org/{path.strip('/')}.pdf"
    if host.endswith("neurips.cc") and "-Abstract" in path and "/hash/" in path:
        return f"https://{host}" + path.replace("/hash/", "/file/") \
            .replace("-Abstract", "-Paper").replace(".html", ".pdf")
    aid = qs.get("abstract_id") or qs.get("abstractid")
    if host.endswith("ssrn.com") and aid:
        return f"https://papers.ssrn.com/sol3/Delivery.cfm?abstractid={aid[0]}"
    return None


def find_pdf_links(raw: str, page_url: str) -> list[str]:
    """Candidate full-paper PDFs on a landing page, most trustworthy first.

    `citation_pdf_url` is the publisher saying "this is the paper", from any host. A bare
    link to a PDF counts only on the page's own host: a blog post linking someone else's
    PDF is citing it, not hosting itself.
    """
    from urllib.parse import urljoin, urlsplit

    out: list[str] = []
    for tag in META_TAG_RE.finditer(raw):
        attrs = {k.lower(): v for k, v in ATTR_RE.findall(tag.group(1))}
        if (attrs.get("name") or "").lower() == "citation_pdf_url" and attrs.get("content"):
            out.append(urljoin(page_url, html_mod.unescape(attrs["content"])))
    host = urlsplit(page_url).netloc.lower()
    for href in HREF_RE.findall(raw):
        link = urljoin(page_url, html_mod.unescape(href))
        parts = urlsplit(link)
        if parts.netloc.lower() == host and PDF_PATH_RE.search(parts.path):
            out.append(link)
    return list(dict.fromkeys(u for u in out if u.startswith("http")))


def same_paper(title: str, text: str) -> bool:
    """Whether `text` opens with the paper called `title` (most title words up top)."""
    words = set(TITLE_WORD_RE.findall(title.lower()))
    if not words:
        return False
    head = text[:6000].lower()
    return sum(w in head for w in words) >= 0.6 * len(words)


def combine(page: Fetched, paper: Fetched, pdf_url: str) -> Fetched:
    """The landing page's own text followed by the full paper."""
    if page.ok:
        md = f"{page.markdown}\n\n---\n\n## Full paper\n\nPDF: {pdf_url}\n\n{paper.markdown}"
    else:
        md = paper.markdown
    truncated = page.truncated or paper.truncated or len(md) > MAX_CHARS
    md = md[:MAX_CHARS]
    title = page.title if page.ok and not WALL_TITLE_RE.search(page.title) else ""
    title = title or page.paper_title or paper.title
    return Fetched(ok=True, markdown=md, title=title, chars=len(md),
                   truncated=truncated, author=page.author, paper_url=pdf_url,
                   paper_title=page.paper_title)


def fetch_paper(pdf_url: str, title: str, *, trusted: bool = False,
                min_chars: int = 1500) -> Fetched | None:
    """The paper's full text if `pdf_url` serves it, else None."""
    paper = fetch(pdf_url, min_chars=min_chars)
    if paper.ok and (trusted or same_paper(title, paper.markdown)):
        return paper
    return None


def attach_paper(url: str, page: Fetched, *, min_chars: int = 1500) -> Fetched:
    """Append the full paper when `url` is only an abstract or landing page for one.

    When a paper is clearly there but every copy refuses us (a bot wall), the page comes
    back with `paper_missing` set so the caller can go looking for a mirror.
    """
    rewritten = paper_pdf_url(url)
    raw = _fetch_html(url)
    title = parse_page_meta(raw).title if raw else ""
    title = title or page.title
    if WALL_TITLE_RE.search(title):
        title = ""
    page.paper_title = title
    if rewritten:
        candidates = [rewritten]
    else:
        candidates = find_pdf_links(raw, url)[:3] if raw else []
    refused = []
    for pdf_url in candidates:
        paper = fetch(pdf_url, min_chars=min_chars)
        if not paper.ok:
            refused.append(f"{pdf_url}: {paper.error}")
        elif pdf_url == rewritten or same_paper(title, paper.markdown):
            return combine(page, paper, pdf_url)
    # A PDF that loads but is some other document means there is no paper here; only a
    # refusal means there probably is one, behind a wall.
    if refused:
        page.paper_missing = refused[0]
    return page


def fetch_any(url: str, *, min_chars: int = 1500) -> Fetched:
    """The best available reader for a URL: a site's own API when rain knows one, and
    the full paper as well when the URL is only the abstract page for it."""
    got = fetch_forum(url)
    if got is not None and got.ok:
        return got
    page = fetch(url, min_chars=min_chars)
    if is_pdf_url(url):
        return page
    return attach_paper(url, page, min_chars=min_chars)


def fetch(url: str, *, timeout: int = 90, retries: int = 2, min_chars: int = 1500) -> Fetched:
    """Return the readable markdown for a URL, or a reason it is unusable."""
    last_error = "unknown error"
    browser = False
    for attempt in range(retries + 1):
        headers = {
            "User-Agent": UA,
            "Accept": "text/plain",
            # Ask jina to keep images out of the text stream.
            "X-Retain-Images": "none",
        }
        if browser:
            # A JS-rendered page comes back nearly empty from the default engine; the
            # browser engine waits for it to render.
            headers.update({"X-Engine": "browser", "X-Timeout": "40"})
        req = urllib.request.Request(JINA + url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read().decode("utf-8", errors="replace")
            title, body = _parse_header(payload)
            body = body.strip()
            truncated = False
            if len(body) > MAX_CHARS:
                body = body[:MAX_CHARS]
                truncated = True
            if len(body) < min_chars and not browser and attempt < retries:
                last_error = f"only {len(body)} chars of readable text (needs {min_chars})"
                browser = True
                continue
            if len(body) < min_chars:
                return Fetched(
                    ok=False,
                    title=title,
                    chars=len(body),
                    error=f"only {len(body)} chars of readable text (needs {min_chars})",
                )
            return Fetched(
                ok=True, markdown=body, title=title, chars=len(body), truncated=truncated
            )
        except urllib.error.HTTPError as exc:
            last_error = f"HTTP {exc.code}"
            # Retry transient upstream problems only. A 403 is often the site
            # briefly refusing jina rather than a real block, so it gets one more go.
            if exc.code not in (403, 408, 429, 500, 502, 503, 504) \
                    or (exc.code == 403 and attempt >= 1):
                break
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt < retries:
            time.sleep(5 * (attempt + 1))
    return Fetched(ok=False, error=last_error)
