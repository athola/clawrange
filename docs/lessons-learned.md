---
maturity: growing
type: lessons
updated: 2026-11-29
---

# Lessons Learned

Insights, failed approaches, rework, and blockers, captured blamelessly
so the team replicates what worked and avoids what did not.

## Active index

| ID | Status | Title | Date |
|----|--------|-------|------|
| LL-001 | open | Stripping chat history missed the proxy's own log line | 2026-11-29 |
| LL-002 | open | A store on a shared connection took its own lock | 2026-11-29 |
| LL-003 | open | A guard that fixed one bad input caused the next bug | 2026-12-13 |

## Lessons

## LL-001: Stripping chat history missed the proxy's own log line

- Status: open
- Date: 2026-11-29
- Phase: execute
- Category: privacy
- Owner: -
- Links: TR-022; commit acc7798
<!-- key: 535907a3afc2 -->

### What happened

The /ledger slice dropped [ledger] replies and /ledger user turns from forwarded history, and its tests passed. A scripted end-to-end run against a scratch brain then showed the proxy's '[PROXY] extracted msg' print writing the whole command, amounts and client aliases included, to stdout, which lands in the container log.

### What went well / where we got lucky

The dogfood run against the real profile caught it before merge. The fix was one redaction plus a capsys/caplog test.

### What did not work

The unit tests asserted only the upstream payload, the channel the design was about. None of them looked at side channels.

### Root cause

Privacy was specified per channel (history, brain pages, Telegram) rather than as one property: the text appears nowhere outside the store. The debug print before the intercept predates the feature and was not on that list.

### Recommendation / action item

For data that must stay local, add one test that sends it through the real request path and asserts it is absent from stdout, stderr and captured logs, not just the upstream payload. Before adding an intercept, grep for print and log calls that run ahead of it.

## LL-002: A store on a shared connection took its own lock

- Status: open
- Date: 2026-11-29
- Phase: execute
- Category: concurrency
- Owner: -
- Links: TR-022; commit b1b6d5a
<!-- key: d557f9723afe -->

### What happened

ledger/store.py ran its SQL on the BrainDB connection but serialized with a module-level threading.Lock. Every public BrainDB method holds a per-instance RLock instead, so a ledger commit or rollback could land inside another thread's open brain transaction. A review caught it, not a test.

### What went well / where we got lucky

Fixed before merge: store functions now take the BrainDB and hold BrainDB.lock, and a test shows a ledger write waits while that lock is held.

### What did not work

The single-threaded tests passed either way. The plan's concurrency risk row covered the hash chain, not the transaction boundary.

### Root cause

BrainDB.conn was exposed as a bare connection, so a caller could not tell that using it safely means taking a lock that _serialize_methods applies out of sight.

### Recommendation / action item

Anything that uses BrainDB.conn takes BrainDB.lock (both properties document this). New stores on the brain connection get a 'waits for the brain lock' test.

## LL-003: A guard that fixed one bad input caused the next bug

- Status: open
- Date: 2026-12-13
- Phase: review
- Category: testing
- Owner: -
- Links: PR #61; commits df0e2a0, 5a699a1, f1efe2f; TR-029
<!-- key: 3e235362fbd8 -->

### What happened

The hot pulse judges a Reddit thread's age from its post id against a
stored "newest id" mark. Review asked that one bogus far-ahead id not
freeze the mark, so df0e2a0 made a new high id count only when a second
thread sat within 2 days below it. The next review reproduced the cost:
on a first run whose real newest thread had no close neighbour, the mark
landed on a 700-day-old pair and both threads went out as fresh. The fix
for that (5a699a1, a mark anchored to the clock) compared candidates with
the stored id; before the push, review found that a days-old pair, which
lagging search results return all the time, pulled the estimate back and
dropped today's thread. f1efe2f compares with the estimate instead.

### What went well / where we got lucky

Each regression was caught in review before merge, and the second before
push. Writing the reviewer's scenario as a failing test first showed the
bug in one run. Mutation checks (break each guard, see a test fail)
found six guards with no test at all.

### What did not work

Each guard was tested only against the input it was written for. The
tests used a newest id that really was "now" and a stored mark that was
current, so neither an empty, old nor lagging state was ever exercised.

### Root cause

A guard that changes which value becomes the reference changes behaviour
for every input, not just the bad one. The tests were shaped around the
attack, not around the states the reference can be in.

### Recommendation / action item

- Action: before keeping a guard on stored reference state, test it with
  that state empty, old and current, and with results that lag behind
  the truth; assert the invariant (here: an advance never lowers the
  estimate), not only the attack case. Owner: -. Due: -. Status: open.

## Archive

Superseded or deprecated entries sink here; nothing is deleted (git keeps history).

<!-- ENTRY TEMPLATE: copy a block into the Lessons section above the Archive
heading, assign the next LL-NNN id, and fill it in. The journal_append helper
does this automatically; this block is the fallback for hand-editing.

## LL-NNN: <short lesson title>

- Status: open
- Date: YYYY-MM-DD
- Phase: execute | review
- Category: process | technology | requirements | testing | communication
- Owner: <who carries the follow-up>
- Links: <PR/commit/issue>, <related TR-NNN>

### What happened

<blameless, factual: the situation/activity>

### What went well / where we got lucky

<successes worth replicating>

### What did not work

<the gap or failure>

### Root cause

<5 Whys / contributing factors>

### Recommendation / action item

- Action: <specific change>. Owner: <name>. Due: <date>. Status: <...>
-->
