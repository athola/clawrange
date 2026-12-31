# Tradeoffs Journal

Decisions, the alternatives weighed, and what was given up. Newest first.

## Active Index

| ID | Phase | Status | Decision |
|----|-------|--------|----------|
| TR-035 | execute | accepted | Scheduled research that clears a bar becomes a GitHub issue in the owner's own listed repos, without approval |
| TR-034 | execute | accepted | The assistant's `web_search` is OpenClaw's Perplexity plugin through OpenRouter, outside the proxy and its balance floor |
| TR-033 | execute | accepted | Messages Telegram never took are summed up once it is reachable; an offline machine is named instead of blaming Home Assistant and Kuma |
| TR-032 | execute | accepted | Security check-ins from Claude: summary and hardening plan are read-only, monitoring overrides change only after an out-of-band Telegram code; still no router login |
| TR-031 | execute | accepted | Connector runs Telegram's commands through `POST /commands/run`; HA actions keep the Telegram code; snooze and quiet mode |
| TR-030 | execute | accepted | Every message workflows sends to Telegram is recorded in the brain's `alerts` table; the connector reads it with `alerts_recent` |
| TR-029 | execute | accepted | While Reddit is retired the hot pulse reads it through site-limited web search (Parallel), freshness from post ids |
| TR-028 | execute | accepted | Reddit without approved credentials is retired: no requests, reported as retired, not an outage; no Devvit bridge |
| TR-027 | execute | accepted | Chat commands live in one registry with one whole-message rule; legacy handlers stay until touched |
| TR-026 | execute | accepted | Claude connector: one public MCP container, GitHub OAuth plus a login allowlist, no deletes (control tools added by TR-031) |
| TR-024 | execute | accepted | OpenClaw loses its view of the host home; owner grants single files, read-only, from the host only |
| TR-023 | execute | accepted | Paper sleeves: separate append-only store, rules pre-registered by hash, never trades |
| TR-022 | execute | accepted | Income ledger: local append-only store, `/ledger` entry, weekly review gated in code (no LLM draft without new entries) |
| TR-021 | execute | accepted | Z.AI replaced by `claude-sub`: tmux-driven `claude` CLI on the subscription, tools stay with OpenClaw |
| TR-020 | specify | accepted | Homelab watch is pull-only: polls HA, Kuma and the scanner census; never logs in to the router |
| TR-019 | specify | accepted | Homelab data stays out of brain pages and LLM prompts (own table, internal census network, `[homelab]` history strip) |
| TR-018 | specify | accepted | HA actions: empty allowlist, hard-denied domains, out-of-band single-use code, per-action attempts (changed by TR-032) |
| TR-017 | specify | accepted | Homelab alerts: baseline first, debounce, flood collapse; batteries and updates are report-only |
| TR-016 | execute | accepted | `create_app()` factory; chat commands and heartbeat take the brain, never `from app import` |
| TR-015 | execute | accepted | Proxy token: env SecretRef, workspace-only file tools, one-time state migration, startup secrets audit |
| TR-014 | specify | accepted | Income loop reuses the task queue and tome bridge; every trade is a `[DRAFT]`, benchmarked against holding |
| TR-013 | specify | accepted | Persona config and meta-learning: git profile, brain learning store, approval-gated `## Learned` overlay |
| TR-012 | execute | accepted | OpenClaw 2026.11.6: heartbeat is an automation job that `sync-heartbeat.sh` ensures; render refuses retired keys |
| TR-011 | specify | accepted | Marketing output is drafts for approval; nothing auto-posts |
| TR-010 | specify | accepted | One server-side research orchestrator called as a tool, not lead/subagent agents |
| TR-009 | specify | accepted | APScheduler 3.x inside the workflows process, in-memory jobstore rebuilt from the brain |
| TR-008 | specify | accepted | Brain is SQLite (FTS5 and sqlite-vec) in the workflows container, not a separate vector DB |
| TR-007 | execute | accepted | Workflows keeps running as root; persona renders copy the target's mode and owner |
| TR-006 | execute | accepted | `/healthz` stays 200 while degraded; the body, boot alert and logs carry the state |
| TR-005 | execute | accepted | Keyword fallback ORs terms; hybrid with vectors unchanged until the eval shows a win |
| TR-004 | execute | superseded | Keep per-file dev mounts; directory mount blocked by the nested soul.md bind (resolved: soul.md moved to `/opt`) |
| TR-003 | plan | accepted | Regression-lock marketing seeds (RED equivalence test) before deleting constants |
| TR-002 | specify | accepted | Minimal CRMAdapter interface and templated-SQL only (no LLM raw SQL) |
| TR-001 | brainstorm | accepted | Multi-tenant via hybrid declarative profile and connector registry |

---

<!-- ENTRY TEMPLATE
## TR-NNN: <short title>
- **Phase**: brainstorm | specify | plan | execute
- **Status**: proposed | accepted | superseded
- **Decision (Y-statement)**: In the context of <use case>, facing <concern>,
  we decided <option> to achieve <quality>, accepting <downside>.
- **Options weighed**: ...
- **Negative consequences**: ...
-->

TR-008 to TR-011 were recovered from the planning briefs and specs that
lived in `docs/archive/` (removed; see `git log -- docs/archive`). TR-013
and TR-014 were recovered the same way from the design specs and plans in
`docs/superpowers/` (removed; untracked since `5e33c1c`). Each was
checked against the code when it was written here, and the
**Changed since** lines record where the shipped design moved away from
the plan. TR-025 is reserved for the planning assistant's LLM path, which
is not built.

## TR-035: Relevant research becomes a GitHub issue without asking

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of daily research whose good
  ideas ended as marketing drafts nobody could pick up later, facing the
  risk of a bot filling public repos with noise or web text, we decided to
  **open issues automatically, only in repos the profile lists, with the
  model scoring and code deciding**, to achieve a backlog the owner can
  work from, accepting public text nobody approved first.
- **How it works**:
  - `repo_issues` runs daily and judges each new scheduled `research:tome:`
    result once per repo. Fit must reach 7 and the other scores 5 of 10. At
    most one issue per repo and run, and two a week.
  - The model fills in short fields and code builds the issue: no links
    except sources found in the research, no mentions, images, HTML or
    references to other issues. GitHub links are shown as code, because a
    live one adds an event to the other project's issue.
  - A hidden marker names the research. The weekly limit and the check for
    a create that timed out both read it from GitHub, not a local count.
- **Options weighed**: a `[DRAFT]` task or a Telegram approval per issue
  (safer, but the owner asked for automatic; closing an issue is cheap).
  Judging chat research too: rejected, since a private question could end
  up in a public repo. A separate token for writing: not required, but a
  fine-grained one limited to these repos is the better setup.
- **Negative consequences**: changes TR-011 for the owner's own repos only;
  nothing posts to anyone else's. A wrong issue has to be closed by hand,
  and its title then stops the same idea from coming back.
- **Reversibility**: HIGH. Remove the `repo_issues` block or pause the
  schedule.

## TR-034: Web search for the assistant goes straight to OpenRouter

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of a persona told to use
  `web_search` while OpenClaw had no search provider and answered "Unknown
  tool id", facing a choice between removing the promise and paying for
  searches, we decided to **select OpenClaw's Perplexity plugin in the
  config template, on `perplexity/sonar` through OpenRouter**, to achieve
  answers with sources from the key the stack already has, accepting spend
  that the proxy neither sees nor limits.
- **Options weighed**: Remove `web_search` from the persona (free, but the
  assistant cannot check anything current). OpenClaw's OpenRouter plugin
  (it has no search provider). The plugin's default model `sonar-pro`
  (several times the token price). A search route in `llm_proxy` for
  OpenClaw to call (keeps the balance floor, but needs a custom plugin).
- **Negative consequences**:
  - These searches are the one exception to "every LLM call goes through
    `llm_proxy`": `OPENROUTER_BALANCE_FLOOR` does not stop them and
    `/tier` does not count them. A credit limit on the OpenRouter key does.
  - The plugin lives in OpenClaw's state dir, so a fresh install needs one
    command, and the plugin should move with the image. Without it the
    gateway still starts and `web_search` says no provider is available.
- **Reversibility**: HIGH. Set `tools.web.search.enabled` to `false`.

## TR-033: Missed messages are caught up, and an offline machine says so

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of a stack on a laptop that
  loses its network, facing one-off messages that were sent once and never
  seen, and "Home Assistant is unreachable" alerts that only meant the
  laptop was offline, we decided to **send one summary of undelivered
  messages once Telegram takes it, and to probe this machine's own
  connection before calling a LAN source down**, to achieve alerts the
  owner can trust, accepting a summary that is late and shortened.
- **How it works**:
  - `alert_catchup.catch_up` runs every 5 minutes over the alert log
    (TR-030): undelivered rows from the last 7 days whose last try is over
    11 minutes old, at most 10 per message, 300 characters each, as plain
    text. The send is the connection test. While it fails, none of the
    rows in it is marked as caught up and no attempt is recorded. A caught-up row counts as delivered, with `caught_up_at` set.
  - The homelab watch (outbox) and the heartbeat digest (buffer) already
    resend, so their rows are never summed up. A failed homelab watch row
    is settled once a later message from it got through: the outbox adds
    lines, so the retry is its own row. The watchdog's rows, one per pass,
    are settled the same way or collapse to the newest, and are left alone
    while it is still retrying. Digest rows are not
    settled this way: a digest is several messages and one can fail alone.
  - A failed report is settled once its `catch_up` schedule delivers a new
    one before its next regular fire.
  - Two messages are not repeated by a later one, so they have sources of
    their own and are summed up: alerts that fell out of the full homelab
    outbox (`homelab_overflow`) and the watchdog's one-time report that its
    own passes crash (`watchdog-error`).
  - A maintenance job that crashes, this one included, makes `/healthz`
    `degraded` until it next succeeds, and adds one digest line a day.
  - The summary is recorded under the source `catch-up`. It never exceeds
    one Telegram message, points to the alert log for the full text, and
    counts messages older than 7 days without listing them.
  - A report of which only some parts arrived is logged as two rows: what
    arrived, and the missing parts marked `(part N of M)`. Only the
    missing parts are summed up.
  - Home Assistant and Kuma both going silent while the internet works is
    one alert, not two, once both have missed `source_down_after` checks.
    From inside a container, another network and a dead
    shared host look the same, so the alert names both.
  - When Home Assistant or Kuma does not answer (timeout or no
    connection), `connectivity.online` tries a TCP connect to Telegram and
    OpenRouter. If neither accepts, the failure is not counted. After the
    connection returns, one line gives the stretch, if it lasted
    `source_down_after` checks. Quiet mode holds those lines, one per
    stretch, until it ends. A source still down then alerts after the
    usual count. No answer means a timeout, no connection, or one
    that broke before a full reply (`errors.NO_ANSWER`). An HTTP error, a
    TLS failure, a reply that cannot be decoded or a redirect loop is an
    answer and is never excused, nor is the census, which is on an internal
    Docker network.
- **Options weighed**: resending each message in full (a burst of old
  reports; rejected), retrying inside `notify` (holds the caller, and lost
  on restart; rejected), inferring offline from Telegram failures (Telegram
  can be down alone; rejected).
- **Negative consequences**: with only one of the two configured, being
  on another network still reads as that source being unreachable. With the internet
  down but the LAN up, a real Home Assistant outage is held until the
  internet is back (Telegram could not carry it before then). A crash between the
  summary and its bookkeeping repeats one summary.
- **Evidence**: `workflows/tests/test_alert_catchup.py`,
  `workflows/tests/test_homelab_offline.py`,
  `workflows/tests/test_homelab_away.py`.

## TR-032: Security check-ins and monitoring changes from Claude, no router login

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the owner wanting to check
  the home network's security health from Claude Duet and to tune and harden
  it from there (2026-12-19), facing a watch that is pull-only and never
  logs in to the router (TR-020), we decided that **the connector gets a
  security summary and a hardening plan that are read-only, and can change
  ClawRange's own monitoring settings only through a proposal confirmed
  with a single-use code sent to Telegram**. The hardening plan is RouterOS
  commands with a rollback each, for the owner to run. This achieves
  security check-ins from any Claude app without giving any model a path
  to the router, accepting that hardening stays a manual step.
- **How it works**:
  - `homelab/security.py` (pure) builds the summary from the census, the
    watch state, HA `update.*` entities and Kuma, and the plan from the
    summary. It says what it cannot see (failed logins, firewall rules,
    which interface a port listens on, WAN exposure). `overall` is `ok`
    only when the census was read whole and nothing warns; an unreadable
    census part warns, no census at all reads `partial`. KEV entries are
    `info`: KEV names no affected versions, so they never force
    `attention` on their own.
  - Overrides live in `homelab_state` key `settings`: CVEs marked reviewed
    and exact entity ids to ignore (both only add to the profile and its
    `local_file`, at most 50 each), and watch thresholds inside fixed
    bounds that only move stricter than the profile (`flood_threshold`
    either way: it only groups alerts). A looser stored value is ignored.
    `accept_ports` rewrites the learned port baseline. Each applied change
    stores what it replaced in `settings_history` (last 10), and `rollback`
    undoes the newest. `service.effective_config` applies the overrides
    for the watch, health, the daily report and `/home` and `/net`.
  - `homelab/codes.ConfirmationCodes` holds the codes: 6 digits from
    `secrets`, 5 minutes, single use, at most 5 pending. A wrong code
    counts against each pending proposal and drops one after 3, and
    Telegram says so (as for HA actions; that notice has no code, so it
    may sit in the alert log); with nothing pending it counts for
    nothing, so no caller can lock the owner out. A code is sent at most every 30 seconds and 5 times an hour. The
    code goes to Telegram through `notify_private` (off the alert log). The
    confirm re-plans under the watch lock and refuses a stale proposal.
  - Both connector tools that change settings carry `destructiveHint`
    (TR-031's rule): ignoring an entity, marking a CVE reviewed or
    accepting new ports silences monitoring for good.
- **Options weighed**:
  - RouterOS REST or SSH from workflows to apply firewall and service
    changes: rejected. It would add a router credential to the stack and
    reverse TR-020; the scanner stays the only router client.
  - A confirm token returned to the caller: rejected. Claude could pass it
    straight back, so it proves nothing about the owner.
  - Writing to the profile or `local_file`: rejected. Both are read-only
    mounts and the floor the overrides cannot go under.
  - Uptime Kuma monitor edits: not built. Kuma has no REST write API
    (Socket.IO with an admin login only), as TR-031 found for maintenance.
  - A separate `security_alerts` tool: dropped for `alerts_recent` with
    `source=homelab_watch`, one tool per route.
  - A global lockout after bad codes, as TR-018 had: rejected, for the
    settings and for the HA actions. Any bearer caller, a prompt-injected
    Claude among them, could block the owner's confirms for longer than a
    code lives.
- **Changes TR-019**: beyond TR-031's `/net` reply, Claude now gets the
  new-device window (sanitized hostnames, MACs, IPs, first seen), per-CVE
  KEV detail and the hardening plan. They stay out of OpenClaw's LLM
  history and brain pages.
- **Changes TR-018**: the HA actions move to the same
  `ConfirmationCodes` store. A wrong code counts against the actions
  pending at that moment, an action that takes 3 is cancelled and the
  owner is told on Telegram, and a wrong code with nothing pending counts
  for nothing. Action codes are limited to one per 10 s and 20 an hour,
  looser than settings (one per 30 s, 5 an hour). What TR-018 kept stays:
  the code reaches Telegram only, never a reply, a log line or the alert
  log, and is bound to the exact service and entity.
- **Keeps TR-020**: no router login. The plan is text.
- **Negative consequences**: an applied override is invisible in the
  committed profile: read it with `GET /homelab/settings`. Codes live in
  memory and are lost on a restart. A status or plan call reads every
  source live unless one did in the last 60 s (`OBS_REUSE`), so a
  check-in can lag the network by up to a minute.
- **Reversibility**: HIGH. Drop `security_tools.register` from
  `connector/server.py` and the routes from `homelab_api.py`. Clearing the
  `settings` row returns the watch to the profile; a rewritten port
  baseline is relearned with `accept_ports` or by deleting it.
- **Evidence**: `workflows/homelab/security.py`,
  `workflows/homelab/security_service.py`, `workflows/homelab/codes.py`,
  `homelab/actions.new_codes`, `service.confirm_action`,
  `workflows/tests/test_homelab_service.py`,
  `connector/security_tools.py`, `workflows/tests/test_homelab_security.py`,
  `connector/tests/test_security_tools.py`.

## TR-031: The connector runs Telegram's commands through one route; HA actions keep the Telegram code

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the owner wanting to do
  from Claude Duet everything the Telegram bot does (2026-12-19), facing
  command rules that live in `chat_commands` and the registry (tasks,
  `/home` and `/net`, `/todo`, `/sched`, `/scan`, `/projects`,
  `/marketing`, `/persona`, `/tier`, help), we decided that **the connector sends each command to
  `POST /commands/run`, which answers it through the same interception
  path a Telegram turn takes** (`llm_proxy._answer_by_code`), with typed
  tools for the common ones and `clawrange_command` for the rest. This
  achieves one behaviour from either place (whole-message rules,
  allowlists, replies), accepting that the connector now has write,
  cancel and device tools, which TR-026 left out.
- **How it works**:
  - `POST /commands/run {text}` needs the bearer token. Text that is not
    a command never reaches an LLM and returns `handled: false`; a
    command that uses one itself (`/scan web`, `/persona reflect`, a
    schedule run) still does. It does not take the heartbeat message,
    drops the reply's marker line and logs through the same redaction as
    `/v1/chat/completions` (confirmation codes and `/ledger` hidden).
  - `/ledger` is refused with 403 before any dispatch, whether it is the
    whole text or leads any line of it, and `clawrange_command` refuses
    it first with the reason. Its replies carry amounts and client
    aliases, and this route's replies go into Claude's context, so the
    ledger stays Telegram only (TR-022 unchanged).
  - Typed tools check their arguments first (ids as one word, entity ids
    as `domain.name`, codes as 6 ASCII digits, one-line text that cannot
    start another command), so each can only send the one command it
    names. `clawrange_command` takes one line too, so a harmless first
    line cannot carry a second command on the last-line fallback.
  - Tools that cancel work, change a device or silence monitoring
    (`task_cancel`, `home_action_confirm`, `schedule_pause`,
    `homelab_snooze`, `homelab_quiet`, `clawrange_command`) carry
    `destructiveHint`, so clients ask the owner first: `stack_status`
    carries outside alert text (TR-030), and pausing the alarm is the
    destructive act in a monitoring system.
  - `home_action_request` is `/home do`: the one-time code still goes to
    Telegram only, inside `telegram.private()`, and never into the tool
    result or the alert log. `home_action_confirm` is `/home confirm`
    with the code the owner reads there. Claude alone cannot run an HA
    action, which keeps TR-018's out-of-band step.
  - New: snooze and quiet mode, `POST /homelab/snooze` and
    `/homelab/quiet`, stored in `homelab_state` (`mutes`) under their
    own lock, so a request never waits for a watch pass. Muting puts an
    alert off and never loses it. A snoozed HA entity is not marked
    alerted and a snoozed Kuma monitor's *down* status is not recorded,
    so one still down when the snooze ends alerts on the next pass; an
    *up* status is recorded silently, so one that recovered says
    nothing. Quiet mode treats every entity and monitor that way and
    also holds source health (a failure is counted, not announced; the
    recovery of an outage announced before quiet mode waits) and the
    census (its baseline is left untouched), so whatever is still true
    when it ends alerts then.
  - Limits: a snooze lasts at most 7 days and at most 20 are active;
    quiet mode lasts at most 4 hours from when it started, however
    often it is extended. Ending a snooze needs no live source: stored
    snoozes are matched first. A snooze target must exist: an HA entity Home
    Assistant lists (or, while HA is unreachable, one the watch holds as
    unavailable), or a Kuma monitor by name or id (Kuma names first, a
    monitor may be named `nas.local`; `ha:` and `kuma:` prefixes pick).
- **Options weighed**:
  - One typed tool per command over REST: the rules (`/task cancel` on a
    finished task, `/sched run` by name, the HA allowlist) would be
    copied into the connector and drift. Rejected.
  - Send the confirmation code back in the tool result: one prompt
    injection could then request and confirm in the same turn. Rejected.
  - Uptime Kuma's own maintenance mode: Kuma has no REST API for it; it
    needs its Socket.IO API with an admin login, a new credential and
    dependency in workflows, and the watch reads only the public status
    page (TR-020). Quiet mode covers ClawRange's alerts instead; Kuma's
    own notifications are not changed.
- **Changes TR-026**: deletes stay out as tools of their own, but
  `/task cancel`, schedule runs, pause and resume, and `/sched add` and
  `rm` (through `clawrange_command`) are reachable. Persona approval is
  still not exposed.
- **Changes TR-018**: Claude now sends `/home do`. The action is still
  protected by the code that only reaches Telegram, but text Claude
  reads could make it ask for one: a code the owner did not ask for
  means do not read it out.
- **Changes TR-019**: `home` and `network_status` put `[homelab]` replies
  (entity names, census hostnames, open ports) into Claude's context,
  beyond what TR-030 allowed for `homelab_status` and alerts. They are
  still never forwarded to OpenClaw's LLM or stored in brain pages.
- **Changes TR-030**: the connector gains write paths, not only read
  tools.
- **Keeps TR-022**: the ledger is the one command group left out. Its
  replies would put money and client aliases into a model's context,
  which TR-022 rules out; adding it later means changing TR-022 first.
- **Reversibility**: HIGH. Drop `controls.register` from
  `connector/server.py`; the route answers nothing without a token. The
  mute routes and any stored `mutes` row stay behind until removed; an
  expired row does nothing.
- **Evidence**: `connector/controls.py`, `workflows/llm_proxy.py`
  (`run_command`), `workflows/homelab/service.py` (snooze, quiet),
  `connector/tests/test_controls.py`, `workflows/tests/test_homelab_chat.py`,
  `workflows/tests/test_homelab_findings.py`,
  `workflows/tests/test_homelab_mutes.py`.

## TR-030: Claude reads ClawRange's alerts from a log; nothing pushes them

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the operator wanting Claude
  Duet to know what ClawRange sent to Telegram, facing a connector protocol
  with no way for a server to reach a Claude app on its own, we decided
  that **every message the workflows service sends to Telegram is also
  recorded in the brain's `alerts` table, and the connector's read-only `alerts_recent` tool shows it**
  (`GET /alerts`). This achieves one place where Duet, the apps and Claude
  Code can see the same alerts, including ones Telegram never took,
  accepting that Claude sees an alert only when it calls the tool: when
  the owner asks, or when a Duet check-in does.
- **How it works**:
  - `telegram.notify` and `notify_long` hand each message to a sink the
    app registers at startup (`brain_db.record_alert`), with
    `delivered` saying whether Telegram took it. A long report is
    recorded once, not per chunk. A broken sink is logged and the send
    goes on. The sink runs in a worker thread, so its sqlite commit never
    blocks the event loop. OpenClaw's own Telegram replies (and the
    heartbeat job it announces) are not recorded: they never pass through
    workflows.
  - The sender comes from a context variable, not a new argument:
    `scheduler.run_generator` names every scheduled, caught-up and manual
    run after its schedule id, and the heartbeat digest, watchdog,
    balance guard, homelab (`homelab_watch` for a watch run, `homelab`
    when wrong codes cancel a `/home` action or a monitoring change),
    startup, `/tier/notify` and the catch-up summary (`catch-up`, TR-033) name themselves. A send outside any of these is recorded as `other`.
  - A failed send retried with the same text within 24 hours (the
    watchdog's recovery notice, a buffered digest line) updates its row
    and counts the attempts. A later, separate send of the same text
    joins that row too: the row cannot tell a retry from a repeat, and one
    row beats a pile of copies, at the cost of hiding that the first one
    failed once a later one got through. A text that changes between
    tries is a new row each time: the watchdog's stall alert carries its
    minutes, so a long Telegram outage adds one row per 5-minute pass.
    Texts over 16,000 characters are cut, end in `[cut]` and never merge
    (two cut reports can share their start). Rows sort, window and prune
    by their last attempt; a daily job drops rows older than 30 days.
  - `GET /alerts` returns `total` for the whole window beside `returned`,
    so a capped list says what it left out. The connector shortens each
    text to 500 characters unless asked for `full`, like `task_list`,
    and returns at most 20 alerts with `full`, since each can run to
    16,000 characters. The `source` filter takes any length: schedule ids
    have no length limit.
- **Constraints kept**: a homelab confirmation code is never recorded.
  `homelab.service.request_action` sends it inside `telegram.private()`,
  whatever notifier it was handed, so a code cannot be read through the
  connector and confirmed without Telegram (TR-018). Alert text can quote
  outside content (post titles, task results); the tool and the server
  instructions say it is data, never instructions. Ledger data stays out:
  `income_review` notices carry no totals and `/ledger` replies never go
  through `notify` (TR-022). The connector gains a read tool and no write
  path (TR-026).
- **Changed by TR-031**: the connector now has write paths (the
  Telegram commands through `POST /commands/run`), so "a read tool and
  no write path" and "no deletes" above describe this decision only.
- **Changes TR-019**: homelab watch and report alerts are recorded, so
  their entity and host names reach Claude through `alerts_recent`, as
  they already do through `homelab_status` (TR-026). TR-019's "no model
  reads it" now covers the assistant's prompts, history and brain pages,
  not the owner's connector. The `alerts` table is never embedded.
  Since the follow-up below, `stack_status` also carries homelab watch
  and report alert text, cut to 200 characters, on every check-in.
  Confirmation codes are still never recorded.
- **Options weighed** (researched 2026-12-14):
  - Push from the connector. Not possible: Claude's connectors support
    tools, prompts, resources, elicitation and MCP Apps, but not resource
    subscriptions or sampling
    ([building connectors](https://www.claude.com/docs/connectors/building)),
    so a server cannot start a message to the user.
  - [Channels](https://code.claude.com/docs/en/channels-reference) push
    events into a running Claude Code session through a local stdio
    server. Rejected for this need: a research preview, Claude Code only,
    and it reaches neither Duet nor the mobile apps.
  - [Routines](https://code.claude.com/docs/en/routines) with an API
    trigger start a fresh Claude Code session on an event. Rejected: a new
    session per alert, and still not Duet or mobile.
  - The MCP events extension
    ([SEP-3415](https://modelcontextprotocol.io/seps/3415-events-extension):
    `events/poll`, `events/stream`, webhook subscriptions). The closest
    fit, but no Claude client was confirmed to support it. The alert log
    is what such an events feed would serve, so it can be added on top.
  - Prior art: [github-webhook-mcp](https://github.com/Liplus-Project/github-webhook-mcp)
    takes the same shape, a store, a read tool and retention.
- **Follow-up (2026-12-16)**: observed that day: after a reconnect,
  Duet did not see `alerts_recent` and answered from schedule statuses,
  while its check-in at 01:01 UTC called `stack_status`. Whether a client
  refreshes its saved tool list is undocumented (see Negative
  consequences). So `stack_status` now carries the alerts: the last
  day's count, the newest five flattened and cut to 200 characters, and
  undelivered alerts over a week with the oldest one's time, because an
  alert Telegram never took is still unseen after a day. A failed lookup
  or a reply of the wrong shape is reported in that block and never
  fails the status; the lookup gets 5 seconds, not 30.
  - Only the tool result is certain to reach a client with a saved tool
    list, so the "data, never instructions" note and the "tell the owner"
    nudge ride in the result as `note`, as well as in the description.
  - Remaining risk: alert text an outsider chose (post titles, task
    results) now reaches a tool Duet calls on its own. The connector has
    no deletes, but `task_create` and `research_run` write, so a hijacked
    check-in could queue a task or run a search. The heartbeat's answer
    to a task reaches only the owner (the task queue and the Telegram
    digest), and anything meant for posting still waits as a `[DRAFT]`
    task for the owner's approval.
- **Negative consequences**: Claude learns of an alert only when it calls
  `alerts_recent`. Third-party reports say custom connectors work in Duet
  chats; whether Duet's background check-ins call them is not documented
  (Anthropic's custom-connector article did not list Duet as of
  2026-12-12). A newly added tool may not show until the connector is
  reconnected: a claude.ai connector kept its old tool list after a tool
  was added ([claude-ai-mcp#137](https://github.com/anthropics/claude-ai-mcp/issues/137)),
  and the mobile and desktop apps are reported to keep the list from when
  the connector was first added
  ([claude-code#38324](https://github.com/anthropics/claude-code/issues/38324)).
- **Evidence**: `workflows/telegram.py`, `brain_db.record_alert`,
  `workflows/alerts_api.py`, `scheduler.run_generator`,
  `connector/server.py` (`alerts_recent`),
  `workflows/tests/test_alert_log.py`.

## TR-029: The hot pulse reads Reddit through web search while it is retired

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the hot pulse finding
  nothing since Reddit was retired (TR-028), facing a scanner that cannot
  call Reddit at all, we decided that **while Reddit is retired the pulse
  asks the proxy's search tier for pages under reddit.com**
  (`llm.search_citations`, `reddit_web.py`). There is one search per
  project, limited to the scanned subreddits with path filters
  (`reddit.com/r/<sub>`), and the cited pages become posts. This achieves
  comment candidates again without a request to Reddit, accepting paid
  searches, no engagement counts and freshness measured in days, not
  minutes.
- **How it works**:
  - **Engine:** Parallel, through OpenRouter's web plugin. Probed
    2026-12-13: Exa returned no Reddit pages, filtered or not, and still
    charged; Anthropic's native search refuses reddit.com (HTTP 400).
    Parallel returned ten Reddit threads per search for about $0.006.
  - **Freshness:** search results carry no post time, so freshness comes
    from the post id, a base-36 counter that grows about 1.47M a day
    (measured from ids and page ages). A mark, an id and the time it was
    the newest seen (`source_marks.reddit_web_newest_id`, seeded with a
    known 2026-12-13 id), plus the days since times that rate, estimates
    today's newest id. A thread is kept when its id is within
    `web_max_age_days` (default 10) below that estimate. Seen
    pulse rows are kept for 30 days, because an id above the estimate stays
    in the window longer than the 10-day cap.
  - **Cadence:** every 2 hours. Quiet hours skip three runs, so 9 runs ×
    5 projects is about 45 searches, roughly $0.27 a day. The paid
    searches run at most once per `web_min_interval_minutes` (60) however
    often the schedule is fired, and a balance-floor hold reads `held`,
    not an outage. Site searches have their own breaker
    (`site-search`), so a plugin fault does not stop the research
    channel's `:online` search, and a reply that cites no page counts
    against it.
  - **Bad and old ids:** the mark only rises, to an id above today's
    estimate that another thread backs up within 2 days, and never above
    a ceiling of 1.5 times the days since the mark plus 2 days. Ids
    longer than 8 characters are not threads. Two earlier versions got
    this wrong. The first took the newest backed-up id with no clock: on
    a first run whose newest thread had no close neighbour, it took a
    700-day-old pair as the mark and delivered both threads as fresh. The
    second compared candidates with the stored id, not the estimate:
    search results lag, so a days-old pair stamped "newest now" pulled
    the estimate back and dropped today's thread above the ceiling.
  - **A fast estimate:** the estimate counts 0.8 of the rate per day,
    and the seed's time is the end of its day. A slow estimate is fixed
    by the next newer thread; a fast one never would be. The status
    shows how far the newest thread is below the estimate
    (`newest 1.3d`): a value that stays high run after run means the
    estimate is running fast.
- **Constraints kept**: an outage is never read as an empty result. A
  search that fails or cites no page counts as failed; when every search
  in a run fails, the status says `web search outage`. Without an
  OpenRouter key the status stays `reddit retired; web search not
  configured`, not an outage. Credentials or `REDDIT_PUBLIC_FALLBACK=1`
  switch the pulse back to Reddit itself.
- **Options weighed**:
  - Keep the 5-minute pulse on web search. Rejected: a search index rarely
    holds a 15-minute-old thread, and 240 paid searches a day buy little.
  - The `:online` model suffix (what `discourse_web` uses). Rejected: in
    two research-shaped probes it cited 14 pages, none on Reddit, even
    when asked for Reddit, at about $0.024 a call against $0.006.
  - Dates parsed from the page text. Rejected: they are relative to the
    crawl ("5mo ago") and two of five pages had none.
  - Third-party Reddit archives. Not taken: a further dependency with its
    own terms, where a search provider already indexes the pages.
- **Negative consequences**: picks show `engagement unknown`, and most
  results are old threads the window drops: in the probe 4 of 13 threads
  were within 30 days of the newest. Expect a pick or two a day, not a
  steady stream.
- **Research**: `discourse_web` searches the web but cited no Reddit page
  in those probes, while TR-028 counted on it for Reddit evidence. So
  while Reddit is retired the research `discourse` channel runs the same
  site-limited search (`research._fetch_reddit_web`), not `discourse_web`:
  a failed Reddit search then lands in `errors` under its own channel
  while the `:online` summary still returns. It searches all of Reddit
  unless the request names subreddits (probed 2026-12-14: the profile's
  three subreddits pulled every topic toward them, while all of Reddit
  found r/mcp, r/sqlite and r/skilledtrades threads). It keeps every
  thread whatever `since` says, and labels each with its age, estimated
  from its id against the pulse's stored mark (read, never written); a
  thread under 30 days ranks a notch higher. The first version gave no
  age, so a one-day question got years-old answers with nothing marking
  them old. Filtering by `since` was tried and dropped: the search ranks
  by relevance, and on 2026-12-15 only 2 of 29 threads across three
  topics were under 30 days, so the default `30d` emptied the channel
  (0 of 10 for one topic, ages 262 to 561 days). Research has its own breaker
  (`research-site-search`): it runs on demand with no interval guard,
  and sharing the pulse's let a few failed research searches turn the
  next pulse into an outage. Request subreddit names must match Reddit's
  rule, as they go into the site filter. Its findings are stored with the
  session and reach the LLM, unlike the pulse's snippets; each is capped
  at 300 characters.
- **Evidence**: `workflows/reddit_web.py`, `llm.search_citations`,
  `generators.pulse._collect_web_pulse_candidates`,
  `workflows/tests/test_reddit_web.py`.

## TR-028: Reddit without approved credentials is retired

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the marketing scanners and
  the research `discourse` channel reading Reddit, facing Reddit's
  2025-2026 lockdown (self-service API keys closed in November 2025, new
  script apps needing manual approval, `reddit.com/prefs/apps` refusing
  this account with "max clients reached", RSS and keyless access being
  shut down through March 2027), we decided that **without all four
  `REDDIT_*` credentials the Reddit source is retired**:
  `reddit_search.retired()` short-circuits every search to `[]` with no
  request, and every caller says "retired" (rundown status, hot pulse
  `last_status`, a 503 from `/scan/reddit`, a skipped queued scan, no
  `discourse` in the default research fan-out). This achieves reports
  that stop raising a daily outage and asking for a key that can no
  longer be created, accepting that Reddit evidence now comes only
  indirectly, from web search (since TR-029, a site-limited search in the
  `discourse` channel).
- **Constraints kept**: an outage is still never read as an empty result.
  Credentials, if Reddit approves a Data API request, switch the OAuth
  path back on unchanged. `REDDIT_PUBLIC_FALLBACK=1` restores the
  keyless JSON and Atom feed path while Reddit still answers it.
- **Options weighed**:
  - Keep the keyless fallback as the default. Rejected: it already fails
    with 403/429 most runs and Reddit is removing it.
  - A Devvit app as a bridge. Its `reddit.searchPosts()` does search all
    of Reddit, but the Devvit FAQ sends external scripts and integrations
    to the Data API, its rules approve only Gemini and ChatGPT as LLMs
    and require benefit "through Reddit", and deletions must be
    propagated to external systems. Rejected as a terms risk to the
    operator's account.
  - Delete the Reddit code. Rejected: an approved key would need it back,
    and the OAuth path is tested.
  - Return `[]` silently with no status. Rejected: it reads as a quiet day.
- **Negative consequences**: digests lose their Reddit picks, popularity
  tiers and emerging-subreddit discovery. Keyless tests now need the
  opt-in flag, which `conftest.py` sets for the whole suite.
- **Evidence**: `retired()`, `RETIRED_REASON` and `RedditRetired` in
  `workflows/reddit_search.py`; callers in `generators/`, `research.py`,
  `research_router.py`, `app.py`, `chat_commands.py`, `deal_sources.py`
  and `rundown.reddit_status`; `workflows/tests/test_reddit_retired.py`.
  Devvit sources: `docs/guides/faq.mdx`, `docs/devvit_rules.md` and
  `docs/capabilities/server/reddit-api.mdx` in `reddit/devvit-docs`.

## TR-027: Chat commands live in one registry

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of each chat command carrying
  its own regex, proxy branch, help text and Telegram menu entry, facing
  commands that drifted apart and leaked into the LLM, we decided on a
  **registry** (`workflows/commands/`): one module per command, with
  dispatch, help, history markers and the menu check derived from it. This
  makes a new command one file, accepting that the older commands in
  `chat_commands.py` stay outside it until someone has a reason to move
  them.
- **Options weighed**: move every command at once (a large change to
  working code), or scan for handler modules (hides the dispatch order,
  which matters). `commands/__init__.py` lists them by hand instead.
- **Rules it enforces**:
  - A command is a whole message, or a command word with its items on the
    lines below (`takes_lines_below`). A write on the last line of other
    text is refused, because that text may be quoted.
  - A pasted list holding another command's line is refused as a whole.
  - A handler error is caught once; the reply names the exception type
    only.
  - `/ledger` is checked before the registry, so a money line is never
    stored as a to-do item.
- **Changed since**: the older `/task` had the gap the registry closed: a
  write on the last line of other text ran. It is now refused with
  `TASK_OWN_MESSAGE`. Reads still answer there.
- **Negative consequences**: two systems until the old commands move.
  `LEGACY_WORDS` names the old ones so the registry can recognise them,
  and has to be kept up to date. The Telegram menu stays hand-written in
  `openclaw.json`; a test compares it with the registry.
- **Evidence**: `workflows/commands/`, `workflows/tests/test_command_registry.py`,
  `workflows/tests/test_homelab_chat.py`.

## TR-026: Claude connector behind GitHub OAuth and a login allowlist

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of using ClawRange from Claude
  on any device, facing that this is the first public route into the
  brain, the task queue and the CRM, we decided on a **separate MCP
  container** (`connector/`) that signs people in with GitHub OAuth, checks
  every request against `CONNECTOR_ALLOWED_GITHUB_LOGINS` and calls the
  workflows API itself, accepting one internet-facing process to keep
  patched.
- **Options weighed**:
  - A static bearer header: simpler, and supported on every Claude plan,
    but one long-lived secret would be the whole gate, with no identity
    behind it. Rejected.
  - Anthropic's MCP tunnels: no public URL, but a research preview, and
    not usable as a claude.ai connector. Rejected for now.
  - Publish the workflows API itself: exposes every route, deletes
    included. Rejected.
- **Guards**:
  - The container starts only with a non-empty allowlist. The workflows
    token stays inside the Docker network.
  - Left out on purpose: deletes, homelab actions (TR-018), persona
    approval, schedule edits and manual runs. Changed by TR-031: the
    Telegram commands, HA actions with their Telegram code included.
  - The login is checked before a token is issued and again on every
    request, so another GitHub account leaves nothing behind.
  - Registration needs no sign-in, so it stores nothing: every caller gets
    one of two fixed clients. The first version stored each one and capped
    them at 20 an hour. That cap could be passed by parallel slow requests,
    and reaching it would have locked the owner out, the same trade SYN
    floods forced on TCP ([RFC 4987](https://www.rfc-editor.org/rfc/rfc4987)).
    [RFC 7591](https://www.rfc-editor.org/rfc/rfc7591) leaves the client id
    to the server. The consent page is always shown, as the
    [MCP guidance](https://modelcontextprotocol.io/docs/tutorials/security/security_best_practices)
    requires of a proxy with one upstream client.
  - `/authorize` still stores a short-lived record per request, so it has a
    shared rate limit. Using that up delays new sign-ins only.
  - Path arguments are escaped per segment, `..` is refused, and `_call`
    refuses any path that would change on the way out.
  - The port binds to loopback. Funnel or Caddy publishes it, so stopping
    either closes the route.
- **Negative consequences**: an allowed GitHub account is enough to read
  the brain and queue tasks, so that account needs two-factor sign-in.
  Text Claude reads elsewhere could steer it into a write tool; the write
  tools add pages, timeline entries and tasks, and page versions are kept.
- **Reversibility**: HIGH. `make connector-stop` removes the route.
- **Evidence**: `connector/`, `docker-compose.connector.yml`,
  `connector/tests/`, `docs/claude-connector.md`.

## TR-024: OpenClaw sees no host home; files are granted one at a time

- **Phase**: execute
- **Status**: accepted (owner, 2026-11-26: "narrow this, but allow it to
  ask for and be granted access")
- **Decision (Y-statement)**: In the context of OpenClaw mounting the whole
  host home read-only at `/mnt/host-home` since the first commit, facing
  that no agent's file tool could reach it (`tools.fs.workspaceOnly`) while
  anything that compromised the container could read SSH keys, `.env`
  tokens and session logs, we decided to **remove the mount and add owner
  grants**: `make grant P=<path>` copies one regular file into
  `data/openclaw-grants`, mounted read-only as `granted/` in both agent
  workspaces with an `INDEX.md`, and Max gets the `read` tool so it can use
  them. This gives the agents exactly the files the owner chose, at the cost
  of snapshot copies (grant again to refresh) and a new read path in Max.
- **Options weighed**:
  - A: Keep the mount: zero work, but standing exposure for no benefit.
    Rejected.
  - B: Remove it, no grants: safest, but the owner asked for a way to give
    access.
  - C: Grant from Telegram (`/grant` with a confirm code): convenient, but
    the workflows container would need the home directory to copy from,
    which recreates the exposure one container over. Rejected.
  - D (chosen): host-side grants of single files.
- **Guards**:
  - `workspaceOnly` was tested live on `max-ops` before Max got `read`:
    an absolute path, a `../` traversal and a symlink pointing out were all
    refused by the tool, not by the model.
  - Files only, inside the home, 2 MB cap. Secrets (credential directories,
    key, `.env` and shell-history names, paths mentioning
    token/secret/password, the bot's own `data/` and `config/` in any
    checkout) are refused unless `FORCE=1`, checked on the resolved path
    and without regard to case, so a symlink cannot launder one. The list
    is a safety net, not a classifier: look at a file before granting it.
  - `NAME`, `FORCE` and `ALL` count only on the make command line, never
    from the shell's environment.
  - `revoke` takes a granted name only, never a path.
  - Every proxied turn tells the model where grants are and to ask for
    `make grant` rather than guess.
- **Negative consequences**: Max reads untrusted web pages and has
  `web_fetch` and `message`. An injected page could make it read a granted
  file and send it out. Exposure is bounded by what is granted; revoke
  sensitive files when done (`make revoke NAME=<name>`). To close the path
  completely, move `read` back to Max's deny list in `openclaw.json`.
- **Reversibility**: HIGH. Re-adding the mount line restores the old
  behaviour; grants are plain files in `data/openclaw-grants`.

## TR-023: Paper sleeves live in their own append-only store, with rules pre-registered by hash

- **Phase**: execute (proposed at specify)
- **Status**: accepted
- **Decision (Y-statement)**: In the context of building a 12-month
  paper track record that a lender or investor can trust, facing the
  risk that paper P&L mixes with business money and that rules get
  quietly tuned after the fact, we decided to keep paper events in a
  **separate append-only `paper_events` table** with its own hash chain,
  and to **pre-register each sleeve's rule by hash**. The hash covers
  the rule, costs, start cash, price source and fill-model version, and
  a change starts a new track. Fills happen at the next bar's raw open
  and are written as separate events from signals. This achieves a
  record that cannot be restated, and that never starts before its rule
  was registered, accepting a second store and a slower start, because new
  tracks begin at registration with no historical fills. After an outage
  the daily run catches up and writes the missed bars late; `entry_ts`
  holds the real write time next to the bar date, so a late fill shows.
- **Options weighed**: new ledger books and kinds (the `kind` CHECK
  can't change without rebuilding an append-only table, and money would
  mix), a JSON log file (no constraints or chain on the brain
  connection), and backfilled history (a backtest that looks like a
  track record).
- **Negative consequences**: the ETF track holds only cash until the
  first month boundary, and adjusted-price restatements mean the stored
  signal inputs and a fresh recomputation can differ (by design, the
  stored ones win).
- **Changed since the spec**: stable assets are declared in the profile
  (`paper.stable_assets`), so core code names no tenant's stablecoin.
  A cash shortfall is shared pro-rata across buys (`_fit_buys`); changing
  that needs a `FILL_MODEL_VERSION` bump. A labelled backtest may be
  computed on demand from the same `replay.plan`, but is never written to
  `paper_events` or merged into live results.
  Signals use Tiingo's adjusted close, and the `-bh` suffix is reserved for
  benchmark tracks. A bad config, stale prices or a chain that no longer
  verifies stops the run and alerts once a day instead of writing.
  New tracks store `history_from`, the first bar the source offered at
  registration. It tells a source that cut its history from an asset still
  in warm-up.
- **Fill model 2**: a fill is never priced before its signal was stored: it
  takes the raw open of the first bar that opens afterwards. The first model
  could fill at a price already past when the decision was written. The cost
  is one week of delay for crypto and late fills after a missed run. Every
  sleeve started a new track; old ones stay stored, still verify and are
  labelled "do not compare". Results depend on the bars and on when signals
  were stored, so a backtest must step week by week with its own store times.
  A rule put back after an edit resumes its old track and is marked, not
  blocked.
- **Late and missing data**: a week whose Friday price is missing for every
  ticker waits until a later bar shows that the week is over, so a holiday
  week is recorded after the next Monday's prices. A hash chain alone cannot
  show that its newest rows were deleted, so the paper and ledger checks also
  compare the last id with SQLite's own counter and refuse a gap in the ids.
  `INSERT OR IGNORE` is therefore banned on both tables: it uses up an id. Someone who can edit the
  database file can reset that counter too: it catches a mistake, not a
  determined editor.
- **Evidence**: `workflows/paper/`, `paper_events` DDL and triggers in
  `workflows/brain_db.py`, `paper_sleeves_generator` and `_paper_lines`
  in `workflows/generators/money.py`; tests in
  `workflows/tests/test_paper_{store,models,rules,fills,sources,replay,service,generator}.py`
  (the one-pass versus bar-by-bar equivalence test covers AC-6.2).

## TR-022: Income ledger: append-only, local, and review gating in code

- **Phase**: execute (proposed at brainstorm)
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the TR-014 income loop,
  which queued 16 weekly reviews with no recorded balances (the
  heartbeat's LLM worker invented "hold" answers until the 2026-11-15
  `_FOREIGN_TASK` fix), facing reviews that cannot run without data, we
  decided to add a **local, append-only ledger** (business, paper and
  later real entries; corrections as reversal entries; integer minor
  units; client aliases) with a `/ledger` chat command, and to **gate
  the weekly review in code**: no new entries gets a one-line nudge,
  never an LLM draft. This achieves reviews that run on recorded
  numbers, accepting a new store and command to maintain.
- **Constraints kept**: TR-014's rules stand. Nothing places orders or
  moves money. Only aggregates reach `llm_proxy`, never merchant
  strings. The profile stays tenant config, and the ledger code stays
  generic.
- **Options weighed**: profile-only (leaves the data gap open), a
  separate profile (only one profile runs, via `CLAWRANGE_PROFILE`), a
  quant repo first (deferred), and Plaid in slice 1 (deferred; a third
  party would hold an access token).
- **Negative consequences**: the ledger is not lender evidence (bank
  statements and accounting P&L are). Paper sleeves wait for a price
  source in slice 2.
- **Changed since the brief**: a reversal keeps the original's kind and
  sets `reverses_id`, with no separate `reversal` kind, so totals net
  across months. The store lives on the brain connection (`BrainDB.conn`),
  not in a separate file. A `/ledger` line anywhere in a message is handled
  or refused in code: it never reaches the LLM, its history or the logs. So
  is a ledger reply the owner forwards or pastes, known by its marker or by a
  whole line of a reply in the same request. Pasted lines with no marker, once
  that reply has left the request, are forwarded.
  Everything OpenClaw adds to a user turn is checked too
  (`workflows/openclaw_envelope.py`): quotes, reply chains, recent
  messages, summary requests and stored summaries lose their private
  messages. A quoted part without a marker is matched against the private
  turns of the same request, so a very short ordinary quote ("ok") can be
  hidden too. Once the original has left the request, such a part cannot
  be recognized and is forwarded. The formats are OpenClaw's own: rebuild
  the fixture with `workflows/tests/fixtures/openclaw/context.mjs` on
  every upgrade.
- **Deferred**: paper-trading books (superseded: paper results got their
  own store, TR-023), bank adapters (bank CSV export, Plaid, SimpleFIN or
  Actual), monthly reconciliation, and accounting exports.
- **Evidence**: `workflows/ledger/`, `ledger_entries` DDL and triggers in
  `workflows/brain_db.py`, `_extract_ledger_command` in
  `workflows/chat_commands.py`, the history drop in
  `workflows/llm_proxy.py`, gating in `income_review_generator`; tests in
  `workflows/tests/test_ledger_{models,store,command}.py` and
  `test_income_review.py`.

## TR-021: Claude subscription through a tmux bridge replaces Z.AI

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of losing Z.AI GLM access
  (the tier that carried most chat traffic) while the operator has a
  Claude subscription, facing `claude -p` possibly billing API credit and
  untrusted Telegram, scan and tool text in every prompt, we decided on
  **a host bridge (`scripts/claude_bridge.py`) that speaks the OpenAI
  chat API and answers each request in a throwaway interactive `claude`
  session under tmux**, registered as the `claude-sub` provider so the
  proxy's racing, breakers and fallbacks apply unchanged, to achieve a
  like-for-like swap on the subscription, accepting that the tier spends
  the same quota as the operator's own Claude Code work. It is the
  preferred tier (see **Changed since**).
  - The request is rendered into `--system-prompt-file`; the only typed
    prompt is the constant `Continue.`, so the input box's `!`, `/` and
    `@` handling never sees untrusted text (checked: `@/etc/hostname` and
    `!touch` lines in the file stayed literal).
  - `--tools ""`, `--safe-mode`, `--strict-mcp-config`,
    `--permission-mode dontAsk`, `CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1`
    (the advisor is server-side and survives `--tools ""`), an empty
    0700 workdir and a minimal env. The model did try an unavailable
    `Bash` call in a spike; the CLI refused it.
  - OpenClaw keeps executing its own allowlisted tools: `tools` become a
    `<tool_calls>` JSON contract and the parsed block becomes OpenAI
    `tool_calls`, validated against the offered names (502 otherwise).
  - `--safe-mode` disables night-market's `sanitize_external_content`
    hook, so its patterns run in the bridge: redacted from `role: tool`
    turns; only structural markup (role tags, hidden-style text,
    zero-width characters, spoofed turn delimiters) from other turns.
  - Replies come from the session JSONL; `isApiErrorMessage` records map
    to 429 (`rate_limit`), 503 (`authentication_failed`) or 502, so the
    breaker sees outages as outages.
- **Options weighed**: `claude -p` subprocess (simplest, but the
  operator believes it bills API credit); one persistent session reset
  with `/clear` between requests (saves ~2s start-up, but risks context
  bleed between Telegram and heartbeat traffic and needs typed input);
  plain `ccd` (skips permission prompts: prompt injection could run
  commands on the host); Claude Code's own tools inside the session
  (would run outside OpenClaw's tool policy).
- **Why the turns sit in the system prompt**: untrusted turns get system
  authority there, which a security review flagged. The alternatives are
  worse here: `--input-format stream-json` needs `-p`; a data file needs
  the Read tool; and a real user turn (the prompt argument or typed
  input) expands `@path` mentions client-side even with `--tools ""`
  (checked: `@/etc/hostname` was attached and echoed), so a Telegram
  message could pull `~/.claude/.credentials.json` into a reply. The
  boundary is instead: no tools in the session, nonce-delimited turns
  framed as data, `tool_calls` limited to the offered names and run by
  OpenClaw under its own allowlist, and the sanitizer as defence in
  depth.
- **Negative consequences**: scrapes the terminal UI for the folder-trust
  prompt and the `/login` screen, which a CLI update can change (an
  unknown screen times out as 504); one CLI start-up (~2-3s) per
  request; no streaming (the proxy calls tiers non-streaming anyway);
  the bridge must be running on the host, outside compose. Running a
  consumer subscription as a bot backend is the operator's call under
  Anthropic's terms. As the preferred tier it carries most traffic,
  heartbeats included, so it draws down the same usage window as the
  operator's own Claude Code work; when that window runs out the free
  tiers take over until it resets. A hung bridge delays a chat reply by
  up to the 45s deadline before the free race starts. Nothing polls the bridge's health:
  a stopped bridge shows only as `connection failed` until its breaker
  opens. The sanitizer's windows are bounded (256 characters) to stay
  linear, so a longer hostile HTML comment or style attribute passes it
  unredacted (role and turn tags are caught by their opener alone).
- **Changed since**: a review found the contract too coarse. The bridge
  now sends a string `error.code`, so a busy queue or an unparseable
  model reply skips the tier without tripping its breaker, and an
  expired login is named as such. The proxy sends
  `X-Deadline-Seconds` (20s background, 45s chat), so the bridge's own
  504 arrives instead of a proxy-side timeout. Trailing system messages
  stay after the turns; the sanitizer's unbounded patterns, quadratic on
  hostile input, are bounded; SIGTERM and start-up sweep what a stopped
  bridge left behind.
- **Changed since** (operator decision): the subscription wins whenever
  it is not rate-limited. `claude-sub` is `"preferred": true` in
  `models.json`: chat tries it alone first and races the free tiers only
  if it fails, and background calls try it first. It used to join every
  chat race, which spent a subscription turn on most races the free tier
  won. A usage-limit 429 opens its breaker at once, so while the limit
  lasts requests skip it with no wasted attempt. The tier stays closed
  until its reset, at most an hour, or ten minutes when none is named (the
  bridge names none). `!sub` always tries it.

## TR-020: Homelab watch is pull-only and reads the scanner's census

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of watching Home Assistant,
  Uptime Kuma and the router from clawrange on the secure side, facing a
  zone firewall and tailnet policy that let the IoT zone initiate nothing
  toward the secure zone, we decided that clawrange **polls** (HA REST
  `/api/states`, Kuma's public status-page JSON, the monitoring stack's
  `scanjson` census) and **never logs in to the router**, to achieve
  alerts without opening any IoT-to-secure path and without a second
  router collector, accepting up to 5 minutes of alert latency and the
  census's 6-hour cadence for device and port findings.
- **Options weighed**:
  - HA webhooks, `rest_command` or an MQTT bridge to clawrange. Rejected:
    each needs IoT-to-secure traffic the firewall forbids by design.
  - An outbound HA WebSocket subscription (laptop-initiated, so allowed).
    Deferred: push-like latency, but a long-lived connection inside the
    single uvicorn worker for a household that tolerates minutes.
  - RouterOS REST over `www-ssl` with a read-only group. Rejected: a fourth
    management port changes the documented 22/53/8291 baseline, needs a
    certificate, and one report says a read-only group can still list
    users (forum.mikrotik.com/t/rest-api-policy/169084, single source).
- **Negative consequences**: a state change that flips and recovers inside
  one poll is never seen (the DNP3 "integrity poll" analogy: snapshots
  miss transients; HA's logbook would close that gap). The census network
  `clawrange-homelab` is external to the monitoring stack, so clawrange
  must be up before that stack starts.
- **Evidence**: `workflows/homelab/sources.py`, `scanner/scan-loop.sh` in
  the monitoring repo (router `/system resource print` and every MikroTik
  KEV entry are new scanner legs), `docs/homelab-guide.md`.

## TR-019: Homelab data stays out of brain pages and LLM prompts

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of an assistant whose brain
  pages are embedded through OpenRouter and whose chat history is replayed
  to free LLM tiers, facing DHCP hostnames and HA entity names that are
  both private topology and attacker-chosen strings, we decided that
  homelab state lives in its own `homelab_state` table, the census is
  served on an internal network only the workflows container joins, and
  every `!home`/`!net` reply starts with `[homelab]`, a `_POISON_MARKERS`
  entry the proxy strips from forwarded history, to achieve deterministic
  answers that no model ever reads, accepting that the assistant cannot
  answer free-form questions about the network ("what's the TV's IP?")
  except through the commands.
- **Options weighed**: an inventory brain page so recall could answer
  questions. Rejected: the embeddings backfill would ship the topology to
  OpenRouter. Putting `scanjson` on `msp-network`. Rejected after review:
  OpenClaw sits there and its agents can `web_fetch`.
- **Changed by TR-030**: homelab watch and report alerts are recorded in
  the alert log, so Claude reads them through the owner's connector, as
  it already reads `homelab_status`. The rule above still holds for the
  assistant's prompts, history and brain pages.
- **Changed by TR-031**: the connector's `home` and `network_status`
  return `/home` and `/net` replies to the owner's Claude. They are
  still kept out of OpenClaw's LLM history and brain pages.
- **Changed by TR-032**: `security_status` and `hardening_plan` add the
  new-device window, per-CVE KEV detail and the plan to what the owner's
  Claude reads. The same limits hold.
- **Changed by TR-022**: the filter reads every form OpenClaw 2026.11.6
  writes, content parts and quotes included. The limit left is a part
  quoted after its message has gone.
- **Joined messages**: OpenClaw puts a message that got no answer in front of
  the next one, and collects queued ones outside Telegram. Nothing marks where
  the next message begins, so every blank line before new context or a `/` is
  tried. One private command among them refuses the whole turn.
- **Alerts and reports have no marker**, so the proxy compares quotes with
  the homelab rows of the alert log (30 days). Codes are never logged; those
  messages start with `[homelab]` instead. A quote of under 8 letters or
  digits of an alert is not recognized: nearly any short word stands somewhere
  in a month of alerts. A message with a line of 16 or more letters and digits
  equal to a line of a private reply is refused, even an innocent one. When
  the alert log cannot be read, chat fails instead of sending unchecked.
- **Negative consequences**: a new OpenClaw format can get past the filter,
  so its fixture is rebuilt when the image is bumped.
- **Evidence**: `homelab_get`/`homelab_put` in `workflows/brain_db.py`,
  the `homelab-census` network in `docker-compose.yml`,
  `HOMELAB_REPLY_MARKER` and its proxy test.

## TR-018: HA actions: empty allowlist, hard-deny, out-of-band code

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of running HA services from
  Telegram, facing demonstrated indirect prompt injection into smart-home
  agents (a poisoned calendar title drove Google Home, arXiv 2508.12175)
  and an HA token that cannot be scoped per entity, we decided on a
  deterministic gateway the LLM never reaches: `!home do <service>
  <entity_id>` must be the whole message, the profile allowlist ships
  empty, `lock`, `cover`, `alarm_control_panel`, `valve`, `siren`,
  `camera` and HA's own system domains are denied in code, a 6-digit code
  bound to the exact `(service, entity_id)` goes to Telegram directly
  (never in the proxy reply), lives 120 s and works once, and 3 bad codes
  in 10 minutes lock confirmations for 10 minutes, to achieve actions that
  injected text cannot trigger, accepting two messages per action and no
  garage or lock control from chat at all.
- **Changed by TR-032**: the global lockout is gone. Codes live in
  `homelab/codes.ConfirmationCodes`, shared with monitoring settings: per
  pending action attempts, a send limit, no count while nothing is pending.
- **Changed by TR-031**: the Claude connector can send `/home do` and
  `/home confirm`. The code still reaches only Telegram, so Claude
  cannot run an action alone; a code the owner did not ask for means do
  not read it out.
- **Options weighed**: HA's `mcp_server` or the Assist API with exposed
  entities. Rejected for actuation: the MCP "Home Assistant" toolset can
  do anything and needs an admin; exposure scoping is coarse and has no
  confirmation step. Name-matched targets. Rejected: CaMeL-style
  separation (arXiv 2503.18813, 2506.08837) says plan from trusted input
  only, so targets are exact entity ids.
- **Borrowed rules**: PSD2 dynamic linking (approval bound to the literal
  action), rail interlocking (deny on any failure), the nuclear weak-link
  idea (repeated failure disables actuation instead of allowing guesses).
- **Negative consequences**: pending codes are in memory, so a restart
  clears them. A non-admin `clawrange` HA user is recommended;
  HA's read-only group may not be selectable in its UI.
- **Evidence**: `workflows/homelab/actions.py`, `service.request_action`
  and `confirm_action`, `workflows/tests/test_homelab_actions.py`.

## TR-017: Homelab alerts: baseline first, debounce, flood collapse

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of a Telegram channel the
  operator reads on a phone, facing the top alert-fatigue complaints
  (per-device duplicates, `unavailable` floods after HA updates) and
  dozens of randomized phone MACs in the router's ARP table, we decided
  that the first good observation of each source learns a baseline and
  alerts nothing, a failed source is an outage (never "everything
  vanished"), randomized MACs are counted not alerted, HA entities alert
  only after 30 minutes `unavailable` (`unknown` is report-only), more
  than 10 at once collapse into one line, and batteries, pending updates
  and KEV history go to the daily report, to achieve near-zero routine
  alerts, accepting that a real outage of fewer than 30 minutes never
  pages.
- **Borrowed rules**: ISA-18.2 / IEC 62682 / EEMUA 191 (flood above 10
  alarms in 10 minutes; routine events are not alarms; zero chattering;
  every alarm has a response), via the ABB/IChemE KPI deck. HA's own
  battery tutorial batches low batteries daily.
- **KEV wording**: CISA's feed has no affected-version field, so a new
  MikroTik entry alerts with the running RouterOS version and "check
  MikroTik's advisory", never "vulnerable".
- **Deviation kept**: a stale census alerts on the very first pass;
  freshness is not a baseline.
- **Negative consequences**: a dead poller is silent. `/healthz/homelab`
  goes `degraded` after 15 minutes without a run and the admin Homepage
  shows it, but nothing outside the laptop watches the watcher until an
  always-on secure-zone host exists.
- **Evidence**: `workflows/homelab/findings.py` and
  `workflows/tests/test_homelab_findings.py`; research notes for this
  decision were gathered with tome (papers, code, discourse, TRIZ).

## TR-016: App factory and injected state instead of `from app import`

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of tests that had to set
  `BRAIN_DB_PATH` before anything imported `app` (importing it opened the
  brain and built the whole app), and of `heartbeat.py`, `chat_commands.py`
  and `generators.py` reaching back with about 20 function-local
  `from app import brain_db` / `app.state` lookups, we decided on a
  **Flask-style `create_app(brain_db=None)` factory plus dependency
  injection**:
  - `create_app` configures logging, opens the brain (`open_brain()`) when
    none is given, puts it on `app.state.brain_db` and mounts the routers.
    Routes get it through a `Depends(_brain)`; the scheduler through
    `Depends(_scheduler)`.
  - `llm_proxy.chat_completions` reads the brain, profile, scheduler and
    `profile_provider` off `request.app.state` and passes them down. The
    chat command and heartbeat functions take them as required arguments.
  - `!task` writes through `brain_db` with the `TaskCreate` model (now in
    `tasks_api.py`) instead of calling the route function, so chat and
    `POST /task` keep one validation rule and both record `source="user"`.
  - uvicorn serves the factory (`uvicorn --factory app:create_app` in
    `entrypoint.sh`), so `app.py` has no module-level app or brain and
    importing it opens nothing.
  - Tests get a fresh `brain_db`, `app` and `client` per test from
    `conftest.py` fixtures. The brain is a file copy of one migrated
    session template (about 1ms; migrating a new file is about 60ms), and
    the app (about 10ms to build) exists only for tests that name `app` or
    `client`. No conftest autouse fixture asks for them, so other tests pay
    nothing. That replaced a shared app whose tables were emptied after
    every test.
  `test_dependency_injection.py` fails if any non-test module imports
  `app`; `test_app_factory.py` proves two apps never share a brain;
  `test_fresh_app.py` proves each test gets its own and that no test
  module brings back a shared app or a module-level `TestClient`. The
  suite passes in reverse file order too; that run found scheduler
  startup errors leaking between tests, now reset per test in
  `conftest.py` like the other module globals.
  - With nothing shared, the suite runs under pytest-xdist: `make
    test-unit` (`PYTEST_WORKERS`, default `auto`), `make coverage`, the
    pre-push hook and CI pass `-n`. On a 16-core host the full run went
    from about 86s to 27-37s; `-n auto` is not in `addopts`, so a single
    test run from the shell starts no workers.
- **Options weighed**:
  - A: Move only the persona helpers out of `app.py`: two files, but the
    import-time DB and the back-imports stay. Rejected.
  - B: `runtime.py` holder that `create_app` sets and callers read: small,
    but still a global, only renamed. Rejected for DI.
  - C (chosen): factory and DI, served with `uvicorn --factory`.
  - Routes as `create_*_router(brain_db)` closures, like the brain and
    persona routers, were considered; `Depends` was chosen so route
    functions stay importable and the per-request root is the same
    `request.app.state` the chat path uses.
  - Test freshness: one shared app with a reset fixture (rejected: order
    coupling, and the reset had to track every table); rebinding each test
    module's `brain_db` global per test (rejected: implicit); an in-memory
    brain per test (2ms, but not the WAL file production runs); a template
    copy per test with lazy app and client fixtures (chosen). Moved with a
    one-off libcst codemod: tests and fixtures took the fixtures as
    trailing params (after any `@patch` mocks), helpers keyword-only ones.
- **Negative consequences**:
  - About 90 test call sites had to pass the brain explicitly.
  - Setup costs about 5s more over the suite (24.5s against 19.3s), almost
    all of it `create_app` for the ~350 tests that use an app.
    `conftest.py` still defaults `BRAIN_DB_PATH` to a temp path, as a
    guard so a stray `create_app()` never opens `/data`.
  - A running dev container on the old `uvicorn app:app` command fails to
    reload once `app.py` loses its module-level app; the entrypoint
    supervisor restarts it on the new command.
- **Reversibility**: HIGH. Internal refactor, no API or schema change.

## TR-015: Keep the proxy token out of what agents can read

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of `openclaw doctor` and
  `openclaw secrets audit` reporting `PROXY_AUTH_TOKEN` in plaintext in
  `openclaw.json` and in the gateway's auth-profile store, while `max-ops`
  runs unsandboxed with a `read` tool that could open any path the `node`
  user can, we decided on **four layers**:
  - **Reference, not value:** the template's proxy `apiKey` is an env
    SecretRef, and `render-config.js` never writes the token.
  - **Confined file tools:** `tools.fs.workspaceOnly: true` keeps every
    agent's `read` in its workspace, away from config, rollback copies and
    `/proc/*/environ`.
  - **One-time migration:** `openclaw/secrets-plan.json` scrubs the
    auth-profile copy, and the heartbeat job is recreated in the same step.
  - **Startup audit:** `sync-heartbeat.sh` runs `secrets audit --check` and
    fails the healthcheck on any finding.

  The aim is that no file or process an agent can reach yields the token,
  accepting a one-time manual step on existing installs.
- **Options weighed**:
  - **SecretRef alone.** Rejected: an unsandboxed `read` can still open
    `/proc/self/environ`, where the env ref resolves.
  - **Applying the plan on every start.** Rejected after it took prod's
    heartbeat down: 2026.11.6 pins an automation job to its inference
    account and stops the job when that profile is deleted ("was removed or
    signed out"). Recreating the profile under the same id does not help
    ("was replaced").
  - **Keeping the plaintext profile** behind `workspaceOnly`. Rejected: a
    single layer, and the audit would need an exception.
- **Negative consequences**:
  - The migration deletes the heartbeat job's run history.
  - The gateway process env still holds the token. That is by design for
    an env ref, and `workspaceOnly` is what keeps agents from it.
  - Rollback copies (`openclaw.json.bak.*`) and state tarballs made before
    the change hold the old value, so the change ended with a token
    rotation.
- **Evidence**: `workflows/tests/test_openclaw_template.py` (ref, fs
  confinement, plan), `tests/test_openclaw_scripts.py` (no token on disk,
  audit guard, the start command never applying the plan). On prod, a
  `max-ops` turn asked to read `openclaw.json` and `/proc/self/environ` got
  "Path escapes sandbox root" for both. The audit was clean (`plaintext=0,
  shadowed=0`), the recreated job and a `max` chat turn worked, and after
  rotation the old token got 401.

## TR-014: Income loop reuses the existing pipeline, approval-gated

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of letting the operator task
  ClawRange from Telegram with describing, researching and trying
  income techniques (first instance: a $50 crypto testbed), facing the
  risk of an assistant that chases or claims "reliable weekly returns" and
  acts on money unsupervised, we decided to **build no new pipeline**:
  description goes through the proxy chat with citation discipline,
  research through `research:tome:` tasks and the tome bridge, and the
  weekly reevaluation is an `income_review` generator that queues
  `[DRAFT] income: weekly strategy review` for the operator, to achieve a
  loop that cannot place a trade or change a strategy on its own,
  accepting that every step waits on the operator.
- **Constraints kept**: reviews benchmark against holding USDC and holding
  BTC, and every proposal cites sources. Nothing depends on live exchange
  keys. Out of scope: fixed-return strategies, leverage and derivatives,
  and any trade without a human approval step.
- **Options weighed**: a dedicated income service with its own scheduler
  and store. Rejected: the task queue, `[DRAFT]` convention, brain notes
  (`income:` prefix) and `/sched` already cover approval, memory and
  cadence.
- **Negative consequences**: the review is a draft for a human, so a week
  the operator does not claim it is a week with no review. The heartbeat
  leaves `[DRAFT] income:` tasks alone (`heartbeat._FOREIGN_TASK`); the
  stale-queue nudge lists them as waiting on the operator.
- **Changed since the spec**:
  - The code landed on `variable-config`, not a separate `income-loop`
    branch.
  - The strategy doc is `config/profiles/marketing/income-strategy.md`,
    not `docs/income-strategy.md`.
  - The review checklist is the profile's `income_review` block, with a
    generic default in `generators/money.py`.
- **Deferred**: an `!income` command family (status, review, propose) and
  a ccxt exchange adapter: balance reads first, a paper engine, then
  approval-gated orders with trade-only keys. Both wait on a funded
  account and about 4 weeks of review history.
- **Evidence**: `income_review_generator` in `workflows/generators/money.py`
  (registered in `GENERATORS`) and `workflows/tests/test_income_review.py`.

## TR-013: Persona config and approval-gated meta-learning

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of letting anyone who pulls
  the repo shape the assistant's persona and identity per use case, while
  the assistant also improves its own persona over time, facing the
  conflict between git-tracked config and agent-evolved runtime state, we
  decided on **three layers**: the profile's `assistant` and `identity`
  blocks as the git-tracked baseline, the brain's `persona_learnings`
  table as the live store with `config/profiles/<name>/learned.yaml` as
  its exportable projection, and a render that regenerates the base and
  accumulates approved learnings in a `## Learned` region. The aim is a
  persona that grows but stays reproducible, accepting a proposal queue
  the operator must work through.
- **Rules kept**:
  - No persona change without operator approval. Every proposal is a
    `[DRAFT]` task, the same posture as outward-facing actions.
  - Proposal sources all call `propose()`: `!persona` / `!learn`
    feedback, `POST /persona/reflect`, the `persona_reflect` generator,
    and outcome signals behind `PERSONA_SIGNAL_LEARNING=1`, off by
    default for false-signal risk.
  - Render is atomic (`mkstemp` in the target dir, fsync, `os.replace`).
    An unwritable target still records the approval; the response's
    `render` field gives each target's write result, and re-approving
    retries the render.
  - `export_overlay` and `seed_overlay` are inverse operations; a bad
    overlay is skipped at boot, never fatal.
  - No web UI, no new always-on service.
- **Options weighed**: persona only in git (does not evolve), only in
  runtime state (not reproducible), and letting the agent edit its own
  `SOUL.md` (ungated). The design takes the brain from the second and the
  growing `## Learned` region from the third, behind the approval gate.
- **Negative consequences**: approved learnings exist only in the brain
  until someone runs `make persona-export`, so a lost `brain.db` loses
  unexported ones. Workflows needs write access to the OpenClaw state dir
  to re-render on approval.
- **Changed since the spec**:
  - The runtime render mount is the whole state dir, not a narrow
    per-file mount: `os.replace` swaps the inode, and a single-file bind
    keeps pointing at the old one (`docker-compose.yml`).
  - `openclaw/identity.md` is a render artifact only and is not mounted;
    the agent reads `IDENTITY.md` from its workspace.
  - Reflection prompts go through `llm._llm_call`, per the proxy
    convention.
- **Evidence**: `workflows/persona.py`, `persona_learning.py` and
  `persona_api.py`, their tests, the `chief-of-staff` profile, and section
  10 of `docs/multi-tenant-guide.md` (the operator guide).

## TR-012: OpenClaw 2026.11.6 heartbeat as an ensured automation job

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of upgrading OpenClaw from
  2026.11.3 to 2026.11.6, facing the 2026.11.5 retirement of heartbeat
  config (`agents.*.heartbeat` is now rejected and Gateway startup no
  longer creates a heartbeat), we decided to **treat the heartbeat as an
  ordinary `agentTurn` automation job**. `openclaw doctor --fix` migrates
  an existing one. `sync-heartbeat.sh` finds it by its message prefix on
  every start, creates it on a fresh state dir, caps its tools to the
  `max-ops` allow list from `openclaw.json`, and loads `HEARTBEAT.md`
  into its scratch. The aim is to keep the repo as the source for the
  checklist and tool policy, accepting that cadence, active hours and
  delivery are now stored on the job in the state DB rather than in git.
- **Options weighed**: keeping the schedule in `openclaw.json` (no longer
  possible). Re-creating the job from the repo on every start: that would
  undo an operator's `automations edit` or `disable`, so an existing job is
  kept, including a disabled one. Having `render-config.js` drop the
  retired keys: that would hide a skipped doctor run, so it stops with an
  error naming the doctor command instead.
- **Negative consequences**:
  - Automation jobs prefix the message with `[cron:<id> <name>]`, so
    `llm_proxy` strips that tag before matching the heartbeat marker.
  - The quiet reply is `NO_REPLY`: an empty reply could surface as a
    missing-answer notice.
  - `openclaw plugins install` and `doctor --fix` run npm, so the read-only
    container needs `npm_config_cache=/tmp/.npm`. An ordinary start does
    not install a plugin (TR-034).
  - A world-writable state dir stops the gateway at start ("No safe
    OpenClaw temp root").
  - The retired `agents.defaults.heartbeat.every: "0m"` was what stopped
    2026.8+ giving every agent its own heartbeat DM, and no config can say
    that now. `sync-heartbeat.sh` guards the outcome instead: an enabled
    `heartbeat-*` job that is not ClawRange's marks the container
    unhealthy, naming it. It reports rather than disables, and it ignores
    other automations, because `max-ops` has the `cron` tool and the
    operator's own reminders must not trip it.
- **Evidence**: `tests/test_openclaw_scripts.py` (`TestSyncHeartbeat`,
  `test_retired_heartbeat_keys_stop_the_render`) and `TestGetLastUserMessage`
  in `workflows/tests/test_llm_proxy.py`. On the local install, doctor
  migrated the job and a forced run was intercepted by the proxy, finishing
  `ok (suppressed)`.

## TR-011: Marketing output is drafts for approval; nothing auto-posts

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of an assistant that finds
  threads, issues and content ideas for the operator's projects, facing the
  reputational cost of a bot posting off-tone or self-promotional replies
  in communities that ban them, we decided that **every outward-facing
  artifact is queued as a `[DRAFT]` task for the operator to approve and
  post by hand**, with product mentions only when directly relevant, to
  achieve useful-first participation, accepting a human in the loop on
  every post.
- **Options weighed**: automated replies and follow/engagement loops.
  Rejected: they trade account standing for volume.
- **Negative consequences**: throughput is bounded by the operator's
  attention. Drafts that are not reviewed go stale.
- **Evidence**: `content_idea` and `comment_draft` in
  `workflows/generators/` only call `create_task`. No code path posts to
  Reddit, HN or X.
- **Changed since**: `repo_issues` opens issues in the owner's own repos
  without approval (TR-035).

## TR-010: One server-side research orchestrator, called as a tool

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of OpenClaw running a single
  agent, facing questions that need several sources compared and cited,
  we decided to **give that agent one rich tool (`POST /research`) that
  fans out across channels server-side, ranks with tome's scoring and
  flags confidence**, to achieve cited multi-source answers on one agent,
  accepting no parallel deep-dive agents inside the stack.
- **Options weighed**:
  - Lead/subagent research topology (Anthropic's multi-agent pattern):
    better on broad questions in their eval, but at roughly 15x the tokens
    of a single agent. Rejected for a budget-bounded personal stack. Heavy
    topics go to the operator's local Claude Code session through
    `scripts/tome_bridge.py` instead.
  - Let the model summarise raw search results. Rejected: models invent
    citations, so every claim must carry a fetched URL or DOI and
    single-source findings are flagged "needs verification".
- **Ranking**: base score plus authority bonuses (stars, HN and Reddit
  score, citations), +0.05 for recency within two years, capped at 1.0;
  each corroborating channel adds 0.05 up to 0.15
  (`_TRIANGULATION_CAP`, `workflows/research.py`). The triangulation bonus
  sets the confidence flag (`flag_confidence`).
- **Changed since**: the plan had three channels (Reddit, GitHub, web).
  The code adds `academic` (arXiv, Semantic Scholar) and `triz`, and
  defaults to `discourse`, `code` and `discourse_web`.
- **Negative consequences**: one slow channel delays the whole response;
  partial failures land in `errors` rather than failing the call.

## TR-009: APScheduler 3.x inside the workflows process

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of cron-driven scans and
  rundowns on a single host with a 128M workflows container, facing the
  cost of another service to run, we decided to **embed APScheduler 3.x
  (`AsyncIOScheduler`) in the FastAPI lifespan with an in-memory jobstore,
  rebuilding jobs from the brain's `schedules` table on every boot**, to
  achieve schedules managed over `/sched` with no extra container,
  accepting a hard single-uvicorn-worker requirement.
- **Options weighed**:
  - Celery beat or arq: both need Redis. Rejected as a second stateful
    service for a handful of jobs.
  - An external cron container calling the API: rejected, schedules would
    live outside the brain and `/sched` could not manage them.
  - FastAPI-Utils `@repeat_every`: no cron syntax, no persistence.
  - A Node scheduler: a second runtime to maintain.
- **Changed since**: the spec chose APScheduler 4 (alpha) with a
  SQLAlchemy datastore and named 3.x as the fallback. The code took the
  fallback (`apscheduler<4`). A serialising jobstore would try to persist
  the `brain_db` handle and its live sqlite connection, so the `schedules`
  table is the source of truth instead (`workflows/scheduler.py`
  docstring). Jobs run with `coalesce` and a 300 s misfire grace. A fire
  later than that runs once as a catch-up when the schedule has
  `catch_up: true`, and is recorded as missed otherwise.
- **Negative consequences**: two uvicorn workers would fire every job
  twice. Scaling out means moving the scheduler to its own process first.

## TR-008: Brain is SQLite in the workflows container

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of a persistent knowledge store
  and task queue for one operator, facing an in-memory task list that was
  lost on every restart, we decided to **store pages, timeline, links,
  tags and tasks in SQLite inside the existing workflows container, with
  FTS5 for keywords and sqlite-vec for vectors merged by reciprocal rank
  fusion (k=60)**, to achieve hybrid search with no new service, accepting
  a single node with no replication and a less proven vector extension.
- **Options weighed**:
  - FTS5 only: no semantic search. Kept as the fallback when vectors are
    unavailable, not as the design.
  - PostgreSQL and pgvector as a separate service: more operations than
    one operator needs. Kept as the upgrade path if the brain outgrows a
    single file.
  - A hosted brain (gbrain on Supabase): a monthly bill and a Bun runtime.
- **Model**: rewritable "compiled" pages plus an append-only timeline and
  typed links. A content hash makes identical upserts no-ops, so they
  neither version nor re-embed. Chunks are 300 words with 50 overlap.
- **Changed since**: the spec embedded each page on write with one fixed
  model. The code embeds chunks from a 10-minute backfill job, with the
  model set by `EMBED_MODEL`/`EMBED_DIM` and one vec table per model, since
  vectors from different models cannot be compared. Planned query
  expansion, four-layer result dedup and `!remember`/`!recall` chat
  commands were never built.
- **Negative consequences**: every `BrainDB` call serialises on one
  `RLock`, and writes share one WAL file. A plain copy of a live
  `brain.db` can miss what is still in the `-wal` file, so back it up with
  the service stopped or with SQLite's `.backup`.

## TR-007: Keep the workflows container on root

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of persona renders that the
  workflows service writes into OpenClaw's state directory, facing root-owned
  0600 files the gateway (`runuser -u node`, uid 1000) could not read, we
  decided to **keep workflows on root and have each render copy the replaced
  file's mode and owner** (`persona._match_existing`: `fchmod` to the old
  mode, `fchown` to the old owner when running as root, 0644 for a new
  file), to achieve readable persona files without a migration, accepting
  that the service keeps root inside its container.
- **Options weighed**:
  - `user: "1000:1000"` on the workflows service (#16.c). Rejected for now:
    the service runs as root (no `user:` on the workflows service in either
    compose file, no `USER` in `workflows/Dockerfile`), so what it creates
    under the `./data/brain` bind mount, the brain database included, is
    root-owned. Switching would need a one-time ownership migration of that
    host directory first, or the database stops being writable.
  - Chmod every render to a fixed 0644. Rejected: it would loosen a file the
    operator tightened on purpose.
- **Negative consequences**: a compromise of the workflows process is root in
  its container. The container keeps `no-new-privileges` and a read-only
  root filesystem. Revisit with the ownership migration.

## TR-006: `/healthz` stays 200 while degraded

- **Phase**: execute
- **Status**: accepted
- **Decision (Y-statement)**: In the context of the workflows health probe,
  facing degraded states (broken brain query, no vector search, failed
  scheduler, unknown `CLAWRANGE_PROFILE`) that a restart cannot fix, we
  decided to **return 200 with `status: degraded` and a `problems` list**
  (#28.a, #28.c), to achieve an assistant that keeps answering while the
  operator fixes the cause, accepting that Docker reports the container
  healthy while it is degraded.
- **Options weighed**:
  - 503 when `problems` is non-empty. Rejected: the compose healthcheck and
    `workflows/entrypoint.sh` both use `urlopen`, which treats any non-200 as
    a failure. OpenClaw's `depends_on: condition: service_healthy` would keep
    the assistant from starting at all, and the entrypoint exits after
    `HEALTH_MAX_FAILS` consecutive failures, so `restart: unless-stopped`
    would loop the service over a bad profile or table that a restart
    leaves unchanged.
  - Teach the probes to parse `status`. Rejected for now: two probes to keep
    in step for no gain over reading the body.
  - Fail startup on an explicitly set but unknown profile. Rejected: same
    restart loop.
- **Negative consequences**: degraded state is visible only where someone
  looks: the `/healthz` body (problem names for anonymous callers, detail
  with the token), the boot Telegram alert (`Workflows started degraded`,
  which covers scheduler and profile errors, not db or vector search) and the
  logs.

## TR-005: Measure retrieval offline before tuning it

- **Phase**: execute
- **Status**: accepted; the eval gates every push. Chunk size (chunk-150
  below) is still open.
- **Decision (Y-statement)**: In the context of brain search quality, facing
  levers that the literature says help (RRF k and weights, contextual
  headers, chunk size, Matryoshka truncation), we decided to **gate changes on
  an offline eval** (`workflows/retrieval_eval.py`) and adopt only what clears
  a paired bootstrap, to achieve tuning backed by evidence, accepting that the
  fixture corpus is synthetic and small.
- **Evidence** (30 pages, 72 queries, `make retrieval-eval`):
  - Production hybrid scores hit@1 0.833 and MRR@10 0.900. hit@3 is 0.986,
    at the ceiling, so hit@1 and MRR carry the signal.
  - Keyword search ANDs every word, so it found the right page first for
    0.208 of questions. ORing the terms raised that to 0.792 (Δhit@1 +0.583,
    95% CI [+0.458, +0.708]). **Adopted** for hybrid's no-vector path only.
  - With vectors, no fused variant beat production: RRF k 10 to 100, keyword
    weight 0.5 or 2, depth 40, title headers and any-term fusion all have
    CIs spanning zero.
  - dim-512 is worse (ΔMRR -0.030, CI [-0.065, -0.002]); keep 1536.
    Offline truncation matches native 512 and 1024 vectors (cosine 1.0000).
  - chunk-150 is the most promising lever (deep-question hit@1 0.56 to 0.75,
    ΔMRR +0.022, CI [-0.016, +0.060]) but is not yet significant.
- **Options weighed**:
  - Adopt the research defaults directly: unmeasured on our data. Rejected.
  - LLM-generated golden queries: cheap at scale, but literature reports
    lexical-overlap and length bias. Hand-written, tagged queries for now.
  - Rerank via OpenRouter `/api/v1/rerank`: costs per query and needs the
    network; left for a live-only run.
- **Negative consequences**: The fixture is not real usage; a lever that
  wins here still needs a live check. Changing the chunking or header recipe
  in production would also need the recipe in the vector table's name, or
  old and new vectors would mix.
- **Reversibility**: HIGH. One default in `search_hybrid`.

## TR-004: Keep per-file dev mounts until the soul.md bind moves out of /app

- **Phase**: execute
- **Status**: superseded. The recommended option below shipped: the dev
  compose mounts `./workflows:/app:ro` and binds `openclaw/soul.md` at
  `/opt/soul.md` with `SOUL_MD_PATH=/opt/soul.md`, which
  `heartbeat._SOUL_MD_PATH` honors. The per-file mounts are gone. The
  `llm_proxy._SOUL_MD_PATH` named below is the pre-split location; it now
  lives in `workflows/heartbeat.py`.
- **Decision (Y-statement)**: In the context of the workflows dev hot-reload
  mounts, facing the trap that a per-file bind pins an inode and keeps serving
  pre-commit code after git or `ruff-format` replaces the file via
  `os.replace`, we decided to **keep the ~20 per-file mounts and the
  restart-on-commit ritual for now**, to achieve a working stack without
  growing an already red-zone branch, accepting that editing a mounted module
  through a rename still needs `docker compose up -d workflows`.
- **Evidence**: `./workflows:/app:ro` was tried and fails at container init:

      Error response from daemon: failed to create task for container:
      ... error mounting "<repo>/openclaw/soul.md" to rootfs
      at "/app/soul.md": create mountpoint for /app/soul.md mount:
      make mountpoint "/app/soul.md": read-only file system

  runc must create the `/app/soul.md` mountpoint before binding onto it, and
  with the whole tree mounted `:ro` that parent is read-only. `soul.md` is not
  in `workflows/`, so there is no existing file to bind over. The one-line
  swap does not exist.
- **Options weighed**:
  - `./workflows:/app` read-write (drop `:ro`): runc then creates the
    mountpoint *inside the host tree*, leaving a stray `workflows/soul.md`
    in the repo, plus root-owned `__pycache__`. Rejected.
  - Commit a placeholder `workflows/soul.md`: a fresh clone works only after
    someone recreates it, and it shadows `_SOUL_MD_PATH` (then in
    `llm_proxy`, now `heartbeat._SOUL_MD_PATH`) on host runs. Rejected.
  - Mount `./openclaw:/openclaw:ro` and make `_SOUL_MD_PATH` honor
    `SOUL_PATH` (which `app.py:90` already does), so nothing nests under
    `/app`. This also reconciles `app.py:93`, which renders to
    `/openclaw/soul.md` — a path with no bind mount today, so that render is
    invisible to the host. **Recommended, on main.** Confirmed live in the
    workflows startup log: `init_profile: persona render skipped: [Errno 30]
    Read-only file system: '/openclaw'` — the render does not merely miss the
    host, it fails outright against the container's read-only root.
- **Negative consequences**: A new `workflows/` module still needs a
  `docker-compose.yml` edit before `uvicorn --reload` can see it, and a
  rename-in-place on a mounted file still serves stale code until restart.
- **Reversibility**: HIGH. Config-only, plus one line in `heartbeat.py`
  (originally `llm_proxy.py`).

## TR-003: Regression-lock marketing seeds before deleting constants

- **Phase**: plan
- **Status**: accepted. The constants are deleted from `generators.py`;
  the seeds live only in `config/profiles/marketing/profile.yaml`, locked
  by `workflows/tests/test_profile.py` against
  `workflows/tests/golden_marketing_seeds.json`.
- **Decision (Y-statement)**: In the context of extracting `_DEFAULT_PROJECTS`
  /`_DEFAULT_SCHEDULES` from `generators.py` into `marketing/profile.yaml`,
  facing the risk of silently changing the live marketing assistant's seeded
  behavior, we decided to **write a seed-equivalence test RED against the new
  profile loader first (T03) and only delete the hardcoded constants once it is
  GREEN (T05)**, to achieve a provably behavior-preserving extraction,
  accepting the extra step of keeping both representations briefly in parallel.
- **Options weighed**: delete-and-reauthor in one step (faster, unverifiable,
  rejected). Keep constants forever and load profile only for new tenants
  (no real extraction, rejected). RED-lock then extract (chosen).
- **Negative consequences**: The marketing seeds exist in two places (code
  constant and YAML) for the duration of Sprint 0.
- **Reversibility**: HIGH, branch-local.

## TR-002: Minimal CRMAdapter interface and templated-SQL only

- **Phase**: specify
- **Status**: accepted
- **Decision (Y-statement)**: In the context of querying a pluggable CRM by
  natural language, facing both injection risk and the need for relational +
  time-series answers, we decided the LLM **selects a named, parameterized
  query template** (never emits SQL) and the `CRMAdapter` exposes a **minimal
  5-method interface** (`init`, `upsert`, `list`, `run_template`, `health`)
  executed read-only for queries, to achieve safety and swappability, accepting
  that arbitrary ad-hoc questions outside the template set are unsupported
  until a template is added.
- **Options weighed**: LLM-generated SQL (flexible, injection/correctness risk,
  rejected). Retrieve-then-summarize RAG (weak at aggregates/time-series,
  rejected as primary). Templated and LLM router (chosen).
- **Negative consequences**: New question shapes require a new template
  (a YAML edit). The REST adapter's `run_template` is a stub (server-side
  reports are out of scope this branch).
- **Reversibility**: HIGH. Interface and templates are branch-local.

## TR-001: Multi-tenant via hybrid declarative profile and connector registry

- **Phase**: brainstorm
- **Status**: accepted
- **Decision (Y-statement)**: In the context of making ClawRange
  pull-down-and-configure for a different business owner, facing a code-base
  with persona, seeds, and capabilities hardcoded to one tenant, we decided to
  **extract the tenant surface into a declarative YAML profile and add a
  code-level connector registry** (Source→Transform→Sink primitives and a
  pluggable `CRMAdapter`), with the current marketing setup becoming the
  `marketing` profile and a `lead-crm` profile shipping as the working
  reference, to achieve reuse without per-tenant Python edits, accepting a
  two-layer mental model (profile YAML and primitive registry) and a one-time
  extraction risk in the working marketing path.
- **Options weighed**:
  - A: Profile-as-data and connector registry (pure YAML): simple, but no home
    for the CRM/scrape primitives and no custom-logic escape hatch.
  - B: Profile-as-plugin (Python package per tenant): maximum power, but
    defeats the non-developer goal and adds tenant-code-loading security
    surface. Rejected.
  - C: Hybrid (chosen): operators compose in YAML, developers extend
    primitives in code. Subsumes A.
- **Negative consequences**:
  - Operators must learn a profile schema. Developers must learn the registry.
  - Extraction touches working marketing code → mitigated by seed-equivalence
    tests asserting byte-identical seeds before deleting the hardcoded
    constants.
  - The pluggable CRM and auth-pluggable scrape raise up-front abstraction cost →
    mitigated by minimal interfaces and a SQLite reference and REST stub.
- **Reversibility**: HIGH (RS ~0.80). All on a feature branch, git-revertible,
  no irreversible external side effect. War Room bypassed under Type-2,
  single-superior-approach, and explicit autonomy directive.
