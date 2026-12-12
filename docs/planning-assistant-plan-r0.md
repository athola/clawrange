# R0: chat command registry (implementation plan)

Design: `docs/planning-assistant-design.md`, section 1 (approved
2026-11-26). Branch `planning`. R0 only; B1-B7 are stubs at the end and
get their own plans once R0 lands, because R0 changes their details.

## Goal

Adding a chat command means writing one module under
`workflows/commands/`. The proxy dispatch, the `help` text and the
Telegram-menu check all come from the registry. `/todo` and `/shop` move
first, as the proof, with no change in behaviour.

## Behaviour that must not change (pinned by existing tests)

From `workflows/tests/test_homelab_chat.py` (todo section) and
`tests/test_todo_smoke.py`:

| Input | Today | After R0 |
|---|---|---|
| `/todo buy milk`, `!shop eggs`, `/TODO  x ` | add | same |
| `/todo`, `/todos`, `/shop`, `context\n/todo` | list | same |
| `look\n/todo buy milk` | `TODO_OWN_MESSAGE`, nothing added | same text, byte for byte (the smoke stub hard-codes it) |
| `/todo buy milk\nand bread` | None, so it falls through to the LLM | same |
| `please /todo x`, `/todolist`, `/shopping` | None | same |
| `/todos buy milk` | None (alias lists only) | same, so it is not a generic alias add |
| no homelab block | `HOME_NOT_CONFIGURED` | same |
| any reply, usage included | leads with `[homelab]` | same |

## Shape

- `workflows/commands/registry.py`: `Command`, `Parsed`, `Ctx`,
  `Registry.match(text)`, `Registry.dispatch(text, ctx) -> str | None`,
  `help_text()`, `menu()`, `markers()`.
  - `parse(word, args)` receives the word used, so an alias can behave
    differently (`/todos` lists only). A deviation from the design's
    `parse(args)`, which was left to the builder.
  - Each command declares `own_message`, the refusal for a write on the
    last line. One rule enforces it, but the text stays per command.
  - Handler exceptions are caught once in `dispatch` and logged; the
    reply says the command failed and names the exception type only.
- `workflows/commands/todo.py`: `/todo`, `/todos`, `/shop`, delegating to
  `homelab.service.add_todo` / `list_todos`.
- `workflows/commands/__init__.py`: `REGISTRY`, imports handler modules in
  a fixed order. No scanning, no entry points.
- Import direction: `commands` imports `homelab`, never `chat_commands`
  or `llm_proxy`. `chat_commands` and `llm_proxy` import `commands`.
- `llm_proxy.chat_completions` calls `REGISTRY.dispatch` just before the
  `/home` intercept, where `/todo` was evaluated before. Placing it right
  after the heartbeat was tried and broke precedence: `/task x\n/todo`
  became a todo listing instead of a task. A test pins that. The words
  are also disjoint from every legacy family on a single line.
- `_POISON_MARKERS` gains `REGISTRY.markers()`, de-duplicated.
- `help`: the registry renders its groups after the hand-written
  sections; the todo lines leave the HOMELAB block.
- The Telegram menu stays hand-written in `openclaw/config/openclaw.json`;
  a test asserts `customCommands` equals `REGISTRY.menu()`.

## Tasks

Each task ends with a commit, and the tree stays green.

1. **Characterization tests** for the table above, run against the
   current code. Most rows were already in `test_homelab_chat.py`; the
   missing ones were added there. They pass before any change.
2. **Registry core** with a fake command: whole-message and last-line
   matching, the write-on-last-line refusal, alias passing, ASCII word
   matching, exception wrapping, markers, help and menu rendering. Tests
   first.
3. **Migrate todo**: `commands/todo.py`, remove `_extract_todo_command`
   from `chat_commands`, point the existing todo tests at `REGISTRY.match`
   through a small adapter that keeps their expected tuples, and import
   `TODO_OWN_MESSAGE` from `commands.todo` (no re-export).
4. **Wire the proxy**: dispatch call, markers, help, plus precedence and
   disjoint-word tests.
5. **Menu-sync test** against `openclaw.json`.

## Recorded deviations from the design

- `Ctx` has no `clock` yet. No R0 handler needs it; B1 adds it.
- A handler exception now replies `/<name> failed (<Type>); see the
  workflows logs.` instead of `Homelab command failed (...)`. It logs to
  `clawrange.commands`, which `app.py` routes to `docker logs`.
- `help` renders the registry's groups after the hand-written sections.

## Status (2026-11-26)

Tasks 1-5 done: 044a05a, 3498873, 78070d9 and the precedence fix. The
worktree gate is green (2521 unit tests, lint, typecheck, and 8 smoke-stub
tests). The live gate has not run.

## Gates

- **Worktree (this branch):** `make lint typecheck test-unit` and
  `uv run pytest tests/test_todo_smoke.py -q` (the smoke against the stub
  HA).
- **Live:** `make test-todo-live` exercises the running proxy, which
  serves `~/clawrange` on `homelab-todo`. Running it from this worktree
  proves nothing about R0. It runs only after the owner approves merging
  `planning` into the live checkout. Until then R0 is unit-verified,
  not live-verified.

## Later steps (stubs, planned after R0)

- B2 `/proj` plus the `private` tag and the embedding skip.
- B1 `/plan week`.
- B3 sanitizer and LLM client, TR-025.
- B5 `/plan`, then B4 weekly review.
- B6 `/inbox`.
- B7 tome research.
