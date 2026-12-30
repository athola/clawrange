# ClawRange Testbed Guide

Local validation environment for the ClawRange stack:
OpenClaw, Workflows (FastAPI), optional DeerFlow, and optional Ollama.

## Quick Start

```bash
# 1. Clone or navigate to the testbed
cd ~/clawrange

# 2. Create your environment file and fill in your OpenRouter API key
#    Get one at https://openrouter.ai/settings/keys (keep balance above $10)
make setup
nano .env
make env-check   # make setup generated the tokens make start needs

# 3. Start the core stack (OpenClaw and Workflows)
make start

# 4. Confirm services are healthy
make health

# 5. Run validation tests
make test

# 6. (Optional) Start with DeerFlow research layer
make start-full

# 7. (Optional) Test local Ollama inference
make test-ollama
```

Total setup time: under 10 minutes (excluding Docker image pulls).

## What Each Service Does

**OpenClaw** is the AI assistant gateway. It receives messages over
Telegram (and HTTP), routes them through the workflows LLM proxy, and
returns responses shaped by `openclaw/soul.md`, which `make start`
renders from the active profile on first run. The default `starter`
profile gives an identity-free assistant; `marketing` and
`chief-of-staff` are named examples. Accessible at
http://localhost:3000.

**Workflows** is the FastAPI service. It owns the
brain database (SQLite and optional embeddings), the persistent task
queue, the OpenAI-compatible LLM proxy with tiered routing, the
APScheduler-driven cron jobs, and the marketing scanners
(Reddit and GitHub). Endpoints live at http://localhost:5678 and need
`Authorization: Bearer $PROXY_AUTH_TOKEN` except the health checks,
`GET /tier` and `GET /sched[/{id}]` (the current list is in
`CLAUDE.md`; the design decisions are in [tradeoffs.md](tradeoffs.md)).

**DeerFlow** is the deep research layer (optional). When a question
needs broad research (market analysis, regulatory deep dives), DeerFlow
dispatches sub-agents that search the web, synthesize findings, and
produce structured reports. Overkill for most daily ops. Runs at
http://localhost:2026 when started with `--with-deerflow`.

**Ollama** provides local LLM inference for air-gapped or onsite
deployment. When the host needs AI responses without internet
dependency, Ollama runs a small model on the ThinkCentre hardware.
Test it with `./scripts/tests/ollama.sh` to validate the hardware.

## Testing the Stack

Run the full validation suite:

```bash
./scripts/tests/all.sh
```

The suite checks core service health, OpenClaw chat completions, the
workflows webhook canary, and (optionally) DeerFlow. Individual scripts
can be run on their own:

```bash
./scripts/tests/openclaw.sh    # OpenClaw chat-completion path
./scripts/tests/workflows.sh   # Workflows endpoints
./scripts/tests/deerflow.sh    # DeerFlow research layer
./scripts/tests/ollama.sh      # Local Ollama inference
```

Use the Python suites for offline validation (no services required):

```bash
make validate                                    # config and structure checks
python3 tests/validate_stack.py                  # structure check only
python3 -m pytest tests/test_validate_stack.py   # validate_stack unit tests
make test-unit                                   # workflows/tests/ pytest
```

`workflows/tests/` covers the FastAPI app, brain database, LLM proxy
routing, marketing scanners, and Telegram formatting.

## Common Issues

| Problem | Symptom | Fix |
|---------|---------|-----|
| Port already in use | `bind: address already in use` | `lsof -ti :3000 \| xargs kill` (replace 3000 with the conflicting port) |
| Docker not running | `Cannot connect to Docker daemon` | Start Docker Desktop or run `sudo systemctl start docker` |
| OpenRouter API key invalid | OpenClaw returns errors, completion tests fail | Check key at https://openrouter.ai/settings/keys. Verify balance > $0. |
| OpenRouter balance zero | `/tier` shows paid tiers skipped; free tiers and the Claude subscription still answer | Add credits at https://openrouter.ai/credits |
| OpenClaw can't reach Workflows | Tool/proxy calls from OpenClaw fail | Both must be on `msp-network`. Check `docker network ls` and `docker network inspect msp-network`. |
| DeerFlow using ByteDance endpoints | Research calls go to Doubao/Volcengine | Check `deer-flow/config.yaml`. All models must have `base_url: https://openrouter.ai/api/v1` |
| Ollama out of memory | `out of memory` or killed process | Use a smaller model: `ollama run llama3.2:1b`. Or close other apps to free RAM. |
| Schedules not firing | `/sched` shows next_fire_time but no tasks created | Workflows must run with a single uvicorn worker. Check container memory and `make logs-workflows`. |
| Reddit/GitHub scans fail | `/scan/reddit` or `/scan/github` returns 502 | The upstream call failed and `detail` says why. Confirm credentials in `.env` (REDDIT_*, GITHUB_PAT). No GitHub PAT means lower rate limits, not an error. An empty 200 means the search ran and found nothing. |
| `/scan/reddit` returns 503 | `detail` says the Reddit source is retired | Expected without all four `REDDIT_*` credentials: no request is made. `REDDIT_PUBLIC_FALLBACK=1` turns the keyless path back on, which Reddit often refuses. |
| Every workflows call returns 401 | `{"detail": "Unauthorized"}` | Set `PROXY_AUTH_TOKEN` in `.env`, recreate the stack, and send `Authorization: Bearer $PROXY_AUTH_TOKEN`. |

## Cost Estimation

After running the testbed for a week with realistic test traffic:

1. Go to https://openrouter.ai/activity
2. Filter by date range (your test week)
3. Note the total spend

**Estimating per-client cost:**
- Divide total spend by number of test messages sent
- Multiply by expected daily message volume per client
- Add 20% buffer for retries and longer conversations

**Typical ranges** (Haiku-heavy routing):
- Low-volume client (20 messages/day): ~$3-8/month
- Medium-volume (50 messages/day): ~$8-20/month
- High-volume (100+ messages/day): ~$20-50/month

Monitor in real-time: OpenRouter dashboard shows per-model token usage and cost breakdown.

## Moving to Production

When deploying to the live host (DigitalOcean Droplet and ThinkCentre M75q),
see [DEPLOYMENT_GUIDE.md](DEPLOYMENT_GUIDE.md) for the full Tailscale +
Caddy walkthrough. Key shifts vs. the local testbed:

| Aspect | Testbed (Local) | Production |
|--------|----------------|------------|
| **Docker images** | Pinned (`ghcr.io/openclaw/openclaw:2026.11.6`) | Same pins; bump deliberately |
| **Network** | Docker bridge on localhost | Tailscale VPN mesh between Droplet and ThinkCentre |
| **Domain/SSL** | http://localhost | Real domain with Let's Encrypt SSL via Caddy |
| **soul.md** | Rendered from the active profile (`starter` by default) | Same; the ops agent's persona renders from `soul-ops.template.md` |
| **Workflows** | Hot-reload bind mounts | Image-baked code, single uvicorn worker |
| **Brain DB** | `data/brain/brain.db` (bind mount) | Same bind mount; back it up yourself |
| **Secrets** | `.env` file | Same `.env` file; keep it mode 600 |
| **Monitoring** | Manual test scripts | Uptime Kuma and Telegram alerts (`/tier/notify`) |
| **DeerFlow** | Optional, local | Optional, on the node (`make start-prod-full`) |
| **Ollama** | Test on laptop | Runs on ThinkCentre for air-gapped fallback |

**Tailscale VPN setup** (done separately):
1. Install Tailscale on both the Droplet and ThinkCentre
2. Join both to your tailnet
3. Replace `localhost` URLs with Tailscale IPs (e.g., `http://100.x.y.z:5678`)
4. Enable Tailscale MagicDNS for friendly names

## Repurposing for a New Operator

The persona comes from the active profile. To repoint the stack:

1. Point a profile at the new operator (persona, `assistant.ops` for the
   heartbeat agent) and set `OPERATOR_NAME`, `OPERATOR_ORG` and
   `OPERATOR_LOCATION` in `.env`, then `make persona PROFILE=<name>`. Keep
   responses tight. Telegram is the main channel.
2. Reseed the marketing orchestrator: `POST /projects` with the new
   slugs/repos, then `POST /sched` for any cron jobs that should run.
3. Update `openclaw/HEARTBEAT.md` if the task priorities differ (it is
   reloaded into the heartbeat job's scratch on the next OpenClaw start).
   The cadence, active hours and delivery live on the automation job:
   `openclaw automations edit <job-id> --every 15m` inside the container
   (`openclaw automations list --all` shows the id). Tell the watchdog too,
   in `.env`, then `make restart`: `HEARTBEAT_WATCH_STALL_SECS` must be at
   least 1.5 times the cadence (1350 for 15m; the default 900 fits 10m) and
   `HEARTBEAT_WATCH_ACTIVE` must match the job's active hours. Otherwise it
   reports a healthy stack as stalled.
4. Re-run `make test` to confirm health, completion, and webhook
   canary still pass.

The brain database is operator-specific. Wipe `data/brain/brain.db`
before reseeding if you want a clean slate.
