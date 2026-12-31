# ClawRange: Project Instructions

## What This Is

Personal AI ops stack: an OpenClaw assistant (persona rendered from the
active tenant profile) backed by a FastAPI workflows service that owns the brain database, task queue, LLM
proxy, scheduler, and marketing scanners. Runs in Docker on a single host
and optionally exposes the assistant to the internet through a
Tailscale and Caddy gateway.

## Project Structure

- `docker-compose.yml`: OpenClaw and workflows orchestration
- `docker-compose.prod.yml`: production overrides (Tailscale binding)
- `docker-compose.connector.yml`: the optional Claude connector container,
  run as the owner of `data/connector` (`CONNECTOR_USER`, set by
  `make connector-start`)
- `openclaw/`: assistant config: `soul.md` (persona) and `soul-ops.md`
  (ops agent), both rendered and gitignored (`make persona PROFILE=<name>`;
  ops comes from `soul-ops.template.md` plus the profile's `assistant.ops`
  block, with org and location in `.env`; the templates live in
  `workflows/persona_templates/`, the only place the container can read
  them), `HEARTBEAT.md` (the ops
  agent's heartbeat checklist), `sync-heartbeat.sh` (on every container
  start, ensures the heartbeat automation job exists, creating it on a fresh
  state dir with the message the proxy intercepts, caps its tools to the
  `max-ops` allow list and reloads `HEARTBEAT.md` into its scratch, then
  marks the container unhealthy if any other heartbeat job is enabled or
  `openclaw secrets audit` finds a plaintext credential;
  OpenClaw 2026.11.5+ runs heartbeats as ordinary `agentTurn` automations,
  not config; upgrade an older state dir with `doctor --fix` first, see
  `docs/DEPLOYMENT_GUIDE.md`),
  `config/openclaw.json` (rendered over the live config on start by
  `render-config.js`: agents, Telegram binding, tool policy; agents and
  model providers follow the template, so ones added by hand to the live
  file are removed on start and named in the log; no heartbeat
  keys, which 2026.11.5+ rejects; keeps dreaming, self-learning and
  cross-conversation recall off; the proxy `apiKey` is an env SecretRef,
  never the token, and `tools.fs.workspaceOnly` keeps agents' file tools in
  their workspace; `web_search` is the Perplexity plugin, installed once by
  hand, TR-034), `secrets-plan.json` (one-time migration of the
  plaintext auth-profile copy; never run on start, see
  `docs/DEPLOYMENT_GUIDE.md`)
- `workflows/`: FastAPI service:
  - `app.py`: FastAPI entrypoint. `create_app(brain_db=None)` builds an
    app around its own brain (`app.state.brain_db`, routes read it via
    `Depends`) and mounts the routers; uvicorn serves it as a factory
    (`uvicorn --factory app:create_app` in `entrypoint.sh`), so importing
    `app` builds nothing (no `/docs`, `/redoc` or `/openapi.json`). Only
    tests import `app`: chat commands and the heartbeat get the brain,
    profile and scheduler from `llm_proxy` off `request.app.state`
  - `tasks_api.py`: `TaskCreate`/`TaskResult`, shared by `/task` and `!task`
  - `auth.py`: app-wide bearer auth; owns `PROXY_AUTH_TOKEN`; fails closed on
    an empty token or the old `generate-a-token-here` placeholder; only
    `GET /healthz`, `GET /healthz/{research,crm,persona,homelab}`, `GET /tier` and
    `GET /sched[/{id}]` are public
  - `http_auth.py`: `auth_headers`, the one builder that turns a
    profile's `auth` block into outbound request headers (connector
    sources and the REST CRM adapter)
  - `http_body.py`: `json_object`, the JSON-object request body reader
    shared by the routers
  - `clock.py`: `utcnow_iso`, the timestamp format every store writes
  - `state_file.py`: JSON state files (`read_json`, atomic `write_json`) and
    the heartbeat stamp path the digest writes and the watchdog reads
  - `chain_store.py`: the hash-chain check `ledger/store.py` and
    `paper/store.py` share. Never `INSERT OR IGNORE` into their tables: it
    uses up an id, and a gap reads as a deleted row
  - `errors.py`: `describe` (names an exception's type, for logs) and
    `http_reason` (URL-free fetch failure), plus `UpstreamError`, raised
    when a scanner, the LLM tiers or a fetch failed, so callers never read
    an outage as an empty result
  - `rundown.py`, `deals.py`, `deal_sources.py`: daily outreach and
    homelab deal rundowns. `deal_search.py` runs the same deal fetch and
    judging on any product and records nothing; `deals_api.py` serves it
  - `brain.py`, `brain_db.py`: persistent knowledge store and task queue
  - `embeddings.py`: OpenRouter embeddings (`EMBED_MODEL`/`EMBED_DIM`), one
    sqlite-vec table per model, 10-minute backfill job; hybrid search embeds
    the query and falls back to keyword-only
  - `retrieval_eval.py`: offline search eval (hit@k, MRR, nDCG, paired
    bootstrap) over a fixture corpus and golden set with cached vectors in
    `tests/fixtures/retrieval/`; the pre-push pytest run gates production
    and the no-vector fallback (overall and per query tag) against
    `baseline.json`. Real-brain mode keeps its golden set under
    `data/retrieval/` (gitignored)
  - `llm_proxy.py`: the top layer, imported only by `app.py`: OpenAI-compatible
    chat and embeddings routes, `/commands/run`, message parsing, history
    filtering, anti-hallucination guard and the chat race (a `preferred`
    tier, the `claude-sub` subscription, answers alone first unless
    rate-limited; then the free tiers race); dispatches chat commands and
    heartbeats to the modules below
  - `llm.py`: the provider layer: models.json tiers, circuit breaker, balance
    guard (a balance not read for an hour counts as unknown and holds paid
    chat and search), failure notes, background `_llm_call` (tiers in order)
    and web search on the OpenRouter `:online` tier. Holds all tier state;
    patch its names here. Never imports `llm_proxy`, `heartbeat` or
    `chat_commands` (`tests/test_import_layers.py`)
  - `openclaw_envelope.py`: pure: the context OpenClaw writes around a chat
    message (metadata, recent messages, Telegram quotes, summary requests).
    `strip` leaves what the user typed, `known` collects what one request
    and the homelab rows of the alert log say is private, `without_private`
    drops what repeats it (TR-019, TR-022). Its fixture is OpenClaw's real output:
    rebuild it with `tests/fixtures/openclaw/context.mjs` when the image is
    bumped
  - `provider_errors.py`, `reply_filters.py`: pure helpers: rate-limit, reset
    and failure-cause parsing; reply sanitising, garbled and non-answer checks
  - `chat_commands.py`: `/tier`, `!help`, `!task`, `!home`, `!net`, `!persona` (alias
    `!learn`), `/ledger`, `/sched`, `/scan` and `/projects` chat commands
    handled inside the proxy
  - `commands/`: the chat command registry (TR-027), where new commands go.
    `registry.py` has the one matching rule, dispatch, help, history
    markers and menu; `todo.py` is `/todo`, `/todos` and `/shop`.
    `/ledger` is checked before it
  - `heartbeat.py`: heartbeat interceptor (`_handle_heartbeat`, task
    selection and settling, stale-active reaping, proactive scan, thinking
    prompts, soul.md loading) plus the heartbeat-only helpers and state
    moved out of `llm_proxy`; reads the LLM, balance and breaker helpers
    from `llm` at call time. A task `active` longer than
    `HEARTBEAT_ACTIVE_REAP_HOURS` (default 6) is failed; a task that hits
    an LLM outage goes back to pending and is failed on its 6th outage
    cycle (`LLM_RETRY_LIMIT`), its digest line naming each tier's cause
    from `llm.describe_last_failure()`. The `Stale queue:` nudge
    closes from the live queue, never the LLM
  - `digest.py`: hourly heartbeat digest buffer, message planner and the
    heartbeat stamps the watchdog reads. Heartbeat and digest log through
    the `clawrange.*` loggers (`clawrange.heartbeat`, `clawrange.digest`)
  - `research_router.py`: routes heartbeat tasks to the marketing scanners
    and the research orchestrator
  - `scheduler.py`: APScheduler jobs. `generators/`: what they run, one
    module per topic; `__init__.py` holds only the `GENERATORS` registry.
    `common.py` (status rows, delivery wording) and `post_picks.py` (Reddit
    picks) are shared, called as `common.name`; `pulse.py` owns the hot
    pulse's throttle and quiet-hours state. Import everything but
    `GENERATORS` from its topic module
  - `watchdog.py`: heartbeat watchdog — alerts Telegram directly when
    OpenClaw heartbeats stall during active hours. Time it was not running
    itself (the machine slept) is not counted as a stall
  - `reddit_search.py`, `github_search.py`: marketing scanners. Reddit
    without all four `REDDIT_*` credentials is retired (`retired()`):
    no request, reported as retired, never as an outage;
    `REDDIT_PUBLIC_FALLBACK=1` restores the keyless path (TR-028)
  - `reddit_web.py`: Reddit threads through the proxy's site-limited web
    search (`llm.search_citations`, Parallel engine). The hot pulse
    uses it while Reddit is retired; freshness comes from post ids
    measured against a clock estimate of today's newest id, from a stored
    mark that only rises (TR-029)
  - `telegram.py`: Telegram delivery. Every `notify`/`notify_long`
    (workflows' own sends, not OpenClaw's replies) is also recorded in the brain's `alerts` table (TR-030), under the sender
    named by `alert_source` (`scheduler.run_generator` names schedules);
    `private()`/`notify_private` keep a message off the log (homelab
    confirmation codes). `alerts_api.py` serves `GET /alerts`
  - `alert_catchup.py`: every 5 minutes, sums up messages Telegram never
    took in one message once it is reachable (TR-033); a failed report is
    settled once its `catch_up` schedule delivers a new one before its next
    regular fire. `connectivity.py`:
    the "is this machine online" probe the homelab watch asks before
    calling Home Assistant or Kuma unreachable
  - `tenant_profile.py`: declarative profile loader/validator/env-resolver
  - `persona.py`: render `soul.md` and `identity.md` from a profile's
    persona/identity blocks. Compose the non-destructive `## Learned`
    overlay and atomically `render_all` to the configured targets
  - `persona_learning.py`: meta-learning pipeline: `propose`/`approve`/
    `reject`, brain↔`learned.yaml` overlay (`seed_overlay`/`export_overlay`/
    `load_overlay`), flagged outcome-signal scan
  - `persona_api.py`: `/persona/*` router (propose/approve/reflect/render/
    health), mounted in `app.py`
  - `connectors/`: source→transform→sink registry (`http_csv`,
    `login_scrape`, `leads_clean`, `crm` sink, `run_connector`)
  - `crm/`: pluggable `CRMAdapter` (SQLite default and REST seam) and
    read-only query templates / NL router (`crm/query.py`)
  - `crm_api.py`: `/crm/*` router (mounted only when profile defines `crm`)
  - `homelab/`: pull-only homelab watch over Home Assistant REST, the
    Uptime Kuma status page and the monitoring stack's router census
    (`scanjson`, on the internal `clawrange-homelab` network only workflows
    joins). Pure core (`models`, `parse`, `findings`, `report`, `actions`)
    and shell (`config`, `sources`, `service`). State lives in the
    `homelab_state` table, never brain pages; `!home`/`!net` replies carry
    `[homelab]`, which the proxy strips from forwarded history. HA actions
    are an empty-by-default allowlist with hard-denied domains and a
    Telegram-only confirmation code. See `docs/homelab-guide.md`
  - `homelab/security.py` (pure) and `homelab/security_service.py`: the
    security summary, the RouterOS hardening plan (text only, never run)
    and monitoring overrides in `homelab_state` key `settings`, changed only
    by a proposal confirmed with a Telegram code from `homelab/codes.py`
    (TR-032)
  - `homelab_api.py`: `/homelab/*` and `/healthz/homelab` (mounted only
    when the profile defines `homelab`)
  - `ledger/`: income ledger (TR-022). Pure core (`models`: amounts in
    integer cents, aliases, hash chain, aggregates) and shell (`store` on
    `BrainDB.conn`, table `ledger_entries` kept append-only by triggers,
    reversals instead of edits, `import_rows` seam for bank adapters;
    `service`: the `/ledger` command, active only when the profile has a
    `ledger` block). Replies carry `[ledger]`; the proxy drops those
    replies and earlier `/ledger` user turns from forwarded history. The
    weekly `income_review` is gated on new entries in code and gets
    per-book totals only
  - `paper/`: paper-trading sleeves (TR-023), never trades. Pure core
    (`models`: the `paper` block, rule hash, canonical JSON; `rules`:
    `sma_trend`, `dual_momentum`, weekly bars; `fills`: rebalance,
    distributions, marks; `replay`: bars plus stored events to the next
    events) and shell (`sources`: Kraken public OHLC and Tiingo EOD,
    `TIINGO_API_KEY` as a header only; `store`: `paper_events`, append-only
    by triggers with its own hash chain; `service`: the daily
    `paper_sleeves` run and review lines). A sleeve's rule is registered by
    hash: any edit starts a new track. Each sleeve has a `-bh` benchmark
    track. Fills land at the raw open of the first bar
    that opens after the signal was stored. The weekly review gets
    per-track aggregates only, and paper events never count as ledger
    activity
  - `tests/`: pytest suite (app, brain, llm, llm_proxy, marketing, telegram,
    profile, persona, persona_api, persona_learning, connectors, crm,
    crm_api, lifespan)
- `deerflow/`: DeerFlow research agent config (optional, OpenRouter)
- `connector/`: the Claude connector (TR-026), a FastMCP server and the only
  public route into the stack: GitHub OAuth, then
  `CONNECTOR_ALLOWED_GITHUB_LOGINS` on every request. It calls workflows
  with the proxy token. `controls.py` mirrors the Telegram chat commands
  through `POST /commands/run` (TR-031): HA actions still need the code
  that only reaches Telegram, and persona approval is not exposed.
  `security_tools.py` adds the security summary, the hardening plan and
  monitoring changes confirmed with a Telegram code (TR-032).
  `alerts_recent` shows what went to Telegram (connectors cannot push,
  TR-030); `stack_status` carries the
  last day's alerts and a week's undelivered count too. A new tool needs a
  line in `connector/tests/test_routes.py`, which checks its path against
  the real workflows routes. See
  `docs/claude-connector.md`
- `flasharb/`: Foundry project for a flash-loan arbitrage contract. Internal
  review only: read `flasharb/AUDIT.md` before deploying. `flasharb/lib` is
  git submodules
- `scripts/`: Bash scripts for lifecycle and testing. `grant.sh` copies one
  file into `data/openclaw-grants`, the only host files OpenClaw can read
  (TR-024). `check_env.sh` refuses a `.env` line the shell would run or fail
  on, and warns about a value it would change, by line and name, before start and every make target that reads
  `.env`
- `tests/`: Python validation suite (`validate_stack.py`)
- `docs/`: testbed and deployment guides, the multi-tenant, homelab
  (`homelab-guide.md`) and research/marketing operator guides,
  `tradeoffs.md` (decision journal).
  Plans and specs are working files: record the lasting decisions in
  `tradeoffs.md` when the work ships, then delete them. `docs/archive/`
  is gitignored for local scratch

## Key Conventions

- All LLM calls route through the workflows `llm_proxy` (which fans out
  to OpenRouter and the `claude-sub` bridge). Never call
  Anthropic/OpenAI/ByteDance APIs directly: Claude is reached only
  through `scripts/claude_bridge.py`, which drives the operator's
  logged-in `claude` CLI in tmux (subscription, not API credit).
  One exception: OpenClaw's `web_search` calls OpenRouter directly, outside
  the proxy's balance floor (TR-034).
- Shell scripts use **Bash** (`#!/usr/bin/env bash`) and must work on
  macOS and Ubuntu.
- Python tooling is uv-managed: ruff, mypy, and pytest run via `uv run`
  against the dev group pinned in `uv.lock` (see `pyproject.toml`).
  Pre-commit enforces ruff, ruff-format, and mypy on every commit and the
  full pytest suite at pre-push; `make lint` mirrors the commit gate.
  `make setup` (or `make hooks`) installs both git hooks.
- Docker images are pinned (`ghcr.io/openclaw/openclaw:2026.11.6`, and
  `python:3.12.16-slim-trixie` under `workflows/Dockerfile`). Bump them
  on purpose; never switch back to `:latest`.
- `.env` is gitignored. `.env.example` is the template.
- OpenClaw runs internally on port 18789, mapped to host port 3000.
- Ports bind `127.0.0.1` plus `DOCKER_HOST_IP` (docker0, for sibling
  compose projects); prod adds `TAILSCALE_IP`. Never `0.0.0.0`: under WSL
  mirrored networking that is LAN-reachable.
- Dev compose bind-mounts `./workflows` and runs `uvicorn --reload`; prod
  (`make start-prod`) runs the baked image without reload, so code changes
  need a rebuild.
- Workflows runs on port 5678.
- DeerFlow runs via its own docker-compose (multi-service), connected to
  `msp-network`.
- Single uvicorn worker is a hard requirement: APScheduler 3.x (pinned
  `<4`) runs in single-process mode.
- Brain database lives at `data/brain/brain.db` (bind-mounted into the
  workflows container at `/data/brain.db`).

## Common Commands

```bash
make setup            # hooks and a new .env with both tokens generated
make start            # build the image (falls back to the existing one), bring up OpenClaw and workflows
make restart          # dev stack only; brings back a connector that was running
make start-full       # include DeerFlow
make start-prod       # bind to 127.0.0.1, DOCKER_HOST_IP and Tailscale IP; waits for OpenClaw
make test             # run validation suite
make test-unit        # pytest workflows/tests/ in parallel (PYTEST_WORKERS=0: serial)
make retrieval-eval   # compare search configs offline (fixture golden set)
make retrieval-harvest   # real brain searches -> data/retrieval/golden.json
make retrieval-eval-brain # same matrix on the real brain (label queries first)
make health           # quick curl health checks
make claude-bridge    # host bridge for the claude-sub tier (or the systemd unit, docs/DEPLOYMENT_GUIDE.md)
make logs             # tail docker logs
make connector-start  # Claude connector (connector-stop, connector-logs, connector-test)
make grant P=<path>   # let OpenClaw read one file (make grants, make revoke NAME=<name>)
make test-todo-live   # live /todo and /shop round trip against Home Assistant
make arb-test         # all flasharb tests (fork tests skip without MAINNET_RPC_URL)

# Python quality — uv-managed (ruff + mypy + pytest via pyproject.toml/uv.lock)
make lint             # ShellCheck + ruff + mypy (mirrors the pre-commit gate)
make compose-check    # validate every compose file (pre-commit and CI run it)
make format           # check YAML/JSON + ruff format (no writes)
make format-fix       # apply ruff formatting + safe auto-fixes
make typecheck        # uv run mypy workflows scripts tests
make py-lint          # uv run ruff check .
```

## API Endpoints

Every route requires `Authorization: Bearer $PROXY_AUTH_TOKEN` except
`GET /healthz`, `/healthz/{research,crm,persona,homelab}`, `GET /tier`, `GET /sched`
and `GET /sched/{id}` (polled by the homepage dashboard). Anonymous `/sched`
reads omit `kwargs` and reduce `last_status` to `ok`/`failed`. An unset
token fails closed (401), and `scripts/start.sh` refuses to start the
stack without one. There is no `/docs`, `/redoc` or `/openapi.json`.

**Health and tiers**
- `GET  /healthz` (port 3000): OpenClaw health
- `GET  /healthz` (port 5678): Workflows health. Always 200 while the
  process serves; `status` is `ok` or `degraded`, `problems` names the
  broken parts (`db`, `vector_search`, `scheduler`, `profile`, `crm`), plus
  `brain` (page and vector counts, `vector_search`), `scheduler` and
  `profile` blocks (`profile` also covers a failed seed) and `crm` (null
  without one). Anonymous callers get the problem names but no error
  text; a bearer-token request gets the detail. A maintenance job whose
  last run crashed counts as a `scheduler` problem until it next succeeds
  (`scheduler.failing_jobs`, bearer only) and adds one digest line a day.
- `GET  /tier`               : current tier status and balance
- `POST /tier/notify`        : push tier status to Telegram

**LLM proxy**
- `POST /v1/chat/completions`: OpenAI-compatible chat (port 3000 via
  OpenClaw, or port 5678 directly on workflows)
- `POST /v1/embeddings`: OpenAI-compatible embeddings through OpenRouter
  with the configured `EMBED_MODEL`, for any bearer-token client

**Task queue**
- `POST /task`               : create task
- `GET  /task`               : list tasks (optional `?status=`)
- `GET  /task/{id}`, `POST /task/{id}/claim`, `POST /task/{id}/result`
  (`status` is `completed`, `failed` or `blocked`), `DELETE /task/{id}`

**Brain (persistent knowledge)**
- `GET /brain/search` (500 when the index is broken, never an empty
  result), `GET /brain/tags`, `GET/POST /brain/pages`
- `GET/DELETE /brain/pages/{slug}`; per page `GET/POST .../timeline`,
  `GET/POST .../links`, `DELETE .../links/{link_id}`, `GET/POST .../tags`,
  `DELETE .../tags/{tag_name}`, `GET .../versions`, `GET .../chunks`,
  `GET .../graph`. See `workflows/brain.py`. Slugs may contain `/`
  (`client/acme`) but not end in a sub-resource name
  (or `/links/<x>`, `/tags/<x>`); search `mode` is `hybrid` (default), `keyword` or
  `vector`; graph `depth` defaults to 2, capped at 5, and
  at most 500 pages come back (`truncated` says when more were left out). No embeddings route lives
  here: the backfill job writes page vectors, and `POST /v1/embeddings`
  is the only embeddings endpoint.

**Marketing orchestrator**
- `GET/POST/DELETE /projects` and `/projects/{slug}`
- `GET/POST/PATCH/DELETE /sched` and `/sched/{id}`, `POST /sched/{id}/run`
  (returns `{status: ok|delivery_failed|error, schedule_id, last_status}`)
- `POST /projects` and `POST /sched`: an unknown field, or an id or slug no
  URL can reach, is 422; a subreddit name that cannot exist is 400. A
  deleted seed is remembered in `source_marks` and stays deleted until its
  slug or id is added again
- `/sched/{id}` accepts a schedule's id or its name (an id wins). A name
  already in use, a repo already tracked or a resume that cannot register
  its job is 409
- `PATCH /sched/{id}` takes `cron`, `kwargs` (an object) and `paused`, alone
  or together: the edit is applied first, the pause or resume last. A bad
  edit is 400 and changes nothing, an unknown field is 422, an unknown id is
  404. A cron with both day-of-month and day-of-week needs both to match.
  A schedule missing a required kwarg or one that can never fire is 400
- `POST /scan/reddit`, `POST /scan/github`, `POST /scan/web`: a scan whose
  upstream failed returns 502 with the reason, never an empty 200; a
  retired Reddit returns 503 with the reason

**Research orchestrator**
- `POST /research`: multi-source research across up to 5 channels
  (`discourse` Reddit, `code` GitHub, `discourse_web` OpenRouter
  `:online` web search, `academic` arXiv and Semantic Scholar, `triz`
  cross-domain); a request without `channels` runs `discourse`, `code`
  and `discourse_web`. While Reddit is retired, `discourse` reads Reddit
  threads through a site-limited web search (all of Reddit unless the
  request names `subreddits`) and is left out only when
  `OPENROUTER_API_KEY` is unset. Dedup, ranking, triangulation, and confidence
  flags. Persists a session and returns `session_id`. Partial channel
  failures land in `errors` (`partial: <source>: ...` when a channel lost one
  of its sources); when every channel fails it returns 502.
- `GET /research/sessions`: list recent sessions, newest first
- `GET /research/sessions/{id}`: full session with all findings and the
  `errors` of failed channels (null for sessions stored before they were kept)
- `GET /healthz/research`: `degraded` when a default channel cannot run;
  per-channel configured/usable/source/reason
  report so operators can diagnose empty results. `discourse_web` and
  `triz` report source `openrouter-online` and count as configured only
  when `OPENROUTER_API_KEY` is set.
- See `workflows/research.py` for synthesis logic and
  `docs/research-and-marketing.md` for the operator guide.

**Claude subscription bridge (local-only, `claude-sub` tier)**
- `scripts/claude_bridge.py` (`make claude-bridge`) answers
  `POST /v1/chat/completions` on 127.0.0.1 and `DOCKER_HOST_IP`, port
  8790, behind `CLAUDE_BRIDGE_TOKEN`; the workflows container reaches it
  as `host.docker.internal`. Stdlib only.
- Each request gets a throwaway tmux `claude` session: the request is
  rendered into `--system-prompt-file` (nothing untrusted is typed),
  `--tools ""`, `--safe-mode`, `--strict-mcp-config`,
  `--permission-mode dontAsk`, the advisor tool off, an empty 0700
  working directory and a minimal env. The reply comes from the session
  transcript; error records map to 429/503/502/504, never reply text,
  with a string `error.code` (`busy`, `bad_reply`, `login_expired`,
  `timeout`, `rate_limit`). The proxy skips the tier without a breaker
  hit on `busy` (a full queue, 503 not 429) and `bad_reply`. The proxy
  sends `X-Deadline-Seconds` so the bridge answers or fails before the
  caller gives up. A caller that hangs up (a lost race) gets its session
  killed; a stop (SIGTERM, SIGINT or a hangup) or the next start sweeps leftover prompt
  files, transcripts and sessions.
- OpenClaw's tools stay OpenClaw's: `tools` become a `<tool_calls>`
  contract and the reply becomes OpenAI `tool_calls`. Night-market's
  injection patterns are redacted from tool results (structural markup
  only from other turns). `!sub` forces the tier; `!claude` is still
  OpenRouter paid.

**Tome bridge (local-only)**
- `scripts/tome_bridge.py` polls the workflows task queue for
  tasks tagged `research:tome:` and runs them through the operator's
  local `claude /tome:research` session. Stdlib only, no deps. The
  topic is untrusted queue text, so the session gets only `WebSearch`,
  `WebFetch`, `Skill` and `Agent` (`--tools`/`--allowedTools`,
  `--permission-mode dontAsk`, `--strict-mcp-config`) and runs in an
  empty temp directory, never the repo. It never sees `PROXY_AUTH_TOKEN`
  (the bridge strips it) or the rest of `.env` (the make targets read
  only the token; a systemd unit uses a token-only `EnvironmentFile`).
- Make targets: `make tome-bridge` (one pass) and
  `make tome-bridge-watch` (poll forever).

**CRM (lead-crm profile, mounted only when the profile defines `crm`)**
- `POST /crm/query` `{prompt}`: NL question → `{answer, template, params, rows}`
- `POST /crm/query/run` `{template, params}`: run a query template directly
  (both query routes are 501 on the REST adapter)
- `GET  /crm/templates`: list available query templates
- `GET  /crm/leads?status=&limit=`: list leads, with `truncated`; 409 when
  a REST CRM has no `list` endpoint
- `POST /crm/sync/{connector_id}`: run a connector now → counts
  (`written` = `new` + `changed`; `rejected` = refused by the CRM); 502 when rows
  were fetched and none could be kept, 409 while that connector is already
  syncing (API or schedule)
- `GET  /healthz/crm`: CRM adapter health (`status`, `adapter`, `leads`
  only; never the DB path or REST base URL), connectors and templates;
  503 when the adapter reports an error
- See `docs/multi-tenant-guide.md` for profile authoring.

**Persona & meta-learning (profile-driven, identity block optional)**
- `POST /persona/propose` `{kind, target, content, source}` (the same open
  learning comes back with `duplicate: true`): queue a
  persona/identity enhancement as a pending learning and `[DRAFT]` task
- `GET  /persona/proposals?status=`: list the active profile's proposals
- `POST /persona/proposals/{id}/approve`: approve → append and atomic re-render
- `POST /persona/proposals/{id}/reject`: reject (idempotent)
- `POST /persona/render`: re-render current profile to its targets
- `POST /persona/reflect`: on-demand reflection (source=`reflect`); 502 when
  no LLM tier answered. The prompt never holds conversations
- `GET  /persona/identity`, `GET /persona/soul`: current rendered text
- `GET  /healthz/persona`: profile, pending count, target names and
  `writable` (per target group, whether a render could replace every
  file it writes; no paths)
- Render via `make persona PROFILE=<name>` (`make profile` renders the
  same files and also sets `CLAWRANGE_PROFILE` in `.env`). Export approved learnings with
  `make persona-export`. Offline loop demo via `make persona-demo`.
  `PERSONA_SIGNAL_LEARNING=1` enables the flagged outcome-signal source.
  See `docs/multi-tenant-guide.md` for profile authoring.

**Homelab watch (mounted only when the profile defines `homelab`)**
- `GET  /homelab/status`: live observation summary per source; HA counts
  match the daily report (`unavailable` and `unknown` exclude the
  `ignored` entities)
- `GET  /homelab/security` (`?new_days=` 1 to 90) and
  `GET /homelab/security/plan`: security summary and hardening plan
- `GET  /homelab/settings`, `POST /homelab/settings/propose`
  `{kind, op?, name?, value?, dry_run=true}` and
  `POST /homelab/settings/confirm {code}`: monitoring overrides (400 bad
  change, 403 bad code, 409 stale, 429 a code was sent too recently)
- `POST /homelab/watch`: run the watch now (same as the `homelab_watch`
  schedule, every 5 min)
- `GET  /homelab/mutes`, `POST /homelab/snooze {target, minutes}`,
  `POST /homelab/quiet {minutes}` (TR-031): snooze one HA entity or Kuma
  monitor (up to 7 days, 20 at once; `ha:`/`kuma:` prefixes) or every
  watch alert (up to 4 hours from the start; a new stretch needs a watch pass in
  between); 0 ends either. Alerts are
  put off, never lost. 409 when no source is configured
- `GET  /healthz/homelab`: public; per source `configured`, `ok` (null when
  unconfigured), `last_success`, `failures`; error text only with the
  bearer token; never URLs. `degraded` when a source fails or the last
  run is older than 15 min; also while this machine is offline (problem
  `offline`) or a stored monitoring change is unreadable
  (`settings_unreadable`)
- Chat: `/home`, `/home <text>`, `/net`, `/home do <domain.service>
  <entity_id>` and `/home confirm <code>` (these two as the whole message only, the
  others also as its last line; `!` forms
  also parse, but OpenClaw swallows any message starting with `!` as its
  shell shortcut, so Telegram users need the `/` forms). Settings:
  `HA_URL`, `HA_TOKEN` (workflows only, never OpenClaw),
  `HOMELAB_KUMA_URL`, `HOMELAB_CA_CERT`, `HOMELAB_CENSUS_URL`; unset means
  that source is off. `HOMELAB_HA_LOCAL` points at a gitignored YAML file
  under `config/homelab/` that adds real entity ids to `ignore_entities`
  and `actions` (never put them in a committed profile). Activation runbook: `docs/homelab-guide.md`.

**Ledger (chat only, mounted when the profile defines `ledger`)**
- No HTTP routes. `/ledger add <amount> income|expense <alias> [--cat <category>]
  [--date YYYY-MM-DD] [note]`, `/ledger hours <h> <alias>`,
  `/ledger undo <id>`, `/ledger list [n]`, `/ledger month [YYYY-MM]`,
  `/ledger verify`, each as its own message. Use client aliases, never
  real names.

**Paper sleeves (no routes, mounted when the profile defines `paper`)**
- The `paper_sleeves` schedule (daily 06:30, `catch_up`) advances every
  sleeve to its newest completed weekly bar. Silent on success; at most
  one Telegram line a day on failure. `TIINGO_API_KEY` unset means the
  ETF sleeve reports `not configured` and the crypto sleeve still runs.

**Chat commands for the connector (TR-031)**
- `POST /commands/run {text}` (text up to 8000 characters): answers one
  chat command through the same path a Telegram turn takes and returns
  `{handled, reply}` with the reply's marker line dropped. Text that is
  not a command returns `handled: false` and never reaches an LLM; the
  heartbeat is not a command here. `/ledger` is refused (403): the ledger
  stays Telegram only (TR-022). Bearer only

**Alert log (TR-030)**
- `GET /alerts?hours=24&limit=20&source=`: messages workflows sent to
  Telegram, newest by last attempt first, each with `source`,
  `delivered` and `attempts` (a failed send retried with the same text
  within 24 hours keeps one row), plus `returned` and `total` for the
  window, and `undelivered` and `oldest_undelivered_at` over
  `undelivered_hours` (default `hours`). `hours` and `undelivered_hours`
  1 to 720, `limit` 1 to 200. Bearer only. Rows are
  pruned 30 days after their last attempt; homelab confirmation codes are
  never recorded. `caught_up_at` is set on a row that reached the owner
  through a catch-up summary or its sender's later message (TR-033); it
  counts as delivered. A report of which only some parts arrived is two
  rows: the parts that arrived, and the missing ones marked
  `(part N of M)`, with `(parts 1, 2 and 3 of 4 missing)` first when there
  are several.

**Deal search**
- `GET /deals/search?query=&great_price=&condition=&exclude=&sources=&limit=`:
  eBay and Slickdeals listings for any product, cheapest first, flagged ones
  last (`exclude` and `sources` repeat). Bearer only; never returns the eBay
  keys. A failed source is named in `sources`; 502 when none answered

**Canary**
- `POST /webhook/test`: echo payload back

## Research and Marketing Conventions

- **Citation discipline**: every factual claim the assistant makes must
  cite a URL from a recent `/research` finding. Single-source
  claims are flagged "needs verification".
- **Marketing posture**: useful comments first. Product mentions
  only when directly relevant. Drafts queue as `[DRAFT]` tasks for
  human approval: never auto-post.
- **Tracked projects**: `claude-night-market`, `skrills`,
  `simple-resume`, `clawrange`, `personal-brand` (the operator's
  AI-systems voice).
  Seeded from the active profile by `seed_from_profile` on startup
  (the `marketing` profile defines them; the default `starter` has none).
- **Heavy research**: when a question needs academic literature,
  TRIZ analogies, or multi-hop digs, queue a `research:tome` task
  for the local Claude Code session to handle via `/tome:research`.

## When Modifying

- New workflow endpoints go in `workflows/app.py` (or a new module
  registered with `app.include_router`).
- New chat commands go in `workflows/commands/` as a module imported by
  `commands/__init__.py`, plus a `customCommands` entry in `openclaw.json`
  (a test compares the two). Do not add them to `chat_commands.py`.
- New scheduled generators go in the matching topic module of
  `workflows/generators/` (or a new one) and must be added to the
  `GENERATORS` registry in `generators/__init__.py`.
- New connector kinds go in `workflows/connectors/` and must be registered
  in `connectors/__init__.py` AND mirrored in `tenant_profile.KNOWN_*_KINDS`
  so a profile fails validation at load time, not at first cron fire.
- New CRM backends implement `crm.adapter.CRMAdapter` and register in
  `get_adapter`. Tenant-specific config belongs in a profile YAML, never in
  Python. The generic core/template must stay free of any one operator's
  identity.
- New test scripts go in `scripts/tests/<name>.sh` and get a Makefile target.
- Pytest unit tests go in `workflows/tests/test_*.py`. Ask for the
  `brain_db`, `app` and `client` fixtures, or `db` for a bare brain (fresh
  per test, from `conftest.py`); never share a module-level app or
  `TestClient`.
  Helpers several modules need go in `workflows/tests/helpers.py`. The
  suite runs in parallel (pytest-xdist: `make test-unit`, the pre-push
  hook and CI pass `-n auto`), so a test must not write a fixed path
  outside `tmp_path` or depend on another test's state.
- Persona edits to `openclaw/soul.md` should keep responses tight
  (Telegram is the main channel: short, actionable messages).
- DeerFlow config must use `base_url: https://openrouter.ai/api/v1`
  for all models.
- Pre-commit hooks run on commit. Do not bypass with `--no-verify`.
