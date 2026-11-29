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

## Lessons

## LL-001: Stripping chat history missed the proxy's own log line

- Status: open
- Date: 2026-11-29
- Phase: execute
- Category: privacy
- Owner: -
- Links: TR-021; commit acc7798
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
- Links: TR-021; commit b1b6d5a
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
