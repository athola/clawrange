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
| `brain_save_page` | `POST /brain/pages` (versions kept) | write |
| `brain_add_timeline` | `POST /brain/pages/{slug}/timeline` | write |
| `task_list`, `task_get` | `GET /task[/{id}]` | read |
| `task_create` | `POST /task` (source `user`) | write |
| `research_run` | `POST /research` | write, reaches the web |
| `research_sessions` | `GET /research/sessions[/{id}]` | read |
| `stack_status` | `/healthz`, `/tier`, `/sched` | read |
| `homelab_status` | `GET /homelab/status` | read |
| `crm_query` | `POST /crm/query` | read |

`task_list` returns the 20 newest pending tasks unless asked for another status
or limit (up to 100), and shortens long results. `task_get` has the full text.

Not exposed on purpose: deletes, homelab actions (they keep the Telegram-only
confirmation code, TR-018), persona approval, schedule edits and manual runs.

## Auth

The connector runs FastMCP's GitHub OAuth proxy, so access follows your
GitHub account instead of one long-lived token. Claude also supports
[static request headers](https://claude.com/docs/connectors/building/authentication)
on custom connectors, and Anthropic has
[MCP tunnels](https://platform.claude.com/docs/en/agents-and-tools/mcp-tunnels/overview)
in research preview; TR-026 in `docs/tradeoffs.md` says why neither is
used. Signing in works like this:

1. Claude registers itself (Client ID Metadata Document, or Dynamic Client
   Registration as a fallback) and gets sent to GitHub.
2. You sign in with GitHub and approve the `read:user` scope.
3. Every MCP request is then checked against
   `CONNECTOR_ALLOWED_GITHUB_LOGINS`. Anyone else who signs in gets no tools.
   An empty list refuses to start.

The workflows token never leaves the Docker network.

Registration needs no sign-in, so the connector bounds it: requests over
8 KB get 413, more than 20 registrations an hour get 429, and a
registration that never gets a token expires after 30 days. Slugs and ids
are escaped one path segment at a time, and `.` or `..` segments are
refused, so a tool can only reach the workflows route it names.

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
4. `make start`, then `make connector-start`.
5. Publish it:
   - Funnel: `tailscale funnel --bg 8765` (the first run may ask you to
     allow Funnel in the tailnet policy).
   - Caddy: `mcp.YOUR_DOMAIN { reverse_proxy <node tailscale ip>:8765 }`,
     and add the Tailscale IP binding to the connector's ports.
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
- `make connector-test` runs the offline tests.
