# Flow graphs

A flow is a graph the pilot writes **once**. Puppetmaster walks it in the
background and wakes the pilot only when the run is done, failed, stuck,
interrupted, or waiting at a gate. The pilot spends no model turns launching
workers, polling, or handing work between them.

Every agent and judge node runs as an ordinary durable Puppetmaster job, so it
keeps leases, file claims, write-scope gates, receipts and crash recovery. The
runtime adds three things a subagent tree does not have:

- **Exactly-once nodes.** Each node visit is recorded before it starts and
  launched with a deterministic key. A walker that dies mid-node adopts the job
  it started when it resumes; it never buys the same work twice. (Shell nodes
  are the exception: they are at-least-once, see below.)
- **Session continuity.** A node that runs again resumes its own provider
  session and receives only the delta: the judge's feedback, or a follow-up
  request. This applies when a back-edge sends work back to it, and to every
  node of a run started with `--continue`. In a continued run, a node whose
  task text changed also gets the updated task. A continued run with no
  input sends each node its current task again.
- **`map` fan-out.** One node expands a list into per-item child flows. Each
  walks in its own process. All items run at once, unless `concurrency` sets a
  limit. A repair visit re-runs
  only the items the feedback names plus the items that failed. The pilot's
  context is the same size at 4 items or 1,000.

## A first flow

```json
{
  "id": "fix-and-review",
  "entry": "build",
  "cwd": ".",
  "defaults": {"adapter": "codex", "model": "gpt-5.6-luna"},
  "nodes": [
    {"id": "build", "kind": "agent", "role": "code", "files": ["pkg/stats.py"],
     "task": "Implement pkg/stats.py so tests/test_stats.py passes."},
    {"id": "check", "kind": "shell", "command": "python -m pytest -q tests/test_stats.py"},
    {"id": "review", "kind": "judge", "task": "Review pkg/stats.py for edge cases and clarity."},
    {"id": "done", "kind": "end", "summary": "stats accepted"}
  ],
  "edges": [
    {"from": "build", "to": "check"},
    {"from": "check", "to": "review", "when": "ok"},
    {"from": "check", "to": "build", "when": "fail"},
    {"from": "review", "to": "done", "when": "PASS"},
    {"from": "review", "to": "build", "when": "FAIL", "max": 2}
  ]
}
```

```bash
puppetmaster flow run fix-and-review.json --input "stats module"
puppetmaster flow wait <run_id>
```

When `check` fails, `build` resumes its own session with the test output as
feedback. When the judge says FAIL, `build` resumes again with the judge's
`file:line` findings. The judge resumes too, and is asked to confirm its earlier
problems are fixed.

## Nodes

| kind | what it does | ok / verdict |
| --- | --- | --- |
| `agent` | A worker job. `role: "code"` (default) edits within `files`; `role: "explore"` is read-only. Optional `adapter`, `model`, `timeout_seconds`, `payload`, `retries`, `saveAs`, `revise`, `resume`. | ok when the task completes; verdict from its final `VERDICT:` line |
| `judge` | A read-only reviewer. It lists each problem as `path:line - what`, then ends with `VERDICT: PASS|FAIL|PARTIAL - reason`. A judge with no verdict makes the run `stuck`, never a quiet pass. | verdict routes the edges |
| `parallel` | `branches: [ids]` of agent/judge nodes run as one job. Code branches need disjoint `files`. On a later visit only the failing or named branches re-run. | ok if all ok; verdict FAIL > PARTIAL > PASS |
| `map` | `items` (a list, or a template such as `{{state.regions}}`) × a `node` template or an item `graph`. `key` (template) names items; `concurrency` limits how many items run at once (default: all); `pass` is `"all"` or a fraction such as `0.95`; `feedback` (template, e.g. `{{out.consistency}}`) chooses which output targets a repair visit. | ok when the pass policy is met |
| `shell` | `command`, optional `cwd` and `timeoutMs`. Reads run data from the JSON file at `$PM_FLOW_CONTEXT`. A final `VERDICT:` line in its output routes like a judge. At-least-once: keep commands idempotent. | ok on exit 0 |
| `gate` | Pauses with `question` and `options`; `flow resume <run> --answer=X` continues. Not allowed inside map items. | routes on `answer=X` |
| `set` | `values` written into state (templated). | ok |
| `end` | `status: pass|fail`, `summary` (templated). | ends the run |

### Finish

A build worker (Codex, Claude Code) is told when it is done. The default,
`finish: "improve"`, says passing checks are the floor: when the task asks for
quality the checks do not measure and time remains, the worker improves the
work and runs the checks again. `finish: "criteria"` (on an agent node or in
`defaults`) replaces that one sentence: the work is done when every acceptance
criterion is met and every named check passes, and the worker then stops. Put
the criteria in the task as an `Acceptance criteria:` block of numbered lines.
Judges and explore agents ignore `finish`.

### What builders and judges see

A flow adds run context to worker tasks. Each item below is on by default.

- **Gate preview.** A build agent sees the shell commands and judge tasks
  that come after it on its success edges, in order, up to the next agent,
  map or end. It runs those checks itself and checks its work against the
  review before it reports. Set `preview: false` on the agent node to turn
  this off.
- **Review delta.** A judge on a later visit sees which of its reviewed files
  changed since its last review and which did not. Its earlier findings on
  unchanged files stand.
- **Unit evidence.** A judge after a map sees the item reviews of that map:
  each item judge's PASS, the files it covered, and if those files changed
  since. The judge spends its review on how the units fit together. It
  reviews a unit again when that unit's review is not current. Set
  `evidence: false` on the judge node to turn this off.
- **Item frame.** A build agent inside a map item learns its item key, that
  the map waits for every item before later steps, and the files that the
  other items own. A check or review line that fails only in another item's
  files is not its failure: it names that line in its report and gives the
  verdict of its own work. On a follow-up it learns that the request is for
  the whole map. The frame is always on. The item's own checks and review,
  and the steps after the map, still judge the result.

In a local replica of the Codex R138 graph (16 regions in 4 groups,
`gpt-6.1-sol` high), first-visit review failures went from 3 of 4 groups
(1.43.4, one run) to 0, 1, 2 and 0 of 4 (four runs). The world review went
from 165 s to 52 to 87 s.

### Effort

`effort` on an agent or judge node (`low`, `medium`, `high`, `xhigh`) sets its
reasoning effort; adapters translate it (Codex `model_reasoning_effort`,
Claude Code `--effort`). `defaults.effort` covers every node, and
`defaults.lanes` maps roles to an effort, for example
`{"explore": "low", "code": "medium", "judge": "high"}`; judges use the `judge`
lane. A node's own `effort` wins over its lane, and a lane over
`defaults.effort`. `escalate: true` (on a node or in `defaults`) raises a node's effort one step on each
repair visit, so a cheap first build gets more reasoning only when a check or
judge sends it back.

`escalate_model` (on a node or in `defaults`) names the model for a code
agent's repair visits. The first build runs on the node's `model` (for example
`gpt-6-luna`), and only work that a check or judge sends back runs on the
escalated model (for example `gpt-6.1-sol`). Judges and explore agents keep
their model. A session resumes only on the adapter and model it ran on, so the
first escalated visit starts a fresh session with the full task and the
feedback. Later repairs resume that session.

A node with no effort (from itself, its lane or `defaults`) runs the worker
default: `medium`, or the operator's `PUPPETMASTER_WORKER_EFFORT` (`low`,
`medium`, `high`, `xhigh`) when the MCP server or CLI that creates the tasks
has it set. Any effort the graph names still wins over that default. With
`PUPPETMASTER_WORKER_EFFORT_POLICY=enforce`, every worker runs the operator
effort: a graph naming a different effort, a lane or `escalate` fails
validation, and any other conflicting pin is refused before launch. Each task
records `reasoning_effort` (effective), `requested_reasoning_effort` (the
caller's pin or null) and `reasoning_effort_source` (`caller`,
`operator_default`, `operator_enforced` or `swarm_default`). The setting
applies to every worker task, not only flows: agents, judges, and resumed
sessions alike. An invalid value fails task creation with the reason.

## Edges

`{"from", "to", "when", "max"}`. The first matching edge in declaration order
wins. `when` is one of:

- `always` (the default), `ok`, `fail`
- `PASS`, `FAIL`, `PARTIAL`: the node's verdict
- `answer=X`: a gate's answer (case- and Unicode-insensitive)
- `out~=text`: the node's output contains the text
- `state.k OP v` with `= != >= <= > < ~=`. Two plain decimal numbers compare
  as numbers (`10` and `10.0` are equal). Other text compares as text, so
  `nan`, `inf` and `1_0` are not numbers.

A back-edge (an edge that closes a cycle) may be taken at most `max` times,
default `limits.maxLoops` (3). Past that the run is `stuck`. Forward edges are
bounded only by `limits.maxSteps` (60). A failed node with no matching edge
fails the run. A node with edges but no match makes the run `stuck`. A node
with no edges ends the run. The run is `failed` when an earlier work node
failed and an `always` edge carried the run on. A failure that a conditional
edge (such as `fail` to a fallback) routed is handled, and the last node's own
verdict is its result.

## Templates

`{{input}}`, `{{prev}}` (the previous node's output), `{{answer}}`,
`{{out.<node>}}`, `{{verdict.<node>}}`, `{{reason.<node>}}`,
`{{files.<node>}}`, `{{state.<path>}}`, and inside a map item `{{item}}`,
`{{item.<path>}}`, `{{index}}`, `{{key}}`. A field that is exactly one
placeholder keeps its type, so `"files": "{{item.files}}"` stays a list.
In `files`, a list placeholder inside a list is flattened:
`["{{item.files}}", "reports/{{item.id}}/*"]` gives the item's paths plus the
report glob.

Shell commands only accept substituted values made of letters, digits and
`_ . / : = @ + , -`. Anything else fails the run at once, because a model's
output must never become a command, and a repair edge cannot change a
template. A map checks its items' shell commands before it starts any worker.
Read a list or other data from the JSON file at `$PM_FLOW_CONTEXT` instead:
`input`, `prev`, `outputs`, `results` and `state`. Inside a map item, the item
is at `["state"]["item"]`, for example
`json.load(open(os.environ["PM_FLOW_CONTEXT"]))["state"]["item"]["regions"]`.

## Mass fan-out with `map`

```json
{"id": "regions", "kind": "map", "items": "{{state.regions}}", "concurrency": 16,
 "graph": {
   "entry": "build",
   "nodes": [
     {"id": "build", "kind": "agent", "files": ["regions/{{item.id}}.py", "renders/{{item.id}}/*"],
      "task": "Build region {{item.id}}: {{item.brief}}"},
     {"id": "check", "kind": "shell", "command": "python judge.py --region {{item.id}}"},
     {"id": "review", "kind": "judge", "task": "Review regions/{{item.id}}.py for craft."},
     {"id": "ok", "kind": "end"}],
   "edges": [
     {"from": "build", "to": "check"},
     {"from": "check", "to": "review", "when": "ok"},
     {"from": "check", "to": "build", "when": "fail", "max": 2},
     {"from": "review", "to": "ok", "when": "PASS"},
     {"from": "review", "to": "build", "when": "FAIL", "max": 2}]}}
```

Each item's judge starts the moment that item's build passes its check; there
is no barrier waiting for the slowest item. An item passes only when its flow
is done and the latest result of every work node in it is ok: a build that
failed a write-scope gate does not pass just because an unconditional edge
carried the flow to its end. Prefer `"when": "ok"` on edges out of a build. Follow `map` with an assembled-result
check and judge, and route the judge's FAIL back to `map`. On that visit only
the items whose keys or files the judge names, plus any item that failed, run
again. Each continues its own child flow, so its sessions resume with the
judge's feedback. Item keys that are plain numbers never match by name, since
`x.py:12` would otherwise select item `12`.

Each re-run item receives only the feedback lines that mention its key or its
files (all of the feedback when none do), so its repair delta stays small and
inside its own files.

A unit's `files` are everything it writes, including what its own check
generates: here `renders/{{item.id}}/*` for the renders its check writes. The
write-scope gate compares the tree before and after each worker, and in a
shared checkout that window also holds its siblings' writes. A path some
item declared belongs to that item's gate; an undeclared output is charged
to whichever worker's gate sees it. Keep per-unit output directories
disjoint, and do not give every unit one broad shared output glob: that
reintroduces contention. Gitignored outputs are never judged.

Task scopes, sibling scopes and pilot claims use one match rule. A glob
matches as Python `fnmatch` does, so `*` can also match `/`. A `**/` segment
also matches zero directories: `renders/r1/**/*` covers `renders/r1/a.json`
and `renders/r1/x/a.json`, but not `renders/r2/a.json`. A plain path matches
itself.

Shared files no item owns (a package `__init__.py`, a registry, a manifest)
need an owner too, and so do shared assembly outputs (an integrated render,
a combined scene file). Route the assembled judge's FAIL through an `integrate`
agent whose `files` are those shared paths, then back to `map`. When feedback
names a file no item owns, the map's wake says so instead of looping on it.

The pilot is also a writer in the checkout. A new file that the pilot writes
during a map (a preview, a scratch scene) appears in the delta of each
worker that runs at that time. The shared tree cannot show who wrote it, so
the gate charges it to each of those workers. Before you write such a file,
claim it:

```bash
puppetmaster flow claim <run_id> preview_world.py
```

The MCP tool uses `action: "claim"` with `run_id` and `paths`. A claim holds
for the full run, including its map items. A worker gate then lists the path
under `pilot_claimed` and does not fail. The worker's own events must not
name the path. If they name it, the worker wrote the file, and the gate
still fails. A claim covers only the paths and globs that it names. Another
new file that nobody claimed or declared still fails the gate.

The Puppetmaster hooks make these claims for you. After each file edit by
the pilot, the claim hook (`python -m puppetmaster.claim_hook`) claims the
file in each flow that walks over that checkout:

| Host | Hook event | Tools |
| --- | --- | --- |
| Claude Code | `PostToolUse` | `Write`, `Edit`, `MultiEdit`, `NotebookEdit` |
| Codex | `PostToolUse` | `apply_patch` |
| Cursor | `afterFileEdit` | file edits |

To install the hooks, run `puppetmaster install-hooks` (add `--global` for
Codex). Codex runs a new hook only after you review it once. The hook does
nothing when no flow walks, and it does nothing in a Puppetmaster worker. It
takes about 40 ms per edit and makes no model call. An edit hook cannot see
a file that a shell command writes. Claim such a file yourself.

### Builders fork one shared session

A fresh builder in each item reads the same shared inputs (contracts, rubric,
API, checks) before it writes a line. A map can opt in to `fork`: one agent
node reads the shared inputs once, and each item's builder starts from a copy
of that session.

```json
{"id": "prime", "kind": "agent", "role": "explore",
 "task": "Read brief.md, the contracts and the checks. Do not edit files. Summarize what a builder needs."},
{"id": "groups", "kind": "map", "items": "{{state.groups}}", "fork": {"from": "prime"},
 "graph": {"...": "..."}}
```

With an edge `prime -> groups`:

1. `fork.from` must name an agent node. Use a read-only role (`explore`) so
   the source session writes no files.
2. On its first visit, each item's code builder forks the source session.
   Codex runs `codex exec fork`, which leaves the source thread as it was,
   so all items can fork it at the same time. Claude Code always forks.
3. A repair visit resumes the builder's own forked session, not the source.
4. Judges never fork. A review never shares a builder's context.
5. When the source node has no recorded session (it did not run, or it ran
   on an adapter without sessions), builders start fresh as before.
6. A map inside an item (for example, one builder per region inside each
   group) passes the source on to its own builders unless it declares its
   own `fork`.

The forked session counts its own turn only. The copied history is not
cached for the new session, so each fork pays once for the source's input
tokens at the uncached rate. Keep the source turn short: read and summarize,
do not explore.

## Reviews bind to the final source

A judge's PASS is about the files that it read. When the judge or the code
nodes of its run declare `files`, the judge does three things:

1. Before it starts, it waits until no live edit claim of another worker
   overlaps those files. The wait ends after `defaults.review_wait_seconds`
   (default 900) or on a stop. If a writer still holds a claim at that time,
   a PASS becomes PARTIAL.
2. It records `reviewed` in its result: a digest of the files, their count,
   and (up to 200 files) a hash for each file. If the files changed during
   the review, a PASS becomes PARTIAL, and the reason names the changed paths.
3. When the run reaches a passing end, each PASS digest is checked again. If
   a reviewed file changed after the PASS, the run ends `failed` with a
   "stale review" reason that names the paths.

A judge in a map item reviews only that item's files, so the builds of the
other items do not make it wait. A judge after a map (a world review) has no
code node in its own graph, so give it `files` for the assembled source. A
judge with no `files` in a run whose code nodes declare no `files` has no
binding.

## Make the result quick to review

A run that passes its checks can still give you a large diff with choices
that you did not make. Four tools make that result quicker to read and to
sign: the decision record, pattern collapse, the review page, and the
sign-off record. They do not replace the checks.

### Decision record

Set `decisions: true` in `defaults`, or on one agent node. Each build agent
then reports the decisions that its task did not specify: an interface, a
data shape, a dependency, a default, a trade-off. The report is a
`DECISIONS:` block before the `VERDICT` line. Explore agents and judges are
not asked. The option is off by default, and a graph without it sends the
same task text as before.

Each entry has these fields:

| Field | Content |
| --- | --- |
| `choice` | What the worker chose |
| `alternatives` | What it did not choose |
| `reason` | Why |
| `revert` | How to undo the choice |
| `scope` | `local`, `interface` or `external` |
| `files` | The files that the worker changed for the choice |

`local` stays inside the files of the worker. `interface` changes something
that other code or a user reads or calls. `external` adds a dependency,
changes stored data, or is not undone by a revert of the files. An entry with
no valid scope is `unclassified`.

The worker gives the scope. The runtime does not measure it. The runtime
does two checks:

- It compares the `files` of each entry with the files that the worker
  changed. A file that the worker did not change goes into
  `unchanged_files`.
- It records a build agent that was asked and gave no block. The agent is
  in `missing`. Its verdict does not change.

Read the list of a run, map items included:

```bash
puppetmaster flow decisions <run_id> --markdown
```

The list has the widest scope first: `external`, `unclassified`,
`interface`, `local`. The wake summary has the count for each scope and the
first eight entries under `decisions`. MCP: `puppetmaster_flow` with
`action: "decisions"`.

One block has a maximum of 12 entries. A longer block is cut, and `dropped`
gives the count of the entries that were not kept. A node that runs again
reports each decision that still stands, and its newest report is the one
that counts. The block is read from the full reply of the worker, also when
the receipt keeps only the end of a long reply.

### Pattern collapse for a refactor

A large refactor is one substitution in many places. `puppetmaster collapse`
reads a diff and puts the hunks with the same substitution into one pattern.
You read the substitution one time, three samples, and each deviation.

```bash
puppetmaster collapse                      # working tree against HEAD
puppetmaster collapse --base main src/     # against a ref, some paths
git diff main | puppetmaster collapse --diff -
puppetmaster collapse --json
```

The report shows the deviations first. A deviation is a hunk whose
substitution occurs in fewer than `--min-instances` hunks (default 3).

Two hunks are in one pattern only when their changed tokens are exactly
equal. The tool does not make a general rule from names: `get_user` to
`fetch_user` and `get_order` to `fetch_order` are two substitutions. A change
of indentation is part of the substitution, so a hunk that also moves a line
into or out of a block is a deviation. A hunk that changes the indentation of
only some of its lines is not in the pattern of a hunk that changes each line.

A pattern tells you that each of its hunks applies the substitution and
changes no other token. It does not tell you that the substitution was
applied in each place that needs it. For a pattern that replaces one name,
the tool does a whole-word search of the work tree for the old name and
lists each place under "Still has the old name". The search is of the whole
repository, also when `--cwd` is a subfolder: the files that git tracks and
the new files that git does not ignore.

A rename is a removed file and a new file, so the diff has both paths.

New files are in the report: each is a diff against the empty file.

Limits:

- The search for the old name is for a pattern that replaces one identifier.
  A pattern that changes more than one token has no search.
- A change of the spaces inside a line is not part of the substitution, also
  inside a string literal.

### The review page of a run

`puppetmaster flow review <run_id>` writes one page for the person who signs
the run: `review.md` and `review.json` beside the run record. The command
prints the paths and a compact view. `--markdown` prints the page. MCP:
`puppetmaster_flow` with `action: "review"`.

The page is built from the run record, the checkout and git. No model writes
it. Its sections are in the order that a person needs them:

| Section | Contents |
| --- | --- |
| Not verified | Each gap that the runtime can see. See the list below. |
| Read first | The changed files in the order to read them, each with the facts that put it there. |
| Decisions to review | The decision record, widest scope first. |
| Deviations | Each hunk that is not in a pattern. |
| Patterns | Each substitution, three samples, its locations, and the places that still have the old name. |
| Evidence | Each node and its result. A shell check shows the command to run it again. |

The diff is from the base of the run to the work tree. A top run records its
base when it starts: the commit, and the files that already had changes. A
follow-up run (`--continue`) keeps the base of the first run when there was
no commit between them, so its page shows the full change.

"Not verified" lists these gaps:

- The run did not end as done, a node failed, or a check did not run.
- A result is from an earlier run and the node did not run again.
- A review passed and its files changed after that.
- A build agent has no shell or judge node after it.
- A builder was asked for its decisions and gave no block, or entries were
  not kept, or a decision names a file that its worker did not change.
- A changed file that no worker reported, that the pilot did not claim, and
  that had no change before the run.
- A file that had changes before the run started. The diff includes them.
- A pattern replaces a name and the old name remains in some places.
- The run has no base commit, so there is no diff.

An empty list means that the runtime found no gap. It is not a proof that
the change is correct.

"Read first" has this order: a file that a decision of scope `external`,
`unclassified` or `interface` names, then a file that no worker reported,
then a file with no current review, then the most lines outside a pattern.
A file whose hunks are all in patterns is not in the list. A changed file
with no text hunk (an empty new file, a binary file, a change of mode) has a
row with 0 hunks.

### Sign-off

```bash
puppetmaster flow signoff <run_id> approve --note "read the page"
puppetmaster flow signoff <run_id> reject
```

The record goes into `signoff.json` beside the run record: the verdict, the
login, the time, the note and the digest of the diff. The command is refused
when no page exists, and when the checkout does not have the content that
the page shows. Write the page again and read it. A page that is written
after a later change shows the sign-off as not current.

The verdict is the person's. The MCP tool has no sign-off action, and a
worker process is refused.

The record also holds `seconds_since_page` (the time from the write of the
page to the verdict), `review_units` and the count of gaps. These numbers are
your own data on the cost of a review. `seconds_since_page` is the most time
that the person had for the page, not a measurement of how long they read.

## Follow-ups

```bash
puppetmaster flow run fix-and-review.json --continue <prior_run_id> --input "also handle empty input"
```

The new run inherits the prior run's sessions and results. Each inherited
result records `inherited_from`: the run that produced it (the first one in a
chain). The run summary lists each inherited result that this run did not
produce again under `inherited`, with its verdict and, for a review, if its
files are still `current`. An inherited PASS describes the prior run's files,
not this run's. Every node resumes
its own session with the follow-up request instead of starting fresh, and a map
re-runs only the items the request names, or all items, each resumed.

### Reuse unchanged items

A map can opt in to `reuse`. On a follow-up run, an unchanged item then keeps
its prior result and does not build or review again:

```json
{"id": "groups", "kind": "map", "items": "{{state.groups}}",
 "reuse": {"inputs": "{{item.inputs}}", "names": "{{item.regions}}"},
 "graph": {"...": "..."}}
```

- `inputs` (required): the files each item's result depends on, for example
  its contracts and the shared checker and rubric. Do not list files that
  change in every phase, such as phase records: they make every item run.
- `names` (optional): more names that identify an item in a follow-up
  request, in addition to its key and its files.

When the map finishes an item, it records a fingerprint of that item: its
task (item graph and item value), the digest of its inputs, and the digest
of its own files. On the first map visit of a follow-up run:

1. When the request names no item, every item runs. Such a request can apply
   to every item.
2. An item that the request names runs. A request names an item by its key,
   a `names` alias, a file in its declared scope, or a file it changed. A map
   `feedback` template can name more items.
3. Any other item is reused only when its prior result passed, its task is
   the same, every declared input exists and is unchanged, its own files are
   unchanged, it has at least one review, and each review is a PASS whose
   files are unchanged. Otherwise it runs. An item without a recorded
   fingerprint runs.
4. An item never reuses when its item graph reads the request: `{{input}}`
   anywhere, or `{{prev}}` outside `revise` in a node that gets the request
   (the entry node, the branches of an entry `parallel`, and the same nodes
   inside an entry `map`). An item never reuses when a request
   cannot name it: a one-character or all-digit key with no `names` alias
   and no files.

The position of an item counts only when an item template reads `index` or
`state.index`, or a node mentions `PM_FLOW_CONTEXT`. A reordered list then
keeps reuse. A trailing `**` in `inputs` names every file below it. Each item records `reuse`: `reused` and the
reason, and for a reused item the item run that built it (`source_run`) and
its parent run (`source_parent`). Chained reuse keeps the original source. The
map output counts reused and run items. A reused item adds no usage to the
new run. Nodes after the map, such as a world review, run as usual.

When the run reaches a passing end, or ends because no edge leaves a passing
node, each reused item is checked again: a
changed input, own file or reviewed file fails the run with a "reused result
is stale" reason.

A cold run with `reuse` only records fingerprints. A map without `reuse`
works as before, and drops reuse records from earlier runs.

## Running and waking

| CLI | MCP `puppetmaster_flow` action |
| --- | --- |
| `flow validate <graph>` | `validate` |
| `flow save <graph>` (reuse by id) | `save` |
| `flow run <graph\|id> [--input] [--continue RUN] [--wait] [--foreground] [--worker-mode inline\|subprocess]` | `run` (always detached; `wait: true` blocks up to the MCP cap) |
| `flow status <run> [--since N]` | `status` |
| `flow wait <run> [--timeout S]` | `wait` |
| `flow resume <run> [--answer=X] [--restart] [--reset-loops] [--extra-steps N]` | `resume` |
| `flow stop <run>` | `stop` |
| `flow cut <run> [--reason]` | `cut` |
| `flow list` | `list` |
| `flow events <run> [--follow]` | (CLI only; see Event log) |

Every action returns the same compact summary: status, reason, the steps since
`since`, the last problem, usage, and `next_since` for the next call. Exit
codes: 0 done, 4 waiting at a gate, 3 still running, 1 failed, stuck, stopped
or interrupted, 2 invalid input.

Workers run as threads inside the walker by default (`--worker-mode inline`).
This removes one worker process start per node visit. The walker's process
group holds every worker and its CLI, so a stop of that group stops them all.
`--worker-mode subprocess` starts one process per worker. Those processes can
outlive a walker that dies alone. The limit for map items that run at once is
the `concurrency` of the map (no limit without it, and each item is a process
of about 50 MB, so set it for a map with hundreds of items), not `PUPPETMASTER_INLINE_WORKERS`: that setting
is for the workers of one job.

A walker that dies leaves the run `interrupted`; `flow resume` picks it up, and
any job it had started is adopted rather than relaunched. A dead walker's pid
that the OS has since given to another process does not keep the run looking
alive: run locks, spawn markers and shell records store the process identity
next to the pid.

`stop` halts the run and cuts its in-flight tasks and item flows. A node that
finishes in the instant a stop lands is not recorded, so `flow resume --restart`
runs it again as a new attempt, which is a new job. `cut` fails only the node in
flight, so its `fail` edges take over; a cut map also stops its item flows.

Stop and cut are cooperative. A worker stops at its next check, and the run can
show `stopped` before its workers end. The reply of `stop` and `cut`, and the
summary of each stopped run, has these fields:

| Field | Meaning |
| --- | --- |
| `settled` | True when no task or item flow of the in-flight node can still write. |
| `open_work` | Each child run that is not terminal, and each task that is queued, running, or blocked. |
| `note` | Present while work is open: call `wait` before you treat the workers as stopped. |

`wait` on a stopped run returns when its open work settles, or at the timeout.
While it waits, it cuts the open tasks again (a cut is idempotent). A worker
that queues for edit admission sees the cut and exits without a launch.

Shell nodes are at-least-once. A command's exit status dies with its walker, so
a resumed walker kills the command the dead walker left running (when the pid
still names that command) and runs it again. A pid that now names another
process is left alone.

A host can run each shell command through its own program, for example to check
it first. Set `PUPPETMASTER_FLOW_SHELL` in the environment of the walker to a
JSON list of words, such as `["/path/to/program", "--step"]`. The program gets
the command as its last word, in the folder of the step, and its exit code is
the result of the step. A value that is no such list ends the run.

### Event log and run history

Each run writes `events.jsonl` next to its `run.json`. The log is for people
and tools outside the walk: a dashboard, CI, Marionette, a script. No worker
or judge prompt reads it, and the pilot summary does not change. A reader
opens this file and `run.json` only, never the job store, so a tap adds no
load to a running fan-out.

| Event | When |
| --- | --- |
| `run.started` | The run exists. A map item run names its parent run, map node and item key in `parent_run`. |
| `step` | A node visit ended. It has the verdict, reason, jobs, usage, the edge that led to it (`via`), the item runs of a map (`children`), and for a gate the approval record. |
| `gate.waiting` | The run waits at a gate. It has a digest of the question. |
| `run.finished` | The run reached `done`, `failed`, `stuck` or `stopped`. |

Each event names its `parent` event. A repair step names the failed check
before it, and `via` gives the edge (`from`, `when`, index). To find why a
repair happened, follow `parent` up from the repair step.

A gate answer records who answered (`cli:<login>` or `mcp:<login>`), when,
the answer, the options, and the SHA-256 digest of the question as the
person saw it. A later change of the question text gives a different digest.

Each event has a deterministic `key`. The walker appends only the keys that
the file does not hold, so a walker that dies between a save and an append
fills the gap on its next sync, and no event is written two times. An append
that fails is logged and dropped. It never fails the walk.

| CLI | Does |
| --- | --- |
| `flow events <run> [--since SEQ] [--follow] [--timeout S] [--children]` | Print the log as JSON lines. `--follow` stays open until the run ends; a gate keeps it open. `--children` adds each map item log after its map step. |
| `flow schema` | Print the JSON Schema of an event (`puppetmaster/schemas/flow-event.v1.json`). |
| `flow check-events <file\|run>` | Check a log against the schema. Exit 0 when each line is valid. |
| `flow compare <base> <run>...` | Compare runs of one flow (below). |

`flow compare` reads the run records. For each run after the first it gives:

- `same_graph`: the graph digests match (the resolved `cwd` is left out).
- `shape_score`: `1 - edit_distance / longer_path` over the node paths. 1.0 is the same path.
- `revisits`: extra node visits against the baseline (repair loops and re-reviews).
- `visits`: the change of visit count for each node.
- `usage_ratio` and `wall_ratio`: the run against the baseline.

Use it to check that a change to a graph, a model or a prompt did not change
how the flow runs, before you compare cost.

### Map items in the walker process

By default a map starts one walker process for each item, and a nested map
does the same again for its own items. Set `"defaults": {"inprocess": true}`,
or `PUPPETMASTER_FLOW_INPROCESS=1` for the walker, to walk the items as
threads of the parent walker instead. A graph value wins.

- Run locks, markers, stop, cut, resume and reuse work as with processes.
- A thread walk that raises leaves its run interrupted, and the map starts
  it again (at most 4 times), as for a walker process that exits.
- It saves one process start for each item. That is about 0.2 s on a plain
  machine, but more where each process start is checked or guarded.

### One shared Codex host

A Codex worker usually starts its own `codex exec` process: the launcher, the
native binary, a login-shell snapshot and git probes. Native Codex runs its
subagents as threads in one process. With the host on, the top walker starts
one `codex app-server` on a Unix socket. Every Codex agent and judge of the
walk, in map items too, then runs as a thread on that host.

- Turn it on with `"defaults": {"codex_host": true}` in the graph, or set
  `PUPPETMASTER_CODEX_HOST=1` for the walker. A graph value wins over the
  environment. `false` turns it off.
- A repair resumes its thread on the host. A cut stops only its own turn.
- Each worker gets its own shell environment (ports, worker flags) through the
  thread's `shell_environment_policy`.
- The write-scope gate, rollout usage and session resume work as with
  `codex exec`. The adapter reports the host's file changes and commands as
  `codex exec --json` items.
- These runs use `codex exec`: a fork (`fork`), a bypass run, a native-steer
  run, a custom `executable`, extra arguments other than `-c key=value`, and
  a thread that another Codex home holds.
- When the host does not start, or a connection fails before the turn, the
  worker runs `codex exec`. The walker stops the host at walk end, and the
  next walk of the run stops a host that a dead walker left.
- POSIX only. Windows runs `codex exec`.

Each host turn writes `codex_host_turn.json` in its capture directory: host
start and ready times, the request time, the thread start and the turn start.

Runs live under `<state_dir>/flows/runs/<run_id>/`. Pass `--cwd` (CLI) or
`cwd` (MCP) so the run's state follows the workspace.
