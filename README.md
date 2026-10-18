# rain

A personalised feed brewed from the `💨 Crashpad` note in the Obsidian vault.

Every morning rain syncs the crashpad, finds the URLs and the `#rain` blocks written since
last time, turns each one into a handful of **droplets**, and ranks them into a single
scrolling feed on a small self-hosted website.

> **This is a personal tool, published as-is.** It was built for one reader and one server.
> Everything personal has been moved out of the code into two gitignored files — see
> [Personal configuration](#personal-configuration) — but a few choices still reflect the
> original setup: the daily timer runs on Europe/Tallinn time, and the threat watch in
> `prompts.py` (`THREAT`, `THREAT_FRAMEWORK`) tracks Russian military risk to Estonia.
> Change or disable them (`threat.enabled` on the letters page) to suit yourself.

## How a droplet is made

**From a URL.** The page is fetched as markdown through `r.jina.ai`, capped at 1M tokens
(~4M characters). The model also reports the resource's real title and its author, rather
than trusting the scraper — jina's title routinely carries site furniture ("- YouTube",
"— LessWrong") and it strips the byline out of the readable text entirely. So rain
separately reads the page's own HTML metadata (`citation_author`, `author`,
`article:author`, `dc.creator`, JSON-LD) and passes that to the model as a hint, which is
where a LessWrong username or a paper's author list actually lives. Three or more authors
collapse to "First Author et al."; a page with no byline falls back to the organisation.
Both appear under the droplet title in the feed, next to the root domain.
 Claude Sonnet 5 returns a dense 3-4 sentence summary of what the resource
is actually claiming, plus `chars / 30000 + 3` excerpts chosen for juiciness,
informativeness, self-containedness and breadth (the "rake" strategy: a few deep dives
placed to hint at the whole). Each excerpt gets a title and a 1-10 priority. Pages with no
readable text (YouTube, paywalls, JS-only sites) are recorded as failed with the reason and
retried up to three times — no droplets are invented from thin content.

**Abstract pages get the whole paper.** A link to an arXiv abstract, an OpenReview forum,
SSRN, bioRxiv, ACL Anthology or NeurIPS page is rewritten to its PDF; any other page is
searched for `citation_pdf_url` or a PDF linked from its own host. The landing page's text
is kept and the full paper is appended after it, so droplets and letters read the paper
rather than its abstract. A PDF found by link is used only if it opens with the page's
title, so a blog post linking an annual report stays a blog post. When the paper is there
but bot-walled (OpenReview refuses every automated reader), Sonnet with `WebSearch` looks
for another copy — usually arXiv — and that copy must pass the same title check. The run
log records which PDF was read. The mirror prompt is editable at `/settings`.

**From a `#rain` block.** The block becomes the prompt for Claude with `WebSearch` and
`WebFetch` enabled and the profile in context. It answers the request, or — when the block
is more of a thought than a question — goes looking for related resources. The result is
~5 droplets, each with a title, the finding, an optional verbatim quote, the links it
actually retrieved, and a priority.

## Ranking

Two numbers decide the order.

`adj_priority` normalises the model's raw priority by the droplet's rank *within its
source*, so a source with few droplets does not get its tail buried under a source with
many:

```
adj = 10 - 9 × (rank - 1) / max(9, n_droplets - 1)
```

A source with 10+ droplets spans the full 10 → 1. A 4-droplet source spans 10 → 7, which
lifts its tail. The feed weight is then the Hacker News gravity form:

```
weight = S / (T + 2) ^ g
```

`S` is the adjusted priority, `T` the age in hours since rain *wrote the droplet*, and `g`
the gravity exponent (default 1.8). The `+2` keeps a brand-new droplet finite and softens
the first couple of hours. Priority and age interact multiplicatively rather than trading
off linearly, so a strong droplet leads for a while and then yields to fresher material
instead of holding a fixed head start forever.

Age deliberately comes from the droplet, not from the crashpad date of its source. The
feed ranks by when something became new *to you*: an article saved two years ago and only
now read by rain arrives at the top, rather than buried under an age it had before it was
ever processed — which is what makes the archive top-up above worth doing at all. The card
still shows the crashpad date, which is where the provenance belongs. The trade-off is
that reprocessing a source replaces its droplets and so resets their age, sending a
retried source back to the top of the feed.

Note how strongly `g = 1.8` favours recency: it is Hacker News' constant, tuned for a feed
whose items turn over within a day. A top droplet stays ahead of a brand-new priority-4
droplet for only **1.3 hours**. Because every droplet from one source is written in the
same run and so shares a timestamp, the practical effect is a reverse-chronological feed by
run, with priority ordering droplets *within* each source. To make priority carry across
sources, lower `g`:

| g | priority 10 leads a fresh priority 4 for |
|-----|------|
| 1.8 | 1.3 h |
| 0.8 | 4.3 h |
| 0.5 | 10.5 h |
| 0.3 | 40 h |

Gravity is editable at `/settings`, and changing it clears any manual ordering. The page
plots weight against age for adjusted priorities 10, 7, 4 and 1, redrawing as you type. The
y axis is logarithmic: over a week the weight spans several orders of magnitude, so on a
linear axis every line would collapse onto the floor after the first day. A checkbox there
shows each droplet's adjusted priority on its card, which is the quickest way to
sanity-check a change against the real feed.

### Mixing

Score order alone arrives in blocks. Every droplet of one source shares a timestamp, and
every source in one run shares a day, so you get one source, then one day, in a run — which
reads as a wall of the same thing. After scoring, the feed is re-ranked greedily by an
*effective* score that decays each time something from the same group has already been
shown:

```
effective = score · source_fatigue ^ (shown from this source)
                  · day_fatigue    ^ (shown from this run-day)
```

Defaults are `0.3` for sources and `0.6` for days, both editable at `/settings`; `1.0`
disables either. Fatigue is preferred over a rigid round robin because it keeps the score
meaningful: a strong source comes back sooner than a weak one, so the order runs
`1,2,3,4,5,6,1,3,4,1,5,6` rather than a fixed rotation. On the real feed this took the
first twelve droplets from 6 distinct sources to 9, and all three run-days now appear
within the first 5 cards instead of the first 15.

Within a source the order never changes — fatigue depends only on counts, so a source's
best remaining droplet is always its highest-scoring one. That is what lets the pass run
off a heap of per-source heads rather than rescanning everything, and only the first
`DIVERSIFY_WINDOW` (2000) droplets are mixed at all, which bounds the cost as the corpus
grows: 0.2 ms at today's 135 droplets, 65 ms at a hypothetical 50 000.

## Reading and removing

Two things take droplets out of the feed. Neither deletes anything, and both leave search
untouched — the point is a feed that empties as you use it, not a smaller archive.

* **Read.** A droplet is marked read once it has been expanded for two seconds while on
  screen with the tab in front. Scrolling past an expanded card does not count, and time
  accumulates across interruptions rather than restarting. The card stays exactly where it
  is for the rest of the session, dimmed and with an *Unread* button, so nothing shifts
  under you mid-read; it is gone on the next load.
* **Remove source.** The button on any card hides every droplet of that source, now and in
  future runs. Useful for a site that turns out to be noise.

Both are reversible: *Unread* on the card, and lists at `/settings` to restore a hidden
source, un-read a single droplet, or mark everything unread. A pin made before a droplet
was read or hidden cannot drag it back into the feed.

## The feed

One page, one scroll. Each card shows the title, source name, date, and the first lines,
with *read more* to expand. A URL card links out to the source; a `#rain` card expands the
original block. **Next from source** inserts that source's next droplet directly below the
current one, and the change persists until the ranking parameters change.

Search matches droplet title and body, source title, and the originating `#rain` block,
through an SQLite FTS5 index with highlighted snippets.

The site is a service-worker-cached PWA: the last version paints instantly, a fresh copy is
fetched in the background, and the page quietly reloads if the feed changed.

## Letters

After each daily run, Claude Opus (`letters.model`, default `claude-opus-5-5`) writes a
**daily letter** from the full text of every source saved in the crashpad since the last
letter (looking back at most 3 days, so the first letter after an outage stays about recent
material). It is a commentary rather than a list: sources about the same question are woven
into one section, the rest get a section each, newsletter-style. Two blocks are appended by
code, not by the model: the links that did not resolve (with why), and the pipeline status —
last run, vault sync, and the newest crashpad entry rain can see. A letter goes out even on a
day with nothing new, because that status block is what tells you the sync broke.

Every `letters.essay_every_days` (7) days, an **essay**: Opus reads the summary of every
source from the last `letters.essay_window_days` (180), picks ~5 that circle one niche
question, then reads them in full and writes an essay where they talk to each other. Past
essay topics are fed back into the pick so it does not repeat a thread.

**The vcard.** Every daily letter opens with one `#vcard` block from the crashpad — a short
note of your values — shown whole, as written, in BioRhyme, with the date you wrote it.
Cards are drawn as a shuffle without repeats; once all have been shown a new round starts
(never on yesterday's card), and a vcard written mid-round joins the cards left to draw.
The pick is stored on the letter (`vcard_json`), which is what the rounds are counted from.

**Safeguard refusals.** Opus's safety classifiers judge a prompt as a whole, so one source
(a paper on extracting hidden reasoning, say) can refuse a letter about twenty — and near
the threshold the verdict is not deterministic: the prompt that refused letter 15 passed
when replayed. Each letter, feeds section and essay call therefore retries once on the same
model, then on `letters.fallback_model` (Sonnet 5.5; empty = off) with a note saying so,
and only then bisects the sources with short probes, drops the ones that trip it, and
lists them under *Left out*. A dropped source still counts as covered, so it is not
retried every morning.

Both are emailed through Resend (`RESEND_API_KEY` in `secrets.env`; with the shared
`onboarding@resend.dev` sender mail only reaches the Resend account owner) and readable at
`/letters`. Prompts are editable at `/settings`.

```bash
rain letter daily --email    # write (and send) one now
rain letter essay --email
rain send 12                 # re-send letter 12
```

## Observability

`/observability` answers "did my links make it in, and where are they?": pipeline and sync
health, the newest crashpad entries with what rain made of each (not ingested, queued,
failed and why, in the feed at position #n, all read, hidden), and the whole feed from
above — a strip shaded by how recently each droplet's source was saved, plus a table of
scores. Sliders preview a different gravity and mixing live; *Apply* saves them.

A failed `ob sync` is recorded in the run stats and shown there and in the daily letter,
rather than logged as a warning while the run carries on with a stale crashpad. The idle
rule no longer skips runs: after `pipeline.idle_days` without reading, it only holds back
the archive top-up, so links you actually saved are always processed.

## Layout

```
rain/
  crashpad.py   parse the vault into dated blocks, URLs and #rain blocks
  fetch.py      r.jina.ai markdown retrieval, readability floor, full paper behind abstracts
  claudecli.py  headless `claude -p` wrapper (prompt on stdin, JSON out)
  prompts.py    default prompts and profile — all editable from /settings
  pipeline.py   the daily run: sync → ingest → droplets → store
  ranking.py    adjusted priority, feed score, persistent manual order
  usage.py      plan-limit utilisation from the OAuth usage endpoint
  charts.py     server-rendered SVG chart geometry
  web.py        FastAPI: feed, search, settings, letters, observability
  digest.py     daily letter and essay (Opus), pipeline status block
  mailer.py     Resend email delivery
  mdlite.py     small, escape-first markdown renderer
  db.py         SQLite schema (WAL + FTS5)
```

## What a run actually does

A run never redoes work. Sources are selected by status: only `pending`, or `failed` with
fewer than three attempts. A source that has produced droplets is `ok` and is never picked
up again. Re-ingesting is harmless too — sources and mentions are de-duplicated, so
re-seeing a URL only widens its first/last-seen window.

Two different limits apply, and they are deliberately not the same:

* **The ingest window** (`pipeline.daily_days`, 14 days) decides which crashpad blocks are
  *read*. Without it, a daily run would sweep every URL in the two-year archive into the
  pending queue.
* **Selection is not windowed at all.** Once a source exists it stays eligible until it
  succeeds or exhausts its attempts. If the job stops running for a month, nothing saved
  in the meantime is stranded — it is still `pending` and gets picked up on the next run,
  newest first.

`pipeline.max_sources_per_run` (40) caps the work per run; anything above the cap is left
for the next one and reported as backlog in the run stats.

**Quiet days fall back to the archive.** A run that ends up with fewer than
`pipeline.topup_target` (5) sources fills the gap from crashpad entries rain has never
ingested — no window at all, so it can reach back years. The picks are random rather than
strictly oldest- or newest-first, weighted by calendar age: the newest never-seen entry is
`pipeline.topup_recency_ratio` (10) times likelier to be drawn than the oldest, decaying
exponentially in between, so the midpoint of the span sits at √10. Recent material
dominates without the deep archive ever becoming unreachable. Top-ups are ordinary sources
once ingested, so nothing is ever drawn twice and the count appears as `topup_sampled` in
the run stats.

Editing a `#rain` block after it has been answered does not regenerate it — blocks are
keyed by their timestamp. Use *Retry* on the settings page to force one.

## Operating it

```bash
rain run --kind daily        # what the timer runs
rain run --days 30 --limit 5 # a bounded pass
rain scan --since 2026-07-12 # parse only: what would be picked up, no API calls
rain usage                   # current 5-hour and weekly utilisation
rain passwd                  # set the website password
rain reindex                 # recompute ranking + rebuild the search index
rain stats                   # database summary
```

Services: `rain-web.service` (uvicorn on `/run/rain/app.sock`, fronted by Caddy) and
`rain-daily.timer` (04:30 Europe/Tallinn, so the letter lands before 06:00).

Rain reads the plan-limit utilisation before every source and stops the run rather than
push the account past the configured caps (85% of the 5-hour limit, 92% of the weekly
limit by default). Each run records how many percentage points of each limit it consumed,
which is what the settings graphs plot.

## Deploying

```bash
rsync -a --exclude __pycache__ --exclude .venv ./ your-server:/opt/rain-src/
ssh your-server 'bash /opt/rain-src/deploy/install.sh'
```

`install.sh` is idempotent: it creates the venv, downloads the self-hosted fonts, syncs the
code to `/opt/rain` along with `private.env` and `profile.md` when present, initialises
the database, and installs both systemd units.

## Personal configuration

Nothing personal is committed. Two gitignored files hold it, each with a committed example:

| File | Example | Holds |
| --- | --- | --- |
| `private.env` | `private.env.example` | `RAIN_SITE` (the site's public URL, for letter links and the User-Agent) and `RAIN_EMAIL_TO` (default letter recipient) |
| `profile.md` | `profile.example.md` | who you are and what you care about, injected into every prompt as `{{profile}}` |

Copy each example, fill it in, and keep it in the project root: `install.sh` copies both to
`/opt/rain` (mode 0600). Without them rain still runs, with `http://localhost:8000`, no
recipient and the example profile. `RAIN_SITE` and `RAIN_EMAIL_TO` can also be set as
environment variables, and `RAIN_PRIVATE` / `RAIN_PROFILE` point at the files elsewhere.
A profile edited on `/settings` is stored in the database and takes precedence over the file.

The vault paths default to `/root/obsidian/crashpad/💨 Crashpad.md`; override them with
`RAIN_VAULT` and `RAIN_CRASHPAD`.

## Secrets

`/opt/rain/secrets.env` (mode 0600, root only) holds `RAIN_PASSWORD_HASH`
(PBKDF2-HMAC-SHA256, 240k iterations) and `RAIN_SECRET_KEY` for signing session cookies.
The password itself is never stored. Sessions are signed, `HttpOnly`, `Secure`,
`SameSite=Lax` cookies.
