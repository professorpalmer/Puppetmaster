# CLI Reference

Every Puppetmaster MCP tool has a matching CLI subcommand. These are
the ones you'll use day-to-day from a shell; the full list is also
visible via `python -m puppetmaster --help`.

## Setup and inspection

```bash
python -m puppetmaster setup            # one-shot: doctor + models init + install-cursor-mcp + install-codex-mcp + install-claude-mcp + install-rules
python -m puppetmaster doctor           # 15 health checks
python -m puppetmaster adapters         # list available worker adapters (json)
python -m puppetmaster state            # print the resolved per-workspace state dir
python -m puppetmaster init             # create the local state store
python -m puppetmaster init-config --path puppetmaster.json
```

### Verify a first run

```bash
puppetmaster setup --verify-first-run codex/<model>
```

This verification-only mode skips installation and makes one live Codex call on
the exact canonical model ID in your registry. Ordinary setup and install
commands never generate with a provider; their `first_run_verified` status stays
`skipped`.

The check runs the installed CLI with temporary SQLite state and a separate
read-only fixture. It disables routing, reuse, memory, skills, and CodeGraph.
A pass requires one fresh attempt, the requested persisted model identity,
measured usage, delivered status, and a structured finding that proves the
fixture contents. Empty, degraded, blocked, stale, and mismatched results fail.
The command returns nonzero on failure and removes its temporary files.

The outer deadline is 120 seconds, with up to three seconds for process cleanup.
POSIX uses an inherited owner marker and process-group cleanup; Windows uses a
hidden console with owned descendant discovery and termination.
A pass verifies the requested route and end-to-end delivery,
not independent provider-serving identity. After setup changes, restart your
host or start a new Codex session to reload MCP configuration.

## MCP wiring (one-liner installers, v0.7.2+)

```bash
python -m puppetmaster install-cursor-mcp           # workspace .cursor/mcp.json
python -m puppetmaster install-cursor-mcp --global  # ~/.cursor/mcp.json
python -m puppetmaster install-codex-mcp            # codex mcp add ...
python -m puppetmaster install-claude-mcp           # claude mcp add --scope user ...
python -m puppetmaster install-codex-mcp --inherit-env OPENAI_API_KEY,CODEX_HOME
python -m puppetmaster install-codex-mcp --map-env CODEX_HOME=MY_CODEX_API_HOME
python -m puppetmaster install-codex-mcp --env-file ~/.config/puppetmaster/env.zsh
python -m puppetmaster install-hermes-mcp           # ~/.hermes/config.yaml
python -m puppetmaster install-pi-mcp              # ~/.pi/agent mcp.json + pi-package (pilot, not a worker)
python -m puppetmaster install-omp-mcp             # ~/.omp/agent/mcp.json (OMP/oh-my-pi TUI, not a worker)
python -m puppetmaster install-rules                # write .cursor/rules/puppetmaster.mdc + AGENTS.md
python -m puppetmaster install-rules --global       # also $CODEX_HOME/AGENTS.md and ~/.claude/CLAUDE.md
```

All of these installers resolve `sys.executable`, run a `tools/list`
handshake before writing anything, are idempotent (re-run =
`unchanged`), and preserve existing user content in the target files.
For Codex MCP credentials, prefer a private env file (`chmod 600`) over
inline secrets in MCP JSON/TOML; env-file and secret-like inherited values are
loaded through a Puppetmaster-managed Python wrapper/private env file so values
are not printed or embedded in the wrapper. If your local variable name differs
from the provider's canonical variable, map it with `--map-env TARGET=SOURCE`
instead of renaming your shell environment.

## Running swarms

```bash
# Daily-driver analysis (CLI twin of puppetmaster_start_cursor_swarm).
# Bare `swarm` is one assignment; pass --roles for parallel fan-out.
# Detaches by default, prints job_id — the MCP Not-connected fallback.
python -m puppetmaster swarm "Audit the MCP surface"
python -m puppetmaster swarm "Goal" --roles explore audit review --label "MCP peel"
python -m puppetmaster swarm "Goal" --wait          # block until complete
python -m puppetmaster swarm "Goal" --adapter agentic
python -m puppetmaster review "Goal"                # configured default reviewer
python -m puppetmaster review "Goal" --adapter codex # explicit one-off reviewer

python -m puppetmaster run "Goal" --config examples/enterprise-workflow.json
python -m puppetmaster daemon --roles explore architect implement redteam test
python -m puppetmaster cursor "Goal" --review --dry-run
python -m puppetmaster cursor "Goal" --implement           # full-edit: Cursor edits files, captures a PATCH (add --allow-dirty to skip the clean-tree guard)
python -m puppetmaster claude "Goal" --permission-mode acceptEdits
python -m puppetmaster codex "Goal"
python -m puppetmaster hermes "Goal" --mode analyze
python -m puppetmaster antigravity "Goal" --mode analyze
python -m puppetmaster antigravity "Goal" --mode implement
python -m puppetmaster agentic "Goal" --mode analyze --provider openai
python -m puppetmaster openai "Goal"
python -m puppetmaster crash-demo
```

## Single in-place edit (lightweight)

The `edit` verb is the snappy path between editing inline yourself and a full `start_implement` job: cheapest sufficient model (`--routing-policy cheap` by default), CodeGraph to locate the site, edits the working tree in place, returns the diff synchronously, and captures a reviewable PATCH artifact. Use it for one focused change; reach for `start_implement` when a change grows into a coupled multi-file feature.

```bash
python -m puppetmaster edit "fix the off-by-one in paginate() in api/list.py"
python -m puppetmaster edit "add a --verbose flag to the savings command" --adapter hermes
python -m puppetmaster edit "rename Foo to Bar in models.py" --model gpt-5-nano   # pin a model (overrides cheap routing)
python -m puppetmaster edit "tidy the imports in cli.py" --no-auto-route          # use the adapter's default model
```

Also available as the `puppetmaster_edit` MCP tool (synchronous; returns the diff).

## Plan-then-cheap prewalk (OMP-style)

`prewalk` runs a two-worker DAG on the existing orchestrator: a **quality**-routed read-only `plan` worker emits decision/plan artifacts, then a **cheap**-routed edit-capable `implement` worker (`depends_on_roles=["plan"]`) applies that plan. Each stage stamps its own ROUTING artifact so savings stay honest.

```bash
python -m puppetmaster prewalk "Add retry/backoff to the HTTP client"
python -m puppetmaster prewalk "Wire the new flag through CLI + MCP" --adapter hermes
python -m puppetmaster prewalk "Refactor paginate" --plan-model claude-opus --model gpt-5-nano
```

Also available as the async `puppetmaster_start_prewalk` MCP tool (returns `job_id`).

## Browser swarm (live-site QA)

The `browser` verb runs N parallel workers, each driving a real browser against a live site to capture real network payloads — the QA that mock-backend tests and read-only repo analysis can't reach. **Hermes is preferred** (`hermes chat -t browser`, including local-engine fallback for private/VPN hosts). **agentic** is the keys/OpenRouter fallback through the stdlib CDP engine (`puppetmaster/browser_cdp.py`). Omit `--adapter` to prefer Hermes and fall back to agentic if Hermes is locked out; pin `--adapter hermes` or `--adapter agentic` to force one. Cursor/Claude Code/Codex still have no headless browser toolset. Each task becomes its own parallel worker.

Three guardrails are baked in: React-controlled-input native-event entry, network-truth (an HTTP 200 can carry an error body; agentic workers read it via `browser_network`), and a strong-model capability floor (default `min_capability=80` — cheap models fail browser grounding and lie about it).

A browser worker edits no files (`mode=analysis`) but is an **acting agent** with external side effects (logins, form fills), so the run prints an `ACTING AGENT` banner — treat it with implement-style approval, not as a harmless read-only run.

```bash
python -m puppetmaster browser "QA the login flow on https://app.example.com"
python -m puppetmaster browser "QA route classes" "QA airports" "QA maintenance"   # 3 parallel workers
python -m puppetmaster browser "QA the dev box" --model claude-opus-4-8 --provider anthropic   # pin a strong Hermes model
python -m puppetmaster browser "QA login" --adapter agentic --provider openrouter   # keys/OpenRouter CDP path
python -m puppetmaster browser "QA login" --min-capability 90 --timeout-seconds 1800
```

Also available as the `puppetmaster_start_browser_swarm` MCP tool (async; returns `job_id`; optional `adapter` = `hermes` | `agentic`). Enable at least one browser-capable adapter (`puppetmaster platform enable hermes` or `agentic`).

## Durable autoresearch

The `research` command coordinates long-lived experiment loops against the
durable job store. Claims are fingerprinted and lease-backed, results are
typed artifacts, `think` recalls those artifacts without an LLM call, and
`verify` re-runs the harness before accepting a result.

```bash
python -m puppetmaster research init "Explore zlib ratios"
python -m puppetmaster research claim <job_id> "level-6" \
  --config '{"level":6,"seed":7,"size":4096}' --run
python -m puppetmaster research publish <job_id> --task-id <task_id> --run
python -m puppetmaster research leaderboard <job_id>
python -m puppetmaster research verify <job_id> <artifact_id>
python -m puppetmaster research think <job_id>
python -m puppetmaster research demo
```

The included `ToyCompressionHarness` is a deterministic CPU zlib microbench.
Future GPU or nanochat runners can implement the same `ExperimentHarness`
protocol without changing claim, publish, leaderboard, or verification logic.

## Routing / cost

```bash
python -m puppetmaster route "instruction" --role <role>     # dry-run, returns picked model + cost
python -m puppetmaster cost <job_id>                          # sum spend across all routing artifacts
python -m puppetmaster receipt <job_id>                       # objective run-efficiency metrics
python -m puppetmaster observe-scm <job_id> [--cwd] [--json] [--no-enqueue]
                                                              # one-shot host CI/review/conflict observe + same-job follow-ups
python -m puppetmaster models init                            # write starter registry
python -m puppetmaster models list                            # show registered models
python -m puppetmaster models sync [--apply] [--enable]       # list starter entries the registry lacks; --apply appends them with enabled=false
python -m puppetmaster models refresh [--dry-run] [--json]   # read models.dev and `codex debug models` now; add new versions and families
python -m puppetmaster models discover --probe                 # snapshot reachable catalogs without changing models.json
python -m puppetmaster doctor                                  # report stale catalogs and pending registry drift
python -m puppetmaster models discover --source agentic --write   # seed keys-only agentic catalog (filtered by visible provider keys)
python -m puppetmaster models recommend [--write] [--json]        # Pareto ∩ each hooked stream; Cursor Sol does not enable Codex models
python -m puppetmaster models import-baseline [--dry-run]     # overlay adapter-scoped role scorecards; never writes capability_score
# SWE-bench Bash Only fetch is library-only: puppetmaster.swebench_baseline → JSON → import-baseline
python -m puppetmaster models path                            # print resolved registry path
```

## Routing self-audit (recommend score changes from real history)

```bash
python -m puppetmaster audit                                 # per-model report + suggested score diff (dry-run)
python -m puppetmaster audit --window 7                       # only jobs from the last 7 days
python -m puppetmaster audit --json                           # machine-readable report + suggestions + role_scorecard_suggestions
python -m puppetmaster audit --apply                          # write suggested capability_score changes only (not role cards)
```

Read-only by default. It aggregates the routing/escalation/verification artifacts already in your store and proposes a lower `capability_score` only for an **under-delivering** model (keeps getting escalated away from / finishing with low confidence) so harder work routes to a stronger model. A strong model doing trivial work is flagged `possibly-over-used` but never auto-adjusted — proving a cheaper model would've sufficed needs a counterfactual the audit doesn't run. The registry stays your assertion; nothing is written without `--apply`.

## Savings receipt (what Puppetmaster actually saved)

```bash
python -m puppetmaster savings                                # routing $ saved + CodeGraph savings (this project)
python -m puppetmaster savings --all-projects                 # aggregate across every workspace
python -m puppetmaster savings --window 30                    # last 30 days only
python -m puppetmaster savings --json                         # machine-readable
```

Read-only, local, **numbers-only** — emits nothing over the network. Two measured cost pillars: **routing dollars saved** (each decision snapshots a frontier `baseline_cost_usd` at decision time; only `balanced`/`cheap` count, `quality`/`escalating` are shown as deliberate spend) and **CodeGraph exploration** (context tokens fed, measured; avoided directory-crawl tokens, a clearly-labeled estimate). Plus real-count lines that are never dollarized: **reliability** (tasks auto-recovered off a dead provider + tasks re-run for confidence), **$0 follow-up reads** (user-facing `show`/`artifacts`/`partial_summary`/`feed` reads served from durable state at zero model cost; recorded once per invocation at the command entry, never the store's internal reads, and the `feed --follow` long-poll is excluded so it can't inflate), and **working-set reuse skips** (analysis workers served from instruction+scope fingerprints; this is durable state, not provider KV cache). Tune the codegraph estimate with `PUPPETMASTER_EXPLORATION_BASELINE_TOKENS` / `PUPPETMASTER_EXPLORATION_PRICE_PER_MTOK`; disable the codegraph usage log with `PUPPETMASTER_CODEGRAPH_USAGE=0`, the reads log with `PUPPETMASTER_READS_USAGE=0`, and working-set skip metering with `PUPPETMASTER_WORKING_SET_USAGE=0`.

For the **dollar headline** leadership tends to want, the report adds a `counterfactual` block: it prices the exact token volume you actually routed against a single reference model at metered API rates and subtracts what the work actually cost (`avoided_usd = naive_cost_usd - actual_cost_usd`). On a plan-billed setup the actual cost is ~$0, so the avoided figure ≈ the naive cost — a real, monotonically-growing number that answers *"what would this have cost if every task had run on `<reference>` at API rates?"* It is explicitly a **counterfactual, not cash off your bill**, and only as honest as the reference: pick a model leadership agrees you'd otherwise have used. The reference defaults to the current standard frontier model (`DEFAULT_COUNTERFACTUAL_MODEL` in `puppetmaster/savings.py`, now `claude-opus-5-5`) when your registry has it with a price, under any adapter. An API-billed entry wins, because it carries the live rate. Without it, the reference is the highest-capability *priced* enabled model. Override with `PUPPETMASTER_COUNTERFACTUAL_MODEL=<model-id>`. A frozen job receipt keeps its own cost, but its comparison is priced again against the current reference, so totals across old and new jobs use one model. If the chosen reference has no per-token price the figure is $0 (and the report says so rather than implying savings).

For org dashboards that want success metrics **without dollars**, the report also derives a `metrics` block of rates over explicit denominators (each rate is `null`, never a misleading `0`, when its denominator is empty; the `sample` sub-object exposes every denominator so small samples are visible): `capability_match_rate` (cost-optimizing tasks that ran a model *other than the strongest available* — discipline; judged by model identity so it stays meaningful for plan-billed shops where every model is $0), `escalation_rate` (tasks bumped a tier — calibration), `fallback_rate` (tasks failed over off a dead provider — reliability), `reuse_reads_per_job` ($0 result reads per job — leverage), and `context_tokens_per_job` (focused-context tokens fed per job — efficiency). Trend these over a `--window` rather than reading cumulative totals.

## Platform lock (restrict which platforms get used)

```bash
python -m puppetmaster platform status                        # show each platform on/off
python -m puppetmaster platform only cursor                   # lock to Cursor only (single-platform mode)
python -m puppetmaster platform enable claude-code codex      # turn platforms back on
python -m puppetmaster platform disable openai                # turn a platform off
python -m puppetmaster platform reset                         # clear the lock (all platforms on)
python -m puppetmaster platform reviewer                     # show generic review default
python -m puppetmaster platform reviewer cursor              # set generic review default
python -m puppetmaster platform reviewer --clear              # unset; generic review fails closed
# ephemeral / CI override (wins over saved config):
PUPPETMASTER_ONLY_ADAPTERS=cursor python -m puppetmaster route "audit" --role audit
```

A disabled platform is never routed to, auto-discovered, or used for fallback. Default is everything-on. Lock state persists in `~/.puppetmaster/platform.json`.

Generic MCP review selection is separate from model auto-routing: explicit
`adapter`/`platform` wins, then the persisted `default_reviewer`, otherwise
dispatch fails closed with the enabled valid reviewer platforms and the command
to configure one. A configured reviewer that is disabled or unavailable is an
error; it is never silently replaced. Platform-specific commands such as
`cursor --review` and `puppetmaster_cursor_review` remain Cursor-only.
The CLI equivalent is `python -m puppetmaster review "<goal>"`; it detaches by
default and accepts `--wait` for synchronous use.

The lock is enforced at three layers (v1.12.0+): the router excludes disabled platforms; the platform-specific MCP verbs (`start_cursor_swarm`, `start_claude_implement`, ...) fail fast with remediation before spawning anything; and the orchestrator's task-creation gate raises `PlatformLockedError` for any spec that still carries a disabled adapter — so a hardcoded verb can never run work on a platform you turned off. Related honesty guarantee: a worker dispatched without a routed model records a FAILED task (`no_model`), and a job whose every task failed finishes FAILED with a `job.all_tasks_failed` event instead of stitching into a green COMPLETE.

## Inspection (read-only, auto-pivots across workspaces v0.5.4+)

```bash
python -m puppetmaster status <job_id>
python -m puppetmaster watch <job_id>
python -m puppetmaster events <job_id>
python -m puppetmaster feed [job_id] [--follow]
python -m puppetmaster artifacts <job_id>
python -m puppetmaster artifacts <job_id> --refs
python -m puppetmaster effort-index                  # latest tagged effort
python -m puppetmaster effort-index --effort EFF --type finding --query auth
python -m puppetmaster rollup --effort EFF --all-projects
python -m puppetmaster logs [job_id]
python -m puppetmaster open [job_id]
python -m puppetmaster last
python -m puppetmaster show <job_id>
python -m puppetmaster diff [job_id]
python -m puppetmaster jobs [--all-projects]
python -m puppetmaster projects
python -m puppetmaster memory
```

## Lifecycle

```bash
python -m puppetmaster rerun [job_id] [--config workflow.json]
python -m puppetmaster approve <job_id-or-artifact-id>
python -m puppetmaster reject <job_id-or-artifact-id> --reason "why"
python -m puppetmaster clean --completed
python -m puppetmaster recover                # recover stale-leased tasks
python -m puppetmaster repair-codegraph       # rebuild CodeGraph's native SQLite binding for Cursor's bundled Node
```

## CodeGraph passthrough (ABI-safe)

```bash
python -m puppetmaster codegraph status                 # backend + index state
python -m puppetmaster codegraph search 'router'        # find symbols
python -m puppetmaster codegraph context 'add caching' --max-nodes 15 --format markdown
python -m puppetmaster codegraph init --index           # init + background index
python -m puppetmaster codegraph --cwd /path/to/repo files
python -m puppetmaster codegraph --timeout 60 search 'x' # cap the call at 60s
python -m puppetmaster codegraph -- --version            # pass codegraph's own flags after `--`
```

`--timeout SECONDS` caps the call; the default is **no timeout** so long ops
(`index`, `affected`) aren't cut off. Anything after a literal `--` is forwarded
verbatim to the CodeGraph CLI.

Use this instead of a bare `codegraph …` call from your shell. The passthrough
runs CodeGraph under **Cursor's bundled Node** (resolved via
`resolve_codegraph_invocation()`), not your shell's Node, so the native
`better-sqlite3` binding loads. If it still hits a Node-ABI mismatch
(`NODE_MODULE_VERSION` / "compiled against a different Node.js version"), it
**auto-rebuilds the binding against Cursor's Node once and retries** — the same
self-heal the `puppetmaster_codegraph_*` MCP tools now perform internally.
Disable the auto-rebuild with `PUPPETMASTER_CODEGRAPH_AUTOHEAL=0`. Everything
after the subcommand is forwarded verbatim to the codegraph CLI.

## MCP server management

```bash
python -m puppetmaster mcp list               # show every tracked MCP server PID
python -m puppetmaster mcp cleanup --kill-stale
```

## Remote MCP for Grok Bot (v1.22.0+)

Grok Bot cannot attach local stdio MCP servers. Serve the same tool surface over
streamable HTTP (supervise scope by default — no implement/edit):

```bash
export PUPPETMASTER_MCP_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
python -m puppetmaster mcp serve-remote --scope supervise
python -m puppetmaster mcp serve-remote --token "$PUPPETMASTER_MCP_TOKEN" --print-connector
# console script: puppetmaster-mcp-remote
```

Flags: `--host`, `--port`, `--token` / `--token-file`, `--scope supervise|implement`,
`--allow-origin`, `--rate-limit`, `--audit-log`, `--print-token`, `--print-connector`.
Full pilot loop and security notes: [GROK_BOT.md](GROK_BOT.md).

## Workflow config schema

A workflow config is JSON describing the worker DAG for one swarm:

```json
{
  "lease_seconds": 10,
  "workers": [
    {
      "role": "explore",
      "instruction": "Map the goal and emit evidenced findings."
    },
    {
      "role": "claude-implement",
      "instruction": "Use Claude Code to implement the requested change.",
      "adapter": "claude-code",
      "depends_on": ["explore"],
      "payload": {
        "prompt": "Implement the change and run focused tests.",
        "cwd": ".",
        "permission_mode": "acceptEdits",
        "allowed_tools": ["Read", "Edit", "MultiEdit", "Write", "Bash"],
        "timeout_seconds": 900,
        "allow_dirty": false
      }
    }
  ]
}
```

Examples (each ships in [`examples/`](../examples/)):

- [Enterprise Workflow](../examples/enterprise-workflow.json)
- [Cursor Live](../examples/cursor-live.json)
- [Cursor Review](../examples/cursor-review.json)
- [Cursor Dry-Run Implementation](../examples/cursor-dry-run-implementation.json)
- [Claude Code Full Edit](../examples/claude-code-full-edit.json)
- [Memory Reuse](../examples/memory-reuse.json)

## Daemon mode

For local swarms, keep Puppetmaster workers warm and let jobs hand
off work to them:

```bash
python -m puppetmaster daemon --roles explore architect implement redteam test
python -m puppetmaster run "Review this repo" --worker-mode daemon
```

Daemon mode keeps the Puppetmaster worker loop alive across jobs.
Lease-based task claiming and artifacts are preserved; only the
worker process startup cost is amortized.

## Clean worktree for real edits

```bash
git worktree add /tmp/puppetmaster-work -b puppetmaster-work
python -m puppetmaster claude "Implement the approved fix" --cwd /tmp/puppetmaster-work --permission-mode acceptEdits
```

### Rerun budgets

`rerun`, including `rerun --config`, preserves the source job's stored cumulative
budget policy exactly. Limits apply to the new job's totals; source spending is
not carried over. The five flags `--budget-max-usd`, `--budget-max-tokens-in`,
`--budget-max-tokens-out`, `--budget-max-attempts`, and
`--budget-max-elapsed-seconds` may set limits on an unbudgeted source. For a
budgeted source, supplied fields must match its policy; omitted fields remain
inherited. To choose different limits, explicitly launch an independent `run`.
Legacy unbudgeted reruns remain unbudgeted when no flags are supplied. Worker
routing `max_cost_usd` remains a separate per-call estimate cap. Reusing a launch
key still requires the same policy and fails on conflicts.

### Eval budgets

`eval` accepts `--budget-max-usd`, `--budget-max-tokens-in`,
`--budget-max-tokens-out`, `--budget-max-attempts`, and
`--budget-max-elapsed-seconds`. Each supplied limit must be positive and finite;
token and attempt limits must be integers. Each case runs as a separate job
with its own temporary store: limits apply independently to each case's total
worker consumption, including retries, rather than to the whole suite.
Omitting all five flags passes no policy and preserves legacy execution.
These limits do not change worker routing or its separate `max_cost_usd`
per-call estimate cap.

`demo` and `crash-demo` also accept these five flags because their default
workers can auto-route to external adapters. Each demo run has one job budget.
The `daemon` command consumes existing jobs and uses their stored policies.


### Incarnation-bound continuation

Pass the v2 reference returned by a launcher before the subcommand:

```sh
python -m puppetmaster --job-ref '{"job_id":"job_example","state_id":"state_example","version":2,"incarnation":"f47a3b9c-0c44-414e-91ea-7cf9bdd56b37"}' status job_example
```

`--state-dir` can select an explicit owning directory. A mismatched path,
incarnation, or job ID is rejected. Legacy two-field references cannot prove
incarnation. Read commands such as `await`, `feed`, `status`, `artifacts`, and
`cost` accept them through explicit legacy selection and preserve the legacy
reference in returned state. Strict mutation/replay requires explicit v2
rebinding with `store.job_ref(job_id)` after inspecting the store. Existing bare
job-ID commands retain their legacy behavior. MCP forwards the reference to the child CLI rather than
reducing it to a path and job ID.


### Bounded job display and selected economics

```sh
python -m puppetmaster --state-dir /path/to/state --backend sqlite job-summaries --limit 50 --max-scan 100 --max-bytes 65536 --json
python -m puppetmaster --state-dir /path/to/state --backend sqlite job-summary-changes --after-revision 42 --limit 50 --json
python -m puppetmaster --state-dir /path/to/state --backend sqlite --job-ref "$JOB_REF_JSON" selected-economics --expected-summary-revision 43 --json
```

Summary commands accept `--cursor`, `--status`, `--origin`, `--project-id`, and
`--session-id`. They return one page with its continuation token; they do not
fetch later pages. Limits are 1..200 returned rows, 1..1000 scanned candidates,
and 1024..262144 response bytes. The goal preview is at most 512 UTF-8 bytes.

`selected-economics` requires the complete v2 `--job-ref`. Its fixed response is
at most 8192 bytes and is separate from `cost` and `consumption`. A revision
mismatch returns `unavailable`/`selection_changed`; refetch the summary before
combining results. A missing or ambiguous receipt never becomes measured zero.
See [Store contracts](STORE_CONTRACTS.md#frozen-selected-result-economics).
