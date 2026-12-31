# Research and Marketing Operator Guide

This guide covers the assistant's multi-source research orchestrator
and the top-of-funnel marketing tooling that surrounds it. The design
decisions behind it are TR-009 to TR-011 in [tradeoffs.md](tradeoffs.md).

## TL;DR

Every route below except `GET /healthz/research` needs the bearer
token from `.env`. Load it first with `set -a; . ./.env; set +a`.

```bash
# Run a research session and persist it
curl -s -X POST http://localhost:5678/research \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"topic":"agent platforms shipping in 2026"}' | jq .

# Recall recent sessions
curl -s http://localhost:5678/research/sessions \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" | jq .

# Schedule daily content idea passes (uses the last 5 pieces of research)
curl -s -X POST http://localhost:5678/sched \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"id":"daily-content","name":"Daily content ideas",
       "kind":"content_idea","cron":"0 8 * * *"}'
# "cron" also takes "every <n><m|h|d>": n is 5, 6, 10, 12, 15, 20 or 30
# for minutes; 1, 2, 3, 4, 6, 8, 12 or 24 for hours; 1 for days

# Run an existing schedule now (here one with id draft-once)
curl -s -X POST http://localhost:5678/sched/draft-once/run \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN"
```

## Research Orchestrator

`POST /research` runs a multi-source research session and returns
ranked, deduplicated, citation-bearing findings.

### Channels

| Channel | Source | Notes |
|---------|--------|-------|
| `discourse` | Reddit subreddits | Default subs come from the active profile (`reddit.default_subreddits`, else the tracked projects' subreddits). Override with `subreddits`. While Reddit is retired (no credentials) it reads Reddit threads through a site-limited web search instead (source `reddit-web`, about $0.006 a call, engagement unknown), over all of Reddit unless `subreddits` is given (Reddit names only, else 422). `since` drops nothing there: the search ranks by relevance and cites mostly old threads, so each finding carries its estimated age (`metadata.age_days_estimated`) and a thread under 30 days ranks a notch higher. `limit` is the total, at most 20. Without `OPENROUTER_API_KEY` too it is left out of the default channels, and requested explicitly it reports the reason in `errors`. |
| `code` | GitHub repos | Default `min_stars=50`. |
| `discourse_web` (or `web`) | OpenRouter `:online` web search through the proxy's search tier | Returns one synthesized summary finding per call. Needs `OPENROUTER_API_KEY` and a balance above the floor. |
| `academic` | arXiv and Semantic Scholar | Public, no API key. Fans out both in parallel. If one source fails the other's findings are returned; the channel fails only when both do. |
| `triz` | OpenRouter `:online` web search with a TRIZ prompt | Cross-domain analogical reasoning. Finds solutions in adjacent fields with bridge mappings. |

A request without `channels` runs `discourse`, `code` and
`discourse_web`; ask for `academic` and `triz` by name. A channel that
fails is reported under `errors` while the others still return. When
every requested channel fails, `/research` returns 502 with the reason.

### Channel readiness check

```bash
curl -s http://localhost:5678/healthz/research | jq .
```

Returns `{configured_count, total_channels, status, channels: {...}}`
where each channel reports `source`, `configured` (its keys are set),
`usable` (it can answer) and, when not configured, a `reason`. `code` is
usable without `GITHUB_PAT`, at a lower rate limit, so a missing token does
not explain empty results. `discourse_web` and `triz` report source
`openrouter-online` and need `OPENROUTER_API_KEY`. `status` is `degraded`
when a default channel cannot run. This route is public. Use it to
diagnose empty `/research` responses before chasing logic bugs.

The shell wrapper `scripts/tests/research.sh` (also exposed as
`make test-research`) runs this check, posts a sample `/research`
query, and dumps the top 3 findings with confidence flags.

### Request body

```json
{
  "topic": "agent platforms shipping in 2026",
  "channels": ["discourse", "code", "web"],
  "subreddits": ["ClaudeAI", "LocalLLaMA"],
  "limit": 10,
  "since": "30d",
  "min_stars": 50
}
```

`since` is a number and a unit: minutes (`m`), hours (`h`) or days
(`d`), such as `24h` or `90d`. There is no unit for months.

### Response shape

```json
{
  "topic": "...",
  "channels": ["discourse", "code", "discourse_web"],
  "findings": [
    {
      "source": "github",
      "channel": "code",
      "title": "owner/repo",
      "url": "https://github.com/...",
      "relevance": 0.6,
      "summary": "...",
      "metadata": {"stars": 4200},
      "confidence": "low"
    }
  ],
  "errors": {"code": "GitHub repo search failed: ..."},
  "total": 12,
  "session_id": "a1b2c3d4e5f6"
}
```

### Synthesis details

Findings are processed in this order:

1. **URL deduplication**: same URL collapses to the highest-
   relevance entry. When another channel returned the same page, the
   kept finding names it in `metadata.also_in`.
2. **Authority bonus**: GitHub stars (>1000 → +0.1, >5000 → +0.2),
   HN score (>100 → +0.1, >500 → +0.2), arXiv citations (>50 → +0.1,
   >200 → +0.2), Reddit upvotes (>50 → +0.05, >200 → +0.1).
3. **Recency bonus**: metadata.year within 2 calendar years → +0.05.
   A `reddit-web` thread under 30 days old (estimated) also starts at
   0.55, not 0.5.
4. **Score cap**: composite relevance is capped at 1.0. Findings are
   ranked by it, and it is the `relevance` returned and stored.
5. **Confidence flag**: each additional channel that returned the same
   page, or a linked finding with title Jaccard ≥ 0.6, adds 0.05 (at
   most 0.15). A sum ≥ 0.10 → "high", ≥ 0.05 → "medium", else "low"
   (single-source / needs verification). It does not change the ranking.
   - `discourse` and `discourse_web` findings share the channel label
     `discourse`, so the two never corroborate each other.
   - A finding without a URL (a web or TRIZ summary) is always "low"
     and backs no other finding. Its sources are the links in its
     summary; links past the 1500-character cut are listed at its end.

### Persisting and recalling sessions

Every `/research` call persists the session in the `research_sessions`
brain table. Each finding lives in `research_findings`. List recent
sessions:

```bash
curl -s 'http://localhost:5678/research/sessions?limit=10' \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" | jq .
```

Get a single session with all findings:

```bash
curl -s http://localhost:5678/research/sessions/<id> \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" | jq .
```

The `session_id` is short (12 chars) and is included in every
`/research` response. The assistant uses this to recall earlier work
without re-running the fanout. `errors` names the channels that failed;
it is `null` for sessions stored before they were kept.

### Heavy research via tome

For research that needs the full tome plugin (multi-hop digging,
heavy academic synthesis, or TRIZ depth=heavy mode), the assistant
enqueues a task whose description starts with
`research:tome: <topic>` (or the bracket form
`[research:tome] <topic>`).

The bridge script in `scripts/tome_bridge.py` runs on the
operator's local machine where the tome Claude Code plugin lives. It
needs `PROXY_AUTH_TOKEN` in its environment. The make targets read only
that variable from `.env`, not the provider keys or the bot token:

```bash
make tome-bridge          # one polling pass
make tome-bridge-watch    # poll forever
```

The bridge:

1. Polls `/task?status=pending` every 60s (configurable).
2. Matches descriptions against the three accepted formats
   (`research:tome:`, `[research:tome]`, `Research via tome:`).
3. Claims each match, runs `claude --print '/tome:research <topic>'`
   as a subprocess (timeout default 1800s), and posts the output
   back via `/task/{id}/result`.
4. Marks tasks `failed` with diagnostic on timeout (rc=124) or
   non-zero exit. A task with no topic, or a topic over 300 characters
   or with a line break or other control character, is failed without
   running. When the `claude` CLI is missing, tasks stay pending and a one-pass run exits 2.

The topic is queue text, so the bridged session is locked down: only
the `WebSearch`, `WebFetch`, `Skill` and `Agent` tools exist and are
pre-approved (`--tools`, `--allowedTools`, `--permission-mode
dontAsk`), no MCP server config is loaded (`--strict-mcp-config`), and
it runs in an empty temporary directory rather than the repo. No tool
can read files or run commands. The CLI itself attaches any file an
`@path` in the prompt names, before a tool runs, so the bridge writes
every `@` in a topic as `(at)`: `@scope/pkg` is researched as
`(at)scope/pkg`. It writes backticks as `'` for the same reason. The
bridge removes `PROXY_AUTH_TOKEN` from the session's environment, so it
never holds a credential for the queue.

A rejected token is not an outage. When workflows answers 401 or 403,
the bridge logs `rejected the request ... set PROXY_AUTH_TOKEN for the
bridge` rather than `workflows unreachable`, and keeps retrying until
the token is fixed.

A worker that dies after claiming leaves its task `active`. The
heartbeat fails any task still active after `HEARTBEAT_ACTIVE_REAP_HOURS`
(default 6) and reports it in the digest; re-create it to retry.

Setup options:
- **One-off**: `make tome-bridge` after enqueuing a `research:tome`
  task from the assistant.
- **Always-on**: run `make tome-bridge-watch` in a tmux/screen pane,
  or wire it into a systemd user unit / launchd job. A unit that runs
  the script directly gets no `.env`, so give it a file holding only
  what it needs (mode 600) rather than `EnvironmentFile=` on `.env`:

  ```ini
  # ~/.config/systemd/user/clawrange-tome-bridge.service
  [Unit]
  Description=ClawRange tome research bridge

  [Service]
  WorkingDirectory=%h/clawrange
  Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin
  # Contains PROXY_AUTH_TOKEN=<value from .env>. If .env sets another
  # WORKFLOWS_PORT, add WORKFLOWS_BASE=http://localhost:<port> as well.
  EnvironmentFile=%h/.config/clawrange/tome-bridge.env
  ExecStart=/usr/bin/python3 scripts/tome_bridge.py --watch --interval 60
  Restart=always
  RestartSec=10

  [Install]
  WantedBy=default.target
  ```

  Then `systemctl --user daemon-reload` and
  `systemctl --user enable --now clawrange-tome-bridge`; it starts
  without a login only after `loginctl enable-linger $USER`. Rotating `PROXY_AUTH_TOKEN` in `.env` means updating that file and
  running `systemctl --user restart clawrange-tome-bridge`. Read the log
  with `journalctl --user -u clawrange-tome-bridge`.
- **Per-task timeout**: `TOME_BRIDGE_TIMEOUT=600 make tome-bridge`.

The bridge has zero dependencies beyond Python stdlib and the
`claude` CLI on `$PATH`, so it ships and runs anywhere.

## Marketing Orchestrator (extended)

The `marketing` profile seeds five projects on first boot of the
workflows service (the default `starter` profile seeds none). A seeded
project or schedule that you delete is not seeded again; to have it back,
add it with the same slug or id. The five projects:

| Slug | Purpose | Key subreddits |
|------|---------|----------------|
| `claude-night-market` | Plugin marketplace for Claude Code | ClaudeAI, LocalLLaMA, SideProject |
| `skrills` | Syncs skills, commands and MCP servers across coding agents (CLI or MCP) | ClaudeAI, LocalLLaMA, SideProject |
| `simple-resume` | YAML → PDF/HTML resume generator | resumes, cscareerquestions, SideProject |
| `clawrange` | This stack, personal AI ops gateway | ClaudeAI, claudecode, vibecoding, opensourceai, codex, sideprojects, LocalLLaMA, selfhosted |
| `personal-brand` | The operator's AI-systems engineer voice | ClaudeAI, LocalLLaMA, MachineLearning, ExperiencedDevs |

### Generators

| Name | Cron suggestion | What it does |
|------|-----------------|--------------|
| `morning_scan` | `0 8 * * *` | Reddit and GitHub scan tasks per project (queue-only; GitHub only while Reddit is retired) |
| `morning_digest` | `0 8 * * *` (auto-seeded) | Daily outreach rundown: Reddit, Hacker News, GitHub issues and web search, with an LLM read and action items, always delivered to Telegram |
| `weekly_traffic` | `0 8 * * 1` | Stargazer / clone deltas per repo |
| `awesome_lists_watch` | `0 10 * * 3` | PR-target reminders for awesome-lists |
| `custom_scan` | (ad-hoc) | Generic single-topic task emitter |
| `content_idea` | `0 9 * * *` | Turns recent research into 1 idea/project a run, from the 5 newest pieces of research: sessions, finished `research:tome` tasks and research the heartbeat ran. Each gives at most one idea |
| `comment_draft` | (ad-hoc) | Drafts a reply for a specific URL |

#### `morning_digest`: the 8am rundown

Delivered by `morning_digest_generator` (in `workflows/generators/morning.py`).
On a fresh boot with the `marketing` profile, `seed_from_profile`
registers a `0 8 * * *` schedule
in the operator timezone (`SCHEDULER_TZ`, else the profile's
`assistant.timezone`, else UTC), so the morning rundown
fires without manual `/sched add`.

The report always sends. A morning with no evidence still delivers a
short report with a source-health line and a **Setup needed** list, so a
missing message means Telegram failed, not that the scan was quiet.

Sources, each isolated so one outage never empties the report:

- **Reddit**: the union of each project's subreddits and the AI-coding
  extras, last 24h, scored against topics and search_terms, deduplicated
  against `scan_cache`, plus the popular-bonus tier (★) and emerging-sub
  discovery. After 3 consecutive 403/429 responses the run stops calling
  Reddit and says so in the report.
- **Hacker News**: keyless Algolia search, last 24h, linked to the HN
  discussion.
- **GitHub issues**: open issues on other repos that mention a project's
  first search term (last 72h). Works keyless; `GITHUB_PAT` lifts the
  10 req/min limit.
- **Web search**: the OpenRouter `:online` tier looks for forums,
  Lobsters, dev.to, newsletters and awesome-lists. Single-source, so
  these items are labelled "verify before acting".

Every item gets an `E#` ref. One LLM call writes **Today's read and
action items** over that numbered list. It may cite only `[E#]`; the
renderer links known refs and strips unknown refs and every raw URL, so
the model cannot invent a source. Action items say what to do and where,
not what to write. If synthesis fails, the report falls back to action
items ranked by engagement. Rendering lives in `workflows/rundown.py`.

Long reports are split on line boundaries into several Telegram messages
(`telegram.notify_long`), and each chunk is retried with backoff. The
schedule row records the outcome: `delivered N/N msgs (...)` or
`FAILED telegram n/N msgs (...)`. Only after full delivery are posts
marked seen (for every project) and emerging subreddits promoted.

If workflows is down at 08:00, or the machine is asleep, the scheduler
runs the missed digest at boot or on waking, as long as the fire was under
4h ago and no later run covered it. A schedule opts in with `catch_up: true` in the profile
(`CATCH_UP_WINDOW` and `catch_up_ids` in `workflows/scheduler.py`).

Override at runtime with `kwargs` on the schedule:
- `project_slugs`: limit to specific projects
- `extra_subreddits`: replace the default extras list
- `top_per_project`: cap Reddit picks per project (default 4)

#### `repo_issues`: findings filed as GitHub issues

Runs daily at 09:40. It judges each new result of the scheduled research
(`daily-research-pulse`) against every repo in the profile's `repo_issues`
block and opens an issue where the finding is relevant enough. Telegram
gets the link. It does not ask first.

```yaml
repo_issues:
  projects: [skrills, simple-resume]  # slugs from seeds.projects
  min_fit: 7          # of 10: does it belong in this repo
  min_score: 5        # of 10: actionable, and backed by its sources
  max_per_week: 2     # per repo
  label: clawrange-idea
```

- **Token**: `GITHUB_PAT` needs push access to the repos: classic `repo`
  scope, or better, a fine-grained token for just these repos with Issues
  read and write, and Contents and Metadata read.
- **Another repo**: add it to `seeds.projects`, list its slug here, and add
  a research topic for it to `daily-research-pulse`. A running install keeps
  its stored schedule, so change the topics there with `PATCH /sched/{id}`.
- **Not considered**: research you asked for in chat, because the issue may
  be public.
- **Turn it off**: remove the block, or
  `PATCH /sched/repo-issues` with `{"paused": true}`.
- **What it did**: `last_status` on `/sched/repo-issues`. The reason for
  each refusal is in the log (`docker logs msp-workflows | grep repo_issues`).

#### Reddit API access: script-app setup

Without credentials Reddit is **retired**. Reddit stopped issuing
self-service API keys in late 2025 (new script apps need its approval,
and reddit.com/prefs/apps may refuse with "max clients reached"), and
it is ending RSS and keyless access during 2026-2027. So with no
`REDDIT_*` credentials nothing calls Reddit:

- the digest shows `Reddit ✓ retired (no API access)` and records
  `reddit retired`, never an outage;
- the hot pulse reads Reddit through web search instead (below);
- `morning_scan` queues GitHub tasks only;
- `/research` reads Reddit threads for `discourse` through web search
  (below); without `OPENROUTER_API_KEY` it leaves `discourse` out of its
  default channels, and asking for it explicitly returns the retirement
  reason in `errors`. `/healthz/research` says which;
- `POST /scan/reddit` returns 503 and `/scan reddit` replies with the
  reason; the deal rundown skips its Reddit sources.

**Hot pulse through web search.** While Reddit is retired and
`OPENROUTER_API_KEY` is set, `hot_pulse` runs one paid search per
project (about $0.006 each) for Reddit threads in the scanned
subreddits, through the proxy's search tier with the Parallel engine.
A thread is kept when its post id is within `web_max_age_days` (default
10, at most 10) of today's estimated newest id, and when it clears the
usual keyword relevance; picks show `engagement unknown`. The seeded
schedule runs every 2 hours, about 45 searches a day, and the searches
run at most once per `web_min_interval_minutes` (default 60) however
often the schedule is fired. Statuses read
`ok (N picks; web search: P pages, T threads, F fresh)`,
`web search outage, 0 picks (...)` when every search failed, or
`web search held, 0 picks (...)` when the balance floor or the interval
stopped the searches. Without an OpenRouter key the pulse keeps
`reddit retired; web search not configured`. Kwargs: `web_max_age_days`,
`web_max_results` (default 10, held to 1-20), `web_min_interval_minutes`.
Expect a pick or two a day: most search results are older threads.

`discourse_web` uses the plain `:online` search. It finds web pages but
cited no Reddit page when probed on 2026-12-13, so Reddit threads for
research come from `discourse` instead: the same site-limited search
the pulse uses, run once per request over all of Reddit (probed on
2026-12-14: 9 or 10 threads a topic, from topical subreddits the
profile's list lacks). Those threads are mostly old (2026-12-15: 2 of 29
across three topics were under 30 days), so `since` drops nothing here:
each finding is labelled with its age, estimated from its id against the
pulse's stored mark (read, never written; the heartbeat's research tasks,
which have no brain handle, use the seed), and young threads rank higher.
It has its own breaker (`research-site-search`): research runs on demand
with no interval guard, so its failures never hold the pulse.

`REDDIT_PUBLIC_FALLBACK=1` brings back the old keyless JSON and Atom
feed path for as long as Reddit answers it. Devvit is no substitute:
its FAQ sends external scripts and integrations to the Data API, and
its rules allow only Gemini and ChatGPT as LLMs.

If Reddit approves a Data API request, the steps below still apply.

**Step 1: Create the script app**

1. Sign in to Reddit as the account whose voice the bot will speak
   in (for example `u/your-handle`).
2. Visit https://www.reddit.com/prefs/apps and click
   **"are you a developer? create an app..."** at the bottom.
3. Fill in the form:
   - **name**: `clawrange-marketing-bot` (or any identifier you like)
   - **type**: select **`script`**. This is the only OAuth flow
     that supports username and password and works for read-only
     personal use. Do **not** pick `web app` or `installed app`.
   - **description**: optional. e.g. *"Personal marketing-research
     bot. Read-only search across AI-coding subreddits."*
   - **about url**: leave blank or point at your repo.
   - **redirect uri**: required even for script apps. Set it to
     `http://localhost:8080` (it isn't used by the script flow but
     Reddit rejects the form if it's empty).
4. Click **"create app"**. You should land on the app's detail card.

**Step 2: Pull the credentials**

On the app card you just created:
- **client_id**: the short string directly under the app name. It's
  labelled `personal use script` (~14 characters, base62).
- **client_secret**: the longer `secret` field on the same card.
  Click **"edit"** if it's hidden behind a placeholder.

You also need the Reddit account's own credentials:
- **username**: the account you logged in as (e.g. `your-handle`).
- **password**: that account's password. If 2FA is enabled, append
  the current TOTP code with a colon, e.g. `mypassword:123456`,
  per asyncpraw's documented script-app flow. Long-running daemons
  generally disable 2FA on the bot account or use an app-password.

**Step 3: Wire the credentials**

Add to `.env` at the repo root (the file is gitignored):

```dotenv
REDDIT_CLIENT_ID=abc123XYZ
REDDIT_CLIENT_SECRET=longersecretvalue
REDDIT_USERNAME=your-handle
REDDIT_PASSWORD=yourpassword
REDDIT_USER_AGENT="clawrange-marketing-bot/0.1 (by u/your-handle)"
```

The `REDDIT_USER_AGENT` is required by Reddit's API rules. Include
your username so they can contact you about misbehaving bots. The
default value is acceptable but the personalised form is preferred.

**Step 4: Reload the workflows container**

```bash
docker compose up -d workflows      # after make start
# after make start-prod, keep the production overlay:
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d workflows
```

Compose substitutes `.env` values into the container environment when
it creates the container, so recreate it: `docker compose restart`
keeps the old environment. Only variables listed under the service's
`environment:` in `docker-compose.yml` reach the container (the
`REDDIT_*` ones are). No image rebuild needed.

**Step 5: Verify the OAuth path is live**

```bash
curl -s -X POST http://localhost:5678/sched/morning_digest/run \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN"
docker logs msp-workflows --since 30s | grep -i reddit
```

The run's `last_status` must not say `reddit retired`, and the logs must
not say `Reddit OAuth not configured`. Then check that the digest landed in
Telegram. The digest queues no tasks.

**Troubleshooting**

| Symptom | Cause |
|---------|-------|
| `401 Unauthorized` from asyncpraw | Wrong client_id/secret, or app type is not `script` |
| `invalid_grant` | Wrong username or password |
| Empty results despite valid creds | Account has no Reddit history. New accounts hit shadow filters. Use an account with at least one comment / 1+ karma. |
| Rate limit warnings (`429`) with `REDDIT_PUBLIC_FALLBACK=1` | Expected on the keyless path under heavy fan-out. Set creds to upgrade to authenticated rate limits (~60 req/min). |

### Posture

The marketing posture is encoded in each project's `posture` field
and reinforced in `openclaw/soul.md`. Core rules:

1. **Lurk first, comment later**: be a community member before a
   marketer.
2. **Useful comments first**: lead with specifics, code, numbers.
3. **Honest disclaimers beat polish** on r/SideProject and
   r/programming.
4. **Never auto-post**: every draft lands as a `[DRAFT]` task and
   the operator sends it manually after review.
5. **HN for depth, Reddit for breadth**: converts ~3x better,
   reaches ~1/3 the audience.
6. **r/SideProject format**: `[Launch] Name — one-liner ≤100ch`,
   opening, journey, 3-5 features, and ending question.
7. **External article links boost X reach in 2026**:
   Medium/dev.to/Substack/personal blog.

### Operator workflow

```text
morning_scan ──► task queue ──► assistant reviews, enqueues
                                                   comment_draft
                                                          │
                                                          ▼
                                                  [DRAFT] task
                                                          │
                                                  operator reviews
                                                          │
                                                          ▼
                                                  Manual post
```

## Income Ledger

The income loop (TR-014) reviews money weekly. Its input is the ledger
(TR-022), which you fill from Telegram:

```
/ledger add 450 income acme --cat consulting --date 2026-11-20 kickoff
/ledger add 12.50 expense hosting --cat infra
/ledger hours 6 acme
/ledger month            # totals for this month
/ledger undo 2           # records a reversal; nothing is edited
/ledger verify           # recompute the hash chain
```

- **The command must be the whole message.** A `/ledger` line inside a
  longer message records nothing.
- **Use aliases.** `acme` or `gig-01`, lowercase with dashes. Real names
  are refused by the format (no spaces or capitals), but the format
  cannot catch a real name typed in lowercase.
- **Kept out of LLM history.** Replies are code, marked `[ledger]`.
  The proxy drops both the replies and your `/ledger` messages
  (string or content-part turns) from the history it forwards, and
  redacts them in its log line. The weekly review task sees totals only.
  Summaries OpenClaw asks for or stores are covered too. The limit left:
  a part you quote from a reply that is no longer in the request cannot
  be recognized.
- **It is not your books.** Lenders read business bank statements, tax
  returns and accounting-software P&L. Use the ledger for the weekly
  loop, and keep a separate business bank account.
- **Imports**: `ledger.store.import_rows` is idempotent by `source_id`,
  ready for a bank adapter. No adapter ships yet.

## Paper Sleeves

Paper sleeves (TR-023) build a simulated weekly track record next to the
ledger. They never trade, and paper P&L never enters the ledger.

- **Pre-registered.** A sleeve's rule, costs and start cash are hashed
  when it first runs. Changing any of them starts a new track; nothing
  already recorded is rewritten.
- **No lookahead.** The signal uses a completed bar's close, and the
  fill uses the next bar's raw open, with fee and slippage on the traded
  notional. Signal inputs are stored with the signal.
- **Benchmarks.** Each sleeve has a `-bh` track that buys its benchmark
  weights once and holds them, with the same costs.
- **Review.** When the weekly review is queued, it lists each track's
  start, value, return, max drawdown, benchmark return and excess.
  Everything is computed in code; fewer than 4 marks shows `too early`.
  Paper events alone do not stop the "no ledger entries" nudge.
- **Not evidence of skill yet.** A paper record is weak evidence until
  it covers many months and beats its benchmark after costs. A backtest
  is never shown as part of the track.

## Acceptance evidence

The implementation is covered by the unit tests under
`workflows/tests/` (see `test_research.py`,
`test_brain_db_research.py`, `test_marketing.py`,
`test_app.py::TestResearchEndpoint`). Run them with:

```bash
make test-unit
```

For service-level smoke tests, hit `/healthz` and `/research`
directly:

```bash
make health
curl -s -X POST http://localhost:5678/research \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"topic":"hello world"}' | jq .
```
