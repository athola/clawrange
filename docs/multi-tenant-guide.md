# Configure ClawRange for Your Business

ClawRange ships as a **pull-down-and-configure template**. Everything that
is specific to one operator (the assistant's persona, what it tracks, where
it pulls data from, and what CRM it writes to) lives in a single declarative
**tenant profile** (`config/profiles/<name>/profile.yaml`). The reusable
machinery (connectors, CRM adapters, query execution) lives in code and is
shared by every profile.

Four profiles ship in the box. All but `marketing` are free of any real
operator's identity; `marketing` is the maintainer's own worked example:

- **`starter`**: the default (`CLAWRANGE_PROFILE` unset → `starter`). A
  generic, identity-free baseline so a fresh clone runs without carrying
  anyone's personal data. Empty seeds. The persona renders from
  `workflows/persona_templates/soul.template.md`.
- **`marketing`**: a worked content-marketing example with a verbatim
  John-117 persona and example open-source projects/schedules. Edit it to
  point at your own products.
- **`lead-crm`**: a worked business example: an assistant that hourly syncs
  leads from a web portal into a local CRM and answers relational and
  time-series questions about them on a schedule or via a Telegram prompt.
- **`chief-of-staff`**: the end-to-end example of the persona, identity
  and meta-learning loop (an assistant named Max, with an ops agent and a
  `learned.yaml` overlay). See section 10.

To stand up your own assistant, copy one of these, rename it, and edit YAML.
Operator-private profiles named `local-*` are gitignored, so your real
identity never gets committed.

```bash
cp -r config/profiles/lead-crm config/profiles/acme
$EDITOR config/profiles/acme/profile.yaml      # set profile: acme
make profile PROFILE=acme                        # render the persona, set .env
```

`make profile` renders the same files as `make persona` (soul.md, and
identity.md when the profile has an `identity` block, with any approved
learnings) and also sets `CLAWRANGE_PROFILE` in `.env`. Profile
validation is strict, so load a profile once before you deploy it:
`CLAWRANGE_PROFILE=acme uv run python -c 'import sys; sys.path.insert(0, "workflows"); import tenant_profile as t; t.load_profile()'`.

## 1. The profile at a glance

```yaml
profile: acme            # MUST equal the directory name
assistant: {...}         # persona: who the bot is, who it works for
seeds:
  projects: []           # marketing-style tracked entities (optional)
  schedules: [...]       # standing cron jobs (generator + cron + kwargs)
connectors: [...]        # source -> transform -> sink data pipelines
crm: {...}               # backend adapter + named query templates
reddit: {...}            # default and extra subreddits (optional)
awesome_lists: [...]     # curated lists to check for tracked projects
outreach: {...}          # outreach rundown policy (optional)
homelab_deals: {...}     # deal scanner: targets, sources, policy (optional)
homelab: {...}           # Home Assistant and Uptime Kuma watch (optional)
ledger: {...}            # income ledger, Telegram only (optional)
paper: {...}             # paper-trading sleeves, never real orders (optional)
```

`homelab` has its own page, [homelab-guide.md](homelab-guide.md).

`${VAR}` tokens in any value are resolved from the environment at load time.
An **unset variable resolves to `""`** and the affected connector or CRM is
treated as *unconfigured*. The service still starts, and each run of that
connector's sync records an error (`no url configured`) until it is set. Put real secrets in `.env` (see `.env.example`), never in the
committed profile.

## 2. Persona (`assistant`)

Two ways to define the persona:

- **Structured** (recommended for new tenants): set `name`, `role`,
  `owner.{name,org,context}`, and `capabilities: [...]`. The generic
  `workflows/persona_templates/soul.template.md` is filled from
  these fields. You write data, not prose.
- **Timezone**: `assistant.timezone` (an IANA zone such as
  `Europe/Berlin`) drives schedules, quiet hours, the heartbeat watchdog
  and report headers. `SCHEDULER_TZ` in `.env` overrides it; with neither
  set, everything runs in UTC. An unknown zone fails at load. OpenClaw
  cannot read the profile, so its `userTimezone` is rendered from
  `SCHEDULER_TZ` at container start: set it to the same zone.
- **Operator name**: `assistant.owner.name` is how prompts and task labels
  refer to the operator ("the operator" when empty). Keep a real name in
  `.env` and reference it as `${OPERATOR_NAME}`.
- **Search hygiene** (fictional or branded personas):
  `assistant.search_hygiene.strip_headings` lists persona sections dropped
  from web-search prompts, and `blocked_citations` lists regexes for
  citation URLs/titles to filter, so persona lore never floods research.
- **Verbatim**: set `assistant.persona_markdown` to a full markdown body and
  it is used as-is (the `marketing` profile does this to preserve John-117
  byte-for-byte).

Render it to `openclaw/soul.md`, plus
`identity.md` when the profile has an identity block, with:

```bash
make profile PROFILE=acme
```

A running assistant reads its own copy, which changes only through
`POST /persona/render` or an approved learning.

The generic template and core never contain any one operator's identity, so
nothing leaks between deployments.

## 3. Connectors: getting data in

A connector is a `source → transform → sink` chain. Each stage names a
**kind** the code registers. The profile supplies the parameters.

### Sources (`source.kind`)

| kind | what it does | auth kinds |
|------|--------------|------------|
| `http_csv` | GET a CSV export URL | `none`, `api_key`, `bearer`, `basic` |
| `login_scrape` | POST a login form, then GET an export behind the session | `login_form` |

Auth is declared under `source.auth`:

```yaml
auth:
  kind: bearer
  token: ${PORTAL_TOKEN}
# api_key: {header: X-API-Key, value: "${PORTAL_API_KEY}"}
# basic:   {username: "${PORTAL_USERNAME}", password: "${PORTAL_PASSWORD}"}
# login_form:
#   login_url: ${PORTAL_LOGIN_URL}
#   username_field: username
#   password_field: password
#   username: ${PORTAL_USERNAME}
#   password: ${PORTAL_PASSWORD}
#   export_path: ${PORTAL_EXPORT_URL}
```

> JS-rendered portals that need a real browser are **out of scope** for the
> bundled sources (see "Extending" below).

### Transforms (`transform.kind`)

`leads_clean` renames source columns to CRM fields, trims whitespace, drops
rows missing any `required` field, and merges rows with the same
`dedup_key` (the last value of each field wins):

```yaml
transform:
  kind: leads_clean
  mapping:                 # source CSV column -> CRM field
    "Full Name": name
    "Email Address": email
  required: [email]        # drop rows missing these
  dedup_key: email
```

- A blank cell is left out of the record, so neither a sync nor a repeated
  row replaces a value with nothing.
- `created_at` is stored as ISO UTC and defaults to the time of the sync.
  It accepts ISO or `MM/DD/YYYY` (month first), with an optional time. A
  row with any other date is dropped, and the log says how many were.
- `status` gets no default here. The SQLite CRM stores a new lead without
  one as `new`; a re-sync leaves an existing lead's status alone.

`passthrough` is the identity transform for sources that already emit
CRM-shaped rows.

### Sinks (`sink.kind`)

`crm` writes records through the CRM adapter:

```yaml
sink:
  kind: crm
  object: leads
  upsert_key: email        # insert new / update existing on this key
```

A sync that fetched rows but could store none of them (no row survived the
transform, none has the `upsert_key`, or the CRM refused each one) is an
error, not "0 written". `written` counts new and changed leads only, so an
hourly sync of an unchanged export writes nothing and sends no message. One
connector runs once at a time: a second start while it runs is refused
(409 from the API, a `skipped` status on the schedule).

## 4. CRM: storing and querying

```yaml
crm:
  adapter: sqlite          # sqlite (default) | rest
  sqlite:
    path: ${CRM_DB_PATH}   # defaults to /data/crm.db when unset
  query_templates: [...]   # see below
```

Inside the workflows container the CRM is always `/data/crm.db` (host
`data/brain/crm.db`): `docker-compose.yml` sets `CRM_DB_PATH` there.
Setting `CRM_DB_PATH` yourself only affects host-side tools such as
`make seed-demo`.

### Swapping the backend

The pipeline and query layers only ever talk to the `CRMAdapter` interface,
so switching backends is a one-line profile change:

- **`sqlite`** (default): a fully local, offline, relational and time-series
  store. Supports `run_template` (read-only SQL) for analytics.
- **`rest`**: a documented seam stub. `upsert`/`list` map to the profile's
  `objects` endpoints over HTTP. `run_template` raises a clear error because
  SaaS CRMs don't run ad-hoc SQL (define a server-side report and map it in).
  `upsert` needs a `list` endpoint for the object: it looks each record up
  with `?<upsert_key>=<value>` (matched again client-side, case-insensitive)
  and creates only the new ones. Add an `update` endpoint such as
  `"PATCH /leads/{id}"` to update existing records; without it they are
  skipped, so a re-sync never duplicates remote leads. An update leaves
  out `created_at`, and none is sent when the CRM already returns the same
  values. A record the CRM refuses (a 4xx such as 422) is counted as
  `rejected` and the others still go; the schedule's status shows an error
  until it is fixed. A refused login, a wrong path, a rate limit or an outage
  ends the run. A list response must be a list of records or
  `{"results": [...]}`; anything else is an error. So is a lookup that finds
  no match in a reply that says it has more pages: a `Link` header, or
  `next`, `next_page` or `has_more`, or a `total`, `total_count` or `count`
  above the records sent, at the top level or under `paging`, `links`,
  `_links` or `meta`. A CRM that ignores the filter and sends one page
  without saying so still gets duplicates: it must honour the filter or
  return every record.

To plug in a brand-new CRM, implement `CRMAdapter` in
`workflows/crm/<your>_adapter.py` and register it in `crm/adapter.py`'s
`get_adapter`.

### Query templates: the only way the LLM touches data

The LLM **never writes SQL**. It only *selects* a named template and fills
its parameters. The SQL is authored by you and executed read-only: each
template must be a single `SELECT` or `WITH` statement with no `;`, and
the SQLite adapter runs it on a read-only connection. Each template has a
`name`, `description`, typed `params`, and `sql`:

```yaml
query_templates:
  - name: new_leads_count
    description: "Count of leads created within a recent time window."
    params: {window: {type: duration, default: "7d"}}
    sql: "SELECT COUNT(*) AS n FROM leads WHERE created_at >= :since"
```

Param types: `duration` (e.g. `7d`, `24h` → binds `:since`), `enum`
(membership-checked, optional `map`), `string` (binds `:<name>` and
`:<name>_like`, the value as `%value%`, for `LIKE :<name>_like ESCAPE '\'`).
A template with a single text param can also use `:q` and `:like`. The `leads_over_time` template buckets by day/week for time-series.

## 5. Schedules and generators

Standing jobs live under `seeds.schedules`. Each names a **generator kind**:

| kind | does |
|------|------|
| `pipeline` | run a connector (`kwargs.connector`) into the CRM, report counts |
| `crm_digest` | run named query templates (`kwargs.queries`) → Telegram digest |

```yaml
schedules:
  - id: lead-sync
    name: "Hourly lead sync"
    kind: pipeline
    cron: "0 * * * *"
    kwargs: {connector: portal-leads}
  - id: crm-digest
    name: "Morning CRM digest"
    kind: crm_digest
    cron: "0 8 * * *"
    kwargs: {queries: [new_leads_count, leads_by_status]}
```

The scheduler passes each generator its own row id as `schedule_id`, so
kwargs never need to repeat it (a value given there is overridden).

`cron` takes five cron fields, read in the operator timezone. Avoid the hour
after midnight for a daily job: in a zone with clock changes the scheduler
skips it once, on the day after the spring change. Day-of-week
`0` and `7` are **Sunday**, as in standard cron, and names work too:
`"0 16 * * sun"` runs Sundays at 16:00. One difference from standard cron:
when both day-of-month and day-of-week are set, both must match (standard
cron runs when either does). `every 30m`, `every 6h` and `every 1d` also
work; units may be spelled out (minutes, hours, days), and `every 24h` is
the same as `every 1d`. This applies to `seeds.schedules` and to
`POST /sched` alike.

Profiles are validated at load time. A setting that could never work is a
`ProfileError`, and the service then runs with no profile until it is fixed
(`/healthz` reports `profile`):

- an unknown source, sink or adapter kind, or an unknown key in `ledger`;
- a schedule whose `kind` is not a registered generator, that names an
  undefined connector, or that needs a `crm` block the profile lacks;
- a `crm_digest` that can run none of its `queries` (a digest gives no
  parameters, so each template needs a default for every one);
- a query template whose SQL is empty, not read-only, malformed or uses a
  parameter it does not declare, or whose parameter default is invalid;
- with `adapter: rest`, an endpoint that is not `METHOD /path`, an `update`
  path with a placeholder other than `{id}`, or a connector's object without
  `create` and `list`;
- an `api_key` or `basic` auth block that is text, not a mapping;
- an `assistant.owner` that is not a mapping, `capabilities` that are not a
  list of text, or a `persona_markdown` that is not text.

A setting that is only ignored is logged as a warning: a repeated connector,
schedule or template name (the first is used), a digest query that cannot
run while others can, a `crm_digest` with `adapter: rest`, a mapping to a field the
SQLite CRM does not store, and SQL that names a table or column the bundled
schema lacks (your database may have it).

## 6. HTTP API (mounted only when the profile defines `crm`)

| method and path | purpose |
|---------------|---------|
| `POST /crm/query` `{prompt}` | NL question → `{answer, template, params, rows}` |
| `POST /crm/query/run` `{template, params}` | run a template directly |
| `GET  /crm/templates` | list available templates |
| `GET  /crm/leads?status=&limit=` | list leads → `{rows, truncated}`; `truncated` says there are more (502 when a REST CRM fails, 409 when it has no `list` endpoint) |
| `POST /crm/sync/{connector_id}` | run a connector now → `{fetched, kept, written, new, changed, rejected}` |
| `GET  /healthz/crm` | adapter health and configured connectors |

All but `GET /healthz/crm` need `Authorization: Bearer $PROXY_AUTH_TOKEN`.
`/healthz/crm` is public, so it reports only `status`, `adapter` and
`leads` from the adapter (never the DB path, REST base URL or raw error
text), plus connector and template names. It returns 503 when the adapter
reports an error. A database that cannot be opened does not stop the
service: `/healthz` lists `crm` under `problems`, and it is tried again on
each use. A marketing-only deployment exposes none of these.

## 7. Try it offline (no real portal)

```bash
make profile PROFILE=lead-crm     # render the persona, set CLAWRANGE_PROFILE
make seed-demo                     # load config/profiles/lead-crm/demo_leads.csv
```

`make seed-demo` runs the demo CSV through the real `leads_clean` transform
and upserts it into the CRM, so `/crm/query` and the `crm_digest` schedule
work end-to-end without any external service. `make seed-demo` runs on the
host and writes to `CRM_DB_PATH`: a value on the command line wins, then
the one in `.env`, then the default `data/crm/crm.db`. The container reads
`data/brain/crm.db`, so run `CRM_DB_PATH=data/brain/crm.db make seed-demo`
(or set it in `.env`) to seed the database the running stack uses.

On Linux the container runs as root and creates `crm.db` on its first start
with this profile. After that `make seed-demo` stops with "attempt to write a
readonly database"; seed from a one-off container instead:

```bash
docker compose run --rm --no-deps -e PYTHONPATH=/app \
  -v "$PWD/scripts:/scripts:ro" --entrypoint python workflows /scripts/seed_demo.py
```

## 8. Outreach and deal policy

### `reddit` and `awesome_lists`

```yaml
reddit:
  default_subreddits: [selfhosted]        # scans that name none
  digest_extra_subreddits: [homelab]      # added to every digest/pulse
awesome_lists: [someone/awesome-thing]    # owner/repo, checked weekly
```

With no `default_subreddits`, scans fall back to the union of the tracked
projects' own `subreddits`; with neither, nothing is scanned.

Both rundowns keep only generic behaviour in code. Everything about one
tenant's audience, domain and marketplaces is profile data, validated at
load so a typo fails at boot rather than at the first cron fire.

### `outreach` (daily outreach rundown)

```yaml
outreach:
  audience: a solo maintainer promoting these open-source projects
  web_venues: forum threads, Lobsters, dev.to   # where web search looks
  venue_actions:          # override what the operator may do per channel
    hn: read the thread; comment only on a direct question
  banned_actions: [newsletter, discount code]   # extra phrases that drop
                                                # an action item
```

Channels are `reddit`, `hn`, `github` and `web`. The built-in defaults
already forbid cross-posting, guest-post pitches, cold outreach and triage
verbs aimed at issues on repos the operator does not own. Each project is
described to the model only by the first sentence of its `posture`, so
write that sentence as what the project is.

### `homelab_deals` (deal scanner)

```yaml
homelab_deals:
  title: Homelab deal rundown        # report heading (default "Deal rundown")
  goal: one line under the heading
  current_setup: ${MY_SETUP}         # keep personal detail in .env
  advisor:
    audience: who the buy read advises, and for what
    rules: [domain rules the model must apply]
  too_good_share: 0.5    # under this share of max_price_great: flagged, and
                         # eBay is not searched below it
  max_per_target: 2      # listings per target per section; rest -> "+N more"
  red_flags:             # flag label -> phrases (word-start, any case)
    "barebone: CPU, RAM or drives not in the price": [barebone, no cpu]
  part_categories: [gpu, mainboard]   # judged as parts vs. whole systems
  memory_check_categories: [gpu]      # title may not state less memory
  exclude: [waterblock, for parts]    # appended to every target
  sources:
    ebay:
      categories: {gpu: 27386}        # target category -> eBay category id
      marketplace: EBAY_US            # defaults: EBAY_US, USD, US
      currency: USD
      delivery_country: US
    slickdeals: {}
    servethehome: {}                  # STH forum "Great Deals" feed
    reddit: {subreddits: [homelabsales]}
  stack_gaps: {vram: what is missing}
  targets:
  - {name: RTX 3090 24GB, query: rtx 3090, category: gpu,
     max_price_great: 750, min_vram_gb: 24, fills: [vram]}
```

Find eBay category ids with the Taxonomy API
(`get_category_suggestions`). Leave a category unmapped when real listings
span several eBay categories. The `marketing` profile is a full worked
example.

Only the sources listed under `sources` are polled. Each one gets its own
status line in the rundown, so an outage shows as a failed source rather
than a quiet day:

- **eBay** without `EBAY_CLIENT_ID`/`EBAY_CLIENT_SECRET`, or with a keyset
  eBay rejects, reports as not configured and names the fix. One failed
  target search is skipped and counted (`1/3 targets failed`); the source
  fails only when every target does.
- **Slickdeals** runs one search per target and fails only when all of
  them fail. **ServeTheHome** is a single feed and fails when that feed does.
- **Reddit** reads with OAuth when the `REDDIT_*` credentials are set.
  Without them it is retired: no request is made and the status line says
  so, unless `REDDIT_PUBLIC_FALLBACK=1` turns the public feeds back on.
  The other subreddits still read when one fails.

### `ledger` (income ledger, TR-022)

```yaml
ledger:
  books: [business]   # allowed books; only `business` exists today
  currency: USD       # 3-letter code
  max_amount: 100000  # per-entry cap, whole currency units
```

With this block, `/ledger` records entries in the brain DB's
`ledger_entries` table, and the weekly `income_review` changes behavior.
A week with no new entries sends a one-line Telegram nudge instead of a
task. A week with entries queues the `[DRAFT] income:` task with
per-book totals (income, expense, net, hours, count) and nothing else.
Without the block, `/ledger` replies "not configured" and the review
behaves as before. A review task that is already pending still blocks
the generator, so close any stale `[DRAFT] income:` task
(`/task cancel <id>`) when you turn the ledger on. Default dates use
the operator timezone (`SCHEDULER_TZ`, else `assistant.timezone`). The loader rejects unknown books, a lowercase
currency, or a cap that is not a positive whole number.

### `paper` (paper sleeves, TR-023)

```yaml
paper:
  start_cash: 50            # whole USD per track
  fee_bps: 10               # cost on traded notional, 0-500
  slippage_bps: 5
  stable_assets: [USDC]     # priced at a fixed 1.00 (kraken sleeves only)
  sleeves:
    - name: crypto-trend
      rule: sma_trend       # or dual_momentum (trigger, lookback_months,
      source: kraken        #   risky, safe, cash), source tiingo
      bar: weekly
      signal_asset: BTC
      sma_bars: 20
      risk_on: {BTC: "2/3", ETH: "1/3"}
      risk_off: {USDC: "1"}
      benchmark: {BTC: "2/3", ETH: "1/3"}
```

Each sleeve's rule hash covers the sleeve, every top-level value and the
code's fill and rule versions. Editing any of them starts a new track on
the next run; the old track keeps its events and shows as `retired` in
the review. A new track starts on the newest completed bar with no
backfilled history, so a dual-momentum sleeve holds cash until its first
month boundary. Weights are exact fractions that must sum to 1. Kraken
assets are BTC, ETH and the declared `stable_assets` (BTC and ETH have a
market price, so they cannot be declared stable); Tiingo takes
tickers and needs `TIINGO_API_KEY`. Add a `paper_sleeves` schedule to
run it. Nothing here places an order: there is no broker key anywhere.

## 9. Extending

- **New connector kind**: add a callable in `workflows/connectors/{sources,
  transforms,sinks}.py` and register it in `connectors/__init__.py`. Mirror
  the kind in `tenant_profile.KNOWN_*_KINDS` so profiles fail fast.
- **New CRM backend**: implement `CRMAdapter`, register in `get_adapter`.
- **New generator**: add it to a topic module in `workflows/generators/` and to the
  `GENERATORS` registry in its `__init__.py`. Reference it by `kind` in a schedule.
- **Browser scraping** (JS-rendered portals): out of scope for the bundled
  sources. Add a `headless` source kind backed by the chrome tooling.

## 10. Persona & meta-learning

A profile shapes not just *what* the assistant does but *who* it is. The
`assistant.identity` block renders the agent's `IDENTITY.md`, and an
approval-gated learning loop lets the persona improve over time without ever
leaving the operator out of the decision. The `chief-of-staff` profile (Max)
is the worked example.

### Identity block

```yaml
assistant:
  name: "Max"
  identity:
    name: "Max"            # defaults to assistant.name when omitted
    creature: "Chief of Staff: strategic AI operator"
    vibe: "Sharp, direct, calm under pressure."
    emoji: "🎯"
    avatar: ""             # workspace-relative path, URL, or data URI
```

`identity` is optional. Profiles without it (e.g. `starter`) render no
`IDENTITY.md`, exactly as before. Unknown identity keys fail validation at
load, so a typo never reaches runtime.

### The meta-learning loop

The assistant proposes persona enhancements. You approve them. Approved
enhancements are appended to the rendered persona under a `## Learned`
region and persisted. Nothing is applied without approval, the same posture
as outward-facing actions.

- **Give feedback:** `/persona lead with the recommendation` queues the
  feedback as a `[DRAFT]` proposal.
- **Reflect on demand:** `/persona reflect` asks the LLM for one suggestion and
  queues it. It is given no conversations. A `persona_reflect` schedule can
  run the same pass on a cadence (see the `chief-of-staff` profile's
  `seeds.schedules`).
- **Approve / reject:** `POST /persona/proposals/<id>/approve` (or
  `/reject`). Approval re-renders the persona. Rejection drops the proposal.
  Proposals and approvals are scoped to the active profile. One tenant
  cannot approve another's drafts.
- **Inspect:** `GET /persona/proposals?status=pending`,
  `GET /persona/identity`, `GET /persona/soul`, and `GET /healthz/persona`.
  The health route is public and reports the profile, the pending count,
  the target names and `writable`: per target group, whether a render
  could replace every file it writes right now (no paths are shown).

### Persisting an evolved persona for git

Approved learnings live in the brain (the live store). To capture them as a
git-trackable overlay that anyone who pulls the repo inherits:

```bash
make persona-export PROFILE=chief-of-staff
```

This writes `config/profiles/chief-of-staff/learned.yaml`. On boot,
`seed_from_profile` reads that overlay back into the brain (a bad or partial
overlay is skipped with a warning, never crashing boot). The file can only
add: a line you edit or delete there stays approved in the brain, and an
edited one then renders twice. To change or remove a learning,
`POST /persona/proposals/{id}/reject` it (`GET /persona/proposals` lists the
ids), propose the new wording, then export.

`make persona` and `make profile` render on the host from both sides:
approvals in `data/brain/brain.db` merged with `learned.yaml`, so
unexported approvals still render. If the brain DB is missing or
unreadable, they render `learned.yaml` alone and print a warning, leaving
the DB as it found it. The command exits non-zero when any target file
could not be written.

To watch the whole loop (propose, approve, render, export) without API
keys or containers, run `make persona-demo PROFILE=chief-of-staff`.

> Outcome-signal proposals (the assistant noticing recurring corrections on
> its own) are off by default. Set `PERSONA_SIGNAL_LEARNING=1` to enable them.

### Why three layers

The persona system reconciles two opposing requirements: "anyone who pulls
the repo can configure the assistant" wants git-tracked files, while "the
assistant improves itself over time" happens in runtime state that cannot
be hand-edited into git. Three layers bridge them:

1. **Config (static, git-tracked)** — `profile.yaml` persona/identity
   blocks are the authored baseline everyone inherits.
2. **Learning store (dynamic)** — the brain's `persona_learnings` table is
   the live record of proposals and approvals, scoped per profile.
3. **Learned overlay (portable)** — `learned.yaml` is the git-exportable
   projection of approved learnings, seeded back into the brain on boot.

Renders are non-destructive: approved learnings are appended under a
`## Learned` region rather than rewriting the authored blocks, and every
render goes through the same atomic `render_all`, so the authored baseline
always remains the source a fresh clone starts from.
