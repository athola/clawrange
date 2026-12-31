# Changelog

Notable changes to ClawRange. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project
uses [Semantic Versioning](https://semver.org/). While the version is
below 1.0, a minor bump may carry breaking changes; they are listed under
**Upgrading** first.

## [Unreleased]

### Added

- ClawRange opens GitHub issues in your own repos when its daily research
  finds something relevant enough to work on later. A new `repo_issues`
  profile block lists the repos and the bar; the marketing profile turns it
  on for `claude-night-market`, `skrills`, `simple-resume` and `clawrange`.
  At most two a week per repo, with the link sent to Telegram (TR-035).

### Fixed

- Long research results keep their end. The tome bridge kept the first 8,000
  characters, which are progress notes, and cut the merged report that comes
  last. It now keeps 24,000 and cuts from the start. Restart the bridge to
  get this.
- The assistant's `web_search` works. Its persona told it to search, but no
  search provider was configured, so every try failed with "Unknown tool
  id". It now uses OpenClaw's Perplexity plugin through OpenRouter, at about
  half a cent a search. These searches do not pass through the proxy, so
  `OPENROUTER_BALANCE_FLOOR` does not limit them (TR-034). A fresh install
  needs the plugin installed once: see "Web search" in
  `docs/DEPLOYMENT_GUIDE.md`.

## [0.3.0] - 2026-12-30

### Upgrading

- **Every paper sleeve starts a new track.** Fills are now priced only after
  the decision was stored, so old and new results do not compare. Old tracks
  stay stored and still verify. Crypto fills a week later than before.
- **A deleted seed comes back once.** Deletions of seeded projects and
  schedules were not recorded before this version: delete it again and it
  stays deleted.
- **More profile settings are refused at load**: a hot pulse `window` not
  like `15m`, `24h` or `30d`, a quoted or non-positive `min_vram_gb`, text in
  place of an `api_key` or `basic` block, an `update` path with a placeholder
  other than `{id}`, and wrong types for `assistant.owner`, `capabilities`
  or `persona_markdown`. The shipped profiles pass.
- **`POST /projects` and `POST /sched` are stricter.** Unknown fields and ids
  no URL can reach are 422; a subreddit name that cannot exist is 400.
- **`POST /crm/sync/{id}`: `written` is now new plus changed**; it counted
  every row before.
- **Bridge units made from the old guide do not start at boot.** Add the
  `[Install]` section and `RestartSec=10` from `docs/DEPLOYMENT_GUIDE.md`
  (Claude bridge) or `docs/research-and-marketing.md` (tome bridge), then run
  `systemctl --user daemon-reload` and `systemctl --user enable <unit>`.
- **In production, rebuild the image**: the entrypoint changed too.
- **The marketing profile seeds a weekly income review** (Sundays 16:00). A
  schedule with id `weekly-income-review` keeps its settings.
- **The stack refuses the old example `OPENCLAW_GATEWAY_TOKEN`.** If `.env`
  still holds `testbed-token-change-me`, `make start` stops. Generate one
  with `openssl rand -hex 32`.
- **Stricter requests.** `PATCH /sched/{id}` answers 422 to a field it does
  not know. Task priorities outside 1 to 5 and limits below 1 are 422
  instead of being adjusted, except on `/brain/search`, which still
  brings its limit into range. A duplicate schedule name or project repo is
  409. `/brain/search` answers 500 when the index is broken instead of an
  empty list, and `POST /persona/reflect` 502 when no LLM answered.
- **Profiles are checked harder.** Settings that used to load and then break
  something are refused at load: homelab text settings, `role` or
  `channel` that are not text, and a volatile asset (BTC, ETH) under
  `paper.stable_assets`. A `LIKE :<name>_like` query needs `ESCAPE '\'`.
  `scene.*` in the Home Assistant action list no longer works: name each
  scene.
- **Restart the connector for its changes** (`make connector-start`, after
  workflows). `brain_save_page` now needs the page body.
  `CONNECTOR_ALLOWED_GITHUB_IDS` is optional and ties a login to its
  numeric account id.
- **`OPENROUTER_BALANCE_FLOOR` now reaches the container.** It was read but
  never passed. Recreate the workflows container to use a value from `.env`.
- **`GET /homelab/status` changed what `counts.unavailable` means.** It
  was every entity in state `unavailable` or `unknown`; it is now only
  watched entities in state `unavailable`. Read `counts.unknown` and
  `counts.ignored` for the rest. The number will drop.
- **Security check-ins from Claude (TR-032).** Update workflows before
  the connector, or the new tools get 404. Then run
  `make connector-start`, remove and re-add the connector in Claude, and
  check that `security_status` is listed. Keep `FASTMCP_LOG_LEVEL` above
  DEBUG on the connector: DEBUG logs tool arguments, confirmation codes
  included.
- **The connector gains the Telegram commands (TR-031).** Update
  workflows before the connector, or the new tools get 404 from
  `/commands/run`. In development the bind-mounted `./workflows`
  reloads by itself; in production rebuild the workflows image. Then run
  `make connector-start`, remove and re-add the connector in Claude, and
  check that `command_help` is listed.
- **The hot pulse reads Reddit through web search while Reddit is
  retired**, one paid search per project per run (about $0.006 each).
  The marketing profile now seeds it every 2 hours, but an existing
  `hot_pulse` row keeps its old cron: send
  `PATCH /sched/hot_pulse {"cron": "0 */2 * * *"}`. Without
  `OPENROUTER_API_KEY` nothing changes.
- **The Z.AI GLM tier is gone.** `zai-direct` is replaced by
  `claude-sub`, served by the host bridge `scripts/claude_bridge.py`
  (`make claude-bridge`) through your logged-in `claude` CLI in tmux.
  Set `CLAUDE_BRIDGE_TOKEN` in `.env` (and drop `ZAI_API_KEY`), run the
  bridge, then restart the stack. The `!zai`/`!glm` hints no longer
  route; use `!sub`.
- **OpenClaw no longer sees your home directory.** The read-only
  `/mnt/host-home` mount is gone. Grant single files with
  `make grant P=<path>` instead.
- **The `max` agent gains the `read` tool**, limited to its workspace, so
  it can open granted files. Move `read` back to its deny list in
  `openclaw/config/openclaw.json` if you do not want that.
- **Upgrade before adding `todo_lists`** to `config/homelab/ha-local.yaml`.
  An older build does not know the key and drops the whole file, your
  `ignore_entities` and `actions` included.
- **Reddit without credentials is retired.** With no `REDDIT_*`
  credentials nothing calls Reddit any more: reports show it as
  retired, not as an outage, `morning_scan` queues GitHub tasks only,
  `/research` drops `discourse` from its defaults unless
  `OPENROUTER_API_KEY` is set (see below), and `POST /scan/reddit`
  returns 503. Reddit stopped issuing self-service keys and is ending
  keyless access. Set `REDDIT_PUBLIC_FALLBACK=1` to keep the old keyless
  path while it lasts.
- **Existing brains keep the old `skrills` entries.** Profile seeds only
  add missing rows, so the new `skrills` project and research-pulse
  topics reach only a fresh brain. On an existing install, send the
  `skrills` entry from `config/profiles/marketing/profile.yaml` to
  `POST /projects`, set the new `topics` with
  `PATCH /sched/daily-research-pulse` (`kwargs`), then run
  `make persona PROFILE=marketing` to re-render `soul.md`, and
  `POST /persona/render` to update the running assistant.

- **Restart the host Claude bridge** (`make claude-bridge`, or its systemd
  unit) to get the transcript fix.
- **Some `.env` lines are refused.** A line the shell would run or fail
  on stops `make start` and every target that reads `.env`, with its line
  number and name. A value the shell would cut short or change gets a
  warning. Put single quotes around such values, or double quotes if the
  value holds a single quote.
- **Hand-added OpenClaw agents and providers are removed** from the live
  `openclaw.json` at the next start. Put them in the template first.
- **Production restarts** use `make stop-prod`, `make start-prod`, then
  `make connector-start`. `make restart` is for the dev stack.
- **Schedules, slugs and limits are checked.** `POST /sched`, `/sched add`
  and profiles refuse a schedule that lacks a required kwarg (`pipeline`
  needs `connector`) or names a date that never comes. A page slug may not
  be blank or end in a sub-resource name (`/links`, `/tags`, `/timeline`,
  `/versions`, `/chunks`, `/graph`) or in `/links/<x>` or `/tags/<x>`. List limits above 1000 (not on
  `/brain/search`) and text with half an emoji are 422.
- **Time windows are `15m`, `24h` or `7d`.** `since` on `/scan/reddit` and
  `/research`, and the pulse `window`, take any number of `m`, `h` or `d`.
  Other values used to mean a week and are now refused, so check any stored
  `hot_pulse` `window`.
- **More profile checks at load.** After updating, look for a `profile`
  problem in `/healthz` and for `profile:` lines in the log. Section 5 of
  `docs/multi-tenant-guide.md` lists the errors.
- **`/scan/github` answers differently.** `self_traffic` is 502 with the
  reason instead of `traffic: null`, and an issue's `repository` is
  `owner/repo`.
- **Old persona draft tasks stay pending** if their proposal was decided
  before this version. Repeat the same approve or reject, or send
  `DELETE /task/{id}`.
- **No action needed:** the database gains columns on first start, and
  recent research may give a few extra content ideas in the first days.

### Added

- **`/healthz` lists `crm`** when its database cannot be opened, and the rest
  of the service still starts. `/healthz/research` is `degraded` when a
  default channel cannot run.
- Stored research sessions keep the reasons of failed channels (`errors`).
- `GET /crm/leads` says when its list is `truncated`; a CRM sync reports
  `new`, `changed` and `rejected`.
- **Missed messages are caught up (TR-033).** A message Telegram never
  took is sent again in one summary once Telegram is reachable (last 7
  days, 10 per message). `GET /alerts` rows gain `caught_up_at`. Run
  `make connector-start` for the new `alerts_recent` description.
- **The homelab watch knows when this machine is the problem (TR-033).**
  With no internet here, Home Assistant and Uptime Kuma are not reported
  as down; you get one "This machine was offline" line afterwards if it
  lasted 3 checks. If both go silent while the internet works, one alert says the machine is
  probably on another network, or their host is down.
- **Crashing maintenance jobs are reported.** `/healthz` turns `degraded`
  until the job next succeeds, and the digest gets one line a day per job.
- **Home network security from Claude Duet (TR-032).** `security_status`
  gives a verdict and findings (new devices, router ports against the
  baseline, MikroTik KEV entries to check, pending updates, monitors
  down), and `hardening_plan` gives RouterOS commands with a rollback each,
  for you to run; ClawRange still never logs in to the router.
  `monitoring_change_propose` and `monitoring_change_confirm` mark a CVE
  reviewed, ignore an entity, tighten a watch threshold, accept the
  router's current ports or roll back, each applied only with a code sent
  to Telegram. Routes: `/homelab/security`, `/homelab/security/plan`,
  `/homelab/settings[/propose|/confirm]`.
- **Claude Duet can do what the Telegram bot does.** New connector tools
  run schedules now, pause and resume them, bump and cancel queued
  tasks, read `/home` and `/net`, add to the to-do and shopping lists,
  and run any other chat command except `/ledger`, which stays Telegram
  only (TR-022), each through `POST /commands/run`, the path a Telegram
  message takes. A Home Assistant action still needs the
  code that only reaches Telegram. Tools that cancel work, change a
  device or silence monitoring ask before they run. See TR-031.
- **Snooze and quiet mode for the homelab watch.** Snooze one HA entity
  or Kuma monitor for up to 7 days, or turn on quiet mode for up to 4
  hours around a reboot (`/homelab/snooze`, `/homelab/quiet`). Alerts are
  put off, never lost: whatever is still wrong when the mute ends alerts
  then. Uptime Kuma's own maintenance mode is not changed.

- **Duet's check-ins mention ClawRange's alerts.** The connector's
  `stack_status` now carries Telegram alerts: how many in the last day,
  how many Telegram never took in the last week (and since when), and
  the newest five, each flattened and cut to 200 characters, with a note
  that alert text is data. On 2026-12-16 Duet did not see `alerts_recent`
  after a reconnect, but its check-in called `stack_status`. `GET
  /alerts` adds `undelivered` (over `undelivered_hours`, default
  `hours`) and `oldest_undelivered_at`. A non-JSON reply from workflows
  is now a tool error on every connector tool. Run `make connector-start`
  to ship it; no reconnect is needed. See TR-030.

- **Claude sees ClawRange's alerts.** Every message the workflows service
  sends to Telegram (alerts, digests, pulse picks, scheduled reports) is
  also recorded in the brain's `alerts` table, with the schedule or part
  that sent it and whether Telegram took it. A failed send retried with
  the same text within 24 hours keeps one row. `GET /alerts` (bearer only) and the
  connector's new read-only `alerts_recent` tool list them, so Claude
  Duet, the apps and Claude Code can answer "what did ClawRange alert me
  about today?". Homelab confirmation codes stay on Telegram only. Rows
  older than 30 days are pruned daily. To turn it on, rebuild workflows
  first (`make start-prod` in production; dev reloads on its own), then
  run `make connector-start` (it rebuilds the connector), then reconnect
  the connector in Claude's settings if the tool does not show. See
  TR-030.

- **Research finds Reddit threads again.** While Reddit is retired the
  `discourse` channel runs a site-limited web search over Reddit (one
  paid search per request, about $0.006) and returns the threads with
  their URLs and an estimated age (most are months old; a thread under 30
  days ranks higher, and `since` filters nothing on this path). It is
  back in the default channels. A `subreddits` entry that is
  not a Reddit name is refused with 422. Without `OPENROUTER_API_KEY` it
  stays retired. See TR-029.

- **Reddit picks again, through web search.** While Reddit is retired
  the hot pulse asks the proxy's search tier for threads in the scanned
  subreddits, keeps the ones posted in the last 10 days (judged from the
  post id against the clock) that match a project's terms, reports a
  failed search as an outage and a balance-floor hold as held, and runs
  its paid searches at most once an hour however often it is fired. See
  TR-029.
- **Homelab: the house's own "needs attention" list.** Set
  `attention_entity` in `config/homelab/ha-local.yaml` to an HA sensor
  whose `items` attribute lists `{text, level}` items. `/home` and the
  daily report then show them, with urgent items marked. They are
  report-only, and a missing or unavailable sensor reads as an outage.
- **Claude connector.** A remote MCP server lets claude.ai, Claude Duet,
  the mobile apps and Claude Code search the brain, queue tasks and run
  research, behind GitHub sign-in and a login allowlist. It is off until
  `make connector-start`; see `docs/claude-connector.md`.
- **`/todo` and `/shop`** add to and list Home Assistant to-do lists from
  Telegram, one item or a pasted list. Set `todo_lists` in
  `config/homelab/ha-local.yaml`.
- **Paper sleeves.** A profile's `paper` block records simulated trades for
  pre-registered rules in an append-only, hash-chained table. Nothing is
  ever traded. ETF sleeves need `TIINGO_API_KEY`.
- **`make grant`, `make grants` and `make revoke`** control which single
  files OpenClaw may read. Likely secrets are refused without `FORCE=1`.
- **`flasharb/`**, a flash-loan arbitrage contract. It lands a trade only
  when the proceeds repay the loan, its fee and the caller's `minProfit`.
  It has had an internal review only: read `flasharb/AUDIT.md` before
  deploying.

### Changed

- A deal is reported again once it is at least 10% cheaper than last
  reported, and a day with nothing new says how many deals are still live.
- The hot pulse looks back 3 hours by default (was 15 minutes). The morning
  digest's "popular" star needs at least 5 points.
- Lead sync messages you only when a lead is new or changed.
- `make start-prod` waits up to 60 seconds for OpenClaw and fails if it does
  not answer. `make restart` brings DeerFlow back if it was running.
- `reset.sh` no longer deletes `/tmp/deerflow-output`, and stops when
  DeerFlow's volumes cannot be removed.
- Quiet mode cannot be renewed past four hours without a watch pass in
  between.
- `POST /v1/embeddings` answers 502, not 401 or 403, when OpenRouter rejects
  our key.
- The guides, the persona and the help replies show the `/` commands: OpenClaw
  keeps any message that starts with `!` for itself. `.env.example` gains
  settings that were only in the code.
- Internal cleanup with no change in behaviour: duplicated helpers have one
  home each, command replies are turned into a stream in one place, and
  `init_db` is split into named steps. `llm_proxy.py` is split into
  `llm.py`, `provider_errors.py` and `reply_filters.py`, and
  `generators.py` is now the `generators/` package. The marketing profile no longer
  lists `!remember`, `!recall` and `!page`, which had no handler; run
  `make persona PROFILE=marketing`, then `POST /persona/render`, to pick
  that up.
- **`/home confirm` has no lockout any more (TR-032 changes TR-018).**
  A wrong code counts against the actions pending at that moment; one
  that takes 3 is cancelled and Telegram says so. A wrong code with
  nothing pending counts for nothing, so a caller without a code can no
  longer lock you out for 10 minutes. Asking for codes is limited to one
  per 10 seconds and 20 an hour. Settings changes from Claude use the
  same store (`homelab/codes.py`) and the same Telegram notice when wrong
  codes cancel one.
- The marketing profile describes `skrills` as what it is: a tool that
  syncs skills, commands, agents and MCP servers across coding agents,
  driven from its CLI or over MCP. It was listed as a trade-skill Chrome
  extension. Its topics, search terms and research-pulse topic follow,
  and the Construction subreddit is dropped.

### Fixed

- **The reviews of #69 to #74.** The ones you might notice:
  - Prices: discounts, gift cards, per-item, old and foreign amounts are no
    longer read as what a listing asks.
  - Chat: a missing key or empty credit is named, `!paid` is offered only when
    it can work, and a conversation too long for a model no longer closes the
    tiers for everyone. `/persona` says when the same feedback is already
    waiting.
  - Homelab: an empty Home Assistant or Kuma answer is an outage, a large
    watch pass keeps its most urgent alerts, and a used code sent again
    cancels nothing.
  - Income review: entries of a cancelled, failed or blocked review are in the
    next one, and the first review covers all entries. `/ledger verify`
    notices removed rows even after a new entry.
  - Schedules: old dedup and alert rows are cleaned up on a machine that
    sleeps at night. The catch-up summary names every missing part of a
    report. A wedged workflows server restarts itself.
  - Embeddings: one bad chunk no longer blocks the rest, and lasting failures
    show in `/healthz`.
  - GitHub: a silent connection is given up after 20 seconds and a rate limit
    fails at once. Reddit block pages count as refusals.
  - Bridges: tome tasks with a line break or no topic are closed as failed,
    and `make tome-bridge` reads `WORKFLOWS_PORT`.
  - `/task` followed by a line break, `/ledger undo #12`, and
    `/shop 1,5 l milk` work.
- Commands sent as a Telegram reply (`/ledger`, `/task`, `/home`, `/todo`
  and the rest) are answered by code again instead of going to a model.
- A Reddit reply that is not a list of posts counts as one failed request
  and no longer loses the posts other subreddits returned.
- An old `/ledger` line in a long session no longer makes the ledger's
  usage text replace OpenClaw's summary of that session.
- **Second review of #69: 104 findings.** The ones you might notice:
  - Chat: a short answer such as "First restart the router, then wait" is
    no longer thrown away as a non-answer. `/task` or `/persona` text that
    ends in a "status" or "help" line is saved whole. `!paid-invoices` and
    `!sub-task` no longer pick a tier.
  - Tiers: a rate-limited tier is left alone until its reset, an hour at
    most (10 minutes for the subscription when no reset is named). `!sub`
    and `!paid` still try at once. A long limit shows as TRIPPED in
    `/tier`. If OpenRouter's balance cannot be read for an hour, paid chat
    and paid web search stop until it can.
  - Schedules: a daily report with `catch_up: true` is also made up for
    when the machine wakes late (up to 4 hours). Other schedules say
    `missed its ... run` in `/sched`. Start-up no longer hangs after the
    autumn clock change. Pausing or deleting a schedule cancels its waiting
    catch-up run.
  - Search: vector and hybrid search no longer return only one long page.
  - Research: `relevance` is the score findings are ranked by,
    `metadata.also_in` names other channels that returned the page, and a
    finding without a URL is always `low`. arXiv is asked for its best
    matches, not its newest. A README over 1 MB counts as unreadable, not
    as "not listed".
  - Reports: the morning digest lists a post once. Repeated heartbeat scans
    show only new results. `content_idea` also uses tome and heartbeat
    research, one idea per piece. The CRM digest counts failed queries and
    escapes names for Telegram. A report sent again in full is no longer
    also listed as missed. Reports with many emoji are no longer refused.
  - Homelab: many monitors changing at once arrive as one line. A to-do
    item or home action with no answer is reported as unsure, not failed.
    A snooze can be ended while its source is down. No false "unavailable",
    "no heartbeat" or "ports closed" alert after the machine slept or a
    scan was partly unreadable. `flood_threshold` is 19 at most, so a burst
    fits the outbox. The security summary gives full counts. A
    clock that steps back no longer blocks confirmation codes.
  - Ledger: `/ledger` refuses an option it cannot read (`--date=...`,
    `--category`) instead of saving it as a note under today's date.
  - CRM: a sync that could store no row is an error, repeated rows are
    merged, and one connector syncs once at a time (409 for a second one).
    On the REST adapter a lookup that says it has more pages stops the
    sync instead of creating duplicate leads,
    `created_at` survives an update, and `GET /crm/leads` is 502 when the
    CRM is down.
  - Paper sleeves: a run fails, instead of losing the month's decision,
    when the price history is cut short. Deals read `$1.2k` as 1200.
  - Persona: deciding a proposal closes its draft task. An overlapping
    approve and reject can no longer leave a rejected line in `soul.md`.
  - Seeding: a name or repo already taken skips that row instead of
    stopping the boot.
  - Tome bridge: without `claude` installed, tasks stay pending and the
    bridge exits 2. Bad bytes in its output no longer lose a result.
  - Lifecycle: `make start` rebuilds the workflows image, and starts the
    existing one with a warning if the build fails. `make restart` brings
    back a connector that was running. `make setup` generates
    `PROXY_AUTH_TOKEN`. `make clean-volumes` fails when Docker fails. The
    connector can save sign-ins when the host user is not uid 1000.
- **Review of the whole codebase (#69).** The ones you might notice:
  - Homelab: a private file that is not UTF-8 no longer stops the service
    from starting. The security summary says `attention` when router data
    is old and `partial` when some was never published, instead of `ok`. A
    damaged port baseline or alert queue is reported, not silently
    replaced. A hardening step that can be rolled back says what it undoes.
  - Schedules: `every 1 month` is rejected (it ran every 5 minutes),
    `every 24h` works, a good run clears an earlier error, pausing by name
    pauses, and statuses say `skipped: ...` or name what failed.
  - Chat: a tier word in a display name or quoted text no longer picks the
    paid tier. Replies that mention `<search>`, are in Japanese or hold a
    long URL are no longer cut or thrown away. A reply cut at the token
    limit says so to streaming clients. A recovered tier is used again at
    once. `/projects add` keeps the settings you do not retype
    (`--subs ""` clears one). A `/task` write on the last line of other text
    is refused.
  - Heartbeat: a cancelled heartbeat gives its task back at once, and
    `HEARTBEAT_WATCH_ACTIVE` hours may cross midnight.
  - Brain: page graphs no longer explode on linked pages (500 at most), and
    a failed write no longer leaks into the next one. A chunk the embeddings
    provider refuses is skipped until its page is rewritten, but only after
    the provider has accepted a test input.
  - CRM: a CSV with a byte-order mark keeps its first column, blank cells no
    longer erase stored details, dates are stored as ISO (`YYYY-MM-DD` or
    `MM/DD/YYYY`; others are left out and counted), addresses match
    whatever their case, and a sync that keeps nothing is an error.
  - Ledger: totals are kept apart per currency, and an impossible month is
    refused.
  - Paper: a week with late Friday prices no longer breaks the track, and
    zero, negative or infinite prices are refused.
  - Deals: words match whole ("adapter" is not an RTX 6000 Ada, "unlocked"
    is not "locked"). Stored rows are judged again when read, so 30-day
    medians may move.
  - Research: arXiv answers again (https), and a lost source is named in
    `errors`.
  - Scripts: `setup_gateway.sh` keeps a Caddyfile you have edited,
    `make stop` and `make reset` stop with an error when Docker fails, and
    `make start` says when the stack is up but degraded.
  - Telegram: a long report of which only some parts arrived has its missing
    parts summed up later.
- `POST /persona/render` and approving a persona learning failed with a 500
  in the container, because the templates they fill lived in `openclaw/`,
  which only the host has. They moved to `workflows/persona_templates/`.
- The marketing profile has its own identity (John-117), so
  `POST /persona/render`, or approving a learning, also replaces an
  `IDENTITY.md` left by another profile.

- **A monitoring change cancelled by wrong codes is logged as `homelab`.**
  The notice reached Telegram but the alert log filed it under `other`,
  so `alerts_recent` with a homelab source missed it. The notice, for
  `/home` actions too, also says how many requests were cancelled: one
  wrong code counts against every pending one.
- **`homelab_status` counted ignored entities as unavailable.** It
  reported 74 unavailable while the daily report said 8: it added
  "unknown" to "unavailable" and skipped the ignore list. It now counts
  as the report does (one shared helper), with `unavailable`, `unknown`
  and `ignored` apart.
- **An edit to `ha-local.yaml` reaches the `/homelab/*` routes without a
  restart.** They kept the copy read at startup, so Claude saw the old
  ignore list and actions while the watch and `/home` used the new ones.
- **A failed fetch now logs the error type.** During the 2026-12-20 DNS
  outage every Telegram failure read `sendMessage failed: ` with nothing
  after it; it now names the error (`ConnectError`). The GitHub, Reddit,
  deals, rundown, research, embeddings, CRM and OpenRouter balance logs do
  the same.
- `PATCH /sched/{id}` applies every field it is sent. A body with
  `paused` used to drop `cron` and `kwargs` and still answer 200, so
  `{"cron": "*/30 * * * *", "paused": false}` resumed the old cron. Now
  the edit is applied first and the pause or resume last, a bad edit
  (an empty `cron` included) fails with 400 before anything changes, and
  an unknown id is 404.
- The Claude connector no longer offers `crm_query` or `homelab_status`
  when the active profile does not turn them on, so Claude no longer
  picks a tool that can only fail.
- A message with a `/ledger` line in it no longer reaches the LLM or the
  logs when other text follows (#57).
- A `/ledger` line followed by a list pasted with a line break other than
  a newline (a carriage return or U+2028, which clients show as new lines)
  no longer records an entry with the list as its note.
- The research, income review and content-idea schedules record their
  outcome, and a schedule with no registered generator is flagged.
- `/todo` and `/shop` no longer report an item that was already on the
  list as added when Home Assistant kept no new entry, and the reply says
  how many ticked or code-fence lines it skipped.
- A `/ledger` or `/home confirm` line pasted under `/todo` after a U+2028,
  NEL or other line break is now caught, like one after a newline.
- `make stop-prod` also removes the Claude connector, which `down` left
  running on the network it removes.

### Security

- Quoting a homelab alert, report or confirmation code no longer puts its
  text in front of a model, and a forwarded or pasted ledger, home or list
  reply is refused.
- When a message got no answer and OpenClaw puts it in front of the next one,
  a `/todo`, `/shop` or `/home` line in it is refused instead of being sent to
  a model. `/ledger` lines and quotes were already caught there.
- Stopping the Claude bridge with a request queued, or in its first moment,
  no longer leaves that conversation on disk.
- Names in model-written rundown text can no longer be tapped as links.
- Failed CRM syncs are logged without the portal URL or credentials.
- A `@` in a research topic is sent to the tome bridge's Claude session as
  `(at)`. Before, a topic could name a local file and have it read into the
  prompt.
- Quoting a ledger, homelab or to-do reply in Telegram no longer forwards
  its text to a model. The proxy now reads every form OpenClaw 2026.11.6
  uses: the quoted message, a quoted part of it, reply chains, recent
  messages, and the summaries it asks for and keeps when it shortens a
  session.
- Monitoring-change approvals on Telegram show entity ids exactly,
  underscores included.
- An agent or provider removed from the OpenClaw template is removed from
  the live config. `make grant` refuses more secret files, and paths with
  control characters.
- `make` targets no longer let the shell run text from `P`, `NAME`,
  `TOPIC` or `PROFILE`; `make setup` creates `.env` readable by you only;
  `make grant` refuses more kinds of secret file; CI jobs only read the
  repository; `.env.example` is scanned for secrets; and the connector's
  no-auth development mode serves this machine only.
- The connector image installs a hash-checked lock of every package,
  indirect ones included (`connector/requirements.in`, re-pinned with
  `make connector-lock`). The connector tests run at pre-push too.

## [0.2.0] - 2026-11-21

The first entry. It summarises the work since `v0.1.0` by theme rather
than commit by commit; `git log v0.1.0..v0.2.0` has the detail.

### Upgrading

- **n8n is gone.** The FastAPI workflows service on port 5678 replaces
  it, along with `scripts/test_n8n.sh`.
- **Every workflows route needs a bearer token** except the health
  checks, `GET /tier` and `GET /sched[/{id}]`. Set `PROXY_AUTH_TOKEN` in
  `.env` (`openssl rand -hex 32`); `make start` refuses to start with it
  empty or left at the template placeholder. Anything that runs
  `scripts/tome_bridge.py` directly, such as a systemd unit, needs the
  token too: give it a token-only `EnvironmentFile` (see "Heavy research
  via tome" in `docs/research-and-marketing.md`).
- **OpenClaw 2026.11.6 retires heartbeat config.** With a state dir from
  an earlier image, stop OpenClaw, back it up and run
  `openclaw doctor --fix --yes` before the first start (see "Upgrading
  OpenClaw" in `docs/DEPLOYMENT_GUIDE.md`); otherwise `render-config.js`
  exits non-zero and the container stops at start. The heartbeat's cadence
  and active hours are edited with `openclaw automations edit`.
- **The proxy token leaves OpenClaw's state.** On an install set up before
  0.2.0's SecretRef change, the startup secrets audit reports a plaintext
  `profiles.clawrange-proxy:default.key`. Run "Moving the proxy token out
  of OpenClaw's state" in `docs/DEPLOYMENT_GUIDE.md` once. It also
  recreates the heartbeat job, whose history is lost. Then rotate
  `PROXY_AUTH_TOKEN` ("Rotating PROXY_AUTH_TOKEN"), since older backups
  hold the old value.
- **Smoke-test scripts moved.** `scripts/test_*.sh` are now
  `scripts/tests/*.sh` without the `test_` prefix. The make targets are
  unchanged; update anything that calls the scripts by path.
- **`/docs`, `/redoc` and `/openapi.json` are no longer served.**
- **Tenant config moved into profiles.** Timezone, tracked projects,
  outreach policy and deal targets live in
  `config/profiles/<name>/profile.yaml`, selected by `CLAWRANGE_PROFILE`
  (default `starter`). Run `make profile PROFILE=<name>` after pulling.
- **Dev tooling runs through uv** (0.13.9 or newer). Run `make setup` (or
  `make hooks`) to install the pre-commit and pre-push hooks.

### Added

- **Multi-tenant profiles**: a declarative profile loader and validator,
  shipped `starter`, `marketing`, `lead-crm` and `chief-of-staff`
  examples, and a connector registry (source, transform, sink).
- **CRM**: a pluggable `CRMAdapter` (SQLite default, REST seam), read-only
  query templates with a natural-language router, and `/crm/*` routes,
  mounted only when the profile defines `crm`.
- **Persona learning**: profile-rendered `soul.md` and `identity.md`, an
  approval-gated propose/approve/reject loop (`/persona/*`, `!persona`),
  scheduled `persona_reflect`, and a git-tracked `learned.yaml` overlay
  with `make persona-export`.
- **Research orchestrator**: `POST /research` across Reddit, GitHub,
  OpenRouter `:online` web search, arXiv/Semantic Scholar and TRIZ, with
  ranking, triangulation, confidence flags, persisted sessions and
  `GET /healthz/research`. Heavy topics route to a local Claude Code
  session through `scripts/tome_bridge.py`, which gets no credentials:
  the bridge strips `PROXY_AUTH_TOKEN` and the make targets pass it only
  that token from `.env`.
- **Marketing orchestrator**: scheduled scans, the 8am `morning_digest`
  outreach rundown, `hot_pulse`, content ideas and `[DRAFT]` comment
  drafts queued for human approval. 14 generators in all.
- **Homelab deal rundown** (`homelab_deals`) over eBay, Slickdeals,
  ServeTheHome and Reddit, with a per-source status line in every report.
- **Brain**: persistent pages, timeline, links, tags, versions and graph;
  hybrid search with OpenRouter embeddings in sqlite-vec, falling back to
  keyword search; and an offline retrieval eval (`make retrieval-eval`)
  whose baseline gates every push.
- **LLM proxy**: OpenAI-compatible chat and `/v1/embeddings`, tiered
  routing across OpenRouter and Z.AI, an anti-hallucination guard and a
  balance circuit breaker.
- **Ops**: a heartbeat that OpenClaw runs as an automation job
  (`openclaw/sync-heartbeat.sh` ensures it, caps its tools and flags any
  other enabled heartbeat job as unhealthy) and the
  proxy answers in Python: it works one task per cycle, sends an hourly
  digest whose outage lines name each tier's cause (`out of credit`,
  `rate-limited`, `empty reply`), and closes its `Stale queue:` nudge from
  the live queue. Plus a watchdog that alerts Telegram when heartbeats
  stall, and a `/healthz` that names the degraded part (`db`,
  `vector_search`, `scheduler`, `profile`).
- Secure gateway deployment via Tailscale and Caddy (`make start-prod`).
- **Credential hygiene for OpenClaw**: the proxy `apiKey` is an env
  SecretRef that is never written to disk, agents' file tools are
  confined to their workspace (`tools.fs.workspaceOnly`), and a startup
  `openclaw secrets audit` marks the container unhealthy on any plaintext
  credential at rest.

### Changed

- `llm_proxy.py` split into `chat_commands.py`, `heartbeat.py` and
  `digest.py`.
- Docker images are pinned (`ghcr.io/openclaw/openclaw:2026.11.6`,
  `python:3.12.16-slim-trixie`).
- Ports bind `127.0.0.1` and the docker0 address only, never `0.0.0.0`.

### Fixed

- Scanner, LLM and fetch outages surface as errors (`UpstreamError`, HTTP
  502) instead of empty results.
- Stale `active` tasks are reaped after `HEARTBEAT_ACTIVE_REAP_HOURS`, and
  a task that keeps hitting LLM outages fails after `LLM_RETRY_LIMIT`
  cycles instead of retrying forever.
- Persona reloads fail closed when the profile breaks.

## [0.1.0] - 2026-03-27

Initial testbed: OpenClaw with n8n, DeerFlow and Ollama under Docker
Compose, plus CI, Makefile targets and the validation suite.

[Unreleased]: https://github.com/athola/clawrange/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/athola/clawrange/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/athola/clawrange/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/athola/clawrange/releases/tag/v0.1.0
