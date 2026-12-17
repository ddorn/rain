# rain (letter-first fork)

A fork of [aVariengien/rain](https://github.com/aVariengien/rain), adapted with
Alexandre's permission. The original README explains how droplets, ranking and the
letters work; none of that changed. This file covers what is different.

Every morning rain reads what was saved to **Readeck** since last time, turns each item
into droplets, and sends a **daily letter by Telegram**: a commentary on what you saved,
a "From your feeds" section, and answers to your `#rain` requests.

## What changed from upstream

Forked from Alexandre Variengien's rain, with these adaptations:

- **Source:** everything comes from Readeck (bookmarks, article text, highlights, pictures) instead of an Obsidian note and rain's own fetching. Miniflux feeds arrive there too.
- **Delivery:** the letter goes out by Telegram, pictures included. The website is not in use.
- **The letter:** shorter, links open the Readeck copy, what is already read gets a line instead of a pitch, one already-read bookmark comes back every day, and quiet days are filled with unread bookmarks first.
- **Feeds:** a "From your feeds" section, with length following what each post holds.
- **Essay:** weekly, on Saturday.
- **Safety:** Claude runs with a checked tool allowlist and no MCP, rain never fetches a saved page's own HTML, and it is meant to run as an unprivileged user in a systemd sandbox.
- **Removed:** RSS polling, email, the threat watch, the plan-usage caps (now opt-in).

In detail:

| Upstream | This fork |
| --- | --- |
| Links come from an Obsidian crashpad note | Links come from Readeck bookmarks (`rain/readeck.py`) |
| rain polls RSS feeds itself | Miniflux pushes feed posts to Readeck with the label `feed` |
| Pages fetched by rain | Readeck's stored article text; jina only when Readeck has none |
| `#rain` and `#vcard` blocks in the crashpad | Same tags in a daily log file (`rain/dailylog.py`) |
| Letter sent by email | Letter sent by Telegram, each `#rain` report as its own message |
| Opening card is a `#vcard` | A `#vcard`, or a Readeck highlight when there is none |
| Claude runs as root with `--allowedTools` | `--tools` allowlist, no MCP, checked at the start of every run |
| rain fetches the saved page's HTML itself | Never; only Readeck, jina, and fixed paper hosts |
| Threat watch | Removed |

The website (`rain/web.py`) still imports but **has not been adapted and must not be
exposed**: it renders model output with unescaped link targets and has routes that start
runs. It comes back once those are fixed.

## Inputs

- **Readeck**: every bookmark is a link to read. A bookmark labelled `feed` goes to the
  "From your feeds" section; anything else is treated as saved by hand. What you have
  finished or archived in Readeck is left out of the feeds section, and in the commentary
  gets a reminder of its best part where an unread item gets a summary.
- **Daily log** (optional, `RAIN_DAILY_LOG`): a markdown file with `## YYYY-MM-DD Weekday`
  headings. A bullet or paragraph containing `#rain` is a research request; `#vcard`
  marks a card that can open a letter. Nothing else in the file is read into a prompt.
  A request is identified by its day and text, so moving it within the day is harmless
  and rewording it slightly does not ask twice.

## Configuration

Environment variables. `READECK_TOKEN`, `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` can
instead be `KEY=value` lines in `secrets.env`.

| Name | Meaning |
| --- | --- |
| `READECK_TOKEN` | Readeck API token, read-only on bookmarks |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Where the letter goes |
| `CLAUDE_CODE_OAUTH_TOKEN` | From `claude setup-token`; uses your subscription |
| `RAIN_CLAUDE_TOKEN_EXPIRES` | `YYYY-MM-DD`; the letter warns 14 days before |
| `RAIN_READECK_URL` | Default `http://127.0.0.1:8070` |
| `RAIN_READECK_LINK_URL` | Readeck's address as you open it; letter links then go to your Readeck copy |
| `RAIN_DAILY_LOG` | Path to the daily log; unset means no `#rain` or `#vcard` |
| `RAIN_ROOT`, `RAIN_DATA` | Code and data directories (default `/opt/rain`, `$RAIN_ROOT/data`) |
| `RAIN_USAGE_CAPS` | `1` to read plan usage and stop near its limits. Off by default: a `setup-token` token is refused there. A run is bounded anyway by 40 sources and 50 minutes |
| `RAIN_HEALTHCHECK_URL` | Pinged after Telegram accepts the letter, `/fail` otherwise |
| `RAIN_CLAUDE_BIN` | Default `claude` |

`profile.md` in `RAIN_ROOT` describes the reader (see `profile.example.md`).

## Commands

```
python -m rain.cli doctor [--telegram]   check Readeck, the daily log, the Claude lockdown and login
python -m rain.cli run                   the daily run: ingest, droplets, letter, send
python -m rain.cli letter daily          write today's letter and print it
python -m rain.cli letter daily --send   write it and send it
python -m rain.cli send ID               send a stored letter again
python -m rain.cli redo                  rewrite the latest letter from the same sources, and send it
python -m rain.cli scan                  list what a run would pick up, without Claude
```

`run` also writes the weekly essay on its day (Saturday; setting `letters.essay_weekday`), and on a quiet day takes a few
older bookmarks from the archive so there is still something to read. It takes a lock, so two runs cannot overlap, and exits non-zero unless the run
finished and Telegram accepted the letter.

The first six real pictures of an article (Readeck's own copies, never the original site) are read along with its text. A letter may show
up to two of them per section, sent as Telegram photos in place. The letter and essay calls run with `--effort high` (setting
`letters.effort`; empty leaves the CLI default), and each call's thinking tokens are recorded in `claude_calls`.

## Running it safely

Claude reads web pages and saved articles, so treat its input as hostile:

- Run as a dedicated user with no sudo and an empty `CLAUDE_CONFIG_DIR`.
- rain passes `--tools ""` (or only `WebSearch,WebFetch` for `#rain` research), denies
  MCP, and refuses to call Claude if the CLI reports any other tool.
- Block private and tailnet address ranges for the service (systemd `IPAddressDeny=`),
  keeping loopback for Readeck.
- What remains: a `#rain` request is researched with `WebSearch` and `WebFetch`, with
  your profile in the prompt. A hostile page read during that research could talk the
  model into fetching a URL that carries profile text away. Keep the profile to what you
  would accept leaking.

Outbound hosts: `api.anthropic.com` (and whatever Claude's web tools reach),
`api.telegram.org`, `r.jina.ai` (which is sent the URL of any page Readeck has no text
for), `cdn.syndication.twimg.com` and `api.fxtwitter.com` for tweets, the LessWrong,
EA Forum and Alignment Forum APIs, and the paper hosts (arXiv, OpenReview, bioRxiv,
medRxiv, ACL Anthology, NeurIPS, SSRN) through jina.

## Tests

```
uv sync --frozen
RAIN_ROOT=$(mktemp -d) uv run python -m tests.smoke
```
