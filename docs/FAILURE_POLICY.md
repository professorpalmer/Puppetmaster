# Task failure edges

Worker specs may set `on_fail` to `abort`, `continue`, or `retry(n)` where
`n` is an integer from 0 through 10. The value is normalized into the task
payload as `failure_policy`.

## The status of the job

One failed worker does not fail the job when another task completed. The job is
then `complete`, its delivery verdict is `degraded`, and the command names each
failed worker. The job is `failed` when:

- no task completed,
- a task waits for the failed one,
- the failed task has `on_fail: abort`, or
- a review refused the work of the task and no try is left.

A job that the user stopped is `cancelled`. Its summary has the results of the
workers that finished, and no fallback or repair starts. A job in which each
open task was cut and none completed is `cancelled` too.

## Retries and cuts

`retry(n)` counts policy retries separately from execution `attempts`. Each
retry advances the task generation and is bounded by `n`; cancellation never
retries. `continue` records the original failure and marks the task `SKIPPED`,
which satisfies dependents while keeping the failure artifact and decision
evidence visible. The tasks behind a good retry or a `continue` then run. A
worker process that ends while it holds a task counts as a failure of that
task. Fallback and review escalation do not multiply explicit
failure retries.

Operators can cut a task generation with `puppetmaster cut JOB --task TASK` or
the `puppetmaster_cut_task` MCP tool. A running task remains pending until its
local lease stops or safe stale recovery observes the stop; active leases are
never cleared by the cut. `restore` / `puppetmaster_restore_task` resets the
consumer closure, retains outputs as superseded artifacts, and clears only the
cut edge state.
