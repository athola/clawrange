# ClawRange

Personal AI ops stack for [@athola](https://github.com/athola). Wraps an
OpenClaw assistant around a FastAPI workflows service that holds the
persistent brain, task queue, scheduler, and marketing scanners.
Designed to run on a single machine (laptop, ThinkCentre, or droplet) and
optionally exposed to the public internet through a Tailscale and Caddy
gateway.

## Stack

| Service | Purpose | Port |
|---------|---------|------|
| [OpenClaw](https://github.com/openclaw/openclaw) `2026.11.6` | AI assistant gateway: routes Telegram and chat messages through the LLM proxy | 3000 |
| Workflows (FastAPI) | Brain DB, task queue, LLM proxy, scheduler, Reddit/GitHub scanners | 5678 |
| [DeerFlow](https://github.com/bytedance/deer-flow) | Deep research agent (optional, `make start-full`) | 2026 |

`make test-ollama` also probes a local [Ollama](https://ollama.com/) on
port 11434 if you run one; the stack does not start it.

## Requirements

- Docker 24+ and Docker Compose v2
- 8 GB free RAM (the workflows container is capped at 128 MB, OpenClaw at
  2 GB)
- [OpenRouter API key](https://openrouter.ai/settings/keys) with $10+ balance
- Optional: a logged-in `claude` CLI and tmux for the `claude-sub`
  tier (`make claude-bridge`), Telegram bot token, Reddit
  script-app credentials (Reddit now approves these by hand; without
  them the Reddit source is retired), GitHub PAT: see `.env.example`

## Quick Start

```bash
make setup          # creates .env with generated tokens, installs git hooks
# edit .env: add OPENROUTER_API_KEY
make env-check      # says what .env still needs
make start          # bring up OpenClaw and workflows
make health         # confirm both services answer /healthz
make test           # run the validation suite
```

`make start` refuses to start with `PROXY_AUTH_TOKEN` or
`OPENCLAW_GATEWAY_TOKEN` empty; `make setup` generates both. Values in
`.env` that hold spaces or shell characters need quotes, and `make start`
names the line of any that lack them. On a fresh clone it also renders `openclaw/soul.md` from the active
profile before the containers start.

To see one real end-to-end run (scheduler, LLM proxy and Telegram), fire
a seeded job instead of waiting for its cron. The default `starter`
profile seeds no jobs. The `marketing` example does: `/sched` lists them,
and `morning_digest` always sends a report:

```bash
set -a; . ./.env; set +a                                  # load PROXY_AUTH_TOKEN
curl -s localhost:5678/sched                              # seeded jobs
curl -s -X POST localhost:5678/sched/morning_digest/run \
  -H "Authorization: Bearer $PROXY_AUTH_TOKEN"            # run one now
curl -s localhost:5678/tier                               # tier and balance
```

No message after that one means delivery failed, not that nothing
matched. Its `Setup needed` block names any missing credential. Other jobs
can be silent when all is well, or only queue tasks.

**Upgrading an existing install** from an older OpenClaw pin: run the
doctor step in [Upgrading OpenClaw](docs/DEPLOYMENT_GUIDE.md#upgrading-openclaw)
before the first start, or the container stops at start.

## What's inside

- **Profiles.** Persona, identity, tracked projects, schedules,
  connectors and CRM are profile YAML under `config/profiles/<name>/`,
  selected by `CLAWRANGE_PROFILE`. Examples: `starter`, `marketing`,
  `lead-crm`, `chief-of-staff`.
- **Approval-gated persona learning.** `/persona <feedback>` queues a
  `[DRAFT]` proposal; approved ones re-render the persona and export to
  git with `make persona-export`.
- **Tiered LLM proxy.** OpenAI-compatible `/v1/chat/completions` and
  `/v1/embeddings`. The preferred tier (`claude-sub`, your subscription)
  answers alone first when it is set up; the free tiers race after it, with
  a balance floor and circuit breakers.
- **Research.** `POST /research` fans out across Reddit, GitHub, web,
  academic and TRIZ channels with citation flags; `research:tome:` tasks
  run through your local Claude Code via `scripts/tome_bridge.py`.
- **Scheduled generators.** 18 kinds of job: scans and content ideas
  queue drafts as tasks, digests and reports go to Telegram, and
  research worth keeping can become a GitHub issue in your own repos.
  Nothing is posted anywhere else.
- **Heartbeat.** An OpenClaw automation job every 10 minutes, answered in
  Python: works one task, reaps stuck ones, sends an hourly digest.

```
[OpenClaw:3000] ──► [Workflows:5678] ──► brain.db (SQLite)
                         │                    │
                         ▼                    ▼
              OpenRouter / claude-sub    APScheduler
                  (LLM tiers)            (generators, scanners)
```

## Documentation

| Page | For |
|------|-----|
| [docs/multi-tenant-guide.md](docs/multi-tenant-guide.md) | Writing a profile: persona, connectors, CRM, schedules, meta-learning |
| [docs/research-and-marketing.md](docs/research-and-marketing.md) | Running research, the tome bridge, and the marketing generators |
| [docs/TESTBED_GUIDE.md](docs/TESTBED_GUIDE.md) | A local testbed |
| [docs/DEPLOYMENT_GUIDE.md](docs/DEPLOYMENT_GUIDE.md) | Tailscale and Caddy deployment, upgrades, troubleshooting |
| [docs/claude-connector.md](docs/claude-connector.md) | Using ClawRange from Claude (claude.ai, Claude Duet, Claude Code) as a custom connector |
| [docs/homelab-guide.md](docs/homelab-guide.md) | Watching Home Assistant, Uptime Kuma and the network: setup, commands, rollback |
| [docs/tradeoffs.md](docs/tradeoffs.md) | Design decisions and what each gave up |
| [docs/lessons-learned.md](docs/lessons-learned.md) | What went wrong, and what it taught |
| [CLAUDE.md](CLAUDE.md#api-endpoints) | Every HTTP route, and conventions for changing the code |
| [CHANGELOG.md](CHANGELOG.md) | Changes per release, with upgrade notes first |

## Testing

**Live tests** (require running services):

```bash
make test            # full validation suite via scripts/tests/all.sh
make test-openclaw   # OpenClaw layer only
make test-workflows  # Workflows endpoints (health and canary webhook)
make test-deerflow   # DeerFlow research layer
make test-research TOPIC="..."   # one /research fan-out
```

**Offline** (no services required):

```bash
make validate        # tests/: structure, compose, Makefile and config checks
make test-unit       # workflows/tests/: the service's pytest suite, in parallel
make coverage        # the same suite, failing under 85% coverage
make retrieval-eval  # offline brain-search quality against a golden set
make persona-demo    # the persona learning loop, no keys or containers
```

`make setup` installs the git hooks: ruff and mypy on every commit, the
full pytest suite (including the retrieval-eval baseline gate) on push.

## Make Targets

**Lifecycle:**
`setup` | `start` | `start-full` | `stop` | `stop-clean` | `restart` |
`reset` | `start-prod` | `start-prod-full` | `stop-prod` | `clean-volumes`

**Profiles and persona:**
`profile` | `persona` | `persona-export` | `persona-demo` | `seed-demo`

**Files OpenClaw may read:**
`grant` | `grants` | `revoke`

**Testing:**
`test` | `test-openclaw` | `test-workflows` | `test-deerflow` |
`test-ollama` | `test-research` | `test-todo-live` | `test-unit` |
`coverage` | `validate` | `arb-test`

**Retrieval eval:**
`retrieval-eval` | `retrieval-eval-refresh` | `retrieval-harvest` |
`retrieval-eval-brain`

**Host bridges:**
`claude-bridge` | `tome-bridge` | `tome-bridge-watch`

**Claude connector:**
`connector-start` | `connector-stop` | `connector-logs` |
`connector-test` | `connector-lock`

**Inspection:**
`health` | `ps` | `logs` | `logs-openclaw` | `logs-workflows` |
`models-check`

**Quality:**
`lint` | `py-lint` | `typecheck` | `format` | `format-fix` | `hooks` |
`env-check` | `compose-check`

Run `make help` for descriptions of each target.
