"""Droplet scoring and feed assembly.

Two ideas:

* `adj_priority` normalises the model's raw 1-10 priority by the droplet's rank within
  its source, so that a source with few droplets does not have its tail buried. It runs
  from 10 for the top droplet down to 1 for the last droplet of a source with 10 or more
  droplets; a source with fewer droplets stops short of the floor (a 4-droplet source
  spans 10 → 7), which lifts the tails of small sources.

* The feed weight is S / (T + 2)^g, where S is that adjusted priority, T is the age in
  hours since the droplet was *written*, and g is the gravity exponent (default 1.8).
  Priority and age interact multiplicatively, so a high-priority droplet outranks a
  fresher low-priority one for a while and then falls behind it, rather than holding a
  fixed head start forever. Raising g makes the feed favour recency.

  Age is the droplet's own `created_at`, not the crashpad date of its source. The feed
  ranks by when something became new *to you*, so an article saved two years ago and
  only now read by rain arrives at the top rather than buried under its own age. The
  card still shows the crashpad date, which is where the provenance belongs.

  One consequence: reprocessing a source replaces its droplets, which resets their
  created_at — a retried source returns to the top of the feed.
"""
from __future__ import annotations

import heapq
import sqlite3
from collections import defaultdict

FULL_SPREAD = 10  # droplet count at which a source spans the whole 10 → 1 range


def adjusted_priority(rank: int, n_droplets: int) -> float:
    """rank is 1-based, 1 = highest raw priority within the source."""
    if n_droplets <= 1:
        return 10.0
    span = max(FULL_SPREAD - 1, n_droplets - 1)
    return round(10.0 - 9.0 * (rank - 1) / span, 4)


def recompute_source(conn: sqlite3.Connection, source_id: int) -> None:
    """Assign rank_in_source and adj_priority for every droplet of a source."""
    rows = conn.execute(
        "SELECT id FROM droplets WHERE source_id = ? ORDER BY priority DESC, id ASC",
        (source_id,),
    ).fetchall()
    n = len(rows)
    for i, row in enumerate(rows, start=1):
        conn.execute(
            "UPDATE droplets SET rank_in_source = ?, adj_priority = ? WHERE id = ?",
            (i, adjusted_priority(i, n), row["id"]),
        )
    conn.commit()


def recompute_all(conn: sqlite3.Connection) -> int:
    ids = [r["source_id"] for r in conn.execute("SELECT DISTINCT source_id FROM droplets")]
    for sid in ids:
        recompute_source(conn, sid)
    return len(ids)


DEFAULT_GRAVITY = 1.8


def gravity(conn: sqlite3.Connection) -> float:
    from . import db

    return db.get_float(conn, "rank.gravity", DEFAULT_GRAVITY)


def score(adj_priority: float, age_hours: float, g: float = DEFAULT_GRAVITY) -> float:
    """S / (T + 2)^g — the same function SQL uses, for charts and tests."""
    from . import db

    return db._score(adj_priority, age_hours, g)


DEFAULT_SOURCE_FATIGUE = 0.3
DEFAULT_DAY_FATIGUE = 0.6

# Mixing only ever matters for the part of the feed someone might actually scroll to.
# Past this many droplets the plain score order is kept, which bounds the cost of the
# pass no matter how large the corpus grows. Read and hidden droplets are already gone
# before this point, so the window always covers the top of what is *currently* eligible.
DIVERSIFY_WINDOW = 2000


def fatigue(conn: sqlite3.Connection) -> tuple[float, float]:
    from . import db

    return (
        db.get_float(conn, "rank.source_fatigue", DEFAULT_SOURCE_FATIGUE),
        db.get_float(conn, "rank.day_fatigue", DEFAULT_DAY_FATIGUE),
    )


def diversify(rows: list, source_fatigue: float, day_fatigue: float) -> list[tuple[int, float]]:
    """Re-rank scored droplets so the feed mixes sources and run-days.

    Straight score order clumps: every droplet of one source shares a timestamp, and
    every source processed in one run shares a day, so the feed comes out in solid
    blocks. This emits greedily by an *effective* score that decays each time something
    from the same group has already been shown:

        effective = score · source_fatigue^(shown from source) · day_fatigue^(shown from day)

    A strong source therefore comes back sooner than a weak one, rather than every
    source taking a rigid turn. Both factors at 1.0 leave the order untouched.

    `rows` must be ordered by descending score and carry id, source_id, day and score.
    Within one source the order never changes — fatigue depends only on counts, so the
    best remaining droplet of a source is always its highest-scoring one. That is what
    makes a heap over per-source heads correct, and avoids the O(n²) rescan of every
    remaining droplet that the greedy rule suggests on its face. Emitting a droplet
    devalues every source sharing its day, so entries do go stale and get re-filed;
    DIVERSIFY_WINDOW is what keeps that bounded on a large corpus.
    """
    if source_fatigue >= 1.0 and day_fatigue >= 1.0:
        return [(r["id"], r["score"]) for r in rows]

    head_rows, tail = rows[:DIVERSIFY_WINDOW], rows[DIVERSIFY_WINDOW:]
    queues: dict[int, list[tuple[int, float, str]]] = defaultdict(list)
    for r in head_rows:
        queues[r["source_id"]].append((r["id"], r["score"], r["day"]))
    head: dict[int, int] = {sid: 0 for sid in queues}
    shown_source: dict[int, int] = defaultdict(int)
    shown_day: dict[str, int] = defaultdict(int)

    def key(sid: int) -> tuple[float, int, int]:
        did, score, day = queues[sid][head[sid]]
        eff = (score * source_fatigue ** shown_source[sid]
               * day_fatigue ** shown_day[day])
        # Negated because heapq is a min-heap; -did keeps the SQL's tie-break, which
        # puts the newer droplet first when two effective scores land exactly equal.
        return (-eff, -did, sid)

    heap = [key(sid) for sid in queues]
    heapq.heapify(heap)
    out: list[tuple[int, float]] = []
    while heap:
        entry = heapq.heappop(heap)
        sid = entry[2]
        current = key(sid)
        # Stored keys are upper bounds: emitting a droplet only ever devalues others.
        # If this one has gone stale since it was pushed, re-file it and take the next.
        if current != entry:
            heapq.heappush(heap, current)
            continue
        did, _, day = queues[sid][head[sid]]  # noqa: F841 — day drives the count below
        out.append((did, -entry[0]))
        shown_source[sid] += 1
        shown_day[day] += 1
        head[sid] += 1
        if head[sid] < len(queues[sid]):
            heapq.heappush(heap, key(sid))
    out.extend((r["id"], r["score"]) for r in tail)
    return out


def scored_rows(conn: sqlite3.Connection, g: float | None = None) -> list[sqlite3.Row]:
    """Feed-eligible droplets with their raw score, best first."""
    return conn.execute(
        """
        SELECT d.id AS id, d.source_id AS source_id,
               substr(d.created_at, 1, 10) AS day,
               rain_score(d.adj_priority,
                          (julianday('now') - julianday(d.created_at)) * 24.0,
                          :g) AS score
        FROM droplets d
        JOIN sources s ON s.id = d.source_id
        LEFT JOIN reads r ON r.droplet_id = d.id
        WHERE s.hidden_at IS NULL AND r.droplet_id IS NULL
        ORDER BY score DESC, d.id DESC
        """,
        {"g": gravity(conn) if g is None else g},
    ).fetchall()


def base_order(conn: sqlite3.Connection, g: float | None = None,
               source_fatigue: float | None = None,
               day_fatigue: float | None = None) -> list[tuple[int, float]]:
    """Feed-eligible droplets as (id, score), best first, before manual reordering.

    Read droplets and droplets of hidden sources are dropped here, which is what keeps
    them out of the feed and out of "next from source" while leaving search untouched.
    The overrides let the observability page preview other parameters without saving.
    """
    sf, df = fatigue(conn)
    return diversify(scored_rows(conn, g),
                     sf if source_fatigue is None else source_fatigue,
                     df if day_fatigue is None else day_fatigue)


def feed_order(conn: sqlite3.Connection) -> list[int]:
    """Base order with persistent manual insertions applied."""
    base = base_order(conn)
    pins = conn.execute(
        "SELECT droplet_id, after_droplet_id FROM feed_order ORDER BY created_at, droplet_id"
    ).fetchall()
    if not pins:
        return [i for i, _ in base]

    # A pin must never put back something base_order left out: reading a droplet or
    # hiding its source has to win over an older manual placement.
    eligible = {did for did, _ in base}
    by_anchor: dict[int, list[int]] = {}
    pinned: set[int] = set()
    for p in pins:
        if p["droplet_id"] not in eligible:
            continue
        by_anchor.setdefault(p["after_droplet_id"], []).append(p["droplet_id"])
        pinned.add(p["droplet_id"])
    if not pinned:
        return [i for i, _ in base]

    out: list[int] = []
    emitted: set[int] = set()

    def emit(did: int) -> None:
        # Iterative walk so a long pin chain cannot blow the stack.
        stack = [did]
        while stack:
            current = stack.pop(0)
            if current in emitted:
                continue
            emitted.add(current)
            out.append(current)
            children = [c for c in by_anchor.get(current, []) if c not in emitted]
            stack = children + stack

    for did, _ in base:
        if did not in pinned:
            emit(did)
    # Any pin whose anchor vanished falls back to its natural position.
    for did, _ in base:
        if did not in emitted:
            out.append(did)
            emitted.add(did)
    return out


def next_from_source(conn: sqlite3.Connection, droplet_id: int) -> int | None:
    """The next unseen droplet of the same source, following the current feed order.

    Pinning it directly after `droplet_id` is persistent until the ranking changes.
    """
    row = conn.execute("SELECT source_id FROM droplets WHERE id = ?", (droplet_id,)).fetchone()
    if row is None:
        return None
    source_id = row["source_id"]
    order = feed_order(conn)
    try:
        pos = order.index(droplet_id)
    except ValueError:
        return None
    siblings = {
        r["id"]
        for r in conn.execute("SELECT id FROM droplets WHERE source_id = ?", (source_id,))
    }
    for did in order[pos + 1:]:
        if did in siblings:
            return did
    return None


def pin_after(conn: sqlite3.Connection, droplet_id: int, after_droplet_id: int) -> None:
    from . import db

    conn.execute(
        "INSERT INTO feed_order(droplet_id, after_droplet_id, created_at) VALUES (?, ?, ?) "
        "ON CONFLICT(droplet_id) DO UPDATE SET after_droplet_id = excluded.after_droplet_id, "
        "created_at = excluded.created_at",
        (droplet_id, after_droplet_id, db.now()),
    )
    conn.commit()


def reset_order(conn: sqlite3.Connection) -> int:
    n = conn.execute("SELECT COUNT(*) AS c FROM feed_order").fetchone()["c"]
    conn.execute("DELETE FROM feed_order")
    conn.commit()
    return int(n)
