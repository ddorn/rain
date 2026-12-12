"""Command line entry point: `python -m rain.cli <command>`."""
from __future__ import annotations

import argparse
import fcntl
import getpass
import json
import sys
import urllib.request

from . import (claudecli, config, dailylog, db, digest, pipeline, ranking, readeck, telegram,
               usage)


def cmd_init(args) -> int:
    config.ensure_dirs()
    conn = db.connect()
    db.init(conn)
    print(f"initialised {config.DB_PATH}")
    return 0


def cmd_passwd(args) -> int:
    pw = args.password or getpass.getpass("New rain password: ")
    if not args.password:
        again = getpass.getpass("Repeat: ")
        if pw != again:
            print("passwords do not match", file=sys.stderr)
            return 1
    if len(pw) < 8:
        print("use at least 8 characters", file=sys.stderr)
        return 1
    config.write_secrets({"RAIN_PASSWORD_HASH": config.hash_password(pw)})
    print(f"password hash written to {config.SECRETS_PATH} (mode 0600)")
    return 0


def _ping(ok: bool) -> None:
    """Tell healthchecks.io how the daily run went. Never raises: monitoring must not
    turn a delivered letter into a failed unit."""
    if not config.HEALTHCHECK_URL:
        return
    try:
        urllib.request.urlopen(config.HEALTHCHECK_URL + ("" if ok else "/fail"), timeout=15)
    except OSError as exc:
        # The URL holds the ping key, so only the kind of error and any status are shown.
        print(f"healthcheck ping failed: {type(exc).__name__} {getattr(exc, 'code', '')}",
              file=sys.stderr)


def cmd_run(args) -> int:
    config.ensure_dirs()
    # Two runs at once would process the same sources twice and send two letters.
    lock = open(config.DATA / "run.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another rain run is in progress", file=sys.stderr)
        return 1
    result = pipeline.run(kind=args.kind, days=args.days, limit=args.limit)
    # The letter goes out after the daily run whatever happened in it: a failed or
    # stale pipeline is exactly what the status block at its foot is there to show.
    if args.kind == "daily" and not args.no_letters:
        conn = db.connect()
        try:
            result["letters"] = digest.after_run(conn, result.get("run_id"))
        except Exception as exc:  # the run itself already succeeded or failed on its own
            result["letters"] = {"error": f"{type(exc).__name__}: {exc}"}
            db.log(conn, result.get("run_id"), "error", f"letters: {exc}")
        finally:
            conn.close()
    print(json.dumps(result, indent=2, default=str))
    ok = result["status"] == "ok"
    if args.kind == "daily" and not args.no_letters:
        # The run counts as done only once Telegram has accepted the letter.
        letters = result.get("letters") or {}
        if "error" in letters:
            ok = False
        elif "daily" in letters:
            ok = ok and letters["daily_email"][0] and letters["daily_status"] != "failed"
        _ping(ok)
    return 0 if ok else 1


def cmd_letter(args) -> int:
    """Write a daily letter or an essay now, regardless of schedule."""
    conn = db.connect()
    db.init(conn)
    did = digest.write_essay(conn) if args.kind == "essay" else digest.write_daily(conn)
    row = conn.execute("SELECT id, status, title, error FROM digests WHERE id = ?",
                       (did,)).fetchone()
    print(json.dumps(dict(row), indent=2))
    # A failed daily letter still carries the pipeline status, so it is worth sending.
    if args.send and (args.kind == "daily" or row["status"] == "ok"):
        ok, msg = digest.deliver(conn, did)
        print(f"telegram: {'sent' if ok else 'FAILED'} ({msg})")
    else:
        print("\n" + digest.letter_markdown(row))
    return 0 if row["status"] != "failed" else 1


def cmd_redo(args) -> int:
    """Write the latest daily letter again from the same sources and send it: for
    comparing a changed prompt with what it wrote before."""
    conn = db.connect()
    db.init(conn)
    readeck.remember(conn, readeck.bookmarks())      # read marks may have moved since
    did = digest.write_daily(conn, again=True)
    ok, msg = digest.deliver(conn, did)
    print(f"letter {did} telegram: {'sent' if ok else 'FAILED'} ({msg})")
    return 0 if ok else 1


def cmd_send(args) -> int:
    """(Re)send an existing letter to Telegram."""
    conn = db.connect()
    ok, msg = digest.deliver(conn, args.id)
    print(f"telegram: {'sent' if ok else 'FAILED'} ({msg})")
    return 0 if ok else 1


def cmd_doctor(args) -> int:
    """Check each outside dependency once, without writing a letter."""
    failed = 0

    def report(name: str, fn) -> None:
        nonlocal failed
        try:
            print(f"  ok   {name}: {fn()}")
        except Exception as exc:  # every check reports, whatever the others did
            failed += 1
            print(f"  FAIL {name}: {type(exc).__name__}: {exc}")

    def claude_tools() -> str:
        claudecli.verify_lockdown()
        return "tools are exactly what rain asks for, no MCP servers"

    def claude_login() -> str:
        res = claudecli.run("Reply with the word OK.", model="sonnet", expect_json=False,
                            effort="low", timeout=120)
        if not res.ok:
            raise RuntimeError(res.error)
        return f"answered ({res.model})"

    def plan_usage() -> str:
        u = usage.read()
        if not u.ok:
            raise RuntimeError(u.error)
        return f"5-hour {u.five_hour:.0f}%, weekly {u.seven_day:.0f}%"

    def telegram_send() -> str:
        ok, msg = telegram.send("rain doctor: Telegram delivery works.")
        if not ok:
            raise RuntimeError(msg)
        return "test message sent"

    report("Readeck bookmarks", lambda: f"{len(readeck.bookmarks())} items")
    report("Readeck highlights", lambda: f"{len(readeck.highlights())} highlights")
    report("daily log", lambda: (f"{len(dailylog.load())} tagged blocks" if config.DAILY_LOG
                                 else "not configured"))
    report("claude lockdown", claude_tools)
    report("claude login", claude_login)
    if config.USAGE_CAPS:
        report("plan usage", plan_usage)
    if args.telegram:
        report("Telegram", telegram_send)
    return 1 if failed else 0


def cmd_scan(args) -> int:
    """List what rain would pick up from Readeck and the daily log, without calling Claude."""
    conn = db.connect()
    db.init(conn)
    blocks = pipeline.load_blocks(conn, {})
    since = args.since
    urls, rain_blocks, scanned = set(), [], 0
    for b in blocks:
        if since and b.date < since:
            continue
        scanned += 1
        urls.update(b.urls)
        if b.is_rain:
            rain_blocks.append(b)
    print(f"blocks scanned: {scanned} (of {len(blocks)})")
    print(f"unique URLs:    {len(urls)}")
    print(f"#rain blocks:   {len(rain_blocks)}")
    if args.verbose:
        for u in sorted(urls):
            print(f"  url   {u}")
        for b in rain_blocks:
            first = b.text.strip().splitlines()[0][:90] if b.text.strip() else ""
            print(f"  rain  {b.at}  {first}")
    return 0


def cmd_usage(args) -> int:
    u = usage.read()
    if not u.ok:
        print(f"error: {u.error}", file=sys.stderr)
        return 1
    print(f"5-hour: {u.five_hour:.1f}%  (resets {u.five_hour_reset})")
    print(f"weekly: {u.seven_day:.1f}%  (resets {u.seven_day_reset})")
    return 0


def cmd_reindex(args) -> int:
    conn = db.connect()
    db.init(conn)
    sources = ranking.recompute_all(conn)
    rows = db.fts_rebuild(conn)
    print(f"recomputed {sources} sources, reindexed {rows} droplets")
    return 0


def cmd_stats(args) -> int:
    conn = db.connect()
    db.init(conn)
    for label, sql in (
        ("sources", "SELECT status, COUNT(*) AS c FROM sources GROUP BY status"),
        ("droplets", "SELECT COUNT(*) AS c FROM droplets"),
        ("runs", "SELECT status, COUNT(*) AS c FROM runs GROUP BY status"),
    ):
        rows = conn.execute(sql).fetchall()
        print(f"{label}: " + ", ".join(
            f"{dict(r).get('status', 'total')}={r['c']}" for r in rows))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rain")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="create the database").set_defaults(func=cmd_init)

    p = sub.add_parser("passwd", help="set the website password")
    p.add_argument("--password", help="read from argv instead of prompting")
    p.set_defaults(func=cmd_passwd)

    p = sub.add_parser("run", help="run the pipeline")
    p.add_argument("--kind", default="daily", choices=["daily", "backfill", "manual"])
    p.add_argument("--days", type=int, default=None, help="only sources seen in the last N days")
    p.add_argument("--limit", type=int, default=None, help="max sources this run")
    p.add_argument("--no-letters", action="store_true",
                   help="do not write the daily letter / essay after a daily run")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("letter", help="write a daily letter or an essay now")
    p.add_argument("kind", choices=["daily", "essay"])
    p.add_argument("--send", action="store_true",
                   help="send it to Telegram instead of printing it")
    p.set_defaults(func=cmd_letter)

    sub.add_parser("redo", help="rewrite the latest daily letter from the same sources "
                                "and send it").set_defaults(func=cmd_redo)

    p = sub.add_parser("send", help="send an existing letter to Telegram")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_send)

    p = sub.add_parser("doctor", help="check Readeck, the daily log, claude and Telegram")
    p.add_argument("--telegram", action="store_true", help="also send a test message")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("scan", help="list what would be picked up, without calling Claude")
    p.add_argument("--since", help="YYYY-MM-DD")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_scan)

    sub.add_parser("usage", help="show Claude plan utilisation").set_defaults(func=cmd_usage)
    sub.add_parser("reindex", help="recompute ranking and search index").set_defaults(
        func=cmd_reindex)
    sub.add_parser("stats", help="database summary").set_defaults(func=cmd_stats)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
