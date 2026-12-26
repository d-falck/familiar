# Splitting jobs from chat turns

Status: phases 1–2 built and deployed (26 Dec 2026). Phases 3–5 are not.

- **Built:** the `jobs` table (`src/job_store.py`), the CLI she starts and
  checks work with (`src/job_cli.py`), the worker loop and boot reclaim in
  `bot.py`, and the instruction in `prompts/assistant.md` telling her to use
  them.
- **Not built:** the scheduler still runs triage inline rather than
  enqueuing (phase 3); the Beeper sweep has no cursor, so a restart re-runs
  it from the start rather than from a batch boundary (phase 4); the hold,
  the interrupt path and the stop-word regex are still in place as the
  steering fallback (phase 5) and should only be removed once jobs are
  demonstrably being used.

One decision was reversed during implementation: §4 recommended an MCP
server, but the scheduler enqueues in Python and never goes through the
start mechanism, so the CLI only covers conversational requests. That made
it one testable file instead of changing the MCP wiring of both backends —
worth more than the marginal reliability of tool-calling over a shell
command, given she already drives git and deploys from a shell.

## 1. The problem, precisely

Iris allows exactly one running turn per conversation, keyed by
`(chat_id, thread_id)` in `running_turns`. A long job — morning triage, an
833-chat Beeper sweep — is not a separate concept: it *is* a turn. It
occupies the same slot a one-line reply would use.

Everything that went wrong this week follows from that:

| Incident | Root cause |
|---|---|
| "sup" killed 62 minutes of triage | A message had to either cancel the turn or be dropped |
| Chat dead for 15 min during a sweep | The only alternative to cancelling was waiting |
| Two keyword lists, both wrong | Something had to guess intent, because the choice was destructive |
| Sweep lost on restart | Nothing recorded that a job was running, or how far it got |
| 23:36 voice notes lost | Reply state lived only in the poll offset and in memory |

Steering works on Claude only: a running `codex exec` never reads
`codex queue`, so #10 lost messages and was removed. Even where it works:
your message still arrives at an agent that is mid-sweep and answers when
it chooses, there is still no job status, and a restart still loses the work.

## 2. Target architecture

A long-lived **supervisor** that is always available and never does the
work, plus **jobs** with durable state.

```
Telegram ──► supervisor turn (seconds, always answers)
                 │
                 ├─ answers directly, or
                 └─ dispatches a job ──► worker (own context, own lifecycle)
                                              │
                                              ├─ writes progress to sqlite
                                              └─ posts result back to the chat
```

Rules:

- **The supervisor is the only thing bound to the reply slot.** A job never
  holds it. A chat turn is therefore always short.
- **Jobs own their own context.** A sweep's transcript never pollutes a
  "what time is my flight" answer.
- **Job state lives in sqlite, not in memory.** A restart resumes from the
  table instead of losing the work.
- **A job's failure is contained.** It cannot take the conversation down.

### 2.1 Why this is not the keyword lists again

The supervisor choosing between "answer" and "dispatch" is a model picking a
tool from full context, not a regex matching phrasing. The difference that
matters is the blast radius: the old classifiers were load-bearing, so one
bad match destroyed an hour of work. Here, dispatching when it should have
answered costs a few seconds, and answering when it should have dispatched
costs nothing — both are recoverable.

## 3. Data model

One new table, alongside the existing `messages` table in the same sqlite
file (`history.sqlite`), so a job and the conversation that started it are
consistent under one transaction.

```sql
CREATE TABLE jobs (
    id           INTEGER PRIMARY KEY,
    kind         TEXT    NOT NULL,          -- 'beeper_sweep', 'triage', ...
    chat_id      INTEGER NOT NULL,          -- where to report
    thread_id    INTEGER NOT NULL DEFAULT 0,
    status       TEXT    NOT NULL,          -- see state machine below
    prompt       TEXT    NOT NULL,          -- what was asked
    cursor       TEXT,                      -- resume point, job-kind specific
    progress     TEXT,                      -- short human line: "200/833 chats"
    result       TEXT,                      -- final answer, once finished
    error        TEXT,
    attempts     INTEGER NOT NULL DEFAULT 0,
    created_at   REAL    NOT NULL DEFAULT (strftime('%s','now')),
    updated_at   REAL    NOT NULL DEFAULT (strftime('%s','now')),
    finished_at  REAL
);
CREATE INDEX idx_jobs_live ON jobs(status, chat_id, thread_id);
```

### State machine

```
queued ──► running ──► succeeded
             │  │
             │  └────► failed      (attempts exhausted)
             │
             ├───────► cancelled   (user asked)
             └───────► interrupted (process died; eligible for resume)
```

`interrupted` is the important one: on boot, any job left `running` is
reclassified `interrupted`, because nothing can be running yet. That is the
restart-recovery hook.

## 4. How a job gets started

Two options. **Recommendation: (a).**

**(a) A local MCP server, `jobs`, exposed to both backends.** Tools:
`start_job(kind, prompt)`, `job_status(id?)`, `cancel_job(id)`,
`update_progress(id, progress, cursor)`. Both backends already take MCP
servers (`mcp_servers` dict in `bot.py:1360`), so this needs no new concept
and tool-calling is far more reliable than asking her to remember a CLI.

**(b) A CLI, `iris-job`, called via Bash.** Lower effort — both backends
already allow Bash — but shell invocations are easier for her to get
subtly wrong, and errors surface as text rather than tool failures.

The scheduler (`bot.py:1241`) stops running triage inline and instead
enqueues a job, so scheduled and conversational work take the same path.

## 5. Running and reporting

- A worker loop picks up `queued` jobs, marks them `running`, and runs the
  agent with the job's prompt in a **fresh context** (not the chat history).
- The worker posts progress and the final result into `(chat_id, thread_id)`
  via the existing `send_markdown` path, and writes the result to `messages`
  so the conversation stays coherent.
- Delivery is made idempotent with the existing `has_assistant_prefix` guard,
  the same mechanism the finance digest already uses for retries.
- "How's the sweep going?" is answered by the supervisor from the `jobs`
  table — **without interrupting the sweep**. This is the single biggest
  day-to-day improvement.

### Concurrency and cost

- At most `MAX_CONCURRENT_JOBS` (default 2) running at once; the rest queue.
- At most one job of a given `kind` per conversation; a duplicate request
  returns the existing job's id instead of starting a second.
- A per-job wall-clock cap, and attempts capped at 3. The practitioner
  write-ups are emphatic here: an agent looping on a tool error is how a
  €2/day bot becomes €40/day.

## 6. Durability, honestly

A Fly deploy kills the machine, so no process survives. Durability means
**resume after a restart, not survive one** — and resume is only as good as
the cursor.

- **Jobs with a natural cursor** (sweep 833 chats in batches of 50, cursor =
  last chat id) resume properly: re-queue from `cursor`, losing at most one
  batch.
- **Jobs without one** (an open-ended research turn) can only be re-run from
  the start, or abandoned with a message saying so. Pretending otherwise
  would be the dishonest part of this design.

So full checkpointing applies per job *kind*, and a kind must define its
cursor semantics to get it. Phase 1 ships coarse resume; the sweep gets a
real cursor because it is the one that actually hurts.

## 7. What this deletes

Once chat turns can no longer collide with jobs:

- `_STOP_REQUEST` and `_is_stop_request` — the stop-word regex (#8).
- The regex allowlist of status phrases (`7fe7fdf`).
- `FOLLOWUP_WAIT_SECONDS` and the hold.
- The interrupt-on-send path and `INTERRUPTION_NOTE`.

Steering (#10/#11) **stays**, but stops being load-bearing: it becomes a
genuine feature ("also check the finance topic while you're in there")
rather than the thing standing between you and a dead chat.

## 8. Rollout

Each phase is independently shippable and useful on its own.

| Phase | Ships | Value |
|---|---|---|
| 1 | `jobs` table, `History` accessors, boot reclassification of `running` → `interrupted` | Nothing is silently lost; status is answerable |
| 2 | `jobs` MCP server + worker loop; sweeps dispatch instead of running inline | Chat stops competing with jobs |
| 3 | Scheduler enqueues instead of running inline | One path for all work |
| 4 | Cursor + batched resume for the Beeper sweep | A restart costs one batch, not an hour |
| 5 | Delete the keyword lists, hold and interrupt path | The design stops guessing intent |

Phases 1–2 are the ones that fix the lived problem. 3–5 are consolidation.

## 9. Testing

Existing suite is stdlib `unittest`, 104 tests, run from the repo root:
`uv run python -m unittest discover -s src -p 'test_*.py'`.

- `test_jobs.py`: state transitions; boot reclassification; the
  one-per-kind-per-conversation guard; attempts cap; cursor round-trip.
- Extend `test_restart_recovery.py`: a job left `running` becomes
  `interrupted` and is re-queued exactly once.
- Delivery idempotency: a job result posted twice writes one message.
- No test may hit Telegram, Codex or Composio — fakes only, as now.

## 10. Decisions needed

1. **Start mechanism** — MCP server (recommended) or CLI?
2. **Does a job post progress unprompted, or only when asked?** My
   suggestion: silent by default, matching her existing high-bar silence
   policy, except a single line when a job starts and when it ends.
3. **Should a sweep be interruptible by you at all**, or only cancellable?
   Steering a long job is possible but makes its cursor semantics murkier.
4. **Which jobs get cursors in phase 4** — the Beeper sweep certainly;
   triage is short enough that it probably never needs one.
