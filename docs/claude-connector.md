# Claude connector

The connector is a small remote MCP server (`connector/server.py`) that lets
Claude use ClawRange: claude.ai, Claude Duet, the desktop and mobile apps and
Claude Code all see the same tools once it is added as a custom connector.

```
Claude (Anthropic cloud) ──HTTPS──► Funnel or Caddy ──► connector:8765/mcp
                                                          │ PROXY_AUTH_TOKEN
                                                          ▼
                                                   workflows:5678
```

## Tools

| Tool | Calls | Kind |
|------|-------|------|
| `brain_search` | `GET /brain/search` | read |
| `brain_get_page`, `brain_list_pages` | `GET /brain/pages[/{slug}]` | read |
| `brain_save_page` | `POST /brain/pages` (replaces the page, so the full body is required; versions kept) | write |
| `brain_add_timeline` | `POST /brain/pages/{slug}/timeline` | write |
| `task_list`, `task_get` | `GET /task[/{id}]` | read |
| `task_create` | `POST /task` (source `user`) | write |
| `research_run` | `POST /research` | write, reaches the web |
| `research_sessions` | `GET /research/sessions[/{id}]` | read |
| `stack_status` | `/healthz`, `/tier`, `/sched`, and alerts from `/alerts` (the last day's count, the last week's undelivered, the newest 5 flattened and cut to 200 characters) | read |
| `alerts_recent` | `GET /alerts` (what went to Telegram; texts shortened unless `full`, at most 20 alerts with `full`) | read |
| `deals_search` | `GET /deals/search`: eBay and Slickdeals listings for any product, with total price, condition, seller feedback, link, tier and red flags | read, reaches the web |
| `homelab_status` | `GET /homelab/status` (profile has `homelab`) | read |
| `crm_query` | `POST /crm/query` (profile has `crm`) | read |
| `security_status` | `GET /homelab/security` (homelab): overall verdict, findings, new devices since the baseline, management ports against the baseline, RouterOS version, MikroTik KEV entries to check, pending HA updates, Kuma monitors down | read |
| `hardening_plan` | `GET /homelab/security/plan` (homelab): RouterOS commands with a rollback each, for the owner to run | read |
| `monitoring_settings` | `GET /homelab/settings` (homelab) | read |
| `monitoring_change_propose` | `POST /homelab/settings/propose` (homelab; dry run unless `dry_run=false`, which sends a code to Telegram) | write, destructive, asks first |
| `monitoring_change_confirm` | `POST /homelab/settings/confirm` with the code from Telegram (homelab) | silences monitoring, asks first |

### Deal search

`deals_search` runs the daily homelab rundown's own eBay and Slickdeals
fetch, title matching, red flags and tiers on a product you name
(`workflows/deal_search.py`). It buys nothing and records nothing, so the
rundown's price history and its list of reported deals stay as they were.
The eBay keys stay in workflows (`EBAY_CLIENT_ID`, `EBAY_CLIENT_SECRET`);
the connector never sees them. Without them the reply says that eBay is not
configured and still lists what Slickdeals has.

- Every word of the query must be in a listing's title, and a listing "for"
  the product (a cover for a tent) is left out.
- With `great_price`, each listing is judged against it. Without one, 20%
  under the median these listings ask stands in, once 8 of them have a price
  and no red flag. eBay gives asking prices only, not what things sold for.
- One search reads up to 50 eBay listings, Buy It Now only. A listing with a
  choice of sizes or colours is left out: eBay gives only its cheapest price.
- ServeTheHome and the Reddit sale forums stay with the rundown, since they
  only carry homelab hardware.

The daily rundown is not repeated as data here: read it with
`alerts_recent`, `source=homelab_deals` and `full=true`.

### Control tools (TR-031)

These send one Telegram chat command to `POST /commands/run`, the path a
Telegram message takes, so they behave as the command does there
(`connector/controls.py`). Text that is not a command never reaches an
LLM; a command that uses one itself (`/scan web`, `/persona reflect`, a
schedule run) still does, as it would from Telegram. `/ledger` is the
exception: it is refused, because its replies carry amounts and client
aliases that never reach a model (TR-022). Use Telegram for the ledger.

| Tool | Command | Kind |
|------|---------|------|
| `command_help` | `help` | read |
| `clawrange_command` | any one-line command, typed as in Telegram (persona, `/sched add`/`rm`, `/scan`, `/projects`, `/marketing`) | can remove things, asks first |
| `task_recent` | `/task tail` | read |
| `task_set_priority` | `/task priority <id> <1-5>` | write |
| `task_cancel` | `/task cancel <id>` | cancels, asks first |
| `schedule_run` | `/sched run <id or name>` | write, reaches Telegram |
| `schedule_pause` | `/sched pause <id or name>` | silences a schedule, asks first |
| `schedule_resume` | `/sched resume <id or name>` | write |
| `home` | `/home [search]` (profile has `homelab`) | read |
| `network_status` | `/net` (homelab) | read |
| `home_action_request` | `/home do <service> <entity>`: the code goes to Telegram (homelab) | write |
| `home_action_confirm` | `/home confirm <code>` with the code from Telegram (homelab) | changes a device, asks first |
| `todo_show`, `todo_add` | `/todo`, `/shop` (homelab) | read, write |
| `homelab_mutes` | `GET /homelab/mutes` (homelab) | read |
| `homelab_snooze` | `POST /homelab/snooze` (homelab) | silences alerts, asks first |
| `homelab_quiet` | `POST /homelab/quiet` (homelab) | silences alerts, asks first |

A Home Assistant action takes two steps, as in Telegram: Claude asks for
it, ClawRange sends the code to Telegram, you read the code to Claude and
it confirms. The code never reaches Claude any other way. A code you did
not ask for means: do not read it out.

Snooze keeps the watch's alerts for one HA entity or Kuma monitor quiet
for up to 7 days (20 at once). If it is still down when the snooze ends,
it alerts then; if it recovered, nothing is sent. A target must exist: an
entity Home Assistant lists or a Kuma monitor by name or id (`ha:` and
`kuma:` prefixes pick one). Quiet mode (up to 4 hours from when it
started, for a reboot; ended early, a new stretch starts after the next
watch pass) treats every entity and monitor that way, and also
holds the watch's other alerts: an unreachable source or a new device
still true when it ends alerts then. Outbox lines queued before it still
go out. Neither changes Home Assistant or Uptime Kuma: Kuma's own
maintenance mode needs its admin login over Socket.IO, which ClawRange
does not hold.

To pick up new or changed tools:

1. Update workflows first (rebuild it if it runs the prod image), or
   `/commands/run` answers 404.
2. Run `make connector-start`.
3. Remove and re-add the connector in Claude. A plain reconnect kept the
   old tool list (TR-030), and Anthropic does not document when a client
   refreshes it.
4. Check that the new tool is listed, or `command_help` after an upgrade.

`homelab_status` and `crm_query` are offered only when the active profile
turns them on. At startup the connector asks workflows for `/healthz/homelab`
and `/healthz/crm` and leaves out a tool whose route is missing. It waits up
to 30 seconds for workflows to answer, then keeps a tool it could not check.
`make connector-logs` shows the result (`profile tools on: ...`). After you
change profiles, run `make connector-start` again: it recreates the container,
so the tools are probed afresh.

`task_list` returns the 20 newest pending tasks unless asked for another status
or limit (up to 100), and shortens long results. `task_get` has the full text.

Not exposed on purpose: delete routes as tools of their own and persona
approval. Home Assistant actions run only with the Telegram code (TR-018).

### Security tools (TR-032)

`connector/security_tools.py`, offered with the homelab tools. They change
only ClawRange's own monitoring settings, never a device: the hardening
plan is text, and ClawRange never logs in to the router (TR-020). For the
security alerts already sent, use `alerts_recent` with
`source=homelab_watch`, and `source=homelab` for the notice sent when
wrong codes cancel a monitoring change or a `/home` action.

Messages Telegram did not take at first arrive later in one summary,
logged with `source=catch-up`. Each of them then counts as delivered, with
`caught_up_at` set (TR-033). Homelab alerts that fell out of a full retry
queue are logged with `source=homelab_overflow`, and the watchdog's report
that it is broken itself with `source=watchdog-error`.

A settings change takes two steps. The proposal is a dry run unless
`dry_run=false`; then workflows sends a 6-digit code to Telegram, valid
for 5 minutes and once. You read the code to Claude and it confirms. A
wrong code counts against each pending change, and a change that takes
3 wrong codes is cancelled, and Telegram tells you so; a wrong code
while nothing is pending counts for nothing. At most 5 changes wait at once (the oldest goes), and a code
is sent at most every 30 seconds and 5 times an hour (429 otherwise).
Codes live in memory, so a restart forgets them. Overrides only add to
the profile and its `local_file`, thresholds only move stricter
(`flood_threshold` either way, since it only groups alerts), and every
applied change can be rolled back.

FastMCP logs tool arguments, a confirmation code included, at DEBUG: keep
`FASTMCP_LOG_LEVEL` above DEBUG on the connector.

## Auth

The connector runs FastMCP's GitHub OAuth proxy, so access follows your
GitHub account instead of one long-lived token. Claude also supports
[static request headers](https://claude.com/docs/connectors/building/authentication)
on custom connectors, and Anthropic has
[MCP tunnels](https://platform.claude.com/docs/en/agents-and-tools/mcp-tunnels/overview)
in research preview; TR-026 in `docs/tradeoffs.md` says why neither is
used. Signing in works like this:

1. Claude identifies itself, by a metadata document on one of its own hosts
   or by registering, and you get a consent page, then GitHub.
2. You sign in with GitHub and approve the `read:user` scope.
3. Only logins in `CONNECTOR_ALLOWED_GITHUB_LOGINS` get a token. The list is
   checked again on every request, so removing a login and restarting ends
   its sessions. An empty list refuses to start.

A GitHub login can be renamed and then taken by someone else; the numeric
account id cannot. `CONNECTOR_ALLOWED_GITHUB_IDS` is an optional second
check: when set, both the login and the id must be listed. Look yours up
with `curl -s https://api.github.com/users/<login>` (`id`). Unset, only the
login is checked. A wrong id locks you out until you correct `.env` and run
`make connector-start`.

The workflows token never leaves the Docker network.

Anyone can reach the sign-in routes, so the connector bounds what they cost:

- Registration stores nothing. Every caller gets one of two fixed clients,
  `claude-hosted` or `claude-loopback` (Claude Code), each tied to its own
  redirect addresses. Anything else is refused.
- Starting a sign-in stores a record for 15 minutes, so `/authorize` and
  `/consent` share a limit of 300 requests per 5 minutes. A stranger can use
  that up and delay a new sign-in (429), but people already signed in are
  not affected.
- Requests over 8 KB get 413, and queries over 4 KB get 414.
- Client documents are fetched only from `claude.ai`, `claude.com` and
  `anthropic.com`.

Slugs and ids are escaped one path segment at a time, and `.` or `..`
segments are refused, so a tool can only reach the workflows route it names.
Every call also checks that its path survives unchanged.

## Setup

1. Pick the public URL. Free: Tailscale Funnel on the node gives
   `https://<machine>.<tailnet>.ts.net`. If you already run the droplet
   gateway, a Caddy site such as `mcp.YOUR_DOMAIN` works too.
2. Create a GitHub OAuth App (Settings > Developer settings > OAuth Apps):
   homepage `<public URL>`, callback `<public URL>/auth/callback`.
3. Fill the connector block in `.env`: `CONNECTOR_PUBLIC_URL`,
   `CONNECTOR_ALLOWED_GITHUB_LOGINS=<your GitHub login>`, `GITHUB_OAUTH_CLIENT_ID`,
   `GITHUB_OAUTH_CLIENT_SECRET`, and
   `CONNECTOR_JWT_SIGNING_KEY=$(python3 -c "import secrets; print(secrets.token_urlsafe(32))")`.
4. `make start` (dev) or `make start-prod` (production), then
   `make connector-start`. Stopping the stack removes the connector:
   `make restart` brings it back if it was running, but after `make stop` or
   `make stop-prod` run `make connector-start` again.
   The container runs as the owner of `data/connector`, where it saves
   sign-ins.
5. Publish it:
   - Funnel: `tailscale funnel --bg 8765` (the first run may ask you to
     allow Funnel in the tailnet policy).
   - Caddy: `mcp.YOUR_DOMAIN { reverse_proxy <node tailscale ip>:8765 }`,
     and add the Tailscale IP binding to the connector's ports. The policy
     in the deployment guide lets the gateway reach only ports 3000, 5678
     and 2026, so allow `tag:node:8765` there too.
6. Check from outside: `curl -s <public URL>/.well-known/oauth-protected-resource/mcp`
   should show `"resource": "<public URL>/mcp"`.
7. In Claude: Customize > Connectors > Add custom connector, URL
   `<public URL>/mcp`, then Connect and sign in with GitHub. Claude Duet and
   the mobile apps pick it up from the same account.
8. Claude Code: `claude mcp add --transport http clawrange <public URL>/mcp`.

## Notes

- Anthropic's requests come from `160.79.104.0/21` and `153.61.208.0/20`
  ([current list](https://platform.claude.com/docs/en/api/ip-addresses),
  checked 2026-12-12). Behind Caddy you can limit `/mcp` to those ranges as
  an extra layer, never as the only check: all of Anthropic's customers
  share them. Claude Code connects from your own machine, and the OAuth
  pages must stay open to your browser.
- Funnel has [bandwidth limits you cannot change](https://tailscale.com/kb/1223/funnel).
  Tool calls are small, so this should not matter.
- Claude cannot be pushed to: connectors have no server-started messages
  (TR-030). `alerts_recent` is how Duet sees what went to Telegram, when
  you ask or when it checks in. `stack_status` also carries the last
  day's alerts. On 2026-12-16 Duet did not see `alerts_recent` after a
  reconnect, but its check-in called `stack_status`. To ship a new tool,
  follow the steps under [Control tools](#control-tools-tr-031).
- `make connector-test` runs the offline tests, against the same locked
  versions the image installs. Pre-push runs them too.
- Dependencies: edit the pins in `connector/requirements.in`, then run
  `make connector-lock`. It rewrites `connector/requirements.txt` with
  every indirect package pinned and hashed, and the image installs it with
  `--require-hashes --no-deps`.
