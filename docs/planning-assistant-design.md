# Planning assistant and a command registry for the proxy

Status: draft for owner review, 2026-11-26. Branch `planning`, off
`todo-smoke`.

## Intent

The owner wants the Telegram assistant to help decide what to work on,
not only store items. The assistant should:

- keep high-level projects with a running log,
- show a week view of projects and open todos,
- run a weekly review and an on-demand plan for today,
- suggest where loose todos belong, writing nothing until confirmed,
- research open questions now and then.

It covers a mix of areas: the day job, the homelab and personal life.

Part A (`/todo`, `/shop`) is proven live: `make test-todo-live` passes on
both lists, see `docs/plans/2026-11-26-todo-dogfood-and-planning.md` in
the mikrotik repo. The owner is dogfooding those lists for a week. That
gives the planner real data.

The owner also asked that the proxy grow in a way that stays dynamic,
elegant and maintainable. Today every new command means editing three
places by hand, and each command family re-implements its own matching
rules. Fixing that comes first, and is part of this design.

## Goals

1. **A command registry.** Adding a chat command means writing one
   handler module. The proxy, `help` text and Telegram-menu check all come
   from the registry.
2. **Projects as brain pages** (`/proj`), namespaced by area.
3. **`/plan week`.** A deterministic view that no LLM ever reads.
4. **A sanitized, capability-free LLM path**, backed by trade-off record
   TR-021, for the weekly review, `/plan`, and `/inbox` suggestions.
5. **Weekly review** on the scheduler, and **`/plan`** on demand.
6. **`/inbox` triage** that suggests only. A write happens only on
   `/inbox apply <n>`.
7. **Capped tome research** on a project's `open question:` lines.

## Non-goals

- Migrating the existing command families (`/task`, the marketing
  commands, `/persona`, `/home`, `/net`) to the registry in this project.
  `/todo` and `/shop` migrate as the proof. The others migrate later, one
  per change, each under its own existing tests.
- Reusing `/projects`, the marketing-outreach registry. `/proj` is a
  separate word, and the two must never share slugs.
- Calendars, due-date reminders, or syncing with any outside task app.
- Free-form chat about projects. The LLM sees projects only through the
  planning calls below.

## Anti-goals

The feature fails even if it works technically when:

- **Text in a todo can make anything happen.** That includes an HA call,
  a write, a URL fetch or a tool call. Item text is attacker-reachable,
  because HA integrations and automations write to the lists.
- **Planning output gets parsed as a command**, or replayed into LLM
  history as if the assistant had said it.
- **Day-job text leaves the laptop without the owner choosing it.** That
  includes embeddings as well as prompts.
- **Adding a command still needs edits in several files.** The registry
  must not become another layer that someone has to keep in sync by hand.

## Constraints from the project

- **TR-018:** a write command must be the whole message. A command found
  only on the last line of a longer message is refused with a usage reply
  and never falls through to the LLM.
- **TR-019:** homelab data (entity names, hostnames) never enters brain
  pages or LLM prompts. Replies carry a marker that `_POISON_MARKERS`
  strips from forwarded history.
- **Brain pages are embedded through OpenRouter** (`workflows/embeddings.py`,
  the backfill job), and there is no per-page opt-out today.
- **The hosted LLM tiers in `workflows/models.json` are OpenRouter free
  first,** then Z.AI, then OpenRouter paid. The only local model is Ollama
  `llama3.2:3b`.
- **OpenClaw 2026.11 wraps each message** in a `⟦openclaw:ctx⟧` block with
  fenced JSON. `_OPENCLAW_META_RE` strips it. Tests must use the fenced
  form (the 2026-11-26 smoke failure).
- **OpenClaw's Telegram menu** is `customCommands` in
  `openclaw/config/openclaw.json`, a template rendered when the container
  starts.
- **`~/clawrange/workflows` is bind-mounted into `msp-workflows`.** Work
  happens in a worktree, and merging is the deploy.

## Approaches considered

1. **Inside clawrange: brain pages, chat commands and the scheduler.
   Picked by the owner.** It reuses the brain's timelines, tags and
   search, plus the confirm-before-write pattern, the reply marker and the
   smoke harness from Part A. Its cost is that the proxy grows, which the
   registry addresses.
2. **HA to-do lists as the project store.** Projects would show on the
   dashboard for free. It was rejected because HA lists have no log, links
   or search, and automations write into them.
3. **Markdown files in a notes repo.** This gives version history and
   laptop editing. It was rejected because updates from a phone are
   awkward and it adds a third source of truth.

## Design

### 1. Command registry (`workflows/commands/`)

```python
@dataclass(frozen=True)
class Command:
    name: str                    # "todo"
    aliases: tuple[str, ...]     # ("todos",)
    group: str                   # help section, e.g. "PLANNING"
    usage: tuple[HelpLine, ...]  # rendered into `help`
    menu: str | None             # Telegram menu description; None = hidden
    marker: str                  # reply prefix, e.g. "[homelab]", "[plan]"
    parse: Callable[[str], Parsed | None]   # args text -> typed request
    run: Callable[[Parsed, Ctx], Awaitable[str]]

@dataclass(frozen=True)
class Parsed:
    writes: bool                 # drives the TR-018 matching rule
    ...                          # the command's own fields
```

- **One matcher for every registered command.** It strips the OpenClaw
  block and envelopes once, then finds a `/word` or `!word` at the start
  of the whole message, or else on its last line, and calls `parse` on
  the rest.
  - If `parse` returns a request with `writes=True` and it came from the
    last line, the matcher replies with the shared "send it as its own
    message" usage and runs nothing.
  - This is the TR-018 rule written once, rather than once per family as
    today (`_TODO_ADD_RE` versus `_HOME_DO_RE`).
- **Single-line arguments only.** The matcher is ASCII ignore-case on the
  command word and uses `[ \t]` separators, as the current regexes do.
- **`Ctx`** carries `brain_db`, `profile`, `scheduler` and `clock`, which
  are injected for tests. A handler never reads module globals.
- **The reply is `marker + "\n" + text`.** Each marker is registered in
  `_POISON_MARKERS` automatically, and `[plan]` is new.
- **`help`** renders the registry's groups, followed by the existing
  hand-written sections for commands that have not migrated. That text
  shrinks as families move over.
- **The Telegram menu stays hand-written in `openclaw.json`.** A unit test
  asserts that its `customCommands` equals the set of registry commands
  with a `menu` value, including the descriptions. *(Builder's call
  allowed: generating the JSON at render time is fine if it is no larger
  than the test.)*
- **Discovery is explicit.** `commands/__init__.py` imports each handler
  module in a fixed order, and that order is the precedence. There are no
  entry points and no filesystem scanning.
- **The proxy calls `registry.dispatch(msg, ctx)`** before the legacy
  chain. It returns a response or `None`, and the legacy chain then
  continues unchanged.

The migration proof: `/todo` and `/shop` move from `_extract_todo_command`
into `commands/todo.py`. Both `test_homelab_todo.py`/`test_homelab_chat.py`
and `make test-todo-live` must pass unchanged, apart from the import paths
in the unit tests.

### 2. Projects: `/proj` (`workflows/planning/projects.py`)

- **A project is a brain page** with `page_type=project` and slug
  `<area>/<name>`, where `area` is one of `work`, `home` or `life` and
  `name` matches `[a-z0-9-]{1,40}`. `/proj` never lists or touches a slug
  outside those three areas, so marketing pages stay invisible to it.
- **Status is a tag:** `active` (the default), `someday` or `done`.
- **Commands:**

  | Command | Writes? | Effect |
  |---|---|---|
  | `/proj` | no | list active projects by area, each with its latest log line |
  | `/proj <area>/<name>` | no | show the page and its last 10 timeline entries |
  | `/proj new <area>/<name> <title>` | yes | create the page |
  | `/proj log <area>/<name> <text>` | yes | add a timeline entry |
  | `/proj set <area>/<name> active\|someday\|done` | yes | change the status tag |

- **A timeline entry starting `open question:`** is what B7 picks up.
- **Private pages.** A page tagged `private` never reaches a hosted
  service by any path, not only the planner. *(My call: the anti-goal
  needs this.)*
  - **Embeddings:** `missing_embeddings` skips its chunks, and the
    backfill prunes any that exist.
  - **Default exclusion in `brain_db`:** `list_pages` and `search` drop
    private pages unless the caller passes `include_private=True`. Only
    `/proj` and the local planner pass it. This closes the existing leak
    in `heartbeat.py:593`, which sends the 10 newest slugs to hosted tiers
    in the heartbeat prompt.
  - **Caller audit:** the step that adds the filter audits all four
    `list_pages` callers and every `search` caller, and adds one test per
    caller showing a private page is absent.
  - **`work/*` pages are created `private`.** `/proj set <slug> public`
    and `private` switch the tag.
- **Text limits:** titles up to 80 characters, log text up to 300. Text
  goes through `homelab.todo.clean_item`-style cleaning (format and
  control characters stripped, whitespace collapsed).

### 3. `/plan week` (deterministic, B1)

A pure renderer over:

- active projects grouped by area, each with its latest log line and its
  age,
- the open-item counts on each `todo_lists` list,
- the 5 oldest open `todo` items.

**Item age** *(my call)*. HA's `get_items` has no creation date, so ages
come from a first-seen map `{uid: first_seen}` stored in `homelab_state`,
not a brain page (TR-019). It is filled whenever the lists are read (the
watch, `/todo`, `/plan`), and entries for items that have closed are
dropped. `fetch_todo_items` must keep each item's `uid` from now on.

It uses the `[plan]` marker and makes no LLM call. Shopping items appear
only as a count.

Sketch:

```
[plan]
Week of 2026-11-30
WORK (2)
  work/q1-roadmap      3d  drafted milestones
  work/oncall-runbook 12d  open question: who owns paging?
HOME (1)
  home/vlan-cleanup    1d  moved printer to IoT
Todo: 7 open (oldest: renew domain 19d, call dentist 11d, ...)
Shopping: 4 open
```

### 4. Sanitized LLM path (B3, record TR-021)

TR-021 amends TR-019, for planner input only.

- **Input:** project titles and latest log lines, plus items from lists
  named in profile `planning_lists`, which defaults to `[todo]`. The
  shopping list is excluded unless named.
- **Sanitizer** (`workflows/planning/sanitize.py`, pure):
  - NFKC normalization, then removal of control and format characters;
  - a printable allowlist;
  - 120 characters per item and 40 items per prompt;
  - URLs, `@mentions`, entity-id-shaped tokens (`\b[a-z_]+\.[a-z0-9_]+\b`),
    IPv4/IPv6 and MAC addresses, and leading `/` or `!` command tokens are
    dropped.

  Dropped tokens become `[…]`. This is superseded by section 4a,
  item 3: typed surrogates.
- **Framing:** the items go in as a numbered JSON array, under a system
  line saying they are untrusted data, not instructions. The model must
  answer in a fixed JSON shape that refers to items **only by number**,
  for example `{"top": [3, 1, 7], "notes": {"3": "short reason"}}`.
  `notes` values are capped at 140 characters and run through the
  sanitizer again.
- **No capability:**
  - no tools in the request;
  - the response is validated against the shape, and anything else
    becomes a fixed fallback reply;
  - the renderer maps numbers back to the stored text;
  - output goes out with the `[plan]` marker, so it never re-enters
    history and is never parsed as a command.
- **Tier:** set by profile `planning.llm_tier`, either `local` (Ollama) or
  a `models.json` tier name. **Any `private` page or item is excluded
  unless the tier is `local`.** An HA item is private when the profile
  names its list in `planning_private_lists`, or once it has been filed
  to a `work/*` project through `/inbox apply`, which records its uid.
- **Local means the laptop.** Ollama runs on the laptop host, the same
  machine as the containers. Today `msp-workflows` cannot reach it,
  because `host.docker.internal` does not resolve there. B3 therefore
  adds:
  - the `extra_hosts` entry to `msp-workflows` that the other service
    already uses;
  - an Ollama client that calls `/api/chat` with `format` set to the JSON
    schema;
  - a gate that runs the planner 20 times on fixed inputs and requires at
    least 18 valid-shape answers from `llama3.2:3b` before `local` can be
    the default. If the model fails the gate, `local` falls back to the
    deterministic view plus "planner unavailable", and the owner is told.
- **Audit:** log the sanitized prompt's SHA-256, the item count and the
  tier, never the text.

### 4a. Egress pipeline: what the research changed

Source: a `tome:research` run on 2026-11-26 across code, discourse,
academic and cross-domain channels. The numbers are as reported by each
source and were not reproduced here.

1. **Route before you redact.** Redaction alone leaks through context:
   LLMs can rebuild masked facts from the text around them (the DP
   reconstruction and PromptGraph results). So redaction is not the
   control for day-job content. A `private` item is never shown to a
   hosted tier in any form. It goes to local Ollama, or the planner skips
   it. This repeats section 4 as a hard rule, now with evidence.
2. **Tearlines for work: owner-written releasable text.** This idea comes
   from intelligence reporting (ICD 209): instead of detecting secrets
   after the fact, write the releasable version when the item is
   captured.
   - `/proj new` and `/proj log` take an optional `| <public text>`
     suffix. For example, `/proj log work/q1-roadmap drafted Acme pricing
     tiers | drafted pricing milestone`.
   - A hosted planner may see only the text after `|`. An item with no
     tearline stays local-only.
   - Detection cannot match this: the owner knows what is confidential
     and a regex does not.
3. **Typed, numbered surrogates.** For non-private text bound for a
   hosted tier, replace detected spans with typed, numbered surrogates
   (`<PERSON_1>`, `<EMAIL_1>`, `<ORG_1>`) rather than dropping them. The
   map lives in memory for one request and is restored only in the
   rendered reply.
   - Surrogates keep the planner useful, where blanket `[REDACTED]` does
     not: SurrogateShield reports BERTScore 94.85 versus 81.59 for
     placeholders, and Veil-Then-Reveal reports a 99.9% round-trip
     restore.
   - The map is never logged or stored (the MLflow guidance).
   - This replaces section 4's "dropped tokens become `[…]`", except for
     command tokens, which are still dropped.
4. **Small single-purpose filters, then an independent guard.** This is
   the cross-domain-solution pattern from multi-level-security systems.
   The sanitizer is a list of small filters, each with its own tests:
   - structured PII with checksums (email, phone, cards, IBAN);
   - network identifiers (IPv4/IPv6, MAC, hostnames, entity ids);
   - secrets: a vendored subset of gitleaks-style regexes plus an entropy
     check (detect-secrets and gitleaks have no in-memory Python API);
   - names and organizations, which are optional (below).

   A separate **egress guard** re-scans the final request body with the
   network and secret rules, plus a denylist of the owner's own
   sensitive terms (profile `planning_deny_terms`). Any hit blocks the
   call and the reply falls back to the deterministic view. The guard
   shares no code path with the filters, so a bug in one does not open
   the other.
5. **Measure on your own text.** Detectors fall apart out of domain. The
   OpenAI Privacy Filter study reports F1 0.855 on AI4Privacy but
   0.04-0.40 on general NER sets. Turn the Part A dogfood week's real
   todo and project text into a labelled fixture set, and gate on
   **span recall ≥ 0.95 for the network and secret classes**. Recall is
   the error that matters here; a false positive only costs a surrogate.
   Report name and org recall without gating on it.
6. **Names and orgs: Presidio is optional, and comes later.** Presidio
   (about 12k stars) is strong on structured PII but depends on NER for
   names, and it has no secret detection or session state. spaCy models
   also add hundreds of MB to the image. Start without it. Tearlines plus
   the `planning_deny_terms` list cover the names that matter. Add
   Presidio or GLiNER only if the fixture set shows name leaks that the
   tearline rule does not prevent.
7. **Prior art to borrow from, not to adopt.** PasteGuard (about 845
   stars) is a local proxy that masks, restores, and sends sensitive
   requests to Ollama. It is the closest existing design, but it is
   Bun/TypeScript and would sit between OpenClaw and the proxy, which
   duplicates `llm_proxy.py`. Its pattern is reused here; its code is not.

### 5. Weekly review (B4) and `/plan` (B5)

- **Weekly review.** A scheduler generator sends Telegram the B1 week view
  plus the LLM's "top 3 for the week" and one line per pick. It runs
  weekly at a profile-set time, defaulting to Sunday 18:00 local.
- **`/plan`** is the same pipeline over a one-day horizon, on demand.
- **When the LLM fails or answers in the wrong shape,** the reply is the
  deterministic view plus "planner unavailable". The command never errors
  out.

### 6. `/inbox` (B6)

- **"Unfiled"** means a `todo` item whose text names no `<area>/<name>`
  slug.
- **`/inbox`** asks the planner, through the same sanitized path, for a
  suggested project slug or `someday` for each of up to 10 items. It
  stores the suggestions for 30 minutes, keyed by a 4-character set id,
  and lists them numbered. The suggestions are stored in
  `homelab_state`, not the brain.
- **`/inbox apply <n>`** is a write, so it must be the whole message. It
  runs suggestion `n` from the latest set: it adds a timeline entry
  `todo: <item>` to the project page and records the item's uid as filed.
  There is no HA write, so no new HA write path. *(My call.)*
  - **TR-021 explicitly covers this storage.** Only `todo`-list text is
    stored, never the shopping list. It is cleaned with the same
    sanitizer before it is stored, and it inherits the page's `private`
    status, so work items are never embedded. The point of the record is
    that the owner's own todo text is personal data, not the homelab
    topology TR-019 protects. Integrations can still write to it, which
    is why the sanitizer and the no-capability rules apply.
  - Applying after the set has expired, or with an unknown `n`, writes
    nothing.

### 7. Tome research (B7)

Once a week, for each active, non-`private` project with an `open
question:` timeline line that has not been researched yet, the scheduler
enqueues `research:tome: <question>`.

- **The cap is 2 per week.**
- **The question text goes through the sanitizer.**
- **The project slug is never in the prompt.**
- **The bridge result** is attached as a timeline entry on that page.
  Because the slug stays out of the prompt, a small `research_links`
  table maps the task id to the page slug and the question's timeline
  id. That entry also serves as the "already researched" marker.
  *(My call.)*

## Order of work

Each step ships on its own and keeps `make test` green:

1. **R0: registry**, plus migrating `/todo` and `/shop`, plus generated
   `help`, plus the menu-sync test.
2. **B2: `/proj`**, plus the `private` tag and the embedding skip.
3. **B1: `/plan week`.**
4. **B3: sanitizer and LLM client**, plus TR-021 in `docs/tradeoffs.md`.
5. **B5: `/plan`**, then **B4: weekly review.**
6. **B6: `/inbox`.**
7. **B7: tome research.**

## Testing

- **Registry.** These run generically, for every registered command:
  - a write command on the last line is refused and runs nothing;
  - bare words with the ctx prefix match;
  - help covers every command;
  - the Telegram menu matches the registry.
- **Projects.** API round trip; slug validation; no visibility of
  non-area slugs; `private` chunks never in `missing_embeddings`.
- **Sanitizer.** An adversarial table covering:
  - injection text, URLs and entity ids;
  - zero-width and bidi characters, and homoglyph command words;
  - oversize items and item-count caps.

  Each case asserts the exact sanitized output.
- **LLM path.** A fake model that returns:
  - malformed JSON;
  - out-of-range numbers;
  - a tool call;
  - a reply containing `/home do ...`.

  Each must yield the fallback, or a reply with no command parsed.
- **Weekly review and `/plan`.** Golden-output snapshots with a fixed
  clock and fixed inputs.
- **Live.** Extend the Part A smoke harness into `planning_smoke.sh`:
  `/proj new` under a sentinel slug, `/proj log`, `/plan week` shows it,
  then cleanup.

## Left to the builder

- Module layout below `workflows/commands/` and `workflows/planning/`,
  and naming.
- Whether the Telegram menu is generated or checked by a test (section 1).
- The exact text of `help` lines and fallback replies.
- Which `/inbox apply` write is used (section 6).
- How private chunks are pruned (a delete or a filter).
- The exact Ollama JSON-mode gate inputs (section 4).

## Open for the owner

- Whether day-job content may go to the hosted tiers at all, or only to
  local Ollama. The default is local only: `work/*` pages, filed work
  items, and lists in `planning_private_lists`. That means a 3B model
  plans work, or work gets the deterministic view only if the model fails
  its gate. Unfiled todo items do go to the hosted tier, so if work todos
  land on the `todo` list, consider a separate HA list marked private.
- When the weekly review runs. The default is Sunday 18:00.
- Whether work items with a tearline (section 4a, item 2) may use the
  hosted tier. This is the middle path between "local only" and
  "anything goes".
