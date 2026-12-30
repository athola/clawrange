---
maturity: growing
type: lessons
updated: 2026-12-15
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
| LL-004 | open | A filter that passed every test emptied the channel on real data | 2026-12-15 |
| LL-005 | open | A shutdown guard checked ownership but not what it replaced | 2026-12-15 |
| LL-006 | open | Two patching tools on one name left the fake in place | 2026-12-28 |
| LL-007 | open | A limit on elapsed time trusted a clock that can step back | 2026-12-28 |
| LL-008 | open | A privacy filter was tested on a guessed format | 2026-12-29 |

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

## LL-004: A filter that passed every test emptied the channel on real data

- Status: open
- Date: 2026-12-15
- Phase: review
- Category: testing
- Owner: -
- Links: PR #62; commit 65b0976; TR-029
<!-- key: 3674a93824d1 -->

### What happened

Review of #62 found that research's Reddit web-search path ignored the
request's `since`. The first fix dropped threads older than `since`,
each thread's age estimated from its post id. The full suite and every
break-and-restore check passed. A live probe before pushing showed that
with the default `since=30d` the channel returned 0 of 10 threads, aged
262 to 561 days. Across three topics, 2 of 29 threads were under 30
days. The fix was changed to label each thread with its age and rank
young ones higher, and `since` was left to drop nothing on this path.

### What went well / where we got lucky

The live probe ran before the push, for about $0.02, so the regression
never reached the branch. The rejected option was already written up in
the review, so the change of plan was small.

### What did not work

The test fixtures built thread ids just below "now" (0 and 3 days old),
so a 30-day window always kept something. Real search results are
ranked by relevance, not time, and are mostly old. No test used a
realistic age mix, and the default request was never checked against it.

### Root cause

The tests encoded the reviewer's scenario (a one-day question getting
old answers), not the distribution of data the feature actually sees.
A filter is only as safe as its default applied to real inputs, and the
default (`30d`) is what almost every caller sends.

### Recommendation / action item

- Action: before keeping a filter on external results, run the default
  request against real data (or a fixture sampled from it) and assert
  the channel still returns something; add one test whose fixture
  matches the observed mix. Owner: -. Due: -. Status: open.

## LL-005: A shutdown guard checked ownership but not what it replaced

- Status: open
- Date: 2026-12-15
- Phase: review
- Category: technology
- Owner: -
- Links: PR #63; commit 233be54; TR-030
<!-- key: 4e3543c67270 -->

### What happened

The review of #63 found that the app lifespan cleared the alert sink on
shutdown unconditionally, so a second app stopping in the same process
stopped the first app recording. The first fix cleared the sink only
when it was still this app's own. A new test with one app nested inside
another still failed: the inner app had replaced the outer app's sink
when it started, so clearing it, even only "its own", still left the
outer app recording nothing. The fix that held keeps the sink that was
set before and hands it back on shutdown, if the current one is still
this app's.

### What went well / where we got lucky

The test reproduced the reviewer's exact scenario (outer app serving,
inner app started and stopped) instead of the narrower "did we clear our
own sink" case, so the incomplete fix failed before it was pushed.

### What did not work

The first fix answered "is this mine to remove?" but not "what was here
before I set it?". A module-level global that several owners set is a
stack, not a slot: guarding the removal alone cannot bring back what the
set overwrote.

### Root cause

The fix was written from the symptom in the review (an unconditional
clear) rather than from the lifetime of the global. Setting a shared
global at startup replaces the previous value, so a correct teardown has
to restore that value, not just avoid clobbering someone else's.

### Recommendation / action item

- Action: when a startup hook sets a process-wide global (sink, handler,
  registry entry), save the previous value and restore it on teardown
  if the current value is still yours; test it with two nested owners,
  not one. Owner: -. Due: -. Status: open.

## LL-006: Two patching tools on one name left the fake in place

- Status: open
- Date: 2026-12-28
- Phase: review
- Category: testing
- Owner: -
- Links: PR #69; commit 5a9e273

### What happened

While fixing the second review of #69, a new autouse fixture replaced the
OpenRouter balance check with `unittest.mock.patch`. One test in the same
file replaced the same name with `monkeypatch`. After that test ran,
the fake $50 balance stayed in place and six balance tests in another
file failed.

### What went well / where we got lucky

The merged suite was run after every merge, so the leak showed up at once
and only one branch could have caused it.

### What did not work

The branch passed on its own: its author ran the files it had changed,
and the tests that broke were in a file it had not touched.

### Root cause

Each tool saves the value it finds and puts it back later. When both hold
the same name and are undone in the order they were set, the second one
puts the first one's fake back for good.

### Recommendation / action item

- Action: replace one name with one tool within a test and its fixtures,
  and run the whole suite, not only the changed files, before handing a
  branch over. Owner: -. Due: -. Status: open.

## LL-007: A limit on elapsed time trusted a clock that can step back

- Status: open
- Date: 2026-12-28
- Phase: review
- Category: technology
- Owner: -
- Links: PR #69; commits 2810822, 7424003; TR-032

### What happened

A test of the confirmation-code limit failed once under load with "wait
7201 seconds". It looked like a flaky test. It was a real fault: the wall
clock under WSL can step back, so the stored time of the last code lay in
the future and no new code could be asked for until the clock passed it.

### What went well / where we got lucky

The odd number in the message pointed at the clock. A rerun would have
passed and hidden it.

### What did not work

Four digest tests had failed the same way before and were read as a test
problem only.

### Root cause

The limit subtracted a stored wall-clock time from now and never
considered a negative answer.

### Recommendation / action item

- Action: where a limit compares with a stored time, treat a time in the
  future as now (`min(stored, now)`), and test one step back. Read a
  failure that happens once under load as a fault until shown otherwise.
  Owner: -. Due: -. Status: open.

## LL-008: A privacy filter was tested on a guessed format

- Status: open
- Date: 2026-12-29
- Phase: review
- Category: testing
- Owner: -
- Links: PR #69; TR-022

### What happened

The fix that keeps quoted ledger replies from a model was reported as done
with passing tests. Its tests used invented metadata blocks. OpenClaw's own
output for a Telegram reply puts the quote outside those blocks, so the
amounts still reached the model, and commands sent as a reply were missed.

### What went well / where we got lucky

The report said it had not been seen with a real reply, which prompted a
check against OpenClaw's own formatting functions.

### What did not work

The code comment said the real label was not known, and the fix shipped
anyway.

### Root cause

A format owned by another program was guessed when its code was in the
container and could be run.

### Recommendation / action item

- Action: build fixtures for another program's format by running that
  program, name its version in the file, and regenerate them on every
  upgrade. Owner: -. Due: -. Status: open.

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
