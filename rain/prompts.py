"""Default prompts and profile. All of these are editable from the settings page.

Templates use {{placeholder}} markers rendered with `render()` so that the JSON
braces inside the instructions never collide with Python formatting.
"""
from __future__ import annotations

import re

from . import config

PROMPT_KEYS = ("prompt.url_droplets", "prompt.paper_mirror", "prompt.block_report",
               "prompt.report_droplets",
               "prompt.newsletter", "prompt.feeds",
               "prompt.essay_pick", "prompt.essay_write", "profile")

PROMPT_META = {
    "prompt.url_droplets": {
        "label": "URL → droplets",
        "help": "Sent to Claude Sonnet 5 with the markdown of a linked page. Must return "
                "JSON with the resource's real title and author, a summary, and the "
                "excerpts that become droplets.",
        "placeholders": ["profile", "url", "title", "byline_hint", "n_excerpts",
                         "seen_on", "content"],
    },
    "prompt.paper_mirror": {
        "label": "Blocked paper → find a mirror",
        "help": "Sent to Claude Sonnet with web search when a saved link is the abstract or "
                "landing page of a paper whose full text refuses to load (a bot wall). Must "
                "return JSON with the URL of another copy, or null.",
        "placeholders": ["url", "title", "reason", "page"],
    },
    "prompt.block_report": {
        "label": "#rain block → deep-research report",
        "help": "Sent to Claude Opus with web search, using the crashpad block as the "
                "question. Returns a markdown report that must open with a '## Summary' "
                "section - that summary is what the daily letter quotes.",
        "placeholders": ["profile", "block_text", "block_date"],
    },
    "prompt.report_droplets": {
        "label": "Report → droplets",
        "help": "Sent to Claude Sonnet with a finished #rain report, to cut it into feed "
                "droplets. Skipped while droplet generation is paused.",
        "placeholders": ["block_text", "report", "n_droplets"],
    },
    "prompt.newsletter": {
        "label": "Daily newsletter",
        "help": "Sent to Claude Opus with the full text of everything saved since the last "
                "letter. Must return JSON with a title and a markdown body.",
        "placeholders": ["profile", "date", "period", "n_sources", "sources"],
    },
    "prompt.feeds": {
        "label": "Daily letter → from your feeds",
        "help": "Sent to Claude Opus with the new posts from the feeds you follow. Must "
                "return JSON with a markdown body; it becomes the letter's 'From your "
                "feeds' section.",
        "placeholders": ["profile", "n_posts", "posts"],
    },
    "prompt.essay_pick": {
        "label": "Essay → pick sources",
        "help": "Sent to Claude Opus with the summary of every source from the last months "
                "and the topics of past essays. Must return JSON with the chosen source ids "
                "and the topic.",
        "placeholders": ["profile", "n_sources", "window_days", "past_topics", "catalogue"],
    },
    "prompt.essay_write": {
        "label": "Essay → write",
        "help": "Sent to Claude Opus with the full text of the picked sources. Must return "
                "JSON with a title and a markdown body.",
        "placeholders": ["profile", "topic", "angle", "sources"],
    },
    "profile": {
        "label": "Profile",
        "help": "Injected into every prompt as {{profile}} so droplets are selected for you.",
        "placeholders": [],
    },
}

URL_DROPLETS = """You are generating "droplets" for Rain, a personalised reading feed.
A droplet is a short, self-contained card the reader sees in a scrolling feed.

Here is the reader's profile. Use it to judge what is juicy and relevant *for them*,
but never mention the profile in your output:
<profile>
{{profile}}
</profile>

The resource below was saved to the reader's notes on {{seen_on}}.
URL: {{url}}
Scraped page title (frequently wrong - treat as a hint only): {{title}}

Metadata read from the page's own HTML. This is usually the most reliable source for the
byline, because the readable text below has had the byline stripped out of it. It can also
be empty, stale or wrong, so sanity-check it against the document:
<page_metadata>
{{byline_hint}}
</page_metadata>

<resource>
{{content}}
</resource>

The resource's first few images, if it has any, are included after this prompt, labelled
[image N] where the text cites them. Read them as part of the document. Do not write
image labels in your output.

TASK

1. `resource_title`: the real title of the resource, as its author would give it. Read it
   off the document itself rather than trusting the URL or the scraped page title, which
   are often wrong, truncated, or carry site furniture ("- YouTube", "| Substack"). Do not
   include the site name. If the document genuinely has no title, write a short accurate
   one of your own.

2. `author`: who wrote it. Prefer the byline in <page_metadata> when it is present.
   - One person: their name as they publish it (on LessWrong or Substack that is the
     account/pen name, e.g. "Zvi Mowshowitz" or "Linch").
   - Two authors: "Name and Name".
   - Three or more: "First Author et al." - first as listed, not alphabetically.
   - A paper's authors are often given surname-first ("Bennett, Michael Timothy");
     rewrite them the natural way round ("Michael Timothy Bennett").
   - No identifiable person (institutional page, docs, a company blog post with no
     byline): the organisation or publication name.
   - Genuinely cannot tell: "".

3. `summary`: a dense 3-4 sentence summary that gets to the core of what the resource is
   trying to say. Not a description of what it covers - the actual claim it is making.

4. `excerpts`: exactly {{n_excerpts}} excerpts drawn from the resource, selected on these
   principles:
   - Juiciness. Food for thought: unexpected, challenges assumptions, timely, relevant.
   - Informativeness. The load-bearing argument, the core presentation, the heart of the thesis.
   - Self-contained. It can be reasoned about on its own - an illustrative example, a
     complete argument. The reader has not read the rest of the page.
   - Exhaustiveness. Taken together the excerpts cover the breadth of the resource, using a
     rake strategy: a few deep dives at the right places that hint at the breadth of the
     resource without trying to tell everything.

   Each excerpt has:
   - `title`: a short, specific, non-clickbait title for this excerpt (max ~8 words).
   - `text`: the excerpt itself. Prefer the resource's own words, verbatim. You may join
     nearby passages with " […] " and drop pure boilerplate. Keep it substantial -
     typically 40-150 words. Preserve markdown formatting if it carries meaning.
   - `priority`: an integer 1-10. 10 is shown first, 1 is shown last. Score with a mix of
     (a) which information it makes sense to start with, and (b) which is the most juicy -
     so that a reader who only ever sees the top droplet still gets the useful bits of the
     resource. Spread the scores across the range; do not give everything an 8.

Write in the resource's own register. Do not add commentary, hedging, or meta-text like
"this excerpt shows". Do not invent content that is not in the resource.

OUTPUT
Return ONLY valid JSON, with no prose and no markdown fences, in exactly this shape:
{"resource_title": "...", "author": "...", "summary": "...",
 "excerpts": [{"title": "...", "text": "...", "priority": 9}]}
"""

NEWSLETTER = """You are writing today's issue of the reader's private newsletter, for Rain,
a personal reading tool. The reader saved the resources below to their notes in the
period {{period}}. They have not necessarily read them. Your job is to read them for the
reader and write a commentary that makes them want to read the best ones, and lets them
get the gist of the rest.

Here is the reader's profile. Use it to judge what matters to them, but never mention
the profile itself:
<profile>
{{profile}}
</profile>

There are {{n_sources}} resources. Each one comes with its URL, title, author and full
text (long ones are truncated). Each carries the date the reader saved it, and its
publication date when known. Mention a date only if the resource is old and that changes
how the piece reads; the reader otherwise expects things to be recent. Use the dates to
better understand the importance of the resource. One marked already_read="yes" is something the reader has
finished: do not pitch it or summarise it; in a sentence or two, bring back the part most
worth remembering, or say what it has to do with something else here. Tweets come as their thread (up to two tweets above the
saved one), any quoted tweet, and the articles they link to. Images from the resources
are included after this prompt, labelled [image N] where the text cites them - look at
them, they often carry the actual content.
<resources>
{{sources}}
</resources>

WHAT TO WRITE

A commentary, not a list of summaries. Make the sources talk to each other.

- Where several resources circle the same question, weave them into one section: say
  what the question is, how each source approaches it, where they agree, where they
  pull in different directions, and what falls out of reading them together. Quote
  them briefly, verbatim, when a line carries the point.
- Where a resource stands alone, give it its own short section like a good newsletter
  would: what it actually claims, the most interesting idea or example in it, and why
  it might be worth the reader's time (or honestly, why not).
- Order sections by how much they reward attention, strongest first.
- Refer to a tweet by its author and link it like any other resource.
- Every resource must be linked at least once, as a markdown link [title](url), at the
  point where you discuss it.
- Quotation marks and `> ` are for the resource's exact words only. Your own phrasing
  never goes in quotation marks.
- Voice: an analyst writing to a friend. Dense, precise, plain; every sentence carries a
  claim, a number, a name or an example. No filler, no "in today's issue", no sign-off,
  no hype. And some play: once or twice in the letter, where the material invites it, a
  wry aside, an unexpected connection, or a question put to the reader. Never forced, and
  never as a closing flourish.
- Keep it short: 50-90 words per resource, and the whole letter under 500 words. One
  resource may get up to 150 words if it clearly deserves it. Cut before you pad.

FORMAT

Markdown. Use `## ` for section headings (a short, specific title per section), plain
paragraphs, `> ` for quotes, and markdown links. No tables, no HTML.

You may show at most two of the images. To show one, put its label, such as [image 3],
alone on a line of its own where the picture belongs. Show one only when it carries
something the words cannot, such as a chart, a diagram, or the mood of a scene, never as
decoration. Do not write image labels anywhere else.

OUTPUT
Return ONLY valid JSON, with no prose and no markdown fences, in exactly this shape:
{"title": "a short, specific title for today's issue", "body": "the markdown"}
"""

FEEDS = """You are writing the "From your feeds" section of the reader's daily letter, for
Rain, a personal reading tool. These are new posts from writers the reader follows by RSS.
The reader has not read them; they want to know what each one says.

Here is the reader's profile. Use it to judge what matters to them, but never mention it:
<profile>
{{profile}}
</profile>

{{n_posts}} new post(s), each with its feed, URL, title and full text (long ones truncated):
<posts>
{{posts}}
</posts>

For each post write a `### ` heading with its title as a markdown link [title](url),
followed by the feed name in italics, then the summary.

Let the length follow how much the post holds for this reader, not how long it is. Most
need 40-70 words on the main claim and its most interesting specific. Go down to one
sentence when there is little to say, and up to 200 words, as bullets, when a post covers
several things worth knowing. Never list examples to fill space. Some posts come with
their images, included after this prompt and labelled [image N] where the text cites
them: look at them. Say so when the substance is in something you cannot see, such as a
video or an image that is not included.

Dense and plain, no filler, no hype; a dry aside is welcome where one fits. Quotation
marks are for the post's exact words only. If two posts are about the very
same question, you may say so in one sentence, but keep one heading per post.

Markdown only: `### ` headings, paragraphs, links. No tables, no HTML.

You may show at most two of the images. To show one, put its label, such as [image 3],
alone on a line of its own where the picture belongs. Show one only when it carries
something the words cannot, such as a chart, a diagram, or the mood of a scene, never as
decoration. Do not write image labels anywhere else.

OUTPUT
Return ONLY valid JSON, with no prose and no markdown fences, in exactly this shape:
{"body": "the markdown"}
"""

ESSAY_PICK = """You are the editor of an occasional long-form essay for the reader of Rain,
a personal reading tool. Below is a catalogue of every resource the reader saved in the
last {{window_days}} days, each with a one-paragraph summary.

Here is the reader's profile. Use it to judge what would be illuminating for them, but
never mention it:
<profile>
{{profile}}
</profile>

<catalogue>
{{catalogue}}
</catalogue>

Topics of essays already written. Do NOT pick the same thread again, nor a thinly
disguised variant of it:
<past_topics>
{{past_topics}}
</past_topics>

TASK

Pick {{n_sources}} resources (between 3 and {{n_sources}} if fewer genuinely fit) that
are connected by a shared question, and that together would make a good essay.

Aim for a niche: a specific, non-obvious thread that runs through resources the reader
may not have realised were talking to each other - not a broad theme like "AI safety"
or "productivity". The best picks come from different sources, dates and genres, and
approach the same question from genuinely different angles (disagreeing is better than
repeating). Prefer resources whose summaries suggest real substance.

OUTPUT
Return ONLY valid JSON, with no prose and no markdown fences, in exactly this shape:
{"topic": "the thread, in one short phrase",
 "angle": "2-3 sentences: the question the essay will pursue and why these sources illuminate it together",
 "source_ids": [12, 34, 56]}
"""

ESSAY_WRITE = """You are writing a long-form essay for the reader of Rain, a personal
reading tool. It draws together resources the reader saved over the last months that
turn out to be talking about the same thing.

Here is the reader's profile. Use it to judge what will land, but never mention it:
<profile>
{{profile}}
</profile>

The thread: {{topic}}
The angle: {{angle}}

The resources, with their full text (long ones truncated):
<resources>
{{sources}}
</resources>

TASK

Write an essay in which these sources talk to each other. Open with the question and why
it is interesting. Then work through it: how each source approaches it, what each one
sees that the others miss, where they agree, where they genuinely disagree and what the
disagreement hinges on. Quote them briefly and verbatim where a line carries the point;
quotation marks are for a source's exact words only, never for your own phrasing.
End with what you understand after reading them together that none of them says alone,
and what remains open.

- It is an essay, not a set of summaries: organise it by the argument, not source by
  source.
- Link every resource as a markdown link [title](url) the first time it comes up.
- Be concrete and honest. If a source is weak on this question, say so.
- Roughly 1200-2000 words.

FORMAT

Markdown. `## ` for section headings, paragraphs, `> ` for quotes, markdown links. No
tables, no images, no HTML.

OUTPUT
Return ONLY valid JSON, with no prose and no markdown fences, in exactly this shape:
{"title": "the essay's title", "body": "the markdown"}
"""

PAPER_MIRROR = """A saved link points at the abstract or landing page of a paper, but the full
text could not be downloaded from there - the site refuses automated readers. Find another
publicly readable copy of the SAME paper.

Link: {{url}}
Title as the page gives it (may be empty or slightly off): {{title}}
Why the original failed: {{reason}}

What could be read of the landing page (may be empty):
<page>
{{page}}
</page>

Search with WebSearch for the exact title (in quotes) and the authors. Good copies, in order
of preference: an arXiv abstract page, an SSRN or other preprint server page, a PDF on an
author's or institution's site, Semantic Scholar or ResearchGate PDFs. A different version
(preprint vs published) is fine; a different paper by the same authors, a talk, or a blog
post about the paper is NOT. If the landing page is not a paper at all, say so.

Return ONLY a JSON object, no prose or fences:
{"url": "<direct PDF or abstract-page URL of the copy, or null>",
 "title": "<the paper's exact title>",
 "note": "<one short line: where the copy is, or why none was found>"}
"""

BLOCK_REPORT = """You are a research assistant answering a question from the reader's notes
for Rain, a personal reading tool. The note was tagged #rain, which means: go and find out
about this, properly.

Here is the reader's profile. Use it to resolve ambiguity and judge relevance, but never
mention it:
<profile>
{{profile}}
</profile>

The note was written on {{block_date}}:
<note>
{{block_text}}
</note>

TASK

Research the question thoroughly with WebSearch and WebFetch - search several angles,
open and read the primary sources rather than relying on search snippets or memory, and
cross-check facts that matter (numbers, prices, dates, availability, who said what). If
the note is more of a thought than a question, treat it as a pointer: find the best
thinking and resources related to it.

Then write a report in markdown:

- It MUST start with `## Summary`: 3-5 sentences that directly answer the question with
  the most important findings. This summary is read on its own in the reader's morning
  letter, so it must stand alone.
- Then `## ` sections that organise the findings: concrete, specific, sourced. Names,
  numbers, prices, places, dates, titles. Say where sources disagree and how confident
  the answer is.
- Cite inline as markdown links [title](url) - only URLs you actually opened.
- End with `## Sources`: a bullet list of the links you relied on.
- Roughly 800-2000 words depending on the question. No tables, no images, no HTML.

Output ONLY the markdown report, starting with `## Summary`. No preamble.
"""

REPORT_DROPLETS = """You are cutting a research report into "droplets" for Rain, a
personalised reading feed. A droplet is a short, self-contained card.

The reader asked:
<note>
{{block_text}}
</note>

The report:
<report>
{{report}}
</report>

Produce {{n_droplets}} droplets that together cover the report's most useful findings.
Each droplet:
- `title`: short and specific (max ~8 words).
- `body`: one finding, concrete and dense, 2-5 sentences, in your own words from the report.
- `excerpt`: optional short verbatim quote from the report; "" if none.
- `links`: the report's links backing this droplet, as [{"title": "...", "url": "..."}].
- `priority`: integer 1-10; 10 first. The top droplet should answer the question. Spread
  the values - they must differ.

OUTPUT
Return ONLY valid JSON, no prose, no fences:
{"droplets": [{"title": "...", "body": "...", "excerpt": "...", "links": [{"title": "...", "url": "..."}], "priority": 9}]}
"""

PROFILE = config.read_profile("""**Work context**

The reader is a software engineer working on machine learning infrastructure, with a \
side interest in AI safety and interpretability research.

**Personal context**

They read widely outside work: history of science, philosophy of mind, and long-form \
essays. They cook, cycle, and are learning a second language.

**Top of mind**

Evaluating whether to move into research full-time; following new work on model \
evaluations and on tools for thought.
""")

DEFAULTS: dict[str, str] = {
    "prompt.url_droplets": URL_DROPLETS,
    "prompt.paper_mirror": PAPER_MIRROR,
    "prompt.block_report": BLOCK_REPORT,
    "prompt.report_droplets": REPORT_DROPLETS,
    "prompt.newsletter": NEWSLETTER,
    "prompt.feeds": FEEDS,
    "prompt.essay_pick": ESSAY_PICK,
    "prompt.essay_write": ESSAY_WRITE,
    "profile": PROFILE,
}

_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def render(template: str, **values: object) -> str:
    """Replace {{name}} markers. Unknown markers are left untouched."""
    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        return str(values[key]) if key in values else m.group(0)

    return _PLACEHOLDER_RE.sub(sub, template)
