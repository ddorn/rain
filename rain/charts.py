"""Server-rendered chart geometry for the settings page.

Everything is computed here and drawn as plain SVG in the template, so the settings
page needs no charting library and no client-side work.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta

W, H = 640, 150
PAD_L, PAD_R, PAD_T, PAD_B = 34, 8, 12, 22


def _nice_max(value: float) -> float:
    if value <= 0:
        return 1.0
    for step in (0.5, 1, 2, 5, 10, 20, 25, 50, 100, 200, 500, 1000, 2000, 5000):
        if value <= step:
            return float(step)
    return float(int(value * 1.2) + 1)


def _empty(title: str, unit: str = "") -> dict:
    return {"title": title, "unit": unit, "empty": True, "w": W, "h": H,
            "bars": [], "series": [], "ymax": 1, "yticks": []}


def grouped_bars(title: str, labels: list[str], series: list[dict], unit: str = "") -> dict:
    """series: [{name, color, values: [float]}]"""
    if not labels or not any(any(s["values"]) for s in series):
        return _empty(title, unit)
    ymax = _nice_max(max(max(s["values"]) for s in series))
    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B
    slot = plot_w / len(labels)
    n = len(series)
    bar_w = max(2.0, min(18.0, (slot * 0.7) / n))
    bars = []
    for i, label in enumerate(labels):
        group_x = PAD_L + slot * i + (slot - bar_w * n) / 2
        for j, s in enumerate(series):
            v = s["values"][i]
            h = 0 if ymax <= 0 else (v / ymax) * plot_h
            bars.append({
                "x": round(group_x + bar_w * j, 2),
                "y": round(PAD_T + plot_h - h, 2),
                "w": round(bar_w - 1, 2),
                "h": round(max(h, 0.8 if v else 0), 2),
                "color": s["color"],
                "title": f"{label} · {s['name']}: {v:g}{unit}",
            })
    return {
        "title": title, "unit": unit, "empty": False, "w": W, "h": H,
        "bars": bars, "series": [{"name": s["name"], "color": s["color"]} for s in series],
        "ymax": ymax,
        "yticks": _yticks(ymax, unit),
        "xlabels": _xlabels(labels, slot),
        "baseline": PAD_T + plot_h,
    }


def line_chart(title: str, labels: list[str], series: list[dict], unit: str = "") -> dict:
    if not labels or len(labels) < 2:
        return _empty(title, unit)
    ymax = _nice_max(max((max(s["values"]) for s in series), default=1))
    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B
    step = plot_w / max(1, len(labels) - 1)
    out_series = []
    for s in series:
        pts = []
        for i, v in enumerate(s["values"]):
            x = PAD_L + step * i
            y = PAD_T + plot_h - (v / ymax) * plot_h
            pts.append(f"{x:.1f},{y:.1f}")
        out_series.append({"name": s["name"], "color": s["color"], "points": " ".join(pts)})
    return {
        "title": title, "unit": unit, "empty": False, "w": W, "h": H,
        "bars": [], "series": out_series, "ymax": ymax,
        "yticks": _yticks(ymax, unit),
        "xlabels": _xlabels(labels, step, line=True),
        "baseline": PAD_T + plot_h,
    }


def _yticks(ymax: float, unit: str) -> list[dict]:
    plot_h = H - PAD_T - PAD_B
    ticks = []
    for frac in (0, 0.5, 1.0):
        ticks.append({
            "y": round(PAD_T + plot_h - frac * plot_h, 1),
            "label": f"{ymax * frac:g}{unit}",
        })
    return ticks


def _xlabels(labels: list[str], step: float, line: bool = False) -> list[dict]:
    # Thin the labels so they never collide on a phone screen.
    keep = max(1, len(labels) // 6)
    out = []
    for i, label in enumerate(labels):
        if i % keep and i != len(labels) - 1:
            continue
        x = PAD_L + step * i + (0 if line else step / 2)
        out.append({"x": round(x, 1), "label": label})
    return out


CURVE_PRIORITIES = (10, 7, 4, 1)
CURVE_COLORS = ("var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)")
CURVE_SAMPLES = 48


CURVE_SPAN_DAYS = 7


def ranking_curve(conn: sqlite3.Connection) -> dict:
    """Feed weight against age, one line per adjusted-priority level.

    S / (T + 2)^g spans several orders of magnitude over a week, so the y axis is
    logarithmic - on a linear axis every line would collapse onto the floor after the
    first day. The same geometry is recomputed in the browser as gravity changes.
    """
    from . import ranking

    g = ranking.gravity(conn)
    span_h = CURVE_SPAN_DAYS * 24
    plot_w = W - PAD_L - PAD_R
    plot_h = H - PAD_T - PAD_B

    # Log range is fixed by the best case (top priority, brand new) and the worst
    # (lowest priority, oldest), so every curve fits.
    hi = ranking.score(max(CURVE_PRIORITIES), 0.0, g)
    lo = ranking.score(min(CURVE_PRIORITIES), span_h, g)
    log_hi, log_lo = math.log10(hi), math.log10(lo)
    if log_hi - log_lo < 1e-9:
        log_hi, log_lo = log_hi + 0.5, log_lo - 0.5

    def y_for(value: float) -> float:
        frac = (math.log10(max(value, 1e-12)) - log_lo) / (log_hi - log_lo)
        return PAD_T + plot_h - max(0.0, min(1.0, frac)) * plot_h

    series = []
    for adj, color in zip(CURVE_PRIORITIES, CURVE_COLORS):
        points = []
        for i in range(CURVE_SAMPLES + 1):
            age_h = span_h * i / CURVE_SAMPLES
            x = PAD_L + plot_w * i / CURVE_SAMPLES
            points.append(f"{x:.1f},{y_for(ranking.score(adj, age_h, g)):.1f}")
        series.append({
            "name": f"priority {adj}", "color": color, "adj": adj,
            "points": " ".join(points),
        })

    return {
        "title": "Feed weight as a droplet ages",
        "unit": "", "empty": False, "w": W, "h": H, "bars": [],
        "series": series,
        "ymax": hi,
        "log": True,
        "yticks": [
            {"y": round(PAD_T + plot_h - f * plot_h, 1),
             "label": f"{10 ** (log_lo + f * (log_hi - log_lo)):.2g}"}
            for f in (0, 0.5, 1.0)
        ],
        "xlabels": [
            {"x": round(PAD_L + plot_w * d / CURVE_SPAN_DAYS, 1),
             "label": (f"{d}d" if d else "0")}
            for d in range(CURVE_SPAN_DAYS + 1)
        ],
        "baseline": PAD_T + plot_h,
        # Geometry for the live recompute in settings.js.
        "geom": {"padL": PAD_L, "padT": PAD_T, "plotW": plot_w, "plotH": plot_h,
                 "samples": CURVE_SAMPLES, "spanHours": span_h,
                 "spanDays": CURVE_SPAN_DAYS,
                 "priorities": list(CURVE_PRIORITIES)},
    }


def build(conn: sqlite3.Connection) -> dict:
    """All settings-page charts."""
    today = datetime.utcnow().date()
    days = [(today - timedelta(days=i)) for i in range(13, -1, -1)]
    day_keys = [d.strftime("%Y-%m-%d") for d in days]
    day_labels = [d.strftime("%-d/%-m") for d in days]

    # 1. What the job costs against the plan limits, per day.
    five = {k: 0.0 for k in day_keys}
    seven = {k: 0.0 for k in day_keys}
    for row in conn.execute(
        "SELECT started_at, stats FROM runs WHERE stats IS NOT NULL AND started_at >= ?",
        (day_keys[0],),
    ):
        key = row["started_at"][:10]
        if key not in five:
            continue
        try:
            stats = json.loads(row["stats"])
        except (json.JSONDecodeError, TypeError):
            continue
        five[key] += float(stats.get("five_hour_delta") or 0.0)
        seven[key] += float(stats.get("seven_day_delta") or 0.0)

    limits = grouped_bars(
        "Plan limit consumed by rain",
        day_labels,
        [
            {"name": "% of 5-hour limit", "color": "var(--c1)",
             "values": [round(max(0.0, five[k]), 2) for k in day_keys]},
            {"name": "% of weekly limit", "color": "var(--c2)",
             "values": [round(max(0.0, seven[k]), 2) for k in day_keys]},
        ],
        unit="%",
    )

    # 2. Absolute utilisation as observed over time.
    snaps = conn.execute(
        "SELECT ts, five_hour, seven_day FROM usage_snapshots "
        "WHERE ts >= ? ORDER BY ts", (day_keys[0],)
    ).fetchall()
    utilisation = line_chart(
        "Account utilisation when rain ran",
        [s["ts"][5:16] for s in snaps],
        [
            {"name": "5-hour", "color": "var(--c1)",
             "values": [float(s["five_hour"] or 0) for s in snaps]},
            {"name": "weekly", "color": "var(--c2)",
             "values": [float(s["seven_day"] or 0) for s in snaps]},
        ],
        unit="%",
    ) if len(snaps) >= 2 else _empty("Account utilisation when rain ran", "%")

    # 3 & 4. Job duration and droplet output per run.
    runs = conn.execute(
        "SELECT id, started_at, duration_s, stats FROM runs ORDER BY id DESC LIMIT 20"
    ).fetchall()
    runs = list(reversed(runs))
    run_labels = [r["started_at"][5:10] for r in runs]
    durations = [round((r["duration_s"] or 0) / 60.0, 2) for r in runs]
    droplets = []
    for r in runs:
        try:
            droplets.append(int((json.loads(r["stats"]) or {}).get("droplets") or 0))
        except (json.JSONDecodeError, TypeError):
            droplets.append(0)

    # 5. How much actually gets read, per day. Zero-filled so quiet days show
    # as gaps — this is also what the pipeline's idle-skip decides on.
    reads = {k: 0.0 for k in day_keys}
    for row in conn.execute(
        "SELECT substr(read_at, 1, 10) AS day, COUNT(*) AS c FROM reads "
        "WHERE read_at >= ? GROUP BY day", (day_keys[0],),
    ):
        if row["day"] in reads:
            reads[row["day"]] = float(row["c"])
    reads_chart = grouped_bars(
        "Droplets read per day",
        day_labels,
        [{"name": "read", "color": "var(--c2)", "values": [reads[k] for k in day_keys]}],
    )

    duration_chart = grouped_bars(
        "Run duration",
        run_labels,
        [{"name": "minutes", "color": "var(--c3)", "values": durations}],
        unit="m",
    )
    droplet_chart = grouped_bars(
        "Droplets generated",
        run_labels,
        [{"name": "droplets", "color": "var(--c4)", "values": [float(d) for d in droplets]}],
    )

    return {
        "limits": limits,
        "utilisation": utilisation,
        "duration": duration_chart,
        "droplets": droplet_chart,
        "reads": reads_chart,
        "ranking": ranking_curve(conn),
    }
