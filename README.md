# rain (letter-first fork)

A fork of [aVariengien/rain](https://github.com/aVariengien/rain), adapted with
Alexandre's permission. The original README explains how droplets, ranking and the
letters work; none of that changed. This file covers what is different.

Every morning rain reads what was saved to **Readeck** since last time, turns each item
into droplets, and sends a **daily letter by Telegram**: a commentary on what you saved,
a "From your feeds" section, and answers to your `#rain` requests.

## What changed from upstream

| Upstream | This fork |
| --- | --- |
| Links come from an Obsidian crashpad note | Links come from Readeck bookmarks (`rain/readeck.py`) |
| rain polls RSS feeds itself | Miniflux pushes feed posts to Readeck with the label `feed` |
| Pages fetched by rain | Readeck's stored article text; jina only when Readeck has none |
| `#rain` and `#vcard` blocks in the crashpad | Same tags in a daily log file (`rain/dailylog.py`) |
| Letter sent by email | Letter sent by Telegram, each `#rain` report as its own message |
| Opening card is a `#vcard` | A `#vcard`, or a Readeck highlight when there is none |
| Claude runs as root with `--allowedTools` | `--tools` allowlist, no MCP, checked before every run |
| Threat watch | Removed |

The website (`rain/web.py`) still imports but **has not been adapted and must not be
exposed**: it renders model output with unescaped link targets and has routes that start
runs. It comes back once those are fixed.

## Inputs

- **Readeck**: every bookmark is a link to read. A bookmark labelled `feed` goes to the
  "From your feeds" section; anything else is treated as saved by hand.
- **Daily log** (optional, `RAIN_DAILY_LOG`): a markdown file with `## YYYY-MM-DD Weekday`
  headings. A bullet or paragraph containing `#rain` is a research request; `#vcard`
  marks a card that can open a letter. Nothing else in the file is read into a prompt.
  A request is identified by its day and text, so moving it within the day is harmless
  and rewording it slightly does not ask twice.

## Configuration

Environment variables, or `KEY=value` lines in `secrets.env` for the three secrets.

| Name | Meaning |
| --- | --- |
| `READECK_TOKEN` | Readeck API token, read-only on bookmarks |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Where the letter goes |
| `CLAUDE_CODE_OAUTH_TOKEN` | From `claude setup-token`; uses your subscription |
| `RAIN_CLAUDE_TOKEN_EXPIRES` | `YYYY-MM-DD`; the letter warns 14 days before |
| `RAIN_READECK_URL` | Default `http://127.0.0.1:8070` |
| `RAIN_DAILY_LOG` | Path to the daily log; unset means no `#rain` or `#vcard` |
| `RAIN_ROOT`, `RAIN_DATA` | Code and data directories (default `/opt/rain`, `$RAIN_ROOT/data`) |
| `RAIN_HEALTHCHECK_URL` | Pinged after Telegram accepts the letter, `/fail` otherwise |
| `RAIN_CLAUDE_BIN` | Default `claude` |

`profile.md` in `RAIN_ROOT` describes the reader (see `profile.example.md`).

## Commands

```
python -m rain.cli doctor [--telegram]   check Readeck, the daily log, the Claude lockdown and login
python -m rain.cli run                   the daily run: ingest, droplets, letter, send
python -m rain.cli letter daily          write today's letter and print it
python -m rain.cli letter daily --send   write it and send it
```

`rain run` takes a lock, so two runs cannot overlap, and exits non-zero unless the run
finished and Telegram accepted the letter.

## Running it safely

Claude reads web pages and saved articles, so treat its input as hostile:

- Run as a dedicated user with no sudo and an empty `CLAUDE_CONFIG_DIR`.
- rain passes `--tools ""` (or only `WebSearch,WebFetch` for `#rain` research), denies
  MCP, and refuses to call Claude if the CLI reports any other tool.
- Block private and tailnet address ranges for the service (systemd `IPAddressDeny=`),
  keeping loopback for Readeck.

## Tests

```
uv sync --frozen
RAIN_ROOT=$(mktemp -d) uv run python -m tests.smoke
```
