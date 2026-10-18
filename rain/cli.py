"""Command line entry point: `python -m rain.cli <command>`."""
from __future__ import annotations

import argparse
import getpass
import json
import sys

from . import config, crashpad, db, digest, pipeline, ranking, threat, usage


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


def cmd_run(args) -> int:
    result = pipeline.run(
        kind=args.kind, days=args.days, limit=args.limit, sync=not args.no_sync
    )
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
    return 0 if result["status"] == "ok" else 1


def cmd_letter(args) -> int:
    """Write a daily letter or an essay now, regardless of schedule."""
    conn = db.connect()
    db.init(conn)
    did = digest.write_essay(conn) if args.kind == "essay" else digest.write_daily(conn)
    row = conn.execute("SELECT id, status, title, error FROM digests WHERE id = ?",
                       (did,)).fetchone()
    print(json.dumps(dict(row), indent=2))
    # A failed daily letter still carries the pipeline status, so it is worth sending.
    if args.email and (args.kind == "daily" or row["status"] == "ok"):
        ok, msg = digest.deliver(conn, did)
        print(f"email: {'sent' if ok else 'FAILED'} ({msg})")
    return 0 if row["status"] != "failed" else 1


def cmd_threat(args) -> int:
    """Run the Russia -> Estonia assessment and print it; nothing is stored or sent."""
    conn = db.connect()
    db.init(conn)
    a = threat.assess(conn)
    print(threat.markdown(a, digest.SITE))
    return 1 if a.get("error") else 0


def cmd_send(args) -> int:
    """(Re)send an existing letter by email."""
    conn = db.connect()
    ok, msg = digest.deliver(conn, args.id)
    print(f"email: {'sent' if ok else 'FAILED'} ({msg})")
    return 0 if ok else 1


def cmd_sync(args) -> int:
    ok, out = crashpad.sync_vault()
    print(out)
    return 0 if ok else 1


def cmd_scan(args) -> int:
    """Parse the crashpad and report what rain would pick up, without calling Claude."""
    blocks = crashpad.load()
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
    p.add_argument("--no-sync", action="store_true", help="skip `ob sync`")
    p.add_argument("--no-letters", action="store_true",
                   help="do not write the daily letter / essay after a daily run")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("letter", help="write a daily letter or an essay now")
    p.add_argument("kind", choices=["daily", "essay"])
    p.add_argument("--email", action="store_true", help="also send it")
    p.set_defaults(func=cmd_letter)

    sub.add_parser("threat", help="run the Russia -> Estonia watch and print it").set_defaults(
        func=cmd_threat)

    p = sub.add_parser("send", help="email an existing letter")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_send)

    sub.add_parser("sync", help="run ob sync only").set_defaults(func=cmd_sync)

    p = sub.add_parser("scan", help="parse the crashpad without calling Claude")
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
