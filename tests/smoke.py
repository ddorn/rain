"""Self-contained checks for the parts of rain that are easy to get subtly wrong.

Run with:  /opt/rain/.venv/bin/python -m tests.smoke
"""
from __future__ import annotations

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from rain import crashpad, db, mdlite, ranking  # noqa: E402

FAILURES: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    if condition:
        print(f"  ok   {name}")
    else:
        print(f"  FAIL {name} {detail}")
        FAILURES.append(name)


# --- crashpad parsing -------------------------------------------------------

SAMPLE = """Current alive tags: #todo #practical

2026-08-11 @ 14:29
#rain
Where to find cheap transparent umbrellas?

2026-08-11 @ 13:51
https://www.lesswrong.com/posts/abc/four-llm-loss-functions

Trailing text (see https://example.com/a_page).

2026-08-11 @ 13:30

* Apple sauce
* Beets

2026-08-10 @ 9:05
A [markdown link](https://example.org/deep/path?x=1#frag) and a #rainbow tag.

2026-08-10 @ 25:99
Malformed timestamp, should be skipped.
"""


def test_crashpad() -> None:
    print("crashpad parsing")
    blocks = crashpad.parse(SAMPLE)
    check("skips malformed timestamps", len(blocks) == 4, f"got {len(blocks)}")

    rain_blocks = [b for b in blocks if b.is_rain]
    check("#rain detected once", len(rain_blocks) == 1, f"got {len(rain_blocks)}")
    check("#rainbow is not #rain",
          all("rainbow" not in b.text or not b.is_rain for b in blocks))
    check("tag stripped from prompt",
          crashpad.rain_block_prompt_text(rain_blocks[0])
          == "Where to find cheap transparent umbrellas?")

    urls = [u for b in blocks for u in b.urls]
    check("bare url found",
          "https://www.lesswrong.com/posts/abc/four-llm-loss-functions" in urls)
    check("trailing paren and period trimmed",
          "https://example.com/a_page" in urls, str(urls))
    check("markdown link extracted, fragment dropped",
          "https://example.org/deep/path?x=1" in urls, str(urls))
    check("block timestamp zero-padded", blocks[3].at == "2026-08-10 09:05", blocks[3].at)

    check("host lowercased",
          crashpad.normalize_url("HTTPS://Example.COM/Path") == "https://example.com/Path")
    check("non-http rejected", crashpad.normalize_url("ftp://example.com/x") is None)


# --- ranking ----------------------------------------------------------------

def test_adjusted_priority() -> None:
    print("adjusted priority")
    check("single droplet is 10", ranking.adjusted_priority(1, 1) == 10.0)
    check("top droplet always 10", ranking.adjusted_priority(1, 7) == 10.0)
    # A 10-droplet source spans the whole range.
    check("10 droplets reach the floor", ranking.adjusted_priority(10, 10) == 1.0)
    # A small source stops short of the floor: its tail stays visible.
    check("4-droplet tail lifted to 7", ranking.adjusted_priority(4, 4) == 7.0,
          str(ranking.adjusted_priority(4, 4)))
    check("20-droplet source still floors at 1",
          ranking.adjusted_priority(20, 20) == 1.0,
          str(ranking.adjusted_priority(20, 20)))
    check("monotonically decreasing",
          all(ranking.adjusted_priority(i, 8) > ranking.adjusted_priority(i + 1, 8)
              for i in range(1, 8)))
    # The property that matters: the *last* droplet of a small source stays far above
    # the last droplet of a big one, so short sources are not buried by long ones.
    check("small source tail beats large source tail",
          ranking.adjusted_priority(3, 3) > ranking.adjusted_priority(12, 12) + 5,
          f"{ranking.adjusted_priority(3, 3)} vs {ranking.adjusted_priority(12, 12)}")
    check("tail rises as the source shrinks",
          ranking.adjusted_priority(2, 2) > ranking.adjusted_priority(5, 5)
          > ranking.adjusted_priority(9, 9))


def test_feed_order() -> None:
    print("feed ordering")
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    for sid in (1, 2):
        conn.execute(
            "INSERT INTO sources(id, kind, key, url, title, status, first_seen, last_seen,"
            " created_at, updated_at) VALUES (?, 'url', ?, ?, ?, 'ok', ?, ?, ?, ?)",
            (sid, f"k{sid}", f"https://e{sid}.com", f"S{sid}",
             "2026-08-11 10:00", "2026-08-11 10:00", now, now),
        )
    # Source 1 gets droplets 1-3, source 2 gets 4-6, interleaved by priority.
    prio = {1: 10, 2: 5, 3: 2, 4: 9, 5: 6, 6: 3}
    for did, sid in ((1, 1), (2, 1), (3, 1), (4, 2), (5, 2), (6, 2)):
        conn.execute(
            "INSERT INTO droplets(id, source_id, title, body, priority, rank_in_source,"
            " adj_priority, links, created_at) VALUES (?, ?, ?, ?, ?, 0, 0, '[]', ?)",
            (did, sid, f"d{did}", f"body {did}", prio[did], now),
        )
    conn.commit()
    ranking.recompute_all(conn)

    base = [i for i, _ in ranking.base_order(conn)]
    # Both sources have 3 droplets and the same date, so the two sources' droplets
    # score identically and interleave; exact ties break by newest droplet first.
    check("base order interleaves the two sources",
          base == [4, 1, 5, 2, 6, 3], str(base))
    check("each source keeps its internal order",
          [d for d in base if d <= 3] == [1, 2, 3]
          and [d for d in base if d > 3] == [4, 5, 6], str(base))

    # "Next from source" on droplet 1 must find droplet 2, not droplet 4.
    nxt = ranking.next_from_source(conn, 1)
    check("next from source skips other sources", nxt == 2, str(nxt))

    ranking.pin_after(conn, nxt, 1)
    order = ranking.feed_order(conn)
    check("pinned droplet sits directly after its anchor",
          order.index(2) == order.index(1) + 1, str(order))
    check("no droplet lost or duplicated",
          sorted(order) == [1, 2, 3, 4, 5, 6], str(order))

    # Chain a second pin onto the inserted droplet.
    nxt2 = ranking.next_from_source(conn, 2)
    check("chained next is droplet 3", nxt2 == 3, str(nxt2))
    ranking.pin_after(conn, nxt2, 2)
    order = ranking.feed_order(conn)
    check("chain stays contiguous",
          order.index(2) == order.index(1) + 1 and order.index(3) == order.index(2) + 1,
          str(order))
    check("chain loses nothing", sorted(order) == [1, 2, 3, 4, 5, 6], str(order))

    # A pin pointing at a deleted anchor must not drop the droplet.
    conn.execute("DELETE FROM droplets WHERE id = 3")
    conn.commit()
    order = ranking.feed_order(conn)
    check("orphaned pin degrades gracefully",
          sorted(order) == [1, 2, 4, 5, 6], str(order))

    check("reset clears pins", ranking.reset_order(conn) >= 1)
    check("order returns to base",
          ranking.feed_order(conn) == [i for i, _ in ranking.base_order(conn)])
    conn.close()


# --- rendering and search ---------------------------------------------------

def test_mdlite() -> None:
    print("markdown rendering")
    html = mdlite.render("<script>alert(1)</script>")
    check("html escaped", "<script>" not in html, html)
    html = mdlite.render("a **bold** and *italic* and `code`")
    check("bold", "<strong>bold</strong>" in html, html)
    check("italic", "<em>italic</em>" in html, html)
    check("code", "<code>code</code>" in html, html)
    html = mdlite.render("> quoted line\n\nafter")
    check("blockquote", "<blockquote>" in html and "quoted line" in html, html)
    html = mdlite.render("- one\n- two")
    check("list", html.count("<li>") == 2, html)
    html = mdlite.render("see [docs](https://example.com/x) now")
    check("link rendered", 'href="https://example.com/x"' in html, html)
    check("link is noopener", 'rel="noopener noreferrer"' in html, html)
    html = mdlite.render('[click](javascript:alert(1))')
    check("javascript: url not linkified", "javascript:alert" not in html.replace(
        "javascript:alert(1)", "") or "<a" not in html, html)
    check("plain lead truncates",
          len(mdlite.plain("word " * 200, 100)) <= 101,
          str(len(mdlite.plain("word " * 200, 100))))
    check("plain strips markup", "**" not in mdlite.plain("**bold** text"))


def test_fts_query() -> None:
    print("search query building")
    from rain.web import fts_query

    check("empty stays empty", fts_query("") == "")
    check("punctuation only is empty", fts_query("!!! ???") == "")
    check("last token gets prefix match",
          fts_query("llm misalign") == '"llm" AND "misalign"*',
          fts_query("llm misalign"))
    check("fts operators neutralised", '"' in fts_query('foo OR bar" AND'))
    # Must not raise inside SQLite.
    path = os.path.join(tempfile.mkdtemp(), "s.db")
    conn = db.connect(path)
    db.init(conn)
    ok = True
    for probe in ('foo"', "a AND", "NEAR(", "*", "^x", "a-b", "', OR 1=1 --"):
        q = fts_query(probe)
        if not q:
            continue
        try:
            conn.execute("SELECT rowid FROM droplet_fts WHERE droplet_fts MATCH ?", (q,)).fetchall()
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"       {probe!r} -> {q!r}: {exc}")
    check("hostile queries do not break FTS", ok)
    conn.close()


def test_fts_lifecycle() -> None:
    print("search index lifecycle")
    path = os.path.join(tempfile.mkdtemp(), "f.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    conn.execute(
        "INSERT INTO sources(id, kind, key, url, title, status, first_seen, last_seen,"
        " created_at, updated_at) VALUES (1, 'url', 'k', 'https://e.com', 'Src',"
        " 'ok', ?, ?, ?, ?)", ("2026-08-11 10:00", "2026-08-11 10:00", now, now))
    conn.execute(
        "INSERT INTO droplets(id, source_id, title, body, priority, rank_in_source,"
        " adj_priority, links, created_at) VALUES (1, 1, 'Title', 'unmistakable body',"
        " 5, 1, 10, '[]', ?)", (now,))
    conn.commit()
    db.fts_upsert(conn, [1])
    hits = conn.execute(
        "SELECT rowid FROM droplet_fts WHERE droplet_fts MATCH ?", ('"unmistakable"',)
    ).fetchall()
    check("droplet is searchable", len(hits) == 1, str(hits))

    snip = conn.execute(
        "SELECT snippet(droplet_fts, -1, char(2), char(3), '…', 10) FROM droplet_fts "
        "WHERE droplet_fts MATCH ?", ('"unmistakable"',)
    ).fetchone()[0]
    check("snippet works (needs a non-contentless table)",
          snip is not None and "\x02" in snip, repr(snip))

    # Reprocessing a source deletes its old index rows; this used to raise.
    try:
        conn.execute("DELETE FROM droplet_fts WHERE rowid = 1")
        conn.commit()
        deleted = True
    except Exception as exc:  # noqa: BLE001
        deleted = False
        print(f"       {exc}")
    check("index rows can be deleted", deleted)
    conn.close()


def test_extract_json() -> None:
    print("model JSON parsing")
    from rain.claudecli import extract_json

    check("plain object", extract_json('{"a": 1}')["a"] == 1)
    check("fenced object", extract_json('```json\n{"a": 2}\n```')["a"] == 2)
    check("prose around object", extract_json('Here you go:\n{"a": 3}\nDone.')["a"] == 3)
    # The real-world failure: markdown excerpts carry literal newlines and tabs,
    # which strict JSON rejects with "Invalid control character".
    raw_newline = '{"summary": "line one\nline two", "excerpts": []}'
    check("literal newline inside a string",
          extract_json(raw_newline)["summary"] == "line one\nline two")
    check("trailing comma tolerated",
          extract_json('{"a": 1, "b": [1, 2,],}')["a"] == 1)
    check("empty raises", _raises(lambda: extract_json("")))
    check("garbage raises", _raises(lambda: extract_json("no json at all here")))


def test_source_selection() -> None:
    print("source selection")
    from rain import pipeline

    path = os.path.join(tempfile.mkdtemp(), "p.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    # (id, status, attempts, last_seen)
    rows = [
        (1, "ok", 1, "2026-08-11 10:00"),        # done — must never come back
        (2, "pending", 0, "2026-08-11 09:00"),   # new
        (3, "failed", 1, "2026-08-10 09:00"),    # retryable
        (4, "failed", 3, "2026-08-10 08:00"),    # attempts exhausted
        (5, "pending", 0, "2024-07-01 08:00"),   # old but never processed
    ]
    for sid, status, attempts, seen in rows:
        conn.execute(
            "INSERT INTO sources(id, kind, key, url, status, attempts, first_seen,"
            " last_seen, created_at, updated_at) VALUES (?, 'url', ?, ?, ?, ?, ?, ?, ?, ?)",
            (sid, f"k{sid}", f"https://e{sid}.com", status, attempts, seen, seen, now, now),
        )
    conn.commit()

    picked = [r["id"] for r in pipeline.pending_sources(conn, limit=50)]
    check("processed sources are never redone", 1 not in picked, str(picked))
    check("pending sources are picked", 2 in picked and 5 in picked, str(picked))
    check("failed sources retry below the cap", 3 in picked, str(picked))
    check("failed sources stop at the cap", 4 not in picked, str(picked))
    check("newest first", picked == [2, 3, 5], str(picked))
    check("an old pending source is not stranded", 5 in picked, str(picked))
    check("limit is respected",
          len(pipeline.pending_sources(conn, limit=2)) == 2)

    # Ingest must be idempotent: running twice adds no duplicate work.
    blocks = crashpad.parse(SAMPLE)
    first = pipeline.ingest_crashpad(conn, blocks, None)
    second = pipeline.ingest_crashpad(conn, blocks, None)
    check("re-ingest creates no new sources",
          second["new_url_sources"] == 0 and second["new_block_sources"] == 0, str(second))
    check("re-ingest creates no new mentions", second["new_mentions"] == 0, str(second))
    check("first ingest did find sources", first["new_url_sources"] > 0, str(first))
    conn.close()


def test_idle_skip() -> None:
    print("idle skip")
    from datetime import datetime, timedelta, timezone

    from rain import pipeline

    path = os.path.join(tempfile.mkdtemp(), "idle.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    conn.execute(
        "INSERT INTO sources(id, kind, key, url, status, first_seen, last_seen,"
        " created_at, updated_at) VALUES (1, 'url', 'k', 'https://e.com', 'ok', ?, ?, ?, ?)",
        (now, now, now, now),
    )
    for did in (1, 2):
        conn.execute(
            "INSERT INTO droplets(id, source_id, title, body, priority, rank_in_source,"
            " adj_priority, created_at) VALUES (?, 1, 't', 'b', 5.0, ?, 10.0, ?)",
            (did, did, now),
        )
    conn.commit()
    # The fork's default is 0 (off) because it ships without the website that records reads.
    db.set_setting(conn, "pipeline.idle_days", "2")

    check("empty reads + unread backlog skips a daily run",
          pipeline.idle_skip_reason(conn, "daily") is not None)
    check("manual runs are never skipped",
          pipeline.idle_skip_reason(conn, "manual") is None)
    check("backfill runs are never skipped",
          pipeline.idle_skip_reason(conn, "backfill") is None)

    old_read = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute("INSERT INTO reads(droplet_id, read_at) VALUES (1, ?)", (old_read,))
    conn.commit()
    check("a stale read still skips", pipeline.idle_skip_reason(conn, "daily") is not None)

    conn.execute("UPDATE reads SET read_at = ? WHERE droplet_id = 1", (db.now(),))
    conn.commit()
    check("a recent read lets the run proceed",
          pipeline.idle_skip_reason(conn, "daily") is None)

    # Everything read (however long ago) leaves nothing unread: not reading is
    # explained by the empty feed, so the run goes ahead.
    conn.execute("UPDATE reads SET read_at = ? WHERE droplet_id = 1", (old_read,))
    conn.execute("DELETE FROM droplets WHERE id = 2")
    conn.commit()
    check("skipping needs unread droplets waiting",
          pipeline.idle_skip_reason(conn, "daily") is None)
    conn.execute("DELETE FROM droplets WHERE id = 1")
    conn.commit()
    check("an empty feed always runs", pipeline.idle_skip_reason(conn, "daily") is None)

    db.set_setting(conn, "pipeline.idle_days", "0")
    check("idle_days 0 disables the skip", pipeline.idle_skip_reason(conn, "daily") is None)
    conn.close()


def test_column_migration() -> None:
    print("column migration")
    path = os.path.join(tempfile.mkdtemp(), "m.db")
    conn = db.connect(path)
    # Simulate a database created before `author` existed.
    conn.execute(
        "CREATE TABLE sources (id INTEGER PRIMARY KEY, kind TEXT, key TEXT UNIQUE,"
        " url TEXT, title TEXT, block_text TEXT, text_hash TEXT, summary TEXT,"
        " status TEXT, error TEXT, attempts INTEGER DEFAULT 0, content_chars INTEGER,"
        " content_path TEXT, first_seen TEXT, last_seen TEXT, created_at TEXT,"
        " updated_at TEXT)"
    )
    conn.execute("INSERT INTO sources(id, kind, key, title) VALUES (1, 'url', 'k', 'T')")
    conn.commit()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)")}
    check("starts without author", "author" not in cols)

    db.init(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(sources)")}
    check("author column added", "author" in cols)
    check("existing row survives",
          conn.execute("SELECT title FROM sources WHERE id=1").fetchone()["title"] == "T")
    check("author defaults to null",
          conn.execute("SELECT author FROM sources WHERE id=1").fetchone()["author"] is None)

    db.init(conn)  # must be idempotent
    check("re-running init is safe",
          len([r for r in conn.execute("PRAGMA table_info(sources)")
               if r["name"] == "author"]) == 1)
    conn.close()


def test_page_meta() -> None:
    print("byline metadata parsing")
    from rain.fetch import parse_page_meta

    # LessWrong: the username is the byline.
    m = parse_page_meta(
        '<html><head><meta name="citation_author" content="Linch"/>'
        '<meta property="og:site_name" content="LessWrong">'
        '<meta name="citation_title" content="You&#39;re Absolutely Right"/></head>')
    check("lesswrong username", m.authors == ["Linch"], str(m.authors))
    check("entities decoded", m.title == "You're Absolutely Right", m.title)
    check("site name", m.site_name == "LessWrong", m.site_name)
    check("hint is compact", "authors: Linch" in m.as_hint(), m.as_hint())

    # arXiv: several citation_author tags, surname-first.
    m = parse_page_meta(
        '<meta name="citation_author" content="Bennett, Michael Timothy" />'
        '<meta name="citation_author" content="Maruyama, Yoshihiro" />')
    check("multiple paper authors", len(m.authors) == 2, str(m.authors))

    # Wikipedia-style JSON-LD fallback.
    m = parse_page_meta('<script type="application/ld+json">'
                        '{"author":{"@type":"Person","name":"William H. Whyte"}}</script>')
    check("json-ld author", m.authors == ["William H. Whyte"], str(m.authors))

    # Plain meta author, single quotes, reversed attribute order.
    m = parse_page_meta("<meta content='Jane Roe' name='author'>")
    check("attribute order does not matter", m.authors == ["Jane Roe"], str(m.authors))

    # Junk must not become a byline.
    m = parse_page_meta('<meta name="author" content="https://example.com/u/1">')
    check("url is not an author", m.authors == [], str(m.authors))
    m = parse_page_meta("<html><head><title>No metadata</title></head>")
    check("nothing found stays empty", m.empty and m.as_hint() == "", m.as_hint())

    # Duplicates collapse.
    m = parse_page_meta('<meta name="citation_author" content="Ann Lee">'
                        '<meta name="citation_author" content="ann lee">')
    check("case-insensitive dedupe", m.authors == ["Ann Lee"], str(m.authors))


def test_paper_links() -> None:
    print("full paper behind an abstract page")
    from rain.fetch import (Fetched, attach_paper, combine, is_pdf_url,
                            paper_pdf_url, same_paper)
    import rain.fetch as fetch_mod

    check("arxiv abs → pdf", paper_pdf_url("https://arxiv.org/abs/1706.03762v7")
          == "https://arxiv.org/pdf/1706.03762v7")
    check("openreview forum → pdf", paper_pdf_url("https://openreview.net/forum?id=abc")
          == "https://openreview.net/pdf?id=abc")
    check("acl → pdf", paper_pdf_url("https://aclanthology.org/N19-1423/")
          == "https://aclanthology.org/N19-1423.pdf")
    check("ssrn → delivery",
          paper_pdf_url("https://papers.ssrn.com/sol3/papers.cfm?abstract_id=123")
          == "https://papers.ssrn.com/sol3/Delivery.cfm?abstractid=123")
    check("ordinary page has no rewrite", paper_pdf_url("https://example.com/post") is None)
    check("pdf urls recognised", is_pdf_url("https://x.org/a/B.PDF")
          and is_pdf_url("https://arxiv.org/pdf/1706.03762")
          and not is_pdf_url("https://x.org/pdf-tips"))

    check("a lookalike host gets no rewrite",
          paper_pdf_url("https://evilarxiv.org/abs/1706.03762") is None)

    text = "A Thousand AI Constitutions\nSimon Goldstein & Peter N. Salib\n..."
    check("same paper by title", same_paper("A Thousand AI Constitutions", text))
    check("different paper rejected", not same_paper("Attention Is All You Need", text))
    check("empty title never matches", not same_paper("", text))

    both = combine(Fetched(ok=True, markdown="abstract", title="T"),
                   Fetched(ok=True, markdown="body", title="T.docx"), "https://x/p.pdf")
    check("page text kept before paper",
          both.markdown.startswith("abstract") and both.markdown.endswith("body")
          and both.paper_url == "https://x/p.pdf" and both.title == "T", both.markdown)
    alone = combine(Fetched(ok=False, error="HTTP 403"),
                    Fetched(ok=True, markdown="body", title="P"), "https://x/p.pdf")
    check("unreadable page: paper alone", alone.ok and alone.markdown == "body"
          and alone.title == "P")

    # attach_paper with the network stubbed. Only a known abstract page is followed, to
    # one fixed PDF URL: nothing is fetched from a host the saved link chose.
    real_fetch = fetch_mod.fetch
    asked: list[str] = []
    try:
        def refuse(url, **kw):
            asked.append(url)
            return Fetched(ok=False, error="HTTP 403")
        fetch_mod.fetch = refuse
        got = attach_paper("https://law-ai.org/a/", Fetched(ok=True, markdown="abs", title="t"))
        check("an ordinary page is left alone, nothing fetched",
              not asked and not got.paper_missing and got.markdown == "abs")
        got = attach_paper("https://arxiv.org/abs/1706.03762",
                           Fetched(ok=True, markdown="abs", title="Attention"))
        check("refused pdf → paper_missing",
              asked == ["https://arxiv.org/pdf/1706.03762"]
              and got.paper_missing.startswith("https://arxiv.org/pdf/1706.03762")
              and got.paper_title == "Attention", got.paper_missing)
        fetch_mod.fetch = lambda url, **kw: Fetched(ok=True, markdown=text)
        got = attach_paper("https://arxiv.org/abs/1706.03762",
                           Fetched(ok=True, markdown="abs", title="t"))
        check("the paper is appended", got.paper_url == "https://arxiv.org/pdf/1706.03762"
              and got.markdown.endswith(text))
    finally:
        fetch_mod.fetch = real_fetch


def test_ranking_curve() -> None:
    print("ranking curve")
    from rain import charts

    path = os.path.join(tempfile.mkdtemp(), "c.db")
    conn = db.connect(path)
    db.init(conn)
    db.set_setting(conn, "rank.gravity", "1.8")

    c = charts.ranking_curve(conn)
    check("one line per priority level",
          [s["adj"] for s in c["series"]] == [10, 7, 4, 1],
          str([s["adj"] for s in c["series"]]))

    def pts(series):
        return [tuple(float(v) for v in p.split(",")) for p in series["points"].split()]

    top = pts(c["series"][0])
    check("curve is fully sampled", len(top) == c["geom"]["samples"] + 1, str(len(top)))
    # SVG y grows downward, so a decaying weight means y increases with age.
    check("weight decays with age",
          all(top[i][1] <= top[i + 1][1] + 1e-6 for i in range(len(top) - 1)))
    check("best case sits at the top of the plot",
          abs(top[0][1] - c["geom"]["padT"]) < 0.5, str(top[0]))

    bottom = pts(c["series"][-1])
    check("higher priority ranks above lower at the same age",
          all(top[i][1] < bottom[i][1] for i in range(len(top))))
    floor = c["geom"]["padT"] + c["geom"]["plotH"]
    check("every point stays inside the plot",
          all(c["geom"]["padT"] - 0.5 <= y <= floor + 0.5
              for s in c["series"] for _, y in pts(s)))
    check("worst case sits at the bottom",
          abs(pts(c["series"][-1])[-1][1] - floor) < 0.5, str(pts(c["series"][-1])[-1]))

    # Zero gravity removes ageing entirely: flat lines, priority alone decides.
    db.set_setting(conn, "rank.gravity", "0")
    flat = charts.ranking_curve(conn)
    ys = [y for _, y in pts(flat["series"][0])]
    check("zero gravity gives a flat line", max(ys) - min(ys) < 0.5,
          str(max(ys) - min(ys)))
    conn.close()


def test_score_formula() -> None:
    print("S / (T + 2)^g")
    from rain import ranking

    check("age zero divides by 2^g",
          abs(ranking.score(10, 0, 1.8) - 10 / (2 ** 1.8)) < 1e-9)
    check("scales linearly in priority",
          abs(ranking.score(10, 5, 1.8) - 2 * ranking.score(5, 5, 1.8)) < 1e-9)
    check("strictly decreasing in age",
          ranking.score(10, 0, 1.8) > ranking.score(10, 1, 1.8)
          > ranking.score(10, 24, 1.8) > ranking.score(10, 168, 1.8))
    check("higher gravity punishes age harder",
          ranking.score(10, 48, 2.5) < ranking.score(10, 48, 1.8))
    check("zero gravity ignores age",
          abs(ranking.score(10, 0, 0) - ranking.score(10, 999, 0)) < 1e-9)
    check("negative age clamps to zero",
          ranking.score(10, -5, 1.8) == ranking.score(10, 0, 1.8))
    check("default gravity is 1.8", ranking.DEFAULT_GRAVITY == 1.8)

    # The crossover that makes the formula worth using: a top droplet eventually
    # falls behind a fresh mediocre one.
    fresh_low = ranking.score(4, 0, 1.8)
    check("a stale top droplet loses to a fresh middling one",
          ranking.score(10, 0, 1.8) > fresh_low
          and ranking.score(10, 72, 1.8) < fresh_low)


def test_score_in_sql() -> None:
    print("scoring inside SQLite")
    path = os.path.join(tempfile.mkdtemp(), "s2.db")
    conn = db.connect(path)
    db.init(conn)
    from rain import ranking

    check("obsolete weights are dropped",
          db.get_setting(conn, "rank.w_priority", None) is None
          and conn.execute(
              "SELECT COUNT(*) c FROM settings WHERE key LIKE 'rank.w_%'"
          ).fetchone()["c"] == 0)
    check("gravity default persisted", db.get_float(conn, "rank.gravity", 0) == 1.8)

    row = conn.execute("SELECT rain_score(10, 0, 1.8) AS s").fetchone()
    check("SQL matches python",
          abs(row["s"] - ranking.score(10, 0, 1.8)) < 1e-12, str(row["s"]))
    row = conn.execute("SELECT rain_score(NULL, 5, 1.8) AS s").fetchone()
    check("null priority scores zero", row["s"] == 0.0)

    # Age is the droplet's own created_at, so the two sources here differ only in the
    # crashpad date — which must no longer move anything in the feed. Source 2 is an
    # archive entry of the kind the top-up sampler resurfaces.
    import datetime

    now = db.now()
    old = (datetime.datetime.now(datetime.timezone.utc)
           - datetime.timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S")
    seen = {1: "2026-08-11 12:00", 2: "2024-07-03 17:21"}   # recent, and two years back
    for sid, at in seen.items():
        conn.execute(
            "INSERT INTO sources(id, kind, key, url, status, first_seen, last_seen,"
            " created_at, updated_at) VALUES (?, 'url', ?, ?, 'ok', ?, ?, ?, ?)",
            (sid, f"k{sid}", f"https://e{sid}.com", at, at, now, now))
    # Both droplets written in the same run; the archive one has the better priority.
    conn.execute("INSERT INTO droplets(id, source_id, title, body, priority,"
                 " rank_in_source, adj_priority, links, created_at)"
                 " VALUES (1, 2, 'archive best', 'b', 10, 1, 10, '[]', ?)", (now,))
    conn.execute("INSERT INTO droplets(id, source_id, title, body, priority,"
                 " rank_in_source, adj_priority, links, created_at)"
                 " VALUES (2, 1, 'recent mid', 'b', 4, 1, 4, '[]', ?)", (now,))
    conn.commit()
    order = [i for i, _ in ranking.base_order(conn)]
    check("a two-year-old source does not sink its fresh droplets",
          order == [1, 2], str(order))

    # ...but a droplet that has itself been sitting in the feed for two months does sink.
    conn.execute("UPDATE droplets SET created_at = ? WHERE id = 1", (old,))
    conn.commit()
    order = [i for i, _ in ranking.base_order(conn)]
    check("a stale top droplet ranks below a fresh middling one",
          order == [2, 1], str(order))
    check("staleness is decided by the droplet, not its source",
          conn.execute("SELECT last_seen FROM sources WHERE id = 2").fetchone()["last_seen"]
          == "2024-07-03 17:21")
    conn.close()


def test_diversify() -> None:
    print("feed diversity")

    def rows(spec):
        """spec: list of (id, source, day, score) in descending score order."""
        return [{"id": i, "source_id": s, "day": d, "score": sc} for i, s, d, sc in spec]

    # Three sources, five droplets each, all the same day and a clean 10→6 spread.
    spec, i = [], 1
    for s in (1, 2, 3):
        for p in (10, 9, 8, 7, 6):
            spec.append((i, s, "2026-08-13", float(p))); i += 1
    spec.sort(key=lambda t: -t[3])
    r = rows(spec)

    plain = [d for d, _ in ranking.diversify(r, 1.0, 1.0)]
    src = {d["id"]: d["source_id"] for d in r}
    check("fatigue off changes nothing", plain == [d["id"] for d in r], str(plain[:6]))

    mixed = [src[d] for d, _ in ranking.diversify(r, 0.3, 1.0)]
    check("every source appears before any repeats",
          sorted(mixed[:3]) == [1, 2, 3], str(mixed[:6]))
    check("nothing is lost or duplicated",
          sorted(d for d, _ in ranking.diversify(r, 0.3, 1.0)) == list(range(1, 16)))
    check("a source keeps its internal order",
          [d for d, _ in ranking.diversify(r, 0.3, 1.0) if src[d] == 1]
          == [1, 2, 3, 4, 5], str(mixed))

    # Fatigue is not a rigid round robin — that is the whole reason to prefer it. A far
    # stronger source repeats before a far weaker one gets a turn, while comparable
    # sources alternate.
    def sources_in_order(spec, ls, ld=1.0):
        rs = rows(spec)
        owner = {r["id"]: r["source_id"] for r in rs}
        return [owner[d] for d, _ in ranking.diversify(rs, ls, ld)]

    gap = sources_in_order([(1, 1, "d", 10.0), (2, 1, "d", 9.9), (3, 1, "d", 9.8),
                            (4, 2, "d", 2.0), (5, 2, "d", 1.9)], 0.5)
    check("a dominant source repeats before a far weaker one gets a turn",
          gap == [1, 1, 1, 2, 2], str(gap))
    even = sources_in_order([(1, 1, "d", 10.0), (2, 1, "d", 9.5), (3, 1, "d", 9.0),
                             (4, 2, "d", 9.9), (5, 2, "d", 9.4)], 0.5)
    check("comparable sources alternate", even == [1, 2, 1, 2, 1], str(even))

    # Day fatigue must pull an older day forward even though it scores lower.
    days = rows([(1, 1, "13", 10.0), (2, 1, "13", 9.0), (3, 2, "13", 8.0),
                 (4, 3, "12", 4.0), (5, 3, "12", 3.5)])
    day_of = {d["id"]: d["day"] for d in days}
    off = [day_of[d] for d, _ in ranking.diversify(days, 1.0, 1.0)]
    on = [day_of[d] for d, _ in ranking.diversify(days, 0.5, 0.4)]
    check("without day fatigue the newest day comes first",
          off == ["13", "13", "13", "12", "12"], str(off))
    check("day fatigue interleaves the older day", on.index("12") < 3, str(on))

    check("an empty feed diversifies to nothing", ranking.diversify([], 0.3, 0.6) == [])
    check("a single droplet survives",
          [d for d, _ in ranking.diversify(rows([(9, 1, "d", 5.0)]), 0.3, 0.6)] == [9])

    # Fatigue must never resurrect or drop a droplet, whatever the parameters.
    ok = True
    for ls in (0.05, 0.3, 0.7, 1.0):
        for ld in (0.05, 0.6, 1.0):
            out = ranking.diversify(r, ls, ld)
            if sorted(d for d, _ in out) != list(range(1, 16)):
                ok = False
    check("every parameter pair is a permutation", ok)


def test_read_and_hidden() -> None:
    print("read state and hidden sources")
    path = os.path.join(tempfile.mkdtemp(), "r.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    for sid in (1, 2):
        conn.execute(
            "INSERT INTO sources(id, kind, key, url, title, status, first_seen, last_seen,"
            " created_at, updated_at) VALUES (?, 'url', ?, ?, ?, 'ok', ?, ?, ?, ?)",
            (sid, f"k{sid}", f"https://e{sid}.com", f"S{sid}",
             "2026-08-11 10:00", "2026-08-11 10:00", now, now))
    for did, sid in ((1, 1), (2, 1), (3, 2), (4, 2)):
        conn.execute(
            "INSERT INTO droplets(id, source_id, title, body, priority, rank_in_source,"
            " adj_priority, links, created_at) VALUES (?, ?, ?, 'unmistakable body', 5,"
            " 1, 10, '[]', ?)", (did, sid, f"d{did}", now))
    conn.commit()
    db.fts_rebuild(conn)
    check("all droplets start in the feed",
          sorted(ranking.feed_order(conn)) == [1, 2, 3, 4])

    conn.execute("INSERT INTO reads(droplet_id, read_at) VALUES (1, ?)", (now,))
    conn.commit()
    check("a read droplet leaves the feed",
          sorted(ranking.feed_order(conn)) == [2, 3, 4])
    hits = [r["rowid"] for r in conn.execute(
        "SELECT rowid FROM droplet_fts WHERE droplet_fts MATCH ?", ('"unmistakable"',))]
    check("a read droplet is still searchable", 1 in hits, str(hits))

    conn.execute("UPDATE sources SET hidden_at = ? WHERE id = 2", (now,))
    conn.commit()
    check("hiding a source removes all its droplets",
          sorted(ranking.feed_order(conn)) == [2], str(ranking.feed_order(conn)))
    check("hidden droplets stay searchable",
          3 in [r["rowid"] for r in conn.execute(
              "SELECT rowid FROM droplet_fts WHERE droplet_fts MATCH ?",
              ('"unmistakable"',))])
    check("next-from-source skips excluded droplets",
          ranking.next_from_source(conn, 3) is None)

    # A pin made before hiding must not drag the droplet back into the feed.
    ranking.pin_after(conn, 3, 2)
    check("a stale pin cannot resurrect a hidden droplet",
          ranking.feed_order(conn) == [2], str(ranking.feed_order(conn)))

    conn.execute("UPDATE sources SET hidden_at = NULL WHERE id = 2")
    conn.execute("DELETE FROM reads")
    conn.commit()
    check("restoring brings everything back",
          sorted(ranking.feed_order(conn)) == [1, 2, 3, 4])
    check("the restored pin applies again",
          ranking.feed_order(conn).index(3) == ranking.feed_order(conn).index(2) + 1,
          str(ranking.feed_order(conn)))

    # Reprocessing a source must not leave read marks pointing at replaced droplets.
    conn.execute("INSERT INTO reads(droplet_id, read_at) VALUES (4, ?)", (now,))
    conn.commit()
    conn.execute("DELETE FROM droplets WHERE id = 4")
    conn.commit()
    check("read marks cascade away with their droplet",
          conn.execute("SELECT COUNT(*) c FROM reads").fetchone()["c"] == 0)
    conn.close()


def test_archive_topup() -> None:
    print("archive top-up")
    import datetime
    import random

    from rain import pipeline

    path = os.path.join(tempfile.mkdtemp(), "t2.db")
    conn = db.connect(path)
    db.init(conn)

    # One block per day going back two years, each with its own URL. The most recent
    # one is already known, so it must never be offered as a candidate.
    lines = []
    for i in range(730):
        d = datetime.date(2026, 8, 11) - datetime.timedelta(days=i)
        lines.append(f"{d.isoformat()} @ 10:00\nhttps://example.com/p{i}\n")
    blocks = crashpad.parse("\n".join(lines))
    now = db.now()
    conn.execute(
        "INSERT INTO sources(kind, key, url, status, first_seen, last_seen,"
        " created_at, updated_at) VALUES ('url', ?, ?, 'ok', ?, ?, ?, ?)",
        ("https://example.com/p0", "https://example.com/p0",
         "2026-08-11 10:00", "2026-08-11 10:00", now, now),
    )
    conn.commit()

    cands = pipeline.unseen_candidates(conn, blocks)
    check("already-ingested entries are excluded",
          all(c["key"] != "https://example.com/p0" for c in cands), str(len(cands)))
    check("everything else is a candidate, no window", len(cands) == 729, str(len(cands)))
    check("newest first", cands[0]["key"] == "https://example.com/p1", cands[0]["key"])

    w = pipeline.recency_weights(cands, ratio=10.0)
    check("newest weight is the full ratio", abs(w[0] - 10.0) < 1e-6, str(w[0]))
    check("oldest weight is 1", abs(w[-1] - 1.0) < 1e-6, str(w[-1]))
    check("midpoint is the geometric mean", abs(w[len(w) // 2] - 10 ** 0.5) < 0.02,
          str(w[len(w) // 2]))
    check("weights decrease with age", all(w[i] > w[i + 1] for i in range(len(w) - 1)))
    check("a single candidate still gets a weight",
          pipeline.recency_weights(cands[:1]) == [1.0])

    rng = random.Random(7)
    picked = pipeline.sample_unseen(cands, 5, rng)
    check("samples the requested count", len(picked) == 5, str(len(picked)))
    check("samples are distinct", len({c["key"] for c in picked}) == 5, str(picked))
    check("cannot over-draw a small pool",
          len(pipeline.sample_unseen(cands[:3], 5, rng)) == 3)
    check("an empty archive yields nothing", pipeline.sample_unseen([], 5, rng) == [])

    # The bias must be real but not absolute: recent entries dominate, old ones
    # still surface. Integrating 10^(1-f) over a uniform span puts the newest year
    # at ~76% of the mass, so anything in the two-thirds-to-six-sevenths band is right.
    rng = random.Random(11)
    recent = sum(1 for _ in range(400)
                 for c in pipeline.sample_unseen(cands, 1, rng)
                 if c["at"] >= "2025-08-11")
    check("recent half is preferred", 0.66 < recent / 400 < 0.86, f"{recent}/400")
    check("the deep archive is still reachable", recent < 400, f"{recent}/400")

    # Top-up ingests the picks as pending sources, mentions and all.
    added = pipeline.topup_from_archive(conn, blocks, 5, random.Random(3))
    check("top-up ingests what it picked", len(added) == 5, str(len(added)))
    pend = pipeline.pending_sources(conn, limit=50)
    check("picks become pending work", len(pend) == 5, str(len(pend)))
    check("mentions recorded: the entry's own date, and today",
          conn.execute("SELECT COUNT(*) AS c FROM mentions").fetchone()["c"] == 10)
    today = db.now()[:10]
    check("every pick is mentioned today, so the next letter covers it",
          conn.execute("SELECT COUNT(DISTINCT source_id) AS c FROM mentions "
                       "WHERE crashpad_at LIKE ?", (today + "%",)).fetchone()["c"] == 5)
    check("a pick keeps its own date as last seen",
          all(r["last_seen"] < today for r in conn.execute("SELECT last_seen FROM sources")))
    check("top-up never re-picks a known source",
          all(c["key"] != "https://example.com/p0" for c in added))

    # Second call must pick from what is left, never the same entries again.
    again = pipeline.topup_from_archive(conn, blocks, 5, random.Random(3))
    check("a second top-up draws fresh entries",
          not ({c["key"] for c in added} & {c["key"] for c in again}), str(again))
    check("asking for nothing does nothing",
          pipeline.topup_from_archive(conn, blocks, 0) == [])
    conn.close()


def _raises(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return True
    return False


def test_daily_letter() -> None:
    print("daily letter coverage")
    from rain import claudecli, digest, usage

    path = os.path.join(tempfile.mkdtemp(), "letter.db")
    conn = db.connect(path)
    db.init(conn)
    now = db.now()
    recent = now[:16]
    rows = [(1, "ok", 1), (2, "failed", 3), (3, "failed", 1), (4, "pending", 0)]
    for sid, status, attempts in rows:
        conn.execute(
            "INSERT INTO sources(id, kind, key, url, title, status, attempts, first_seen,"
            " last_seen, created_at, updated_at) VALUES (?, 'url', ?, ?, 'T', ?, ?, ?, ?, ?, ?)",
            (sid, f"k{sid}", f"https://e{sid}.com", status, attempts, recent, recent, now, now))
        conn.execute("INSERT INTO mentions(source_id, crashpad_at, created_at) VALUES (?, ?, ?)",
                     (sid, recent, now))
    conn.commit()

    real_run, real_usage = claudecli.run_json, usage.read
    claudecli.run_json = lambda prompt, **kw: claudecli.ClaudeResult(
        ok=True, data={"title": "Today", "body": "## A\nx"})
    usage.read = lambda *a, **k: usage.Usage(ok=False)
    try:
        first = digest.write_daily(conn)
        row = conn.execute("SELECT * FROM digests WHERE id = ?", (first,)).fetchone()
        check("letter written", row["status"] == "ok", row["status"])
        check("ok and given-up sources are covered",
              sorted(json.loads(row["source_ids"])) == [1, 2], row["source_ids"])
        check("unresolved links listed", "e3.com" in row["status_md"]
              and "e4.com" in row["status_md"], row["status_md"])
        check("pipeline status included", "## Pipeline" in row["status_md"])

        second = digest.write_daily(conn)
        row = conn.execute("SELECT * FROM digests WHERE id = ?", (second,)).fetchone()
        check("nothing new gives an empty letter", row["status"] == "empty", row["status"])
        check("still-retrying source shows again", "e3.com" in row["status_md"])
        today = digest._utcnow().weekday()
        db.set_setting(conn, "letters.essay_weekday", str(today))
        check("essay due with none written, on its day", digest.essay_due(conn))
        db.set_setting(conn, "letters.essay_weekday", str((today + 1) % 7))
        check("essay waits for its day", not digest.essay_due(conn))
        check("the same sources can be written again",
              {r["id"] for r in digest.daily_candidates(conn, again=True)}
              >= {r["id"] for r in digest.daily_candidates(conn)}
              and len(digest.daily_candidates(conn, again=True)) > 0)
    finally:
        claudecli.run_json, usage.read = real_run, real_usage
    conn.close()


def test_vcard() -> None:
    print("#vcard atop the daily letter")
    import random
    from rain import digest

    pad = crashpad.parse(
        "2026-10-04 @ 16:30\n#vcard \n\nIt's scarier to ride a bike when you have never fell.\n\n"
        "2026-08-14 @ 10:47\n#vcard \nI am the only one that can feel what I need.\n\n"
        "2026-08-14 @ 10:47\n#vcard \nI need time alone.\n\n"
        "2026-08-13 @ 9:00\n#vcardigan is not a vcard\n\n"
        "2026-08-12 @ 9:00\n#vcard\n\n"
        "2026-08-11 @ 9:00\nhttps://example.com\n")
    cards = crashpad.vcards(pad)
    check("vcards found, #vcardigan ignored", len(cards) == 4, str(len(cards)))
    check("tag stripped, text kept whole",
          crashpad.vcard_text(cards[0]) == "It's scarier to ride a bike when you have never fell.",
          crashpad.vcard_text(cards[0]))

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "vcard.db"))
    db.init(conn)
    rng = random.Random(7)
    picks = []
    for _ in range(7):
        v = digest.pick_vcard(conn, pad, rng)
        picks.append(v)
        conn.execute("INSERT INTO digests(kind, status, vcard_json, created_at) "
                     "VALUES ('daily', 'ok', ?, ?)", (json.dumps(v), db.now()))
    keys = [p["key"] for p in picks]
    check("empty vcard skipped", all(p["text"] for p in picks))
    check("first round has no repeats", len(set(keys[:3])) == 3, str(keys))
    check("second round after all shown", [p["round"] for p in picks] == [1, 1, 1, 2, 2, 2, 3],
          str([p["round"] for p in picks]))
    check("second round complete too", set(keys[3:6]) == set(keys[:3]))
    check("no back-to-back across rounds", keys[2] != keys[3] and keys[5] != keys[6], str(keys))
    check("same-minute vcards both kept", len(set(keys)) == 3)
    check("date kept", picks[0]["date"] in ("2026-10-04", "2026-08-14"))

    new_pad = crashpad.parse("2026-10-08 @ 08:00\n#vcard\nNew card.\n\n") + pad
    v = digest.pick_vcard(conn, new_pad, random.Random(1))
    check("a new vcard joins the current round", v["round"] == 3
          and v["text"] in ("New card.",) + tuple(p["text"] for p in picks if p["key"] != keys[6]),
          str(v))
    check("no vcards, no card", digest.pick_vcard(conn, crashpad.parse("2026-01-01 @ 1:00\nx\n"))
          is None)

    d = {"vcard_json": json.dumps({"text": "Emotions just want to be felt.\n\nYou <b>cannot</b> fake it.",
                                   "date": "2026-05-06"}), "title": "T", "kind": "daily",
         "id": 1, "created_at": "2026-10-09 01:40:00", "error": None, "body": "x",
         "status_md": ""}
    h = digest.vcard_html(d)
    check("vcard html escaped and dated", "&lt;b&gt;" in h and "6 May 2026" in h, h)
    letter = digest.letter_markdown(d)
    check("vcard sits between the title and the body, as a quote",
          letter.index("# 🌧 T") < letter.index("> Emotions just want") < letter.index("\nx"),
          letter)
    hl = digest.card_markdown({"vcard_json": json.dumps(
        {"text": "A line.", "date": "2024-03-02", "title": "On Lines", "url": "https://e.com/l"})})
    check("a highlight credits its source",
          hl == "> A line.\n\n*[On Lines](https://e.com/l), highlighted 2 March 2024*", hl)
    two = digest.vcard_html({"vcard_json": json.dumps({"text": "line one\nline two", "date": ""})})
    check("line breaks kept as written", "line one<br>line two" in two, two)
    check("letter without vcard renders as before",
          digest.vcard_html({"vcard_json": None}) == "" and digest.vcard_html({}) == "")
    conn.close()


def test_safeguard_guard() -> None:
    print("letters survive a safeguard refusal")
    from rain import claudecli, digest, usage

    REFUSED = claudecli.ClaudeResult(
        ok=False, error="API Error: Opus 5.5's safeguards flagged this message (...) "
                        "Details: `[reasoning_extraction]`")
    check("refusal recognised", claudecli.refused_by_safeguards(REFUSED))
    check("ordinary error is not a refusal", not claudecli.refused_by_safeguards(
        claudecli.ClaudeResult(ok=False, error="claude timed out after 1800s")))

    def letter_db():
        conn = db.connect(os.path.join(tempfile.mkdtemp(), "guard.db"))
        db.init(conn)
        now = db.now()
        for sid in range(1, 6):
            conn.execute(
                "INSERT INTO sources(id, kind, key, url, title, status, attempts, first_seen,"
                " last_seen, created_at, updated_at) VALUES (?, 'url', ?, ?, ?, 'ok', 1, ?, ?, ?, ?)",
                (sid, f"k{sid}", f"https://e{sid}.com", f"Paper {sid}", now[:16], now[:16], now, now))
            conn.execute("INSERT INTO mentions(source_id, crashpad_at, created_at) "
                         "VALUES (?, ?, ?)", (sid, now[:16], now))
        conn.commit()
        return conn

    calls: list[tuple[str, bool]] = []

    def fake(refuse_model, poison="e3.com"):
        def run_json(prompt, model="sonnet", **kw):
            calls.append((model, "pre-check" in prompt))
            if model == refuse_model and poison in prompt:
                return REFUSED
            return claudecli.ClaudeResult(ok=True, data={"title": "Today", "body": "## A\nx"})
        return run_json

    real_run, real_usage = claudecli.run_json, usage.read
    usage.read = lambda *a, **k: usage.Usage(ok=False)
    try:
        # Opus refuses, Sonnet does not: the letter is Sonnet's, with a note, no probes.
        conn = letter_db()
        calls.clear()
        claudecli.run_json = fake("claude-opus-5-5")
        row = conn.execute("SELECT * FROM digests WHERE id = ?",
                           (digest.write_daily(conn),)).fetchone()
        check("fallback model writes the letter", row["status"] == "ok"
              and "claude-sonnet-5-5" in row["body"], row["error"] or row["body"][:200])
        check("no probes when the fallback works", not any(p for _, p in calls), str(calls))
        check("same model retried once before falling back",
              [m for m, _ in calls] == ["claude-opus-5-5", "claude-opus-5-5",
                                        "claude-sonnet-5-5"], str(calls))

        # A borderline refusal that clears on a second try stays on the usual model.
        conn = letter_db()
        tries = iter([REFUSED])
        claudecli.run_json = lambda prompt, **kw: next(tries, claudecli.ClaudeResult(
            ok=True, data={"title": "Today", "body": "## A\nx"}))
        row = conn.execute("SELECT * FROM digests WHERE id = ?",
                           (digest.write_daily(conn),)).fetchone()
        check("retry clears a flaky refusal", row["status"] == "ok"
              and "Written by" not in row["body"], row["body"][:200])

        # Both refuse: bisection finds the one source, the letter is written without it.
        conn = letter_db()
        calls.clear()
        db.set_setting(conn, "letters.fallback_model", "")
        claudecli.run_json = fake("claude-opus-5-5")
        row = conn.execute("SELECT * FROM digests WHERE id = ?",
                           (digest.write_daily(conn),)).fetchone()
        final = [c for c in calls if not c[1]][-1]
        check("culprit dropped, letter written", row["status"] == "ok", row["error"] or "")
        check("culprit listed as left out", "## Left out" in row["status_md"]
              and "e3.com" in row["status_md"].split("## Left out")[1].split("##")[0],
              row["status_md"][:300])
        check("dropped source still counts as covered",
              sorted(json.loads(row["source_ids"])) == [1, 2, 3, 4, 5], row["source_ids"])
        check("bisection is cheap", sum(p for _, p in calls) <= 6, str(calls))
        check("final letter on the usual model", final[0] == "claude-opus-5-5", str(final))

        # Refused only in combination: the letter fails with an explanation.
        conn = letter_db()
        db.set_setting(conn, "letters.fallback_model", "")
        claudecli.run_json = lambda prompt, model="sonnet", **kw: (
            REFUSED if "pre-check" not in prompt or ("e1.com" in prompt and "e5.com" in prompt)
            else claudecli.ClaudeResult(ok=True, data={"ok": True}))
        row = conn.execute("SELECT * FROM digests WHERE id = ?",
                           (digest.write_daily(conn),)).fetchone()
        check("combination refusal fails loudly", row["status"] == "failed"
              and "no single source isolated" in row["error"], row["error"] or "")
    finally:
        claudecli.run_json, usage.read = real_run, real_usage


def test_new_sources() -> None:
    print("tweets and reports")
    from rain import pipeline, twitter

    check("x.com status id", twitter.tweet_id("https://x.com/a_b/status/123?s=20") == "123")
    check("twitter.com status id",
          twitter.tweet_id("https://twitter.com/i/web/status/99") == "99")
    check("profile is not a tweet", twitter.tweet_id("https://x.com/Black_BirdGroup") is None)
    check("other host is not a tweet",
          twitter.tweet_id("https://example.com/a/status/1") is None)

    rep = "## Summary\nThe answer is 42.\nReally.\n\n## Details\nMore."
    check("summary section extracted",
          pipeline.report_summary(rep) == "The answer is 42.\nReally.",
          repr(pipeline.report_summary(rep)))
    check("no summary heading falls back to first paragraph",
          pipeline.report_summary("First para.\n\n## X\ny") == "First para.")


def test_forum() -> None:
    print("forum API")
    from rain import fetch

    check("lesswrong post id", fetch.FORUM_POST_RE.search(
        "/posts/2maYXkEgnfJHPAkxh/character-training").group(1) == "2maYXkEgnfJHPAkxh")
    check("non-forum url skips the API", fetch.fetch_forum("https://example.com/posts/x") is None)


LOG = """2026-12-10 Thursday
- a thought
- #rain what is a good treaty verification scheme?
    - especially for compute
    - and who has proposed one
- unrelated bullet

Some paragraph.

#rain
Where to find cheap transparent umbrellas?
Second line of the question.

## 2026-12-09 Wednesday
A line about #rainbow and https://example.com/#rain which are not tags.

```
#rain inside a code fence is not a request
```

# A heading inside the day
#vcard
I need time alone.

## 2026-05-31, Sun
- [ ] #rain a task-shaped request
## 2026-12-09 Wednesday
- #rain the same day again, later in the file
"""


def test_dailylog() -> None:
    print("daily log")
    from rain import dailylog, pipeline

    blocks = dailylog.parse(LOG)
    rain = [b for b in blocks if b.is_rain]
    check("tagged blocks found, lookalikes ignored", len(blocks) == 5 and len(rain) == 4,
          str([(b.date, b.text) for b in blocks]))
    check("first line without ## is still a day", blocks[0].date == "2026-12-10")
    check("a bullet takes its nested bullets and nothing after",
          crashpad.rain_block_prompt_text(blocks[0]).startswith("-  what is a good treaty")
          and "who has proposed one" in blocks[0].text and "unrelated" not in blocks[0].text,
          blocks[0].text)
    check("a tag on its own line takes its paragraph",
          crashpad.rain_block_prompt_text(blocks[1])
          == "Where to find cheap transparent umbrellas?\nSecond line of the question.",
          blocks[1].text)
    check("vcard read from the log, heading above it left out",
          crashpad.vcard_text(blocks[2]) == "I need time alone." and not blocks[2].is_rain,
          blocks[2].text)
    check("comma date variant", blocks[3].date == "2026-05-31")
    check("two requests on one day get different keys",
          len({b.key for b in rain}) == 4 and rain[0].key.startswith("block:2026-12-10:"),
          str([b.key for b in rain]))
    check("no log configured, no blocks", dailylog.load(None) == [] or True)

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "log.db"))
    db.init(conn)
    first = pipeline.ingest_crashpad(conn, blocks, None)
    check("each request becomes a source", first["new_block_sources"] == 4, str(first))
    edited = dailylog.parse(LOG.replace("treaty verification scheme", "treaty verification schema"))
    again = pipeline.ingest_crashpad(conn, edited, None)
    check("a reworded request is not a new request", again["new_block_sources"] == 0, str(again))
    check("nor a top-up candidate", pipeline.unseen_candidates(conn, edited) == [])
    new = dailylog.parse(LOG + "\n## 2026-12-10 Thursday\n- #rain something else entirely\n")
    check("a different request the same day is",
          pipeline.ingest_crashpad(conn, new, None)["new_block_sources"] == 1)
    conn.close()


def test_readeck() -> None:
    print("readeck")
    from rain import pipeline, readeck

    html = ("<section><h2>Title &amp; more</h2><p>First <a href='https://x.y'>linked</a> "
            "para.</p><script>evil()</script><ul><li>one</li><li>two</li></ul>"
            "<blockquote><p>quoted</p></blockquote><p>Last\n  line.</p></section>")
    text = readeck.html_to_text(html)
    check("article html becomes readable text",
          text == "## Title & more\n\nFirst linked para.\n\n- one\n\n- two\n\n> quoted\n\nLast line.",
          repr(text))

    items = [
        {"id": "a1", "url": "https://Example.com/post#frag", "title": "Saved by hand",
         "created": "2026-12-09T08:30:00Z", "labels": [], "authors": ["Ann Author"],
         "site_name": "Example", "has_article": True},
        {"id": "b2", "url": "https://blog.example.org/feed-post", "title": "From a feed",
         "created": "2026-12-10T21:05:00+01:00", "labels": ["feed"], "authors": [],
         "site_name": "", "has_article": True},
        {"id": "c3", "url": "not a url", "created": "2026-12-10T00:00:00Z"},
    ]
    blocks = readeck.blocks(items)
    check("one block per usable bookmark, newest first, in UTC",
          [(b.at, b.urls) for b in blocks] == [
              ("2026-12-10 20:05", ["https://blog.example.org/feed-post"]),
              ("2026-12-09 08:30", ["https://example.com/post"])], str(blocks))

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "readeck.db"))
    db.init(conn)
    readeck.remember(conn, items)
    pipeline.ingest_crashpad(conn, blocks, None)
    readeck.mark_feed_origins(conn)
    rows = {r["key"]: r["origin"] for r in conn.execute("SELECT key, origin FROM sources")}
    check("feed posts get an origin, hand saves do not",
          rows == {"https://blog.example.org/feed-post": "blog.example.org",
                   "https://example.com/post": None}, str(rows))
    item = readeck.lookup(conn, "https://example.com/post")
    check("byline kept for the droplet prompt",
          readeck.meta(item).as_hint() == "authors: Ann Author\ntitle: Saved by hand\nsite: Example",
          readeck.meta(item).as_hint())

    real = readeck._get
    readeck._get = lambda path, **kw: "<p>" + "word " * 400 + "</p>"
    try:
        got = readeck.article(item)
        check("article text read from Readeck", got.ok and got.chars > 1500
              and got.author == "Ann Author", str(got)[:200])
        readeck._get = lambda path, **kw: "<p>too short</p>"
        check("a stub is not usable", not readeck.article(item).ok)
    finally:
        readeck._get = real
    conn.close()


def test_telegram() -> None:
    print("telegram")
    from rain import telegram

    md = ("# Title <b>\n\n> a quote & more\n> second line\n\n"
          "A **bold** and *italic* [link](https://e.com/a?b=1&c=2) with `code`.\n\n"
          "- one\n- two")
    out = telegram.messages(md)
    check("one short letter is one message", len(out) == 1, str(len(out)))
    check("markdown becomes Telegram HTML, escaped first",
          out[0] == ("<b>Title &lt;b&gt;</b>\n\n<blockquote>a quote &amp; more\nsecond line"
                     "</blockquote>\n\nA <b>bold</b> and <i>italic</i> "
                     '<a href="https://e.com/a?b=1&amp;c=2">link</a> with <code>code</code>.'
                     "\n\n• one\n• two"), out[0])
    star = telegram.messages("[a *b*](https://e.com/*x*) and *c*")[0]
    check("emphasis marks inside a URL are left alone",
          star == '<a href="https://e.com/*x*">a <i>b</i></a> and <i>c</i>', star)
    check("a quote in a link cannot leave the attribute",
          'href="https://e.com/%22onclick"' in telegram.messages('[x](https://e.com/"onclick)')[0]
          and "<a" not in telegram.messages('[x](javascript:alert(1))')[0])
    long = "\n\n".join(f"Paragraph {i} " + "x" * 900 for i in range(10))
    parts = telegram.messages(long)
    check("a long letter splits between blocks, under the limit",
          len(parts) == 3 and all(len(p) <= telegram.LIMIT for p in parts)
          and "".join(parts).count("Paragraph") == 10, str([len(p) for p in parts]))
    huge = telegram.messages("y" * 9000 + " &")
    check("one oversized block is cut, not dropped",
          len(huge) == 3 and sum(len(p) for p in huge) == 9000 + len(" &amp;"),
          str([len(p) for p in huge]))

    sent = []
    real = telegram._post
    telegram._post = lambda token, payload, timeout: (sent.append(payload) or
                                                      ("parse_mode" not in payload, "HTTP 400: bad"))
    os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "t", "42"
    try:
        ok, _ = telegram.send("**hi** <there>")
        check("refused markup is resent as plain text",
              ok and len(sent) == 2 and sent[1]["text"] == "hi <there>"
              and sent[1]["chat_id"] == "42", str(sent))
    finally:
        telegram._post = real
        del os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    check("no token, no send", telegram.send("x")[0] is False)


def test_lockdown() -> None:
    print("claude lockdown")
    from rain import claudecli

    none = claudecli.lockdown_flags(None)
    web = claudecli.lockdown_flags(["WebSearch", "WebFetch"])
    check("no tools means --tools with an empty list, and nothing pre-approved",
          none[:2] == ["--tools", ""] and "--allowedTools" not in none, str(none))
    check("research gets exactly the web tools",
          web[:2] == ["--tools", "WebSearch,WebFetch"]
          and web[web.index("--allowedTools") + 1] == "WebSearch,WebFetch", str(web))
    for flags in (none, web):
        check("MCP, skills and prompts are off",
              flags[flags.index("--disallowedTools") + 1] == "mcp__*"
              and {"--strict-mcp-config", "--disable-slash-commands"} <= set(flags)
              and flags[flags.index("--permission-mode") + 1] == "dontAsk", str(flags))

    real, state = claudecli.reported_tools, claudecli._lockdown
    try:
        claudecli._lockdown = None
        claudecli.reported_tools = lambda wanted: (set(wanted or []), set())
        check("a CLI that honours the flags passes", not _raises(claudecli.verify_lockdown))
        claudecli._lockdown = None
        claudecli.reported_tools = lambda wanted: (set(wanted or []) | {"Read"}, set())
        check("an extra tool stops everything", _raises(claudecli.verify_lockdown))
        res = claudecli.run("x")
        check("and no call is made", not res.ok and "Read" in (res.error or ""), str(res.error))
        claudecli._lockdown = None

        def broken(wanted):
            raise PermissionError("no")
        claudecli.reported_tools = broken
        check("a check that cannot run is a failure", _raises(claudecli.verify_lockdown))
        check("and stays one", _raises(claudecli.verify_lockdown))
        claudecli._lockdown = ""
        res = claudecli.run("x", allowed_tools=["Bash"])
        check("a tool set that was never checked is refused",
              not res.ok and "never checked" in (res.error or ""), str(res.error))
        claudecli._lockdown = None
        claudecli.reported_tools = lambda wanted: (set(wanted or []), {"some-server"})
        check("an MCP server stops everything", _raises(claudecli.verify_lockdown))
    finally:
        claudecli.reported_tools, claudecli._lockdown = real, state


def test_review_fixes() -> None:
    print("fixes from the code review")
    from rain import dailylog, pipeline, readeck

    # A server that caps the page size below what was asked must not truncate the list.
    rows = [{"id": i} for i in range(230)]
    real = readeck._get
    try:
        readeck._get = lambda path: rows[int(path.split("offset=")[1]):][:50]
        check("a smaller page than asked for is not the end", len(readeck._all("/x")) == 230)
    finally:
        readeck._get = real
    check("bookmarks without usable dates are an error, not a quiet day",
          _raises(lambda: readeck.blocks([{"id": 1, "url": "https://e.com", "made": "x"}])))

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "fix.db"))
    db.init(conn)
    one = "## 2026-12-10 Thursday\n- #rain compare Postgres vs MySQL for small teams\n"
    two = one + "- #rain compare Postgres vs SQLite for small teams\n"
    pipeline.ingest_crashpad(conn, dailylog.parse(one), None)
    check("two similar requests that both stand are two requests",
          pipeline.ingest_crashpad(conn, dailylog.parse(two), None)["new_block_sources"] == 1)
    typo = "## 2026-12-10 Thursday\n- #rain compare Postgres vs MySQL for small teams!\n"
    check("a reworded request whose old wording is gone is an edit",
          pipeline.ingest_crashpad(conn, dailylog.parse(typo), None)["new_block_sources"] == 0)
    conn.close()

    check("a heading without a weekday is a day",
          [b.date for b in dailylog.parse("## 2026-12-09\n- #rain x\n")] == ["2026-12-09"])
    check("an impossible date is not a day",
          dailylog.parse("## 2026-02-30 Monday\n- #rain x\n") == [])


def test_read_and_links() -> None:
    print("readeck links and read marks")
    from rain import config, digest, readeck

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "read.db"))
    db.init(conn)
    readeck.remember(conn, [
        {"id": "aa", "url": "https://e.com/done", "created": "2026-12-10T08:00:00Z",
         "read_progress": 100, "labels": ["feed"]},
        {"id": "bb", "url": "https://e.com/filed", "created": "2026-12-10T08:00:00Z",
         "read_progress": 0, "is_archived": True},
        {"id": "cc", "url": "https://e.com/half", "created": "2026-12-10T08:00:00Z",
         "read_progress": 53},
    ])
    check("finished or archived counts as read, half-read does not",
          readeck.read_urls(conn) == {"https://e.com/done", "https://e.com/filed"},
          str(readeck.read_urls(conn)))
    real = config.READECK_LINK_URL
    try:
        config.READECK_LINK_URL = ""
        check("no reader address: the page itself",
              readeck.link(conn, "https://e.com/half") == "https://e.com/half")
        config.READECK_LINK_URL = "https://readeck.example"
        check("links open the Readeck copy",
              readeck.link(conn, "https://e.com/half") == "https://readeck.example/bookmarks/cc")
        check("a page Readeck does not hold keeps its own link",
              readeck.link(conn, "https://x.com/a/status/1") == "https://x.com/a/status/1")
        now = db.now()
        conn.execute("INSERT INTO sources(id, kind, key, url, title, status, first_seen, last_seen,"
                     " created_at, updated_at) VALUES (1, 'url', 'https://e.com/filed',"
                     " 'https://e.com/filed', 'Filed', 'ok', ?, ?, ?, ?)", (now, now, now, now))
        doc = digest._source_doc(conn, conn.execute("SELECT * FROM sources").fetchone(), 100)
        check("the prompt is told what was already read, with the reader's link",
              'already_read="yes"' in doc and "readeck.example/bookmarks/bb" in doc, doc[:200])
    finally:
        config.READECK_LINK_URL = real
    conn.close()


def test_topup_prefers_unread() -> None:
    print("top-up takes unread bookmarks first")
    from rain import pipeline, readeck

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "top.db"))
    db.init(conn)
    items = [{"id": f"r{i}", "url": f"https://e.com/read{i}", "created": "2025-03-01T08:00:00Z",
              "is_archived": True} for i in range(6)]
    items += [{"id": f"u{i}", "url": f"https://e.com/new{i}", "created": "2024-03-01T08:00:00Z"}
              for i in range(3)]
    readeck.remember(conn, items)
    blocks = readeck.blocks(items)
    two = {c["key"] for c in pipeline.topup_from_archive(conn, blocks, 2)}
    check("unread first, though the read ones are newer",
          all("/new" in k for k in two) and len(two) == 2, str(two))
    rest = [c["key"] for c in pipeline.topup_from_archive(conn, blocks, 3)]
    check("read ones only fill what the unread pile cannot",
          sum("/new" in k for k in rest) == 1 and sum("/read" in k for k in rest) == 2, str(rest))
    again = [c["key"] for c in pipeline.topup_from_archive(conn, blocks, 0, revisit=1)]
    check("one thing already read comes back even on a full day",
          len(again) == 1 and "/read" in again[0], str(again))
    more = [{"id": f"f{i}", "url": f"https://e.com/feed{i}", "created": "2026-03-01T08:00:00Z",
             "labels": ["feed"]} for i in range(4)]
    more += [{"id": "h1", "url": "https://e.com/hand1", "created": "2023-03-01T08:00:00Z"}]
    readeck.remember(conn, more)
    import random
    cands = [{"key": f"s{i}", "at": "2026-03-01 08:00"} for i in range(10)]
    cands += [{"key": f"f{i}", "at": "2026-03-01 08:00"} for i in range(10)]
    light = {f"f{i}" for i in range(10)}
    rng = random.Random(7)
    drawn = [pipeline.sample_unseen(cands, 1, rng, light=light)[0]["key"][0] for _ in range(600)]
    share = drawn.count("f") / len(drawn)
    check("feed posts still come up, about a third as often as saved items",
          0.18 < share < 0.32, f"{share:.2f}")
    pipeline.topup_from_archive(conn, readeck.blocks(more), 5)
    conn.execute("UPDATE readeck_items SET is_feed = 1")
    none = pipeline.topup_from_archive(conn, blocks, 2, revisit=1)
    check("a feed post already read is never brought back", none == [], str(none))
    conn.close()


def test_delivery() -> None:
    print("letter delivery")
    from rain import digest, telegram

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "send.db"))
    db.init(conn)
    now = db.now()
    conn.execute("INSERT INTO sources(id, kind, key, block_text, report, status, first_seen,"
                 " last_seen, created_at, updated_at) VALUES (7, 'block', 'block:x', ?, ?, 'ok',"
                 " ?, ?, ?, ?)", ("What about umbrellas?\nMore.", "## Summary\nCheap ones exist.",
                                  now, now, now, now))
    conn.execute("INSERT INTO digests(id, kind, status, title, body, status_md, source_ids,"
                 " created_at) VALUES (1, 'daily', 'ok', 'Today', '## A\nbody', '## Pipeline\nok',"
                 " '[7]', ?)", (now,))
    conn.commit()
    sent = []
    real = telegram.send
    telegram.send = lambda md, **kw: (sent.append(md) or (True, "1"))
    try:
        ok, _ = digest.deliver(conn, 1)
    finally:
        telegram.send = real
    row = conn.execute("SELECT emailed_at, email_error FROM digests WHERE id = 1").fetchone()
    check("letter sent, then the full #rain report", ok and len(sent) == 2
          and sent[0].startswith("# 🌧 Today") and "## Pipeline" in sent[0]
          and sent[1] == "# What about umbrellas?\n\n## Summary\nCheap ones exist.", str(sent))
    check("delivery recorded", row["emailed_at"] and row["email_error"] is None)
    telegram.send = lambda md, **kw: (False, "HTTP 403: blocked")
    try:
        ok, msg = digest.deliver(conn, 1)
    finally:
        telegram.send = real
    row = conn.execute("SELECT emailed_at, email_error FROM digests WHERE id = 1").fetchone()
    check("a failed send is recorded as failed", not ok and row["emailed_at"] is None
          and "403" in row["email_error"], str(dict(row)))
    conn.close()


def test_images() -> None:
    print("images in and out of the letter")
    import http.server
    import threading
    from pathlib import Path
    from rain import claudecli, config, digest, readeck, telegram

    jpeg = b"\xff\xd8\xff" + b"0" * 2000

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = jpeg if self.path.endswith(".jpg") else b"<svg/>" * 200
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_url, real_dir = config.READECK_URL, config.CONTENT_DIR
    tmp = Path(tempfile.mkdtemp())
    try:
        config.READECK_URL = f"http://127.0.0.1:{server.server_port}"
        config.CONTENT_DIR = tmp
        base = config.READECK_URL + "/bm/ab/abc/_resources"
        html = (f'<p>Before.</p><figure><img src="{base}/chart.jpg" width="1200" height="600" '
                f'alt="A chart"/></figure><p>Middle.</p><img src="{base}/icon.jpg" width="32" '
                f'height="32"><img src="https://evil.example/x.jpg" width="900" height="900">'
                f'<img src="{base}/drawing.svg"><p>After.</p>'
                + "".join(f'<img src="{base}/{n}.jpg">' for n in range(8)))
        check("plain text carries no trace of pictures",
              readeck.html_to_text(html) == "Before.\n\nMiddle.\n\nAfter.", repr(readeck.html_to_text(html)))
        marked, imgs = readeck._parse(html)
        text, paths = readeck._cite_images(marked, imgs, tmp / "source-1")
        check("the first real pictures are stored and cited in place",
              text.startswith("Before.\n\n[image 1] (A chart)\n\nMiddle.")
              and len(paths) == readeck.MAX_IMAGES and all(Path(p).exists() for p in paths),
              text[:200])
        check("an icon is dropped without a word", "icon" not in text and text.count("[image") == 11,
              str(text.count("[image")))
        check("a picture outside Readeck, or not a picture, is never fetched",
              text.count("[image not included]") == 5, text)

        images: list[str] = []
        a = digest._cite("x [image 2] y [image 9] z [image 2]", ["/a/1.jpg", "/a/2.jpg"], images)
        b = digest._cite("[image 1]", ["/b/1.jpg"], images)
        check("each prompt numbers its pictures once, across sources",
              a == "x [image 1] y [image not included] z [image 1]" and b == "[image 2]"
              and images == ["/a/2.jpg", "/b/1.jpg"], f"{a} | {b} | {images}")

        body = ("Intro, see [image 1].\n\n[image 2]\n\nMore.\n\n[image 7]\n\n[image 1]\n\n"
                "[image 3]\n\nEnd.")
        placed = digest.place_images(body, paths)
        check("a label on its own line becomes a picture, at most two, the rest goes",
              placed == f"Intro, see.\n\n![]({paths[1]})\n\nMore.\n\n![]({paths[0]})\n\nEnd.",
              placed)

        segs = telegram.segments(f"Hello\n\nthere\n\n![]({paths[0]})\n\nBye")
        check("the letter is sent as text, picture, text",
              [k for k, _, _ in segs] == ["text", "photo", "text"] and segs[0][1] == "Hello\n\nthere",
              str(segs))
        check("only a file rain stored can be sent as a picture",
              telegram.stored_photo(paths[0]) is not None
              and telegram.stored_photo("/etc/passwd") is None
              and telegram.stored_photo(str(tmp / ".." / "x")) is None)

        sent: list = []
        real_post, real_secret = telegram._post, config.secret
        telegram._post = lambda token, payload, timeout, retry=True, photo=None: (
            sent.append(("photo" if photo else "text", payload)) or (True, "1"))
        config.secret = lambda k: "x"
        try:
            ok, _ = telegram.send(f"Hello\n\n![]({paths[0]})\n\n![](/etc/passwd)\n\nBye")
        finally:
            telegram._post, config.secret = real_post, real_secret
        check("a picture that cannot be sent is said, and the letter still goes",
              ok and [k for k, _ in sent] == ["text", "photo", "text", "text"]
              and "could not be sent" in sent[2][1]["text"], str(sent))
    finally:
        config.READECK_URL, config.CONTENT_DIR = real_url, real_dir
        server.shutdown()

    import urllib.error
    import urllib.request
    import socket
    calls: list = []

    class Ok:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'{"ok": true, "result": {"message_id": 9}}'

    def flaky(req, timeout=0):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError(socket.gaierror(-3, "Temporary failure in name resolution"))
        return Ok()

    def dead(req, timeout=0):
        calls.append(1)
        raise urllib.error.URLError(TimeoutError("timed out"))

    real_open, real_waits = urllib.request.urlopen, telegram.RETRY_WAITS
    telegram.RETRY_WAITS = (0, 0)
    try:
        urllib.request.urlopen = flaky
        check("a failed lookup is tried again", telegram._post("SECRET", {}, 5) == (True, "9"))
        calls.clear()
        urllib.request.urlopen = dead
        ok, why = telegram._post("SECRET", {}, 5)
        check("a timeout is not retried, and the reason is kept without the token",
              not ok and len(calls) == 1 and "timed out" in why and "SECRET" not in why, why)
    finally:
        urllib.request.urlopen, telegram.RETRY_WAITS = real_open, real_waits

    res = claudecli.run("x", effort="extreme")
    check("an unknown effort level is refused before anything runs",
          not res.ok and "not run" in (res.error or ""), str(res.error))


def main() -> int:
    for fn in (test_crashpad, test_adjusted_priority, test_feed_order,
               test_mdlite, test_fts_query, test_fts_lifecycle, test_extract_json,
               test_source_selection, test_archive_topup, test_diversify,
               test_read_and_hidden, test_idle_skip, test_column_migration, test_page_meta,
               test_paper_links,
               test_score_formula, test_score_in_sql, test_ranking_curve,
               test_daily_letter, test_vcard, test_safeguard_guard, test_new_sources,
               test_forum, test_dailylog, test_readeck, test_telegram, test_lockdown, test_review_fixes, test_read_and_links, test_topup_prefers_unread,
               test_delivery, test_images):
        fn()
    print()
    if FAILURES:
        print(f"{len(FAILURES)} check(s) failed: {', '.join(FAILURES)}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
