# Contest Scout — a Gemini tool-using agent traced with Sentry Agent Tracing

Submission for the [Sentry Agent Tracing Challenge](https://dev.to/challenges/sentry-2026-12-02) (DEV Community, December 2026).

Contest Scout is a tiny AI agent that reads public hackathon pages and extracts entry facts
(submission deadline, entry fee, AI policy, eligibility) into a findings list, then writes a short
summary. It makes real model calls and real tool calls, and every run is traced end to end in
Sentry Agent Tracing: one `invoke_agent` span, a `gen_ai.chat` span per Gemini call (created
automatically by Sentry's `GoogleGenAIIntegration` for the Google Gen AI SDK), and one
`gen_ai.execute_tool` span per tool call (`fetch_page`, `save_finding`, `finish`).

## What it does

| Tool | Purpose |
| --- | --- |
| `fetch_page(url)` | Fetches a public page and returns text to the model |
| `save_finding(contest, field, value, source_url)` | Stores one extracted fact |
| `finish(summary)` | Ends the run with a plain-text summary |

The model is `gemini-3.5-flash-lite` (Google AI Studio free tier) through the `google-genai` SDK.
Tracing is sent to Sentry with:

```python
sentry_sdk.init(
    dsn=os.environ["SENTRY_DSN"],
    release=...,
    traces_sample_rate=1.0,
    data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    integrations=[GoogleGenAIIntegration()],
)
```

Each run opens `sentry_sdk.new_scope()` and sets `gen_ai.conversation.id`, so all spans of a run
group into one conversation in Sentry (Explore → Agents → Conversations).

## The bug, the traces and the fix

`SCOUT_MODE=legacy` is the first version of the agent (v0.1.0); `SCOUT_MODE=fixed` is the current
one (v0.2.0). The only change is inside `fetch_page` / `run_tool`.

**v0.1 — legacy (`runs/legacy_run1.txt`)**

* `fetch_page` did `urllib.request.urlopen(url).read().decode(...)` — no timeout, no HTTP status
  handling, and it returned the **whole raw HTML** of the page to the model.
* Trace evidence from Sentry:
  * The first tool call succeeded and fed ~95 KB of raw HTML into the next model call:
    prompt tokens jumped from **345 → 35,890** in one step (×104). Every later step of the run
    carried ~36k prompt tokens (steps 1–4: 35,890 / 35,989 / 36,074 / 36,168).
  * When the model followed the rules link on the page and called
    `fetch_page("https://dev.to/challenges/sentry-2026-12-02/official-rules")`, the server answered
    **404**, `urllib` raised `HTTPError`, the `execute_tool fetch_page` span was marked **error**
    (`error.type: HTTPError`), the exception was captured as an issue (`HTTPError: HTTP Error 404: Not Found`)
    and the whole agent run died after 5 model calls — with **no findings saved**.
* In Sentry this shows up as: a waterfall with 5 chat spans and a red `execute_tool fetch_page`
  span; Tools view with a tool error; the linked error issue with the trace.

**v0.2 — fixed (`runs/fixed_run1.txt`)**

`fetch_page` now:

1. uses a 15 s timeout and a small read cap (2 MB);
2. catches `HTTPError` and any other exception and returns a JSON result
   `{"url": ..., "status": 404, "error": "HTTP 404"}` to the model instead of raising;
3. converts HTML to visible text (drops `script`/`style`/`noscript`/`svg`), collapses whitespace and
   truncates to **6,000 characters**, flagging `truncated: true`;
4. validates that a tool URL is absolute `https://`.

Same task, same pages, after the fix:

| | v0.1 legacy (buggy) | v0.2 fixed |
| --- | --- | --- |
| Model calls | 5, then crash | 7, completes |
| Prompt tokens per step | 345 → **35,890** → … → 36,168 | 345 → 1,881 → … → 2,362 |
| Total prompt tokens | **~144,500** | **~13,100** (−91%) |
| Tool errors | 1 (`HTTPError 404`, run aborted) | 0 (404 returned as data, handled) |
| Findings saved | 0 | 4 |
| Outcome | crashed on a 404 link | summary: deadline 27 Dec 2026, free, AI central, Korea eligibility unknown (rules link 404) |

The 404 page is not a dead end any more: the model receives `{"status": 404, "error": "HTTP 404"}`,
keeps the rest of the run alive, and records `eligibility_korea = unknown` instead of guessing.

## Run it

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt

export SENTRY_DSN="https://<key>@o<org>.ingest.<region>.sentry.io/<project>"
export GEMINI_API_KEY="<Google AI Studio key>"   # free tier

# fixed version
SCOUT_MODE=fixed CONVERSATION_ID="scout-fixed-run1" .venv/bin/python contest_scout.py

# the first, buggy version (same task)
SCOUT_MODE=legacy CONVERSATION_ID="scout-legacy-run1" .venv/bin/python contest_scout.py
```

Default task: check the Sentry Agent Tracing Challenge page
(`https://dev.to/challenges/sentry-2026-12-02`) for deadline, entry fee, AI policy and South Korea
eligibility, and confirm the official rules at
`https://dev.to/challenges/sentry-2026-12-02/official-rules` (this URL answers 404 — the page's
real rules link is `https://dev.to/page/sentry-2026-12-02-contest-rules`; the wrong URL is kept in
the default task on purpose, it is the reproduction of the bug).

## Files

* `contest_scout.py` — the agent (both modes)
* `runs/legacy_run1.txt`, `runs/fixed_run1.txt` — console output of the two runs (per-step token counts)
* `requirements.txt`

## Notes

* No fee, no paid tier: Sentry free Developer plan (Agent Tracing included, 1 user) and Gemini free
  tier only. The DSN is read from `SENTRY_DSN` and is not committed.
* Prompt/response content is sent to Sentry for this demo (`data_collection.gen_ai.inputs/outputs = True`);
  the pages fetched are public hackathon pages only.
