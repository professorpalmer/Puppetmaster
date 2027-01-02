## v1.63.0 — 2027-01-02

**A host can check each shell command of a flow before it runs.**

- `PUPPETMASTER_FLOW_SHELL` names a program of the host, as a JSON list of words. Each shell step then starts that program in the folder of the step, with the command as its last word, and uses its exit code. Marionette uses it to stop a step that would delete the whole project or the home folder. With no such variable, a step runs as before.
- A shell step with a time limit that is no whole second now names it exactly. Before, a limit of 300 ms read "timed out after 0s".

## v1.62.0 — 2027-01-01

**Workers use a small browser with no window. Chrome no longer shows in the Dock.**

- The browser tools of a worker use `chrome-headless-shell`, the browser from Google that has no window. It downloads one time (about 110 MB) to `~/.puppetmaster/browser`, and its SHA-256 is checked. Chrome still opens when a person must sign in to a site, and a profile that Chrome made still opens in Chrome. `PM_BROWSER_SMALL=0` turns the small browser off. `PM_BROWSER_CHROME` names your own.
- On a Mac, a shell command of an agentic worker that starts Chrome with `--headless` runs with the small browser. The output of the command says so. A Chrome start with a window does not change.
- A worker that uses its own browser now stops it at the end. A browser that starts and gives no page is stopped too, and its temporary profile is removed.
- `PM_BROWSER_ATTACH_ONLY` never starts a browser, also with no port set.
- The guard against destructive commands reads the command more exactly. It now refuses a force push in each form (`-fu`, `+main`) and `rm -rf .*`. It no longer refuses `grep -c 'shutdown' log.txt`, `echo mkfs`, or a read-only git command that searches for such a word.

## v1.61.1 — 2027-01-01

**A worker that searches code no longer reports "no matches" when it did not look.**

- `search_code` compared a glob with the file name only. A glob with a folder, such as `tests/**/*.py`, matched no file, and the worker read "(no matches)". In one real swarm, a worker then missed the only real call of a function. A glob is now a name, a path, a folder, a list with commas or braces, or `!` for what to leave out. A name with no slash is found at any depth.
- When a glob matches no file, the worker reads an error that says that nothing was searched. Before, this looked like proof that the text is absent.
- The search stopped after 400 files and did not say so. It now reads each text file. A search that reaches its time limit (15 seconds) or 60 hits says INCOMPLETE. A search with no hit names the number of files and the folders that it left out.
- Line numbers are the same as in `read_file`. A long line shows the part with the hit.
- Findings of a worker now say `usage_known: true` when the tokens of the run were measured. Before, each finding said `false`.

## v1.61.0 — 2026-12-29

**Research workers look in different places, so a large swarm does not bring back the same common answers.**

- When two or more read-only workers of a job search the web (`allow_web`), each one starts at another kind of place: a general search, papers, small independent sites, forums, another field or language, code, old archives, or the reference list of a survey. The task of the worker comes first. `payload.web_start` sets the place of one worker, or `false` turns it off. In a small live test with six workers and one question, the workers then cited mailing lists, GitHub issues, a chess programming forum and a genealogy magazine. Without it, they cited mostly scientific papers, some of them the same ones. It was one question, so this is no proof that the final answers are better.
- `web_search` has a new option `source` for agentic workers: `papers` (Crossref), `forum` (Hacker News), `code` (GitHub repositories) and `archive` (Internet Archive). They need no key.
- PDF files work with a plain install: `pypdf` is now a dependency. It is the first one, and it is pure Python. `web_fetch` can also read on in a long page or PDF (`start`), and it says when a PDF has only pictures or is damaged.
- The short digest of a finished job keeps room for findings that only one worker made. Before, eight findings that several workers shared could push out a rare one. `reported_by` counts workers now, not findings.
- A read-only agentic worker can no longer change the repository with `git remote add`, `git branch NAME`, `git tag NAME` and similar commands. Its git commands now run without a shell.
- The guard against destructive commands no longer refuses `rm -f` on one named file, or a command that only contains a word such as `shutdown`. It now also stops `rm -r -f /path` and `rm --recursive`.
- Two almost equal findings about the same file are one finding in the summary. A web page keeps a sentence on one line, and an address with a line break in it stays correct.

## v1.60.3 — 2026-12-29

**A worker that one model refuses now reaches the other models that you allow.**

- When you have a Claude Code or Codex sign-in and your worker may use only provider models, a refused worker stopped after one model. The search looked at Claude Code and Codex first, found that they were not allowed, and ended. Now it goes on to your allowed models.
- A used-up plan (a 429 that names a usage limit, such as `GoUsageLimitError`) moves the worker to another provider at once. Before, it waited for up to two minutes, or tried the other models of the same empty plan.
- A refusal costs no work, so a worker can try up to 8 more models after one. The limit of 2 stays for a model that failed during the work.
- A model list that changes while a job runs no longer ends a worker that must move to another model.
- The output style (`PUPPETMASTER_OUTPUT_STYLE`) no longer makes a task look harder, so it no longer changes the model. When no model reaches the need of a task and two are equal, the cheaper one is used, not the first in the file.
- The error of a failed worker names each model that it tried.
- `allow_api_billing: "false"` (text, not a boolean) is also obeyed when a worker moves to a stronger model. An empty `PUPPETMASTER_OUTPUT_STYLE_TEXT` no longer hides `PUPPETMASTER_OUTPUT_STYLE_FILE`. The text of injected skills is counted once.
- A required review that could not run no longer sends the task to a stronger, more expensive model.

## v1.60.2 — 2026-12-28

**A model that your plan does not include no longer stops the worker.**

- When a provider answers "Model X isn't included in ...", "not available" or "no access to model X", an auto-routed worker moves to the next model that you allow. Before, the worker ended with `http_status:400`. In one swarm, 14 of 15 workers failed this way at the same moment. A model that you pin yourself is still never replaced.

## v1.60.1 — 2026-12-28

**An agentic worker can read all the files of its task before its first edit.**

- An `agentic` worker that edits files gets 20 turns before its first edit. Before, it stopped after about 8 with "produced no diff", because the token limit counted the whole conversation again in each turn. A task that names ten files to read could not finish.
- The token limit for this phase (400,000) counts only text that the provider did not have in its cache.
- A worker gets three warnings before it is stopped. Before, it got one. `edit_progress_max_turns` and `edit_progress_max_tokens` in the payload still set your own limits.

## v1.60.0 — 2026-12-28

**One failed worker no longer fails the swarm, and a stopped job reads `cancelled`.**

- A job in which one worker fails and the others complete is `complete`, with the summary of what the others found. Its delivery verdict is `degraded`, and the command names each failed worker with the reason. Before, the job was `failed` and had no summary. The job is still `failed` when nothing completed, when a task waits for the failed one, when the failed task has `on_fail: abort`, or when a review refused its work.
- The same rule covers a worker process that dies while it holds its task, and a job with daemon workers, which now waits for the others.
- A job that you stop is `cancelled`, not `failed`. It keeps a summary of the workers that finished, and no fallback or repair starts after the Stop. A job in which each open task was cut and none completed is `cancelled` too.
- A Stop ends a job in which tasks still wait for a free worker (`PUPPETMASTER_INLINE_WORKERS`). Before, the job waited for these tasks and did not end.
- `RunResult.unfinished_tasks` has one text for each task that did not complete.
- A follow-up task counts as ready only when its parent is complete, and one behind a failed parent no longer holds a worker.
- An `on_fail` edge that was applied is final. A provider fallback no longer starts the task again.
- Each worker that can edit files needs its own verdict. Before, a PASS of one worker could hide the FAIL or the missing verdict of another.

## v1.59.1 — 2026-12-28

**A word in a task no longer stops its worker.**

- Words such as "screenshot", "image" or "chart" in a task ask for a model with the tag `vision`. When no model that can run has the tag, auto-routing now picks the best other model. Before, the worker failed with "No model in registry has all required tags ['vision']". A tag that the caller sets in `required_tags` stays a hard rule.
- A task with a word for a detailed view ("OCR", "read the screenshots") takes a plain vision model when no model has the tag `detailed-vision`. The plural forms of these words count now.
- With a strict role preference, the savings reference is a model that the preference allows. A model that lost only because it is not on a plan says so in the routing record.

## v1.59.0 — 2026-12-27

**No limit on the number of workers, web search for agentic workers, and 50 workers on one key.**

- An inline job runs all its ready workers at once. Before, it ran 8. `PUPPETMASTER_INLINE_WORKERS` still sets a limit when you want one. A flow `map` runs all its items at once; before, 8 without a `concurrency`. Workers that write the same files still wait for each other.
- Several workers of one job can have the same role name. Before, only the last of them ran and the others were lost with no message. A dependency on such a name waits for all of them.
- The limit of 64 follow-up tasks counts only the tasks that workers add. Before, it counted all tasks, so a job with more than 64 workers got no follow-up task.
- `payload.allow_web` gives an agentic worker `web_search`. It needs no key, but the general search site can refuse a program after a small number of searches. Then all workers use the search of Wikipedia for some time, and the answer says so. For a research swarm, set `PUPPETMASTER_WEB_SEARCH_URL` to a search service of your own, for example SearXNG or Brave Search.
- `payload.allow_web` also works with `claude-code` (`WebSearch` and `WebFetch` get a permission rule), `codex` (live web search) and `hermes` (toolset `web`). An adapter with no web access refuses the task before a worker starts, and auto-routing does not pick it.
- `payload.read_only` gives a Codex worker the read-only sandbox, as `payload.sandbox: "read-only"` does.
- A Stop works on a large and busy swarm. `request_cancellation` has no limit of 200 tasks. With `follow=True` it stops a task that started or ended after its binding was read, and never a later attempt. A Stop that comes in the middle of a claim is not lost (SQLite store).
- `web_fetch` gives the readable text of a page and not its HTML, with a limit for its size. It refuses private, loopback and metadata addresses, also after a redirect. Before, it had no such check.
- Many workers on one key: a 429 answer no longer opens the circuit breaker, and it no longer ends a worker after two retries. The worker waits for `Retry-After`, or for a random time that grows, for up to 900 s (`payload.rate_limit_wait_seconds`). A cancel ends the wait within a second. The event `provider.waiting` shows a long wait.
- An inline job with many workers uses far less processor time for its state. The workers keep their database connections open while the job runs, and threads of one process take turns to write. With 50 workers on a test provider: 48 s of processor time before, 5 s now, and no more "database is locked".
- On macOS, a child in its own session ends with its command at the time limit also when it is a program of the system, such as `/bin/sleep`. macOS hides the environment of those programs, so the owner mark was not found. (Issue 343.)
- A key pool in which one key has a rate limit and the last key is rejected waits for the first key. Before, the worker failed. A task with `failover_models` goes to the next model at the first 429, and a 429 that means "no credit left" fails at once.
- A second thread that reads a file store during its first start no longer gets "no such table: projection_meta".
- An agentic worker that edits a file with Windows line ends keeps them. Before, one edit changed each line of the file. A file that is not UTF-8 is refused; before, its other characters were damaged.
- A Stop ends an agentic worker that waits for a model. One thread of the process looks once a second, with one read for each job, and closes the connections of the stopped workers. Before, a silent provider could hold a Stop until the timeout of the call. The lookup of a host name is the one part that cannot be cut.
- A stopped agentic worker counts as stopped, as a stopped CLI worker does. It has one receipt (`check: cancellation`) with the tokens of the calls that ended, and an editor keeps its patch. `usage_unknown_reason: last_call_stopped` says that the cost of the cut call is not known. Before, the task was `complete`, with a RISK about missing findings.
- When the output cap cuts a long report of an agentic worker, the first part stays, and the model sees it when it goes on. Before, only the last part was kept.
- Bedrock workers wait as long as the `Retry-After` of a 429 says. A key that the provider rejected is not tried again in the same call.
- The `openai` adapter reports an empty answer as `degraded`, not as `passed`.
- `request_cancellation` and `cut_task` do not fail on Windows while many workers write to the store. A stopped worker writes its receipt also when the store is busy. A caller that stops a busy job can use `store.session_job_ref(job_id)` in place of `job_ref`.
- A refused, dropped or cut connection to a provider counts as a network error, so the retry and the next model take over. Before, some of them ended the worker.
- With `allow_api_billing: false`, auto-routing uses a model of the plan also when only a paid model has the tag `tools`. Before, it found no model.

## v1.58.0 — 2026-12-27

**You can set how many inline workers run at once, and two faults at the time limit of a command are fixed.**

- `PUPPETMASTER_INLINE_WORKERS` sets how many workers of one job run at once in the worker mode `inline`. The default stays 8. Before, 8 was a fixed limit, and the ninth worker waited until another one ended.
- On Linux, a child that a command started in its own session ends with the command at the time limit or at a stop. Before, Puppetmaster looked for such children with a form of `ps` that Linux refuses, so they went on. It now reads `/proc`, so this works in a container with no `ps` too. (Issue 343.)
- `puppetmaster setup --verify-first-run` runs on Linux. Before, it ended with a traceback of the same `ps` call before it started Codex.
- A command or an agent program that ended while Puppetmaster was paused keeps its exit code and its output. Before, it could be recorded as a timeout when the pause went past its time limit. Python 3.15 on macOS showed this each time. (Issue 344.)

## v1.57.9 — 2026-12-26

**A Claude Code worker on the plan uses the plan sign-in.**

- A Claude Code run with `billing: "plan"` starts without `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and the cloud switches of the host environment, when the machine has a plan sign-in. Before, the program used that key first. The run then cost API money, or it failed when the host kept another kind of token under that name. A run with another billing keeps its environment.
- The verification artifact of a Claude Code worker has the final text of the worker in `last_message`, as a Codex worker has. Before, a host could read only the raw event stream.
- A run whose event stream was cut off is a failed run with no report. Before, an exit code of 0 made it a passed run, and the raw events were stored as its findings.
- A `~/.claude.json` or `settings.json` that is not UTF-8 text no longer stops a Claude Code run, and `CLAUDE_CODE_USE_BEDROCK` can be the JSON value `true` or `1` there.
- An event of Claude Code, Codex or Antigravity with the character U+2028, U+2029 or U+0085 in its text is read whole. Before, such a character in the final answer hid the result of the worker.
- A Bedrock model id with the prefix `global.` or `apac.` is a Bedrock id. Before, the id was not passed to Claude Code, and a pin of it was refused.

## v1.57.8 — 2026-12-25

**The event stream of the remote MCP server ends for the client too.**

- The remote MCP server ends a `GET /mcp` event stream after its time limit (300 s by default) and now closes the connection with it. Before, the server stopped its keepalives but left the connection open, so the client waited for data that never came and got no sign to connect again. One connection thread of the server stayed in use for each such client.
- A wrong token with a character outside ASCII gets the 401 answer. Before, the request ended with an error on the server and no answer. It never gave access.

## v1.57.7 — 2026-12-25

**A busy claims database does not cost a worker its finished work.**

- A worker that finished while the database of the file claims was locked for more than 2 s keeps its result. Before, the release of its claims raised `database is locked`, and the finished task became `failed`. Seen on Windows with three parallel workers. Now the release tries again for 10 s. After that the worker ends with its result, and a thread goes on with the release.
- A worker that starts at such a moment waits, up to `edit_admission_wait_seconds`. Before, it failed.
- No answer from the database is not a lost claim, and it does not stop the checks. A claim that another owner has is still a lost claim, and a worker now looks one last time at its end.
- The claims database gets far fewer writes. Each worker wrote to it about 1.5 times a second for each path, and each waiting worker locked it 20 times a second. The checks, the waits and the start of a worker now only read.
- A judge that gets no answer about live writers asks again. Before, it started its review. It also waits for live writers when one of its files is outside the workspace.

## v1.57.6 — 2026-12-25

**A job that is paused and continued runs each step once.**

- A paused and continued job runs each step once (issue 338, reported by albedoweb). Before, after Ctrl-Z, a stopped container or a laptop that slept, the lease of the running task was past its time. The supervisor took that as proof that the worker was dead and started the step again, while the first worker still ran it.
- A worker now holds a lock of the operating system for each task that it runs. A paused worker keeps this lock, and a dead one loses it at once. A task goes to another worker only when its lease is past its time and the lock is free. So a worker that was killed is replaced as fast as before.
- A pause of the supervisor does not count against the time limit of a worker. A worker that hangs still ends at its limit.
- `puppetmaster recover` names each task that it leaves alone because its worker is alive.
- A stop of a worker on the shared Codex host (`codex_host`) always reaches its turn. When the stop came in the moment before the turn had its id, Puppetmaster sent no interrupt, and the turn ran on until its time limit. A stop before the turn starts now starts no turn, and a host that does not answer the interrupt holds the worker for 10 s at most.
- `puppetmaster feed --limit 0` prints no rows. Before, it printed all of them.
- A crash can still make a step run again: a worker that dies in the middle of a command is replaced, and the command starts from its beginning. Make a command safe to repeat when that matters.

## v1.57.5 — 2026-12-24

**A CodeGraph command that a signal ends has only its own text on stderr.**

- On macOS and Linux, a CodeGraph command that a signal ends has only its own text on stderr. Since 1.57.4 the guard shell added a line of its own, such as `sh: line 10: 1887 Killed: 9 "$@"`. The end signal is the same as before.

## v1.57.4 — 2026-12-24

**A repository uses its own CodeGraph index only, no search outlives its owner, and parallel isolated jobs all start.**

- A repository uses its own CodeGraph index only. The `.codegraph/` folder can be in git with no index in it, and CodeGraph then takes the nearest index in a folder above. That can be the index of a whole projects folder: slow (30 s for each worker start with an index of 81 GB), about other code, and `codegraph index` would index that folder again. Such a repository now counts as not indexed. The index at the git root is still valid for a folder below it, a linked worktree inside its main checkout still uses the index of that checkout, and a folder outside git works as before.
- On macOS and Linux, a CodeGraph search ends when the process that asked for it is killed. Before, node was busy in the search, did not see that, and ran on.
- A CodeGraph index in a folder below the git root is not called stale because of the index files themselves or a change in another folder.
- After a repair of the native module of an old CodeGraph, the command runs again with the spelling that this version knows.
- An isolated worktree keeps its link to `node_modules` out of git also when a folder name has pattern characters (`a[1]`). Before, `git add -A` of a worker added the link. A last line with no newline in `.git/info/exclude` stays whole.
- Parallel jobs with `isolate: true` in one repository all start. `git worktree add` also reads the entries of the other worktrees, and it stopped at one that another git made at that moment ("failed to read .git/worktrees/.../commondir"), so that job did not start. Puppetmaster now waits a short time and tries again, five times at most.

## v1.57.3 — 2026-12-24

**A killed worker frees its command and its workspace at once, also while the supervisor waits for another worker.**

- The supervisor waited for one worker at a time and did not look at the others. A worker that was killed in that time still looked alive to it, so its command ran on and its workspace claim stayed. When the awaited worker queued for that same workspace, both waited until the hard cap (270 s for a 30 s command). The supervisor now looks at each worker two times a second: it stops the command of a dead one, fails its task, and the next worker gets the workspace (issue 332, reported by albedoweb).
- `timeout_seconds: 900.0` in a worker payload gives the supervisor a limit of 900 s, as it does for the adapter. Before, the supervisor ignored a number with a decimal point, used 90 s, and could stop a worker that still had time. `max_timeout_seconds` is read the same way.

## v1.57.2 — 2026-12-24

**Two failures of one task in the same second keep their order.**

- Two failures of one task in the same second keep their order. Artifact times have a resolution of one second, and the store listed the artifacts of a job by random id. So a fast fallback could read the old failure, review or session as the newest one. Artifacts are now listed in the order of their first save, from the row order of SQLite or the event log of the file store. The format of the store did not change.

## v1.57.1 — 2026-12-24

**`on_fail` works in a real job, and a killed worker leaves no command behind.**

- `on_fail: retry(n)` retries, and `on_fail: continue` lets the tasks behind the failed one run (issue 331, reported by albedoweb). Before, the job failed closed before the policy was applied, so a task with `retry(2)` started one time. The tasks behind a good retry or a `continue` now run too, in subprocess, inline and daemon mode.
- When a worker process is killed, its command ends with it (issue 332, reported by albedoweb). Each command that a worker starts has a small record in the job folder (its pid and start identity, and those of the worker). The supervisor stops the command and what it started when the worker ends badly, and `recover` does it when the supervisor is gone too. Only a process whose start identity matches is stopped, never process 0 or 1, a process group of Puppetmaster itself, or a tree that contains Puppetmaster. On Windows the job object of the worker does this.
- The task of a worker that is killed or out of time is `failed` with the exit code, not `running`. An `on_fail` edge covers it, so `retry(1)` starts it again.
- A timeout of the shell adapter ends the whole process tree, not only the first process, and a stop reaches a shell command at once.
- A job in which nothing succeeds is `failed`, also when some tasks were skipped by `on_fail: continue`. Before, it read `complete`.
- A task that failed on a sign-in or billing problem stays open for the fallback when a risk note comes after the failure. Before, the tasks behind it failed too.
- After a fallback started a task again, an old sign-in failure no longer counts for the new attempt. Before, the tasks behind a hard failure could wait for a fallback that does not come.
- A shell task with an empty command is refused with a clear error.
- macOS: Chrome for the browser tools does not open the "Keychain Not Found" dialog when the home folder has no keychain (a test or a container home).

## v1.57.0 — 2026-12-21

**New Anthropic, OpenAI and Google models join the registry by themselves, and the router uses the newest version.**

- Live model discovery (`puppetmaster/live_catalog.py`, `puppetmaster/model_family.py`). Before an auto-routed job, Puppetmaster reads models.dev (`https://models.dev/api.json`, public, no key) and `codex debug models` at most once each 6 hours, and adds what is new to the registry. A failed read keeps the last good list and waits one hour before it tries again. Before, each new model needed a hand edit or a new release of the curated lists.
- A new version of a family that a lane already has (`claude-opus-5-6` after `claude-opus-5-5`, `gemini-3.8-flash` after `gemini-3.7-flash`, `gpt-6.1-terra` after `gpt-5.6-terra`) copies the newest row of that family: capability, tags, billing, effort and other `payload_defaults`, enabled state and role cards. A disabled template gives a disabled row, so an owner switch (Fable) stays off.
- A new family that a lane does not have yet (Gemini 4 Argon, Neon, Carbon, Hydrogen, Helium) comes in when it has a one-word tier, a live price and a recent release date. Its rank is one point below the strongest proven model of any lane that does not cost more, so a proven model wins a tie until there is evidence.
- The router skips an older version when a newer version of the same family is also eligible on the same lane and has the same or a higher capability. Before, `claude-opus-5-6` at capability 100 lost the tie to `claude-opus-5-5` because the router keeps the first entry. This also changes rows that are already in a registry: for example `claude-code/opus-5` now gives way to `claude-code/opus-5-5`, and `claude-code/haiku-4-5` to `claude-code/haiku-5-5`. An allowlist, a cost cap or a fallback that removes the newer version keeps the older one. Marionette stamps an allowlist from its Models toggles, so a discovered row routes there only after the user turns it on.
- `puppetmaster models refresh [--dry-run] [--json]` reads the lists now. `PUPPETMASTER_MODEL_DISCOVERY=0` (or `PUPPETMASTER_AUTODISCOVER=0`) turns discovery off. `PUPPETMASTER_GENERATION_FILTER=0` turns the newer-version rule off.
- Discovery never changes or removes a row that is in the registry. New rows go to the end of the file under the registry lock, with the tag `discovered` and a note that names the source row.
- Agentic Claude workers add `/v1` to `ANTHROPIC_BASE_URL` when it is missing (`anthropic_driver_base_url`). The Anthropic SDK and Claude Code read that variable without `/v1`, and a Claude Code session exports `https://api.anthropic.com` to its child processes, so each agentic Claude worker called `/messages` and got HTTP 404. The Anthropic model list and MiniMax use the same rule.
- `models recommend` (older than this release, found by the release audit): `--stamp-scores` overwrites a capability only when its provenance is empty or `arena_pareto`, as its help says (before, it also overwrote `manual` and `community_baseline` scores); a protected score keeps its provenance; the `pareto` tags stay when effort is stamped, and the stamp keeps the other CLI flags in `extra_args`; provenance is stamped only with the score; with `--available`, only the rows that the list names get tags, a disabled or retired model is not the workhorse and does not disable its predecessor, and a row that is already disabled keeps its reason.
- The Anthropic model list follows `has_more` and `last_id` (it read only the first page of 20 models).
- CLI (older than this release, found by the release audit): each timeout option that kills a worker refuses 0 or less (`claude`, `cursor`, `codex`, `openai`, `hermes`, `antigravity`, `agentic`, `edit`, `prewalk`, `browser`, `prewalk --verify-timeout-seconds`, `repair-codegraph --rebuild-timeout-seconds`); before, 0 killed each worker at start. A `--launch-key` after `run`, `swarm` or `review` no longer hides one before the subcommand.
- Routing (older than this release, found by the release audit): when no adapter is healthy and the registry is kept as it is, the routing artifact no longer lists the chosen model, or any kept row, as rejected.
- `models refresh` exits 1 with "no live model list could be read" when every source fails; before, it said the registry was current. The `agentic` and `hermes` lane with provider `openai-codex` (Codex sign-in) reads the Codex list.
- Older than this release, found by the release audit: `keys --target` and `keys --workspace` before `status` or `set` are kept; a registry row refuses a price or an `output_token_multiplier` that is not finite (`nan`, `inf`) and a negative `context_window`, and each field must have its type (a bool is not a score or a price; a blank disable reason is no reason); `platform reviewer` and `review --adapter` take the nickname `agy`; an effort change keeps a flag that follows a bare `--effort`.
- Tests: `hermetic_env` replaces the live discovery readers, so a test that clears `os.environ` does not read models.dev or run `codex`.

## v1.56.3 — 2026-12-20

**A steer reaches the task it is for, also when a native Codex steer is refused, unanswered, or sent to many tasks.**

- The native Codex steer outcome reaches the steering ledger. `codex_session` calls the acknowledge callback as `(id, state, detail)`, but the callback from `native_steer_items` took `(state, detail)`, so the state arrived in the wrong slot and no accepted, refused or unanswered outcome was ever written: an accepted steer stayed PENDING with no `steer.accepted_native` event. One callback shape now, and the `TypeError` fallback is gone. Live on Codex CLI 0.160.0: the ledger row is `applied` / `accepted_native`. Found by the release audit.
- A native Codex steer (`native_steer`) that the app-server refuses, or that has no reply when the turn ends, goes to a successor task with the steer text, and the event `steer.queued_for_successor` names the cause (`native`: `failed` or `unanswered`). Before, the ledger marked the steer processed before it was sent, and only an accepted reply wrote an outcome, so such a steer was lost with no event. Live on Codex CLI 0.160.0: a steer sent after the final message was still accepted in 3 of 3 runs, so the window is small. Idea from omnigent-ai/omnigent (accepted, refused and ambiguous delivery of a live message), Apache-2.0; code ours.
- A steer replaces only an older steer for the same task. Before, any newer pending steer in the job replaced each older one, so `puppetmaster broadcast` with two or more live tasks delivered the message to one task at most, and the record-only broadcast entry then replaced that one too (all adapters). An interrupt follows the same rule, and an expired command replaces nothing. The native Codex path records a replaced steer as superseded; before, it left the row pending, and after the newer steer was applied the older text was sent too. Found by the release audit; older than the change.
- A job-wide steer (no task id) that comes after a task's output now reaches a successor task. Before, it got no parent task, so no successor started and the steer was lost. A drain no longer writes a `steer.skip` event for a steer that is already in flight. Found by the release audit; older than the change.
- The Codex app-server session tells a steer reply from a `thread/start` or `turn/start` reply by the request kind, not by the steering id. Before, a refused steer whose id was `turn`, `thread` or empty failed the whole run. Generated ids never take those values; found by the release audit.
- Release audit: five rounds (the change, then each fix) with 1, 1, 1, 2 and 0 confirmed bugs, all closed, 0 waived, about $5.58 API-equivalent on the Claude plan. Two claims were real but not reachable: a newer expired steer replaced an older one (closed), and `drain_pending` would read a `respond_input` entry with text as a steer (no caller writes one).

## v1.56.2 — 2026-12-19

**The Claude plan hold cannot lock all Claude workers with a bad reset time.**

- On 2026-12-18 at 12:32 PM, a scratch script of an audit reviewer ran the adapter finish step with a fake `rate_limit_event` (`rejected`, reset 1800000000, four weeks ahead). That step wrote a hold for the real sign-in into `~/.puppetmaster/rate_limits.sqlite3`. Each Claude Code worker then failed at once, and no worker could run to clear the hold.
- A reset more than 8 days ahead starts no hold. The longest Claude plan window is 7 days. A stored hold with such a reset is ignored.
- While a hold stands, one worker starts each 10 minutes to test it. If it finishes, the hold clears. If the window refuses it, the hold stays. The hold text says so.
- Scripts that call the adapter finish step must set `PUPPETMASTER_RATE_LIMIT_PATH` to a scratch file, or run with `PUPPETMASTER_RATE_LIMIT_HARVEST=0`. hpflow 0.11.2 does this for its workers.
- The probe claim is a compare-and-set (`RateLimitStore.claim`): two workers that read the same hold at the same moment get one probe.
- Release audit: two rounds (the change, then the probe claim), 0 confirmed bugs, 1 claim real but not reachable (`claim` with `now` equal to the old time; the only caller claims after 600 s). 0 waived, about $0.36 API-equivalent on the Claude plan.

## v1.56.1 — 2026-12-18

**The `shell-startup-secrets` check asks the user's shell what it exports.**

- The doctor runs `$SHELL -c` and `$SHELL -l -i -c` in a clean env and reads the names that the shell exports (the child prints names only, so no value leaves it). Before, a text scan of the startup files also named a variable that a file only sets (`GH_TOKEN=x` with no export, or after `setopt no_allexport`), and named an export behind a test that is false. The scan is deleted. A shell that does not answer in 10 s gives a warning with the reason, not a hang. With no POSIX shell (Windows) the check is skipped.
- This closes the set-only warning that v1.56.0 shipped as a waiver.
- Release audit: two rounds with 3 and 0 confirmed bugs (a failed every-shell probe showed a secret as login-only, a non-zero exit read as no secrets, printed text read as a name). 3 closed, 0 waived, about $1.9 API-equivalent on the Claude plan.

## v1.56.0 — 2026-12-18

**A worker agent gets only the secrets its own CLI signs in with, and a spent Claude plan window stops new Claude Code workers until its reset.**

- A worker agent gets only the secrets its own CLI signs in with. Before, each worker had the whole env of Puppetmaster, and a model-written command could read each token in it (`printenv`, a log, a request to a host). Now each variable with the name of a secret stays out of the worker env, except the sign-in variables of its CLI. `PUPPETMASTER_WORKER_ENV_PASS` passes named variables (a comma list of names or patterns; `*` passes all). One function (`puppetmaster/worker_env.py`) gives the env at each place that starts an agent: the streamed CLI launch, the Codex app-server, the shared Codex host and its threads, and the agentic shell tool. A test fails when a new place starts a process without it. A shell startup file can export a secret again: Codex gets the names in `shell_environment_policy.exclude` (merged with the exclude of the user, and Codex applies it to its shell snapshot too), and Claude Code unsets them through `CLAUDE_ENV_FILE` (a file that the caller set runs first). The dispatch receipt lists the withheld names (`env_withheld`), and a `not_authenticated` failure names them with the fix (`env_hint`). New doctor checks `worker-env` and `shell-startup-secrets`. Live on this Mac with the real CLIs: a variable set only in the launch env did not reach either worker; with the fix, the Claude Code command shell had no secret-named variable, and the Codex command shell had only the one that `~/.zshenv` exports (each zsh reads that file; the doctor names it). Peers: the Codex default name filter ships off, and the Claude Code subprocess scrub removes only Anthropic and cloud credentials.
- Claude plan hold. When a Claude Code run fails because the plan window of its sign-in is spent, and the `rate_limit_event` gives a reset time, the adapter records a hold in the user-global quota store (`~/.puppetmaster/rate_limits.sqlite3`). Until that reset, a new Claude Code worker on the same sign-in does not start its CLI: it fails at once with `billing_or_quota`, the reset time and "No worker started", so cross-adapter recovery runs. Before, each queued worker started a CLI that failed the same way (2026-12-08: 38 workers in 76 s). The hold key is one for each account (a hash of the account file path and the account id), so `claude auth login` to another account is not held. Only the structured `rejected` status of a failed run starts a hold, not error text. A plan-billed run that finishes clears it. A task with `billing: "api"` does not use the plan window, so it is not held and does not clear a hold. `PUPPETMASTER_RATE_LIMIT_ADMISSION=0` turns the hold off. Idea from the quota hold of Gas Town and the global quota breaker of ruflo (both MIT); code ours.
- Codex app-server and host runs: the task approval policy reaches the thread, a failed or interrupted turn is a failure (it was reported as completed), and an error that the server retries does not end the turn. A failed prepare step releases the Codex thread lease.
- The PATCH payload lists each untracked file by its own path (`git ls-files --others -z`). Before, a file in a new folder showed as `newdir/` and a name with a space was quoted, so neither matched the changed paths.
- A dispatch receipt is built before its claim: a prompt with a lone surrogate gave an empty receipt that blocked the next one.
- The `shell-startup-secrets` check reads no shell grammar. It names each secret-named variable that a startup file assigns or names after `export`, `typeset` or `declare`, so a variable that a file only sets gives a warning too. A shell parser missed an export after a quote, a continued line, `set -o allexport` or a separator in a value.
- Antigravity workers keep `GEMINI_API_KEY`, and the ADC file only with `AGY_ADC_AUTH`. fx workers keep only their Vercel AI Gateway sign-in (fx reads no other provider key).
- Release audit: five rounds (the change, then each fix) with 14, 9, 4, 1 and 0 confirmed bugs. 26 closed by a fix with a test that fails before it, 2 waived by the owner (the fx keys and the set-only warning above, both by design). About $20.8 API-equivalent on the Claude plan.

## v1.55.0 — 2026-12-14

**A flow run gives one page to review and sign: decisions, patterns, gaps, and a sign-off bound to the diff.**

- A swarm can write code faster than a person can review it. This release makes the result of a flow run quicker to read. The tools do not replace the checks. `docs/FLOWS.md` ("Make the result quick to review") has the details.
- Decision record. With `decisions: true` in `defaults` or on one agent node, each build agent reports the choices that its task did not specify, in a `DECISIONS:` JSON block before its verdict: choice, alternatives, reason, revert, scope (`local`, `interface`, `external`), files. The runtime records a missing block and each file that a decision names but the worker did not change. `puppetmaster flow decisions <run_id>` and MCP `puppetmaster_flow` `action: "decisions"` list them, widest scope first. Off by default. A graph without it sends the same task text as before.
- Pattern collapse. `puppetmaster collapse` groups the hunks of a diff that apply one exact substitution. You read the substitution once, three samples, and each deviation. For a pattern that replaces one name, a whole-word search of the repository lists each place that still has the old name. New files that git does not ignore are in the diff.
- Review page. `puppetmaster flow review <run_id>` writes `review.md` and `review.json` beside the run record, from the run record, the checkout and git. No model writes it. Sections: not verified (each gap that the runtime can see), read first (the changed files in the order to read them, with the reason for each), decisions, deviations, patterns, evidence (each node, and the command to run a check again). MCP: `action: "review"`.
- Run base. A top run records its base commit and the files that had changes before it started. A follow-up run keeps the base of the first run when there was no commit between them, so its page shows the full change.
- Sign-off. `puppetmaster flow signoff <run_id> approve|reject [--note]` writes `signoff.json` with the login, the time and the digest of the diff. It is refused when the checkout does not have the content of the page. A later change shows the sign-off as not current. The MCP tool has no sign-off action, and a worker process is refused.
- A long worker reply: the decision block is read from the capture of the full reply when the receipt keeps only its end.
- Installed rules: a new line "Make it quick to review" tells the pilot to set `decisions: true` and to give the review page to the person.
- Older faults that the audit found and this release corrects: `puppetmaster watch` stops at each terminal status (it ran to the last tick on a cancelled or stalled job). `puppetmaster finalize` does not complete a cancelled job. A `finish` value that is not text is a validation problem (it raised `TypeError`). When two receipts of one task have the same time and rank, the receipt stored last counts. On a retry of a parallel node, a branch that an earlier attempt settled adds no usage again. Feedback that names `data.py` does not select the map item or branch that owns `a.py`.
- Audit gate (`hpf` 0.10.0, every function reviewed, `--max-lines 3200`): seven audits (76, 24, 15, 7, 4, 3, 1 functions), 50 confirmed (24, 12, 5, 6, 2, 1, 0; 6 of them in older code), 50 closed, 0 waived, about $38 API-equivalent on the plan. Most faults were edge cases of text parsing: diff headers, line breaks, Markdown and git output. Each fix has a test in `tests/test_hpfix_review_1_55.py` that fails on the old code.

## v1.54.0 — 2026-12-12

**`puppetmaster bakeoff`: a blind A/B bake-off of two arms with a fixed rule.**

- Our A/B studies had no fixed rule for when a result is "ahead". `bakeoff pairs <dir>` writes blind judge folders with neutral names from `<dir>/arms/<arm>/<brief>/`. Each pair is written two times, with A and B swapped. It adds an identical control pair (the judge must say tie) and two planted-bad control pairs (the judge must pick the good side).
- A leak scan refuses a judge folder whose file names or text hold an arm name, and names the file and the line.
- The folder-to-arm map goes to `key.json`. The command prints its SHA-256 before any judge starts and writes it to `seal.txt`.
- `bakeoff score <dir>` refuses a key whose hash changed. A pair is decisive only when both orders pick the same arm. A verdict whose `why` names an arm or whose `sealed` value does not match is void. A failed control or a missing verdict withholds the result.
- Exact two-sided sign test (stdlib). The word is "ahead" or "behind" only with at least 6 decisive pairs and p < 0.05. Else it is "not shown", with each reason. Failed runs, ties and flips stay in the count. Output: `report.json`, `report.md`. Exit code 2 when the word is not shown.
- The module starts no judge. `docs/BAKEOFF.md` tells how to run one fresh worker or flow agent node for each folder, with no path to `key.json`.
- Idea from DeadInternetStudios/100x-engineer-skill, MIT; code ours. It is not `flow compare`, which compares flow paths and cost.
- The leak scan reads a `verdict.json` in an arm folder (only the judge's own verdict in the folder root is skipped), reads UTF-16 and UTF-32 text by byte order mark, and counts lines at newlines only. A pipe in a brief name stays in one cell of the `report.md` table.
- Audit gate (`hpf`, every function reviewed, `_main` and `build_parser` with `--max-lines 3200`): three audits (20, 3, 2 functions), 4 confirmed, 4 closed, 0 waived, about $6 API-equivalent on the plan. Each fix has a test that fails on the old code.

## v1.53.4 — 2026-12-10

**A Claude worker that the plan limit refused moves to another adapter, and the alert gives the reset time.**

- On a plan sign-in, Claude Code sends a `rate_limit_event` in `stream-json` output on each turn: the window type (`five_hour`, `seven_day`), its status (`allowed`, `allowed_warning`, `rejected`), its reset time and the used share. Puppetmaster read none of it. A run that the weekly window refused was `rate_limit` from its text, so the router moved the task to another Claude model on the same spent sign-in, and the provider circuit waited 30 s. On 2026-12-08, 38 workers failed in 76 s that way.
- Each Claude worker run now uses `stream-json`. Before, read-only runs used `json`, which has no `rate_limit_event`. An explicit `output_format` in the payload still wins.
- The worker receipt records the last event as `rate_limit` (`status`, `window`, `resets_at`, `utilization`). A field of the wrong type, a value that is not finite, an integer too long for a float, and a reset time after the year 9999 are dropped.
- A failed run with status `rejected` is `billing_or_quota`, so the task moves to another adapter. The alert (`provider_body`) names the window, the reset time in UTC, and the `claude auth login` hint for a CLI that kept the old sign-in after an account switch.
- Probed live with Claude Code 2.1.337: a read-only worker recorded `{status: allowed, window: seven_day, utilization: 0.43}`.
- Audit gate (`hpf`): two audits (5 functions, then 1). The first confirmed 1 bug in the new code (`OverflowError` for an integer like `10**400`), closed in `55a35f9c` with a test that fails on the old code. 1 confirmed, 1 closed, 0 waived, about $0.43 API-equivalent on the plan.
- Idea source: the Claude driver of GoyalIshaan/one_piece (MIT), which reads the same event. Code is ours.

## v1.53.3 — 2026-12-07

**The `puppetmaster-learn` Hermes plugin is version 0.2.2.**

- The plugin code did not change in this release. v1.53.2 changed how the plugin finds the Puppetmaster CLI: its fallback reads both forms of the MCP entry and starts the CLI without the session folder on `sys.path`. The plugin version stayed 0.2.1 there. It is now 0.2.2 (`puppetmaster/hermes_plugin/puppetmaster-learn/plugin.yaml`), so the copy that `install-hermes-mcp` writes and the copy that the Hermes catalog pins have one version label for one code state.
- Hermes catalog. The pin update is NousResearch/hermes-agent#165658 (commit `f7b1332a`). Until it merges, a catalog install has the 0.2.1 code. With an MCP entry in the new form and no `puppetmaster` executable on `PATH`, that code finds no CLI and writes no skill candidate. Before the merge, put `puppetmaster` on the `PATH` of Hermes: the first lookup of the plugin is the executable on `PATH`.

## v1.53.2 — 2026-12-07

**A file in a user repository cannot load as a module in a command that a host starts.**

- Host commands. v1.53.1 corrected the Python children that Puppetmaster starts. It did not change the commands that `install-*` and `install-hooks` write into a host file: the MCP server entry (`-m puppetmaster.mcp_server`) and the hook commands (`-m puppetmaster.claim_hook`, `-m puppetmaster invocation-gate`). The host starts them with the project as the cwd, and `python -m` puts the cwd first on `sys.path`. A repository `json.py` or `puppetmaster/` folder then ran in place of the real module. The new form is `python -c "<start code>" <module> <args>`. The start code removes the cwd entry and then runs the module (`child_python.host_module_args`). It adds no path entry, so a host file holds no path other than the interpreter.
- Sites: the Cursor, Codex, Claude Code, Hermes, Pi and OMP MCP entries, the MCP entry of the keys wizard, the handshake probe, the default entry of the Pi extension, and the hook commands of each host. The hook start code has no character that a POSIX shell, cmd.exe or PowerShell expands inside double quotes.
- Migration. Each installer writes the new form over an old entry and keeps the other fields (`env`, timeouts). An uninstall removes both forms. `doctor` has the new check `host-command-cwd`: it gives a warning with the file and the command to run for each MCP entry or hook command that still starts with `python -m`. Run `puppetmaster install-<host>-mcp` and `puppetmaster install-hooks` (with `--global` for a user-level install) one time after the update. The interpreter of an entry must have the package installed. A source checkout with no install started from its own folder before, because the cwd was on the module path. It does not start now, and the handshake of the installer shows the import error.
- The `puppetmaster-learn` Hermes fallback reads both forms of the MCP entry. The Hermes catalog pin must move to deliver the plugin change.
- Test `tests/test_host_command_cwd.py`: each written command runs in a folder with a hostile `json.py` and `puppetmaster/`. The old form runs the workspace module there, and the new form does not.
- OpenCode Go: a `subq-` model uses the Responses endpoint (`opencode_go._OPENAI_RESPONSES_PREFIXES`). A worker on `agentic/subq-savant-1.4-free` failed with `http_status:400` on its second request: on chat/completions the Go relay gives each tool result an `output` that the model server refuses (`input/N/output: must be string`). The first request passed, and the model id was correct. Probed live: the same worker gives its report on `/responses`.
- Hook commands quote the interpreter path. A path with only letters, digits and `_@%+:,./~-` stays bare. Each other path gets double quotes, with a backslash before `"`, `$` and a backtick. Before, only a space gave quotes, so a path with `(`, `&` or `;` broke the hook command.
- An installer does not write over a host file that it cannot merge. A file that does not hold a JSON object, a hook file whose `hooks` are not an object of lists, and a file that cannot be read as UTF-8 text give an error result, and the file stays as it is. Before, some of these files lost the content of the user, and a file that is not UTF-8 stopped the command with a traceback. A file that starts with a UTF-8 byte order mark is read. An empty file is a missing file.
- Hooks of the user. A hook group that holds a command of the user and our command keeps the command of the user on install and on removal. Before, the whole group went. A removal keeps an event that holds no entry of ours and does not write the file again.
- `doctor`. The `agent-rules` check counts a Codex or Claude Code MCP entry as a registered host, and it counts a Cursor `mcp.json` only when the file has a Puppetmaster entry. It expands `~` in `CODEX_HOME`. It reads the Codex MCP table with the TOML statement reader (`codex_home.table_keys`, `codex_home.array_strings`): a quoted key, spaces in the header, a key with dots, an inline table and an `args` array of more than one line are found, and a line in a multi-line string is not a table.
- Audit gate (`hpf`): six audits of the change and of its fixes (19, 11, 19, 14, 13 and 2 functions). They confirmed 4, 9, 9, 1, 1 and 0 bugs: 24 confirmed, 24 closed, 0 waived. About half of the confirmed bugs are older than the change. Each fix has a test in `tests/test_hpfix_host_files_1_53_2.py` that fails on the old code.
- Not changed: a command in the rules, the skill and the help text that a person or an agent copies (`python -m puppetmaster codegraph ...`). The Codex wrapper script (its `sys.path[0]` is the folder of the wrapper, not the cwd).

## v1.53.1 — 2026-12-07

**A file in a user repository cannot load as a module in a Puppetmaster child.**

- Child starts. `python -m` puts the cwd first on `sys.path`. Puppetmaster started its own Python children with a user repository or worktree as the cwd: the flow walker, the worker runtime, the detached swarm, the CodeGraph indexer, the MCP CLI calls and the dashboard. A repository `json.py` or `puppetmaster/` folder then ran in place of the real module. Probe before the fix: `mcp_server.run_cli(["jobs"])` in a folder with a `json.py` that raises gave return code 1 and `workspace json.py ran`. The new `puppetmaster/child_python.py` (`module_argv`) starts the module through `-c` code that removes the cwd entry first. It puts the package root on the path only when no path entry has the same real path (an uninstalled checkout). `-P` needs Python 3.11, and the floor is 3.9.
- The doctor hook interpreter probe (`-c import puppetmaster`) and the `puppetmaster-learn` Hermes fallback remove the cwd entry the same way. The Hermes catalog pin must move to deliver the plugin change.
- Not changed: the MCP server entries and hook commands that `install-*` and `install-hooks` write (`-m puppetmaster.mcp_server`, `-m puppetmaster.claim_hook`, `-m puppetmaster invocation-gate`). The host starts them, usually with the project as the cwd, so they have the same hazard. A change needs a migration of installed entries. Also not changed: `setup_verification` (its own temporary folder, where an uninstalled checkout must fail), the read helper (`-I -S` already), and `self-update` (`-m pip`, printed for the user).
- Test `tests/test_child_python.py`: each changed child start runs in a folder with a hostile `json.py` and `puppetmaster/`. Five call-site tests fail on v1.53.0. A source guard fails when a `[sys.executable, ..., "-m", ...]` list comes back.

Release audit (`hpf audit` on `v1.53.0..043a5799`: 9 functions, 2 confirmed bugs, both older than the change, $1.85 API-equivalent on the Claude plan). Both are fixed, each with a test:

- `codegraph._spawn_codegraph_autosync` passed a relative cwd as the child cwd and as the runner target, so the runner looked for `<cwd>/<cwd>`. It now resolves the path once.
- The `puppetmaster-learn` fallback accepted only `["-m", "puppetmaster"]`, but `puppetmaster setup` writes `["-m", "puppetmaster.mcp_server"]` for Hermes, so the fallback gave None. It now accepts any `puppetmaster` module.

The audit of these fixes (`a2776f20`: $0.65) confirmed one more older bug, fixed with a test:

- `codegraph._spawn_codegraph_autosync` made the lock directory outside its `try` block, so an unusable directory raised out of `maybe_autosync_codegraph`, which promises that it never raises. It now gives an error result.

The audit of that fix (`ca289998`: $0.10) confirmed 0 bugs. `hpf gate` passes on the release commit for all rounds: 3 confirmed, 3 closed, 0 waived, $2.60 API-equivalent in total.

## v1.53.0 — 2026-11-20

**Flow runs write an event log with lineage and gate approval records. New CLI
actions read the log, check it against a published schema, and compare runs.**
No worker, judge or pilot prompt changes.

- Flow event log. Each run writes `events.jsonl` next to `run.json`: `run.started`, one `step` for each node visit, `gate.waiting` and `run.finished`. Each event names its parent event. A step records the edge that led to it (`via`: from node, `when`, edge index), so a repair step points back at the failed check. A map step lists its item runs (`children`); an item run names its parent run, node and key. Events have deterministic keys: the walker appends only missing keys, so a walker that dies between a save and an append fills the gap later and writes no event two times. A torn last line is cut before the next append. A failed append is logged and never fails the walk.
- Gate approval record. A gate answer stores who answered (`cli:<login>` or `mcp:<login>`), when, the options and the SHA-256 digest of the question text. It is in the gate step of `run.json` and in the event log. The pilot summary leaves out the who and when.
- `puppetmaster flow events <run> [--since] [--follow] [--timeout] [--children]`: a read-only tap that prints the log as JSON lines. It reads the log file and `run.json` only, never the job store.
- `puppetmaster flow schema` prints the JSON Schema of an event (`puppetmaster/schemas/flow-event.v1.json`, shipped in the wheel). `puppetmaster flow check-events <file|run>` checks a log against it. The checker reads the schema file, so the two cannot drift.
- `puppetmaster flow compare <base> <run>...`: graph digest match, path shape score (`1 - edit distance / longer path`), revisits, visit change for each node, usage and wall-time ratios. It reads run records only.

Cost:

- No worker, judge or pilot prompt changes. The prompt builders read node outputs and results, not the new step fields (`via`, `children`, `approval`), and `run_summary` keeps its key allowlist. The new CLI actions are not in the MCP tool schema.
- Measured on this Mac (201-step scripted walk, median of 5): 0.26 ms for each step, about 480 bytes of log for each step.

Other fixes:

- Read helper (`readonly.connect`): a WAL cohort that closes during a helper open is contention, not a changed source. Each store call closes its own connection, and the last close deletes the `-wal`/`-shm` pair. A helper that saw the pair in its first stamps and took its lock after the close reported `source changed` with `launch_topology_change`, and the read failed (`ReadUnavailable`, seen on macOS CI in `test_stop_receipt`). Ordinary and reuse reads now retry it after 10 ms, like live sidecars. A changed main file still fails. Stress on this Mac: 18 failures in 9,000 reads before, 0 after; 4 in 30,000 before, 0 after.
- Test `test_the_judge_waits_for_a_live_writer`: the writer releases its claim after the judge records its wait, not after a fixed 0.4 s (a slow Windows runner started the judge after the release).

Release audit (`hpf audit` on `v1.52.1..de4ed0ac`: 20 functions, 11 confirmed bugs, $4.34 API-equivalent on the Claude plan). All 11 are fixed, each with a test in `tests/test_hpfix_flow_1_53.py` that fails before the fix:

- `flow events --children` follows nested maps (it printed one level only).
- `flow check-events`: a boolean is not the integer 1 (`"v": true` passed). The schema gives `v` the type `integer`.
- Edge conditions: only plain decimal text compares as a number. `float()` also read `nan` (so `state.v = nan` was false for the text `nan`) and `1_0` (equal to 10).
- A run that ends at a node with no edges is `failed` when an earlier work node failed and an `always` edge carried the run on (it ended `done`, so the failure was hidden). A failure that a conditional edge routed (a `fail` edge to a fallback) is still handled, and the last node's own verdict is still its result.
- `flow resume --restart` on an `interrupted` run applies `--extra-steps` and `--reset-loops` (they were ignored). Its in-flight jobs are still adopted.
- `flow run --continue X --worker-mode M` uses `M` (the continued run's mode won). With no `--worker-mode`, the continued run's mode applies.
- `flow` with `-` and bad JSON on stdin, or an unreadable `--input-file`, exits 2 with `error: ...`. `validate`, `save` and `run` with no graph raise a usage error (MCP gave a bare `'graph'`).
- Smaller faults the audit found real but not reachable, in the new code: a usage value of NaN or infinity is dropped from an event, a log line with a bad `seq` is skipped, a timestamp with no offset counts as UTC in `flow compare`, and `check-events` splits lines on newline only.

## v1.52.1 — 2026-11-19

**The lean Codex home reads `config.toml` as TOML statements, and four smaller fixes.**
The Hard Proof audit ladder and the release audit gate (`hpf gate`) found these
faults. Each one has a repro and a test.

- Lean Codex home, `config.toml` filter (`codex_home.lean_config`): the filter
  read the file line by line with a pattern. It now reads TOML statements. A
  bracket in a string or in a comment is not structure. A table header inside a
  multi-line string is text. A dropped table (`mcp_servers`, `plugins`,
  `marketplaces`, `memories`, `hooks`) goes in each form: a header, a header
  with a quoted key (`["mcp_servers".x]`), a key with dots
  (`mcp_servers.x.command = "c"`) and an inline table (`mcp_servers = {...}`).
  A table with a longer name (`[mcp_servers-old]`) stays. Before, it was
  dropped. A top-level `notify` after an array with nested arrays is dropped.
  Before, it stayed. A check against a TOML parser on 101,000 generated files
  showed no difference. The earlier filter gave a different result for 79% of
  the same files.
- Lean Codex home, byte order mark: a `config.toml` that starts with a byte
  order mark kept its first statement (a `notify` key or a dropped table), and
  an unpinned Codex worker did not get the `model` of its first line. Codex
  reads such a file (probed with Codex 0.160.0), so Puppetmaster now reads it
  too.
- Model of an unpinned Codex worker (`codex_home.configured_model`): the
  reader used the same line pattern. It now reads TOML statements too. A model
  in single quotes (`model = 'gpt-6.1-sol'`) or with a quoted key is read.
  Before, the worker got no model. A `model = "..."` line inside a multi-line
  string is text. Before, it was the model of the worker. An array with nested
  arrays before the `model` key does not end the search. The release audit
  gate found these three faults.
- Lean Codex home, `AGENTS.md`: when the user removes `~/.codex/AGENTS.md`,
  the copy in the worker home goes too. Before, each later Codex worker kept
  the removed rules. The release audit gate found this fault.
- Lean Claude Code profile: a user `settings.json` that starts with a byte
  order mark did not parse, so the worker got no `--settings` file and lost
  the environment block, the permission rules and the hooks of the user.
  Claude Code reads such a file (probed with Claude Code 2.1.316), so
  Puppetmaster now reads it too.
- `puppetmaster models sync --apply` on a registry in a folder that is not
  writable showed a traceback (`PermissionError`). It now prints
  `error: ...` and gives exit code 1.
- CodeGraph command interrupt (`codegraph._run_cli`): after an interrupt
  (Ctrl-C) the command and its process group were ended, but nobody waited for
  the command and its pipes stayed open. The call now waits for the ended
  command and closes the pipes.

## v1.52.0 — 2026-11-19

**Claude Code workers start with a lean profile: the project, not the person.**
Claude Code loads the personal memory files of the user (`~/.claude/CLAUDE.md`,
`~/.claude/rules/`), the skills of the user and the MCP servers of the user
into each session. A worker paid for that context on each start. On the
measured machine it was 75,000 of 108,700 start tokens, and three MCP servers
started for each worker.

- Each Claude Code worker now starts with `--setting-sources project,local`,
  `--settings <user settings.json>` and `--strict-mcp-config`. The worker reads
  the `CLAUDE.md` and the settings of the repository. The environment block,
  the credential helpers, the permission rules and the hooks of the user
  settings file stay active. No MCP server starts for the worker.
- Measured (Claude Code 2.1.316): the context of a worker start went from
  108,700 to 33,500 tokens. One small edit task had an API-equivalent cost of
  $0.362 before and $0.049 after, with the same tool calls and the same result.
  A session of a lean worker resumes with the lean profile.
- Changes that you can see: a convention that is only in your personal memory
  files does not reach a worker (put it in the `CLAUDE.md` of the repository).
  A value in your `settings.json` has priority over the same key in a project
  settings file. A worker has no MCP tools unless `payload.extra_args` names a
  server with `--mcp-config`.
- To turn the profile off: `PUPPETMASTER_CLAUDE_LEAN=0` for all workers, or
  `payload.lean_profile: false` for one task. An argument in
  `payload.extra_args` wins over the profile.
- The verification artifact of a lean worker has `profile:lean` in its
  evidence. A settings file that is not a JSON object is not passed, because
  the CLI stops on such a file.
- The path of the settings file is absolute. A relative `CLAUDE_CONFIG_DIR` is
  read from the directory of the worker, where the CLI of the worker reads it.
  The text `false`, `0`, `off` or `no` in `payload.lean_profile` turns the
  profile off, the same as in the environment variable. The release audit
  gate found these two faults before the release.
- A payload with `permission_mode: null` is now the same as a payload with no
  `permission_mode`. Before, the adapter sent the text `None` to the CLI and a
  `read_only` task was not read-only. No caller sent that value.
- Docs: `docs/ADAPTERS.md`, section `claude-code`.

## v1.51.4 — 2026-11-18

**`models sync --apply` no longer changes auto-routing, and seven smaller fixes.**
The release audit gate (`hpf gate`) and a second review found these faults in
v1.51.3. Each one has a repro and a test.

- Auto-routing after `models sync --apply`: the notes of v1.51.0 said that a
  default `--apply` does not change auto-routing. It did. The prior-generation
  filter read each row of the registry as present, so a new row with
  `enabled: false` removed an enabled older row of the same lane (for example
  `gpt-5` when a disabled `gpt-5.6` row was added), and a task could have no
  eligible model. `pareto_recommend.filter_prior_generation` now counts only
  an entry that routing can use. A disabled or retired entry is not a
  successor.
- Pin error, registry file absent: the error said that the starter entry is
  absent and named `models sync`, which refuses a missing registry. It now
  says that no registry file is at the path and names `models init`.
- Pin error, registry that is not the default one: each command in the advice
  now has `--registry-path <path>`. Before, the advice acted on the default
  registry and the pin failed again.
- Pin error, entry on an adapter that the platform lock disables: the advice
  names `puppetmaster platform enable <adapter>` first. Before, it named only
  `models set ... enabled=true`, which made an enabled entry on a locked
  adapter, and the task then failed at the platform lock.
- `puppetmaster models set <id> effort=<level>` keeps the other `extra_args`
  of the entry. Before, the effort flags replaced the whole list.
- CodeGraph drift check (`_porcelain_path`): a path that git prints in quotes
  (a name with non-ASCII bytes, a quote, a backslash or a tab) is decoded, and
  a rename with ` -> ` inside a quoted source name gives the destination.
  Before, such a file was counted as changed on each check.
- `PUPPETMASTER_CODEGRAPH_NO_NPX=1` turns off only the `npx` fallback. With
  `npm` present, the one-time global install still runs. Before, the function
  returned at once and each CodeGraph command reported that CodeGraph is
  missing.
- Flow shell nodes: a stop or a timeout of a shell node also ends a child
  that leads its own session, such as a `puppetmaster codegraph` command
  (`flow._kill_tree` reads the process tree before the group kill).
- Second round: the audit gate ran on these fixes before the release and
  confirmed three more faults, which are corrected here. A registry path in
  the advice is quoted for a shell. A file name with a space at its start or
  its end keeps the space in the drift check. With `npx` off, a second caller
  of the CodeGraph setup waits for the install of the first caller, so it
  does not report that CodeGraph is missing.
- Tests: `tests/test_hpfix_release_gate_leads.py`,
  `tests/test_hpfix_puppetmaster_cli_commands_models.py`,
  `tests/test_hpfix_puppetmaster_codegraph.py`.

## v1.51.3 — 2026-11-18

**Usage counts and the Codex session lookup accept bad stored values.**
No caller reaches these faults today. They came from two audits: the audit of
the proof conflicts of the Hard Proof study, and the first run of the release
audit gate (`hpf`) on the range v1.51.2 to `dev`. That gate run had 7 changed
functions, 9 findings with a repro, and no confirmed bug.

- `select_usage_records` and `usage_record_score` in `puppetmaster/usage.py`:
  a token field with text that is not a number raised `ValueError`, and an
  infinite value raised `OverflowError`. One such artifact stopped the cost
  selection for the job. `_count` gives 0 for text, for an infinite value and
  for a negative value. `_billable_presence` reports such a field as unknown,
  as before.
- `usage_record_score`: a result with spaces at its ends, such as
  `" Failed "`, did not count as failed. The result is stripped before the
  compare.
- `codex_home.rollout_file` (new; used by `home_for_session` and
  `codex_rollout.rollout_path`): the lookup of a Codex session file used the
  glob `rollout-*-<id>.jsonl`. It accepted an id that is only the end of a
  different session id, and it read glob characters in the id as a pattern.
  The lookup accepts only `rollout-<timestamp>-<id>.jsonl` for exactly that
  id.
- `api_discovery.catalog_to_specs`: the docstring is correct now. An existing
  entry with a known billing keeps its own billing, and a same-named entry on
  a sibling adapter gives capability and context, not price. No code change.
- Tests: `tests/test_hpfix_conflict_audit.py`.

## v1.51.2 — 2026-11-18

**28 bug fixes from an audit of small functions.**
An agent review looked at one function at a time and gave a runnable repro for
each finding. A finding became a fix only after these steps: the repro still
gave the wrong result on `dev`, two verifier agents on different models each
named a caller that reaches it, a fix worker wrote the smallest change and a
regression test, a judge reviewed the diff, and a second review ran the new
tests against the old code. Each bug has a test in `tests/test_hpfix_*.py`.

- `_gate_write_scope` in `puppetmaster/gates.py` (code in
  `worker_attribution.py`): A worker that names only the root `README.md` is
  charged for a pre-dirty `docs/README.md` that another writer changed,
  because `_same_path` matches by suffix. `RepoFrame.canonical` puts each
  event path in repo root form when it is recorded (join to the worker cwd,
  remove `.` and `..`, relative to the git top level, absolute when outside).
  The gate compares exact paths. `_same_path` is deleted.
- `_gate_write_scope` in `puppetmaster/gates.py` (code in
  `worker_attribution.py`): A dirty root `README.md` excuses a new
  out-of-scope `docs/README.md` that the run wrote, so the gate passes a stray
  write.
- `criterion_status_records` in `puppetmaster/acceptance_criteria.py`: A
  worker that echoes a criterion with its `- ` or `1. ` marker gets no match,
  and its result is lost as `unknown`. `_normalize_reported_criterion` runs
  the reported key through `normalize_acceptance_criteria` (same marker strip
  and length cut as the criteria).
- `routing_payload_from_args` in `puppetmaster/cli/helpers.py`:
  `--allowed-models ""` (or MCP `allowed_model_ids: []`) drops the allowlist,
  so the router can pick any model. The flag presence (not its blank-filtered
  values) sets `allowed_model_ids`, and MCP forwards an empty list as
  `--allowed-models ""`. Matches `docs/FEATURES.md:149` "empty allowlists fail
  closed".
- `bind_dashboard_server` in `puppetmaster/dashboard.py`: `puppetmaster
  dashboard --host ::1` fails with `gaierror`, because the server class is
  IPv4 only. The server class uses `AF_INET6` when the host contains `:`.
- `bind_dashboard_server` in `puppetmaster/dashboard.py`: At the 65535
  ceiling, the error names ports that were never tried. The message names the
  last port tried.
- `_find_cursor_sdk_install` in `puppetmaster/diagnostics.py` (also
  `cursor_sdk_home.py`): A partial `@cursor/sdk` directory from an interrupted
  npm install counts as installed, so the bootstrap never repairs it. A
  candidate counts only when it holds `package.json` (also in `_sdk_beside`
  and `home_sdk`).
- `classify_adapter_failure` in `puppetmaster/failure.py`: `status code 401.`
  at the end of a sentence gives `unknown`, not `not_authenticated`. Lookahead
  `(?!\w\
- `is_coordination_protocol_payload` in `puppetmaster/metr_seams.py`: Role
  `mailbox-protocol` is not detected, because `PROTOCOL_ROLES` stores
  `mailbox_protocol`. Try the role with both separators.
- `Orchestrator._recoverable_failure_by_task` in
  `puppetmaster/orchestrator.py`: After an auto-fallback re-queue, a stale
  `auth` failure of the first attempt keeps a hard failure of the new attempt
  classed as recoverable. For a task with `fallback_attempts` N > 0, only
  failures after the `router-fallback` artifact with `fallback_attempt` N
  count.
- `adapter_cli_present` in `puppetmaster/preflight.py`:
  `CLAUDE_CODE_COMMAND='npx -y @anthropic-ai/claude-code'` reads as "not
  installed", so routing drops claude-code. Split with `command_parts` and
  resolve only the first word, as the adapters do.
- `parse_rate_limit_headers` in `puppetmaster/rate_limit_headers.py`: An
  Anthropic RFC 3339 reset gives `reset_at=None`, so an exhausted window does
  not block. `reset_at` tries `datetime.fromisoformat` (with `Z` to `+00:00`
  for Python 3.9) before RFC 2822. A naive time is read as UTC.
- `collect_routing_records` in `puppetmaster/savings.py`: Two fallbacks of one
  task count as 2 tasks, so `fallback_rate` can be 2.0. Count each (kind, job,
  task) once.
- `collect_routing_records` in `puppetmaster/savings.py`: Two escalations of
  one task count as 2 tasks, so `escalation_rate` can be above 1.0.
- `SwarmStore.retrieve_memory` in `puppetmaster/store.py` (also
  `sqlite_store.py`): A goal word with punctuation (`zebra,`) never matches
  the stored word, so relevant memory is not injected. Query terms come from
  `re.findall(r"\w+", ...)` in both stores.
- `_resolve` in `puppetmaster/worker_resume.py`: A newer receipt without a
  session id (a failed repair attempt) hides an older receipt with one, so
  `resume_from` runs fresh. Pick the newest receipt that has a session id, as
  `repair_resume_record` does. The ephemeral check stays on the chosen
  receipt.
- `adapter_may_write` in `puppetmaster/write_intent.py`: `antigravity --mode
  analyze` (run as `agy --mode plan`) takes an exclusive edit claim on its
  whole scope. Use the adapter's own `resolve_antigravity_mode`.
- `cursor_artifact_from_item` in `puppetmaster/adapters/cursor.py`: A `null`
  evidence entry is stored as the text `None`. `_string_list` skips `None`.
- `cursor_artifact_from_item` in `puppetmaster/adapters/cursor.py`: A `NaN`
  confidence gives 0.0, not the 0.75 default. `_confidence` returns 0.75 for a
  value that is not finite.
- `cursor_artifact_from_item` in `puppetmaster/adapters/cursor.py`: A wrapped
  Codex item with an empty inner `type` is dropped. `wrapped.get("type") or
  wrapped_type`.
- `CursorAdapter.run` in `puppetmaster/adapters/cursor.py`: Prose with a
  citation such as `[1]` before the JSON makes `_json_prefix_decode` return
  `[1]`, so all findings are lost. `_json_prefix_decode` skips a list that
  holds no object.
- `validate_pinned_dispatch` in `puppetmaster/routing_authority.py`: An
  agentic pin on a Codex `-pro` registry wire name (`gpt-5.6-sol-pro`) binds,
  but binding hardens the payload to the base id, and every worker then fails
  at dispatch with "executable model and pinned wire identity diverge". When
  `codex_pro_remapped_from` equals the registry wire name, compare against the
  remapped base id. Other pins are compared as before; a diverged wire still
  fails (test).
- CLI install checks (`run_doctor`) in `puppetmaster/diagnostics.py`:
  `Path(first).exists()` on a bare command name tests the current folder, so a
  folder named `claude` or `codex` makes doctor (and `adapter_is_available`)
  report the CLI as installed. Path test only for a command with a path
  separator or a leading `~`; a bare name goes to `shutil.which`. Same change
  for claude, codex, hermes, fx, antigravity.
- `unroutable_pin_hint` in `puppetmaster/registry_sync.py`: When the starter
  model is in the registry under another, disabled id, the hint says "run
  `models sync --apply`", but sync counts that starter id as covered and adds
  nothing. When no entry has the starter id, find the entry with the same
  execution identity (the test `plan_starter_sync` uses) and report its
  disabled or retired state with the enable command.
- `_pin_failure_detail` in `puppetmaster/routing_authority.py`: Same cause as
  row 3: it calls `unroutable_pin_hint`.
- `_registry_starter_sync_check` in `puppetmaster/model_registry.py` (record:
  `diagnostics.py`): A registry file that is not UTF-8 makes doctor show the
  row as a crash (`check raised: UnicodeDecodeError`), not the documented
  "registry unreadable" warning. `load_registry` raises `RuntimeError("... is
  not UTF-8")` (moved from the doctor check to the cause, see above).
- `_agent_rules_check` (`run_doctor`) in `puppetmaster/diagnostics.py`: A
  string prefix test on HOME, then `relative_to`: for home `/x/a` and a
  project in `/x/ab`, `relative_to` raises and the agent-rules row is an
  error. `Path.is_relative_to` (Python 3.9+).
- `ensure_codegraph_provisioned` in `puppetmaster/codegraph.py`:
  `PUPPETMASTER_CODEGRAPH_PROVISION_TIMEOUT_SECONDS=inf` makes
  `int(float(raw))` raise `OverflowError` from a function that must never
  raise. Also catch `OverflowError`; the timeout falls back to 300 s.

## v1.51.1 — 2026-11-18

**A CodeGraph command that times out no longer leaves a process alive.**
Puppetmaster calls the CodeGraph CLI with a timeout for the task of each
worker. The CLI is an npm shim that starts the real Node binary as a child.
At the timeout, only the shim ended. The real process stayed alive with no
reader, and it could grow to more than 2 GB. A fan-out of workers in new
folders left one such process for each worker start. On a 48 GB machine, 120
of them held 93 GB.

- Each CodeGraph command now starts in its own process group. At the timeout
  the whole group ends. On Windows the process tree ends through `taskkill`.
- The five callers in `puppetmaster/codegraph.py` use one function,
  `_run_cli`, which has the signature of `subprocess.run`.
- `tests/test_codegraph_process_group.py` starts a shim with a child that
  sleeps and checks that the child is gone after the timeout.

## v1.51.0 — 2026-11-17

**`puppetmaster models sync` adds new starter models to an old registry.**
A registry keeps the starter entries of the release that wrote it. A later
release adds models, and the old registry does not get them. A flow with the
pin `claude-haiku-5-5` failed at launch with `RegistryAuthorityError`.
`models init --force` replaces the whole file, so it deletes local scores,
prices and disabled flags.

- `puppetmaster models sync` lists the starter ids that the registry lacks,
  for each adapter. It names the adapters that the platform lock disables.
  Without `--apply` it is a dry run.
- `--apply` appends the absent entries under the registry lock, with the
  atomic writer. Each row that is in the file stays as it is: fields, key
  order, position and unknown fields.
- A new entry gets `enabled: false`, a `disabled_reason` that names
  `puppetmaster models sync`, and `disabled_authority: models_sync`.
  Auto-routing does not change. `--enable` keeps the starter state, but an
  entry on an adapter that the platform lock disables always gets
  `enabled: false`.
- A starter entry is not added when the registry has the same adapter and
  model below a different id.
- `doctor` has the check `registry-starter-sync`: a warning with the count of
  absent ids and the fix command.
- The error for an unresolved pin that the starter registry knows now names
  the cause: the entry is absent (run `models sync`), disabled, or retired.

## v1.50.0 — 2026-11-12

**Hermes: `puppetmaster-learn` is a catalog plugin that fires on session end.**
The plugin is in the Hermes plugin catalog (NousResearch/hermes-agent#153891).
On Hermes v0.23 the `on_session_finalize` hook runs in the gateway, not in
the session process. The plugin used the gateway's cwd and found no swarm.

- The plugin reads `cwd` and `started_at` from the Hermes session store
  (`SessionDB(read_only=True)`). It falls back to `TERMINAL_CWD` and the load
  time.
- A swarm that finished in the session becomes a skill candidate under
  `~/.hermes/skills-candidates/`. Each finding has its location, severity,
  failure scenario, evidence and fix, read from `puppetmaster artifacts`.
- The finding parser reads the worker JSON shapes seen live (fenced report
  JSON, parsed fields, plain claims). It skips JSON debris and caps at 12.
- Two jobs with the same goal get two folders (job id suffix). No candidate
  overwrites another.
- The `puppetmaster` child process gets a minimal env (PATH, HOME, LANG, the
  Python and git variables, `PUPPETMASTER_*`). Provider keys from the Hermes
  env do not go to it (#300).
- The plugin is on when `hermes plugins enable puppetmaster-learn` runs.
  `PUPPETMASTER_LEARN` is gone. `puppetmaster setup` offers the enable step.

**Docs.** README is a short blurb, a quick setup and an index by task. New
`docs/SETUP.md`. `docs/ARCHITECTURE.md` adds the Hermes plugin.

## v1.49.0 — 2026-11-06

**Agentic: vendor tool-call fields go back to the provider (#296).**
Gemini 3 returns a thought signature on each tool call at
`extra_content.google.thought_signature`. The Chat Completions parsers kept
only the call id, name and arguments. The agentic loop sent the call back
without the signature, and Gemini gave HTTP 400 on the second request of
every run. Reported by @swf1996120.

- `_openai_chat` and `_openai_chat_stream` keep every top-level tool-call
  field except `id`, `type`, `function` and `index` as `replay`.
- The stream parser merges a dict field that comes in more than one chunk.
- The agentic loop puts `replay` back on the assistant tool call. A call
  without vendor fields goes back with the standard keys only.
- The Anthropic and Responses translators build their own blocks, so
  `replay` does not go to them.

**Flow: `escalate_model` runs code repairs on a stronger model.** A code
agent's repair visits (visit > 1) run on `escalate_model` (node or
`defaults`). The first build runs on the node model. Judges and explore
agents keep their model. Sessions record the model, and a session resumes
only on the adapter and model it ran on. The first escalated visit starts
fresh with the full task and the feedback. See `docs/FLOWS.md`.

## v1.48.0 — 2026-10-24

**An inline run binds its store per context, not in the process env.**
`_run_inline_workers` set `PUPPETMASTER_STATE_DIR` in `os.environ` for the
whole run. Two inline runs on different stores in one process (Marionette
runs swarms inline in its backend) then saw each other's state dir. A worker
of one run wrote its deltas, stdout sidecars and tool offloads into the
other run's store, and the restore order could leave the wrong value.

- `state.bind_state_dir` sets a context variable. `state.state_dir_from_env`
  reads it first, then the env. Every in-process reader uses it.
- The inline role pool and the agentic parallel tool pool copy the context
  into their threads.
- `stamp_worker_env` and the agentic shell env give child processes the
  bound dir, so children see the same value as before.
- A subprocess worker still sets the env in its own process.
- Repro: two concurrent inline runs, held inside their workers with a
  barrier. Before, one run's worker resolved the other store. Now each run
  resolves its own, and `os.environ` does not change.

**Opt-in: map items as threads of the walker.** Set
`"defaults": {"inprocess": true}` or `PUPPETMASTER_FLOW_INPROCESS=1` to walk
map items as threads of the parent walker, not as new walker processes. Run
locks, markers, stop, cut, resume and reuse do not change. A thread walk that
raises leaves its run interrupted, and the map starts it again. See
`docs/FLOWS.md`.

## v1.47.0 — 2026-10-21

**Opt-in: one shared Codex host for a flow walk.** A Codex worker starts its
own `codex exec` process: the launcher, the native binary, a login-shell
snapshot and git probes. Native Codex runs its subagents as threads in one
process. Codex lab R200 measured about 114 s from `codex exec` launch to the
first model turn for each cold builder, because the lab guards every process.
R202 measured 0.05 s from a native subagent spawn to its own turn.

- Set `"defaults": {"codex_host": true}` in the graph, or
  `PUPPETMASTER_CODEX_HOST=1` for the walker. A graph value wins. Off by
  default.
- The top walker starts one `codex app-server` on a Unix socket
  (`codex_host.py`) and stops it at walk end. Child walkers and workers find
  it through `PUPPETMASTER_CODEX_HOST_RECORD`. The next walk of the run stops
  a host that a dead walker left.
- Each Codex agent and judge runs as a thread on the host
  (`codex_session.run_host_turn`, stdlib WebSocket client `codex_ws.py`). A
  repair resumes its thread. A cut interrupts only its own turn. An approval
  request is declined and fails the turn.
- The adapter reports file changes and commands as `codex exec --json`
  items, so the write-scope gate, rollout usage and resume do not change.
  Each worker gets its own shell environment through the thread's
  `shell_environment_policy`.
- These runs use `codex exec`: a fork, a bypass run, a native-steer run, a
  custom `executable`, extra arguments other than `-c key=value`, a thread in
  another Codex home, and Windows (no Unix sockets). A host that does not
  start, or a connection that fails before the turn, also falls back.
- Each host turn writes `codex_host_turn.json`: host start and ready times,
  the request time, the thread start and the turn start.
- Replica (R179 regions graph, Sol 6.1 high, 3 interleaved pairs): host on
  548.6 / 292.2 / 370.6 s, host off 345.4 / 600.4 / 372.8 s. All runs
  passed the judge. Host runs: 69 of 69 turns on the host, 0 `codex exec`
  dispatches, request to own-turn start median 1.13 s. A local `codex exec`
  start is about 1.7 s, so the wall time does not change on this Mac.

## v1.46.2 — 2026-10-19

**A nested builder's `revise` no longer blocks follow-up reuse.** Codex R196
(PM 1.46.1, one builder per region inside each group, map `reuse` on): the
follow-up named regions in groups 01 and 03 only. Groups 00 and 02 did not
reuse ("its item graph reads the request"), so 8 extra region builders ran.

- `_reads_request` removed `revise` only from the entry node itself. When the
  entry is a map, the inner builder's `revise` (with `{{prev}}`) stayed in
  the searched text, and the item counted as one that reads the request.
- `{{prev}}` now counts only in a node that gets the request as its `prev`:
  the entry node, the branches of an entry `parallel`, and the same nodes
  inside an entry `map`. Later nodes in a nested graph read their own
  previous node, and their `{{prev}}` no longer counts.
- An entry `parallel` whose branch task reads `{{prev}}` now counts as
  reading the request. Before, the branch was not searched and the item
  could be reused against a new request.
- `{{input}}` anywhere still counts.

**A worker no longer starts git about three times a second while it builds.**
The edit-claim renewal runs each `ttl/3` (about 0.7 s), and each renewal
asked git twice for the repository identity. A 4-worker probe counted 57-62
subprocesses per worker, and the count grew with build time.

- The worktree root is cached for each directory in a process
  (`file_claims._identity_of`). The unused `--git-common-dir` call is gone.
- Probe after the fix: 24 subprocesses per worker. The count no longer grows
  with build time. Claim identity and claim behavior do not change.

## v1.46.1 — 2026-10-19

**A map inside a map item knows the outer items' writers.** R179 replica,
one builder per region inside each of the four groups: a region builder in
group_00 wrote only its own files, but its write-scope gate charged it with
79 render files from builders in the other groups. Its item failed although
the builder passed.

- An outer item's scope now includes what the items of its own inner maps
  write (`_item_scopes`). The outer map's disjoint check covers them too.
- A nested map gives its items the outer peer scopes as well as its own
  sibling scopes (`parent.peer_scopes`). A concurrent writer in another
  outer item is then a peer, not this worker's write.
- A nested map without its own `fork` passes the outer map's fork source to
  its items. Region builders under a forking group map fork the shared
  session; before, they started fresh.
- Test only: the dashboard port test accepts the next free port, not always
  port + 1 (another process held port + 1 on an Ubuntu 3.9 runner).

## v1.46.0 — 2026-10-18

**Map builders can fork one shared session.** Codex R169 and R179 (PM
1.45.1, N16 grouped, Sol 6.1 high): each cold group builder started a fresh
session and read the same contracts, rubric, world API and checks again. A
builder took 178-261 s for 4 regions. Native built all 16 regions in about
350 s, and its builders start from the pilot's context.

- A map takes `fork: {"from": "<agent node>"}`. When that node has a recorded
  session, each item's code builder forks it on its first visit
  (`payload.fork_from`). A repair visit resumes the builder's own fork.
  Judges never fork. Validation refuses a `fork` that is not
  `{"from": <agent node>}`.
- `fork_from` has the shape of `resume_from`. The resolved record carries
  `mode: "fork"`. `resume_from` wins when both are present.
- Codex runs `codex exec fork <id>`. It takes no thread lease, because a
  fork leaves the source thread as it was. Any number of tasks can fork one
  thread. The fork gets the full build contract (no resume delta), the
  write sandbox, and `--disable memories --disable multi_agent`.
- The receipt records the fork's own `thread_id`. Attempt usage comes from
  the fork's own rollout. The SDK `turn.completed` total includes the copied
  source turns, so it stays `session_cumulative`.
- Claude Code already resumes with `--fork-session`, so a fork needs no
  adapter change there.
- Live probe: the fork's rollout counts 70,921 input tokens (43,264 cached)
  where the SDK total says 126,420. The cache covers only the system prefix,
  so each fork pays once for the copied history at the uncached rate.

**Metadata that a live writer keeps in motion is source contention.** On a
starved Windows runner, 6 of 200 attach loops failed with `source metadata
did not stabilize`. `source_stamp` takes 8 samples of size, LastWriteTime
and ChangeTime. When a writer moves them on every sample, it raises an
`OSError`. That error had no contention mark, so it escaped every retry
path. In the parent, attach raised it at once. In the helper, the session
ended with `source changed or unavailable`. A worker then exited 1, not 75,
so the supervisor did not respawn it and the job failed.

- The error now carries `source_open_contention`, like a share violation.
  Attach and launch bindings retry it inside their budget. Ordinary reads
  still fail fast.
- `_transient_attach_failure` counts source contention as transient, so a
  worker that still meets it at the end of the budget exits 75.
- The helper retries source contention only before its session opens.
  After the open, the parent sends statements and `release`, not a new
  `open`. Before, a share violation after the open made the helper wait for
  an `open` and crash with `KeyError` on the next request.
- The other failures on that runner were correct results after the 25 s
  attach budget: 57 `ReadTimeout` (Windows admits one reader per store at a
  time) and 21 `source changed` that the helper could not prove to be a
  write. A worker respawns on both. Synthetic CPU, disk-flush and parallel
  load (5 lanes, 0 failures) did not reproduce that runner.

**Two Windows CI tests wait like the clients they model.** Product code is
unchanged.

- `test_concurrent_replay` failed on a Windows CI run with
  `StoreMetadataDrift`. The first open saw a write and retried. On the retry
  the ChangeTime of `state.sqlite3` moved, but its size and LastWriteTime did
  not, and the metadata fence refused the binding. A Windows probe saw the same
  ChangeTime-only move under live writers, with no rename or chmod. The fence
  cannot tell this move from a rename away and back, so it stays. A worker
  that hits it exits 75, and the supervisor respawns it (1.27.40). The test
  runs 8 workers in one process, so each writer now respawns its attach like
  the supervisor does (`_ATTACH_RESPAWN_LIMIT`).
- `test_cli_json_defaults_to_the_mcp_compact_body` got `status: unavailable`
  after `--timeout-seconds 1`: no store read was available in 1 s on a loaded
  runner. The CLI await tests now wait 10 s, like the MCP await tests (1.33.5).
  The job is complete, so the read returns at once.
- The compact body of a job that is not terminal keeps `summary: ""`. The
  TypeScript client types `summary` as a string and reads it on a timeout.
- An unproven `source changed` still fails closed. A proven same-store write
  already has a bounded retry in the helper.

## v1.45.1 — 2026-10-17

**A map item's builder owns only its own verdict.** In the Codex R163 study
(PM 1.45.0, reuse on, follow-up), the group_03 builder ran the world check
while the group_01 builder still worked. The check failed only in group_01's
regions, the builder ended FAIL, and that FAIL failed the item although its
own fresh review passed. The run stopped at the map before the new world
review.

- **Item frame.** A build agent inside a map item now learns its item key,
  that the map waits for every item before later steps, and the files that
  other items own (up to 20). A check or review line that fails only in
  another item's files is not its failure. On a follow-up it learns that the
  request is for the whole map. A resumed builder gets the frame before its
  `revise` text. Before, peer scopes went only to the write-scope gate.
- **Inherited results show their origin.** A continued run marks each copied
  result with `inherited_from` (the first run in a chain). The run summary
  lists `inherited` results that this run did not produce again, with the
  verdict and, for a review, if its files are still `current`. In R163 the
  failed run still held the cold world PASS with no such mark.
- Unchanged: an item still fails on a build FAIL, and a world failure after
  the map still fails the run. New tests cover a fast item and a slow peer:
  the world review runs only after both builds.

## v1.45.0 — 2026-10-17

**A follow-up can keep unchanged map items.** In the Codex R157 cohort (PM
1.44.0, N16 grouped, `gpt-6.1-sol` high), every follow-up rebuilt and
reviewed all four groups. The request named only the revised regions, so the
unchanged groups spent build and review time on revalidation. In one
repetition an unchanged group held the map finish at 202 s.

- **Opt-in `reuse` on a map.** `reuse: {"inputs": ..., "names": ...}`. The
  map records a fingerprint of each finished item: its task (item graph and
  item value), the digest of its declared inputs, and the digest of its own
  files. On the first map visit of a follow-up run, an item that the request
  does not name keeps its prior result when that result passed and the
  task, inputs, own files and every review digest still match. A missing
  input, a missing fingerprint, a changed file or a failed prior result makes
  the item run. A request that names no item runs every item.
- **Names.** `reuse.names` adds names that identify an item in a request,
  for example the regions of a group. The key and the item files still
  count.
- **Recorded.** Each item records `reuse` with the reason. A reused item
  also records the item run that built it and that run's parent. The map
  output and the step item counts show reused and run items. A reused item
  adds no usage to the new run.
- **Checked again at the end.** A passing end checks each reused item again.
  A changed input, own file or reviewed file fails the run as a stale reuse.
  A run that ends because no edge leaves a passing node now gets the same
  checks, and the stale-review check too (before, only an `end` node did).
- **Never reused.** An item with no review, an item graph that reads the
  request (`{{input}}`), and an item that a request cannot name (a short or
  all-digit key with no alias and no files) always run.
- A trailing `**` in a review or input scope names the files below it. Before
  Python 3.13 it matched only directories and hashed no file.
- A map without `reuse` works as before. Replay of the three R157 pairs
  (real graphs and follow-up requests, fake workers): two of four groups
  reused in each pair, the same with the item list reversed.

## v1.44.0 — 2026-10-15

**Flows send less work through each repair.** In the Codex R138 cohort
(1.43.4), PM took 2.38 times the native work time. A local replica of that
graph (16 regions in 4 groups, `gpt-6.1-sol` high) showed where the time
went. Three of four group reviews failed on their first visit. Each repair
re-sent the full build contract, so the builder started the task again. The
world review read all 144 views again after 16 current unit reviews.

- **Gate preview.** A build agent sees the shell commands and judge tasks
  that come after it on its success edges. It runs those checks and checks
  its work against the review before it reports. `preview: false` on the
  node turns it off.
- **Bare resume delta.** When a flow resumes a Codex or Claude Code session,
  the adapter sends only the flow's delta. Before, it wrapped the delta in
  the full build or review contract, write scope and criteria again. The
  resumed session already holds them, and the repeat made the builder start
  the task again.
- **Review delta.** A judge on a later visit sees which reviewed files
  changed since its last review and which did not.
- **Unit evidence.** A judge after a map sees each item review: verdict,
  files and if those files changed since. It spends its review on how the
  units fit together. `evidence: false` on the judge node turns it off.
  Item results now carry `reviews`.
- **Inline workers by default.** `flow run` starts workers as threads in the
  walker (`--worker-mode inline`). This removes one worker process start per
  node visit. `--worker-mode subprocess` is still available.
- **Shared login probe.** A Codex billing check with a custom
  `CODEX_COMMAND` ran `<command> login status` in every worker process. A
  healthy result is now shared through the app state dir for the billing
  TTL (`PUPPETMASTER_BILLING_TTL_SECONDS`, 0 turns it off). Failed probes are
  not shared, and no raw output is stored.
- Graph validation refuses a `preview` or `evidence` value that is not true
  or false.

Replica results (local, wall time and API-equivalent cost):

| Arm | Runs | Wall (s) | Cost (USD) |
| --- | --- | --- | --- |
| Native subagents | 3 | 311, 326, 363 | 2.30, 2.24, 2.38 |
| PM 1.43.4 | 1 | 553 | 3.62 |
| PM 1.44.0 | 4 | 323, 357, 614, 675 | 2.14, 2.27, 2.85, 3.41 |

A run with no first-visit review FAIL matches native. A FAIL on the hardest
group (windmills and arches) still costs about 300 s. The PM group judges
also failed 3 of 4 groups of the final native output in both native runs
they read. A native reviewer is a fork of its builder; a PM judge is an
independent session.

## v1.43.5 — 2026-10-15

**A judge binds its review to its own `files`.** In the Codex R138 cohort
(1.43.4), the world judge after a map of group builds declared
`files: ["regions/*.py"]`. Its root result had no `reviewed` digest, count or
scope. The review scope came only from code agents in the judge's own graph,
and the root graph has a map, a shell and a judge, but no code agent. The
group judges inside the map items had digests. The world judge did not.

- A judge's review scope is now its own rendered `files` plus the `files` of
  the code agents in its run. Before, a judge's own `files` were not used.
- A world judge with `files` now waits for live writers on those files,
  records `reviewed`, turns a PASS on files that changed during the review
  into PARTIAL, and a later change to them fails the run as a stale review.
  These are the same rules that the item judges already used.
- A judge inside a map item adds its own `files` to the item build scope.
- A judge with no `files` in a run whose code nodes declare no `files` still
  has no binding.

## v1.43.4 — 2026-10-14

**A write-scope gate in a directory without Git no longer passes a run it
could not observe.** In R109 (1.43.2), a worker with `allow_non_worktree` and
an explicit `write_scope` wrote a test outside its scope. The gate reported
`passed: true`, `changed_files: []`. Outside Git, the Git snapshot lists no
changes, and the gate read that as "no writes".

- Without Git, the worker snapshot records a directory manifest (size and
  mtime of each file) before launch. After the worker stops, the compared
  manifest gives the run's attributed delta: additions, edits, deletions and
  renames (a rename is a delete plus an add). `.git`, `node_modules`,
  bytecode and tool caches, and the live `PUPPETMASTER_STATE_DIR` are not
  counted. The walk stops at 50,000 files.
- The gate fails with `observation: unavailable` when it has no attributed
  delta and the directory is not a Git work tree. An unobserved run never
  passes.
- A scoped task in a directory without Git whose manifest cannot be taken
  (more files than the bound) is refused before launch with
  `failure: scope_unobservable`. Unscoped jobs without Git run as before.
- The worker prompt lists the declared `write_scope` paths (Codex, Claude
  Code, Cursor, Hermes, fx, Antigravity, agentic). R109's prompt did not name
  the requested test file. Without a scope, the prompt is unchanged.
- A shell node with a `write_scope` (a flow `shell` agent with `files`) now
  snapshots before and after its command, like the other adapters. Before, its
  writes outside Git were never observed. Shell checks with no scope take no
  snapshot.
- Git paths, sibling scopes, dirty-file attribution and pilot claims are
  unchanged.

## v1.43.3 — 2026-10-11

**A worker with no `timeout_seconds` is no longer killed before its adapter
times out.** The supervisor guessed 30 s for an omitted timeout, so its base
wait was 90 s and its hard cap 270 s. Codex and Claude Code apply 600 s. In
the R68 study, four real Codex build workers were killed at 270 s and recorded
`worker_timeout`.

- Each adapter reports the timeout it applies (`timeout_for(task)`), and its
  own run code uses the same value. Without `timeout_seconds`, the supervisor
  waits for that value: Codex 630 s base and 1890 s cap.
- An explicit `timeout_seconds` or `max_timeout_seconds` is used as before.
- Cursor and Hermes timeout reports named 900 s while their CLI path applied
  600 s. They now report the applied value.
- No completion or usage is recorded from a supervisor timeout. That path is
  unchanged.

## v1.43.2 — 2026-10-11

**Opt-in `finish: "criteria"` for flow build workers.** The build contract
tells a Codex or Claude Code build worker: "Passing checks are the floor, not
the finish: when the task asks for quality the checks do not measure and time
remains, improve it and run the checks again." A study that tells the worker to
stop after success gave it two conflicting orders.

- `finish` on an agent node or in `defaults`: `improve` (default) or
  `criteria`. With `criteria`, that one sentence becomes: done means every
  acceptance criterion is met and every named check passes, then stop.
- Validation refuses any other value. Judges and explore agents never get it.
- With `finish` off, the worker prompt is byte-identical to 1.43.1 (frozen
  test, and a comparison against the 1.43.1 release tree).

## v1.43.1 — 2026-10-10

**A refused shell template fails the run at once and does not rebuild.** In
the R55 control, a map item's check command used `{{item.regions}}`, a list.
Puppetmaster refused the value as unsafe for a shell, which is correct. But
the refusal counted as a failed check, so the `fail` edge sent the item back
to `build` twice, and correct code was built three times (about 935,000 input
tokens) before the run stopped as `stuck`.

- A refused template is a `GraphError`: the run fails as
  `graph-error "<node>"` with no retry and no repair edge.
- A map checks the `item`, `index` and `key` values in its shell commands
  before it starts any worker. `state` values are left to the run, because a
  `set` node can still change them.
- The error names the key path in `PM_FLOW_CONTEXT`, for example
  `["state"]["item"]["regions"]`. The pilot's second graph had to search the
  whole context file for the list.

**Windows fixes found by the release CI.**

- The lean Codex worker home uses the shared `InterProcessFileLock` for
  `.sync.lock`. Its own lock raised `PermissionError` when a parallel start
  created the lock file while another start deleted it (Windows keeps the
  file delete-pending). A dead owner is now also reclaimed by process
  identity, not only by file age.
- `test_a_long_wait_reports_the_holder_not_each_poll` releases the holder
  only after the waiter reports its wait. Under load, a fixed 1 s timer could
  release the holder before the waiter met it.

## v1.43.0 — 2026-10-10

**The MCP server lists a core set of 24 tools by default.** A client sends
every listed tool schema in each request, so the list is a fixed cost on every
pilot turn. In the r50 cold pair, the PM pilot's first input was 29,034 tokens
against 8,547 for native, and most of that difference came from 62 tool
schemas. The list is now 24 tools: about 13,300 tokens against 48,700 by an
o200k count of the raw JSON (54,419 characters against 195,158).

- The core set: `flow`, `start_implement`, `edit`, `start_swarm`,
  `start_review`, the job follow tools (`await_job`, `live_artifacts_follow`,
  `status`, `logs`, `show`, `artifacts`, `steer`, `cut_task`, `last_job`,
  `list_job_summaries`), `doctor`, `route_task`, `dashboard`, and six
  CodeGraph tools.
- The adapter-specific verbs (`codex`, `start_codex`, `agentic`,
  `start_agentic`, `claude_implement`, `cursor_implement`, `start_cursor_swarm`,
  `cursor_review`, `cursor_plan`, `openai`, and their start forms) are not
  listed. Use the generic verbs with `adapter`. `start_browser_swarm`,
  `start_prewalk` and the maintenance tools are not listed either.
- `PUPPETMASTER_MCP_TOOLS=all` lists every tool. A comma list such as
  `start_browser_swarm,gc` adds tools to the core set. An unknown name is an
  error. A tool that is not listed still answers a call by its name.
- The `job_ref` parameter schema is an object with its two required fields.
  `JobRef` already parses every rule at the boundary, and the strict schema
  repeated that parse in each job tool.
- The installed rules, the prompt hook, the skills and the docs name only
  listed tools. The hook suggests `start_swarm` for plan prompts on every host.
- The remote server (`serve-remote`) keeps its own scope filter.

## v1.42.3 — 2026-10-10

**A list template inside `files` no longer makes every map item overlap.**
A pilot graph used `"files": ["{{item.files}}"]` with a list of paths per
item. The list rendered inside the list, and the scope check read it as one
string that starts with `[`. That is a glob with no literal prefix, so the map
refused four disjoint groups as "overlapping files", and the pilot had to
build a second graph. The same text was the build worker's write scope. Now
`render_files` flattens nested lists and splits text templates by line for the
map scope check, the worker write scope and the judge review scope. Real
overlap is still refused, and the error now names the two entries that
overlap.

## v1.42.2 — 2026-10-10

**An incomplete swarm says which task failed and why.** The error was only
"swarm exited with incomplete tasks". Now it names each unfinished task with
its role, id and status, and the last failure that its worker recorded in a
`worker.failed_task` or `worker.gate_failed` event (at most 300 characters).
A rare Windows CI failure gave only the bare message, so its cause was not
known. The next failure explains itself.

## v1.42.1 — 2026-10-10

**Recursive write-scope globs cover direct children.** The write-scope gate
and the flow file filter used `fnmatch`, which reads `**/` as "something,
then a slash". So `renders/region_001/**/*` rejected the worker's own
`renders/region_001/revision_3_validation.json`. A real canary worker
returned PASS, and the gate failed it on four files in its declared scope.
Now `**/` also matches zero directories. A neighboring region stays outside
the scope. Task scopes, sibling scopes, pilot claims and the flow file
filter share one matcher, `conflicts.path_in_scope`. A glob that passed
before still passes.

## v1.42.0 — 2026-10-09

**Current model lists on every adapter.** The static catalogs and the starter
registry add Claude Haiku 5.5, Sonnet 5.5 and Fable 5.1, GPT-6 Luna and Sol,
GPT-6.1 Sol, GPT-6 Astra, and Gemini 3.8 Flash on each adapter that serves
them, at live list prices. GPT-5.6, Gemini, Sonnet 5 and Opus 4.8 prices follow
the live list. The Claude Code default model is `claude-opus-5-5`. Codex OAuth
accepts the GPT-6 ids. Antigravity sends `--effort` to `gemini-3.8-flash`.
The starter registry adds the Claude 5.5 family and Fable 5.1 on Cursor, which
the live Cursor catalog serves. Without a Claude Code login, plan-billed
Cursor now runs Opus 5.5 for the hardest work, not Opus 5.

**The router reads the real StrongOrc board.** The package now holds the
official StrongOrc ranking-v1 worker rates
(`puppetmaster/baselines/strongorc-ranking-v1.json`, built by
`scripts/strongorc_bundle.py`: 16 models, 190 entries, 95% Wilson intervals).
The router uses it when the user has no observation store.

- An observation joins on the effort that the worker runs (caller pin, else
  operator default, else medium). Catalog `payload_defaults` effort never
  reaches the worker, so it no longer joins.
- An adapter with no effort control joins only an effort-free observation.
- One observed candidate alone does not change routing. The gate needs two.
- The synthetic `docs/baselines/strongorc-observations-v1.json` is gone.

**A stopped worker keeps a terminal receipt, and its cut settles.** A Codex
benchmark on 1.40.0 stopped a flow while two workers ran. Both tasks ended
`failed` with `failure_cut.outcome: pending` and no artifact. Root cause: the
stream layer re-raised the cancel and dropped the captured attempt, and no pass
settled the cut after the worker exited. Now:

- The stopped attempt writes one VERIFICATION receipt: `check: cancellation`,
  `result: cancelled`, `turn_completed: false`, `usage_known: false`,
  `usage_unknown_reason: stopped_before_final_usage`. Token and cost counters
  are null, not 0.
- The receipt carries `attempt_id`, the dispatch receipt, the live log, the
  return code, a redacted stderr tail, and the session or thread id when the
  stream showed exactly one.
- When the worker exits, the runtime settles the cut: the task is `skipped`
  and `failure_cut.outcome` is `observed`.
- Proof: a real child process under `WorkerRuntime` (`tests/test_stop_receipt.py`).

**Adapter parity.** An audit compared each adapter with the fixes that other
adapters already had. Each fix below started with a test that failed.

| Adapter | Fixed |
| --- | --- |
| Codex app-server (`native_steer`) | Starts as an owned process group with UTF-8 output and tree teardown. Runs the dispatch check before launch and honors job cancel. Gets the full command base (`npx codex`, `node codex.js`). Gets the decided effort on `turn/start`. Records the thread id, a dispatch receipt and a protocol log. Enforces `max_output_bytes`. Reports token usage as `attempt_usage`. Failure classification never reads the transcript |
| Claude Code | An exact pin on Bedrock is never replaced by `ANTHROPIC_MODEL`; a non-Bedrock pin stops with `model_unavailable`. Each run passes its own `--session-id` (a resume passes `--resume <id> --fork-session --session-id <new>`; checked on the real CLI). `real_cost_usd` only for `billing: api`. Write-capable runs get the build contract and `stream-json`, so receipts carry `worker_referenced_paths`. `is_error` fails a run that exits 0. Hooks do nothing inside a worker |
| Agentic | `run_terminal` and the verify command run as owned process groups with timeout, cancel and UTF-8 output. Chrome that only one worker uses is owned and torn down. Anthropic `tokens_in` includes cache reads and writes. A turn with no usage is null, not 0. Implement receipts carry `write_capable`, diff source and referenced paths. A 401 RISK artifact no longer hides the recoverable `not_authenticated` failure |
| Cursor, Hermes | `max_output_bytes` is enforced on implement and analyze, with the blocked receipt. Receipts carry the resume record and `write_capable`. Write-capable runs get the build contract. SDK usage keeps a missing side as null |
| Antigravity | Timeout receipts record the conversation id seen in the stream. Token counters are strict (null when missing). Receipts record `write_capable`. Accept-edits runs get the build contract. A pretty-printed envelope no longer reads as a logout. Effort records what agy runs: the slug effort (`model_slug`), or `adapter_unsupported` for a model without `--effort`; an enforced effort refuses a mismatch |
| fx | Resume works (`session_id`). Usage that fx does not report is null. Timeout receipts record `write_capable`. Write-capable runs get the build contract |
| fx, local (unrouted) | Record `reasoning_effort_source: adapter_unsupported`; an enforced effort refuses them, as for routed tasks |
| OpenAI, shell | OpenAI receipts carry `attempt_id` and `tokens_cached`. The shell adapter reads UTF-8 output and marks a timeout `failure: timeout` |
| All | `quality.py` reads `write_capable: true` as write-capable. The output-style directive also reaches a `payload.prompt`. The output-cap parse and blocked receipt live once in `_base.py`. The failure classifier maps HTTP 402 and 404, ignores Node stack frames and request ids, and drops bare auth words. Live probes classify logout and rate limits. Preflight gates Cursor on `node` |

Removed: `_kill_process_tree` (no runtime caller) and `fx_usage_from_result`
(it reported unknown usage as 0).

Not done in this release:

- Shell adapter group kill on timeout and job cancel (two tests depend on the
  current process model).
- Claude Code `--setting-sources project,local`: it drops the user `env`
  block, where Bedrock users keep their AWS settings.
- Cursor prompt through stdin, not an environment variable (needs
  `cursor_sdk_runner.mjs`), and Cursor tool-event attribution.
- Hermes claim hook (needs evidence of its `post_tool_call` payload).
- Binding fx model pins to the registry: no catalog lists fx models, and fx
  resolves `FX_MODEL` itself, so a binding would refuse every fx pin.

## v1.41.0 — 2026-10-08

**The savings comparison uses the current standard frontier model.** The
reference was the highest-capability priced model. Capability scores
saturate at the top of a registry, so many models tied, and the registry order
picked one. On one Mac that was Claude Opus 5, two generations old and more
expensive than Opus 5.5.

- The default reference is now `claude-opus-5-5`
  (`DEFAULT_COUNTERFACTUAL_MODEL`), under any adapter that prices it. An
  API-billed entry wins, because it carries the live metered rate.
- Disabled and retired models are not a reference while another model is left.
- `PUPPETMASTER_COUNTERFACTUAL_MODEL` still wins.
- The static catalog prices `claude-opus-5-5` at $4 / $20 per million tokens
  (was $5 / $25), the live list price.

**A frozen job receipt compares against the current reference.**
`build_cost_report` priced the comparison once, when the job ended, and froze
it with the receipt. Jobs from different months then named different
references, and a total across them was `mixed_reference` (no figure). Now the
receipt's actual cost and task rows stay frozen, and only the comparison is
priced again from the frozen token counts. The stored receipt does not change.

On a copy of one Mac's store (971 jobs): before, three references (Opus 5,
GPT-5.6 Sol, Gemini 3.1 Pro) and `mixed_reference`. After, one reference
(`agentic/anthropic/claude-opus-5.5`) over 248 priced jobs.

## v1.40.0 — 2026-10-08

**No stored pid is signalled or trusted after the OS gives it to another
process.** A process that dies without cleanup leaves its pid in a file, and
the OS can later give that pid to an unrelated process. An audit of every
place that kills or trusts a stored pid found four that did not check:

| Place | Before | Now |
| --- | --- | --- |
| MCP server registry (`mcp cleanup --kill-stale`, `uninstall`) | A stale file whose pid was reused: the unrelated process got SIGTERM, then SIGKILL | `register` records the process start identity. `kill_stale` signals only a pid that the kernel confirms is the registered server. `kill_selected` skips a reused pid, and signals a file without an identity only when the caller names its pid |
| Background dashboard runfile (`dashboard --stop`, retarget) | SIGTERM to whatever held the recorded pid | The runfile records the identity (`tracked_dashboard_pid`). A runfile without one needs `/api/meta` to report that pid |
| Edit-claim owners | The owner identity was read only on Linux. On Windows the liveness probe was `os.kill(pid, 0)` | `proc_identity` on all platforms, and the Windows-safe probe |
| Orchestrator heartbeat (`orchestrator.json`) | A reused pid kept a dead job "alive" until the stall timeout | The heartbeat records the identity. A reused pid is `orchestrator_pid_gone` at once |

Flow walkers, shell nodes, lock files and local models already checked identity.

**A dead edit-claim owner no longer fences its paths forever.** A worker that
died without release (SIGKILL, crash, reboot) left a managed claim that
blocked every later edit worker on those paths. Each later worker waited out
its admission wait and failed. The quarantine update was rolled back with the
conflict, so the claim stayed. Now a claim whose owner process is gone, or
whose pid names another process, is released, and the audit records
`owner_dead`. Files that the dead writer changed stay in the tree for the
next worker. One Mac had four such claims, the oldest from 2026-09-16, three of
them on a whole repository (`.`).

**A settlement no longer fails on a busy budget lock (file store).** The file
store's job budget lock failed at the first contention, but in 1.39 a worker
that waits for admission takes that lock each second. A settlement that met
it raised `BudgetBusy`, so the earlier attempt stayed unsettled and the waiter
waited out its 900 s limit. The lock now waits up to 10 s for its holder,
which keeps it for milliseconds. A test found this in 2 of 8 full-suite runs;
after the fix, 0 of 6.

**The claims database no longer grows with each renewal.** Each claim renewal
(each ttl/3, about every 0.7 s per holder) wrote an audit row. One Mac had
1,367,553 of them, in a 445 MB file. Renewals write no audit row now. The
first start of 1.40 drops the old renewal rows and compacts the file. On a
copy of that file this took 0.48 s, and the file went to 1.9 MB.

## v1.39.0 — 2026-10-08

**Parallel workers under a job cap queue instead of failing.** Before, an
attempt failed admission when only an earlier attempt of the same job had not
reported yet. Four parallel workers under an elapsed cap thus gave one run and
three failures. Now:

- `BudgetUnsettled` (a `BudgetAdmissionError`) marks the case that can clear:
  only unsettled earlier attempts make a total unknown. The attempt waits and
  tries again each second. The wait ends after
  `payload.budget_admission_wait_seconds` (default 900), on a lost lease, or
  on a cut.
- An exhausted cap, or an unknown that can never settle (no allowance, or a
  settled unknown), still fails at once.
- Reserve, adopt and the pending mark stay one atomic step under the dispatch
  lock, so a sibling never counts a reservation beside an unsettled attempt.
  The cap rules do not change.
- `BudgetBusy` (a `RuntimeError`) marks a held budget lock on the file store.
  Two workers that admitted at the same moment could fail with "budget busy";
  the wait now retries it.
- A child enqueue is not refused for an unsettled sibling.

**A judge's PASS binds to the files that it reviewed.** In a Codex benchmark,
four judges passed, and then a repair worker that a stop had missed edited
the shared helper. When the code nodes of a run declare `files`:

1. A judge waits until no live edit claim of another worker overlaps those
   files (`defaults.review_wait_seconds`, default 900).
2. Its result records `reviewed` (digest, count, per-file hashes). A PASS on
   files that changed during the review becomes PARTIAL, with the paths.
3. At a passing end, a reviewed file that changed after its PASS ends the run
   `failed` ("stale review").

Live proof: a judge waited 69 s for a Codex writer that held the checkout,
started 1 s after the writer released its claim, and recorded the hash of the
writer's final text.

**Routed workers under a job cap start again.** A launch stamps the budget
allowance before routing chooses the model, so its billing was "unknown".
Routing then set the task billing to "plan" or "api", and each routed worker
under any job cap failed before dispatch: "budget allowance billing conflicts
with invocation". This was also in 1.38.0. Routing now moves the allowance to
the routed billing (`rebill_allowance`). The bounds stay, a plan route has a
known zero marginal charge, and other charges do not carry over. A
`budget_max_usd` cap on a routed launch is still refused at launch, because
the billing is not known then.

Live proof: two routed Codex workers under a 300 s elapsed cap with a 120 s
timeout each. The second worker waited from 16:55:40 until the first settled
at 16:55:59, then ran. The job completed. The same launch on 1.38.0 failed
both workers in one second.

**Test hygiene.** The flow tests wait for a detached walker to free
`walker.log` before they delete their root (Windows WinError 32). The gate
lease test uses a 4 s lease; a 2 s lease lapsed once on a CPU-starved runner.

**Edit-admission renewals are recorded at most each 10 s.** The renewal rate
does not change.

## v1.38.0 — 2026-10-08

**A flow stop now reaches a worker that queues for edit admission, and the
reply says when the stop has taken effect.** In a Codex benchmark, a pilot
stopped a map run. A repair worker that queued behind another job's claim
got admission after the stop, launched Codex, and edited files for five
minutes. Three defects stacked:

1. `cut_task` saved its `failure_cut` marker before its cancellation request.
   The request failed once (the store was busy), and each retry saw the
   marker and returned `pending` with no request. The store had the marker,
   but no cancellation target and no receipt. A retry now finishes a
   half-done cut. `_cut_jobs` cuts each task separately and writes each
   failure to the walker log, where before it dropped all errors.
2. The edit-admission wait ran before the task's cancellation scope, so it
   could not see a task cut. The wait now runs in that scope, checks every
   0.5 s, and exits without a launch.
3. Each waiting worker wrote an `edit_admission.waiting` event every 50 ms
   (16,465 rows in the benchmark store). The wait now writes one event per
   change of holder, and one each 10 s.

Stop and cut are cooperative. Their reply, and the summary of each stopped
run, now has `settled`, `open_work` (child runs and tasks that can still
write), and a `note` while work is open. `wait` on a stopped run returns when
that work settles, and cuts the open tasks again while it waits.

**The elapsed budget text says what the cap adds up.** `budget_max_elapsed_seconds`
counts worker-seconds over all attempts, not wall time. Four parallel 180 s
workers need 720. While an earlier attempt has no settled elapsed time, a new
attempt is refused (it does not wait). The cap rules do not change.

The three fixes below were prepared as 1.37.1 and ship in this release.

**The explicit-trigger hook now routes by the shape of the work.** A prompt
that names Puppetmaster but has no specific intent got the directive "This
warrants a read-only analysis pass ... fan it out to a swarm". A benchmark
pilot with a repair task thus ran a planning swarm first and never used a
flow. This contradicts the installed rules ("Fan out with one flow"). The
directive now gives three routes:

1. Independent units that each need a build and a check: one
   `puppetmaster_flow` graph with a `map` node, a check per item, and a fail
   edge back to its build.
2. One coupled change: `puppetmaster_start_implement`.
3. Read-only analysis only: `puppetmaster_start_swarm`.

The write directive now gives routes 1 and 2 with equal weight. Before, it
said "a single implementation task" first.

Role inference also changed. "repair" and "finish" now count as write verbs.
The earliest match in the prompt now selects the role. Before, the first
pattern in list order won. The benchmark prompt starts with "Repair", but
the word "plan" in a JSON token about 1,800 characters later selected the
planning role. A security mention anywhere still selects the security role.

**`max_output_bytes` says what it counts.** The cap counts the whole worker
CLI output stream (stdout plus stderr). This includes JSON events, tool calls,
and tool output, not only the answer. Small caps stopped all five benchmark
attempts before their time limits. The MCP and CLI help now say this. Each
blocked receipt has a `counted_stream` field.

**A continued flow sends the updated task.** With `continue_from`, a changed
node task, and no input, the job goal had the new task, but the resumed
worker got an empty `Follow-up request:`. The worker repeated its old work.
Each flow session now records a digest of its rendered task (`task_sha`). A
resumed node in a continued run gets:

- the follow-up input, when there is input;
- the updated task, when the task changed or the session has no digest;
- the task again, when there is no input and the task did not change.

## v1.37.0 — 2026-10-08

**New output style: `ste` (ASD-STE100 Simplified Technical English).**
`PUPPETMASTER_OUTPUT_STYLE=ste`, or `payload.output_style: "ste"` for one
task, tells workers to write controlled-language prose:

- one thought per sentence, with the condition before the command;
- a maximum of 20 words in a procedural sentence and 25 in a descriptive
  sentence;
- active voice, simple tenses, and only can, must, and will as helping verbs;
- no contractions, semicolons, or "-ing" forms (except in technical names).

Code, identifiers, paths, quoted text, and official names stay exact. JSON
keeps its schema. The style emulates the shape of the standard, not its
dictionary. It constrains form, not reasoning. `docs/OUTPUT_STYLE.md` has
the full rule set.

## v1.36.0 — 2026-10-08

**An operator can keep the sessions of all fresh Codex workers.** A Codex
benchmark needs the raw session of each worker. The registry setting
`payload_defaults.ephemeral=false` applies only when Puppetmaster selects
that registry model. An unpinned Codex start with routing off uses the
configured Codex model with no registry defaults, so it ran `--ephemeral`.

- New: `PUPPETMASTER_CODEX_EPHEMERAL=0` keeps the session of each fresh Codex
  worker, and `1` makes each fresh worker ephemeral. Another value fails the
  launch.
- Precedence: a resume keeps its session. Then an explicit
  `payload.ephemeral` wins, then a review loop keeps its session, then the
  operator setting. Without the setting, the default does not change.
- Each Codex receipt records `ephemeral_source`: `resume`, `payload`,
  `review_loop`, `operator_default`, or `default`.
- Fix: the app-server path (`native_steer`) always started an ephemeral
  thread, even when the receipt said that the session was kept. It now
  starts the thread that the receipt reports.

## v1.35.1 — 2026-10-08

**A helper reap that misses its teardown budget is no longer reported as a
lost helper.** Each read connection first sweeps one idle readonly helper,
with a budget of 50 ms. Under load, a helper did not exit within 50 ms
after SIGTERM. It then got SIGKILL and a wait of 0 s, so the reap timed
out, and the registry logged the warning "Readonly cleanup retained: reader
teardown timed out". The registry kept the token, and its next sweep reaped
the process (20 of 20 in a reproduction). Thus nothing leaked, but the
warning looked like a leak.

- `close()` now raises `ReapDeferred` (a `ReadTimeout`) when the helper got
  SIGKILL but was not reaped within the budget.
- The registry logs `ReapDeferred` at debug level. Every other teardown
  failure stays a warning.
- New tests use a real child process that ignores SIGTERM. They show the
  deferred reap, the debug log, and the reap by the next sweep.

**A budget refusal now names its case.** The text was
"max_elapsed_seconds: indeterminate or exhausted" for both cases. In a
Codex canary, three of four parallel workers failed with it, and the cause
was not clear from the text.

- "indeterminate" now says that an earlier attempt of the job has no
  settled value, because it runs now or ended without a final report. Under
  a cap, the job admits a new attempt only after each earlier attempt
  settles.
- "exhausted" now gives the new total and the cap.
- The admission rules do not change.

## v1.35.0 — 2026-10-08

**The Puppetmaster hooks claim the pilot's file edits during a flow.** In
1.34.0, the pilot had to call `claim` before it wrote a shared file. Codex
saw the same failure again in a second canary, with three files from the
pilot. A rule cannot make a pilot remember each claim. Now the host does it.

- A new claim hook (`python -m puppetmaster.claim_hook`) runs after each file
  edit by the pilot:
  - Claude Code: `PostToolUse` on `Write|Edit|MultiEdit|NotebookEdit`.
  - Codex: `PostToolUse` on `apply_patch`. The hook reads the file headers
    of the patch.
  - Cursor: `afterFileEdit`.
- `puppetmaster install-hooks` adds the hook for each host. Codex runs a new
  hook only after you review it once.
- A flow walker writes a small entry for each top run that it walks
  (`walking-flows/` under the app state root) and removes it when the walk
  ends. The hook finds the walking runs over the edited file with one
  directory listing, and claims the path relative to the checkout root.
- The hook does nothing when no flow walks. It does nothing in a
  Puppetmaster worker (`PUPPETMASTER_WORKER=1`), so a worker's writes stay
  visible to its gate. It never fails the host and writes nothing to stdout.
- Cost: about 40 ms per pilot edit with no walk, about 65 ms with a walk,
  and no model call. Workers do no extra work.
- An edit hook cannot see a file that a shell command writes. The pilot must
  still claim such a file. The rules and the flow tool description say this.

Proof: real Codex `apply_patch` and real Claude Code `Write` and `Edit`
calls, with the rendered hooks, claimed their files in a walking run. A
Claude Code session with `PUPPETMASTER_WORKER=1` claimed nothing.

## v1.34.0 — 2026-10-08

**The pilot can claim the shared files that it writes during a flow run.**
Codex found this in a canary on 1.33.3. The pilot created
`preview_world.py` after the disjoint region workers launched. The shared
tree showed the new file in the delta of each worker that ran at that time.
It was not in any declared scope and was not dirty before the run, so the
write_scope gate failed the workers. The tree cannot show who wrote a file,
and a script that a worker runs also writes files that the worker never
names. Thus the gate cannot exempt every new file that the worker did not
name.

- A new flow action, `claim` (`puppetmaster flow claim <run_id> <paths...>`,
  or MCP `action: "claim"` with `paths`), records the pilot's own paths or
  globs. A claim holds for the full run, including its map items.
- A worker gate does not charge a claimed path that the worker's own events
  never named, and lists it under `pilot_claimed`. A claimed path that the
  worker named still fails. A new file that nobody claimed or declared
  still fails.
- A Puppetmaster worker process cannot make a claim.
- The flow tool description, the installed rules, and `docs/FLOWS.md` tell
  the pilot to claim a file before it writes in the checkout of a running
  flow.

## v1.33.6 — 2026-10-07

An audit checked each fix from 1.32.3 to 1.33.5 against all nine adapters.
It found these gaps.

**A worker effort that an adapter cannot apply is not recorded as applied.**
fx reads its effort only from its own `settings.json`. The `local` adapter
runs no model. Before this release, both adapters recorded the operator
effort (for example `high`, `operator_enforced`), but no effort reached the
worker. These adapters now record `reasoning_effort_source:
adapter_unsupported` and no effective effort. With
`PUPPETMASTER_WORKER_EFFORT_POLICY=enforce`, task creation refuses such a
worker before launch.

**fx failures get a failure class.** Before this release, every failed fx run
reported `fx_exit_code`, so routing could not see a rate limit or a logout.
Puppetmaster now reads the class from fx stderr, the typed `error` code
(`RateLimitExceeded` becomes `rate_limit`), and `auth_failure` or
`MissingCredentials` (both become `not_authenticated`). It never reads the
answer of the worker. An error that has no class stays `fx_exit_code`.

**Hermes failures do not read the answer of the worker.** After a turn,
Hermes writes only the answer to stdout and writes errors to stderr. The
classifier read both, so an answer that mentioned a 401 or a rate limit could
give a wrong class. When stderr has the `session_id:` line of a completed
turn, the classifier now reads only stderr. Setup failures still go to
stdout and still classify. The real Hermes messages "No inference provider
is configured" and "No API key found for provider" are now
`not_authenticated`. Before this release, they gave no class.

**A resumed fx run that times out keeps its session.** The timeout receipt
records the session that the run resumed, so a follow-up can continue it.

## v1.33.5 — 2026-10-07

**A spurious macOS descriptor open no longer fails a metadata read.** On
macOS the read helper opens a quiet store through `/dev/fd/N`. Under load,
SQLite now and then fails that open with "unable to open database file",
although the descriptor and the source are unchanged and the same open
succeeds at once. About 1 in 1600 reads at 16-way load failed this way.
`list_job_summaries` and the other projection reads then returned a bare
`unavailable` page with no retry hint, the same answer as a store with no
tables. Marionette refused such a read as a changed view (409). The helper
now retries this one error up to five times. Any other error, or one that
persists, still raises. Under the same load, 9600 reads gave no failures.

**`await` with `summary: none` returns the state only.** While a job was not
terminal, the reply also had an empty `summary` key in this mode. It now
has no `summary` key until the job is terminal and the mode asks for one.

## v1.33.4 — 2026-10-07

**A failed Codex skill-bundle swap keeps the old bundle.** When the worker
home's builtin skill bundle was replaced (after a Codex upgrade or a damaged
bundle), a failure of the final rename deleted the original bundle in
cleanup. The home then had no bundle at all. The original now goes back in
place, the call returns False, and the next start retries the install. The
original is deleted only after a new bundle is in place. Found by Codex
fault injection, not seen in a real run.

## v1.33.3 — 2026-10-07

**A unit's generated outputs belong in its declared files.** Flow map items
share one checkout, so a write_scope gate charges a worker for every new file
that appears during its window and that no peer declared. Renders or reports
that a unit's own check writes, if undeclared, failed the gate of whichever
worker saw them, even though that worker never wrote them. The flow tool
description, installed rules and `docs/FLOWS.md` now say to declare each
unit's output directory as a glob (`renders/{{item.id}}/*`), keep those
directories disjoint, and give shared assembly outputs to one integrate agent
after the map. Gitignored outputs are never judged.

The gate failure now says where and whether: `wrote 6 file(s) outside
declared scope: renders/region_000 (2), renders/region_003 (2),
renders/integrated (1), 1 more; 5 never named by this worker's own events`,
with `out_of_scope_dirs` and `out_of_scope_unnamed` in the gate detail.
Enforcement is unchanged.

**A refused Cursor catalog cache write keeps the fetched catalog.** On
Windows, replacing the shared catalog cache fails while another start is
reading it without the lock. 1.33.2 then dropped the catalog it had just
fetched, and that start fell back to the SDK's own rate-limited model check.
The cache write is now best effort, and the start keeps its catalog.

**Windows file locks treat a delete-pending lock file as busy.** When one
holder released a Puppetmaster file lock while a contender still had the file
open, Windows refused the next O_EXCL create with `PermissionError`, not
`FileExistsError`. The error escaped the lock, and 16 parallel Cursor starts
lost their shared catalog to it. The lock now waits and retries, as it does
for a held lock. On POSIX, a `PermissionError` still raises.

## v1.33.2 — 2026-10-07

**Parallel Cursor SDK workers share one model catalog.** The Cursor SDK
checks a local agent's model against `GET /v1/models` before every start.
That endpoint allows 30 requests per minute per account, and 81 fan-out
worker starts on this machine failed with "exceeded the rate limit of 30
requests per minute for the get_models endpoint". The SDK reads
`CURSOR_SDK_LOCAL_MODEL_CATALOG_JSON` instead when it is set.

Puppetmaster now caches the catalog per API key. The cache file is named by
a key hash and never holds the key. One process at a time refreshes it,
every 10 minutes, and a failed refresh backs off for a minute. Implement,
analyze and readiness-probe starts receive the cached list.

The SDK still validates the model. A model missing from the cached list (for
example one added to the plan since the last refresh), an opt-out with
`PUPPETMASTER_AUTODISCOVER=0`, or a failed refresh leaves the SDK to fetch
the list itself, as before. Live check: 40 parallel real SDK starts made one
catalog request in total and none was rate limited.

**A resumed Claude Code run is not charged the whole session's cost.** Claude
Code's `total_cost_usd` is the session's cost to date, including on
`--resume --fork-session`. Live check: three resumes reported $0.0613, then
$0.0670, then $0.0725, each the previous total plus that call's own $0.0055.
Its usage counts are the invocation's own. The usage ledger recorded that
total as a resumed attempt's cost, the Claude counterpart of the Codex resume
fix in 1.32.4. A resumed Claude Code attempt now records its own tokens with
the cost unknown, priced from those tokens like any unpriced attempt.

**Claude Code, Cursor and Antigravity failures are classified from
diagnostics, not the worker's transcript.** As with Codex in 1.32.5, these
adapters classified stderr plus their whole JSON stdout, which is the
worker's own output. A failed worker that discussed a 401 handler, rate
limits or network timeouts could read as logged out, rate limited or
offline, and auto-routed work then fell back to another model. A shared
`json_output_diagnostic` keeps non-JSON lines and each adapter's error
fields only:
- Claude: error results and `error` codes;
- Cursor: status, errors, and the result only on `status: error`;
- Antigravity: `error` and `status`.

Hermes still classifies its plain-text stdout, where its real errors appear.

## v1.33.1 — 2026-10-07

**Parallel Codex workers no longer break the worker home's builtin skills.**
From Codex's N16 canary: stock Codex reinstalls its builtin skill bundle
(`skills/.system`) at startup when the bundle's marker is missing or stale,
by removing the directory and writing it again. Parallel workers starting in
one fresh or newly upgraded worker home all did that at once. The last one
wrote the marker over a partial bundle, and no later start repaired it (a
stock reproduction with 16 parallel starts left 41, 1 and 1 of 49 files).
Puppetmaster now installs the bundle once per Codex binary before a worker
starts in the lean home, fresh or resumed. It runs stock
`codex debug prompt-input` in a private, credential-free home and swaps the
result in under the home lock. A bundle that no longer matches the recorded
install is reinstalled, so an already damaged home repairs itself. Workers
find a current marker and skip their own install. Jobs are not serialized:
only the sub-second install is.

**Catalog effort defaults are not caller pins on an explicit model.** From
Codex's 1.33.0 review: pinning a model whose registry entry carries an effort
in `payload_defaults` (`reasoning_effort`, or an effort in `extra_args` /
`params`) recorded that effort as the caller's (`requested_reasoning_effort`
set, source `caller`). It therefore beat `PUPPETMASTER_WORKER_EFFORT`, and
under `enforce` it refused a task the caller never pinned. Auto-routed tasks
already kept the two apart. Effort provenance is now stamped from the caller
payload where catalog defaults merge, so such a task runs the operator or
swarm default with `requested_reasoning_effort` null, as documented. Without
an operator setting, an explicitly pinned model with a catalog effort now
runs `medium`, like a routed one.

## v1.33.0 — 2026-10-07

**Operators can set the worker effort.** From Codex's fixed-profile
experiments: an unpinned worker always requested `medium`, so a benchmark
that runs every worker at high had to put an effort pin in its prompts.

- `PUPPETMASTER_WORKER_EFFORT` (`low`, `medium`, `high`, `xhigh`) replaces the
  `medium` default for unpinned workers, in the process that creates the
  tasks (MCP server, CLI, flow walker). An explicit caller effort (task
  payload, flow node, lane or `defaults.effort`) still wins.
- `PUPPETMASTER_WORKER_EFFORT_POLICY=enforce` runs every worker at that
  effort. A flow naming a different effort, lane or `escalate` fails
  validation. Any other conflicting pin is refused at task creation, before
  launch.
- Every worker task records `reasoning_effort`, `requested_reasoning_effort`
  and `reasoning_effort_source` (`caller`, `operator_default`,
  `operator_enforced`, `swarm_default`). The setting covers cold and resumed
  workers and flow judges, and the stamp happens before launch, so the
  recorded request matches the CLI argv.
- An invalid or incomplete setting fails task creation with the reason.
  Without the setting, behavior is unchanged.

**Windows lock release survives a concurrent reader.** Releasing an
interprocess lock (the flow run lock, policy writer locks) failed with
`WinError 32` when a contender had the lock file open to read its owner, and
the error ended the flow walk. Releasing and stale recovery now retry that
sharing violation briefly.

## v1.32.5 — 2026-10-06

**Accounting keeps doubtful facts doubtful, and a traceback is not a logout.**
Four fixes from Codex's 1.32.4 findings:

- **A replayed request with different counters is disputed.** Codex usage
  summed the first record seen for each `response_id`, so reversing two
  conflicting replays changed the total. An identical replay still counts
  once. A conflicting replay leaves each disagreeing counter NULL, in either
  order, and is listed in `usage_disputed_fields` with the conflict
  `response_id_replay_conflict`. A `response_id` also recorded under another
  turn is not attempt-local evidence: every counter is NULL and the conflict
  is `response_id_in_other_turn`. On 371 real turns in 251 local rollouts,
  neither conflict appears and the 53-request resumed run sums as before.
- **Usage quality reaches the ledger.** Ledger usage observations carry
  `quality` flags (`partial:<field>`, `disputed:<field>`, `conflict:<name>`,
  `unlinked:<reason>`), so a ledger-only consumer sees the anomalies the
  verification artifact records. An empty `quality` is not written, so
  unflagged records stay readable by older releases. Finality is unchanged.
- **Pricing does not price unknown counts.** Registry pricing folded a NULL
  billable counter to 0 and priced cached > input. A task with an unknown
  input, output or reported cache counter, or with cached input above input,
  is now unpriced. Its `api_equivalent_cost_usd` is NULL, and
  `usage_unknown` / `usage_invalid` name the cause. Plan marginal cost still
  settles at $0, and a reported provider cost still prices.
- **Authentication needs an explicit diagnosis.** A bare `auth` or `login`
  anywhere in the output classified a failure as `not_authenticated`, so a
  traceback through `production_authority` read as a logout, and an
  auto-routed task fell back to another model. The classifier now needs an
  explicit diagnosis: not logged in, 401, unauthorized, an auth / login /
  token error, failure, expiry or revocation, a request to re-authenticate,
  or an invalid key. It ignores traceback frame and quoted source lines. The
  Codex adapter also stopped classifying the worker's own transcript
  (`item.*` events). It classifies stderr, non-JSON stdout lines and `error`
  events.

## v1.32.4 — 2026-10-06

**Resumed Codex runs report their own usage.** From Codex's live finding:
`codex exec resume` reports session-cumulative `turn.completed` usage, and that
total omits the request made just before a compaction. Neither the total nor
the total minus the previous run is the attempt's usage.

- **Usage comes from the rollout's per-request records.** Puppetmaster records
  the resumed session's turn ids before launch. After the run it sums the
  unique `response_id` usage records of the one new turn. The
  `turn_token_usage` / `thread_token_usage` snapshots only cross-check the sum.
  On a real 53-request resumed run, this matches the request sum exactly
  (input 5,229,089, cached 5,059,968, output 29,635, reasoning 8,659). The SDK
  reported 11,986,684 input.
- **Receipts say where counters came from.** Codex receipts now carry:
  - `usage_scope` (`attempt` / `unknown`);
  - `usage_provenance` (`rollout_token_usage_records` /
    `sdk_turn_completed`);
  - `rollout_turn_id` and `rollout_request_count`;
  - `usage_partial_fields` and `usage_conflicts`, which flag snapshot
    mismatches and cached > input;
  - the SDK's own numbers as `sdk_*`, with `sdk_usage_scope`
    (`session_cumulative` on resume).
- **Unknown stays unknown.** A resumed run with no rollout, no new turn, or
  more than one new turn reports NULL counters and `usage_unlinked_reason`.
  It never reports a session total, and its ledger row does not settle as
  final. An unknown per-request counter leaves that field NULL. A cold run
  without `turn.completed` usage reports NULL `tokens_in`, not 0.
- Cold runs keep their attempt-local SDK usage unless a linked rollout sum
  replaces it.

## v1.32.3 — 2026-10-06

**Failures keep their cause.** Three fixes from Codex's live findings:

- **Flows keep a failed launch's cause.** When a worker died at startup, the
  node reported the task's state ("task queued") or the error from adopting
  the half-started job, and dropped the launch error. The step now reports the
  launch error first, then the task state and any adoption error, and lists the
  worker's durable startup logs (`startup_error-worker-<role>-*.log`) in
  `logs`. A successful flow is unchanged.
- **A failed Codex login check is not a logout.** `codex login status` exiting
  non-zero, timing out, or printing output Puppetmaster does not recognize now
  reads as unverified (`codex_login:unverified` plus the cause), not "not
  logged in". It still is not dispatchable; only Codex saying so is a logout.
- **A Codex timeout keeps its thread.** The timeout receipt now records
  `thread_id` and `ephemeral`, so a follow-up can resume a persisted thread that
  timed out instead of starting fresh. The id is recorded only when the stream
  shows exactly one `thread.started` id (and, on a resumed run, the one
  resumed); the resolver still checks the session is on disk. The timeout stays
  a failure.

## v1.32.2 — 2026-10-06

**Receipts stay immutable under repeats and races.**

- A live-WAL observer read that opens just as the last writer checkpoints
  and removes the WAL pair is retried as a cohort turnover. 1.32.0 surfaced
  it as a hard `unable to open database file`.
- A dispatch receipt's linked stdin copy is immutable too. 1.32.1 wrote the
  copy before claiming the receipt, so a repeated or racing call for the same
  attempt and sidecar was refused a receipt but still rewrote the first
  receipt's stdin copy. The receipt is now claimed exclusively first, and the
  copy is created exclusively; a leftover copy is never overwritten (the
  receipt then records `redacted_copy: null` and keeps the hash). Reported by
  Codex.
- The output-limit verification payload names its `dispatch_receipt` too
  (1.32.1 carried it on every other CLI verification payload).
- `PUPPETMASTER_READER_COORDINATION_DIR` overrides the machine-wide root for
  readonly-helper spawn coordination. The test suite sets it, so its child
  processes are isolated too, not only the test process.
- The concurrent-wake event test checks the wake against a 10 s timeout with
  a 5 s bound; a loaded Windows runner once took 1.125 s against the old 1 s.

## v1.32.1 — 2026-10-06

**Attempt-bound evidence.** Every capture of a worker attempt, including the
ones written after its call returns, stays with that attempt, and every launch
leaves an immutable dispatch receipt.

**Final captures stay with their attempt.** Captures an adapter writes after
its call returns (stdout/stderr tails, Codex events and last message, timeout
captures, patch sidecars) now land under the attempt that produced them,
`tasks/<task>/invocations/<nonce>/`, like the live log. In 1.32.0 they still
went to the flat task directory, where a second attempt of the same task
overwrote them and left the first attempt's verification pointing at the
second attempt's bytes. The attempt stays bound until the next invocation
opens or the worker's execution scope ends.

**Dispatch receipts.** Every CLI worker launch writes
`<sidecar>.dispatch.json` beside its attempt's captures, once and never
rewritten: the final argv and stdin (secret-redacted; stdin also as the
SHA-256 of the exact bytes, with a redacted copy), allowlisted home and config
references (`CODEX_HOME`, `CLAUDE_CONFIG_DIR`, `HERMES_HOME`, Puppetmaster's
own ids; no other environment), and the child's and parent's pid with kernel
start identity. Verification payloads name it as `dispatch_receipt`.

**Test isolation.** The test suites now use their own readonly-helper
coordination locks. Production serializes helper spawns machine-wide through
one lock under `/tmp`, so parallel test processes and a running Marionette
stalled each other's reads.

## v1.32.0 — 2026-10-06

**Solo first everywhere, honest attribution, and a leaner core.** Pilots on
Claude Code and Codex get the same sizing gate Marionette has; observer reads
stop blocking writers; write_scope charges a worker only for its own writes;
every adapter verb was smoke-tested live; about 4,400 lines of unwired code
are gone.

**Sizing gate measures a unit before it fans out.** A unit count alone no
longer hands off: before any unit is done the gate stays solo unless the
calibration carries a per-unit cost (`per_unit_s`) at or above `min_unit_s`
(provisional 20 s). Once a unit is done it uses the measured pace; many
substantial units hand off as the quality crossover when that finishes
sooner, and small units stay solo.

**Host hooks: sizing advice on plan updates.** `install-hooks` writes a Claude
Code `PostToolUse(TodoWrite)` hook and a Codex `$CODEX_HOME/hooks.json`
(`--target codex`). When the plan grows past the solo falloff the pilot gets
the gate's decision once per turn. The user-prompt hook no longer injects a
delegate directive from prompt wording; naming Puppetmaster still does.

**Edit workers state a verdict.** The implement report contract asks for a
terminal `VERDICT: PASS|FAIL|PARTIAL`. A write-capable run that reports FAIL,
PARTIAL or no verdict is degraded with the reason.

**Readonly observer reads join a live WAL.** A live store is read by joining
its committed WAL snapshot (`mode=ro`, no byte-range lock), so dashboard, CLI
and ownership reads no longer fail or make writers SQLITE_BUSY while a job
runs. On POSIX the helper decides this itself and fences the read by
device/inode over the main file and both sidecars; on Windows the retry into
the snapshot, which used to be for worker attach only, now covers observer
reads too. A cohort missing a sidecar still fails closed. In live mode the
promise is "never changes database content" (a WAL reader records read marks
in `-shm`).

**write_scope charges a worker only for writes it plausibly made.** The
worker's own event stream (Codex `file_change` and command paths, Claude Code
edit tools) decides attribution; a path that was already dirty and that the
worker never names is excused as a concurrent change. A host appending to an
untracked file in the repo root no longer fails every lane.

**A model allowlist on a direct adapter run routes within it.** An allowlist
used to be ignored without `--auto-route`, so a run allowed only
`claude-code/opus-5-5` ran the adapter default.

**Rules are solo-first in every surface**: installed rules, repo `AGENTS.md`
and the Cursor rule description.


**Direct adapter verbs fixed by a live smoke of every adapter.**

- `puppetmaster codex` (and the MCP `puppetmaster_codex` tool, which runs it)
  no longer defaults to `gpt-5.4-mini`. That stale pin failed closed against
  current registries; unpinned runs now use the model in your Codex config.
- `puppetmaster agentic` without `--model` routes within the agentic registry.
  It used to fail `no_model`, and the failure re-route then raised "task is
  missing durable registry_path authority" over the real error. Re-routing now
  skips work the router never placed (a routed task that lost its registry
  still fails closed).
- A CLI run whose job failed exits 1 even when its artifacts only rate
  "degraded"; a Hermes run that hit a provider 401 used to exit 0.
- `preflight --live` fails an adapter whose CLI is not installed (credentials
  alone read as ready, then the worker died `missing_cli`), and Hermes now gets
  a real one-shot probe, so a provider 401 blocks instead of passing unprobed.

**Each invocation keeps its own captures.** A task's live and stdout captures
now go under `tasks/<task>/invocations/<nonce>/` while an invocation is open,
so a second invocation in the same run (a retry, a fresh session after an
unavailable resume) no longer truncates the first one's capture. CLI
verification payloads carry `attempt_id` beside `live_log`, naming the
immutable ledger row (`list_attempts`) that the invocation's usage
observations already key on; completion intents reach it through their
artifacts. (The agentic worker records one ledger invocation per provider
turn; those link to their run by `run_id`.) Codex workers also end their options with `--` before the stdin
prompt, because `--image` is variadic and took a bare `-` as an image path.

**Flow hosts can own shell and walker processes.** `JobNodeExecutor(popen=...)`
takes a factory with `subprocess.Popen`'s signature. Shell nodes and the
default walker spawn launch through it, always in a new session (process group
on Windows), so a host can bind the exact process group to its own runtime and
deadline before the command runs; stop, cut and timeout still kill that group.
Without a factory nothing changes.

**Unwired half-built code removed.** Each of these had no production caller;
the tests that only exercised them are gone or moved to local helpers.

- Gist admission loses `admit_gist`, `reject_gist`, `build_pending_gist` and
  the Wave-2 selective unfold (`unfold_shared_context`,
  `format_unfolded_for_injection`, `normalize_context_level`, the
  `CONTEXT_LEVEL_*` constants). `maybe_admit_finding_as_gist` was always the
  real admission path, so no pending gist ever existed in production and
  nothing was admitted or rejected through that API; it also no longer copies
  the `summary_ref` / `raw_ref` unfold pointers. Peer injection filtering
  (`is_admitted_for_shared_context`, `filter_shared_context_artifacts`) is
  unchanged, including its refusal of non-admitted and coordination-protocol
  gists.
- **Two breaking key removals.** `status_snapshot()["outcome"]` no longer
  carries `diff_present`; it was a pure alias of `patch_artifact_emitted`
  (added in the diff-source outcome change below), which remains. The MCP
  start response no longer carries `pid` / `pid_deprecated`; `launcher_pid`
  and `orchestrator_pid` carry the same value and `pid_note` already told
  callers not to track by pid.
- Also removed: `receipt.record_host_delivery_observation` (call
  `metr_seams.record_host_observation`), `working_set.read_artifact_index`
  (the writer stays), the unused `session_commands` mappers
  (`can_composer_cancel`, `map_interrupt_to_cancellation`,
  `map_run_to_task_admission` — the ledger itself stays),
  `FileClaimRegistry.list_active` and `.sweep_expired` (expiry is already
  lazy inside acquisition; `audit_records` stays),
  `_delta_stream.iter_deltas` (the `deltas` CLI is the real reader),
  `output_style.resolve_output_style` / `apply_output_style` (superseded by
  `resolve_output` + `directive_for`),
  `adapters.registry.adapter_runtime_capabilities` with the
  `state_isolation` / `catalog_source` ClassVars, `ports.reserve_port` /
  `_port_is_free` (probe-then-bind is racy; `apply_worktree_ports` hints are
  what production uses), `state.ensure_state_dir` (call
  `fs_permissions.mkdir_private`), `rate_limit_state.is_quota_admission_error`
  and `provider_health.assert_no_secrets_in_health_state` (a test oracle, now
  a test helper).
- Five whole subsystems: named cells (`cell.py`, the `cell-status` /
  `cell-inspect` / `cell-tick` verbs and MCP `puppetmaster_cell_status`; no
  production code ever created a cell), the run journal (`run_journal.py`),
  the METR coordinator writers in the store (`bind_job_contract`,
  `set_job_wait_reason`, `hold_subgraph`, `veto_subgraph`, `resume_subgraph`,
  `set_task_wait_reason`, `claim_subgraph_writer`) with the never-true
  hold/veto/owner branches they fed and the `Job` fields only they set (older
  job JSON with those keys still loads), the routing-quality evaluation
  runner and its corpus, and the router's token-estimate calibration (measured
  sizing lives in the sizing gate's calibration file).

## v1.31.0 — 2026-10-05

**Fan-out cost parity: Codex workers no longer pay ~12k tokens of user context
each, pilots read less, flows never report a pass that built nothing, and a
sizing gate decides when to fan out at all.**

Measured on an 8-module fan-out probe (Codex gpt-6.1-sol high, the same model
and effort for every lane, every output passing its checks), interleaved with
native subagent runs: Puppetmaster 92.3 s and 92.7 s against native 105.7 s
and 100.1 s, with estimated input cost (fresh plus 0.1x cached) 17-31% below
native's. Two reps on a small synthetic fan-out; it is a direction, not a
benchmark result.

- **Codex pilots finally get Puppetmaster's rules.** `install-rules --global`
  wrote `~/.codex/instructions.md`, which current Codex never reads; it loads
  `$CODEX_HOME/AGENTS.md` (verified with a marker word: AGENTS.md answered,
  instructions.md did not). So no Codex pilot ever saw the flow, inline-edit
  or craft-armor guidance. The block now goes into `$CODEX_HOME/AGENTS.md`
  (your own content there is kept), and an old block is moved out of
  `instructions.md`. Re-run `puppetmaster install-rules --global`.
- **Installed pilot rules: solo first, fan out when it pays.** The rules told
  every pilot to start a Puppetmaster verb for any work touching 3+ files,
  to graph every directory first and to run doctor once per session; on the
  same probes that is what lost to native subagents (16 small modules
  through CodeGraph init, doctor, route_task and a 4-wave fan-out; a
  three-edit follow-up delegated). The block (about 6k characters, from
  10k) now says to work solo unless parallel workers clearly finish sooner
  or better, and when fanning out to use one flow with grouped map items,
  per-unit checks and craft armor. CodeGraph is for exploring unfamiliar
  code, doctor for failures. The worker exemption and trigger convention
  are unchanged.
- **Unpinned Codex workers run your configured model.** The built-in
  default was `gpt-5.4-mini`; on an account without it every node of an
  unpinned flow failed `model_unavailable`. Workers now use the top-level
  `model` from your Codex config, or no `-m` at all.
- **Lean CODEX_HOME for Codex workers.** Each fresh `codex exec` sends, on
  its first call, a developer/environment block built from CODEX_HOME (the
  skills list, memories, plugin recommendations, multi-agent instructions)
  whose per-turn metadata differs per process, so it is never a prompt-cache
  hit: about 12.4k fresh input tokens per worker, against about 3.3k for a
  native subagent that forks an already-cached parent thread. Workers now run
  in `~/.puppetmaster/codex-worker-home` (the user's config minus MCP
  servers, plugins, marketplaces, memories, hooks and notify; model, service
  tier, providers, profiles and projects kept; global AGENTS.md kept;
  memories and multi_agent disabled): about 2.6k fresh on the first call.
  `auth.json` is copied, never symlinked, and a worker-refreshed login is
  copied back only if the user's own file is unchanged. Resumed threads run
  in the home that holds them. Your AGENTS.md is kept without Puppetmaster's
  pilot block, and an unreadable file never blocks a launch.
  `PUPPETMASTER_CODEX_LEAN_HOME=0` opts out. In
  the probe, total worker fresh input fell from 89-112k to 45-67k.
- **Sizing gate** (`puppetmaster/sizing.py`, `puppetmaster sizing`): from a
  plan (units with status, `[parallel]` marking independent ones) and measured
  progress, decide `stay_solo`, `handoff` (solo is projected to overrun its
  horizon in time or context, and handing the remaining independent units to
  a flow map finishes sooner) or `delegate_upfront` (mass independent work).
  Calibration is a per-model policy file; every field is validated, and an
  unmeasured or invalid one stays at its labeled provisional value, with
  per-field provenance. The provisional upfront bar (16 independent units)
  follows the sealed voxel study's first consistent quality crossover, not a
  measured Puppetmaster result.
- **Flows: a failed node never ends in a pass.** A node that failed (a gate,
  a rejected pin) carried by an unconditional edge to an implicit end
  reported the run done/pass, so the pilot was woken with nothing built. The
  run now fails with the failing nodes named; an explicit end status still
  wins. A launch that raised before creating its task (an unregistered model
  pin) now surfaces its real error instead of "no task for <role>".
- **`puppetmaster_flow` documents itself.** The graph parameter carries the
  node shapes, the required adapter, templates and a validated fan-out
  example; a pilot in the probe had read flow.py source to learn the format.
- **Pilot diet.** MCP `puppetmaster_doctor` replies with counts and only the
  checks that are not ok (6.0 KB to about 2 KB), and
  `puppetmaster_route_task` with the pick, price and reason (7.3 KB to
  458 bytes); `compact: false` returns the full reply.
- **Honest delivery.** A write-capable run that changed nothing (no diff,
  patch or commit) is `degraded`, not delivered: a worker's "I can't proceed"
  had made a job look successful.
- **Findings written as `content`** keep their text as the headline; an
  audit swarm's 111 findings had collapsed into one "Unnamed item".
- **Dead code.** A two-swarm audit found about 270 lines of verified-dead
  code (unused helpers, superseded Bedrock Anthropic-body builders,
  compatibility aliases, a legacy machine-wide CodeGraph lock path). All
  low-risk items are removed; medium-risk ones wait on feature decisions.

## v1.30.0 — 2026-10-05

**Closing the gaps the voxel study measured: pilots read less, Codex cost is
priced honestly, large fan-outs attach without starving, craft-graded flows
end in a rubric judge, and flow nodes take per-role reasoning effort.**

- **Effort lanes.** Agent and judge nodes take `effort` (`low` through
  `xhigh`); `defaults.lanes` maps explore, code and judge to an effort; and
  `escalate` raises effort one step on each repair visit. On three real Codex
  repair loops, a low-effort build with escalation matched the medium
  baseline's pass path in similar time (71-83s vs 66-129s), so lanes ship
  opt-in with no default change. See `docs/FLOWS.md`.
- **Codex cache hits are priced as cache reads.** The Codex and Antigravity
  adapters record `cached_input_tokens`, which usage selection never read, so
  every cache hit was priced at the full input rate. A real build worker
  (97,124 in, 92,160 cached) showed an API-equivalent \$0.1043; it is
  \$0.0214. Frozen terminal receipts keep their recorded value.
- **Pilot diet.** MCP `status` and `artifacts` now reply compact by default.
  Compact status carries token and cost totals with a pointer to the full
  receipt and drops routing bookkeeping from task payloads. On a one-task job,
  status fell from 9.0 KB to 3.4 KB and artifacts from 24 KB to 4.2 KB; both
  scale with task count. `compact: false` and `refs: false` return the full
  payloads, and the CLI defaults are unchanged.
- **SQLite attach joins a live WAL.** Worker attach used the readonly helper,
  which only opens a database with no live connection and a checkpointed WAL,
  and spent the whole 25s attach budget waiting for one. Behind a live writer
  cohort that moment may never come; late attachers in the 32-worker stress
  run timed out on Ubuntu. With both sidecars on disk, attach opens the
  existing file read-write (no create, no `journal_mode`) and validates schema
  and identity there. A quiet, legacy or damaged store still goes through the
  helper untouched. 32 attachers behind a live writer took 25s each; they now
  take 0.15s.
- **File locks: waiters judge a fresh lock by `stat`.** On Windows a waiter
  that opened the lock file to read its age blocked the owner's delete; the
  owner's release swallowed the error and the lock leaked for its full TTL.
  A lock modified well inside its TTL is now judged fresh without opening it.
- **Installed pilot rules.** When a result is graded by craft (how it looks,
  reads or feels) and not only by a test, a flow ends in a shell check that
  produces the observable result and a judge whose task is a numbered rubric
  from the request, with a bounded FAIL edge back to the build, per item under
  `map`. The study's quality losses were craft and readability, and no run
  rendered and judged its output.

## v1.29.1 — 2026-10-05

**A long job goal no longer fails the launch in memory retrieval.**

- `retrieve_memory` on the SQLite store filtered candidate memories with one
  OR'd `instr()` clause per distinct goal term. A goal with roughly a thousand
  distinct words exceeded SQLite's expression depth limit, and the
  `OperationalError` inside `Orchestrator.run` failed the job before any worker
  started. One `EXISTS` over a JSON array of the terms selects the same rows at
  constant depth.
- Memory is no longer queried when no worker spec wants it, so
  `disable_memory` avoids the query entirely instead of running it and
  discarding the result.
- The repository census given to read-only workers skips hidden directories.
  Tool state such as `.pm-jobs` and `.puppetmaster` sorted first and filled
  the 100-path sample, so real source never appeared.
- Installed pilot rules: an edit the pilot can already state exactly is made
  inline, not handed to a worker. In the voxel study a pilot sent three fresh
  workers to change one integer each.

## v1.29.0 — 2026-10-05

**Flow graphs: the pilot writes one graph and is woken only when it is done, failed, stuck, interrupted or waiting at a gate. Nodes are durable jobs that resume their own sessions; `map` fans out per-item flows.**

In the sealed voxel study the pilot's own bookkeeping was a large share of
Puppetmaster's loss. Writing manifests, launching, polling receipts and
integrating by hand put the first worker at 92s against native's 43s. The
post-graph integration took about 115s against 40s, and every follow-up
started fresh workers that re-read 30-100k tokens. Flows move that control
loop out of the pilot. The graph format (nodes, ordered first-match edges,
per-edge loop budgets, verdict routing, gates, wake-on-event) follows a design
from a friend's mass-orchestration runtime; Puppetmaster runs it on durable
jobs.

Measured on real Codex runs (`gpt-5.6-luna`):

| Run | What happened | Time |
| --- | --- | --- |
| Repair loop | build, check, review FAIL, the builder resumes with the findings, review PASS | 75-87s |
| Follow-up | `--continue` on that run; builder and judge resume their sessions (29k fresh input tokens, 437k cached) | 26-30s |
| Map repair | 3 items in parallel, assemble, consistency FAIL, integrate, targeted item repair, PASS | 178-204s |
| Crash | walker SIGKILLed mid-node; the worker finished and `flow resume` adopted its job: one job, one task, one claim | 25s |

- **Commands.** `puppetmaster flow run|wait|status|resume|stop|cut|list|validate|save|show`
  and the MCP tool `puppetmaster_flow`. One call starts a run; `wait` blocks
  up to the MCP cap.
  - Nodes: agent (code or explore), judge, parallel, map, shell, gate, set,
    end.
  - Edges route on `ok`/`fail`, a verdict, a gate answer, an output substring
    or a state predicate. The first match in declaration order wins.
  - A back-edge past its `max` makes the run `stuck` instead of looping, and
    so does a judge with no verdict line, which never passes quietly.
  - See [FLOWS.md](FLOWS.md).
- **Exactly-once agent and judge nodes.** Each node visit is persisted before
  it starts, and its job gets the launch key
  `flow:<run>:<node>:<visit>:<attempt>`. A walker that dies leaves the run
  `interrupted`. Resuming adopts the job it had started instead of launching
  it again: `Orchestrator.adopt` claims the job's heartbeat, waits out live
  workers (giving up on a task that stalls), recovers lapsed leases, and
  drives what is left. A job that died before creating its tasks gets them
  with the same memory, skills, style and brief as a launch.
- **Session continuity.** These nodes resume their own Codex or Claude Code
  session and are sent only the delta (the feedback or the follow-up):
  - a node re-entered by a failed check or review;
  - every node of a run started with `continue_from`.

  A retry within the same visit is told its previous attempt stopped. Codex
  nodes run non-ephemeral so their threads persist.
- **`map` fan-out.** A list expands into per-item child flows, each walked by
  its own process with bounded `concurrency`, so an item's judge starts as soon
  as its own build passes.
  - A `pass` policy (`all` or a fraction) decides the node, and the wake names
    the failing items.
  - An item passes only when the latest result of every work node in it
    passed.
  - A repair visit re-runs the items the feedback names (by key or owned file)
    plus the items that failed. A follow-up re-runs the named items, or all of
    them. Each continues its own child flow and receives only the feedback
    lines about it.
  - Item write scopes must be disjoint.
  - Feedback that names a file no item owns is reported, not looped on.
  - The pilot's context stays the same size at any item count.
- **Review contract.** Read-only workers asked for a verdict
  (`terminal_verdict`) get a review contract on Codex and Claude Code:
  problems as `path:line - what`, then one `VERDICT:` line. They used to get
  the findings-JSON contract, answer with JSON only, and leave a judge without
  a verdict.
- **Write-scope gate.**
  - It now judges the run's own attributed delta (`worker_delta_attributed`)
    instead of the whole dirty tree, which charged a node with every earlier
    node's uncommitted work. It falls back to the live tree when no delta was
    measured.
  - Map items learn their peers' declared files (`peer_write_scopes`), so they
    are not charged with each other's edits. A peer path that overlaps the
    task's own scope is never excused.
- **Shell nodes.**
  - They run with a JSON context file (`$PM_FLOW_CONTEXT`). Substituted
    template values must be inert in sh and cmd.exe or the node fails, so model
    output can never become a command.
  - A stop, a cut or the timeout kills the whole process tree.
  - They are at-least-once: a resumed walker kills the command its dead
    predecessor left running (when the pid still names it) and runs it again.
- **Process identity.** Lock files, flow spawn markers and shell records now
  store a process identity next to the pid (`proc_identity`: boot ticks on
  Linux, `p_starttime` on macOS, the creation time on Windows). A dead owner's
  pid that the OS has since given to another process no longer keeps a lock
  held or a dead run looking alive. Lock recovery retries at once instead of
  on the next poll.
- **Stop and cut.** `stop` halts the run and cuts its in-flight tasks and item
  flows; a node that finishes in the instant a stop lands is not recorded.
  `cut` fails the node in flight so its `fail` edges take over; a cut map stops
  its items and starts no more.
- **Fixed.** Resuming a Codex task that had emitted a `VERDICT:` line picked
  the verdict artifact as its receipt (same adapter, no thread id) and fell
  back to a fresh session.
- **Heartbeats.** A worker heartbeat lost to a SQLite lock error now retries
  after 0.25s, backing off exponentially with jitter up to the heartbeat
  interval. Before, the retry waited a full interval, and two renewals lost to
  write contention could expire a healthy 5s lease and restart the task. Flow
  nodes use 30s leases.
- **Pilot rules.** Installed pilot rules point multi-step and fan-out work at
  `puppetmaster_flow`.

## v1.28.6 — 2026-10-05

**Codex build workers get a build contract instead of the findings-report contract, and builders drop the job-wide brief that diluted their task context.**

- Every Codex worker, including write-capable builders, received the
  analysis contract: "Your analysis target is THIS repository ... finish by
  CALLING `submit_findings`" (a tool Codex does not have), followed by a file
  census and the job-goal CodeGraph brief, with the actual assignment last.
  In the sealed voxel study (Codex Sol 6.1 high, PM 1.27.39) the same model
  under this prompt ran about 40% longer per worker than native subagents on
  16-region grouped builds, wrote about twice the visible output, and stopped
  once its structural checks passed; PM's quality misses there were
  geometric-craft and readability failures. Write-capable Codex workers
  (`sandbox` not `read-only`) now get a build contract: deliver files, work in
  a build-check loop, keep improving what the checks do not measure while
  time remains, and end with a short report plus a `VERDICT:` line. Read-only
  Codex workers, including review judges, keep the analysis contract.
- Builders (write-capable Codex and Claude Code workers with CodeGraph
  enabled) no longer receive the job-wide census and goal brief; they still
  get their task-scoped CodeGraph context, memory, prewalk plan and
  acceptance criteria. On the archived 16-region worker task the prompt drops
  from about 17k to about 9k characters (estimate: census, contract and job
  brief removed; task CodeGraph context unchanged).
- The `write_scope` gate charged every parallel worker with its siblings'
  writes. It judged the whole live tree, so three Codex builders with
  disjoint scopes in one workspace all failed with "wrote N file(s) outside
  declared scope", counting each other's modules and `__pycache__`. Paths
  another task in the job declared, and generated bytecode caches, are no
  longer charged to the task, and a new untracked directory is judged by its
  files instead of as one `dir/` entry. A write to an undeclared path still
  fails.
- A Codex build report that ends with a `VERDICT:` line now survives as a
  FINDING with the report text; previously the parsed verdict counted as
  structured output and the report itself was dropped.

## v1.28.5 — 2026-10-05

**Concurrent jobs cannot resume the same Codex thread, failed review gates reach the compact digest, and receipts separate queueing from inference.**

- `codex exec resume` continues a thread in place, and the duplicate-resumer
  guard only covered tasks inside one job. Two jobs (often separate processes
  with separate state directories) could resume one thread at once and
  interleave turns. The Codex adapter now holds an OS file lock beside the
  Codex session store for the whole run. A worker that loses the race runs
  fresh before any model call, with `payload.resume.status = "unavailable"`
  and the reason. The kernel releases the lock if the holder dies. Review
  repairs that resume a Codex worker take the same lock.
- The compact digest only checked VERIFICATION receipts, so a FAILED task
  whose worker exited cleanly but failed its review gate showed
  `exceptions: []`. Exceptions now also report failed effective gates (the
  latest result per gate, so a repaired and approved review clears) and
  failed task status.
- CLI `puppetmaster await` takes `--summary compact|full|none` and defaults to
  compact like MCP `puppetmaster_await_job`: counts, exceptions, headlines
  and the stitched-summary path. `--summary full` or
  `PUPPETMASTER_AWAIT_SUMMARY=full` restores the old output. Both share one
  builder, so the JSON bodies match. Exit codes are unchanged.
- A long-running MCP server on pre-upgrade code put its restart notice only
  in a top-level field that Codex does not show, so it answered with the old
  response contract silently. The notice now also goes inside the JSON body.
  `puppetmaster mcp list` shows which servers run old code.
- Worker receipts carry `edit_admission_wait_seconds` (also on the
  `edit_admission.acquired` event), so time queued behind another writer's
  claim is not mistaken for slow inference.
- Delegation-gate decision log lines record `mode` (`pilot` or `delegate`)
  and `policy` (rule version, plus `+followup_off` when the follow-up fast
  path is disabled), so branch-taken rates compare within one policy.

## v1.28.4 — 2026-10-04

**review_loop jobs reach COMPLETE: gates hold their lease, the judge runs read-only on the whole change, and a repaired review no longer blocks the run.**

- The worker stopped its lease heartbeat when the CLI returned and then ran
  completion gates. A review gate is a live judge call that outlasts the 5 s
  lease, so stale-lease recovery could reclaim the task mid-review; the
  approved completion was silently dropped and the task reran until
  `max_attempts`. Gates now run inside their own heartbeat window. A renewal
  refused there (the lease already lapsed on a starved host) only stops
  renewing; publication stays fenced by owner and lease id, so a finished
  task is never abandoned unless another worker actually took it.
- The review judge inherited the implementer's payload. On Claude Code it
  ran write-capable (`acceptEdits`), so on a first review the clean-tree guard
  blocked it on the implementer's uncommitted diff and the gate reported
  "judge produced no parseable verdict" (3 of 3 on a real Sonnet 4.5 judge).
  On repairs it inherited `allow_dirty` and could edit the tree it was
  judging, and since v1.28.3 it could inherit `resume` and continue the
  implementer's session. The judge payload is now built from the judge's own
  registry defaults plus a read-only review contract, and the verdict is also
  read from JSON-wrapped stdout.
- The review gate diffed the live tree against HEAD, so a repair after the
  task's work was committed saw "no diff to review". It now reviews the
  task's whole change since its earliest recorded base commit, including
  untracked files.
- `assess_run_quality` counted every failed gate, so a review that failed and
  was then repaired and approved still left the run "blocked" and the CLI
  exited 1. The latest result per task and gate now decides; within the same
  second a failure wins.
- `models discover --probe` saves the curated Claude catalog as an explicit
  snapshot, and preflight treated it as authoritative, so a registered model
  the shipped list did not know yet was blocked: every `claude-code/opus-5-5`
  worker failed with "absent from the curated claude catalog". The Claude and
  Codex CLIs cannot list their models, so a miss in their curated lists is now
  advisory and the CLI decides; live catalogs and curated agentic catalogs
  still block. The curated Claude list gains `claude-opus-5-5`.
- Verified on real review_loop jobs (Haiku 4.5 implementer, live Sonnet 4.5
  judge, rubric forcing a first rejection): 3 of 3 exited 0 with the task
  complete after one repair, and the delivered code met the rubric.

## v1.28.3 — 2026-10-04

**A review-loop repair resumes the rejected attempt's session, review judges are models that can run here, and Claude cache usage reaches receipts.**

- A `review_loop` repair started a fresh worker that re-read memory, census
  and CodeGraph context and re-explored the repo before applying the
  reviewer's fix. The requeued task now resumes its own latest provider
  session through the same resolver as `resume_from` (a missing or ephemeral
  session records why it runs fresh). `review_repair_resume: false` turns it
  off. Codex review-loop tasks default to persisted threads so they can be
  resumed. Measured on real Haiku 4.5 implement jobs with a live
  Sonnet 4.5 judge (3 runs per arm, one task): genuine repair attempts used a
  median 6.1k fresh input tokens resumed vs 36.4k fresh, $0.074 vs $0.148
  API-equivalent, 29.9 s vs 37.1 s, 7 vs 11 turns.
- `resolve_judge_model` only filtered by platform lock, so on a host without
  a Cursor key, agentic provider keys or the `agy` CLI it chose judges that
  could not run and every review failed closed. `DispatchReadiness` is now one
  predicate (platform lock, funded billing, installed CLI, provider key) for
  review judges and review escalation; when nothing is dispatchable the
  previous choice stands.
- Claude Code reports cache usage as `cache_read_input_tokens` and
  `cache_creation_input_tokens`, which the usage mappers did not read, so
  claude-code receipts showed no cache tokens. Both mappers now take the
  Anthropic names, and the cost axis prices them as cache reads and writes.

## v1.28.2 — 2026-10-04

**Auto-route no longer first-picks a model whose CLI is not installed, and artifact-shaped worker output keeps its headlines.**

- `adapter_cli_present` only knew the `claude` and `codex` binaries, so every
  other adapter read as runnable. On a machine with an authenticated
  Antigravity account but no `agy` on PATH, `models discover --write` added
  four `antigravity/gemini-*` models, auto-route first-picked them, every
  worker died with `missing_cli`, and the job failed after falling back. The
  CLI table now covers `antigravity` (`AGY_COMMAND`, `ANTIGRAVITY_COMMAND`,
  default `agy`), `hermes` and `fx`, so the existing first-pick and fallback
  gates drop those adapters (`router.adapter_cli_missing`) when the binary is
  absent. Verified on a real auto-routed job: the router skipped Antigravity
  and passed on the first attempt.
- Workers that mirror the stored artifact shape,
  `{"type": "finding", "payload": {"claim": ...}}`, got the headline
  "Unnamed item" and the fallback evidence `adapter:<name>`, with the real
  claim and evidence buried under `payload`. Every finding from a real review
  job came out that way, so the await digest and the stitched summary showed
  only placeholders. The parser now lifts the nested payload when the item has
  no top-level headline; top-level fields still win. Re-parsing that job's
  items recovers all nine headlines and their file:line evidence.
- `test_windows_attach_retries_transient_guard_open_denial` started its 1 s
  attach deadline before building its store fixture, so a slow store setup on
  a loaded Windows runner timed the read out before the retry under test ran.
  The deadline now starts after setup (2 s budget).

## v1.28.1 — 2026-10-04

**The test suite stops rewriting the developer's Pi and OMP configs, and decision-log rotation is serialized.**

- `SetupHooksStepTests` patched `Path.home`, but the Pi and OMP installers
  resolve `~` from `HOME`, so every local suite run rewrote
  `~/.omp/agent/mcp.json` and `~/.pi/agent/mcp.json` to the checkout's
  interpreter and appended the checkout's `pi_package` to
  `~/.pi/agent/settings.json`. One machine had 30 stale entries and a doctor
  "Pi pilot incomplete" error with no Pi CLI installed. `hermetic_env` now
  points `PI_CODING_AGENT_DIR` and `OMP_AGENT_DIR` into its sandbox, and a test
  fails if either resolves outside it. To repair a config an earlier suite run
  wrote, re-run `puppetmaster install-omp-mcp` (and `install-pi-mcp` if you use
  Pi) from your installed Puppetmaster, and delete the stale `pi_package`
  entries from `~/.pi/agent/settings.json` by hand.
- Two hooks that both saw `invocation_decisions.jsonl` past 5 MB each rotated
  it, and the second moved a fresh one-line log over the rotated history.
  Rotation now takes the file's interprocess lock (0.5 s, skipped on timeout)
  and re-checks the size under it. Appends stay lock-free.

## v1.28.0 — 2026-10-04

**Small follow-ups stay in the pilot, a revision can resume its worker's session, and await returns a digest instead of the full summary.**

- A pilot following the installed rules re-delegated small revisions of prior
  job output to fresh workers, paying planning, launch and context cost for a
  change it could make itself. The rules (and `AGENTS.md`) now list small
  follow-ups under "stay inline", and the delegation gate keeps a follow-up in
  the pilot (`followup` signal) unless the prompt has broad scope. It needs a
  prior-work signal ("now change", "revise", "the previous run", "you just
  built"), not a bare "tweak" or "revision", and a CodeGraph lookup about prior
  output still delegates. `PUPPETMASTER_FOLLOWUP_FAST_PATH=0` disables the
  carve-out. The user-prompt hook appends each decision to
  `invocation_decisions.jsonl` under `PUPPETMASTER_HOME` with the prompt's
  sha256 and length, never its text, and rotates at 5 MB.
- A revision task always started a new provider session and resent the full
  enriched context. It can now name `resume_from` (`job_id` plus `role` or
  `task_id`, same state store) or `resume_session_id`. The orchestrator
  resolves it once into `payload.resume`. Codex runs
  `codex exec resume <thread>` (sandbox as `-c sandbox_mode`, never
  `--ephemeral`); Claude Code runs `--resume <id> --fork-session`, so each
  attempt gets its own session id. The resumed prompt skips memory, census and
  CodeGraph enrichment. Each attempt is still a new task with its own receipts,
  tagged `context:resumed`. A request that cannot resolve (missing job or role,
  adapter mismatch, an ephemeral Codex source, a session missing from the CLI's
  local store, a second task in one job resuming the same Codex thread, or a
  reroute to another adapter) runs fresh with the reason in `payload.resume`. Claude Code receipts now record `session_id`; Codex sources
  need `ephemeral: false` to be resumable. Start-swarm role objects accept
  `resume_from`. Verified live on both CLIs: a resumed worker recalled a
  codeword from its source session and a fresh control did not.
- `puppetmaster_await_job` returned the full stitched summary, which repeats
  the goal once per role and lists findings under both Promoted Memory and
  Findings: 31 KB for a real 4-worker audit. It now returns a compact digest by
  default (counts, deduped headlines with `reported_by`, conflicts, non-passed
  tasks, and `summary_ref` with path, chars and sha256): 4.2 KB for the same
  job. `summary="full"` returns the previous body, `summary="none"` returns
  state only, and `PUPPETMASTER_AWAIT_SUMMARY` sets the default. An invalid mode
  is rejected before the call blocks. The CLI `await` output and the TypeScript
  client are unchanged.

## v1.27.42 — 2026-10-03

**File-store workers survive Windows lock contention, and a flaky attach test asserts the real contract.**

- A worker died with `PermissionError` creating a lock file: Windows refuses an
  exclusive create while the previous owner's unlink of that file is pending.
  `acquire_lock` now retries that sharing violation briefly and treats a
  persistent one as a held lock, like the unlink path already did.
- A file-store worker built its metadata index lazily at its first lock, after
  attach, so `database is locked` there exited 1 and failed the job. The worker
  now initializes the file store while attaching, so contention is a
  respawnable attach failure (exit 75).
- `test_attach_waits_for_confirmed_reader_then_reads_checkpoint` asserted the
  final error carried SQLITE_BUSY, but attach binding deliberately ends in its
  own bounded `ReadTimeout` when the window closes mid-retry (pinned by
  `test_accepted_retry_timeout_preserves_error_only_for_ordinary`). It now
  asserts the helper confirmed the reader as BUSY and uses a 2s budget. Windows
  probe under CPU stress: 7/180 failures before, 0/160 after.

## v1.27.41 — 2026-10-03

**A router fallback runs on the fallback model's own provider.**

- A rate-limited opencode-go worker fell back to an OpenRouter model, but the
  first route's injected `provider` stayed in the task payload: registry
  `payload_defaults` merge under existing keys, so the fallback went back to
  the exhausted opencode-go account and failed the same way.
  `merge_routing_payload` now drops keys the previous route injected (equal to
  its model's `payload_defaults`) before stamping the new model. A provider the
  caller set still wins.
- Provider-qualified preflight read the provider from the id namespace, so an
  OpenRouter model named `agentic/deepseek/...` was blocked as "provider
  'deepseek' is not available" with only OpenRouter keyed. The registry's
  explicit `payload_defaults.provider` binding now outranks the namespace.
- Worker verdicts had no definition. Read-only analysis workers graded
  themselves PARTIAL because they "performed no test execution", which
  analysis mode forbids, so every clean audit was reported degraded. The
  review prompt and the `submit_findings` schema now define the verdict
  against the assigned scope, and say that not executing code is not a
  reason for PARTIAL.

## v1.27.40 — 2026-10-03

**A worker that dies attaching to the store is respawned, and its siblings finish their work.**

- A 2-worker claude-code swarm on macOS failed one second after launch: one
  worker's attach hit the metadata fence (ctime moved, size and mtime did
  not; macOS sets `com.apple.provenance` the first time a new app lineage
  writes a file). The supervisor raised on that first non-zero exit,
  terminated the other worker mid-task (its task stayed `running` on a dead
  lease) and marked the job failed with no findings and no retry.
- The fence is unchanged (stat cannot tell this drift from the file being
  renamed away and back mid-binding) but raises `StoreMetadataDrift`, a
  `StoreIdentityError` subclass. A worker whose attach fails transiently
  (metadata drift, lock or busy contention, timeouts) exits 75; a replaced
  store or missing schema still exits 1.
- The supervisor waits for every worker before raising, and respawns a role
  whose worker exited 75, at most twice with backoff.
- The investigation playbook runs one explore worker per goal instead of
  explore and review on the same goal (the same investigation twice). Pass
  structured roles for disjoint slices. Interrogate keeps its review+audit
  pair.

## v1.27.39 — 2026-10-02

**Read-only Claude Code workers keep their report.**

- Read-only claude-code workers ran Claude Code's plan mode, which writes the
  worker's report to `~/.claude/plans` and may answer stdout with only a
  pointer. Reports were lost and the user's plans folder filled with
  `reporting-contract-...md` files. Read-only intent is still
  `permission_mode=plan` inside Puppetmaster; the CLI now runs `dontAsk`
  with a Read/Grep/Glob allowlist and Edit, Write and NotebookEdit denied.
  A probe on a three-line file also cost about a third of plan mode.
- `swarm_mode` honours adapter read-only settings (claude-code
  `permission_mode=plan`, codex `sandbox=read-only`), so those runs no
  longer print `mode=edit — workers may modify files`.

## v1.27.38 — 2026-10-02

**The cursor adapter survives a Puppetmaster upgrade.**

- `ensure_cursor_sdk` installed `@cursor/sdk` beside the installed package.
  `uv tool upgrade` and `pipx upgrade` rebuild that environment, so every
  upgrade deleted the SDK and cursor workers died in about a second with
  `sdk_not_installed` (Node `ERR_MODULE_NOT_FOUND`). The SDK now installs
  into a version-independent home under the app state root
  (`cursor-sdk/`). Node ignores `NODE_PATH` for ES modules, so when only
  that home has the SDK the adapter, catalog discovery and preflight run a
  byte-identical copy of the runner beside it.
- A `node_modules` in the caller's working directory no longer makes the
  bootstrap report the SDK as installed; the runner never resolves from cwd.
- `scripts/wait_for_pypi.py` waits for the pip index to serve a release
  before dependent pins are bumped.
- The Windows SQLite concurrency stress test runs 16 workers (32 on other
  platforms); see the parked readonly/WAL redesign notes.

## v1.27.37 — 2026-10-01

**Windows process calls go through one typed kernel32 binding.**

- Five sites (worker liveness, the CodeGraph lock, the dashboard, MCP
  registry liveness and process-tree teardown) called the process-global
  `ctypes.windll.kernel32` untyped. `OpenProcess` and
  `CreateToolhelp32Snapshot` returned 64-bit HANDLEs as 32-bit int, HANDLE
  arguments were passed as int, and `ctypes.get_last_error()` never saw the
  error, so access-denied detection depended on a fallback. `win_process`
  now owns one `WinDLL` with full signatures and `pid_alive_windows()`;
  a lint test forbids `ctypes.windll`. The dashboard now treats an
  access-denied pid as alive, like every other caller.

## v1.27.36 — 2026-10-01

**A file lock can no longer be held twice, and contract writes survive concurrent writers.**

- File-store locks (completion, claims and the like) treated a lock that was
  released between a failed create and the staleness check as stale, so the
  reclaimer unlinked whatever was at the path: the next owner's live lock.
  On POSIX two workers then held the same lock; on Windows the unlink hit
  the owner's open handle and crashed the worker (WinError 32). A vanished
  lock is now competed for again, and only a lock proven older than its TTL
  is broken.
- `validate_job_ref` opened its own readonly connection with no retry, so a
  concurrent writer moving the source failed cancellation observe,
  cancellation requests and effect updates with `source changed`. Identity
  reads now share one bounded retry with worker attach.
- `PUPPETMASTER_APP_STATE_ROOT` overrides the app state root (projects,
  file claims). The test suite sets it, so it no longer reads or writes the
  developer's real Puppetmaster state; on macOS it previously scanned every
  real project store.

## v1.27.35 — 2026-09-30

**Workers no longer fail startup or teardown because Windows was slow.**

- A readonly helper whose process was already reaped could still fail its
  close with `reader thread remains alive`: terminate and wait under load
  spent the whole teardown budget, and the reader thread was then given zero
  time to return. The reader's exit now has its own grace, and its exit
  signal counts even before the thread finishes returning. A successful
  worker attach no longer turns into a failure at close.
- File-backend workers attached with the 5s ordinary read, so a supervisor
  mid-transaction failed worker startup with `active reader; sidecars may
  be missing`. They now bind with the same attach budget as SQLite-backend
  workers (`SwarmStore.attach()`).
- Readonly fault-injection tests close the helpers they retain, so the
  idle-reap test no longer depends on test order.

## v1.27.34 — 2026-09-30

**Implement workers verify and commit their own work; parallel jobs can isolate; worker reports keep every finding.**

- Headless `acceptEdits` claude-code runs refused every unlisted shell
  command, so full-edit workers could edit but never typecheck, test or
  commit. Write-capable runs now get a default allow-list for local git and
  the common test/typecheck runners; `git push` and the rest stay refused.
  An explicit `allowed_tools` payload replaces it.
- `isolate: true` on the full-edit MCP verbs runs the job in its own git
  worktree on a new `pm/implement-*` branch cut from HEAD (dependency dirs
  linked and git-excluded) and reports it as `isolated_worktree`. The tool
  descriptions and invocation-gate guidance no longer claim implement runs
  are isolated by default: they edit cwd in place behind the clean-tree guard.
- Worker reports whose typed items name their headline `title`, `headline`,
  `symptom` and similar no longer collapse into one blob whose claim is the
  code fence: each typed item becomes an artifact. Wrapped or inferred items
  keep the strict keys, so malformed ones are still rejected.
- The max-cost router test no longer fails on machines logged in to a
  Claude plan.

## v1.27.33 — 2026-09-30

**The warm CodeGraph helper no longer holds the workspace directory.**

- The helper started with the workspace as its working directory. Windows
  cannot delete or rename a directory that a live process sits in, so an
  idle helper (up to 5 minutes) blocked renaming or removing the project
  folder. It now starts in the system temp directory; the workspace is only
  an argument. Output is unchanged.

## v1.27.32 — 2026-09-29

**Faster turns for hosts: warm CodeGraph context and keep-alive provider calls.**

- `codegraph_context` runs `codegraph explore` through a warm per-workspace
  helper that keeps the graph open and makes the same
  `ToolHandler.execute('codegraph_explore')` call as the CLI, so output is
  byte-identical. On a mid-size repo: 265-365 ms -> 134-165 ms per new
  question; in a small workspace the host's pre-request overhead dropped from
  ~135 ms to ~33 ms. The CLI remains the fallback (unknown install layout,
  start failure, timeout, error reply). Helpers restart when the index files
  change, idle out after 5 minutes, cap at 4 workspaces and exit with their
  owner. `prewarm_codegraph_context(cwd)` lets a host start one early.
  `PUPPETMASTER_CODEGRAPH_WARM=0` disables it.
- The context cache is keyed on the index signature, so a re-index is never
  answered from an older graph.
- Agentic worker provider calls (`_post_json` and streaming) reuse keep-alive
  connections instead of a new TCP + TLS handshake per request. Reuse only
  after a fully read response and a liveness check; requests are never resent.
- `setup` runs its Claude Code step through the same `puppetmaster.cli` seam
  as the Cursor and Codex steps. The Claude step bypassed it, so the
  setup-wizard tests' stubs never applied and, on a machine with the `claude`
  CLI, the suite re-registered the real Puppetmaster MCP server to the test
  interpreter.

## v1.27.31 — 2026-09-29

**Long-lived hosts stop accumulating helpers, and dashboard polls stop writing.**

- Readonly helpers whose store was garbage-collected are reaped: opening a
  read connection first closes at most one idle retired helper (50 ms
  bound, before any read budget). Hosts that build a store per request
  (MCP server, dashboard, Marionette bridge) no longer keep one helper
  interpreter per collected store until exit.
- Ownership scans close their helper through the cleanup registry, so no
  owner entry is left behind per `job_id` resolution.
- Dashboard requests open stores in attach mode instead of running
  `ensure_schema` (writer lock + DDL) on every 1.5 s poll; a new project
  with no schema falls back once. Job snapshots derive the frontier from
  data already loaded instead of `status_snapshot` (which could promote
  blocked tasks), and read budgets through a lock-free `budget_view`.
- `/api/jobs` orders and limits in SQL instead of decoding every job.
- The dashboard page pauses polling while hidden and polls settled jobs
  every 15 s.

## v1.27.30 — 2026-09-19

**Public budget caps no longer create doomed jobs.**

- CLI/MCP launches that set `budget_max_tokens_*`, `budget_max_usd`, or
  `budget_max_elapsed_seconds` now require a bounded per-invocation
  allowance before the job is created. The error names the cap, adapter,
  and how to fix it.
- Elapsed allowance is derived from `--timeout-seconds` /
  `payload.timeout_seconds` (capped at the job limit). Output tokens
  derive from `max_output_tokens` / `max_tokens`. Plan billing may
  supply zero marginal USD. Input-token and API USD caps still need an
  explicit `payload.budget_allowance`.
- Unknown post-dispatch liability and `pending_reconciliation` still
  block later capped admission. Unknown is never treated as zero.
- Fixes #226 (reported by @kbentonferguson).

## v1.27.29 — 2026-09-18

**Optional fx CLI worker (`fx ask --json`).**

- New `fx` adapter: prompt on stdin, usage parsed from one JSON object,
  `--auto` default, no invented model. Analyze is `write_capable=False`
  and `enforcement: "prompt-only"` because `ask` has no sandbox flag.
- MCP is off (`FX_DISABLE_MCP=1`) unless `payload.allow_mcp`. Nesting
  fails closed at `max_worker_depth` 0 (`nested_fx_worker`).
- Last in implement priority. `adapter_is_available` and `doctor` only
  treat fx as runnable when the CLI is on PATH (`FX_COMMAND` override).
  Unspecified implement never prefers it over cursor / claude / codex /
  hermes / antigravity / agentic.

## v1.27.28 — 2026-09-18

**Opt-in Jev can skip a redundant conflict-auditor.**

- `PUPPETMASTER_JEV=1` plus an OpenRouter key scores four analysis graph
  edges and prints `## Jev` on `show`. Unset never opens a Decisions
  socket. Product does not read Marionette `keys.json`.
- Conflict-auditor (V1) may skip when peer FINDINGs do not contradict.
  That replaces a model call the kernel would have made anyway.
- Already-answered, FINDING admission, and stop-spawn stay observe-only
  unless `PUPPETMASTER_JEV_ACT` is also set. Those edges cancel work no
  model currently votes on, so they are not the ship default.

## v1.27.27 — 2026-09-18

**Windows attach must not birth a helper herd.**

- Helper `Popen` now takes a process-global spawn gate that is not reader
  admission. Interpreter startup still does not look like a source-open lock;
  32 workers can no longer create 32 `python.exe` helpers in one stampede.
  Tag canary `v1.27.26` lost 11 of 32 attach workers to
  `STATUS_ACCESS_VIOLATION` (`3221225477`) on the same SHA that passed on
  `main`.
- In-process `connect()` queries `journal_mode` and assigns WAL only when
  the file is not already WAL. Re-assigning WAL remaps the Windows `-shm`
  under a live cohort. Connection-local PRAGMAs are still reapplied.

## v1.27.26 — 2026-09-18

**Read-only work must not take an exclusive write claim.**

- `agentic`, `cursor`, and `hermes` honour `read_only` / `no_edit` /
  `dry_run` and `sandbox: read-only`, agreeing with `spec_edits_files`.
  They returned "may write" unconditionally, so every read-only analysis
  worker claimed its whole write scope: a 5-role swarm serialized to one
  winner plus four `edit_admission_timeout` failures, reported as "swarm
  exited with incomplete tasks".
- An explicitly empty `write_scope` means "writes nothing" instead of being
  promoted to `["."]`, which turned the narrowest possible declaration into
  the widest possible lock.
- `swarm_mode` is honoured instead of discarded. It is a one-way override:
  it can only remove a claim, never grant one, and an explicit implement
  payload still wins.
- The default edit-admission wait is 900s (was 30s), matching the adapter
  wall timeout, so a waiter queues behind a live holder instead of failing
  while the holder is still working. The timeout names the holder and wait.

## v1.27.25 — 2026-09-16

**Tag CI is not a third flake lottery.**

- Push CI (main or version tag) skips the suite when a successful `CI`
  run already covers this git tree. Pull requests always run. A lookup
  failure or conflict-changed tree fails closed and runs.
- Give Windows an honest budget for the subprocess tests that lost the
  v1.27.24 tag lottery and the dest PR shard: scoped `puppetmaster run`
  (30s → 90s, stdin closed), routing-authority discovery isolation
  (120s → 300s), and the 32-worker SQLite attach stress (60s → 120s).

## v1.27.24 — 2026-09-16

**Universal worker contracts: verdicts, claims, steering, failure edges, and opt-in quality loops.**

- Persist optional structured worker verdicts (`PASS` / `FAIL` / `PARTIAL`) as
  advisory `VERIFICATION` artifacts. Absence is never a pass.
- Shared write-intent + edit admission fences every registered writer;
  `SKIPPED` (explicit `on_fail=continue`) satisfies dependents and does not
  fail-close the job.
- Host `steer` / `broadcast` consume the session command ledger at the next
  execution boundary. One-shot adapters queue a successor; Codex `native_steer`
  can deliver mid-turn. A native ack is not model-applied. The Codex session
  fake is select-free so Windows CI can prove steer correlation, and a dead
  app-server child fails closed instead of waiting out the timeout.
- Opt-in `review_loop` repairs the same adapter on a dirty tree with reviewer
  reasons and does not multiply with model-tier auto-escalation. Opt-in
  `cleanup` is best-effort lint `--fix` on edited paths and cannot fail the
  implement.

## v1.27.23 — 2026-09-14

**High-contention SQLite workers stop reserving the writer for stale work.**

- Recheck queued tasks before entering the atomic claim path so workers do not
  convoy on writer reservations for tasks a peer already claimed.
- Filter completed journal rows in SQLite before reconciliation while retaining
  the authoritative re-read under publication ownership.
- Add deterministic stale-snapshot and publication-race coverage across the
  file and SQLite stores; keep the 32-worker Windows canary unchanged.

## v1.27.22 — 2026-09-14

**Keep advertised Codex workers executable on the OAuth path.**

- Accept the shipped `gpt-6-astra` and `gpt-5.3-codex` model identities without
  substitution; unknown wire IDs remain fail-closed.
- Recognize GPT-6+ pins in the existing provider identity guard while preserving
  explicit provider-qualified API selections.
- Add exhaustive shipped Codex/OAuth catalog parity tests and an Astra/low
  mocked wire regression so future catalog/validator drift fails CI.

## v1.27.21 — 2026-09-13

**Implement workers must begin editing before they exhaust the run budget.**

- Agentic implement runs now receive one explicit edit-now recovery turn after
  eight non-mutating turns or 100,000 aggregate tokens, then stop with
  `edit_progress_exhausted` if they still have not changed the worktree.
- Terminal verification artifacts retain bounded tool-activity diagnostics,
  mutation attempts, stop reason, turns, and token totals without preserving
  prompts, tool arguments, or secrets.

## v1.27.20 — 2026-09-13

**Registry refresh persists the fallback epoch; workers cannot self-ground or blanket-verify (#203, #204, #205).**

- Auto-routing persists any agentic catalog refresh that changes the
  in-memory registry, not only newly added models. Reconciliation
  reports `refreshed` when existing rows change without adds. Fallback
  reloads that exact bound epoch.
- `grounding_status` is host/evidence-owned. A worker payload or top-level
  `grounded` label cannot grant independent support or gist admission.
- Durable claim support requires a verification that names the artifact id
  or exact statement (finding claim, decision, or risk). A same-task pass
  with no pointer is execution truth, not claim truth. Credit
  @kbentonferguson.

## v1.27.19 — 2026-09-13

**Provider-qualified agentic identities skip discovery-slug membership (#197).**

- Preflight still fail-closes bare / two-segment names against a fresh
  nonempty agentic snapshot. An exact enabled `adapter/provider/leaf`
  registry id such as `agentic/openai/gpt-5-6-sol` is admitted when that
  provider is ready, even if the marketing wire name is absent from
  `models discover --probe`. Discovery does not invent provider-qualified
  variants. Credit @kbentonferguson.

## v1.27.18 — 2026-09-13

**Generated auto-routed swarms can leave a spent launch adapter (#195).**

- `build_analysis_swarm_specs` still pins `allowed_adapters` to the launch
  adapter so the first route cannot silently hop (v1.20.6). That pin is now a
  launch lane (`adapter_lock=lane`), not a hard platform prohibition.
- After a classified recoverable failure, fallback may select a funded
  identity such as `agentic/openai/gpt-5-6-sol` and emit `router-fallback`
  with API billing provenance. Explicit model pins and `adapter_lock=hard`
  stay locked. Credit @kbentonferguson.

## v1.27.17 — 2026-09-12

**Read-only workers never claim another process's repository edits.**

- Shared CLI snapshot attribution now respects each prepared invocation's
  write capability. Codex read-only, Claude Code plan, and Antigravity plan
  runs cannot emit PATCH artifacts from ambient concurrent changes.
- Read-only verification records `repository_diff_attribution=none` and omits
  worker diff, changed-file, and revision evidence. Write-capable success,
  failure, timeout, and output-budget runs retain partial patch capture.

## v1.27.16 — 2026-09-12

**Exact `agentic/openai/` identities stay on the funded API lane.**

- v1.27.7 remapped every agentic GPT-5 `openai` / `openai-api` provider to
  `openai-codex`. That overwrote provider-qualified registry ids such as
  `agentic/openai/gpt-5-6-sol`, so the #161 Codex spend-cap fallback
  returned to the exhausted Codex family instead of `OPENAI_API_KEY`.
- Generic / ambiguous pins (`agentic/gpt-5.6-luna`, bare `gpt-5.6-sol`)
  still harden to Codex OAuth. Extra-read-roots (v1.27.15) is unchanged.

## v1.27.15 — 2026-09-12

**Read tools accept operator extra-read roots; writes stay workspace-confined.**

- Analyze workers were failing `read_file` / `list_dir` on operator evidence
  dirs (`~/Downloads/...`) with `ValueError: path escapes the workspace`, then
  substituting in-repo copies. They have no general shell in analyze mode, so
  the confine was the whole read boundary.
- `PUPPETMASTER_EXTRA_READ_ROOTS` and task `payload.extra_read_roots` widen
  `read_file`, `list_dir`, and `search_code` only. `write_file` / `edit_file` /
  `delete_file` / `apply_hashline` still require the worker cwd.

## v1.27.14 — 2026-09-12

**File-backend `save_task` retries a locked projection writer the same way `save_run` already does.**

- Windows CI `test_crash_recovery_demo_reclaims_abandoned_task` died with
  `ProjectionWriteAdmissionError: database is locked` because recover_stale
  called `save_task` → `write_json` with no admission retry. Claim already
  treats that as a lost tick; `save_run` already retries.
- `save_task` uses `_write_json_retrying_admission`. Exhausted admission on
  recover_stale returns False instead of crashing the supervisor.

## v1.27.13 — 2026-09-12

**OpenCode Go thinking models no longer die on a forced named `tool_choice`.**

- `tool_choice_force_supported` now uses the provider. OpenCode Go thinking
  builds (`deepseek-flash`, `deepseek-v*`, `kimi-k2*`, `glm-5.3`) stay on the
  existing Muse-style nudge-only submit path instead of a named force.
- `_provider_rejects_tool_choice_force` treats any HTTP 400 whose body
  mentions `tool_choice` as a strip-and-retry. Go's wording is "Thinking
  mode does not support this tool_choice"; the old Muse-only phrases missed
  it, so pinned `deepseek-flash` workers hard-failed after ~25 successful
  turns (`job_77181745385a`, `job_233f680e9e55`).
- OpenRouter DeepSeek force support is unchanged.

## v1.27.12 — 2026-09-11

**First-run probe reads the persisted adapter wire name, not a stripped registry id.**

- `setup --verify-first-run` compared the persisted Codex wire name against
  the registry id with `codex/` stripped. Canonical ids are dashed aliases
  (`codex/gpt-5-6-sol`); the run stamps the dotted adapter name (`gpt-5.6-sol`).
  Every live pin failed with "Persisted model identity differs from the exact
  requested pin".
- Read the expected wire from `pinned_adapter_model_name` on the persisted
  payload. Registry id to wire stays at launch in `routing_authority`; a
  registry edit between run and validation cannot change the verdict.
- Absorbed from #181 (@kbentonferguson).

## v1.27.11 — 2026-09-11

**DeepSeek tool reasoning and provider-scoped model selection.**

- Preserve the provider's `reasoning_content` field through both Chat
  Completions parsers and replay it on assistant tool messages, including
  whitespace and empty values. DeepSeek previously rejected the next request
  with HTTP 400 because the field had been renamed to `reasoning`.
- Match qualified model allowlists by their complete provider/registry identity,
  so enabling one provider cannot authorize the same model through another.
  Preserve bare SDK aliases for standalone callers.
- Keep existing `reasoning` and encrypted `reasoning_details` handling intact.
- Cover the provider-to-worker round trip with a regression test. Live OpenCode
  Go `deepseek-flash` completed a read-file and submit-findings tool loop with
  the required field present on the second request.

## v1.27.10 — 2026-09-10

**`last --json` / MCP `puppetmaster_last_job` return a store-scoped bind, not a naked id.**

A Cursor MCP `last` call uses the workspace store. Marionette app swarms often
live in `~/.pmharness`. The bare id made agents treat another store's latest
job as the swarm they just launched — including another job's roles, route,
and findings. CLI `puppetmaster last` still prints only the id. `--json` and
the MCP tool now include `job_id`, `status`, `state_dir`, `goal_preview`,
`role_count`, `finding_count`, and a store-scope note. Cross-store
`artifacts` already fail closed.

## v1.27.9 — 2026-09-10

**OpenCode Go swarm workers send `x-opencode-session`. Inline worker
BaseException cannot kill the host process.**

Agentic `_post_json` / `_open_stream` / `_opencode_go_chat` stamp
`x-opencode-session` on opencode.ai hosts. Sticky id prefers an explicit
session, then `PUPPETMASTER_JOB_SESSION_ID` / `PUPPETMASTER_JOB_ID` /
`HARNESS_SESSION_ID`, then a message digest, then a UUID. Omitting the
header was HTTP 400 `MissingSessionID` on every Go swarm worker. The
Marionette chat-pilot helper in `pmharness/drivers/` never ran on this
path.

Inline role workers (`ThreadPoolExecutor` + `future.result()`) now convert
`SystemExit` / other `BaseException` into `RuntimeError` so
`crash_after_claim` (exit 77) and similar aborts fail the job instead of
taking down an in-process Marionette backend. Sibling roles still finish
before the first exception is re-raised. Regular `Exception` still
propagates. `ProviderError` (including HTTP 400) was already contained in
`WorkerRuntime.run_once`; it is not a process killer.

## v1.27.8 — 2026-09-10

**Darwin readonly helper: ignore ctime-only drift after lock-open.**

Opening `state.sqlite3` `r+b` for LOCK_EX on APFS (including
`~/Library/Application Support/.../state.sqlite3`) updates ctime without
changing inode, size, or mtime. Stamp equality used the full 5-tuple, so
MCP/CLI `doctor`, `jobs`, `status`, and `artifacts` failed with
`unable to open database: source changed`. Darwin rebases that one post-open
ctime onto the bound stamp; later ABA still uses the full tuple. Windows
keeps ChangeTime. Replacement still changes inode.

## v1.27.7 — 2026-09-10

**openai-codex harden (#169).**

Remap `gpt-5.6-{luna,sol,terra}-pro` pins to the base Codex wire id while keeping `reasoning_effort`. Refuse `openai-api` for GPT-5* agentic pins (force `openai-codex`). Verification HTTP 400 / failed execution_status marks the task FAILED and surfaces a short provider body in Alerts.

Files: openai-codex routing / agentic verification paths from #169.

## v1.27.6 — 2026-09-09

**Orchestration durability: command ledger, run journal, WorkspaceScope (#167).**

- Session command ledger: durable `run` / `steer` / `interrupt` / `respond_input`
  with mark-before-execute, TTL, and supersede rules (`session_commands`).
- Run journal crash stamps: mid-stream journals close as `aborted` on
  `host.recovered`; resume attempt budget blocks revive loops (`run_journal`).
- WorkspaceScope freeze: primary store root bound once per CLI/MCP process;
  `create_store(..., mode="ensure")` refuses silent foreign-root swap.
- Research notes under `docs/research/` (harness native-first, ACP negative
  lessons, durability map). MCP/CLI remain the engine; UI hosts are viewports.
- Tests: `test_session_commands`, `test_run_journal`, `test_workspace_scope`.

## v1.27.5 — 2026-09-09


**Dashboard Runs list: prefer human goal over Marionette provenance JSON.**

- `renderIndex` used `jobHeadline`, which painted `job.label` (session/dispatch/origin
  JSON) as the strong title. The list now uses `jobDisplayTitle` — goal first,
  job id as the secondary line, full goal on hover.
- Truncated provenance JSON that still starts with `{` and mentions
  `session_id` / `dispatch_id` / `origin` is treated as provenance even when
  `JSON.parse` fails.

## v1.27.4 — 2026-09-09

**Same-job continuous planner: intent before fan-out, typed handoffs, kernel requeue.**

- Opt-in `role=planner` / `payload.continuous_planner` stays in the same job. The planner does not code; it emits `intent_spec` then bounded `enqueue_subtasks`. Nested job starts stay refused.
- Fan-out without a job `intent_spec` decision is refused (`intent_spec_required`). With intent, planner follow-up limit rises to the spec's `fanout_max` (default cap 20) instead of the four-child default. Planner parents also get a matching child-count ceiling so an 8–20 worker wave still leaves a slot for the next planner iteration.
- FINDING/PATCH handoffs carry `done`, `deviations`, and `concerns` (empty lists allowed). When non-planner children finish, the kernel requeues the planner with those handoffs; `kind=scope_complete` stops the loop.
- Prompt contract: constraints (no TODOs / no partial implementations) sit with the artifact types; the planner contract is injected after `Your task:` so the shared prefix stays cacheable.

## v1.27.3 — 2026-09-09

**Classify Codex spend-cap turn failures as billing_or_quota (#161).**

- Map workspace `spend cap` Codex `turn.failed` output to `billing_or_quota` so
  the existing worker-runtime / router fallback path can recover (instead of
  stuck `codex_turn_failed`).
- Credit @kbentonferguson.

## v1.27.2 — 2026-09-09

**Dashboard: never paint Marionette provenance JSON as the job title.**

- Hosts stamp `job.label` with session/dispatch/origin JSON for scoping. The
  board now treats that as provenance, not a headline — prefer goal/title so
  embed panes (and small Jobs rails) stop showing the raw JSON dump.


## v1.27.1 — 2026-09-09

**Dashboard embed mode for host panes.**

- `/?job=<id>&embed=1` hides the left Puppetmaster chrome and uses a denser
  single-job layout so Marionette (or any webview) can host the board in a
  ~420–700px tool pane. Live polling and job data are unchanged.
- Embed polish: tighter type and spacing, a sticky status/goal/cost strip, and
  the same highlights, frontier, and evidence panels.


## v1.27.0 — 2026-09-08

**Community observations are order, not capability (#138).**

- Add a versioned observation store (`models import-observations`) that never writes `capability_score` or role cards.
- After availability and the existing sufficiency floor, apply StrongOrc's gated order (unique winner only on a 0.10 mean delta whose paired CI does not cover 0).
- Join on exact identity: registry id + adapter + effort + mapped worker role. Orchestrator-track rows cannot map onto implement/explore/review/audit/plan.
- Keep user role preference (`role-preferences.json`) as a separate sort/filter. Soft orders among sufficient models; strict fail-closes. Preference never rewrites evidence.
- Stamp ROUTING `score_source` as `community_observation` or `preference` when that layer picked the winner. The 0–100 authority number stays the existing card/receipt/manual score.
- Credit @kbentonferguson for the StrongOrc prior / preference / source-disclosure contract.

## v1.26.1 — 2026-09-08

**Windows attach retries parent-side source-stamp Access Denied.**

- Treat `CreateFileW` / `GetFileInformationByHandleEx` WinError 5/32/33 as `source_open_contention` in `source_stamp()`.
- Retry those `OSError`s on `attach_binding` / `launch_binding` inside the existing deadline. File-backend `incarnation` retries the same Access Denied without treating the read as a WAL attach. Ordinary short reads stay fail-fast.
- File-backend `save_run` retries `ProjectionWriteAdmissionError` the way claim already treats a locked projection writer, so two demo workers finishing together do not kill the child.
- Remove the duplicate in-workflow attach-herd canary. `windows-store.yml` already owns that signal; CI discover still runs the herd test.

## v1.26.0 — 2026-09-08

**Control-plane kernel: budget-closed enqueue, capability claim, legal transitions, prerun skip, working duration.**

- Refuse `enqueue_subtask` when the job budget is already exhausted. Exact fingerprint replay still returns the existing child.
- Add capability-aware `claim_next_task` and read-only `peek_next_task` (`adapters` / `labels`).
- Enforce `LEGAL_TASK_TRANSITIONS` at `update_task_status` on both stores. Same-status writes stay idempotent.
- Honor `payload.prerun.skip` before adapter spawn. New `TaskStatus.SKIPPED` is a satisfied terminal that unblocks dependents.
- Fold `now - claimed_at` when leaving RUNNING. Receipts add `working_seconds` and `parked_seconds` so HOLD/wait wall time is not counted as work.

## v1.25.0 — 2026-09-06

- Fix direct Codex billing provenance and preserve unknown registry valuations as API-equivalent estimates (#136, reported by @kbentonferguson).
- Add persisted store incarnation UUIDs and strict v2 JobRefs. Fence stale continuations, scoped mutations, and completion; retain weak v1 read compatibility and legacy receipt decoding.
- Bound nonmutating job summaries, change feeds, history reference pages, JSON metadata, and read retries. Isolated readers never initialize or migrate stores; unavailable reads preserve checkpoints. Keep display previews and delivery states in snapshots, changes, and tombstones.
- Repair completion publication, task claims, and detached launches under contention. Retry transient reads and lock acquisition without replaying mutations; preserve launch identity and clean up failed starts.
- Add bounded selected-economics lookups, frozen with terminal receipts and checked against summary revisions. Preserve unknown values, measured zero, estimates, billing bases, and usage provenance. Fix Agentic aggregation so provider-reported zero cost remains measured zero.
- Carry v2 identity, weak v1 reads, bounded history, and selected economics through Python, CLI, MCP, and the TypeScript client. Report captured, partial, or unknown telemetry coverage without claiming complete invocation history.
- Validate the installed wheel with real jobs, alongside focused contract and contention tests.

Upgrade: stop old writers and let a supervisor migrate to SQLite schema v7 before
attaching workers. Use `store.job_ref(job_id)` only after inspecting the selected
store; scoped mutations and `submit_completion(..., job_ref=ref)` require v2.
Existing unscoped APIs retain legacy semantics. See [store contracts](STORE_CONTRACTS.md)
for copy, restore, SQLite handle, file-backend, and cursor limitations.

## v1.24.0 — 2026-09-06

- Add immutable completion receipts and conflict detection while retaining `complete_task` compatibility. Job receipts include attempt consumption; `process_outcomes` records exit codes and timeouts separately from artifact delivery quality and selected-result economics.
- Add bounded job, task, and artifact metadata projections, projected counts, deletion changes, and authenticated, filter-bound cursors. Validate `JobRef` ownership and support explicit origin, project, and session scope.
- Persist cancellation requests with task generation and lease bindings. Skip cancelled queued targets without starving eligible tasks behind them.
- Add minimal external-effect intent/outcome replay fences: an opt-in execution boundary, explicit observations, and revision-checked transitions. Replaying an intent does not authorize another dispatch.
- Use ownership-checked POSIX process-group cleanup and nonce checks for escaped descendants. Windows cleanup uses the launch-owned Job Object and held process handle. Local cleanup does not prove remote cancellation.
- Stop the feature playbook from injecting `require_diff` into read-only, no-edit, or dry-run work. Preserve explicit gates and implementation defaults.
- Migrate SQLite v4 to v5 and repair stale projection triggers during supervisor initialization, including databases already at v5. File storage adds a versioned metadata index with pending-write detection. See [store contracts](STORE_CONTRACTS.md) and [attempt accounting](ATTEMPT_LEDGER.md) for API guarantees and limits.
- Harden release-gate concurrency with bounded SQLite attach and `BEGIN IMMEDIATE` lock-acquisition retries that never replay transaction bodies, deterministic Windows-safe connection closure, and atomic file-backend final-attempt admission across reservation, adoption, and reconciliation.

Upgrade: stop long-lived Puppetmaster processes before the schema cutover. Restart supervisors, workers, MCP servers, and dashboards on v1.24.0; the supervisor migrates and repairs the schema before workers attach. Old and new writers are not hot-compatible. Migration preserves unknown historical evidence. The file backend retains its weaker concurrency and power-loss guarantees.

## v1.23.0 — 2026-09-06

**Durable completion, invocation accounting, and cumulative job budgets.**

- Persist completion intents and reconcile interrupted completion on recovery, with lease fencing and completion gates before accepting results.
- Record immutable attempts and usage observations at each runtime-owned CLI/provider invocation, including retries and fallbacks. Preserve consumption across task resets; keep unknown usage distinct from measured zero and selected-result totals. See [Attempt ledger](ATTEMPT_LEDGER.md).
- Admit budgeted calls through durable reservations, adoption, and reconciliation. CLI `--budget-max-usd`, `--budget-max-tokens-in`, `--budget-max-tokens-out`, `--budget-max-attempts`, and `--budget-max-elapsed-seconds` have matching MCP `budget_max_*` inputs. Limits accumulate per job; elapsed seconds sum invocation lifetimes. `rerun` inherits the source policy and rejects conflicting overrides. `--max-cost-usd` remains a routing estimate filter.
- Fail closed when a capped metric lacks a bounded allowance or has pending liability. Opaque CLI internal calls cannot be admitted separately; caller allowances are not provider limits. Record provider overruns and block subsequent admission. These controls cannot guarantee an absolute billed-dollar or token ceiling. See [Budget reservations](BUDGET_RESERVATIONS.md).
- Retain billing provenance and monotonic route revisions so actual reroutes supersede pin provenance. Keep API charges, plan marginal cost, API-equivalent estimates, and unknown costs distinct.
- Report static setup readiness separately from execution proof. Explicit `setup --verify-first-run codex/<model>` verifies a fresh read-only Codex invocation, exact model identity, measured usage, and a fixture-backed finding without installing anything.
- Overhaul the dashboard UI with packaged HTML/CSS/JavaScript assets, attempt-consumption and budget detail, and economics provenance. No frontend build or new runtime dependency is required.

Upgrade: SQLite migrates existing state compatibly to schema **v4**, adding attempt, observation, and reservation tables without inventing historical consumption or reservations. Jobs without a budget policy retain legacy dispatch behavior. Restart long-running supervisors, workers, MCP servers, and dashboards after upgrading so all processes use the new code and schema; the supervisor performs migration before workers attach. Pending reservations survive restart and require authoritative reconciliation, not an automatic refund. The file backend retains its weaker concurrency and power-loss guarantees.

## v1.22.48 — 2026-09-04

**Every swarm adapter defaults to medium reasoning. Caller pins still win.**

`merge_routing_payload` stamps `reasoning_effort=medium` unless the caller pinned, then overlays Cursor `params`, Claude `--effort`, Codex `-c model_reasoning_effort=`, and Antigravity `effort`. Catalog High+Fast is not a pin. GPT-5.6 Completions `none` stays a wire rewrite when extra has no effort.

- StrongOrc confined runs showed a large quality drop from medium to low, then diminishing returns above medium.
- There is still no escalate-on-stuck loop.

Files: `puppetmaster/swarm_reasoning.py`, `puppetmaster/orchestrator.py`, `puppetmaster/adapters/agentic.py`, `puppetmaster/adapters/antigravity.py`. Tests: `tests/test_swarm_reasoning.py`, `tests/test_puppetmaster.py`, `tests/test_agentic_standalone.py`.

## v1.22.47 — 2026-09-04

**OpenRouter-class swarm workers default to medium reasoning.**

`DEFAULT_SWARM_REASONING_EFFORT` is `medium` when the task did not set `reasoning_effort`. Caller payload still wins. Direct OpenAI Chat Completions, Cursor High+Fast, Hermes config defaults, and GPT-5.6 tool-`none` are unchanged. Superseded for all adapters by v1.22.48.

- StrongOrc confined runs showed a large quality drop from medium to low, then diminishing returns above medium.
- There is still no escalate-on-stuck loop.

Files: `puppetmaster/adapters/agentic.py`. Tests: `tests/test_puppetmaster.py`, `tests/test_agentic_standalone.py`.

## v1.22.46 — 2026-09-04

**Selected-model usage cost is not actual spend.**

Public CLI/MCP language now names the mixed-basis ledger honestly: plan-zero, then provider-reported `real_cost_usd`, then tokens × registry price. `billing=unknown` registry valuation is still a price, not a billing-API charge. JSON keys stay (`actual_cost`, `avoided_usd`).

- `puppetmaster cost` headline: selected-model usage cost; counterfactual: selected-model total / difference.
- `puppetmaster_job_cost` description discloses precedence and that the aggregate is not a provider billing total.

Files: `puppetmaster/cli/commands_gate.py`, `puppetmaster/mcp_server.py`, `puppetmaster/cost.py`. Tests: `tests/test_cost_report.py`.

## v1.22.45 — 2026-09-03

**Analysis no-edit is a hard write fence.**

`ANALYSIS_NO_EDIT_PAYLOAD` (`read_only` / `no_edit` / `dry_run`) now wins over a stray `mode=implement` on the same payload. Cursor analysis workers stay on `_run_analyze`. Skill injection tests encode retrieve-gated RAE (zero overlap injects nothing).

- `payload_forbids_writes` is the single predicate; `spec_edits_files` and working-set classification use it.
- CursorAdapter.run never takes the implement path when those flags are set.

Files: `puppetmaster/workers.py`, `puppetmaster/adapters/cursor.py`, `puppetmaster/working_set.py`. Tests: `tests/test_puppetmaster.py`, `tests/test_role_routing_defaults.py`.

## v1.22.44 — 2026-09-02

**Named host start vs crash, and lifecycle-default job event reads.**

Supervisor boot now records `host.started` (first boot or clean reboot) vs `host.recovered` (start without a clean shutdown) and fail-soft fans that event to running/stitching jobs. `read_lifecycle_events` defaults to host.* plus `job.stalled`; per-turn heartbeats stay on `read_events`. Workers (`PUPPETMASTER_WORKER=1`) do not write the boot record.

- `host_boot.json` plus process-idempotent `record_host_start`; planned exit sets `clean_shutdown`.
- CLI noisy-event filter imports `NOISY_TURN_EVENTS` from the same module.
- Do not rematerialize a chat request from job events (no second transcript store).

Files: `puppetmaster/host_lifecycle.py`. Tests: `tests/test_host_lifecycle.py`.

## v1.22.43 — 2026-08-30

**Nested job starts fail closed inside a worker.**

Prompt-only exemption (v1.22.10) told spawned agents they were the swarm. They still ran `python -m puppetmaster swarm` because identity lived only in the prompt. Workers now get `PUPPETMASTER_WORKER=1` on spawn, and CLI/MCP job-start verbs refuse unless `PUPPETMASTER_ALLOW_NESTED=1`.

- Stamp sites: `inject_worker_cli_env`, orchestrator `_spawn_worker` (job id + role), streamed agent subprocesses (job/task/role). Hermes still skips `inject_worker_cli_env` (foreign Python) and is covered by the streaming backstop.
- Refuse `run` / `swarm` / `review` / adapter start verbs / `edit` / `prewalk` / `browser` / `research` / `daemon` / `rerun`. Read-only inspectors and `codegraph` stay available.
- `RULE_BODY` plus hand-maintained `AGENTS.md` / `puppetmaster-workflow.mdc` name the env flag ahead of the delegate-first gate.

Files: `puppetmaster/worker_fence.py`. Tests: `tests/test_worker_fence.py`.

## v1.22.42 — 2026-08-30

**Stable terminal job cost receipts (#122).**

New final jobs (`complete` / `failed` / `cancelled`) freeze selected-model economics at coordinator completion. Pre-upgrade final jobs without a receipt use stable artifact-only economics (provider-reported cost and plan-billed routing stay known; registry rates are ignored). Stalled and active jobs can still reprice against the current registry and say so.

- Stalled is recoverable: it never stamps or keeps a receipt. Transitions back to queued / running / stitching / stalled clear any prior receipt.
- Unknown selected-model cost is not `$0`: unpriced work leaves job totals null, keeps any priced subtotal under `priced_subtotal_usd`, and suppresses numeric avoided spend. Plan-billed `$0` and provider-reported cost stay valid.
- A final routing `model_id` missing from the registry is unpriced, not matched to another recorded model. Stale and superseded ROUTING artifacts are ignored before model, billing, or estimate selection. A non-empty subgraph reset reopens the coordinator job to running and clears `completed_at` plus the receipt so production finalize can stamp the new generation once. CLI says cost unavailable for unpriced work, never coerces null to zero, and still prints `priced subtotal ... $0.000000` when the known slice is plan-billed zero.

## v1.22.41 — 2026-08-29

**METR leftover closures: same-turn GATE before follow-ups, live-lease writer fence, listing is still not a board.**

v1.22.37 seams stay in force. This cut closes holes the leftover inventory found; it is not a new METR program and does not ship Slice C / FTS5 / GPU / Hermes stdin.

- Same-turn GATE: `WorkerRuntime.run_once` still saves FINDINGs and may admit gists, then evaluates gates, then enqueues follow-ups. A failed GATE returns before merge/ship enqueue. The GATE-artifact-only refuse path was already covered; this covers worker FINDINGs on the same turn.
- Live-lease writer fence: `claim` calls `foreign_active_writer` against the store, not `claim_next_task`'s in-memory `task_map`. A stale snapshot that still shows siblings as QUEUED cannot hide a live writer.
- Listing is not a board: Frontier gist counts drop coordination-protocol payloads. Effort-index drops protocol FINDING/DECISION/RISK/VERIFICATION rows (`decision` / `risk` / `check` are scanned, not only `claim`). HOLD / VETO refuse both enqueue and claim.

Files: `puppetmaster/worker_runtime.py`, `store.py`. Tests: `tests/test_metr_seams.py`, `tests/test_effort_index.py`.

No Pi / grok-bot worker. Marionette pin stays on 1.22.39 until a separate ride.

## v1.22.40 — 2026-08-29

**Supervisor-only SQLite schema plus no worker stale-recovery herd.**

This is local-adapter store contention on one `state.sqlite3`, not 1500 Hermes workers. Cold `--worker-mode subprocess` processes used to race `SQLiteSwarmStore.init()` (DDL + `schema_version` + migrate) from `recover_stale_tasks` and lock the database.

- Attach vs ensure: `ensure_schema()` / `init()` remains supervisor DDL + metadata + migrate. Workers `attach()` — PRAGMAs and a `schema_version` assert only. Missing or older schema fails closed for workers. `create_store` defaults to deferred construct so a corrupt `state.sqlite3` is not rewritten on open; supervisor reads of an existing older schema migrate.
- Worker recover removal: `WorkerRuntime.run_until_idle` and `WorkerDaemon.run_once` no longer call `recover_stale_tasks`. Orchestrator and CLI recover still do. `_wait_for_worker` ticks recover + `refresh_blocked_tasks` so short-lease crashes are reclaimed while the supervisor waits.
- Busy retry: `_session` retries `SQLITE_BUSY` / `SQLITE_LOCKED` on connect (5 attempts, exponential backoff + jitter) and counts lock errors. `busy_timeout` is unchanged.
- Heartbeat coalesce: `SQLiteSwarmStore.heartbeat_run_and_renew_lease` writes the run heartbeat and lease renewal in one transaction. File store keeps two calls. `WorkerRuntime` uses the coalesced path when present.
- Claim no longer refresh_blocked: `SwarmStore.claim_next_task` does not call `refresh_blocked_tasks`. Supervisor ticks own unblock. Daemon `run_once` does not refresh either.

Files: `puppetmaster/sqlite_store.py`, `store.py`, `store_factory.py`, `worker_runtime.py`, `orchestrator.py`. Tests: `tests/test_sqlite_concurrency.py`, `tests/test_sqlite_connection.py`.

No Pi / grok-bot worker. Marionette pin stays on 1.22.39 until a separate ride.

## v1.22.39 — 2026-08-29

**Cited freshness, last-wins residual inject, and negative-claim skip. No new store.**

Shared-context FINDINGs are no longer immortal prompt bodies. Withdrawal is a status or skip, never a delete. Unlabeled legacy artifacts still inject; reuse was already fail-closed.

- Fresh inject: `refresh_cited_freshness` recomputes existing `source_digests` before admission. Digest miss → `validation.status=stale` + `freshness_reason=digest_mismatch`. Missing cited path → stale + `unprovable`. Effort-index drops stale/superseded as cited truth. Persist via `save_artifact` when a store is present.
- Query-first residual: FINDING/GIST/RISK inject as compact last-wins handles plus an Overlap line that points at `puppetmaster show` / `effort-index`. Plan/PATCH bodies stay intact. `artifact_index.json` still keeps every admitted ref.
- Negative claims: SHA-256 of normalized scope + claim on failed GATE, rejected gist, and `ci_failed` host observations. Same fingerprint + fresh scope refuses re-enqueue (`reason=negative_claim`). Cited-byte change allows another attempt. No Discord-OS research table.

Files: `puppetmaster/validation.py`, `gist_admission.py`, `working_set.py`, `negative_claims.py`, `lifecycle.py`, `store.py`, `prewalk.py`, `scm_observe.py`, `gates.py`, `worker_runtime.py`. Tests: `tests/test_artifact_freshness.py`, `tests/test_shared_context_residual.py`, `tests/test_negative_claims.py`.

No Pi / grok-bot worker. Marionette pin stays on 1.22.38 until a separate ride.

## v1.22.38 — 2026-08-28

**One-shot host SCM observe plus per-worker browser isolate profiles. Not an Agent-Orchestrator daemon.**

CI / review / conflict facts are host observations. Independent reactions enqueue same-job children. `waiting_user` / HOLD / VETO suppress enqueue (retry later; suppressed ≠ delivered). Receipt `attention` is derived (`needs_you` | `working` | `ready` | `done` | `queued`) and never stored as a Kanban enum.

- `puppetmaster observe-scm <job_id>` / `puppetmaster_observe_scm`: `gh pr view` → `record_host_observation` → coordinator `enqueue_subtask`. Dedup by reaction signature. Terminal jobs record facts and do not enqueue. `ci_passing` is observation-only.
- Host observation documents keep extra keys (`reactions`) when a new observation is recorded.
- Browser: `PM_BROWSER_ISOLATE_KEY=job_id:task_id` (agentic stamps this per worker) skips shared `PM_BROWSER_CDP_PORT` attach and uses `~/.puppetmaster/browser-profiles/<digest>`. Explicit `PM_BROWSER_USER_DATA_DIR` still wins for auth handoff.

Files: `puppetmaster/scm_observe.py`, `metr_seams.py`, `receipt.py`, `browser_cdp.py`, `adapters/agentic.py`, CLI/MCP. Tests: `tests/test_scm_observe.py`, `tests/test_browser_cdp.py`.

No Pi / grok-bot worker. Marionette derived-Kanban UI is a separate pin.

## v1.22.37 — 2026-08-26


**METR seam closures: graph is the only dispatcher, listings are not a message board, the coordinator outlives workers, host receipts beat worker claims, one writer per subgraph.**

Additive. No HF attack mechanics. Marionette JSON keys unchanged; new job fields are optional.

- Graph dispatcher: worker `enqueue_subtasks` stay same-job children of the producing parent. Foreign `job_id`, a new job, or a parent that is not the producing task is `task.enqueue_refused`. Recruit / HOLD / VETO / mailbox protocol from workers is `reason=worker_protocol_refused`. Bounded role+instruction follow-ups still work.
- No cross-job message board: coordination-protocol gists are rejected at admission and filtered from shared-context injection, Frontier-adjacent gist filters, and effort-index. Cross-job inject requires `independently_supported` (host-admitted). Workers still cannot self-upgrade that status.
- Coordinator outlives workers: jobs persist original `goal` plus optional `acceptance_criteria` / `granted_authority`. `waiting_external` vs `waiting_user` is first-class. Failed GATE does not auto-enqueue merge/ship (`reason=gate_failed`). Completing or dying workers do not complete the job; `update_job_status(..., actor="worker")` no-ops terminal states.
- Host receipts beat worker claims: shipped/merged/released stays `worker_asserted` until a host observation (git SHA / CI / PyPI / gate). Repeat observations are idempotent (`puppetmaster/receipt.py`, `metr_seams.record_host_observation`).
- One writer per subgraph: coordinator HOLD / VETO / `subgraph_owner` first-class. A second writer is refused. Reuses leases + `reset_subgraph`; no parallel lock table.

Files: `puppetmaster/metr_seams.py`, `store.py`, `sqlite_store.py`, `gist_admission.py`, `artifact_status.py`, `receipt.py`, `models.py`, `lifecycle.py`. Tests: `tests/test_metr_seams.py`.

No Pi / grok-bot worker. Marionette pin unchanged.

## v1.22.36 — 2026-08-25

**Headed Chrome auth handoff: one durable profile and a shared CDP port so workers attach instead of spawning a throwaway login.**

Login and Cloudflare walls need a visible window the user can complete. The stdlib CDP engine no longer always launches `--headless=new` into a temp `pm-cdp-*` profile.

- `PM_BROWSER_HEADED=1` omits headless and opens `--new-window`. `browser_auth_handoff` forces headed.
- `PM_BROWSER_USER_DATA_DIR` keeps cookies on disk. Headed default is `~/.puppetmaster/browser-profile`. Temp profiles still delete on shutdown.
- `PM_BROWSER_CDP_PORT` is the attach address. `PM_BROWSER_ATTACH_ONLY=1` never launches; it fails calmly if nothing is listening.
- Harness sets `_JANITOR` via `set_janitor(True)` so worker atexit does not kill the shared Chrome. `reset_session` waits for the owned process group and debug port to die so a headed relaunch can reuse the port.
- Tool output never includes cookies or passwords. Live proof: headed `https://example.com` handoff, second `_Session` attach with `owns_proc=False`, worker shutdown leaves Chrome up, janitor reset closes it (`PM_BROWSER_LIVE=1 python -m unittest tests.test_browser_cdp_live`).

No Pi / grok-bot worker. Marionette pin follows in 0.9.357.

## v1.22.35 — 2026-08-25

**Issue #107: default routing no longer treats raw GPT-5 as the cheap auto pick when a GPT-5.6 successor is live on the same stream.**

Availability is per lane `(adapter, provider)`. Marionette Codex auth
(`agentic` + `openai-codex`) is not the Codex CLI adapter, and Cursor
GPT-5.6 Sol does not enable Codex GPT-5.4 mini. Packaged Agent Arena
Pareto snapshot is ranking only. `models recommend [--write]`.

Fallback routing keeps the bound registry as generation presence, so a
failed Luna/Composer run does not resurrect leftover GPT-5. Live proof:
`job_4acd87c90696` first-picked Composer and skipped GPT-5; after
`run_status_error`, fallback picked Luna and still rejected GPT-5.
Explicit `gpt-5` pins stay eligible. Fixes #107.

No Pi / grok-bot worker. Marionette pin unchanged.

## v1.22.34 — 2026-08-25

**Universal playbook recipes: five frozen ids on the existing gate and launch seams, not a Cursor plugin.**

Puppetmaster stays adapter-universal. These recipes stamp a generic verb, optional swarm roles, and complete gates onto jobs so agentic / cursor / claude-code / codex / hermes / openai see the same contract.

- Five ids: `investigation`, `bug-fix`, `feature`, `interrogate`, `hillclimb`. Explicit `--playbook` / MCP `playbook` / `playbook: <id>` in the prompt always wins. Unknown ids fail closed.
- Auto-match from prompt text. `PUPPETMASTER_PLAYBOOKS=0` disables auto-match; explicit pins still work. Kill-switch and "do it inline" are unchanged.
- `investigation` / `interrogate` launch `puppetmaster_start_swarm` (explore+review, or review+audit). Analysis only; no `require_diff`. Interrogate prefers `routing_policy=quality` and can force-delegate under the score bar. Hillclimb can too.
- `bug-fix` / `feature` / `hillclimb` launch `puppetmaster_start_implement`. Feature merges `require_diff` once. Hillclimb attaches a ratchet gate only when both `--ratchet-command` and `--metric` are set. Bug-fix does not attach an empty command gate.
- Default suggested verb is `puppetmaster_start_swarm`, not `*_cursor_swarm`. CodeGraph lookups and last-mile `puppetmaster_edit` still beat those recipes.
- CLI `--playbook` on swarm, review, should-delegate, and every implement adapter. MCP `goal_schema` carries the same enum.
- Tests: `tests/test_playbooks.py`. Live proof: `job_90da6c9254b7` (`playbook investigation e2e`, local adapter) stored `playbook=investigation` on explore+review task payloads with no `require_diff`.

No Pi / grok-bot worker. Marionette pin unchanged.

## v1.22.33 — 2026-08-25

**Portable working set: model switch is cheap by construction, without implying KV-cache portability.**

Provider prompt/KV cache is per-model. Artifacts do not transfer GPU or API
cache. This cut productizes the durable working set so a later model infers a
small fresh prompt against stored findings, not a 200k chat.

- Job-local `artifact_index.json` sidecar (compact refs via
  `compact_artifact_ref`). The job brief gets a **stable one-liner** naming the
  file; growing JSON is never inlined into the cached prefix.
- Instruction-aware warm-skip for read-only/analysis workers: fingerprint is
  scope bytes plus `sha256(role + instruction)`. Same files, different
  question does not inherit the previous answer. Prewalk implement never
  skips. Unlabeled artifacts fail closed.
- Router **cache affinity** (`balanced` / `cheap`): sibling workers prefer the
  previous same-job model when it still meets capability, so the shared
  job-brief prefix stays cacheable. Not used for `quality` / `escalating`.
  Kill switch `PUPPETMASTER_CACHE_AFFINITY=0`; per-task
  `payload.skip_cache_affinity`.
- Hermes workers already start a fresh `chat -q` (no `--resume`, isolated
  sessions). A Hermes model switch cannot replay transcript; retrieve the
  index / SQLite instead.
- `puppetmaster savings` counts working-set reuse skips (measured) plus a
  labeled avoided-inference token estimate. Not routed dollars. Not KV cache.
- Hermes billing/credentials treat `OPENROUTER_API_KEY` as a Hermes provider
  key (alongside Anthropic / OpenAI / Gemini).
- Kill switches: `PUPPETMASTER_WORKING_SET=0`,
  `PUPPETMASTER_WORKING_SET_REUSE=0`, `payload.skip_working_set_reuse`,
  `PUPPETMASTER_WORKING_SET_USAGE=0`.
- Tests: `tests/test_working_set.py`, `tests/test_router_cache_affinity.py`.

State travels; KV cache does not. Public line: work once, recall at $0, next
model sees findings not the chat.

No Pi / grok-bot worker. Marionette pin unchanged.

## v1.22.32 — 2026-08-24

**Fix: stale editorial capability_score beat a live local receipt.**

A five-worker swarm could keep picking `gpt-5` on a manual prior of 90
while `gpt-5.6-luna` already finished on the same host in 17s at
confidence 0.99. Missing SWE-bench stays unknown. This is issue #28's
later overlay, not a new evidence OS and not a Vals/LiveBench/Arena lab.

- Same-host latency / confidence / success receipts overlay editorial
  `capability_score` for that exact registry id + adapter + role.
- Editorial scores decay when a newer sibling is already running
  successfully here. No transfer across adapter, effort, harness, or role.
- ROUTING artifacts disclose why: `score_source` is `role_card`,
  `manual`, or `local_receipt`.
- One card / receipt remains one raw observation. No averages.
- Tests: `tests/test_local_receipt_overlay.py` (Benton case + guardrails).

No Pi / grok-bot worker. Marionette pin unchanged. Issue #101 stays
closed as not-planned for a public-board lab.

## v1.22.31 — 2026-08-24

**OMP / oh-my-pi TUI MCP install (not a worker).**

oh-my-pi (`omp`) already speaks native MCP. This cut adds the smallest
Pi-parity client: an idempotent writer for `~/.omp/agent/mcp.json`.

- `puppetmaster install-omp-mcp` and `setup --platforms omp` (alias `ohmypi`)
  write stdio MCP (`python -m puppetmaster.mcp_server`). Handshake unless
  `--skip-handshake`. Idempotent. Other servers and existing env are preserved.
- Default path is `~/.omp/agent/mcp.json`. `OMP_AGENT_DIR` overrides.
  `OMP_PROFILE` / `PI_PROFILE` writes `~/.omp/profiles/<name>/agent/mcp.json`.
- No TypeScript extension. No vendored `can1357/oh-my-pi`. No `omp` / `ohmypi`
  worker adapter. Do not lease `omp` as a subprocess.
- Skill text: OMP stays the TUI; use `start_implement` / `start_agentic` /
  `start_prewalk`; consume artifacts; nuke the job.
- Doctor `omp-pilot` is optional when nothing is installed, ok when MCP is
  present, warn when partial. Missing `omp` CLI is not a CI failure.
- Tests: `tests/test_omp_pilot_package.py` (unittest, temp HOME, no network).

No Pi / grok-bot worker. Marionette pin unchanged.

## v1.22.30 — 2026-08-24

**Fix: community scorecard import attached Max evidence to Low.**

`_identity_hit` matched `adapter_model_name` as well as registry id. Effort
variants intentionally share a wire name (`gpt-5.6-luna`), so a Max card
could overlay the Low sibling.

- Community import now matches exact registry id only, plus the existing
  adapter check.
- Regression: Max implement evidence stays on Max and does not attach to Low.
- No routing, scoring, bundle-format, or provider behavior changes.
- No Pi / grok-bot worker. Marionette pin unchanged.

Absorbed inbound PR #100 (re-implemented on this ladder; #100 was not merged).

## v1.22.29 — 2026-08-24

**Fix: selected Max never reached the worker on direct OpenAI GPT-5.6.**

`adapters/agentic.py` forced `reasoning_effort=none` for `openai` / `openai-api`
GPT-5.6 so a selected Max (or any non-none effort) was dropped before the
provider call. Completions plus tools then rejected implicit reasoning.

- Adapter `_extra_params` now passes `payload.reasoning_effort` through for
  direct OpenAI as well. Transport owns the GPT-5.6 contract.
- New `_openai_api_chat` used by `provider_chat` / `provider_chat_streaming`
  for slugs `openai` / `openai-api`.
- GPT-5.6 + selected effort not `none` → existing `_openai_responses_chat` /
  `_openai_responses_chat_stream` (tools + `reasoning.effort`).
- GPT-5.6 + no effort → Completions with `none` (current tool contract).
- Older GPT-5: omit `reasoning_effort` (unchanged).
- No routing, registry, or scoring policy changes. No new driver.
- No Pi / grok-bot worker. Marionette pin unchanged.

Absorbed inbound PR #97 (re-implemented on this ladder; #97 was not merged).

## v1.22.28 — 2026-08-23

**Fix: four DeepSeek-validated stdlib CDP and audit calibration defects.**

- **A. CDP Ping/Pong.** `_WS.recv` treated opcode 0x9 (Ping) and 0xA (Pong)
  as skip-and-continue. RFC 6455 requires a Pong with the same payload.
  The client now sends a masked Pong; unsolicited Pongs are still ignored.
- **B. Handshake Accept.** After HTTP 101, `Sec-WebSocket-Accept` must equal
  `base64(SHA-1(key + GUID))`. A mismatch or missing header is rejected.
- **C. Fail-closed measured tokens.** `actual_tokens_measured=(not usage[3])`
  treated a missing `tokens_estimated` key as measured. It is now True only
  when `tokens_estimated` is explicitly False; an omitted key is unknown
  (not ground truth).
- **D. Headline drift on measured runs.** `token_drift_ratio` /
  `cost_drift_ratio` used every reconciled task while `measured_runs` was
  unused. Calibration now uses measured (SDK) runs only so char/4
  approximations cannot skew the number. All-reconciled totals remain.

Marionette-safe: no harness / SSE / session JSON change. No Pi or grok-bot
worker adapter.

## v1.22.27 — 2026-08-23

**Fix: a dashboard could confidently serve the wrong project's state dir, and
nothing said so.**

`default_state_dir` hashes the git root of the caller's cwd *or* the cwd itself,
so a session opened at a non-git wrapper folder above the checkout took the
fallback and forked one logical project into two state dirs — a near-empty one
the dashboard showed and the busy one every job actually wrote to. The two boards
were pixel-identical and neither the CLI, the MCP tool, nor doctor contradicted
the empty one. The dashboard header now carries a project tag —
`<slug> · <first 8 hex of the state dir digest>`, rendered from `/api/meta` by a
pure `projectLabel()` — and the same label goes in the browser tab title, so
adjacent boards are distinguishable from the tab strip and the taskbar. The 8 hex
digits are load-bearing: the two forked dirs differed only by letter case once
the digest was stripped. **No existing state directory path changes** —
repointing a hash would orphan live job history.

- **Warn-only detection.** New `puppetmaster/state_health.py`
  (`diagnose_state_dir`, `short_warning`) returns a verdict from a closed set
  over directory stats only — no SQLite, and no `git` subprocess when the caller
  supplies the state dir. It resolves nothing and moves nothing. `doctor` reports
  it as a **state-identity** row (`warn` when forked, `optional` for a new or
  explicitly pinned dir, `ok` otherwise), alongside the existing `sqlite-state` row (which still reports the DB file).
  `sqlite-state` can still call a near-empty forked dir a benign "no local sqlite
  state yet"; `state-identity` is the row that contradicts that.
- **Three warning surfaces.** A `WARNING:` line on stderr when `serve()` starts,
  directly after the `Reading durable state from:` line it contradicts (stderr
  because that is what `--background` and the MCP launch redirect into
  `dashboard.err.log`); a `state_dir_may_be_wrong` warning plus an appended
  remedy in `run_dashboard`'s note, advisory and never `isError` since the server
  did start; and an escaped in-page banner. Every message is basenames and counts
  only — an absolute state dir carries the username and gets quoted verbatim into
  agent transcripts.
- **`/api/diagnostics`, deliberately not `/api/meta`.** The identity route is
  what every reuse check depends on: `dashboard_identity` reads a bounded body
  under a one-second timeout, so a slow or oversized response there degrades to
  "not my dashboard" and the CLI and MCP spawn duplicate dashboards. The
  filesystem walk lives behind its own TTL-cached route instead. Both routes gate
  the human-readable basename to loopback, so a `--mobile` peer of an
  unauthenticated board sees only a short state id.
- **Never second-guessed.** An `--all-projects` board never warns (it serves
  every project), and an explicit `--state-dir` or `PUPPETMASTER_STATE_DIR` is a
  deliberate choice — only the hashed `projects/` layout can fork.
- **Non-silent aggregation.** `list_all_projects_snapshot` reports a project it
  cannot read instead of dropping it, so an `--all-projects` board showing less
  than everything says so rather than erasing a project's job list with no log
  line and no wire field.

## v1.22.26 — 2026-08-23

**Fix: split artifact confidence into statuses so self-rating cannot admit memory or gists (#88).**

One `confidence` field mixed worker self-rating, adapter/process health, gate
bookkeeping, and implied evidence. A 0.95 self-rating could admit durable
memory / shared gists and render as a probability. Verification confidence
could be assigned just because PM parsed the response.

- **Statuses (additive):** `execution_status`, `grounding_status`,
  `claim_support_status`, `criterion_status`, `worker_self_rating`
  (non-authoritative). Legacy `confidence` still loads and maps to
  `worker_self_rating` only. Inventory and number-vs-status table:
  [ARTIFACT_STATUS.md](ARTIFACT_STATUS.md).
- **Admission:** `maybe_admit_finding_as_gist` and `Stitcher._promote_memories`
  require independent support (same-task accepting VERIFICATION or PM
  `claim_support_status=independently_supported`). Self-rating / `confidence`
  cannot admit. Worker payload cannot self-certify independent support.
- **Display (PM):** CLI feed, effort-index, dashboard tables/activity, and
  stitched bullets show status labels. Compact refs keep `confidence` for
  readers and add the new fields. No `xx%` / green-bar treatment of
  `worker_self_rating` on the PM side. Dashboard no longer paints
  `VERIFICATION 80%`.
- **No new calibrated score.** Do not invent
  `predicted_independent_gate_pass_probability` until a named outcome has
  held-out calibration.
- **Marionette:** additive artifact JSON only. Harness / SSE / session
  unchanged. Mari may still treat `confidence` as a bar until it adopts the
  new fields; this slice does not edit Marionette.
- **Tests:** `tests/test_artifact_status.py` plus gist/memory updates prove
  self-rating cannot admit.

## v1.22.25 — 2026-08-23

**Fix: close cell sqlite handles so Windows inspect/tempdir teardown does not WinError 32.**

Still the 1.22.24 named-cell slice. `CellRegistry.close()` checkpoints WAL and
releases connections so `inspect` / TemporaryDirectory cleanup can unlink
`*.sqlite` (and `-wal` / `-shm`) on Windows. No product scope added.

## v1.22.24 — 2026-08-23

**Feature: named cells (celld Durable Object slice) on local SQLite.**

Steal the useful celld bits — one named cell, one private SQLite, serial
inbox, idle hibernate, alarm resume, inspectable on-disk state — without
the fleet. No S3 coordinator, no LTX replication, no V8 isolates, no
Wrangler bundles, no distributed CAS ownership.

- **On top of SwarmStore:** cells are sibling files at
  `<state>/cells/<id>.sqlite`. Existing `state.sqlite3`, task leases, and
  resumable jobs are unchanged.
- **Serial inbox:** enqueue events; `process_one` dequeues a single row
  under a mutex/lease. A second handler for the same cell raises
  `CellBusyError`.
- **Hibernate / alarm:** idle cells persist and drop the in-memory worker.
  `next_alarm` lives in sqlite. `cell-tick` and the interned daemon poll
  wake due alarms.
- **Inspect:** CLI `puppetmaster cell-status` / `cell-inspect` / `cell-tick`
  and MCP `puppetmaster_cell_status` return path, inbox depth, hibernating,
  next_alarm. A human can open the file with `sqlite3`.
- **Marionette contract:** ADDITIVE CLI/MCP only. No harness, SSE, or
  session JSON shape changes.
- **Tests:** hermetic `unittest` (no pytest) proves serial inbox,
  hibernate-then-alarm resume, and on-disk sqlite magic.

## v1.22.23 — 2026-08-23


**Feature: Pi as a TUI/pilot package (not a worker adapter).**

Pi ships without MCP, sub-agents, or plan mode. This release adds an in-repo
pi-package that registers Puppetmaster MCP tools over stdio. Do not lease pi
as a subprocess worker; Pi stays the TUI.

- Package: puppetmaster/pi_package (@puppetmaster/pi-pilot) with a pi manifest,
  pi-package keyword, stdio MCP extension, skill, and optional prompt.
  Skill steers start_implement / start_agentic / start_prewalk / effort-index /
  show. Artifacts not transcripts; size the runtime; nuke the job.
- Install: puppetmaster install-pi-mcp and setup --platforms pi (idempotent).
  Writes ~/.pi/agent/mcp.json using the stdio MCP module and lists the bundled
  path in settings.json. Documented: pi install PATH_TO_PI_PACKAGE.
- Doctor: pi-pilot is healthy when the Pi CLI is visible, the package is listed,
  and Puppetmaster MCP is reachable. Missing pieces print the exact fix.
  Windows treats ``pi`` and ``pi.exe`` as the CLI (PATHEXT / PATH scan); a
  no-extension stub is visible, and package listings compare via resolve/samefile.
- Tests: hermetic unittest (no pytest). Live E2E is skipped unless PI_LIVE_E2E=1
  and a provider key plus pi are available; never faked.
- Docs: [PI.md](PI.md), ADAPTERS.md, CLI_REFERENCE.md. Does not reopen 1.22.22.

## v1.22.22 — 2026-08-23

**Feature: Grok Bot contained workers default to agentic (no Cursor SDK required).**

Grok Bot remains a remote-MCP *pilot*, not a `grok-bot` adapter and not a
CreateAgent fleet. When Cursor is not installed, implement / prewalk / swarm
pick the keys-only **agentic** in-process tool loop so a Grok Bot box (or any
Puppetmaster host with only provider keys) still gets the full runtime-size →
disposable worker → artifacts → effort-index → nuke loop.

- **Picker:** `pick_implement_adapter` / `pick_swarm_adapter` prefer Cursor only
  when the SDK + `CURSOR_API_KEY` are actually runnable. Otherwise an enabled
  agentic path with `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `GEMINI_API_KEY` /
  `GOOGLE_API_KEY` / `OPENROUTER_API_KEY` wins. Missing Cursor is not a sole
  failure.
- **Lock fail-closed:** a cursor-only platform lock with no Cursor errors with
  the fix: enable agentic, unlock, or install Cursor.
- **Doctor:** new `grok-bot-path` check — healthy when Cursor is missing and
  agentic keys are visible; cursor-only lock + no Cursor is `error`.
- **Docs:** `docs/GROK_BOT.md` lead recipe is `start_agentic` /
  `start_implement` (agentic) then `effort-index`, not `start_cursor_swarm`.
  Contained topology is remote MCP + worker subprocesses on the same box.
- **Tests:** hermetic `unittest` (no pytest); CI remains `unittest discover`.

## v1.22.21 — 2026-08-23

**Feature: effort-level artifact index (queryable memory on the effort ledger).**

`rollup_stores` remains the jobs/cost/tokens ledger. On top of it, Chief/Marionette
can now list compact artifact refs for one effort across jobs and worktrees
without opening worker transcripts or full payload bodies.

- **Query:** `index_effort_artifacts` reuses `compact_artifact_ref` and returns
  `id`, `type`, `sha256`, `claim`/`check`/`decision`, `confidence`, `job_id`,
  `task_id`, `created_at`. Filter by type and by claim/check/decision substring.
  Omit `effort_id` to resolve the most recently tagged effort from sidecar
  `tagged_at` / `efforts_seen`.
- **CLI:** `puppetmaster effort-index [--effort ID] [--type TYPE] [--query TEXT] [--expand] [--all-projects] [--json]`.
- **MCP / discovery:** `puppetmaster_effort_index` is registered on the stdio
  tool list (and remote supervise scope) so hosts discover it via `tools/list`.
- **Head-seat loop:** size via `route_task` / `auto_route` / `prewalk`, spawn a
  disposable Puppetmaster job, persist artifacts, die. Optional one-shot
  `gate`/tests on the worker worktree. No long-lived role bots; swarm is optional.
- **Tests:** hermetic `unittest` coverage (CI remains `unittest discover`).

## v1.22.20 — 2026-08-23

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#71](https://github.com/professorpalmer/Puppetmaster/pull/71)
(landed via absorb, not a merge of the fork branch).

**Feature: User-configurable default reviewer platform with fail-closed dispatch.**

Generic review dispatch now resolves in strict precedence order: explicit
adapter/platform selection, then the user's configured default reviewer,
then fail closed with an actionable error listing enabled valid reviewer
platforms and how to configure one. There is no built-in reviewer platform
default. If the configured reviewer is disabled or unavailable, dispatch
fails clearly and does not silently fall back. Explicit platform-specific
review commands such as `puppetmaster_cursor_review` remain platform-specific
and fail rather than reinterpreting the command. Reviewer-platform selection
is kept separate from model auto-routing.

- **CLI**: `puppetmaster platform reviewer [<platform>]` shows or sets the
  default reviewer; `--clear` unsets it. `puppetmaster review "<goal>"` uses
  that choice (or an explicit `--adapter`/`--platform`) and detaches by default.
  `puppetmaster platform status` shows the current default reviewer alongside
  enabled/disabled adapters.
- **MCP**: New generic `puppetmaster_review` and `puppetmaster_start_review`
  tools use the configured default or explicit adapter. Platform-specific
  tools such as `puppetmaster_cursor_review` remain unchanged.
- **Configuration**: `~/.puppetmaster/platform.json` gains `default_reviewer`
  field. Persisted alongside the platform lock's `disabled` list.
- **Fail-closed behavior**: Generic review dispatch with no configured default
  and no explicit adapter fails with an actionable error message, never silently
  falls back.
- **Tests**: Comprehensive regression tests cover precedence, configured-default
  use, unset fail-closed behavior, and disabled/unavailable configured defaults.

## v1.22.19

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#64](https://github.com/professorpalmer/Puppetmaster/pull/64)
(landed via absorb, not a merge of the fork branch).

**BREAKING — Feature: quality-aware, reproducible model routing.**

Routing roles and tool-loop requirements now come from a packaged, versioned
taxonomy instead of Python tables. Role aliases normalize to canonical roles,
and routing evidence records the taxonomy and registry authority used for each
decision. Selection accounts for enriched request size, context-window safety,
qualified role scorecards, and estimate calibration. The `cheap` policy is now
the cheapest sufficient model; the previous capability-agnostic behavior is
available only through the explicit `absolute-cheapest` policy.

- Requested review fails closed when no adequate independent judge runs, and
  successful review evidence identifies the judge, evaluator, and reviewed
  artifact. This intentionally replaces the prior pass-on-unavailable behavior.
- Model registries validate identities and adapters, preserve retired-model
  quarantine across discovery, expose a deterministic digest, and revalidate
  pins and escalation authority before dispatch.
- Recovery follows the newest failure and current registry authority. Audit
  feedback attributes rejected outputs to their producing models and separates
  qualified, role-specific objective outcomes by evaluation epoch.
- A versioned paired-routing evaluation corpus and runner compare balanced
  routing with strongest-eligible pinned baselines using deterministic grading,
  uncertainty-aware non-inferiority reporting, and opt-in non-interfering shadow
  decisions.

## v1.22.18

Leftover from the Marionette
[#102](https://github.com/professorpalmer/marionette/issues/102) /
[PR #103](https://github.com/professorpalmer/marionette/pull/103) absorb:
the structured `puppetmaster cost <job_id> --json` payload is now one reusable
function instead of living only inside the CLI handler.

- **`puppetmaster.cost.build_cost_report(store, job_id, registry=None)`.** Same
  JSON shape as before (`total_estimated_cost_usd`, `by_model`, `tasks`,
  `actual_cost`, `counterfactual`, `estimate_drift`). CLI `--json`, MCP
  `puppetmaster_job_cost`, and Mari all consume this function. No new economics
  database and no kernel-contract change.

## v1.22.17

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#56](https://github.com/professorpalmer/Puppetmaster/pull/56)
(landed via absorb, not a merge of the fork branch), plus stack-fit so
Antigravity timeouts stay timeouts.

**Feature: safely resumable jobs and honest delivery verdicts.**

Asynchronous starts accept an optional caller launch key with durable
full-request idempotency, return an opaque `job_ref` plus a bounded
`monitor_with` continuation, and keep internal run goals off Windows argv.
CLI and MCP observers share quality-aware delivery verdicts (`delivered`,
`degraded`, `blocked`, `pending`); cancellation and empty/degraded terminal
work are not successful delivery. Compact feeds can filter artifact types
without losing cursor progress.

- **MCP hang / Codex Windows launch**: `puppetmaster_live_artifacts_follow`
  returns terminal job state immediately instead of waiting for an artifact
  that can never arrive. Final JSON-RPC responses and keepalive notifications
  share one serialized, guarded stdio writer. On Windows, the default Codex
  launch resolves the npm batch shim to `node.exe` plus
  `@openai/codex/bin/codex.js`.
- **One-assignment swarm default**: analysis swarms default to one
  assignment. Structured role objects carry their own instructions and
  scopes; repeated legacy role names produce a visible fan-out warning.
  Read-only analysis has an orchestration-level worker-diff postcondition.
- **Runtime budgets**: streamed CLI adapters can enforce a captured-output
  limit. Cost reports expose token-volume and nominal-cost estimate drift
  without treating plan billing as zero resource consumption.
- **Stack-fit**: `output_limit_hit` is only acted on when it is the boolean
  `True`, so existing MagicMock adapter tests (and Antigravity timeouts)
  are not misread as a budget stop. API-key Antigravity setup
  (`modelProvider: gemini`) is documented in `docs/ADAPTERS.md`.

## v1.22.16

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#52](https://github.com/professorpalmer/Puppetmaster/pull/52)
(landed via [#53](https://github.com/professorpalmer/Puppetmaster/pull/53)), plus
live `agy` 1.1.18 headless fixes.

**Feature: Google Antigravity CLI (`agy`) as a first-class worker adapter.**

Google Antigravity (`agy`) is a first-class worker adapter. Canonical lock/adapter name is `antigravity`; registry alias `agy` resolves to the same adapter. Not enabled in anyone's platform lock by default — use `puppetmaster platform enable antigravity`. `models init` does not seed antigravity starter-registry rows; curated discovery is `models discover --source antigravity` when `agy` is installed.

- **Headless contract**: `--input-format stream-json` + `--output-format stream-json` with one stdin line `{"event":"user","message":{"content": prompt}}` (no `-p=`). Parse a json envelope, NDJSON `event==result` payloads, or a trailing `{...}` object. `--print-timeout` comes from `timeout_seconds`. Live `agy` 1.1.18 accepts `--add-dir` as a CLI flag; the adapter passes the task workspace once and still strips `--add-dir` from `extra_args`. `--disable-slash-commands` stays. `--dangerously-skip-permissions` is the **implement default** (live `agy` 1.1.18 still auto-denies tools under `request-review` even with `--mode accept-edits`); set `payload.dangerously_skip_permissions=false` to opt out. Never added in plan mode. Effort is not appended when the model slug already ends in `-high`/`-medium`/`-low`, or on models that reject `--effort` (Gemini 3.5 Flash).
- **Surfaces**: `puppetmaster antigravity` (alias `agy`), MCP `antigravity_command` on implement/edit, swarm analysis adapters, model-backed auto-route, implement priority (before agentic), curated discover source. Not in the browser-swarm enum. Analysis swarms stay read-only labeled (not `_EDIT_CAPABLE_ADAPTERS`).
- **Billing honesty**: PATH-only `agy` is unhealthy `unknown`. Healthy plan requires session files inside `~/.gemini/antigravity-cli` (empty dir is not a login). Healthy api requires `GEMINI_API_KEY`/`GOOGLE_API_KEY` *and* `agy` on PATH — a stray Gemini key used by agentic/hermes is not Antigravity proof. `agy` is canonicalized to `antigravity` at the lock gate so the alias cannot bypass `platform disable antigravity`.
- **Live E2E (agy 1.1.18 + Gemini API key):** analyze on `gemini-3.7-flash` returned a FINDING; implement wrote a tracked file and emitted a PATCH on `gemini-3.5-flash`. Gemini 3.6/3.7 implement on a free-tier key hit provider 503 (high demand) — the adapter failed closed, not a silent no-op.

## v1.22.15

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#49](https://github.com/professorpalmer/Puppetmaster/pull/49), plus
stack edits.

**Fix: the test suite silently retargeted itself onto live provider APIs on any
machine with an LLM API key.**

`tests/hermetic_env.py` isolated the suite from the host's Puppetmaster config
but not from the host's provider credentials. With, say, `GOOGLE_API_KEY` set,
`available_providers()` was non-empty, so the auto-route path in the
orchestrator reconciled the curated agentic catalog and persisted it through
`save_registry(..., default_registry_path())` — which resolves to the very
`PUPPETMASTER_MODELS_PATH` sentinel the harness had just created as
*deliberately missing*. From that point the registry stayed populated with
`agentic/gemini-*` for the rest of the process: every later "empty registry" or
"routes to claude-code/cursor/local" assertion saw `agentic`, and worker tests
quietly executed against the live API instead of the local stub. Measured on one
developer machine: **13 failures and 820s with keys present, 0 failures and 464s
without** — same commit, same box. CI was green throughout, because CI has no
keys.

- **Provider credentials are cleared for the suite**, derived from
  `PROVIDER_REGISTRY` rather than hardcoded, so a provider added later is
  covered without touching the harness. Includes the numbered rotation siblings
  (`OPENAI_API_KEY_2` …) and the presence vars that opt keyless local endpoints
  (Ollama / LM Studio) in. `PUPPETMASTER_DISABLED_PROVIDERS` is cleared too — a
  provider the developer disconnected in Settings shouldn't change what tests
  see either. Note `PUPPETMASTER_AUTODISCOVER=0` did *not* gate this path;
  catalog reconciliation runs on the routing path, not via autodiscovery.
- **A leaked registry now fails the test that caused it.** It is reaped so
  later tests stay isolated, and the leak is reported as a failure of the
  guilty test — reaping alone would *silence* the canary
  (`test_models_path_points_at_missing_sentinel` can no longer fail once the
  leak is always cleaned up before it looks). An `atexit` hook cannot do this:
  CPython prints "Exception ignored in atexit callback" and still exits 0.
  Clearing credentials fixes today's writer; this is the guard for the next code
  path that writes the pinned registry. Reaping happens *after* the test rather
  than before, so the stderr warning names the test that actually did it instead
  of the damage surfacing hundreds of tests later as an unrelated routing
  assertion. The `.discovery.json` sidecar is reaped with it.
- **`ensure_cursor_sdk` passes `--no-save`, and five tests stop shelling out to
  real npm.** `npm install --prefix X` also *writes the manifest* at X. The
  default prefix is `puppetmaster/..` — site-packages for a pip/pipx install,
  but the repo root for an editable install, an sdist, or a Docker `COPY` of
  the source, where it rewrote the project's own tracked `package.json`
  (bumping `@cursor/sdk` past its pinned range) so a later `git commit -a`
  shipped a dependency change nobody asked for. Node resolves `node_modules`
  without reading that manifest, so `--no-save` costs nothing. Separately,
  `SetupHooksStepTests` patched `install_cursor_mcp` but not
  `ensure_cursor_sdk`, so five tests ran a real network install; they now patch
  it. Measured on a `git archive` export: before, 7.9s and `@cursor/sdk`
  bumped; after, 2.7s, manifest untouched, no `node_modules`.
- **`test_daemon_worker_mode_uses_warm_worker` no longer flakes under load.**
  Its `thread.join(timeout=3)` is a real-time budget on reaping an
  already-finished job's thread. This was *not* the baseline failure above
  (that was the routing cascade, five lines further down the test); it is a
  separate flake that only became visible once the cascade was fixed. A genuine
  hang still fails the test; a busy machine no longer does.

## v1.22.14

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#46](https://github.com/professorpalmer/Puppetmaster/pull/46), plus
stack edits.

**Fix: `puppetmaster dashboard` for a second project silently shadowed the
first instead of starting its own server.**

Two independent defects, both confirmed by direct repro. Foreground: a stock
`ThreadingHTTPServer` sets `SO_REUSEADDR`, which has inverted semantics on
Windows — a second dashboard's `bind()` succeeds *over* the first's live
listener, so it prints a URL, opens a browser tab, and never receives a
single request (the kernel routes everything to the first binder; killing
the first silently hands the tab to the second, with no reload). Background/
MCP: the reuse check was a bare liveness probe (`GET /api/jobs` returns 200)
with no project identity, so a second project's `dashboard --background` (or
the `puppetmaster_dashboard` MCP tool) was told "reusing it" and handed the
*first* project's URL — and because the early return preceded the runfile
write, the second project got no runfile at all, so its own `--status` and
`--stop` had nothing to work with.

- **BREAKING: an explicit `--port N` on a busy port now fails instead of
  silently colliding.** Omit `--port` (the common case) and a busy port is
  auto-bumped to the next free one (capped at 20 attempts, then a clear
  error naming the range tried and suggesting `dashboard --stop`) — this is
  the default fix for the reported bug. But a *named* port is a promise a
  script/bookmark/reverse-proxy may depend on, so naming one that's taken now
  errors instead of quietly serving somewhere else; pass the new
  `--port-search` to opt back into bumping from an explicit `--port`.
- **Bind retry, not a probe-then-bind.** New `bind_dashboard_server()` binds
  on a dashboard-specific server class with `allow_reuse_address = 0` on
  Windows only (POSIX keeps it, where it only reclaims a `TIME_WAIT` socket —
  needed for an immediate restart after Ctrl-C) and retries on the *real*
  `OSError`/`PermissionError` (matching Windows' `EADDRINUSE` **and**
  `winerror == 10013`, not just `errno.EADDRINUSE`) — `ports.reserve_port()`
  was considered and rejected as the primary mechanism because its
  bind-probe-then-close has an inherent TOCTOU window.
- **Project identity on the wire.** A new `GET /api/meta` returns a hashed
  `state_dir_id` + pid (never the raw path — the board is unauthenticated
  and reachable off-loopback under `--mobile`) so `--background`/MCP reuse
  and `--status` can tell "this project's dashboard" from "something is
  listening." A pre-upgrade dashboard 404s the new route and is correctly
  treated as foreign — no coordinated upgrade needed. A project-scoped
  request never reuses a running `--all-projects` board, or vice versa.
- **Truthful port propagation.** The *child* now writes its own runfile
  (`--write-runfile`, internal) after it knows its real, possibly-bumped
  port; the parent only ever reads it back. Previously the parent recorded
  its own requested `--port`, which was simply wrong the moment the child
  bumped — this also fixes the `--mobile` banner/QR printing the
  pre-bump port before the bind even happened.
- **Own-project reuse, host-gated.** `--background` and the MCP tool both
  now check this project's own already-running dashboard — at whatever port
  it actually bound to, which can be past the requested one from an earlier
  bump — before probing the literal requested port, so a repeat call
  doesn't spawn a redundant second server for the same project. Gated on
  the tracked server's host matching the one requested: a loopback
  dashboard from an earlier plain `--background` is never "reused" for a
  later `--mobile` call, which needs an externally-reachable bind and would
  otherwise get handed an unreachable `127.0.0.1` URL.
- **`--status` compares against what it tracks, not what was just typed.**
  `dashboard --status` (bare, so `--all-projects` defaults off) after
  `dashboard --background --all-projects` now still reports the board it
  started; it previously compared the runfile against *this* invocation's
  `--all-projects` flag instead of the tracked record's own, so it wrongly
  reported "serving another project."
- New `tests/test_dashboard_ports.py` covers the bind retry and `/api/meta`
  against real bound servers; `tests/test_dashboard_background_identity.py`
  covers the CLI/MCP reuse wiring (mostly against a mocked identity check,
  for speed) plus the `--port`/`auto_port` argv derivation, with a couple of
  cases run against a real server to guard the wiring itself, not just the
  identity functions.

**Follow-up (adversarial review): the own-project-reuse pre-check had its own
bugs.**

- **Fix: an explicit `--port N` was silently discarded whenever this project
  already had a live tracked dashboard.** The reuse pre-check (both CLI and
  MCP) checked neither `auto_port` nor whether the tracked port matched the
  one just asked for, so a tracked dashboard on a *different* port was
  "reused" anyway — a regression against the `--port` semantics above:
  moving a project's dashboard to a new port required `--stop` first, with
  no error telling you so. Reuse of a tracked dashboard now requires either
  `auto_port` (no explicit `--port`, or `--port-search`) or that the tracked
  port equals the one requested.
- **Fix: `--host localhost` piled up unstoppable servers.** The reuse
  pre-check compared the requested host's *spelling* against the child's
  recorded host, which is always the literal address it bound (e.g.
  `127.0.0.1` — `--host` isn't forwarded for loopback names). `"localhost" !=
  "127.0.0.1"` never matched, so every repeat `--background --host localhost`
  spawned a brand-new server; only the last one was ever tracked, so the rest
  leaked until reboot. Both sides of the comparison now fold through the same
  loopback-alias table before comparing.
- **Fix: a slow or hostile listener on the port could hang or balloon a
  `dashboard` invocation.** `dashboard_identity`'s `timeout` bounded each
  individual `recv`, not the call — a peer trickling one byte at a time kept
  every `recv` under the timeout and could stall the caller far longer than
  the declared budget (measured: 12s against 1.0s), and an unbounded `.read()`
  would buffer an arbitrarily large body in full. It now enforces a real
  wall-clock deadline across the whole read and caps the body size. Also
  broadened its exception handling to cover `http.client`'s own exceptions
  (a truncating server, a non-HTTP squatter) — these used to escape as a raw
  traceback out of an ordinary `dashboard --background`, contradicting the
  function's own "returns None" contract.
- **Fix: `--status` called your own pre-upgrade dashboard "another
  project."** A dashboard predating `/api/meta` 404s that route, which is
  indistinguishable by liveness alone from a genuine foreign server — every
  existing user with a background board hit this in the upgrade window.
  `--status` now falls back to the runfile's own tracked pid: if nothing
  identifies itself but that pid is still alive, it reports the board as
  yours (noting identity couldn't be confirmed) rather than making the false
  claim that it belongs to someone else. This only changes what `--status`
  *reports* — the reuse path's identity requirement is unchanged.
- A handful of nits: an invalid `--port` (e.g. `70000`) was reported as
  "already in use," which was simply false — it's now reported as not a
  valid port; `dashboard --background`'s failure message is no longer
  generic (the detached child's stderr is now captured to a small log file
  and quoted on failure, instead of being discarded to `DEVNULL`); the
  literal-port reuse path no longer risks persisting a runfile with a null
  pid from a redundant identity round-trip.
- **Stack absorb:** MCP literal-port reuse now writes a runfile (and refuses
  a null-pid persist), matching CLI `_reuse`, so `stop=true` can tear down a
  dashboard that was already serving this project without a tracked marker.
  MCP spawn captures `dashboard.err.log` the same way `--background` does.
  The `puppetmaster_dashboard` tool description no longer advertises reuse
  as bare liveness on the port. A host/port retarget no longer clears the
  runfile before the replacement child binds (a failed `--mobile` after
  loopback used to untrack the still-running board), and a successful
  retarget SIGTERMs the previous pid so `--stop` is not left pointing at
  one server while another stays up.

## v1.22.13

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#43](https://github.com/professorpalmer/Puppetmaster/pull/43), plus
stack edits.

**Fix: `puppetmaster dashboard` never exited on Ctrl-C on Windows, and its
listening socket was never released either.**

`serve()` ran `ThreadingHTTPServer.serve_forever` on a daemon thread and
parked the main thread in an untimed `Thread.join()`. On Windows an untimed
lock acquire is uninterruptible, so the eval breaker set by `CTRL_C_EVENT`
was never checked, `KeyboardInterrupt` was never raised, and
`except KeyboardInterrupt: httpd.shutdown()` never ran. Ctrl-C did nothing;
the only way out was Ctrl-Break, closing the terminal, or `taskkill`.

- **Main-thread `serve_forever`.** `serve()` now calls
  `httpd.serve_forever(poll_interval=0.5)` directly on the main thread — the
  same shape stdlib's `python -m http.server` uses — instead of a daemon
  thread plus an untimed join. Ctrl-C now interrupts the loop and is
  swallowed with `"Dashboard stopped."`, exiting 0 (`dashboard.py` already
  advertises Ctrl-C as the normal way to stop).
- **Socket release.** `httpd.server_close()` now runs in a `finally` on the
  blocking path, so the port is actually freed on exit — it previously
  appeared nowhere in `dashboard.py`. The two existing dashboard HTTP tests
  that drive `serve(..., serve_forever=False)` against a manually-started
  thread now call `server_close()` too, so they stop leaking a bound
  listener on every run.
- **Behaviour change: a crash inside the serve loop now surfaces.**
  Previously an exception other than `KeyboardInterrupt` escaping
  `serve_forever` was raised on the daemon thread, where the thread excepthook
  printed it and `join()` returned normally — `puppetmaster dashboard` exited
  **0** with a dead server. On the main thread the exception now propagates,
  so the command fails loudly instead of silently. `main()` only pretty-prints
  `FileNotFoundError`, `ValueError` and `RuntimeError`, so an unexpected
  `OSError` here reaches the user as a traceback rather than an `error:` line.


## v1.22.12

Absorb of [@bsmi021](https://github.com/bsmi021) PR
[#40](https://github.com/professorpalmer/Puppetmaster/pull/40), plus
stack edits.

**Let a swarm actually use the timeout it was given, and make the
timeout record say what happened.**

- **Propagation.** `timeout_seconds` is advertised on
  `puppetmaster_start_swarm`'s schema, but only the `adapter` branch ever
  consumed it. A plain `start_swarm(goal, timeout_seconds=600)` fell
  through to `run <goal>`, which had no such flag, so nothing reached the
  task payloads that `Orchestrator._worker_wait_timeout` reads and the
  run silently used `max([60]) + 30` = 90s base / 270s ceiling. `run` and
  `swarm` now take `--timeout-seconds` / `--max-timeout-seconds`, `run`
  stamps them onto every role, and `start_swarm` forwards them on every
  branch (including a caller-supplied `--config`, where an explicit
  argument outranks the config's per-worker values). `start_cursor_swarm`
  now forwards the same flags.
- **BREAKING: explicit `max_timeout_seconds` is now used as given.**
  `_worker_hard_cap` was `max(base * 3, explicit)`, so an explicit
  ceiling could only ever *raise* it and there was no way to bound a run
  more tightly than 3x. It is now the explicit value, floored at the base
  timeout. **A config that already sets `max_timeout_seconds` below 3x
  base gets a lower ceiling than before** — e.g. `timeout_seconds: 900`
  with `max_timeout_seconds: 1200` drops from 2790s to 1200s. Remove the
  key to keep the 3x default. A batch that mixes capped and uncapped
  roles keeps the 3x floor, so one role's tight ceiling can't strip a
  sibling's extension headroom.
- **Honest reporting.** `_kill_and_report_timeout` was handed the *base*
  timeout, so a run extended to the 3x ceiling still reported "killed
  after 90s" — off by a factor of three, and silent about the extension.
  The `worker.timed_out` event and the blocked VERIFICATION artifact now
  carry `elapsed_seconds`, `base_timeout_seconds`, `hard_cap_seconds`,
  `extended`, and `limit_hit` (`base_timeout` /
  `went_quiet_after_extension` / `hard_cap`), and the message names the
  limit that actually ended the run. The old `timeout_seconds` key is
  kept.
- **Docs.** `_job_progress_cursor` now states that the progress signal is
  liveness, not productivity — `run.heartbeat` and `task.lease_renewed`
  fire for any live worker, so the extension is granted to essentially
  every one of them and the hard cap, not the base timeout, is the real
  kill deadline. The CLI help and the MCP schema say so too.

## v1.22.11

Absorb of [@bsmi021](https://github.com/bsmi021) PRs
[#35](https://github.com/professorpalmer/Puppetmaster/pull/35),
[#36](https://github.com/professorpalmer/Puppetmaster/pull/36), and
[#37](https://github.com/professorpalmer/Puppetmaster/pull/37), plus
stack edits.

- **claude-sonnet-5.** Curated `claude-code` / `agentic` / `hermes`
  catalogs gain Sonnet 5 (cap 87, $3/$15, 1M, `long-context`) so the
  router can select it. Agentic and Hermes keep `provider=anthropic`.
- **Discovery origin.** `models.discovery.json` records `live` vs
  `curated`. Doctor no longer ages compiled-in Claude/Codex/Hermes/
  agentic catalogs. `--probe` and `--write` both stamp origin.
  Preflight skips the clock TTL only for an explicit `origin=curated`.
- **Analysis prompt orientation.** Structured prompts open by locating
  `Your task` and label the artifact contract as output format so
  gpt-5.6 / Codex stop treating the contract as the subject.

## v1.22.10

**Fix: spawned Codex / Claude Code / Cursor workers read the delegate-first
rule and tried to start a swarm they cannot reach.**

A worker is a plain agent CLI with no `puppetmaster_*` MCP tools, but it
still loads `install-rules` output (`AGENTS.md`, `~/.codex/instructions.md`,
`~/.claude/CLAUDE.md`, the Cursor `.mdc`). The gate sat ahead of the
fallback, so workers burned a context load and returned a clarifying
question instead of findings.

- **Worker exemption first.** `RULE_BODY` now tells a worker to do the
  analysis or edit itself when the prompt carries a `Puppetmaster
  artifact contract:`, a `Role:` + `Goal:` header, or a
  `submit_findings` / `submit_report` instruction. The exemption sits
  above the delegate-first gate in every managed render.
- **Hand-maintained copies.** Repo `AGENTS.md` and
  `.cursor/rules/puppetmaster-workflow.mdc` are not generated from
  `RULE_BODY`; they get the same exemption, locked by test.

## v1.22.9

**Consume community SWE-bench Bash Only evidence as labeled implement
priors, without treating a leaderboard as ground truth.**

Follow-up to issue [#28](https://github.com/professorpalmer/Puppetmaster/issues/28)
and absorb of PR
[#30](https://github.com/professorpalmer/Puppetmaster/pull/30)
(@kbentonferguson): v1.22.8 shipped the scorecard plumbing; this cut
feeds it a real public board through an explicit mapping.

- **Connector.** Stdlib `puppetmaster.swebench_baseline` fetches the
  pinned Bash Only JSON (same mini-SWE-agent version only). Exact
  `leaderboard_name` → registry id; no fuzzy match. Library-only:
  write JSON, then `models import-baseline --dry-run`.
- **Scale.** Comparable rows share one `resolved_scale`. Mixed percent
  and unit-interval rates fail closed. Percent stores
  `quality = resolved/100`; rate stores `quality = resolved`.
  Capability stays a same-harness weak percentile. Provenance keeps
  harness, revision, sample count, and `not_ground_truth`.
- **Contract.** Import still never writes `capability_score`. Starter
  registry has no `codex/gpt-5-2`; that example is an operator mapping.
- **Router.** ROUTING artifacts merge card-level provenance when a role
  card drives the pick.

## v1.22.8

**Ground routing in optional role scorecards so a high editorial
`capability_score` cannot hide a weak implement card.**

Issue [#28](https://github.com/professorpalmer/Puppetmaster/issues/28):
catalog discovery can prove a model exists, but capability was still one
user-curated scalar. A `codex/gpt-5-5` scored 97 would win a need-80
implement over `gpt-5-4-mini` at 72 even when local receipts showed
slow, unfinished Codex runs. This slice adds evidence-backed, adapter-
scoped, per-role cards without rewriting routing into a utility function
and without silently mutating the global score.

- **Registry.** Optional `role_scorecards` (keyed by task role) and
  `score_provenance` on `ModelSpec`. `capability_score` stays the
  explicit manual fallback. Empty cards omit from saved JSON.
- **Router.** Ranks on `effective_capability_score(spec, role)` — a
  card `capability` int 0–100 overrides that role only. `ROUTING`
  artifacts and `puppetmaster route` now show score source, effective
  capability, provenance, and sample count. Empty cards keep today's
  picks.
- **Community baseline.** Versioned bundle at
  `docs/baselines/role-scorecards-v1.json` (also shipped in the wheel).
  Schema examples only — no invented SWE-bench / Aider numbers.
  `puppetmaster models import-baseline` matches adapter + id/name,
  never writes `capability_score`, and skips cross-adapter copies.
  `--dry-run` writes nothing; local cards win unless `--replace-cards`.
- **Discovery.** Same-adapter overlay uses `dataclasses.replace` so
  cards survive `models discover --write`. Kin / cross-adapter inherit
  still copies only `capability_score`.
- **Audit.** Collects role, elapsed, verification result, gate, retries.
  Prints recommendation-only `role_scorecard_suggestions`. `--apply`
  still writes `capability_score` only.
- **Tests.** `tests/test_role_scorecards.py` covers the #28 implement-
  card reject, import/discover preservation, and `--apply` isolation.

Not in this slice: weighted success − latency − cost utility, `fast` /
deadline policies, automatic global score mutation, or treating the
community bundle as a leaderboard.

## v1.22.7

**Fix: Codex and Claude Code worker runs failed to spawn on Windows once the
prompt got large — `[WinError 206] The filename or extension is too long`.**

Both adapters passed the fully enriched prompt as an argv element
(`codex exec … "<prompt>"`, `claude --print "<prompt>"`). On Windows the whole
command line goes through `CreateProcessW`, which caps it at **32767
characters**, so a prompt carrying repo census + CodeGraph context + a pasted
diff failed the spawn outright. The error names the *filename*, not the length,
so it reads like a missing or misresolved CLI — the failure was routinely
misdiagnosed. Linux/macOS have a far larger `ARG_MAX` and were unaffected.

- **Prompts now travel on stdin, not argv.** `build_codex_exec_command` emits a
  trailing `-` (Codex reads instructions from stdin) and
  `build_claude_code_command` emits `--print` with no prompt positional (same
  behavior). Neither passes a prompt positional *and* pipes stdin: Codex would
  otherwise append the piped text as a separate `<stdin>` block rather than
  treating it as the task.
- **`run_streamed_subprocess(..., stdin_data=...)`.** New optional keyword. When
  omitted, stdin stays `DEVNULL` exactly as before, so every other adapter is
  byte-for-byte unchanged. When supplied, the payload is written by a **daemon
  thread started after the stdout/stderr readers**, then stdin is closed. Doing
  the write inline would block before `process.wait(timeout=...)` could time out
  a child that never drains stdin — trading a hard spawn failure for a silent
  stall, the exact thing the original `stdin=DEVNULL` comment guards against.
- **`WinError 206` now explains itself.** The spawn-error path appends the
  measured command-line length and the 32767 cap, so any future argv regression
  (long `extra_args`, deep `cwd`, long executable path) reports the real cause
  instead of looking like a missing CLI.
- **Signatures stay source-compatible.** `build_codex_exec_command` and
  `build_claude_code_command` are exported from `puppetmaster.adapters`, so
  `prompt` is retained as an optional keyword and simply ignored rather than
  removed.

Not affected: the Cursor adapter already ships its prompt through the
`PUPPETMASTER_CURSOR_INPUT` environment variable (the Windows Unicode
environment block has no comparable limit). `hermes.py`'s `chat -q <prompt>` has
the same argv shape but is left alone here — its stdin behavior was not
verifiable in this environment.

Verified on Windows 11 with codex-cli 0.147.0: a 42,543-character prompt fails
to spawn on `main` (command line 42,816 chars → WinError 206) and completes
through stdin after the fix, with the instruction on the payload's final line to
prove the whole stream is read.

## v1.22.6

**Agentic/OpenRouter browser-swarm parity and durable autoresearch.**

Browser QA is no longer Hermes-only. The first-class `puppetmaster browser` /
`puppetmaster_start_browser_swarm` verb still prefers Hermes (`hermes chat -t
browser`, including private-URL local-engine fallback) and now accepts
`--adapter agentic` / MCP `adapter=agentic` for the standalone keys stack
(OpenRouter and other agentic providers) through the existing stdlib CDP
engine. Same acting-agent banner, React-controlled-input native setter,
network-truth capture, and strong-model floor (`min_capability=80`).

- **Adapter selection.** `resolve_browser_adapter` prefers Hermes when enabled,
  falls back to agentic when Hermes is locked out, and fails closed with a
  precise `platform enable` remediation when neither is usable. Explicit pins
  (`hermes` / `agentic`) are validated against the platform lock.
- **Agentic specs stay analysis.** Agentic browser workers set `mode=analyze`,
  `allow_browser=true`, and `no_edit=true` so `swarm_mode` stays `analysis`
  (no clean-tree guard) while `payload.side_effecting` still raises the
  ACTING AGENT banner.
- **CDP guardrails.** `browser_type` uses the native value setter + bubbling
  `input`/`change` events; `browser_click` dispatches real `mousedown` /
  `mouseup` / `click` MouseEvents; new `browser_network` returns captured
  fetch/XHR URL, status, and body so workers can judge HTTP 200 error
  envelopes. Wired into the agentic tool schema.
- **Surfaces.** CLI `--adapter hermes|agentic` and MCP `adapter` enum on
  `puppetmaster_start_browser_swarm`. Provider slug is adapter-aware
  (Hermes: anthropic/…; agentic: openrouter/openai/…).
- **Docs.** FEATURES / CLI_REFERENCE / ADAPTERS / AGENTS / bundled skill
  updated; Hermes remains the preferred browser adapter, not the only one.
- **Tests.** `tests/test_browser_swarm.py` covers resolve/fallback, agentic
  spec guardrails, CLI/MCP adapter selection, and CDP tool dispatch.
  `tests/test_browser_cdp.py` locks the native setter, MouseEvents, and
  network-log surface.
- **Durable autoresearch.** `puppetmaster research` now provides
  fingerprinted claims, lease-backed harness runs, typed result publishing,
  zero-token `think` recall, leaderboards, and verification by re-run.
  `ToyCompressionHarness` makes the protocol runnable without a GPU; see
  `docs/RESEARCH.md` for the extension contract.
- **Packaging and documentation.** The public README, feature matrix, CLI
  reference, adapter guide, package source map, bundled skill, and docs index
  now describe the v1.22.6 browser and research surfaces consistently.

## v1.22.5

**Exact registry pins and GPT-5.6 tool reasoning on direct OpenAI.**

Contributor Benton (kbentonferguson) plus a small maintainer follow-up on the
Sol catalog alias.

- **Exact registry IDs win.** `resolve_model_pin` prefers an exact enabled
  registry id over adapter-model and normalized-token aliases, so
  `agentic/gpt-5.6-sol` is not rejected as ambiguous when a Codex sibling
  shares the same adapter model name. Bare names stay fail-closed. (#22)
- **Direct OpenAI tool reasoning by family.** Agentic Chat Completions sends
  `reasoning_effort=none` for GPT-5.6 function-tool requests (named tiers and
  the catalog alias `gpt-5.6`) so OpenAI accepts tools; older GPT-5 omits the
  field because they reject `none`. OpenRouter defaults and `openai-codex`
  Responses mapping are unchanged. (#23)

## v1.22.4

**Rebuild v1.22.3 from a clean tree so untracked research WIP is not on PyPI.**

The v1.22.3 sdist/wheel was built from a dirty working tree and accidentally
included uncommitted `puppetmaster/research.py`,
`puppetmaster/cli/commands_research.py`, and `tests/test_research.py`. Those
files are not part of the Grok 4.6 overlay and are not wired into the CLI.
This release is otherwise identical to v1.22.3.

## v1.22.3

**Grok 4.6 lands as the Cursor workhorse for ambitious and agentic work.**

SpaceXAI shipped Grok 4.6 on 2026-08-12 with Cursor catalog id `grok-4.6`.
Without a starter overlay, `models discover --write` would have seeded it at
the conservative capability 60 / \$0 / \$0, letting it undercut Composer on
mid-tier work.

- **Starter overlay.** New `cursor/grok-4-6` (capability 99, nominal \$2 / \$6,
  plan-billed, 500K context, `vision`, default High+Fast via
  `payload_defaults.params`) sits on the Sol / Opus 4.8 rung, so balanced
  routing prefers it over GPT-5.6 Sol (\$5 / \$30) for Sol-class work while
  Opus 5 / Fable 5 stay the tip at 100.
- **Grok 4.5 stays put.** `cursor/grok-4-5` keeps capability 97 and its prices
  so existing pins, allowlists, and cost history remain valid; it is now the
  prior Opus-class rung and the right-sized pick in the mid-90s. The
  `workhorse` tag moved to 4.6.
- **Discovery and catalogs.** `grok-4.6` added to the Cursor nominal usage
  rates (\$2 / \$6) and to the OpenCode Go curated model list.
- **Docs.** [docs/MODEL_ROUTING.md](MODEL_ROUTING.md) gains the `grok-4-6` tier
  row plus a Sol-class routing example; [docs/FEATURES.md](FEATURES.md) counts
  twelve starter tiers.
- **Tests.** New starter-registry and routing coverage in
  `tests/test_puppetmaster.py` (4.6 identity, 4.5 < 4.6 == Sol < Opus 5,
  min-capability 98 routes to `cursor/grok-4-6`) and curated-catalog coverage
  in `tests/test_opencode_go.py`.

## v1.22.2

**Shared verified context (DeLM-inspired): admitted gists, selective unfold, adaptive enqueue, dashboard Frontier.**

Peers coordinate through durable compact discoveries instead of prompt-routing
every update through a central merge step — without removing the orchestrator.
Inspired by Decentralized Language Models (arXiv:2606.10662); compounds with
Puppetmaster's State-Not-Tokens durable-artifact thesis.

- **Gist admission.** New `ArtifactType.GIST` with
  `admission` ∈ `{pending, admitted, rejected}`.
  `puppetmaster/gist_admission.py` filters pending/rejected gists at
  `resolve_artifacts_via_edges` and prewalk injection; high-confidence FINDINGs
  auto-materialize admitted gists from `WorkerRuntime`. Events:
  `gist.admitted` / `gist.rejected`.
- **Selective unfold.** `unfold_shared_context(..., level=gist|summary|raw)`
  expands compact claims on demand (summary_ref / source_artifact_ids).
- **Bounded adaptive enqueue.** `SwarmStore.enqueue_subtask` +
  `maybe_enqueue_follow_ups_from_artifact` (`payload.enqueue_subtasks`) with
  depth / children / job caps and fingerprint dedupe. Events:
  `task.enqueued` / `task.enqueue_refused` / `task.enqueue_deduped`.
- **Dashboard Frontier.** Job view shows queue + gist-admission chips, lists
  gist claims inline, and adds an auto-open **Gists** artifact section.
  `status_snapshot()["frontier"]` / `build_job_snapshot()["frontier"]` carry
  the numbers.
- **Tests.** `tests/test_gist_admission.py`,
  `tests/test_shared_context_waves.py`, `tests/test_dashboard_frontier.py`,
  `tests/test_delm_shared_context_e2e.py` (SQLite + live HTTP).

## v1.22.1

**Add a reproducible remote MCP e2e fixture.**

- Added `examples/grok-bot-remote-e2e/` as a shippable fixture workspace for
  remote MCP review and implement validation.
- Added ignore rules and tracked validation markers so dependency installs,
  local state, logs, and implement results do not pollute the repository.
- Added a green `npm test` path and linked the fixture from the example and
  remote MCP documentation.

## v1.22.0

**Grok Bot harness: authenticated remote MCP (streamable HTTP) as a pilot path.**

Grok Bot can only attach remote HTTP/SSE MCP connectors — not local stdio
(`python -m puppetmaster.mcp_server`). This release adds an additive remote
transport over the existing tool handlers so Grok Bot can supervise the same
durable jobs/artifacts Cursor Agent already uses. Grok Bot remains a *pilot*,
not a leased worker adapter (no fake `grok-bot` adapter).

- **Remote transport.** New ``puppetmaster/mcp_remote.py`` serves Streamable
  HTTP at ``/mcp`` (MCP 2025-03-26) plus legacy ``/sse`` + ``/message``, with
  unauthenticated ``/health``. Zero new dependencies (stdlib
  ``ThreadingHTTPServer``). Stdio MCP is unchanged.
- **Auth + guards.** Mandatory bearer token
  (``Authorization: Bearer`` / ``X-Puppetmaster-Token``, from ``--token``,
  ``--token-file``, or ``PUPPETMASTER_MCP_TOKEN``; auto-generated if omitted).
  Origin allowlist (DNS-rebinding guard), per-IP rate limit (default 120/min),
  JSONL audit on stderr / ``--audit-log``.
- **Supervise-first scope.** Default ``--scope supervise`` exposes doctor,
  start review/plan/swarm, status/logs/live artifacts/show, and CodeGraph
  reads. Implement/edit/browser/mutating tools stay off until
  ``--scope implement`` / ``PUPPETMASTER_MCP_REMOTE_SCOPE=implement``.
- **CLI.** ``python -m puppetmaster mcp serve-remote`` and console script
  ``puppetmaster-mcp-remote``; ``--print-connector`` emits Grok Bot connector
  JSON for tunnels / reverse proxies.
- **Docs.** New [docs/GROK_BOT.md](GROK_BOT.md); SECURITY / FEATURES /
  CLI_REFERENCE / docs index updated. Honest about v1 follow-ups (hosted
  deploy, marketplace packaging, implement-by-default later).
- **Tests.** ``tests/test_mcp_remote.py`` covers auth, scope filtering,
  streamable initialize/tools/list/call, health, and rate limiting.
  ``tests/test_mcp_remote_e2e.py`` drives a full HTTP loop (initialize →
  tools/list → doctor → start_* → status/show → 401 + scope deny) on an
  ephemeral port with no tunnel. ``tests/test_harness_regression_guards.py``
  locks the stdio tool floor (doctor + implement present) and the adapter
  inventory (no ``grok-bot``).
- **Grok Bot handshake (live-proven: Plugins connected / tools=50).** Echo
  any non-empty client ``protocolVersion`` (no allowlist; default only if
  missing). Minimal capabilities
  ``{"tools":{"listChanged":false},"logging":{}}`` — no ``experimental``, no
  ``instructions``. Dual Accept → ``application/json``; SSE only when
  event-stream is present without JSON. CORS-expose ``Mcp-Session-Id``.
  Long-lived GET ``/mcp`` SSE keepalives. Compact ``tools/list`` via
  ``remote_tool_to_json`` (desc ≤280 / prop desc ≤120 / simple schema /
  ``additionalProperties: false`` / required ⊆ properties). Stdio tool
  surface and worker adapters untouched. Regression:
  ``GrokBotHandshakeRegressionTests``.

## v1.21.14

**ChatGPT Codex agentic swarms: map ``reasoning_effort``; salvage unlabeled FINDINGs.**

Agentic openai-codex workers were HTTP 400ing with
``Unsupported parameter: reasoning_effort`` because swarm defaults inject the
Chat Completions key and Responses/Codex reject it. Map that key into nested
``reasoning`` (Marionette pilot shape) and promote labeled/file-cited analysis
prose into typed FINDING/RISK/DECISION when ``submit_findings`` is skipped.

- **Responses body.** ``_build_responses_body`` pops top-level
  ``reasoning_effort`` and, when non-``none``, emits
  ``reasoning: {effort, summary: "auto"}``. Bare key is never forwarded.
- **Unstructured promote.** Analyze mode that returns FINDING:/RISK:/DECISION:
  lines or file-cited prose still degrades verification, but typed artifacts
  land so Marionette quality gates see signal (``promote:unstructured``).
- **Tests.** ``tests/test_openai_codex.py`` covers the effort map; agentic
  standalone covers promote / no-promote crumbs.

## v1.21.13

**Passive provider rate-limit harvest with preemptive admission.**

Agentic workers now read OpenAI/Anthropic ``x-ratelimit-*`` headers from every
provider response, persist remaining/reset under ``~/.puppetmaster``, and fail
over *before* a hard 429 when a harvested window already reports
``remaining=0``. Lifted from the codex-router harvest pattern; Puppetmaster
keeps task-aware routing as the brain.

- **Parse + store.** ``rate_limit_headers.py`` / ``rate_limit_state.py``
  (WAL SQLite, no secrets). Kill switches:
  ``PUPPETMASTER_RATE_LIMIT_HARVEST=0``,
  ``PUPPETMASTER_RATE_LIMIT_ADMISSION=0``.
- **Admission.** ``admit_or_raise`` in the agentic call path; only
  ``remaining=0`` quota windows preempt (``Retry-After`` is diagnostic so
  multi-key rotation still works). Partial upserts coalesce so a bare 429
  cannot wipe an active token window.
- **Doctor.** ``rate-limit-harvest`` warns when exhausted windows are still
  blocking.
- **Keys UX.** ``puppetmaster keys`` rejects doubled pastes into the hidden
  prompt and reports character count without echoing the value.
- **Tests.** Hermetic ``tests/test_rate_limit_harvest.py``; hermetic env
  isolates ``PUPPETMASTER_RATE_LIMIT_PATH``.

## v1.21.12

**Z.AI, MiniMax, and NVIDIA NIM as agentic worker providers.**

Marionette-keyed pilots can drive Puppetmaster agentic workers through the
same provider credentials: ``ZAI_API_KEY`` / ``GLM_API_KEY`` / ``Z_AI_API_KEY``,
``MINIMAX_API_KEY``, and ``NVIDIA_API_KEY``.

- **Provider descriptors.** ``zai`` (OpenAI wire → ``https://api.z.ai/api/paas/v4``),
  ``minimax`` (Anthropic wire → ``https://api.minimax.io/anthropic``, with
  ``/v1`` normalized for ``/messages``), and ``nvidia`` (OpenAI wire →
  ``https://integrate.api.nvidia.com/v1``) in ``PROVIDER_REGISTRY``.
- **Agentic wiring.** ``_PROVIDER_ENV_HINTS`` plus small curated agentic catalog
  rows so discover/auto-route unlock these providers when keys are present.
- **Regression coverage.** Hermetic ``tests/test_marionette_keyed_providers.py``
  for ``get_provider``, ``available_providers``, wire dispatch, and catalog stamps.

## v1.21.11

**ChatGPT Codex OAuth as a first-class agentic worker provider.**

The same ``OPENAI_CODEX_TOKEN`` Marionette pilots use now drives agentic
swarm/implement workers against ``https://chatgpt.com/backend-api/codex``
(Responses SSE; stream-required). Codex-only installs no longer need a second
HTTP key for workers.

- **Provider descriptor.** ``openai-codex`` in ``PROVIDER_REGISTRY`` with
  ``OPENAI_CODEX_TOKEN``, originator/Cloudflare headers, and optional
  ``ChatGPT-Account-ID`` from JWT claims.
- **Always-stream Responses.** Non-stream creates are rejected by the Codex
  backend; ``provider_chat`` and ``provider_chat_streaming`` both take SSE.
- **Model id normalization.** Strips ``openai-codex:`` / ``cursor/`` prefixes
  and maps ``gpt-5-6-*`` registry hyphens to ``gpt-5.6-*``.
- **Regression coverage.** Hermetic ``tests/test_openai_codex.py``.

## v1.21.10

**Fail fast when model-backed auto-routing cannot resolve a model.**

Auto-routed worker specs for model-backed adapters now reject an empty or
ineligible model registry before task creation, with a role-, adapter-, and
next-step-specific error instead of reaching the adapter as ``model=None``.

- **Early routing guard.** Empty registries and no-eligible-model decisions
  raise ``NoEligibleModelError`` before dispatch, preventing opaque
  ``no_model`` worker failures.
- **Safe pass-through.** Local adapters and explicitly pinned models retain
  their existing pass-through behavior when no registry is available.
- **Regression coverage.** Added lifecycle tests for empty registries,
  ineligible routing, local auto-route, explicit pins, and zero task creation.

## v1.21.9

**First-class OpenCode Go support for agentic workers.**

Marionette's ``OPENCODE_GO_API_KEY`` subscription credential now drives
Puppetmaster agentic workers against ``https://opencode.ai/zen/go/v1`` (not
OpenRouter billing), with flat model ids and the published per-model endpoint
table.

- **Provider descriptor.** ``opencode-go`` in ``PROVIDER_REGISTRY`` with
  ``OPENCODE_GO_API_KEY``, numbered key-pool rotation, base-URL override, and
  CLI ``keys`` wizard support.
- **Per-model wire routing.** Chat models (DeepSeek V4, Kimi, GLM, MiMo, Hy3,
  Grok, …) use ``/chat/completions``; MiniMax/Qwen use ``/messages``; GPT 5.6
  Luna uses the stdlib OpenAI Responses transport (``/responses``, Bearer
  auth, no ChatGPT-only headers/metadata) — never silently posted to
  chat/completions.
- **Go quirks.** Flat-namespace normalization, reasoning dialects, and the
  MiMo Pro output ceiling — stdlib-only, no Marionette transport duplication.
- **Upstream 401 blocks.** ``Request blocked by upstream provider`` is
  classified as retryable (not a dead key), so health/retry state does not
  disconnect a valid subscription credential. Useful error bodies are preserved;
  secrets are not logged.
- **Catalog + tests.** Plan-billed Go entries (including GPT 5.6 Luna) in the
  agentic curated catalog; hermetic coverage for descriptor, routing, Responses
  conversion/parse/SSE/tool round-trip, request construction, and error
  classification.

## v1.21.8

**Synchronize public release documentation with the current package version.**

- **Release markers.** Align README, feature-matrix, docs-index, and package
  metadata references with v1.21.8.
- **Historical notes.** Preserve the v1.21.7 Codex normalization and v1.21.6
  quality-control entries as versioned release history.

## v1.21.7

**Codex flat artifact normalization and stricter structured-result validation.**

Codex read-only workers now retain useful flat JSON artifacts without weakening
the typed and nested-wrapper contracts used by other adapters.

- **Flat Codex artifacts.** Infer finding, risk, and decision types from
  meaningful semantic values while preserving metadata-bearing findings.
- **Ambiguity and malformed-result guards.** Ignore empty companions and reject
  ambiguous or non-string primary values so invalid responses cannot appear as
  successful structured analysis.
- **Tests.** Added parser and Codex lifecycle regressions covering normalization,
  adapter scoping, metadata collisions, and malformed responses.

## v1.21.6

**Agentic acceptance-criterion reporting, fail-closed evidence normalization, and honest catalog preflight.**

Structured agentic workers can report per-criterion status through ``submit_findings``;
verification stamping normalizes task-scoped evidence fail-closed with a non-raising
fallback; agentic preflight treats empty cached discovery as unverified while
authoritative absence and credential failures still block.

- **Structured agentic criterion status.** Agentic analyze/implement workers may
  return an ``acceptance_criteria`` array on ``submit_findings`` (criterion,
  status, evidence); rows carry through to verification artifacts.
- **Fail-closed evidence normalization.** Task-scoped rows reject malformed
  evidence, downgrade ``passed`` / ``failed`` without concrete evidence to
  ``unknown``, and leave omitted criteria ``unknown`` / ``not_reported`` � never
  silently ``passed``.
- **Non-raising verification fallback.** When canonical criterion stamping
  raises, verification payloads fall back to all-``unknown`` task-scoped rows
  instead of leaking raw worker output or aborting artifact save.
- **Agentic empty-catalog unverified fallback.** Preflight treats a fresh empty
  agentic discovery snapshot as catalog-unverified (allow dispatch with warning);
  other adapters still treat empty fresh catalogs as authoritative absence blocks.
  Credential and authoritative catalog failures still block.
- **Tests.** ``tests/test_quality_control.py``, ``tests/test_agentic_standalone.py``.

## v1.21.5

**Deterministic quality control: contradiction conflicts, execution provenance, and acceptance criteria.**

Stitched summaries and stored artifacts now surface honest disagreements, per-artifact
execution truth, and explicit acceptance-criteria status without breaking existing
file, SQLite, or MCP contracts.

- **Contradiction conflicts.** Stitch-time detection removes high-confidence
  contradictory peers from ordinary Findings and surfaces them as visible
  Conflicts with artifact ids, claims, evidence, downgraded confidence, and
  source-verification status. Path:line evidence is checked only under the
  resolved repo root (source-safe; escapes fail closed).
- **Execution provenance.** FINDING / RISK / DECISION / VERIFICATION artifacts
  carry additive ``payload.execution_provenance`` (adapter, router model,
  tokens/cost when known). Missing usage or cost stays explicitly unknown ?
  never a fabricated zero.
- **Acceptance criteria.** Explicit ``Acceptance criteria:`` blocks (or structured
  task fields) are preserved through adapter prompt assembly and re-anchored after
  job-brief / memory / CodeGraph inserts. Verification artifacts report
  per-criterion status; omitted criteria stay ``unknown`` / ``not_reported``.
- **Backwards compatibility.** Additive payload fields only; file + SQLite stores
  and MCP tool shapes unchanged. ROUTING / PATCH / GATE artifacts untouched.
- **Tests.** ``tests/test_quality_control.py``.

## v1.21.4

**Collision-proof centralized run IDs for detached MCP launches.**

Same-millisecond MCP / CodeGraph / swarm starts could collide on run IDs and
overwrite each other's detached log or config paths. Run identity is now
centralized and reserved exclusively before launch.

- **Centralized run IDs.** Shared allocator covers MCP ``start_*``, CodeGraph
  index jobs, and ``swarm_launch``, with uniqueness across threads and
  processes in the same millisecond.
- **Exclusive path reservation.** Detached log and config paths are claimed
  exclusively so concurrent launches cannot clobber each other.
- **Regressions.** Same-ms thread/process collision cases covered in tests.

## v1.21.3

**Dependency-aware reusable validation protocol (additive core).**

Minimal shared contract so hosts (e.g. Marionette) can reuse completed findings
honestly without overloading ``Artifact.sha256`` or inventing a parallel store.

- **Validation fingerprint.** ``puppetmaster.validation.compute_validation_fingerprint``
  binds repo ``HEAD``, scoped working-tree source bytes (dirty/untracked included
  when scoped), and evaluator/rules digests. Scoped/rules paths are confined to
  the resolved repo root (absolute / ``..`` / symlink escapes fail closed; outside
  bytes are never hashed). Missing/unreadable inputs fail closed with explicit
  path lists. ``Artifact.sha256`` remains content integrity only.
- **``payload.validation`` convention.** Optional additive block:
  ``fingerprint``, ``status`` (``fresh``|``reused``|``stale``|``superseded``),
  repo/head/scope metadata, and ``source_artifact_ids`` when reused. Older
  artifacts without the block still load.
- **Store helpers.** ``lookup_artifacts_by_validation_fingerprint`` (bounded scan;
  excludes stale/superseded/non-substantive) and idempotent
  ``record_derived_from`` materializing ``GraphEdgeType.DERIVED_FROM`` with
  same-job ownership checks. File + SQLite parity; no schema-breaking migration.
- **Selective reset surface.** CLI ``reset-subgraph`` and MCP
  ``puppetmaster_reset_subgraph`` expose lease-safe ``reset_subgraph``. Active
  leases refuse with ``ActiveTaskLeaseError`` / ``isError``. Prior produced
  outputs are labeled ``superseded`` (audit history retained; nothing deleted).
  File + SQLite emit one canonical ``subgraph.reset`` including
  ``superseded_artifact_ids``; SQLite supersession commits in the same
  transaction as the task reset. CLI/MCP return surfaces share
  ``superseded_artifact_ids``.
- **Compact artifact refs.** CLI ``artifacts --refs`` and MCP
  ``puppetmaster_artifacts`` ``refs=true`` return small stable records
  (id/type/task_id/sha256/confidence/created_at, concise claim/check/decision,
  evidence summary with bounded/truncated items, validation metadata without
  absolute ``repo_root``). Default full output unchanged.
- **Tests.** ``tests/test_validation_protocol.py``.

## v1.21.2

**Analyze workers can inspect origin/* when the checkout trails upstream.**

Read-only agentic analysis had no shell, so workers could only see stale HEAD
files and falsely failed "is this fix present?" checks. ``git show`` against
already-fetched tips also crashed on Windows when stdout hit cp1252.

- **Analyze ``run_terminal``.** Git-read-only allowlist (``show`` / ``log`` /
  ``status`` / ``diff`` / ``rev-parse`` / �). Mutating git and non-git shell
  stay refused.
- **UTF-8 terminal capture.** ``encoding=utf-8`` + ``errors=replace``, plus
  non-interactive git pager env, so ``git show`` never dies on Unicode.
- **Tests.** Analyze schema + allow/refuse cases in ``test_agentic_standalone``.
## v1.21.1

**Hard-refuse untracked MCP start_*/implement when Marionette requires tracker-visible swarms.**

Marionette Cursor-CLI pilots set `MARIONETTE_TRACKABLE_SWARMS=1` on the Agent
child so Puppetmaster MCP grandchildren cannot create jobs that skip the Swarm
Tracker. Soft prompt bans were not enough — Agent calls MCP tools directly.

- **`trackable_swarm_mcp_blocked` / `call_tool`.** When the env flag is truthy,
  refuse `puppetmaster_start_*` and sync job verbs (`cursor_implement`,
  `claude_implement`, `codex`, `agentic`, `openai`, `cursor_swarm`) with a clear
  shell-swarm fix hint. CodeGraph and wiki tools stay allowed. Off by default
  so plain Cursor IDE MCP is unchanged.
- **Tests.** `tests/test_trackable_swarm_mcp.py`.

## v1.21.0

**Claude Opus 5 is the everyday frontier — near-Fable 5 at half the price.**

Anthropic shipped Claude Opus 5 (API id `claude-opus-5`, 2026-07-24): near-Fable
intelligence on coding/knowledge work at Opus 4.8's `$5/$25` per-MTok (half of
Fable's `$10/$50`), no 30-day retention requirement for general access, and the
new default on Claude Max. Puppetmaster routes tip-of-stack work to Opus 5 by
default and keeps Fable as the absolute tip when you want it.

- **Registry seeds.** `cursor/claude-opus-5` (cap 100, plan-billed, `$5/$25`
  nominal) and `claude-code/opus-5` (cap 100, `$5/$25`, 1M context). Shares the
  tip ceiling with Fable; cost-aware policies prefer Opus 5. Opus 4.8 stays at
  99 as the declared fallback when Opus 5 / Fable are unavailable.
- **Defaults.** `DEFAULT_CLAUDE_CODE_MODEL` and the Claude Code MCP model hint
  now point at `claude-opus-5`.
- **Discovery.** Cursor frontier-kin alias `opus-5` → `claude-opus-5` with
  matching nominal rates; curated `claude-code` / `agentic` / `hermes` catalogs
  include Opus 5 (and Fable on the Claude Code curated list for parity).
- **Routing.** Hardest balanced tasks land on `cursor/claude-opus-5` (cheaper
  tip than Fable at equal capability). Fable remains available for explicit pin
  / absolute tip.
- **Docs.** `docs/sample-models.json` aligned. Focused registry/router/default
  tests updated for the Opus 5 ceiling.

## v1.20.10

**Windows CodeGraph UTF-8 console hardening.**

- CLI CodeGraph passthrough writes Unicode markdown via UTF-8/replace so cp1252 consoles no longer raise `UnicodeEncodeError` on glyphs like U+26A0.
- `_decode_stream` and provision/repair `subprocess.run(..., text=True)` paths force `encoding=utf-8`, `errors=replace`.
- `_nonpaging_env` setdefaults `PYTHONUTF8=1` and `PYTHONIOENCODING=utf-8` for child CLIs.
- Focused regression coverage in `tests/test_codegraph_utf8.py`.
## v1.20.9

**Muse Spark agentic hardening: auto-only tool_choice, reasoning replay, pin ROUTING.**

- Meta Muse Spark rejects named/`required`/`none` `tool_choice` (HTTP 400). Agentic
  workers detect Muse (and peer auto-only models) and never send `force_tool`;
  submit paths stay nudge-only. Generic recovery: a 400 that mentions
  `tool_choice` strips `force_tool` and retries the turn once.
- OpenAI-wire turns preserve `reasoning` / `reasoning_details` (including
  encrypted Muse blocks) across tool loops; streaming accumulates
  `delta.reasoning_details`.
- Explicit pins (`pinned_model` / `router_model_id` with `auto_route=false`) emit
  a durable ROUTING artifact (`policy=explicit_pin`) so Marionette/PM can prove
  the resolved model without auto-route.

## v1.20.8

**Agentic model pins carry registry defaults; max-turns analyze forces submit_findings.**

- `stamp_resolved_model_pin` merges `payload_defaults` under caller keys so a bare
  `--model meta/muse-spark-1.1` stamps `provider=openrouter` from the catalog
  (no more silent openai fallback → HTTP 400).
- New `apply_agentic_model_pin` / shared `apply_model_pin`; agentic CLI and
  agentic analysis swarms use it when `--model` is set.
- Analyze agent loop grants one last-chance forced `submit_findings` turn after
  `max_turns` with no submit (`submit:forced_max_turns`); retries without
  `tool_choice` when the provider rejects force_tool.
- Empty/silent analyze runs no longer mark verification `passed` when there are
  zero typed artifacts (fixes false-green degraded Muse/OpenRouter smokes).

## v1.20.7

**Harden MCP early job_id wait - stop Windows detach flakes.**

- Raise the early `job_id:` poll timeout from 5s to 30s (shared constant);
  Windows CI after a long suite was timing out while the child was still healthy.
- Spawn detached launchers with `python -u` + `PYTHONUNBUFFERED=1` so the
  early line flushes promptly into the MCP stdout log.
- Richer timeout error includes stdout tail for diagnosis.

No yank of v1.20.6 on PyPI - same product SHA that passed main CI; this is a
forward reliability fix for the detach handshake only.

## v1.20.6

**Cursor swarm stays on Cursor — pin `allowed_adapters` for every launch adapter.**

- `build_analysis_swarm_specs` always sets `payload.allowed_adapters = [adapter]`,
  including `cursor` (previously skipped for cursor/local).
- Stops `start_cursor_swarm` from hopping onto agentic/minimax when vision tags
  or cursor-cli keys fail, which produced empty unstructured findings on an
  adapter the user never asked for.

## v1.20.5

**One-command CLI swarm fallback — stop the config archaeology.**

- New `python -m puppetmaster swarm "<goal>"` is the CLI twin of
  `puppetmaster_start_cursor_swarm`: same analysis worker contract, detaches by
  default, prints `job_id` immediately. Agents that hit MCP `Not connected` run
  this one line — no hand-written JSON configs, no `run --help` dig.
- Shared builder in `puppetmaster/swarm_launch.py`; MCP
  `write_generated_swarm_config` delegates to it so CLI and MCP cannot drift.
- AGENTS.md / workflow rule / CLI_REFERENCE document the one-command fallback
  explicitly (anti token-spend).

## v1.20.4

**Docs freshness for the 1.20.x line.**

- README Status was still advertising v1.19.3; align Status, docs index, and
  Windows console ownership notes with the shipping 1.20.x contract.
- Point operators at CHANGELOG for verified Bedrock routing and constrained
  model allowlists instead of stale Bedrock-stream highlights.

## v1.20.3

**Verified Bedrock routing that stays healthy across worker processes.**

- Bedrock enters automatic routing only after a successful runtime invoke;
  stale default AWS profiles no longer make the provider look ready.
- Credential-scoped invoke health persists in a private WAL SQLite store, so
  terminal authentication failures immediately remove Bedrock from every
  worker process while credential rotation recovers safely.
- Runtime probes, model discovery, billing diagnostics, and JSON output now
  distinguish credential presence from verified availability without probing
  on the routing hot path.
- Bedrock authentication failures reroute across providers; ConverseStream
  exception frames carry canonical status classes, and generic proxy 403 pages
  cannot poison provider health.

## v1.20.2

**Constrained, recoverable model routing.**

- Explicit model allowlists now flow through CLI, MCP, swarm, prewalk, and
  in-place edit paths, with empty allowlists failing closed.
- Auto-routed Cursor workers may recover once from a generic terminal
  `status:error` by selecting another permitted same-adapter model.
- Catalog refreshes preserve disabled model overlays across equivalent model
  slugs so operator choices cannot silently re-enable.

## v1.20.1

**Reliability hardening for durable agent execution and recovery.**

- Provider failure taxonomy with retry/backoff and circuit control so
  flaky or overloaded backends fail closed instead of thrashing.
- Bounded, retrievable tool and artifact output with sidecar offload and
  safe compaction promotion that preserves system prefix and recent turns.
- Optimistic edits and mutation fixtures (tagged hashline / edit refusal
  paths) for concurrent-safe worker writes.
- SQLite operational checks: WAL, busy_timeout, foreign_keys, and
  synchronous=NORMAL surfaced via doctor/schema status.
- Stronger Windows process-tree cleanup for worker grandchildren.
- Hermetic test isolation across platforms so local registries and homes
  cannot leak into the suite.

## v1.20.0

**Durable execution graph with typed provenance edges.**

- `Task.depends_on` remains the scheduling contract; stores persist typed
  provenance edges (`depends_on` / `produces` / `consumes`) alongside tasks and
  artifacts.
- SQLite migrates schema v1→v2 with eager `graph_edges` backfill; the file store
  lazy-materializes edges on first graph access.
- Prewalk is plan→implement→verify with edge-based artifact handoff, hard-failure
  cascade onto blocked descendants, and targeted subgraph reruns.
- Read-only introspection via `puppetmaster graph` and `puppetmaster_job_graph`.
- Graph reset refuses when any selected task still holds an active lease.
- Explicit model pins reach non-Cursor adapters; Windows subprocess readers
  decode agent output as UTF-8 with replace (not the ANSI code page).

## v1.19.16

**Close the force-submit overshoot gap.**

- A single turn that leaps past the entire token budget in one go (heavy
  chain-of-thought before the reserve zone was ever sampled) previously died
  at `stop:token_budget` with no findings. The force-submit check now runs
  before the hard budget break at every governor site, so budget exhaustion
  without a prior forced attempt always earns exactly one final forced
  `submit_findings` / `submit_report` turn. Bounded: after that one attempt
  the loop still terminates on `token_budget` if the model refuses.

## v1.19.15

**Force-submit budget reserve: workers always come home with findings.**

- When a worker's token usage crosses the reserve threshold (default 80% of
  the budget, `PUPPETMASTER_SUBMIT_RESERVE` overridable), the loop forces the
  next turn to call `submit_findings` / `submit_report` with partial findings
  instead of dying at `stop:token_budget` with nothing. Surfaces as
  `stop:submitted` + `submit:forced_budget` evidence, result passed.
- Default reasoning-effort cap for swarm workers on OpenRouter/openai-style
  providers so chain-of-thought cannot consume the whole budget
  (payload-overridable).
- First-turn tool nudge in the analysis brief: reasoning models must open
  with a tool call, not prose.

## v1.19.14

**Fail fast on non-tool-calling models; route agentic work to tool-capable models.**

- Agentic tool loop stops with `stop_reason=no_tool_calls` after 3 consecutive
  prose-only turns instead of grinding the token budget on chain-of-thought;
  the verification artifact carries `failure=no_tool_calls` with a diagnosis
  naming the provider/model.
- `no_tool_calls` is a hard fail (never "degraded"/"completed without
  structured findings") and is classified recoverable so auto-fallback
  rerouting retries on the next eligible model.
- Router prefers models tagged tool-capable for agentic swarm/implement roles;
  registries with no tagged models keep the previous behavior (fail-open).
- Curated catalog entries known to tool-call now carry the capability tag.

## v1.19.13

**Non-interactive git in worker subprocess environments (Windows console-flood fix).**

- `run_streamed_subprocess` now forces `GIT_PAGER=cat`, `PAGER=cat` (setdefault),
  and `GIT_TERMINAL_PROMPT=0` into every worker environment. Any git spawned
  down the chain by an agent CLI (cursor-agent, claude, codex) exits immediately
  instead of launching an interactive pager or credential prompt.
- Fixes the Windows terminal-window flood: console-less worker grandchildren
  (git + less) each allocated a visible terminal stuck at "Press RETURN to
  continue" while swarms ran.

## v1.19.12

**Cross-adapter catalog freshness and safe model-registry updates.**

- Add probe-only catalog snapshots with stable hashes and pending diffs; probing
  never mutates `models.json`.
- Extend freshness/drift awareness across live, API, curated, and Bedrock-backed
  sources, including the Anthropic-to-Claude adapter mapping.
- Keep nominal reference prices for subscription models so routing can respect
  shared-pool consumption while marginal plan billing remains $0.
- Add cached, TTL-bounded preflight membership checks for non-Cursor adapters;
  stale snapshots fail open with explicit evidence.
- Declare adapter state-isolation capabilities and keep Cursor's SQLite fix
  scoped to the Cursor SDK until another harness proves the same requirement.
- Preserve stale entries on normal refresh; removing them requires explicit
  `models discover --write --prune`.

## v1.19.10

**Price-aware routing for Cursor's current model tiers.**

- Remove retired GPT-5.5 Cursor defaults and keep GPT-5.6 Luna/Terra/Sol as
  the supported GPT family.
- Record public nominal usage rates for Composer 2.5, Grok 4.5, Fable 5, and
  GPT-5.6 tiers while preserving $0 marginal billing for Cursor plans.
- Route plan-covered models by nominal pool consumption, so balanced/cheap
  policies do not treat every subscription model as equally costly.

## v1.19.8

**Hashline content-hash edits + mtime read cache for agentic workers (OMP-inspired).**

- New `apply_hashline` tool: surgical line edits anchored to a 4-hex file tag; stale tags reject before write.
- Tagged `read_file` output (`[path#TAG]` + `N:line`) feeds anchors; `edit_file` / `write_file` remain as fallback.
- Per-run mtime/size `fs_cache` for repeated reads; invalidated on mutators.
- Kill switches: `PUPPETMASTER_HASHLINE=0`, `PUPPETMASTER_FS_CACHE=0`. Block ops (`*.BLK`) deferred.

## v1.19.9

**Cursor multiworker reliability and model-registry freshness.**

- Isolate Cursor SDK SQLite state per worker so parallel Cursor swarms do not
  contend on a shared workspace database.
- Refresh Cursor defaults with the live plan tiers: Composer 2.5, GPT-5.6
  Luna/Terra/Sol, Grok 4.5, and Claude Fable 5.
- Record catalog membership snapshots and warn when a registry is older than
  seven days or no longer matches its discovered catalog.

## v1.19.7

**Hermes-style segmented tool-batch concurrency for agentic workers.**

- Parallel-safe reads (`read_file` / `search_code` / graph / `web_fetch` / `list_dir`) in a mixed batch run concurrently; barrier tools stay sequential.
- Preserves model emission order for tool results (submit/plan remain barriers).
- Kill switch: `PUPPETMASTER_TOOL_BATCH_PARALLEL=0`.
# Changelog

## v1.33.0 — 2026-10-07

## v1.19.6

**Same-adapter model fallback (OMP fallbackChains analogue).**

- On `model_unavailable` / `no_model` / `unknown_provider` / `rate_limit`, auto-fallback can re-route to another registry model on the **same** adapter when no other platform is funded.
- Cross-adapter billing/auth recovery still preferred when a healthy alternate platform exists.
- Tracks `tried_models` / `fallback_from_model` on the ROUTING artifact. Coverage in `AutoFallbackTests`.

## v1.19.5

**Per-role swarm routing_policy defaults.**

- Built-in analysis roles stamp routing_policy under auto_route: explore/test cheap; architect/plan balanced; redteam/review quality.
- No model pins; ANALYSIS_NO_EDIT_PAYLOAD preserved.
- Coverage in tests/test_role_routing_defaults.py.

## v1.19.4

**Plan-then-cheap prewalk (OMP-style).**

- `python -m puppetmaster prewalk "<goal>"` / `puppetmaster_start_prewalk`: quality-routed read-only plan worker then cheap edit-capable implement (`depends_on_roles`).
- Runtime injection of plan/decision artifacts into implement prompts via `with_prewalk_plan`.
- Unit coverage in `tests/test_prewalk.py`.
## v1.19.3

**Bedrock ConverseStream for live agentic chat deltas.**

- Real `ConverseStream` eventstream parsing (text / reasoning / toolUse deltas) via stdlib  no boto3.
- `bedrock_chat_stream` preferred over fake chunked non-SSE; `provider_chat` streaming routes Bedrock through it.
- Hermetic tests cover event framing, delta fold, and usage normalization on the stream path.

## v1.19.2

**Keep default swarms read-only through adapter routing.**

- `DEFAULT_WORKERS` now carry the same explicit no-edit payload fields as generated MCP swarms (`read_only`, `sandbox=read-only`, no sandbox bypass), so a bare `puppetmaster_start_swarm` / `puppetmaster run` stays analysis-mode when auto-route lands on Claude Code or Codex.
- Shared `ANALYSIS_NO_EDIT_PAYLOAD` constant so `DEFAULT_WORKERS` and `write_generated_swarm_config` cannot drift.
- Regression: default `implement` planning role routed to Claude Code uses `permission_mode=plan` and skips the write-capable worktree guard.

## v1.19.1

**Bedrock Converse multi-model daily driver: account discovery, prompt cache, cost/token parity.**

- Chat path uses Bedrock **Converse** (not Anthropic-only InvokeModel) so Claude, Nova, Llama, Mistral, DeepSeek, Z.AI GLM, Moonshot, Qwen, MiniMax, etc. share one native schema under `provider=bedrock`.
- `list_chat_model_ids()` discovers the caller's allow-listed catalog via `ListFoundationModels` + `ListInferenceProfiles` (IAM auth  account-specific, not a hardcoded Claude list).
- Agentic registry seeding / `models discover --source agentic` merges live Bedrock ids (diversified across providers) when AWS credentials are present.
- Converse **prompt cache**: stamps `cachePoint` on system, `toolConfig`, and the last two messages (same kill switch as other providers: `PUPPETMASTER_PROMPT_CACHE=0`). Live-verified cache write/read on Claude Haiku + Nova.
- Usage normalization folds Bedrock's uncached-only `inputTokens` + cache read/write into `prompt_tokens` so `tokens_cached` stays a subset of `tokens_in`  swarm cost, `price_job` cache-read discount (0.1x), and Marionette `cache_savings_usd` meter Bedrock like Anthropic/OpenRouter.
- `provider_key_pool("bedrock")` only returns bearer tokens  access-key / `~/.aws` IAM never enters the rotation pool (would be misread as Bearer).
- Model-id gate accepts any Bedrock provider-shaped id (`deepseek.v3.2`, `zai.glm-5`, `amazon.nova-`), not only `anthropic.*`.
- SigV4 canonical URI double-encodes path segments so inference-profile ids with `:` sign correctly (`%3A` -> `%253A`).
- Content-Type for Bedrock Runtime JSON is `application/json`.

## v1.19.0

**AWS Bedrock as a first-class agentic provider (BYOK).**

- New `provider=bedrock` in `PROVIDER_REGISTRY` (label AWS Bedrock, Anthropic wire shapes) with region-derived `https://bedrock-runtime.{region}.amazonaws.com`.
- Stdlib-only `puppetmaster/bedrock.py`: bearer (`AWS_BEARER_TOKEN_BEDROCK`) or SigV4 `InvokeModel`  no boto3. Short model ids rejected with an actionable inference-profile message; missing AWS creds fail cleanly (`aws configure` / bearer / access keys).
- `provider_chat` / streaming path routes `provider=bedrock` through the new client (not Anthropic.com x-api-key).
- Hermes effort-home: if `os.symlink` fails (common on Windows without Developer Mode), copy `auth.json` / `.env` instead of dropping credentials.

## v1.18.1

**Windows CodeGraph WinError 2: spawn `.cmd` shims and new npm-shim layout.**

- Route `codegraph.CMD` / `npx.CMD` through `COMSPEC /c` so `CreateProcess` no longer fails with WinError 2 on Windows (Marionette indexer + MCP).
- Recognize current `@colbymchenry/codegraph` entrypoints (`npm-shim.js` and platform optionalDependency CLIs), not only legacy `dist/bin/codegraph.js`.
- Prefer `node` + JS entry over the bare PATH shim when the install is discoverable.

## v1.18.0

**AGNT-style all-1h Anthropic prompt cache (agentic BYOK).**

- Claude breakpoints (system, last tool, and moving history) all default to `ttl:1h`  hybrid 1h-stable/5m-history double-wrote history each turn.
- Qwen stays ephemeral-only (no ttl). Automatic providers (OpenAI/Gemini/DeepSeek/Grok/Moonshot) remain unmarked.
- Override with `PUPPETMASTER_ANTHROPIC_CACHE_TTL=5m|off`. Paired with Marionette v0.9.29.

## v1.17.0

**OpenAI-wire explicit prompt cache for Claude + Qwen (OpenRouter).**

- Agentic `_openai_chat` / `_openai_chat_stream` stamp `cache_control` for Claude (1h stable / 5m history) and Qwen (ephemeral) when the model requires explicit breakpoints.
- OpenRouter sticky `session_id` on those paths. Automatic-cache providers (OpenAI/Gemini/DeepSeek/Grok/Moonshot) left unmarked.
- Kill switch `PUPPETMASTER_PROMPT_CACHE=0`; Claude TTL override `PUPPETMASTER_ANTHROPIC_CACHE_TTL=5m|off`.


## v1.16.0

**Anthropic prompt-cache: 1h stable breakpoints, 5m moving history.**

- Stable markers (system + last tool) default to `{"type":"ephemeral","ttl":"1h"}` so long agent loops keep cheap cache reads.
- Moving history markers omit `ttl` (Anthropic's implicit 5m write) so each turn does not pay 2x on content that shifts immediately.
- Override dense loops with `PUPPETMASTER_ANTHROPIC_CACHE_TTL=5m|off`.

## v1.15.0

**Objective job receipts: was this run useful, or mostly transport tax?**

- **`puppetmaster receipt <job_id>`:** compact run-efficiency telemetry â degraded tasks, typed artifacts (finding/risk/decision/patch), empty/unstructured + stdout-salvage signals, token totals, tokens per typed artifact. Complements `cost` (dollars) without prose synthesis. `--json` for machines.
- **`puppetmaster_job_receipt` MCP tool:** same payload as CLI `--json`, next to `puppetmaster_job_cost`.
- **PATCH counts as typed:** implement-only jobs are not scored as zero-yield when they shipped a reviewable diff.

## v1.14.2

**GPT-5.6 Sol/Terra/Luna registry + safer nested artifact unwrap.**

- **GPT-5.6 family:** starter registry and curated codex/agentic/hermes catalogs gain `gpt-5.6-sol` (alias `gpt-5.6`), `gpt-5.6-terra`, and `gpt-5.6-luna` with public pricing ($5/$30, $2.50/$15, $1/$6). OpenAI CLI/MCP `--reasoning-effort` accepts `max`.
- **Nested wrapper unwrap guard:** `cursor_artifact_from_item` only unwraps `{"finding":{...}}`-style wrappers when top-level `type` is absent, so a typed artifact that also carries a nested finding/risk/decision dict is not clobbered (follow-up to #16).

## v1.14.1

**Price the run that actually worked after router fallback.**

- **Final routing wins:** `price_job` prefers `router-escalation` / `router-fallback` over the initial `router` pick so a failed plan-billed Cursor attempt (`sdk_not_installed`) does not zero a successful agentic fallback.
- **Best usage record:** token aggregation and pricing pick the successful / measured / higher-volume usage stamp per task instead of first-wins, so failed first attempts stop poisoning job totals.

## v1.14.0

**Worker thrift: savings-gated tool offload, history compaction, shared job brief.**

- **Tool-output offload:** large agentic tool results spill to durable blobs with head/tail previews and measured ledger credit (`puppetmaster/tool_offload.py`); kill switch `PUPPETMASTER_TOOL_OFFLOAD=0`. Surfaces in `puppetmaster savings` as `tool_offload`.
- **History compaction:** older tool results stub after N turns or over context budget while the static system prefix stays byte-stable for prompt cache (`adapters/_context_budget.py`); kill switch `PUPPETMASTER_HISTORY_COMPACT=0`.
- **Per-job CodeGraph/repo brief:** one census + goal CodeGraph block computed at job start, persisted under the job dir, injected identically into sibling workers via `insert_before_task`; kill switch `PUPPETMASTER_JOB_BRIEF=0`.

## v1.13.0

**Shared platform.json with Marionette + swarm prompt-cache lifts.**

- **Platform lock read-modify-write:** `_write_disabled` preserves foreign keys in `~/.puppetmaster/platform.json` (notably Marionette's `harness_initialized` marker) instead of replacing the whole document. Previously `platform enable` stripped unknown keys and the next Marionette boot re-applied agentic-only defaults, silently undoing the operator's enable. Defense-in-depth pair with Marionette v0.9.17's gentler `_init_platform_lock`.
- **Anthropic prompt-cache breakpoints:** `provider_chat` marks system + tools + two rolling history blocks with `cache_control` (kill switch `PUPPETMASTER_PROMPT_CACHE=0`); usage parses `cache_write_tokens`.
- **Static-first worker prompt assembly:** implement/structured prompts put invariant boilerplate first and the task instruction last so parallel swarm workers share a cacheable prefix; CodeGraph/memory/skills inject before the task section.

## v1.12.1

**Grok 4.5 Cursor workhorse + truthful `sdk_not_installed` failures.**

- **`cursor/grok-4-5` in the starter registry:** SpaceXAI Grok 4.5 (Cursor catalog id `grok-4.5`, released 2026-07-08) lands as the plan-billed Cursor workhorse at `capability_score=97` â above Opus 4.6 / GPT-5.5, under Opus 4.7/4.8 and Fable 5. CursorBench 3.2 High is 66.7% (above Opus 4.8 Max 62.3%, below Fable 5 Max 70.5%) at ~1/10th Fable Max cost per task; balanced routing prefers Grok for most hard Cursor work and reserves Opus/Fable for tip-of-stack. Existing registries: `puppetmaster models discover --source cursor --write` (or re-init) plus set `capability_score=97` / tags if discover seeded the default 60.
- **`sdk_not_installed` is recoverable:** a Cursor worker that fast-fails because `@cursor/sdk` is missing now records a FAILED task (same class as `no_model` / `unknown_provider`) instead of a green COMPLETE dead run.

## v1.12.0

**Platform lock enforced everywhere + truthful dead-swarm status.**

- **Platform lock kernel gate:** `Orchestrator._create_tasks` now refuses to create tasks on a lock-disabled adapter â it emits a `platform.locked` event and raises `PlatformLockedError` naming the blocked adapters, the enabled set, and the fix. Previously only routing consulted the lock, so a verb with a hardcoded adapter (e.g. `start_cursor_swarm`) ran its workers on a disabled platform whenever the router fell through with no eligible model.
- **MCP verb preflight:** the platform-specific verbs (cursor/claude/codex/agentic/openai run + start variants, `start_cursor_swarm`, `start_swarm` with an explicit adapter) fail fast with remediation before spawning a launcher when their platform is lock-disabled. Internal adapters (`local`, `shell`) remain exempt.
- **Dead swarms read FAILED, not green:** `no_model` and `unknown_provider` fast-fails are now recoverable failure classes, so a worker dispatched without a routed model records a truthful FAILED task (and auto-fallback can re-route it). A job whose every task failed finishes FAILED with a `job.all_tasks_failed` event instead of stitching into a healthy-looking COMPLETE at $0.

## v1.11.1

**Cancelled job status + poison-proof store reads.**

- **`JobStatus.CANCELLED`:** deliberate operator stops (cooperative cancellation, host UI cancel buttons) are now a first-class terminal status instead of an unknown string. Terminal-status sets (`await`, gc/lifecycle, `completed_at` stamping) include it.
- **Tolerant deserialization:** `job_from_dict` coerces an unknown persisted status to `stalled` instead of raising. Previously one row written by a newer or foreign host poisoned `list_jobs()` for the whole store with `ValueError` â every reader (including Marionette's swarm tracker) saw an empty feed until the row was hand-repaired.

## v1.11.0

**Claude Code effort levels (issue #15).**

- **`claude-code` effort support:** Claude Code >= 2.1.204 exposes `--effort low|medium|high|xhigh|max`; the registry now maps `effort=<level>` on claude-code entries to `payload_defaults.extra_args = ["--effort", <level>]` (wizard effort variants included), and `puppetmaster claude` gains a manual `--effort` flag. Verified end-to-end against the live CLI + API. `max` gets a conservative 4x output-token cost multiplier.
- **Escalating effort = variants + existing policies:** documented in MODEL_ROUTING.md. Register effort variants of the same model and the `escalating` policy / confidence escalation / review-gate escalation walk up the ladder â no separate blind low-to-max retry policy (no reliable "failure was effort-related" signal to key on; a five-rung retry ladder multiplies worst-case cost).

## v1.10.3

**Instant cooperative job cancellation.**

- **`puppetmaster.cancellation`:** in-process kill switch keyed by job id. A host embedding the orchestrator (e.g. Marionette's backend running inline agentic workers) calls `request_cancel(job_id)`; every agentic worker on that job stops mid-stream (the delta sink aborts the in-flight provider stream within one chunk) and per-turn (checked before each provider call). Cancelled runs finish with `stop_reason: "cancelled"` in their verification artifact instead of burning turns to `max_turns`.

## v1.10.2

**Honest cost accounting: provider-reported spend, cache-aware pricing.**

- **Ground-truth cost capture:** OpenAI-compatible calls to OpenRouter now request usage accounting (`usage.include`), and the provider layer records the provider-reported `cost_usd` plus `cached_tokens` on every turn (OpenAI-compatible and Anthropic, streaming included). The agentic loop accumulates both and stamps `tokens_cached` / `real_cost_usd` onto artifact payloads.
- **`price_job` prefers reality over reconstruction:** a task carrying `real_cost_usd` is priced at exactly what the provider charged (cache discounts included) â even when no registry spec matches. Without a reported cost, cached prompt tokens are billed at a 0.1 cache-read multiplier instead of the full input rate. Previously every prompt token was priced as fresh input, overcounting input-heavy agentic work ~3-4x at typical cache hit rates.

**Routing capability ceiling + Windows test portability.**

- **`max_capability` routing ceiling:** new `payload.max_capability` (and `TaskSignals.explicit_max_capability`) clips the TOP of the classifier output without touching the bottom. Callers that used `min_capability` as a cost guardrail were forcing every task's capability need to one exact value, so the balanced policy pinned every worker to the single cheapest model that cleared it; with the ceiling, cheap roles still classify low and route to cheap models while hard roles stop at the cap. Exposed on the `puppetmaster_route_task` MCP tool as `max_capability`. When both are set, `min_capability` is clipped by the ceiling.
- **Windows-clean test suite:** the suite now strips a developer's `PUPPETMASTER_CODEGRAPH_NODE`/`_JS` repair pins (they short-circuited invocation resolution and disabled auto-heal in a dozen tests), uses portable Python one-liners instead of `cat`/`true`/`false`, and skips the shim-symlink test when the host cannot create symlinks.

## v1.10.0

**RQGM Wave 11: retrieval diversity, injection cost accounting, degraded-run honesty.**

- **MMR diversity rerank:** after Wave 10 scoring, `retrieve_memory` reranks the top `3 * limit` candidates with maximal marginal relevance (Jaccard word-set similarity) so injected memory stays relevant without near-duplicates. Toggle with `PUPPETMASTER_MEMORY_MMR`; tune with `PUPPETMASTER_MEMORY_MMR_LAMBDA`.
- **Memory injection cost log:** every dispatch that injects promoted memory writes one numbers-only ledger entry (job id, record count, estimated tokens, estimated USD). Totals surface in `python -m puppetmaster savings` as labeled spend overhead. Disable with `PUPPETMASTER_MEMORY_COST_LOG=0`.
- **Degraded agentic honesty:** `assess_run_quality` recognizes `empty_or_unstructured_agentic_result` and max-turns-with-no-findings patterns so empty agentic swarms classify as degraded instead of looking successful. Agentic degraded artifacts advise rerun with a higher-capability model or higher `max_turns`.
- **No more console flashes on Windows:** every Puppetmaster entry point (CLI, MCP server, worker runtime, codegraph index runner) installs a process-wide `CREATE_NO_WINDOW` default for child processes, so background work (workers, git, pytest, codegraph) never pops visible console windows under console-less hosts like Cursor. Escape hatch: `PUPPETMASTER_SHOW_CONSOLES=1`.

## v1.9.0

**RQGM Wave 10: memory retrieval ranking.**

- **Weighted retrieval scoring:** `retrieve_memory` ranks by query-term overlap fraction (long statements gain nothing mechanically) times a scope weight (findings/decisions 1.0, general 0.7, verification 0.4) times a recency factor (full weight within 7 days, decaying to a 0.5 floor at 56 days). Ties break by confidence then newest first, in both the file and SQLite stores.
- **Relevance floor on injection:** the orchestrator passes `min_overlap=0.2` so weak matches are not injected just because the limit allows five (`PUPPETMASTER_MEMORY_MIN_OVERLAP` override; negative disables the floor). Empty-query retrieval is exempt.

## v1.8.0

**RQGM Wave 9: promoted-memory hygiene.**

- **Promotion quality gate:** the stitcher skips VERIFICATION artifacts that echo worker prompts (`Role:`, boilerplate markers, or >600 chars) and skips failed/blocked/degraded verification results.
- **Store dedupe, cap, and expiry:** `promote_memory` dedupes by scope+statement, caps at 200 records (evict oldest), `retrieve_memory` accepts `max_age_days`, and `prune_memory` deletes by scope and/or age. Orchestrator retrieval defaults to 14-day freshness (`PUPPETMASTER_MEMORY_MAX_AGE_DAYS` override).
- **Memory CLI:** `python -m puppetmaster memory` lists records grouped by scope; `--json` preserves the full dump; `--prune [--scope] [--older-than-days]` cleans promoted memory (unfiltered prune requires `--yes`).

## v1.7.0

**RQGM Wave 8: evaluator feedback loop from failed review verdicts.**

- **Draft criteria store** (`evaluators/drafts.json`): append-only journal with dedupe, 50-draft cap per slot, and best-effort recording helpers.
- **Review gate capture:** epoch-rubric rejections with parseable judge reasons write drafts for the slot that judged them; GATE artifacts record `draft_recorded`.
- **CLI:** `evaluators drafts [slot_id] [--json] [--clear SLOT_ID]` to inspect or clear accumulated drafts.
- **Promote handoff:** `evaluators promote --from-drafts` folds up to 10 verbatim judge reasons into `draft_note_<n>` criteria keys (explicit `--criteria-json` wins on collision), still gated by the anchor battery; clears drafts on success.

## v1.6.0

**RQGM Wave 7: evaluator-aware review gate and epoch lineage surfacing.**

- **Full-fidelity epoch snapshot.** Job-start epoch artifacts now freeze each evaluator's `instruction` and `criteria` (not just slot/version/role), so mid-job registry edits cannot change what a running job's gates read.
- **Review gate consumes frozen criteria.** `_gate_review` resolves rubric text as explicit gate-spec rubric, then frozen epoch criteria (review slot, then task role), then the default rubric. GATE artifacts record `rubric_source` plus evaluator slot/version when the epoch supplied the rubric.
- **Lineage surfacing.** Dashboard job snapshots expose `evaluator_epoch` (slot/version/role only); job view renders compact `slot@vN (role)` chips. New read-only CLI: `python -m puppetmaster evaluators epoch <job_id>`.

## v1.5.1

**Windows hardening + CodeGraph CLI compatibility.**

- **Windows self-interrupt fix.** `liveness._pid_alive` and `mcp_registry._pid_alive` used `os.kill(pid, 0)` as a liveness probe. On Windows, signal value 0 is `CTRL_C_EVENT`, which delivers a real Ctrl+C to the target's console group â a probe against a pid sharing the console interrupted the caller itself (test runs and long CLI sessions died with `KeyboardInterrupt` mid-flight). Both now use a non-destructive `OpenProcess`/`GetExitCodeProcess` probe on Windows, matching the existing probes in `codegraph.py` and `dashboard.py`.
- **CodeGraph subcommand rename compatibility.** Newer CodeGraph releases renamed `search` to `query` and replaced `context` with `explore`. `run_codegraph_cli` now translates legacy spellings (including `--max-nodes`/`--format` flag mapping) and falls back to the original arguments on older CLIs, so `python -m puppetmaster codegraph search|context ...`, worker context injection, and the MCP context tool all work against any installed CodeGraph version.
- **utf-8 subprocess decoding.** CodeGraph subprocess output is now decoded as utf-8 with replacement instead of the Windows cp1252 default, which crashed reader threads on emoji-bearing CLI output.

## v1.5.0

**RQGM v1 evaluator lifts: durable evaluator slots, epoch freezing at job start, deterministic anchor-set promotion, and evaluator metadata stamped on VERIFICATION artifacts.**

- **Evaluator slot registry** (`puppetmaster/evaluators.py`): versioned specs under `{state_dir}/evaluators/registry.json`; `active_evaluators`, `register_evaluator`, sample registry in `docs/sample-evaluator-registry.json`.
- **Epoch snapshot**: orchestrator persists a frozen evaluator set as a job-scoped `DECISION` artifact at creation; mid-job registry edits do not affect running jobs.
- **Anchor promotion**: `docs/sample-anchor-set.json` battery; `python -m puppetmaster evaluators list|promote` CLI; promotion requires passing the anchor battery (local adapter, no LLM judge).
- **Verification stamping**: `evaluator_slot` / `evaluator_version` on `VERIFICATION` payloads when task role matches the job epoch.

## v1.3.0

**A dead, revoked, or wrong provider key no longer hides behind a generic degrade â the `agentic` adapter now fails loud on auth rejection, naming the provider and the exact env var to fix.** Before this, a 401/403 (or a pre-flight `not_authenticated`) got laundered into a vague "failed verification" / "completed without structured findings" result, sending everyone hunting for a weak-model or bad-prompt cause instead of the real one: the key.

- **Loud auth-failure RISK.** When a `ProviderError` is an auth rejection â HTTP 401/403, or a pre-flight `not_authenticated` (key missing/blank, status `None`) â *after* key-pool rotation is exhausted, the adapter emits a dedicated high-confidence (`0.95`) `RISK` artifact stamped `failure="auth_failed:<status>"`. It names the provider and the precise env var to fix (`_PROVIDER_ENV_HINTS`), so the diagnosis is immediate instead of a scavenger hunt. Fires in both analyze and implement modes. Evidence tags: `adapter:agentic`, `provider:<name>`, `auth_failed:<status>`, `keys:exhausted`. Covered by two new tests; agentic suite green (58 passed).
- **CI hygiene.** Hardened the flaky `test_reaper_thread_reaps_on_interval_and_final_sweep` timing test: its reaper-sweep deadline was 1.0s, which a starved background thread on a contended macOS runner could miss (it flaked red on the v1.2.0 *tag* run while the identical commit passed on `main` and every other OS/Python leg). Widened to 5.0s â the poll loop still exits the instant the reaper sweeps, so the slack is free and only guards against runner contention.
- Full suites green under CI's isolated environment: **`unittest discover` 1101 (OK)**, dedicated **`test_agentic_standalone.py` 58 passed** and **`test_eval_harness.py` 6 passed**.

## v1.2.0

**The `agentic` adapter closes the last gaps between "reliable" and "daily-driver": it now self-verifies before it dares call a run done, streams tokens durably to disk for subprocess/CLI swarms (not just in-process hosts), records a visible plan, and ships with an objective seeded-bug eval harness so quality is measured, not asserted.** v1.1.0 fixed the "empty findings" failure mode and reached reliability parity; this release pushes toward *feature* parity with Codex/Claude Code toolchains so Marionette â and anyone running the bare adapter â gets a harness worth reaching for every day.

- **Verify-before-submit loop.** An implement worker no longer accepts its own `submit_report` on faith. When a verification command is available (explicit `payload.verify_command`, or auto-detected â `pytest`/`npm test`/etc.), the adapter runs it *before* accepting submission; on failure it feeds the output back and bounces the model to fix it, bounded by `DEFAULT_VERIFY_MAX_RETRIES` (2) with a 300s per-run cap and the destructive-command denylist. A run that submits over a still-failing verify is reported `degraded` (`verification_failed`), not `passed`; advisory mode (`verify` without a hard gate) tags `verify:advisory-failed` without degrading a real diff. Evidence tags: `verify:passed` / `verify:advisory-failed` / `verify:failed`.
- **Durable subprocess streaming.** Token deltas now persist to a per-task `agentic_deltas.ndjson` in the state dir via a new `DurableDeltaWriter`, composed alongside the existing in-process `_delta_bus`. Subprocess and CLI/MCP swarm workers finally get a live token feed â closing the "inline-only streaming" limit called out in v1.1.0's known-limits. New `puppetmaster deltas <job_id> [--task <id>] [--follow]` tails the stream (JSON or text); redaction is applied on write.
- **Seeded-bug eval harness.** New `puppetmaster/eval_harness.py` + `puppetmaster eval` CLI materializes curated seeded-bug git repos (off-by-one, wrong parity, missing return), runs any implement adapter against them through a real `Orchestrator`, and scores each case by verification pass/fail **and** diff quality (`git diff --numstat`, with build-noise like `.pyc`/`__pycache__` filtered out). Objective pass-rate and diff-scope numbers instead of vibes.
- **Plan/TODO tool + higher turn budget.** A non-terminal `update_plan` tool lets the model record and update a step-by-step checklist mid-run; the final plan is persisted as a `DECISION` artifact (`plan:<done>/<total>`), so the host can audit the intended approach. Turn budgets raised (analyze 16, implement 64) to give the plan-then-execute pattern headroom. Gated by `payload.plan_tool` (default on). `spawn_worker` sub-agent deferred â recursion-safety warrants its own design.
- **Bugfix (found by the plan-tool live smoke).** The plan `DECISION` artifact omitted the required `payload.why`, so the worker failed on save (`decision artifacts require payload.why`) and the task tripped the `require_diff` gate despite real edits. Now supplies `why`; a `decision.validate()` assertion was added to the plan test to lock the artifact contract the runtime enforces on save.
- Full suites green: **`test_puppetmaster.py` 1037 passed**, dedicated **`test_agentic_standalone.py` + `test_eval_harness.py` 63 passed**, and **unittest discovery 1100 (OK)** under CI's isolated environment. Live implement+plan smoke on `gemini-2.5-flash` returns `result=passed` with `stop:submitted`, `plan:2`, `verify:passed`, a persisted plan checklist, and a real diff.

## v1.1.0

**The `agentic` adapter graduates to Hermes-grade reliability: structured output moves off fragile final-message JSON onto the provider-native tool-calling channel, wrapped in a robustness envelope â fixing the intermittent "empty findings" / `empty_or_unstructured_agentic_result` degrade at its root.** Landed in canonical source, so every agentic-adapter consumer benefits (CLI, MCP, inline hosts like Marionette), not just one host.

- **Native structured output.** New terminal tools `submit_findings` (analyze) / `submit_report` (implement) whose JSON-schema parameters the provider constrains; `_agent_loop` intercepts the call, converts args to artifacts, and treats submission as the terminal signal. Free-text JSON is kept as a backward-compatible fallback â a run degrades only when **both** the tool call and the fallback yield nothing.
- **Robustness envelope.** Tool-argument repair, `finish_reason=length` continuation, empty-response nudge, jittered exponential backoff on transient `ProviderError`, and `tool_choice` plumbing so the final nudge turn can force `submit_findings` (OpenAI/Anthropic/Gemini wires).
- **Provider failover.** Credential rotation across numbered env keys on auth/429; guarded model/provider failover mid-run restarts the loop cleanly rather than degrading the worker.
- **Live context compression.** `_context_budget` elides old large tool results before long runs hit context 413s.
- **Token streaming (inline).** `provider_chat_streaming` (SSE) + `on_delta` threaded through `_agent_loop`; a process-local `_delta_bus` streams tokens live to in-process hosts (inline-only by design in this release â subprocess workers stayed blocking; durability landed in v1.2.0).
- **Routing.** Documented the agentic-analyze routing floor with `min_capability` / `routing_policy=quality` as the escape hatch; regression-tested.
- Validated: full suite green (**1082**) under pytest and isolated unittest; live analyze and implement smokes on `gemini-2.5-flash` both return `result=passed` with `submit:tool` evidence and a real PATCH (no degrade).

## v1.0.0

**The `agentic` adapter graduates from a keys-only floor into a legitimate provider-native worker harness â the engine Marionette rides on.** The standalone in-process tool loop (its own `provider_chat` loop against any provider key, no external CLI) was deliberately conservative: 12 turns, `os.walk` grep, opt-in terminal, and â critically â an implement run that changed nothing still reported `passed`, so a no-op could masquerade as success. This release lifts the worker-grade patterns from the Hermes agent core (as patterns, not vendored code) and closes that gap, so the loop is strong enough to power a standalone harness ("providers, not platforms") instead of only serving as a fallback.

This is also the semver **1.0.0** cutover: the `0.9.x` line (through `0.9.102`) used the patch field as a running build counter and predates the policy in [`docs/RELEASE_CHECKLIST.md`](RELEASE_CHECKLIST.md); every bump from here carries semver meaning.

- **No-op is now `degraded`, never `passed`.** An implement run that produces no attributable git diff is reported `degraded` with a `RISK` artifact (`failure=no_diff_produced`) â the exact "returned in ~1s with no diff" failure can no longer read as a successful implementation.
- **Single no-op nudge.** When the model stops having changed nothing, it is re-prompted once to actually implement (or to explicitly cite the code that already satisfies the task) before the run is closed out (`nudge:applied`). Gated by `payload.noop_nudge` (default on).
- **JSON-only retry on analyze** (lifted from the Hermes adapter): a clean run that returned prose the parser couldn't structure gets one stricter reprompt before being accepted as degraded (`retry:recovered` / `retry:exhausted`). Gated by `payload.analyze_retry` (default on).
- **Mode-aware budget governor.** Analyze stays tight (14 turns / 300s); implement gets a real envelope (50 turns / 900s) so non-trivial edits aren't forced into a no-op. New optional cumulative `payload.token_budget`. Every run stamps a `stop_reason` (`model_stopped` / `max_turns` / `token_budget`).
- **CodeGraph in the loop.** New `graph_search` (symbol index) and `graph_context` (task-scoped subgraph) tools, registered only when the repo is graphed â so the worker explores the symbol graph, not just a substring scan. `search_code` stays for plain-text matches.
- **Richer, safer edit vocabulary.** New `delete_file`; `edit_file` gains `replace_all` and near-miss diagnostics so a failed exact match self-corrects instead of dead-ending.
- **Headless guardrails lifted from Hermes.** `run_terminal` is on by default in implement mode for self-verification (opt out with `payload.allow_terminal=false`) but refuses an unambiguously destructive command via a conservative denylist (`rm -rf /`, fork bombs, `mkfs`, `dd of=/dev/â¦`, `git push --force`, `sudo`, pipe-to-shell). Filesystem tools gain binary-read/write protection alongside the existing symlink-escape confinement, and a latent `relative_to` bug on symlinked temp roots is fixed.
- **Skills + report parity.** The adapter now injects orchestrator-selected skills (`prompt_with_skills`) and parses implement-mode final reports via `implement_report_artifacts`, matching the CLI adapters.
- **Docs.** `docs/ADAPTERS.md` agentic section rewritten to reflect the modes, tools, guardrails, and per-task knobs (`max_turns`, `timeout_seconds`, `token_budget`, `allow_terminal`, `allow_web`, `analyze_retry`, `noop_nudge`).
- Full suites green: **`test_puppetmaster.py` 1037 passed**, **`test_agentic_standalone.py` 27 passed** (10 new: JSON-retry recovery, no-op degrade + nudge, writeâpass+PATCH, `delete_file` (+analyze gating), `edit_file` `replace_all`, destructive-command refusal, benign-command allow, binary-write refusal).

## v0.9.102

**Watch your swarms from your phone with near-zero setup â the dashboard now runs as a detached background service and hands you a scannable QR, and the mobile UI is a clean, phone-shaped board.** Getting the board onto a phone previously meant holding a foreground terminal open and eyeballing a URL; and the Marionette-style "Swarm Tracker" hero (v0.9.100) turned out to be redundant with the jobs index + job detail. This release makes the phone path the easy path and simplifies the UI to match.

- **Detached background service.** `puppetmaster dashboard --background` (`-b`) runs the server in its own session and returns you to the prompt â no terminal to babysit. `--status` reports whether it's up (URL + pid), `--stop` tears it down. A small `dashboard.run.json` runfile in the state dir tracks the process so status/stop don't have to hunt for the port owner.
- **Phone handoff from the agent.** The MCP `puppetmaster_dashboard` verb gains `mobile: true` (detect Tailscale/LAN, bind a phone-reachable address, return the URL **and a QR image path** to embed inline), `qr: true`, and `stop: true`. It already spawned detached; now it can serve the phone case end to end. Idempotent â an already-listening server on the host:port is reused, never double-spawned.
- **QR that just works.** New `[mobile]` extra (`pip install 'puppetmaster-ai[mobile]'`) pulls in `qrcode` + Pillow so the pilot can render a scannable PNG. Without it the board still works â you get an ASCII QR, then the bare URL.
- **Swarm Tracker removed.** The v0.9.100 hero card, its `/api/tracker` endpoint, server-side builders, client JS/CSS, and tests are gone; the **jobs index is the default landing on every viewport**, and the job view keeps the "Swarm Overview" hero. Less surface, one source of truth.
- **Mobile-clean layout.** A `max-width: 640px` pass stops horizontal overflow (grid `minmax(0, 1fr)`, `min-width: 0`, `overflow-wrap`) and stacks each job row into a grid-areas card so a long job hash can't stretch the row.
- **Docs.** New [`docs/MOBILE.md`](MOBILE.md) â a full walkthrough of the Tailscale setup (Mac + phone), the agent and CLI start paths, the `[mobile]` install, and a troubleshooting table (including why an old QR URL can return `ERR_CONNECTION_REFUSED` after the server is stopped). Linked from the README, the docs index, and `DASHBOARD.md`.
- New focused tests: background runfile roundtrip + idempotent stop, ASCII QR, and MCP mobile mode (external bind + QR, no-address error, stop delegation, schema surface).

## v0.9.101

**New `puppetmaster keys` command â a guided setup for agentic provider API keys, so the keys-only path is genuinely keys-*easy*.** The `agentic` adapter calls provider HTTP APIs directly with the user's own key, resolving credentials purely from the process environment (`puppetmaster/providers.py`). When Puppetmaster is driven through Cursor's MCP client, that "process" is the MCP server Cursor launches â so a key only reaches the worker if it lives in the `env` block of the `puppetmaster` entry in a Cursor `mcp.json`. Until now that meant hand-editing JSON; there was no key-setup wizard (the existing `models` wizard only edits the model registry, never credentials).

- **Interactive wizard.** `puppetmaster keys` walks every keyed provider (OpenAI, Anthropic, Gemini, OpenRouter, xAI, DeepSeek, Groq, Mistral, Together, Nous), reads each value with a hidden prompt, and marks which providers are already visible to the shell.
- **`keys status`.** A per-provider table of PROCESS (visible to this shell now) vs STORED (saved in the target MCP config). Values are never printed.
- **`keys set <provider>`.** Non-interactive single write, reading the value from a hidden prompt or `--stdin` (handy for `printenv KEY | puppetmaster keys set openai --stdin`).
- **Writes where the worker actually reads.** Keys land in the `puppetmaster` MCP entry's `env` block in `~/.cursor/mcp.json` by default (`--workspace` â `<cwd>/.cursor/mcp.json`, `--target PATH` overrides). A missing config or entry is created (matching what `install-cursor-mcp` writes); existing env keys and neighbouring MCP servers are preserved verbatim.
- **Secret hygiene by construction.** Each value is registered with `register_secret_value` the moment it's handled (so any later log/artifact output is scrubbed), is never echoed back, and the config file is tightened to `0600` because it now holds a credential. Provider keys are never written into Puppetmaster-owned state (`~/.puppetmaster/`), only into the host MCP config the user already owns.
- **Docs.** `docs/ADAPTERS.md` gains a "Setting keys" section under the agentic adapter.
- 7 new focused tests (`KeysWizardTests`): create/write, entry+env preservation, empty-value rejection, wizard selection, out-of-range rejection, closed-stdin exit, and "status never prints values."

## v0.9.100

**The dashboard gains a Marionette-style "Swarm Tracker" hero â every job now gets the same at-a-glance tracking, routing transparency, and progress the Marionette app shows, on top of the existing detail.** The local web board (`python -m puppetmaster dashboard` / `puppetmaster_dashboard`) already rendered per-task cards, cost, and typed artifacts; this adds a summary hero at the top of every job view and surfaces the router's audit trail.

- **Swarm Tracker hero card** (rendered first, nothing existing removed): job title + status, the primary routed model, worker count, and adapter; the job's total **cost and total tokens**; the completion progress bar; and an aggregate **verification score**.
- **Routing rollup.** One card per routed worker showing the model, its estimated cost, a plain-language "why this model won" line derived from the routing policy (`balanced` â "Right-sized: cheapest model that clears the task's need", etc., with a plan-billed note when applicable), and a collapsible **`N alternatives considered`** control that expands to the rejected models (rejection reason on hover) â straight from each `ROUTING` artifact's audited `rejected` list.
- **Sticky job-total footer** â cost, tokens, and primary model, always in view; hidden on the jobs index.
- **Data layer.** `build_job_snapshot` gained `tokens_total` (via `aggregate_token_usage`), `primary_model`, `worker_count`, `adapters` + `primary_adapter` (deterministic tie-break by adapter name, independent of task-store ordering), `verification_score`, and `routing_rollup` â all additive, all from existing helpers; existing keys unchanged so the detailed cards below are untouched.
- **Docs.** New [`docs/DASHBOARD.md`](DASHBOARD.md), linked from the README and the docs index.
- Zero new dependencies; the page stays offline and loopback-only, all artifact-derived text is HTML-escaped, and the no-op DOM-diff guard is preserved. Full suite green: **1009 passed**.

## v0.9.99

Docs-only release so the PyPI project page reflects the keys-only story shipped in v0.9.98.

- **README** now leads with the no-external-CLI path: the built-in `agentic` adapter runs the whole tool-use loop against any provider API key (OpenAI/Anthropic/Gemini/OpenRouter) â ideal for CI, containers, and headless servers â instead of framing Puppetmaster solely as a wrapper around agent CLIs.
- **"Why it's credible"** adds an accurately-caveated external-validation paragraph: on the independent third-party NL2Repo-Bench, durable-state orchestration reaches a 91.1% mean test-pass rate (~2.28Ã the ~40% published SOTA), with the honest framing carried over (field/single-vs-swarm comparison, agent-only swap, packaging-bound tasks kept in the denominator).
- **docs index** gains a "Research & external results" section linking the paper site, the Zenodo concept DOI (latest version), and the SWE-bench Lite cost/quality study.

No code, API, or behavior changes.

## v0.9.98

**The `agentic` adapter gets the full first-class-platform treatment.** v0.9.96 shipped the standalone provider-agnostic `agentic` worker (its own tool-use loop against a provider HTTP API on the user's own key, no external cursor/claude/codex/hermes CLI), but it was only wired into the runtime core (adapter registry, `KNOWN_ADAPTERS`, static catalog, key-aware router). This release brings it to parity with codex/openai/hermes across every user-facing and safety surface, so it is a real keys-only platform you can drive from the CLI/MCP â not just an internal building block Marionette consumes.

- **MCP verbs.** New `puppetmaster_agentic` (sync) and `puppetmaster_start_agentic` (async) tools with `agentic_schema()` / `agentic_command()` / `run_agentic()` / `start_agentic()`, mirroring the codex/openai verbs (analyze + implement modes, provider/model/max_turns/timeout/effort/routing knobs).
- **CLI subcommand.** `puppetmaster agentic "<task>"` with `--mode analyze|implement`, `--provider`, `--model`, `--max-turns`, `--timeout-seconds`, `--temperature`, `--reasoning-effort`, worktree/guard flags, and the standard routing flags.
- **Generic implement/edit + swarms.** `agentic` is now in `IMPLEMENT_ADAPTER_PRIORITY`, `_EDIT_CAPABLE_ADAPTERS`, `_implement_command`, the MCP `implement_schema`/`edit_schema` enums + `puppetmaster_start_implement` description, and `SWARM_ANALYSIS_ADAPTERS` â so `start_implement`/`edit` and analysis swarms work under an agentic-only platform lock. `adapter_is_available()` / `pick_implement_adapter()` are provider-key-aware.
- **Doctor / billing / preflight are honest about credentials.** `detect_agentic_billing` reports the API-billed/out-of-pocket posture of whichever provider key is actually visible; doctor's credential-env and billing checks include agentic provider keys; `adapter_status()` reports `configured=False` when no provider key is present (instead of defaulting to configured); preflight blocks dispatch with an actionable message when no key is visible.
- **Setup wizard.** Detects agentic when any provider key is visible, explains the keys-only / no-external-CLI path (naming `OPENAI_API_KEY`/`ANTHROPIC_API_KEY`/`GEMINI_API_KEY`/`GOOGLE_API_KEY`/`OPENROUTER_API_KEY`), and can seed curated agentic models filtered by `providers.available_providers()` â never seeding uncallable keyless entries, never writing keys into PM-owned files.
- **Models discovery.** `models discover --source agentic` (and `--source all`) merges the curated agentic catalog filtered by available provider keys; agentic-aware `reasoning_effort` defaults.
- **Docs + rules + examples.** New `docs/ADAPTERS.md` agentic section; README/FEATURES/MODEL_ROUTING/CLI_REFERENCE/DAILY_DRIVER/docs index updated; `.env.example` documents the provider keys; new `examples/agentic-analyze.json` + `examples/agentic-implement.json`; generated rules mention the keys-only option and the two new verbs; platform/preflight help now lists agentic (and hermes).
- **Deliberately NOT done (honest scoping):** no `install-agentic-mcp`/uninstall/hook installers, no OAuth-login probing, no agentic global rule-file target (agentic has no external host to register into), and browser QA stays Hermes-only. Provider keys are never copied into Puppetmaster-owned config.
- Full suites green: **`test_puppetmaster.py` 1008 passed**, **`test_agentic_standalone.py` 18 passed** (19 new first-class-surface tests: MCP tools/schema/commands, CLI parser+dispatch, implement auto-pick/availability, doctor billing/env, preflight gate, models discovery filtering, effort defaults, rules text, swarm adapter acceptance).

## v0.9.97

**Inline worker mode now runs its per-role workers concurrently â `worker_mode="inline"` is a first-class parallel, in-process execution mode instead of a serial fallback.** Previously `Orchestrator._run_inline_workers` dispatched roles strictly one-at-a-time inside each round (`for role in sorted(...): runtime.run_until_idle()`), so an inline swarm of N roles took N Ã per-role wall time â even though the subprocess path already spawned all roles at once. Inline was the *only* serial mode, and it's the mode in-process consumers (pm-harness/Marionette analysis swarms, sandboxes, embedded/test use) opt into for clean key/env inheritance without the subprocess spawn tax.

- **Bounded parallel dispatch.** A new `Orchestrator._dispatch_inline_role_workers` submits one `WorkerRuntime.run_until_idle()` per ready role to a `concurrent.futures.ThreadPoolExecutor` capped by `_INLINE_ROLE_WORKER_POOL_CAP = 8` (`min(len(roles), cap)`), mirroring the subprocess path's "all roles at once" shape while bounding thread count on wide swarms. Completions are summed and still gate the round's no-progress exit.
- **Safe by construction, no new locking.** This only parallelizes the caller â the store's concurrency substrate was already built for N concurrent workers: `SQLiteSwarmStore` opens a fresh WAL connection per operation (`busy_timeout=5000`), and `claim_task` is an atomic compare-and-swap (`UPDATE â¦ WHERE status IN (queued, blocked, stale-running)` guarded by `rowcount != 1`), so two racing role workers can never double-claim. No global locks were added and the connection model is unchanged.
- **Semantics preserved.** The round-based `while` loop, `PUPPETMASTER_STATE_DIR` scoping, heartbeat/`recover_stale_tasks`/`refresh_blocked_tasks`, and both fail-closed exits are unchanged. Role dispatch order no longer affects correctness (claims are atomic) but `sorted(...)` is kept for stable worker ids. Exceptions from any role propagate via `future.result()` (raising `RuntimeError` like the subprocess path) with remaining threads joined on executor shutdown â no orphaned threads, no deadlock.
- **Scope:** subprocess mode (the CLI/MCP default) and daemon mode are byte-identical; single-role inline jobs are unaffected. Benchmark (0.5s GIL-releasing per-role work, median of 3): 2 roles 2.00Ã, 4 roles 3.98Ã, 8 roles 7.97Ã, 16 roles 7.98Ã (two waves at the cap) â inline wall time drops from `N Ã work` to `ceil(N / 8) Ã work`.
- Full suite: **992 passed** (pytest, `test_puppetmaster.py`), with a `threading.Barrier(2)` test that times out if dispatch serializes (proving overlap) and a failure-propagation test asserting a raising role surfaces `RuntimeError` rather than hanging.

## v0.9.96

**A standalone, provider-agnostic `agentic` worker adapter: run PM workers directly against a provider HTTP API on your own key, with no external agent CLI (hermes/cursor/claude/codex) required.** The `agentic` adapter runs its own tool-use loop against the provider wire, so a fresh install can do real agentic work with nothing but a provider API key.

- **`providers.py` â stdlib-only descriptor registry** (methodology lifted from Hermes) for openai/anthropic/gemini/openrouter/xai/deepseek/groq/mistral/together/nous plus local ollama/lmstudio. Two wires (OpenAI-compatible + native Anthropic) are normalized behind `provider_chat â AssistantTurn`; `available_providers()` reports which have a usable credential.
- **`adapters/agentic.py` â `AgenticAdapter`** (subclasses `FullEditWorkerAdapter`) with analyze (read-only) and implement (full-edit, git-attributed diff) modes. Confined filesystem tools; terminal/web are opt-in; all tool output, diffs, and provider error bodies are scrubbed via `redact_secrets`.
- **Key-aware routing.** `router.py` drops agentic models whose provider key is absent, so a fresh install offers exactly what the user's keys unlock; `static_catalog.py` carries a curated provider-stamped agentic catalog; `platform_lock.py` governs `agentic` as a first-class adapter.
- Full suite green with 18 new hermetic tests (`tests/test_agentic_standalone.py`) covering the registry, both provider wires, key-aware routing, confined tools, and loop mechanics.

## v0.9.95

**The claude-code adapter now honors read-only intent, so analysis-swarm workers backed by Claude Code no longer trip the clean-tree guard.** Previously `ClaudeCodeAdapter` silently ignored the `read_only` / `sandbox=read-only` flags that analysis swarms stamp on every worker: it always ran with an edit-capable permission mode (`acceptEdits`) and always enforced the full-edit dirty-worktree guard. The result was an asymmetry â cursor analysis roles (which run `--dry-run`) reviewed a dirty tree fine, but a claude-code-backed analysis worker was blocked with `dirty_worktree` on the same tree, even though it was supposed to be read-only. This mirrors the fix codex already had.

- **Read-only intent maps to a real non-editing mode.** In `puppetmaster/adapters/claude_code.py`, `_prepare_cli_invocation` now derives the effective permission mode from the task payload: an explicit `permission_mode` still wins; otherwise a read-only signal (`read_only` truthy or `sandbox == "read-only"`) selects Claude Code's read-only `plan` mode, and everything else keeps defaulting to `acceptEdits`. `write_capable = effective_mode != "plan"` is threaded through `CliInvocation.extras`.
- **The dirty guard is skipped only when the worker genuinely cannot write.** `ClaudeCodeAdapter._apply_pre_run_guards` now mirrors codex: a non-write-capable (plan-mode) run takes a git snapshot but skips the worktree/dirty guards, so an analysis swarm can review the caller's existing diff. Write-capable implement runs are unchanged â they still default to `acceptEdits`, stay write-capable, and still enforce the clean-tree guard exactly as before.
- **Verification artifacts report the effective mode.** The `permission_mode:` evidence tag and payload now reflect the mode actually used (e.g. `plan`), instead of the raw payload default.
- **Deliberately not done:** no `allow_dirty` flag was added to `start_swarm`. That would have masked the real bug (read-only intent being ignored) and let a write-capable claude-code worker loose on a dirty tree â reintroducing the diff-attribution corruption the guard exists to prevent. `allow_dirty` remains where it belongs: the write-capable implement/edit verbs.
- Full suite: **990 passed** (pytest), with a new test asserting a read-only claude-code run on a dirty tree skips the guard, runs `--permission-mode plan`, and reports `write_capable=False`, plus a strengthened test asserting a normal implement run still blocks on a dirty tree with `acceptEdits`.

## v0.9.94

**First-class browser swarms: live-site QA as a real PM verb, not a hand-rolled `hermes chat -t browser` loop.** A browser swarm is N independent Hermes workers, each driving a real browser against a live site to capture real network payloads â the QA that mock-backend tests and read-only repo analysis can't reach. This promotes the proven manual workflow into a supported verb with the hard-won guardrails baked into code, plus a safety posture for acting agents.

- **New `puppetmaster/browser.py` (single source of truth).** `build_browser_spec` / `browser_swarm_specs` produce Hermes analyze workers carrying the `browser` toolset (which the MCP swarm specs strip and the cursor adapter lacks), with three guardrails encoded: (1) React-controlled-input native-setter + dispatched `input`/`change` events, (2) network-truth (an HTTP 200 can carry an error body â judge by the body), and (3) a strong-model capability floor (`min_capability=80`, pinned to `allowed_adapters=["hermes"]`) because cheap models fail browser grounding and report false failures. Private/VPN hosts use Hermes' local-engine fallback.
- **Hermes-only by design.** Hermes is the only adapter exposing a `browser` toolset, so the verb routes there and fails fast (with exact remediation) if Hermes is disabled by the platform lock. The Hermes adapter already honored `payload.toolsets`; this threads `browser` through the verb/spec layer that previously hardcoded the toolset list.
- **Acting-agent safety posture.** A browser worker edits no repo files (`swarm_mode` stays `analysis`, no clean-tree guard) but acts on the world (logins, form fills). New `workers.spec_has_side_effects` / `swarm_is_acting` + `payload.side_effecting` drive an `ACTING AGENT` banner through `RunResult.acting` â `print_mode_banner`, so the read-only framing is never mistaken for harmless.
- **Surfaces:** `puppetmaster browser "<task>" ["<task2>" â¦]` (CLI, parallel `subprocess` workers by default) and `puppetmaster_start_browser_swarm` (async MCP, returns `job_id`).
- **Verified live end-to-end** against a local harness reproducing all three gotchas (HTTP-200-with-error-body + a React-style controlled input on a private `localhost` URL): the routed worker picked `hermes/gemini-3-5-flash` @cap 88 (rejecting the cap-58/50 cheap models and every non-Hermes adapter), read the 200-error body as a failure, and confirmed native input events flipped failureâsuccess. Two workers ran concurrently (~74s vs ~58s for one) with isolated browsers and no cross-talk. Full suite: **989 passed**.
- **Known limits:** browser QA is Hermes-only â making it cross-adapter would require wiring a per-adapter browser capability (e.g. a Playwright MCP for Cursor/Claude), a separate effort. Per-worker isolation was validated on the **local** engine (each worker is its own subprocess with its own browser); the cloud `browser-use` engine may share a surface and was not exercised. Auto-routing requires a registry with a Hermes model at/above the capability floor.

## v0.9.93

**Cost reporting is decoupled from the router: a job's actual spend is now a pure function of (tokens actually consumed) Ã (registry price of the model actually used), independent of whether routing ran.** Previously `puppetmaster cost` / `puppetmaster_job_cost` read only `ROUTING` artifacts, so a *pinned* run â which never invokes the router and emits no `ROUTING` artifact â dead-ended at "$0, didn't auto-route". That conflated *how a model was chosen* with *what the work cost*. This release inverts that: cost is computed downstream from the token usage every adapter already records.

- **New `puppetmaster/cost.py`.** `price_job(artifacts, registry)` resolves which registry model each task actually ran on â the router's recorded `model_id` first, then the model the adapter stamped on its verification artifact (matched by `id` or `adapter_model_name`) â and prices its measured/estimated tokens via `ModelSpec.marginal_cost_usd`. Measured vs char/4-estimated spend is kept separate; plan-billed models contribute $0 marginal cost but still report token volume; a model absent from the registry is counted as *unpriced* (tokens still attributed, never a fabricated price). `job_counterfactual` prices the same volume against the flagship reference model so "what would this have cost at metered rates?" is answerable for any run, pinned or not.
- **`cost` command + `puppetmaster_job_cost` rewired.** Both now always report **actual measured spend** plus a counterfactual, and show the **pre-flight routing estimate** only as a secondary section when the job auto-routed. The "$0, didn't auto-route" dead end is gone. The JSON shape is backward-compatible (`total_estimated_cost_usd`, `by_model`, `tasks` preserved) with an additive `actual_cost` block and `counterfactual`.
- **Hermes analyze mode now stamps token usage.** It was the one adapter path that emitted no usage on its verdict, making analysis-mode Hermes runs unmeasurable; it now records the honest char/4 estimate (flagged `tokens_estimated`), matching its implement sibling and the other adapters. (The cursor/claude-code/codex/hermes *implement* paths already recorded usage.)
- **Known limits:** actual cost prices against the *current* registry, not price-at-time-of-run (Puppetmaster keeps no historical price store and calls no billing API) â it answers "what would this cost at today's asserted prices". A model the user hasn't registered can't be priced (its tokens are still counted and surfaced as unpriced). Hermes usage remains a char/4 estimate, since it is shelled out as a CLI with no SDK usage object.
- Full suite: **979 passed** (pytest), with new unit + CLI + adapter tests covering pinned pricing, router-id precedence, estimated bucketing, the unpriced fallback, the plan-billed counterfactual, and hermes analyze usage.

## v0.9.92

**The deferred god-module split, done as its own dedicated change: `adapters.py` and `cli.py` are now packages â behavior-, surface-, and CLI-preserving, test-gated, and live-validated across every enabled adapter.** v0.9.91 intentionally left this structural churn (the highest import-regression surface in the repo) to a separate, separately-reviewed release; this is that release. Both splits move code only â no public name, function signature, argparse wiring, command behavior, event, artifact shape, or DB schema changed. Each split was guarded by a golden contract captured from the pre-split module and verified after.

- **`puppetmaster/adapters.py` (4163 lines) â `puppetmaster/adapters/` package.** Split into shared seams (`_streaming`, `_git`, `_prompts`, `_facade`, `_base` for the common run lifecycle) and one module per provider (`cursor`, `claude_code`, `codex`, `hermes`, `openai`, `local`) plus `registry`. The `__init__` facade re-exports the full former surface: **all 113 public names remain importable** from `puppetmaster.adapters`, and pyflakes reports zero undefined names.
- **`puppetmaster/cli.py` (6289 lines) â `puppetmaster/cli/` package.** The fragile coupling is kept intact and together â `_parser` (the whole `build_parser`) and `_dispatch` (`main`/`_main` command routing) â with handlers grouped into cohesive command modules (`commands_install`, `_mcp`, `_models`, `_platform`, `_codegraph`, `_jobs`, `_gate`), plus `helpers` and `guidance`. **All 162 public names remain importable, all 65 subcommands parse, and every per-subcommand `--help` is byte-identical** to the pre-split contract. No file now exceeds ~1700 lines.
- **Verified end-to-end on the refactored code.** Full suite **972 passed** (pytest + CI `unittest discover`); entrypoint smoke (`--help`, `doctor`, `jobs`, `adapters`) routes correctly; and every enabled adapter drove its real CLI through both new packages with zero import/crash errors â cursor via the full daemonâCLIâworker pipeline (real Cursor SDK), claude-code emitting a real report+patch, hermes running in analyze mode, and codex correctly classifying a provider-auth failure.
- **Known limits:** the package `__init__` facades import their submodules eagerly (a broken submodule fails the whole import) â identical in blast radius to the former single-file modules, and guarded by the import-surface + full-suite gates. The split is pure structure: runtime behavior, performance, and outputs are unchanged, so the payoff is maintainability, not new capability.

## v0.9.91

**Staff-level code-quality audit and overhaul â surfaced by a read-only Puppetmaster self-audit swarm, then fixed and verified end-to-end.** A read-only multi-role swarm audited the codebase for duplication, drifted contracts, error-handling gaps, and weak types; the highest-value findings were overhauled behavior-preserving, each phase test-gated, with two live end-to-end swarm runs proving the orchestrator/store/adapter/stitcher stack still runs on the new code. No public name, signature, event, artifact shape, or DB schema changed.

- **One canonical failure taxonomy.** Per-adapter failure classifiers had drifted into divergent vocabularies (e.g. Cursor/OpenAI emitted `missing_api_key` where Claude/Codex emitted `not_authenticated`). New `puppetmaster/failure.py` defines the single source of truth â canonical category constants plus a table-driven `classify_adapter_failure` with per-adapter overrides â and every `classify_*_failure` is now a thin wrapper. A back-compat alias is kept so already-persisted artifacts and the `RECOVERABLE_FAILURES` re-route set keep resolving; consumers were traced and confirmed unchanged.
- **Store coordination decided once, written atomically per backend.** `SwarmStore` and `SQLiteSwarmStore` had each fully reimplemented `claim_task` / `update_task_status` / `renew_task_lease` / `recover_stale_tasks`, and the decision logic (max-attemptsâFAILED, BLOCKED/dependency handling, terminal lease clearing, `completed_at` rules, emitted events) had drifted between them. The decision logic now lives once in the base; each backend overrides only a small atomic primitive â the file backend a snapshot-compare under its per-task lock, SQLite a single CAS `UPDATE` (no read-modify-write). **A file-backend double-claim race was fixed** by internalizing the lock into `claim_task`. Event names/payloads are byte-identical.
- **Adapter run() lifecycle written once.** The four full-edit adapters (Cursor, Claude Code, Codex, Hermes) each hand-orchestrated the same snapshot â dirty-guard â CLI â snapshot â patch-artifact dance. A `CliWorkerAdapter` template method now owns that lifecycle; adapters supply only their CLI invocation. Cross-class private-method borrowing was removed.
- **Subprocess + error-handling hardening.** Git subprocess calls take explicit timeouts and return a typed `GitSnapshot`; the Cursor analyze path joins the streamed runner (live logs/heartbeat/process-group kill) for parity. Router override loading narrowed its blanket `except` to `(OSError, json.JSONDecodeError)`, warns once on a parse error, and is mtime-memoized so the hot path stops re-reading the file.
- **Test gaps closed.** Added focused concurrency tests (two concurrent `claim_task` calls yield exactly one winner on both backends; max-attemptsâFAILED; stale-lease recovery) and full-branch coverage for the previously-untested `validate_openai_base_url` security guard.
- **Deferred by design:** splitting the `adapters.py` / `cli.py` god-modules into packages is pure structural churn with the highest import-regression surface, so it is intentionally left to its own dedicated, separately-reviewed change rather than folded into a release.
- Full suite: **972 passed** â verified under both `pytest` and the CI `unittest discover` command, plus two live end-to-end swarm runs on the refactored code.

## v0.9.90

**Opt-in PyPI update awareness plus an explicit `puppetmaster self-update` command â Puppetmaster can tell you when it's behind and upgrade on request, but it never auto-installs and deliberately never upgrades on error.** The long-lived stdio MCP server cannot hot-reload its own code (the client owns the pipe), so "self-update" means *detect + one-command upgrade + restart nudge*, not an in-process swap. Auto-upgrading mid-run â especially keyed on errors â would change code out from under a running swarm and turn one bad release into an outage, so it is intentionally not built.

- **Opt-in PyPI latest-version check.** New `puppetmaster/update_check.py` queries the PyPI JSON API for the latest `puppetmaster-ai` release and, when newer than what's installed, surfaces a one-line nudge. Off by default; gated behind `PUPPETMASTER_PYPI_UPDATE_CHECK=1`. The network call uses the stdlib `urllib` (no new dependency) with a 3s timeout, fails completely silently (returns `None`) on any network/parse error, and is cached with a 6h TTL so the MCP hot path never makes a per-call network request.
- **`puppetmaster self-update` CLI command.** Runs `pip install -U puppetmaster-ai` with the same interpreter, then prints the restart instruction (toggle the MCP server, or `puppetmaster mcp cleanup --kill-stale`) because the running stdio server can't reload in place. `--dry-run` prints the exact pip command and executes nothing. No code path ever invokes it automatically â it only runs when a user types it.
- **Update nudge on errors, informational only.** When the opt-in check knows a newer release exists, the one-liner is appended to MCP error responses â purely as text, with zero install side effects and no retry-with-upgrade loop. Disabled or up-to-date behavior is unchanged.
- **No duplication.** The version-parsing helpers (`_version_tuple` / `_on_disk_is_newer`) moved into `update_check.py`; the existing disk-vs-running staleness nudge now shares them.
- Full suite: **962 passed** â verified under both `pytest` and the CI `unittest discover` command.

## v0.9.89

**The optional Signal-maximizer output style now takes a custom directive â bring your own rules instead of the two built-in tiers.** The presets (`terse`, `lithic`) are unchanged; this adds a verbatim path for teams that want their own house style without forking the rule text.

- **Per task:** `payload.output_style_text` â the directive string itself, used exactly as written.
- **Globally:** `PUPPETMASTER_OUTPUT_STYLE_TEXT` (inline) or `PUPPETMASTER_OUTPUT_STYLE_FILE` (path to a directive file). A missing or empty file resolves to "off" rather than injecting nothing or failing dispatch.
- **Precedence (highest first):** payload custom text â payload tier â env custom text â env file â env tier. A disabled value (`off`/`none`/`""`) at the payload layer still opts a single spec out even when a global default is on. A spec running a custom directive is stamped `output_style: "custom"` for telemetry.
- Custom directives are used verbatim â you own the content and its failure modes. Like the tiers, the directive is applied equally to every candidate model, so it does not bias routing.
- Full suite: **955 passed** (pytest + CI `unittest discover`). Docs: `docs/OUTPUT_STYLE.md`, bundled skill updated.

## v0.9.88

**Killed the hot-path N+1 query patterns in the data layer, added an optional output-style directive, and rewrote the README â found and verified with Puppetmaster auditing itself.** A read-only Puppetmaster swarm audited the SQLite persistence layer for per-row database access; it confirmed the cross-job/feed/stitcher paths are already correctly batched and surfaced three genuinely unbounded hot-path patterns, all fixed here with regression tests.

- **Task claim no longer re-fetches each dependency by id.** `claim_next_task` already builds a `task_map` for its queue scan, but `claim_task` re-ran `dependencies_complete` without it â one `get_task_by_id()` SELECT per dependency edge on every worker claim. The map is now threaded through `claim_task` (both the file base and the SQLite override), so a dependency-heavy DAG checks dependencies from memory. Dependencies are monotonic toward `COMPLETE`, so the reused map is exactly as fresh as the scan that selected the task.
- **`recover_stale_tasks` batches a crashed-worker wave into one transaction.** The SQLite override opened a fresh session (commit + fsync) per stale task; it now recovers every stale lease inside a single transaction, preserving the per-row CAS guard and `rowcount` check verbatim, and releases task locks only after the commit. N expired leases now cost one commit, not N.
- **Worker-wait progress polling is O(1) again.** `_wait_for_worker` compared `len(read_events(job_id))` before and after every timeout slice â re-reading and deserializing the entire event stream each tick (O(polls Ã events)). It now uses `event_cursor()` (SQLite `MAX(id)`, file backend's size-keyed cache), honoring the SwarmStore cursor-read contract in AGENTS.md.
- **Deferred (bounded N):** the liveness reaper and the worker daemon's per-running-job sweeps loop over *concurrent active jobs* (â1 in the common single-orchestrator case), and their inner per-job calls are exactly what the three fixes above made cheaper. Batching their outer loop needs new cross-job bulk store APIs and is left as a follow-up rather than risking concurrency-sensitive recovery code in a release.
- **Optional Signal-maximizer output style.** A new opt-in directive (two tiers: `terse`, `lithic`) that the orchestrator prepends to worker prompts through a single adapter-agnostic seam, mirroring memory/skill injection. Off by default; gated by env or per-spec `output_style`. It shapes only output form, never reasoning, and is applied equally to every candidate model so it does not bias routing. See `docs/OUTPUT_STYLE.md`.
- **Bring-your-own-compression docs.** `docs/COMPRESSION.md` documents why Puppetmaster does not bundle input-side compression tools (RTK/Headroom/Caveman) â empirically marginal savings plus the re-read tax â and gives a clean recipe for users who still want to wire their own.
- **README rewrite.** The root README is now a tight, index-led page (Contents tree, trimmed sections, no emoji/marketing filler) with in-page anchors converted to absolute GitHub URLs so it also renders correctly on PyPI.
- Full suite: **951 passed** â verified under both `pytest` and the CI `unittest discover` command, plus the SQLite/memory/crash demos that exercise the claim and recovery paths.

## v0.9.87

**Removed the last leftover Cursor coupling so people who never intend to use Cursor aren't blocked or nudged toward it.** Puppetmaster was originally built on Cursor; a platform-agnostic audit swarm found two real blockers and a cluster of cursor-first defaults still hiding in shared/core paths. All legitimately Cursor-specific code (the cursor adapter, `install-cursor-mcp`, `models discover --source cursor`) is unchanged and still works exactly as before when Cursor is chosen.

- **Implement/edit no longer silently defaults to Cursor when no platform lock is set.** With no persisted lock, `enabled_adapters()` returns *every* known adapter, and `pick_implement_adapter` is cursor-first â so a user with only Claude Code / Codex / Hermes configured could be routed to Cursor and then fail on a missing `CURSOR_API_KEY` / Node / `@cursor/sdk`. The auto-pick now selects the first priority adapter that is **actually runnable** on the machine (CLI/credentials present, via a new `adapter_is_available()` that reuses `doctor`'s detection), and raises an actionable "install/configure one of â¦" error if none are â instead of landing on Cursor. An **explicit** choice is never second-guessed: a set `requested` adapter, or a lock pinned to exactly one implement-capable adapter, is honored verbatim.
- **Generic MCP swarms work for every analysis-capable adapter.** `write_generated_swarm_config` previously allowed only `{cursor, local}` and raised a raw `ValueError` for claude-code / codex / hermes; the custom-role error even told users to "use `puppetmaster_start_cursor_swarm`". It now supports all analysis adapters (`SWARM_ANALYSIS_ADAPTERS`), pins `allowed_adapters=[adapter]` so the swarm actually dispatches to the chosen platform (not just Cursor), forwards an explicit model pin to non-cursor adapters, and returns a **structured** tool error (listing supported adapters) rather than a raw exception. Guidance text is now platform-neutral and lists the user's enabled adapters.
- **`doctor` stops making non-Node / non-Cursor installs look broken.** `node` and `npm` are now reported as `optional` (not `missing`) with wording that names the only flows that need them (the Cursor adapter's SDK runner and CodeGraph); the local / OpenAI / Hermes / Claude Code core flows don't. CodeGraph doctor/repair guidance says "the runtime Node" instead of "Cursor's bundled Node". Exit semantics unchanged.
- **`install-rules` / `install-hooks` stop writing `.cursor/` artifacts into non-Cursor repos.** With no explicit `--target`, both now filter to the persisted platform lock, and the Cursor rule/hook is written only when Cursor is actually *indicated* â an existing `.cursor/` directory or a lock that includes cursor. An explicit `--target` still wins, and `setup`'s behavior is unchanged.
- **`models discover` is no longer cursor-first.** `--source` now defaults to a lock-derived set (a single locked platform is discovered directly; unrestricted enumerates everything reachable) instead of hard-defaulting to `cursor` and failing on a missing `CURSOR_API_KEY`. `--source cursor` remains the explicit Cursor path, and a cursor-only-but-unavailable run prints an actionable hint.
- **`setup`'s next steps are rendered from the platform(s) you enabled** â Cursor / Codex / Claude Code / Hermes each get their correct "pick up the MCP server" instruction, and a local/file-only install is told it needs no host, instead of a blanket "restart Cursor".
- Confirmed already-clean (no change needed): no import-time `@cursor/sdk` coupling in core Python, and `doctor`/`setup` already treat Cursor as optional and gate `install-cursor-mcp` on the lock.
- +16 regression tests pin every fix. Full suite: **941 passed** â verified under both `pytest` and the CI `unittest discover` command in a clean environment.

## v0.9.86

**Correctness hardening across the router, the SQLite/file store seam, and subprocess teardown â found by a read-only Puppetmaster audit swarm, fixed in one in-place pass, all backed by new regression tests.** A multi-role swarm (explore + review + redteam) converged on a cluster of sharp edges in the load-bearing seams; this release closes them without changing any happy-path behavior.

- **Router config overrides are now validated and pure.** The new `~/.pmharness/routing.json` overrides feature is hardened: a per-role override is honored only when it's a real number, clamped to `0..100`, and otherwise ignored â a malformed value like `{"overrides": {"audit": "high"}}` can no longer leave the base score a string and blow up later arithmetic. Reading the file is factored into one `_load_routing_overrides()` helper so the classifier and `route_task` share a single source.
- **An explicit `policy=` is never silently overridden.** `route_task`'s default is now an `Optional[str] = None` sentinel; the saved `routing.json` policy is consulted only when the caller leaves policy unspecified, falling back to `balanced`. Passing `policy="balanced"` (or any explicit policy) is now respected verbatim.
- **`escalating` truly returns the cheapest *sufficient* model.** The previous sort ordered by capability first, so a barely-sufficient but expensive model could beat a cheaper higher-capability one. It now filters to sufficient models first, then orders by `(plan_rank, marginal_cost, capability)`; the `rejected[]` list remains the ordered escalation chain (sufficient first).
- **Strict payload coercion.** `bool("false")` no longer evaluates truthy for `prefer_plan_billed` / `allow_api_billing`, and a bare string like `allowed_adapters: "openai"` / `required_tags: "vision"` is treated as a single element instead of exploding into characters. New `_coerce_bool` / `_coerce_str_list` readers reject ambiguous values and fall back to the safe default.
- **SQLite can claim a previously-BLOCKED task once its deps complete.** The claim CAS now includes `status = BLOCKED` (alongside `QUEUED` and stale `RUNNING`), matching the file-backed `SwarmStore` contract â a task blocked on dependencies that later finished is no longer stranded on the SQLite backend.
- **Per-claim lease tokens fence terminal writes and renewals.** Tasks now carry a monotonic `lease_id` stamped fresh on every claim. Terminal status updates and lease renewals are fenced on `(lease_owner AND lease_id)` â re-checked in SQL, not just in Python â so a worker that reuses the same `worker_id` after a stale-lease reclaim can't fence a *newer* claim. Fully backward-compatible: the token is only required when both sides have one, so older persisted tasks keep working. SQLite gets an atomic `renew_task_lease` override (CAS) instead of the racy read-then-`save_task`.
- **Subprocess teardown no longer orphans grandchildren.** On timeout, adapters launched with `start_new_session=True` (e.g. Hermes) now kill the whole process group via `os.killpg` on POSIX (with a direct-child fallback on non-POSIX/Windows), so an agent CLI's own spawned tree can't survive a timeout and keep editing.
- **Spawn failures and missing executables fail structured, not loud.** `run_streamed_subprocess` wraps `Popen` so a missing executable / bad cwd closes the live-log handle and returns a `spawn_error` instead of leaking the handle and raising; `ShellAdapter` catches `OSError` and emits a `failed` verification artifact; the Cursor analyze path now normalizes + redacts its legacy stdout/stderr tails like the other adapters.
- **Regression tests for every fix** (+301 lines): escalating cost ordering, malformed/ignored overrides, explicit-policy precedence, `route_task` purity with `HOME` patched, claiming an unblocked SQLite task, lease-token fencing against a stale same-`worker_id` completion, and process-group kill of a grandchild on timeout. The existing SQLite claim-race test now captures thread exceptions and asserts both threads finished. Full suite: 925 passed (verified under both `pytest` and the CI `unittest discover` command in a clean environment).

## v0.9.77

**Hermes worker sessions self-clean â no more pile-up of throwaway `source=tool` sessions under random worktree dirs.** Every Puppetmaster `hermes` worker shells out to `hermes chat`, and Hermes persists each run as a session. The adapter already tagged them `--source tool` (the documented "don't show in user lists" tag), but Hermes still writes them to its state DB and the desktop sessions panel lists them regardless â so a busy swarm left a trail of disposable worker sessions.

- **Auto-prune after every worker run.** `HermesAdapter.run()` now prunes ended `source=tool` sessions in a `finally` block (so it runs whether the worker passed, failed, or raised). It shells out to Hermes' **own** `hermes sessions prune --source tool --older-than 0 --yes` â never touching Hermes' SQLite directly â so deletion is cascade-correct (messages + compression_locks + on-disk transcripts) and version-safe.
- **Race-safe by construction.** Hermes' prune only deletes *ended* sessions, so a sibling worker still running in the same swarm is never disturbed. The helper also hard-guards on `source == "tool"` â it can never delete a real user source (`cli`/`tui`/`telegram`) even if a payload sets a weird source.
- **Best-effort, never fatal.** A missing CLI, timeout, or any error during cleanup is swallowed â session hygiene can't fail a worker's result.
- **Opt-out:** set `PUPPETMASTER_HERMES_PRUNE_SESSIONS=0` to keep worker sessions (e.g. to resume one for debugging). Manual cleanup anytime: `hermes sessions prune --source tool --older-than 0 --yes`.
- Verified live: a real `puppetmaster edit` ran a Hermes worker, landed the edit, and left **0** `source=tool` sessions behind. Bundled skill updated. Full suite: 865 passed.

## v0.9.76

**The invocation gate now hands ALL structural code lookups to CodeGraph, regardless of score â closing the last "Hermes still greps it itself" gap.** Single edits and implements already auto-delegated (v0.9.73); broad searches ("find all", "trace") already routed to CodeGraph. But *point lookups* â "where is X", "who calls Y", "what implements Z" â scored below the delegate threshold and stayed inline, so the host fell back to grepping the tree.

- **CodeGraph lookups delegate unconditionally.** When the gate infers a CodeGraph lookup intent (`where is / who calls / what implements / find all / trace / call graph`), it now delegates regardless of capability score. Rationale: unlike an edit â where a tiny change *might* be faster inline, so the score gate guards the round-trip â a structural lookup is cheap, fast, and strictly beats an inline grep. There's no penalty to protect against, so score must not hold it back.
- **Conceptual questions still stay inline.** "what is a SwarmStore" / "what does the --cwd flag do" are NOT structural lookups and remain inline; only the where/who/what-implements/find-all/trace family delegates. The explicit-inline opt-out ("just answer me" / "no puppetmaster") and the trivial carve-out still win over the new rule.
- **Net effect:** Hermes now pilots edits, implements, AND searches to Puppetmaster automatically, keeping only trivial edits and conceptual Q&A inline. Verified live through the real Hermes hook.
- Bundled skill updated to state the lookups-always-delegate rule. Hermes-only behavior surface; no change to how Cursor/Claude/Codex hosts are treated beyond the same (correct) routing. Full suite: 858 passed.

## v0.9.75

**Puppetmaster now ships a bundled Hermes skill â a fresh `pip install` makes Hermes a fully native host (MCP + hooks + skill) in one command.** Closes the last "native package" gap: previously the rich `puppetmaster` skill existed only on the maintainer's machine (hand-built across sessions), so a new user got the MCP server and auto-invoke hooks but **no durable procedural knowledge** â Hermes only learned Puppetmaster through the per-turn hook nudge.

- **Bundled skill shipped in the wheel.** `puppetmaster/skills/puppetmaster/SKILL.md` is now package-data (verified present in the built wheel). It teaches the verb decision tree (`edit` for one focused change, `start_implement` for coupled multi-file work, swarm for read-only analysis), the CodeGraph-first exploration flow, routing, the async monitoring pattern, and the trust gate.
- **`install-hermes-mcp` / `setup` install it.** A new `install_hermes_skill` copies the bundled skill into `~/.hermes/skills/autonomous-ai-agents/puppetmaster`. Idempotent and **non-destructive**: a fresh install writes it, an unchanged install is a no-op, and an existing *customized* skill is left untouched unless `--force` (so the maintainer's richer local skill is never clobbered). Verified end-to-end from a clean venv + built wheel into a temp `HERMES_HOME`.
- **One command = full native host.** `install-hermes-mcp` now wires all three: MCP server registration, the `pre_llm_call` / `pre_tool_call` hooks, and the skill. Docs (ADAPTERS.md, Hermes next-steps guidance) updated to match.
- **No regressions on other platforms** â the skill is Hermes-only (its install path is the Hermes skills dir); Cursor/Claude/Codex are untouched. Full suite: 854 passed.

## v0.9.74

**`puppetmaster setup` now makes Hermes a full auto-invocation host in one shot â no regressions on the other harnesses.** Follow-up hardening for the v0.9.73 `edit` verb.

- **Setup-wizard parity for Hermes hooks.** The `setup` wizard's Hermes step previously installed only the MCP server and silently skipped Hermes' native `pre_llm_call` / `pre_tool_call` hooks â so `puppetmaster setup` left Hermes a non-delegating host while Cursor/Claude got their hooks. The wizard now installs the Hermes hooks too (respecting `--skip-hooks`), matching the standalone `install-hermes-mcp` command. Regression-tested both ways.
- **`edit` verb advertised everywhere.** The installed agent rules (`rules.py`, written into every harness) and the Hermes next-steps guidance now document `puppetmaster_edit`, so all hosts discover the lightweight single-edit path.
- **Cross-harness regression audit (no behavior change, verified).** The v0.9.73 gate change (focused single-edit intent â `puppetmaster_edit`) is host-agnostic; confirmed it routes correctly and injects the right host-shaped directive on Cursor, Claude Code, Codex, and Hermes, with no cursor-verb leakage into non-cursor hosts, `verb_for_host` passing the new verb through unchanged, and the `puppetmaster_edit` MCP tool visible to every client.

## v0.9.73

**New `edit` verb â the lightweight, in-place single-edit path between an inline edit and a full implement job.** Focused single-file changes ("fix this function", "add a flag", "wire up retries") no longer have to choose between editing inline yourself (no CodeGraph, no cheap-model routing, no receipt) or spinning up a heavyweight `start_implement` worktree job. The new `edit` verb is the snappy middle: cheapest sufficient model, CodeGraph to locate the site, edits the working tree directly, returns the diff synchronously, and still captures a reviewable PATCH artifact.

- **`puppetmaster edit "<instruction>"` (CLI) + `puppetmaster_edit` (MCP).** Both run a single full-edit worker through the existing orchestrator â no new orchestration. Defaults are the verb's policy: `auto_route` with `routing_policy=cheap` (stop burning a frontier model on mechanical edits), CodeGraph on, `allow_dirty`/`allow_non_worktree` so the edit lands in place, and synchronous delivery so you see the diff immediately. A pinned `--model` overrides routing; `--no-auto-route` opts out. Picks the highest-priority enabled implement adapter (cursor â claude-code â codex â hermes) unless `--adapter` forces one.
- **The require_diff safety gate applies.** An `edit` run that produces no diff fails closed â a "done" edit that changed nothing can't masquerade as success.
- **The invocation gate now routes focused single-edit intent to `puppetmaster_edit`.** A focused implementation prompt with *no* broad-scope signal (no audit/refactor/migrate/"across the repo"/"every caller") steers to the in-place `edit` verb; broad-scope coupled work keeps `start_implement`, where an isolated worktree + one coherent PATCH is the right shape. The Hermes/Cursor/Claude hooks all inject the refined directive.
- **Single source of truth for implement-adapter selection.** Extracted `pick_implement_adapter` / `IMPLEMENT_ADAPTER_PRIORITY` into `puppetmaster.workers`; `start_implement` and `edit` both use it, so the priority order and the disabled/invalid-adapter errors can never drift.
- **Fix:** the `puppetmaster_start_implement` MCP schema's `adapter` enum was missing `hermes` (it's implement-capable). Added.

## v0.9.72

**Hermes is now a full auto-invocation host â single edits get steered to Puppetmaster automatically.** Puppetmaster's deterministic invocation-gate previously only spoke Cursor and Claude Code; it now speaks Hermes' native shell-hook protocol, so the same delegate-vs-inline brain runs on every supported host. Validated end-to-end inside a live Hermes turn.

- **`hermes` host in the hook runner.** `pre_llm_call` (per-turn) maps to the user-prompt gate event; the directive is returned as `{"context": "..."}` and injected into the user message (cache-safe â never the system prompt). `pre_tool_call` maps to the tool-gate event and returns Hermes' canonical `{"action": "block", "message": ...}`. The user message is read from Hermes' `extra.user_message` nesting. A trivial edit returns `{}` (silent no-op); an absent live MCP server makes the whole hook a no-op.
- **`install-hermes-mcp` now wires hooks too.** One command makes Hermes a full host: MCP server registration **plus** `pre_llm_call` + `pre_tool_call` hooks merged idempotently into `~/.hermes/config.yaml` (user-authored hooks and every other section preserved). `uninstall` removes them cleanly.
- **Cross-host shell-tool fix.** The broad-search deny-redirect now recognizes Hermes' `terminal` tool (and extracts the command from `{"command": ...}` payloads) so the read-only carve-out (`git log`, `ls`, `cat`) still works and only genuinely recursive searches are redirected.

## v0.9.70

**Hotfix: a non-path `npm root -g` result no longer crashes CodeGraph install resolution.** The v0.9.68 shim-fallback work made `find_codegraph_install` reachable on hosts where it previously short-circuited (any host with `node` on PATH but no Cursor). On a misconfigured npm â or, as caught by CI, a test that globally stubs `subprocess.run` to return a large non-path blob â the raw stdout was fed into `Path(root).is_dir()`, raising `OSError: File name too long` (ENAMETOOLONG). Two CI legs went red on v0.9.68/v0.9.69 because of this.

- **Sanity-gate `npm root -g` output before touching the filesystem.** A new `_looks_like_single_path` check rejects empty, multi-line, NUL-bearing, or oversized (>4096 char) results, and the `is_dir()` probe is wrapped in `try/except (OSError, ValueError)`. A non-path result now falls through to the shim resolver instead of crashing.
- **Harden the shim resolver too.** `_codegraph_install_from_shim` wraps its path walk in the same guard so a malformed shim path can never raise.
- Regression tests added for the garbage/giant `npm root -g` case and the path sanity-gate.

## v0.9.69

**Hermes is now documented and marketed as a first-class worker adapter â validated end-to-end through the orchestrator.** The NousResearch [Hermes](https://hermes-agent.nousresearch.com) CLI joins Cursor, Claude Code, Codex, and OpenAI as a supported analyze + full-edit adapter. (The adapter code shipped earlier; this release validates it on a real run and surfaces it across the README, FEATURES, ADAPTERS, and COMPARISON docs.)

- **`hermes` adapter (analyze + full-edit).** Shells out to `hermes chat` headlessly, mirroring the Claude Code / Codex subprocess + git-snapshot + sidecar-spool + PATCH-attribution semantics. Handles Hermes' two quirks â process-group isolation (`start_new_session=True`) and unreliable exit codes (success is read from the git diff in implement mode, from stdout in analyze mode). CodeGraph context is auto-injected when `.codegraph/` exists. Wire the MCP into Hermes with `puppetmaster install-hermes-mcp`. Adapter docs in [docs/ADAPTERS.md](ADAPTERS.md#hermes).
- **Validated end-to-end.** A real analyze run through the orchestrator returned `result: passed`, read the repo (cited `router.py`, `models.py`, `sqlite_store.py`), confirmed `context:codegraph` injection, and parsed the worker output into 3 typed `finding` artifacts + 1 `verification` that stitched and promoted to memory cleanly. 29 Hermes adapter unit tests pass.

## v0.9.68

**The CodeGraph better-sqlite3 repair/resolve path works on every harness, not just Cursor.** The repair that was hardwired to Cursor's bundled Node now resolves a runtime Node on any harness.

- **CodeGraph repair works on every harness.** `find_cursor_node` â `find_runtime_node` (env override â Cursor's Node â `node` on PATH), and `find_codegraph_install` now follows the `codegraph` shim back to its package root when `npm root -g` points at the wrong prefix. Harness-neutral user-facing messages throughout.

## v0.9.67

**Findings dedup that actually collapses paraphrases: evidence-locus-anchored clustering.** The 0.9.66 dedup was wired correctly (the stitch path renders Findings through `_bullet_payloads(dedupe=True)`, and `show`/`await` read that stitched output) â but its similarity test required exact/substring match or â¥0.8 token overlap, which paraphrase-level duplicates from different workers ("multiply uses an O(n) loop" vs "multiplication is implemented inefficiently") fall well under. On a live run, one bug still surfaced 3â5Ã because the workers cited the same files but worded it differently. (A stress run that showed *zero* collapse, including exact dupes, was a stale-server artifact â the daemon was still on pre-0.9.66 code; the 0.9.65 staleness nudge now surfaces exactly that.) Full suite **812** green.

- **Cluster on the shared code locus, not just wording.** Two claims now merge when they cite a shared file (parsed from the structured `evidence` list, e.g. `arithmetic.py:5-8`) **and** share at least two *content* words (stopwords excluded) â paraphrases of one bug clear this easily, while two genuinely distinct bugs at the same file (a `KeyError` vs a missing-division bug both in `cli.py`, zero shared content) stay apart. Claims with no shared locus still require strong wording overlap (â¥0.6) to merge, so an un-anchored merge stays conservative.
- **Match against any cluster member, not just the representative.** Workers paraphrase in chains (AâB, BâC, AâC); anchoring only on the representative stranded the far end. A claim now joins a cluster if it's similar to any member, so all three phrasings of one finding collapse to a single *"(reported by N workers)"* bullet keeping the highest-confidence representative. On the live fixture this took 9 findings â 5 distinct, with both `cli.py` bugs correctly kept separate.
- Per-worker Verification lines remain un-collapsed (each is meaningful run status).

## v0.9.66

**The last two Hermes stress-test edges: the `empty_or_unstructured` flicker and duplicated findings in the stitch.** Both observed across two concurrent swarms on 0.9.65 â mechanically green, but a minimal-effort worker occasionally degraded on prose, and the same finding from three workers read as three near-identical bullets. Full suite **809** green (+7 tests).

- **One stricter JSON-only retry before accepting a degrade (Hermes analyze).** A clean run (no timeout, no process failure) that returns prose the parser can't structure now gets a single reprompt â *"respond with ONLY a JSON object `{\"artifacts\":[...]}`â¦ if you genuinely found nothing, return `{\"artifacts\":[]}`"* â before being marked degraded. This is exactly the `gemini-2.5-flash-minimal` flicker class: cheapest model, minimal reasoning, occasionally chatty. The verification artifact records `retry:recovered` or `retry:exhausted` so the behavior is auditable; gated by `analyze_retry` (default on), and a process failure or timeout never triggers a retry. Scoped to the Hermes adapter because the minimal-effort tier that causes this is Hermes-only.
- **Near-identical findings collapse in the stitched summary.** The stitcher now runs an order-preserving, greedy dedup over Findings/Decisions/Risks: claims that are exact, substring-contained, or â¥0.8 token-overlap join one cluster rendered as a single bullet with *"(reported by N workers)"*, keeping the highest-confidence/most-detailed claim as the representative. Per-worker Verification lines are never collapsed (each is meaningful on its own). Tightens the summary without dropping signal.

## v0.9.65

**The MCP reconnect dance is now a visible nudge, not a silent guess.** A long-lived stdio MCP server keeps whatever code it loaded at startup; an in-place `pip install -U puppetmaster-ai` changes what's on disk but can't hot-reload the running server (the client owns the pipe). v0.9.62 made this *detectable* on pull (`mcp status`/`mcp list`); now it's *pushed* â every tool response self-reports staleness so a daily-driver user discovers it without going looking. Full suite **802** green (+7 tests).

- **Per-call `server_update_available` warning.** `call_tool` â the single dispatch chokepoint every `tools/call` flows through â compares the version this server loaded at startup (`_SERVER_RUNNING_VERSION`, snapshotted at import) against `installed_puppetmaster_version()` (read fresh from disk). When a newer version is installed, the tool response carries a one-line nudge: *"running 0.9.64 but 0.9.65 is installed â restart the MCP server (toggle it in your client, or `puppetmaster mcp cleanup --kill-stale`) to load the new code."*
- **Cheap and quiet by default.** The check is TTL-cached (30s) so the hot path doesn't re-scan package metadata per call, only nudges on a genuine *upgrade* (a downgrade or unknown disk version stays silent), and `setdefault` never clobbers a handler's own payload. No warning is emitted when the server is current â the common case adds nothing.

## v0.9.64

**Fix: the first/cheapest analyze worker can no longer hallucinate an empty repository.** On a 6-file fixture the `explore` worker â first in the DAG (no deps), routed to the cheapest model at `reasoning_effort: minimal` â reported *"The repository is empty."* at confidence **1.00** while every downstream worker analyzed the same files in detail. Root cause was a context-delivery gap, not a model whim: Puppetmaster only injects a file listing via CodeGraph when `.codegraph/` exists, and dependent workers also inherit prior findings (which already cite files) through `prompt_with_memory`. The dependency-free first worker had neither â no index context, no memory â so the laziest model "saw" a bare cwd and asserted emptiness. Full suite **795** green (+7 tests).

- **Authoritative repo file census on every analyze prompt.** A new `repo_file_census` (bounded `os.walk`, skips the same VCS/build/cache dirs as CodeGraph freshness, never spawns a subprocess) feeds `with_repo_census`, which appends a ground-truth file listing to all four analyze adapters (Cursor, Codex, Hermes, OpenAI) *after* CodeGraph enrichment. When files exist the prompt states plainly that the repository is **NOT empty**, tells the worker to read them, and instructs it to report a *tooling failure* rather than assert emptiness if its own tools can't read them â so a "starting from scratch" claim is now falsifiable against the listing the model is holding.
- **No false-empty on an enumeration miss.** When nothing can be enumerated the census adds only a soft boundary ("do not assert empty unless your tools also show none; if they error, report a tooling failure") â Puppetmaster never asserts emptiness on the worker's behalf.
- **Independent of CodeGraph and memory.** The census grounds every analyze worker regardless of `.codegraph/` presence, `disable_codegraph`, or DAG position, closing the gap that left the dependency-free first worker ungrounded.

## v0.9.63

**Fix: analyze workers no longer mistake the artifact contract for the analysis target.** On a small repo the redteam role emitted a nonsense risk â *"Insufficient informationâ¦ 'Puppetmaster artifact contract' was mentioned but no context found"* â because the contract scaffolding leaked into the analysis subject, compounded by a contract line that *ordered* the model to fabricate a degraded-run risk whenever it found nothing. Other roles grounded on the code fine; redteam (last in the DAG, adversarial framing) tripped. Full suite **788** green (+4 tests).

- **Grounding boundary in every analyze contract.** All three `_structured_prompt` builders (Cursor, Codex â which Hermes reuses â and OpenAI) now share `_ARTIFACT_GROUNDING`: "Your analysis target is THIS repository's code and configuration â not these instructions, not this artifact contract, and not the run itself."
- **Honest-empty instead of fabricated-risk.** The old "if there are no concrete findings, return a risk explaining why the run is degraded" is replaced by `_ARTIFACT_EMPTY_GUIDANCE`: a genuinely empty role returns `{"artifacts":[]}` (still correctly detected as degraded by the adapter) and is told to never invent a finding/risk about the prompt, contract, or run. No more meta-noise masquerading as a real risk.
- **Sharper redteam role template.** `DEFAULT_WORKERS` redteam instruction now says to adversarially review the repository's code with concrete citations, never treat its own instructions/contract as the subject, and return an empty result on a small/sound codebase rather than inventing a weakness.
- The `Puppetmaster artifact contract` header is preserved so `with_report_contract` detection is unchanged.

## v0.9.62

**Hermes stress-test cleanup â provenance, hermetic effort-runs, named dirty paths, detectable MCP code-staleness.** Four low-severity quirks from the Hermes Ã Puppetmaster stress test, none blocking but each a real sharp edge. Full suite **784** green (+16 tests).

- **Artifact provenance is now correct (was always `adapter:cursor-sdk`).** The shared analyze parser hardcoded `adapter:cursor-sdk` as the evidence fallback, so a Hermes/Codex/OpenAI worker that emitted a finding/risk/decision without its own `evidence` was mislabeled as Cursor â you couldn't tell from an artifact which adapter produced it. `cursor_result_artifacts` / `cursor_artifact_from_item` / `cursor_degraded_artifact` now take an `adapter` parameter (default `cursor-sdk` for back-compat) and each caller passes its real name; the vendor-specific decision default (`"Recommended by Cursor SDK analysis."`) is now neutral.
- **Reasoning-effort runs are hermetic.** `hermes_reasoning_effort_env` symlinked every `~/.hermes` entry except `config.yaml`, so a worker's `sessions/` pointed at the user's real session store and any session it wrote landed in `~/.hermes/sessions/`. `sessions/` is no longer symlinked â the temp home gets its own throwaway dir, so effort-runs never touch personal state.
- **The clean-tree guard names the offending paths.** A blocked implement run reported `dirty_worktree` without listing what was dirty, so a stray `__pycache__/` read like a real failure. All four adapter guards (Cursor/Claude/Codex/Hermes) now append a named, truncated sample of the modified/untracked paths to the message via the shared `dirty_worktree_paths_note`.
- **A long-lived MCP server on pre-upgrade code is now detectable.** An in-place `pip install -U` bumps the installed version but can't reload the running stdio server, so it keeps serving old code until the user happens to restart it. The registry now compares each alive server's registered version against the installed package; `mcp status` / `mcp list` flag mismatches as `code_stale` / `old` with a restart hint. (Detection only â auto-killing a heartbeating server mid-call is left to the explicit `mcp cleanup --kill-stale`.)

## v0.9.61

**Fix: trailing-brace trailers no longer falsely degrade a good analyze run.** The shared analyze-result parser (`parse_cursor_artifact_payload`, used by the Hermes *and* Cursor analyze paths) sliced from the first `{`/`[` to the **last** `}`/`]`. When a worker emitted valid JSON followed by any brace-bearing trailer â a Hermes `-Q` `[session abc | 1,240 tokens | $0.003]` cost footer, a courtesy `Done {ok}`, or a second JSON blob â the slice over-reached into the trailer, `json.loads` raised, and the run was falsely marked `degraded` â `empty_or_unstructured_*_result`. This was the deterministic root cause of the intermittent "good work silently downgraded" nit (it only fired when the trailer happened to carry a brace). Full suite **768** green (+13 tests).

- **`_json_prefix_decode` (new candidate, pure addition).** A final fallback in the candidate loop: scans each `{`/`[` opener and lets `json.JSONDecoder().raw_decode` consume exactly one complete value, ignoring trailing junk. Tries every opener so a false opener in prose (`Use {x} then: {â¦realâ¦}`) still resolves to the real payload. Added *after* the existing `text` / `_strip_json_fence` / `_json_object_slice` candidates, so happy paths are untouched â no regression risk.
- **Guarded against over-correction.** Only structured containers (`dict`/`list`) count; a bare scalar after a brace or genuine unstructured prose (no parseable opener) still returns `None`, so real degrades aren't masked. A true-prose test row pins this.
- **Test matrix (13).** Clean JSON, session/cost footer, courtesy brace line, second JSON object, no-brace trailer, fenced JSON + footer, leading prose, CRLF, false-opener-then-JSON, genuine prose â `None`, prose with unparseable braces â `None`, plus end-to-end `cursor_result_artifacts` recovery through a trailer and zero-artifacts for prose.

## v0.9.60

**CodeGraph index-freshness detection + background self-heal.** A stale index was CodeGraph's worst failure mode: nothing re-read the repo after `codegraph index`, so once the working tree moved on (an agent edits files, a `git pull` lands commits) queries silently returned a view that no longer matched the code â the agent "couldn't find" code that plainly existed. PM now *knows* when its own index is behind and says so, instead of relying on the user knowing to run `repair-codegraph` / `codegraph sync`. Full suite **755** green (+12 tests).

- **`codegraph_freshness(cwd)` (new).** Cheap, never-raises drift probe. Git fast-path (`git status` enumerates only changed files; one `git log` settles the commit side) with a bounded filesystem fallback for non-git trees (file-count + wall-clock budget; runs out â `unknown`, never a false `fresh`). Returns a structured verdict: `fresh` / `stale` / `unknown` / `no_index` / `uninitialized`, with a changed-file sample and commits-since-index count. A 2s mtime tolerance keeps a freshly-built index from being flagged against its own inputs.
- **Loud surfacing where agents actually look.** `puppetmaster_codegraph_status` / `_search` / `_context` now attach an `index_freshness` block and fold a `STALE` warning into the result `hint`; injected worker prompts get the same warning appended; `doctor` reports the codegraph leg as `warn` when the index has drifted. The silent-wrong failure becomes visible at every entry point.
- **Background auto-sync (self-heal).** When a query/worker path sees a stale index, PM kicks a deduped, detached `codegraph index` re-sync (reusing the per-repo indexer lock, so it cleanly no-ops when an indexer is already running) â the *next* call gets fresh data without blocking this one. Per-repo cooldown prevents a herd of indexers; opt out with `PUPPETMASTER_CODEGRAPH_AUTOSYNC=0`.
- **`python -m puppetmaster codegraph freshness` (new CLI).** Scriptable freshness check â exit 1 when stale â so a pre-commit hook or CI step can gate on a drifted index.

## v0.9.59

**Fix: Hermes workers no longer inherit Puppetmaster's `PYTHONPATH` (cross-interpreter poisoning).** Hermes is the first Python-CLI adapter; the others spawn Node CLIs that ignore `PYTHONPATH`. The Hermes worker env was built with `inject_worker_cli_env`, which prepends this install's source root (the pyenv-3.9 site-packages) to `PYTHONPATH` â correct for `python -m puppetmaster codegraph` children, but poison for the foreign Hermes interpreter, which then imports the parent's stale `python-dotenv` and crashes with `load_dotenv() got an unexpected keyword argument 'override'`. Full suite **743** green (+2 tests).

- **`scrub_foreign_interpreter_env` (new, in `codegraph.py`).** Strips `PYTHONPATH`/`PYTHONHOME` from an env before it is handed to a non-Puppetmaster Python. Fixes the whole bug class: any future foreign-Python adapter gets the same treatment instead of re-discovering the clash.
- **`HermesAdapter._run_implement` / `_run_analyze` use the scrub** instead of `inject_worker_cli_env` â Hermes workers don't self-serve `python -m puppetmaster codegraph` from the parent's tree, so they never needed the injected source root. Node-based adapters (Cursor/Claude/Codex) are unchanged: they ignore `PYTHONPATH` and still get the CLI-resolving injection.
- Regression tests pin the helper's behavior and that both Hermes paths scrub (and never re-introduce `inject_worker_cli_env`).

## v0.9.58

**Coupling-aware delegation â stop fanning out a single feature into a swarm.** The invocation gate was steering *every* delegated task toward a "fan it out to a swarm" framing, even single implementations. Fanning out one tightly-coupled change makes parallel workers re-ingest the same context and stack commits that are unaware of each other â conflicts, rework, broken delivery, and zero net token savings. The gate now matches the verb to the task shape. Full suite **741** green (+4 tests).

- **Implementation intent routes to ONE implement worker, not the swarm default.** `infer_role_and_verb` previously matched only a narrow verb list (`refactor|implement|build|â¦`), so plain feature work ("add a CSV export endpoint", "create the webhook handler", "wire up retries") fell through to the read-only `*_swarm` default â the exact task-shape mismatch behind the collision reports. The implement pattern is broadened to catch ordinary feature/fix verbs and maps to `puppetmaster_start_implement` (a single worker in a clean worktree that yields one reviewable `PATCH`).
- **Verb-aware injected directive.** `DelegationDecision.directive()` is no longer one-size-fits-all: implement verbs are described as a single clean-worktree worker ("not a fan-out swarm; parallel editors stack commits that are unaware of each other"), CodeGraph verbs as a structural lookup, and only genuinely read-only analysis keeps the swarm framing. The implement directive explicitly reserves swarms for the explore/review/audit passes *around* the feature.
- **Trivial carve-out hardened against the broadening.** An explicit trivial signal ("add a comment", "fix a typo", rename, one-line/single-file) now stays inline regardless of the role-inflated capability score, so widening implement detection never starts delegating routine one-liners (the fastest way to train users to disable the gate).
- **Guidance follows the code.** `AGENTS.md` gains a "match the verb to the task shape" section: single feature â single implement worker; independent slices â fan out split by non-overlapping files; broad investigation â read-only swarm. It also states the honest positioning â Puppetmaster wins on mixed workloads, trivial-heavy batches, long-context horizons, and zero-token artifact recall, and output-compression tools (e.g. RTK) are **additive**, not competitors.

## v0.9.57

**Reasoning-effort routing for Hermes + two frontier models on your own keys.** Hermes lets you dial each model's reasoning depth (`minimal`â`xhigh`); the router now treats `(model Ã effort)` as a first-class cost/capability dimension, so a hard task can land on a high-effort mid-tier model instead of paying frontier prices. Full suite **737** green (+6 tests).

- **`HermesAdapter` honors `payload.reasoning_effort`.** Hermes has no `hermes chat` effort flag â the headless source of truth is `agent.reasoning_effort` in the loaded `config.yaml` (read at every CLI startup). The adapter applies per-task effort via an **ephemeral `HERMES_HOME`** that symlinks the real home (preserving `auth.json`, `.env`, sessions, and MCP servers verbatim) and overrides only `config.yaml` with the chosen level. No mutation of the user's `~/.hermes`, so parallel swarm workers can run at different efforts safely; the temp home is torn down after the run. Degrades to the default effort when the level is empty/invalid, PyYAML is absent, or the home can't be read â a routing knob never fails a worker.
- **`models set <id> effort=<level>` and the setup wizard now support `hermes`** (`minimal`/`low`/`medium`/`high`/`xhigh`), alongside the existing `openai`/`codex` support. Effort is stamped as `payload_defaults.reasoning_effort` with an `effort:<level>` tag and an output-token-cost multiplier so estimates stay honest (high effort â 2Ã output burn). The wizard's effort-variant builder now **merges** onto the base entry's defaults instead of replacing them, so Hermes' adapter-critical `provider` survives a variant (also benefits any future provider-bearing model).
- **Frontier models added to the curated Hermes catalog:** `gpt-5.5` (cap 96, OpenAI) and `claude-opus-4-8` (cap 99, Anthropic) â so `models discover --source hermes` seeds a full frontier suite on your own API keys, and they survive a registry reset.

## v0.9.56

**Hermes joins the model router â credential-aware, so `auto_route` can pick Hermes the moment setup finishes without ever landing on a provider you can't call.** v0.9.53 made Hermes a routable worker and shipped a curated catalog; v0.9.55 wired the host MCP. This closes the last gap: the curated Hermes models are now *seeded into the router registry* during `setup`, filtered to the providers you actually have credentials for. Full suite **731** green (+9 tests).

- **Per-provider credential detection.** New `available_hermes_providers()` resolves which Hermes providers (`gemini`/`anthropic`/`openai-api`) are callable â reading process env, `~/.hermes/.env`, and OAuth state in `~/.hermes/auth.json` (so a `hermes login` provider counts too). `GOOGLE_API_KEY` or `GEMINI_API_KEY` satisfies `gemini`. The existing `hermes_credentials_available()` is refactored onto the same shared key-detection helper (behavior unchanged).
- **Credential-filtered seeding (no dead routes).** `curated_to_specs` / `merge_curated_into_registry` take an optional `allowed_providers` filter; a curated entry whose `payload_defaults.provider` lacks a credential is skipped and reported under `skipped` (with its provider), so a missing key surfaces as an actionable line instead of a model the router would route to and then fail on. `allowed_providers=None` is the default and preserves every existing caller byte-for-byte.
- **Wizard auto-seeds on enable.** `setup` step 7 (now "install-hermes-mcp + router registry") seeds the credential-backed Hermes models into `models.json` right after the MCP install, prints `added`/`refreshed`/`skipped`, and â when no provider credential is found â tells you exactly how to fix it (`add a key, re-run models discover --source hermes --write`). Best-effort: registry seeding never aborts the wizard.
- **`models discover` is credential-aware for Hermes.** `--source hermes` now seeds only callable models (filtered + `skipped` reporting), and `--source all` folds Hermes in **only when the `hermes` CLI is actually present** â so users who don't run Hermes don't get `hermes/*` entries injected just because they happen to have an `OPENAI_API_KEY` set.

## v0.9.55

**`puppetmaster install-hermes-mcp` â turnkey host wiring so Hermes can orchestrate Puppetmaster.** v0.9.53 made Hermes a routable *worker*; this closes the other direction (Hermes-on-top), registering Puppetmaster's MCP server into Hermes for parity with `install-cursor-mcp` / `install-codex-mcp` / `install-claude-mcp`. Verified end-to-end: Hermes lists `puppetmaster â enabled` from the config we write. Full suite **722** green (+10 tests).

- **`install-hermes-mcp` (idempotent, schema-correct).** Unlike Codex/Claude, `hermes mcp add` is discovery-first and drops into an interactive tool-selection checklist that can't run headlessly â so the installer edits the `mcp_servers.puppetmaster` block in the `config.yaml` Hermes owns directly (the same direct-write approach `install-cursor-mcp` uses for `mcp.json`), honoring `$HERMES_HOME`. It preserves every other server/section and any user-set `env` / `tools` / `timeout` keys on the entry, runs the same MCP `tools/list` handshake smoke test before writing (refuses to register a broken launch command), and reports `unchanged` on a match. `--force`, `--dry-run`, `--skip-handshake`, `--path` mirror the sibling installers; a matching `uninstall_hermes_mcp` is wired into `puppetmaster uninstall`, and `setup` gains a gated Hermes step.
- **Zero-dependency contract intact.** Editing Hermes' YAML needs PyYAML, so the installer imports it lazily and prints an actionable hint (`pip install puppetmaster-ai[hermes]`) when it's absent â the core package still declares no runtime dependencies. PyYAML is declared only in the new optional `[hermes]` extra.
- **Rules already flow for free; hooks deliberately deferred.** Hermes auto-injects `AGENTS.md` on every session, so the Puppetmaster directive `install-rules` already writes reaches Hermes today â no Hermes-specific rules target needed. A Hermes hooks target is intentionally *not* shipped: Hermes hooks are shell-script hooks gated by a first-use consent allowlist (`shell-hooks-allowlist.json`), and auto-installing one would subvert that security boundary by design. MCP + AGENTS.md is the established parity bar for a non-Cursor/Claude platform (Codex has no hooks target either).

## v0.9.54

**Docs: README polish + a visual setup guide.** No code changes â refreshes the project page on GitHub and PyPI.

- Adds a one-glance setup graphic (install once, wire your platform, verify) to the README, hosted via an absolute raw-GitHub URL so it renders identically on GitHub and PyPI.
- Tightens the Install section: condensed the dense auto-invocation paragraph to its essentials and pointed the detail at the existing [Auto-invocation](https://github.com/professorpalmer/Puppetmaster#auto-invocation) section.

## v0.9.53

**NousResearch Hermes is now a first-class Puppetmaster platform â analyze + full-edit implement across Gemini, Anthropic, and OpenAI â with hermetic worker isolation.** The Hermes CLI (`hermes chat`) joins Cursor / Claude Code / Codex as a routable adapter, verified end-to-end across all three providers for both modes. Full suite **712** green (+10 tests).

- **`HermesAdapter` (analyze + implement).** Shells out to `hermes chat` headlessly. Two Hermes quirks are handled at the root: it kills its own process group on exit (every run uses `start_new_session=True` so teardown can't reach the orchestrator), and it returns unreliable exit codes (implement success is read from the git diff and emitted as a `PATCH` artifact; analyze success is parsed from the structured stdout). Failure classification maps provider errors â including `HTTP 404: model` â `model_unavailable` â to actionable reasons.
- **Hermetic worker isolation (the correctness fix).** Hermes leaks state across sessions two ways: it injects stored **memory** into the system prompt, and the **`session_search`** tool lets a worker read prior sessions (observed: a worker recalled an unrelated earlier session's secret). Workers now run with `--ignore-rules` (suppresses memory injection + the memory tool) **and** default toolsets that exclude `memory`/`session_search` (`file,terminal,code_execution,web,vision` for implement; `file,web,vision` for analyze). A forced cross-session recall now returns `UNKNOWN`. Power users can opt back in with `--use-hermes-rules` / a custom `--toolsets`.
- **First-class platform wiring.** Added to the platform lock's known adapters, the MCP implement priority + command builder (`puppetmaster_start_implement` can target `adapter="hermes"`), a `puppetmaster hermes` CLI subcommand (`--mode implement|analyze`, `--provider`, `--model`, `--max-turns`, `--toolsets`, â¦), and `doctor`/`adapter_status` configured-detection (CLI on PATH + a reachable provider credential).
- **Auto-routing across providers.** A curated, API-billed Hermes catalog (gemini-2.5-flash/pro, claude-sonnet-4-5, gpt-5) stamps the required `provider` via `payload_defaults`, so the router picks the cheapest sufficient model *and* the worker reaches the right credential/wire protocol (a bare model name would otherwise route to unconfigured OpenRouter). Seed it with `python -m puppetmaster models discover --source hermes --write`.
- **Upstream fix in flight.** The OpenAI Responses-vs-Chat-Completions mismatch (GPT-4.1/4o failing on the direct `api.openai.com` Responses path) is fixed in [NousResearch/hermes-agent#47820](https://github.com/NousResearch/hermes-agent/pull/47820) rather than worked around with a non-portable local config.

## v0.9.52

**Community PR batch: Codex MCP credential inheritance, read-only generated swarms, throttled worker heartbeats, compact `status`, and a cross-project dashboard â each validated end-to-end before merge.** Five external contributions (four from @kbentonferguson, one from @jwellman80) reviewed under hard scrutiny, integrated with authorship preserved, and hardened with follow-up fixes/tests where they had gaps. Full suite **702** green (+19 tests).

- **Codex MCP credential inheritance is explicit and secret-safe (#10).** `install-codex-mcp` gains `--env`, `--inherit-env`, `--env-file`, `--map-env`, and `--force-env`: users opt specific provider variables into the MCP server environment instead of depending on whatever the host launched with. Secret-like values and env-file contents go through a managed Python wrapper backed by a private `0600` JSON env file, so raw credentials never land in Codex TOML, installer logs, or output; existing env keys are preserved unless `--force-env`. Codex billing detection now reads `$CODEX_HOME/auth.json` before `~/.codex/auth.json`, and `doctor --json` surfaces credential-env visibility and billing-source evidence without printing values. **Follow-up fix:** the PR also tightened `adapter_status` to gate Codex availability on billing health, which would have demoted an `OPENAI_API_KEY`-only setup to "unconfigured." Availability and billing are now decoupled â the CLI plus *any* credential signal marks Codex usable, while the `billing:codex` check reports the account context independently (non-regressive superset of prior behavior, pinned by a regression test). The whole env-inheritance path is opt-in: with no env flags the install is byte-for-byte the previous behavior, no wrapper file created.
- **Generated MCP swarms stay read-only when routed to an edit-capable adapter (#11/#12).** Generated analysis swarms now carry `read_only`/`sandbox: "read-only"`/`dangerously_bypass_approvals_and_sandbox: false` through their task payload, so when auto-routing lands on Codex the worker reviews the caller's dirty diff on the adapter's read-only path instead of tripping the full-edit clean-tree guard. Implement/edit paths (`mode=implement`) still require a clean tree. Defense in depth: classification skips the guard *and* the adapter physically can't write.
- **Worker heartbeat noise throttled without weakening lease safety (#11).** Lease renewal / heartbeat moved off the hot `poll_seconds=0.1` loop to a dedicated cadence (default 2s, capped at `lease/3` so short leases still get â¥3 renewals before expiry); `--heartbeat-seconds` is explicit, with non-default `--poll-seconds` honored as the compatibility fallback. Inline worker mode now scopes `PUPPETMASTER_STATE_DIR` to the owning store root so adapter sidecar logs land under the correct project state dir.
- **Compact `status` for prompt-heavy jobs (#13).** `status --compact` (and the MCP `puppetmaster_status` tool's `compact` arg) omits high-churn prompt/goal/instruction bodies and replaces them with deterministic `chars` + `sha256` refs, so identity is still comparable without paying the context cost. Default output is unchanged. Measured **97.4%** reduction on a prompt-heavy job (149,644 â 3,886 bytes) in end-to-end validation.
- **Dashboard `--all-projects` for a single cross-project view (#14).** A new `--all-projects` switch aggregates jobs from every Puppetmaster project state dir on the machine, labeling each row with the digest-stripped project slug; cross-project deep-links resolve via `find_state_dir_for_job`. The existing job-id traversal guard still rejects bad ids with `400` before any path join, and the server stays loopback-only unless `--allow-external`. **Follow-ups:** added the cross-project aggregation test the PR was missing, and wired `--all-projects` through the MCP `puppetmaster_dashboard` tool for CLI parity.

## v0.9.51

**Routing and fallback now gate on whether an adapter can *actually run*, not just whether it's enabled â plus Bedrock-aware Claude Code model IDs.** Field report (Rishi): a worker tried Cursor-style Claude IDs (`claude-opus-4-8`) that Bedrock rejected as invalid, then fell back to a Codex that wasn't installed and died. Two independent root causes, both fixed at the root with defense in depth. Full suite **683** green (+11 tests).

- **Fallback no longer cascades into an uninstalled CLI.** All three reroute paths already gated on the platform lock *and* billing health â but a stale `~/.codex/auth.json` / `~/.claude.json` keeps an adapter reading billing-*healthy* long after its CLI binary is gone, so billing-healthy â  runnable. A new single-source `preflight.adapter_cli_present` resolves the adapter's real binary on PATH (honoring `CLAUDE_CODE_COMMAND` / `CODEX_COMMAND`); CLI-less adapters (Cursor's bundled SDK runner, OpenAI's HTTP path) stay "present" since their readiness is purely a credentials question. Reroute now skips an adapter whose binary isn't there and leaves the task cleanly FAILED instead of dispatching a doomed worker.
- **The router won't first-pick a model it can't launch either.** After registry reconciliation, `_route_specs` drops CLI-missing adapters â with a strict **never-fail-closed** guard: if that would empty the registry (e.g. CI with no CLIs at all), it keeps the registry intact and lets dispatch/fallback surface the precise error. Emits `router.adapter_cli_missing` for the audit trail.
- **Claude Code on Bedrock gets a real model id or a precise error â never an invalid one.** The `claude` CLI on Bedrock accepts only inference-profile IDs / ARNs (`us.anthropic.claude-opus-4-1-20250805-v1:0`), never the registry's short `claude-opus-4-8`. `resolve_claude_code_model` is now Bedrock-aware: off Bedrock, unchanged; on Bedrock, precedence is an explicit override (`ANTHROPIC_MODEL` / `payload.bedrock_model`) â an already-Bedrock-shaped request â **omit `--model`** so the CLI uses its configured default, with a clear, actionable note (rather than forwarding a short name Bedrock will reject). No region-specific ARNs are guessed.
- **Setup detection unchanged â already correct.** `setup` already auto-detects and pre-selects only genuinely usable platforms (CLI resolvable, `CURSOR_API_KEY` + SDK, `OPENAI_API_KEY`); the new runtime gating is the defense-in-depth that also protects zero-config users who never run `setup`.

## v0.9.50

**Setup honors the platform lock, real Cursor-SDK token metering, a fixed Windows `doctor` probe, and CodeGraph that reaches every agentic harness.** A batch of field-reported rough edges (Pawel's setup/`doctor` notes plus a large parallel-swarm test) resolved end-to-end. Full suite **672** green; the token fix verified against a live Cursor composer run.

- **Setup no longer installs Cursor when Cursor isn't selected.** The step-2 platform lock is now the single source of truth across the whole wizard, not just the SDK bootstrap. `install_rules` and `install_hooks` gained an optional `enabled_adapters` filter (default `None` = unfiltered, so standalone `install-rules`/`install-hooks` are unchanged), and steps 4/7/8 thread the locked set through. A Claude-only machine now gets Claude hooks/rules + the cross-tool `AGENTS.md`, with Cursor cleanly skipped and a "skipped â disabled by the platform lock" line instead of silent always-on installs.
- **`doctor` no longer surfaces a misleading `npm â WinError 2` on Windows.** `subprocess(shell=False)` can't launch the `npm.cmd` shim that `shutil.which` finds via PATHEXT (CreateProcess only runs real binaries), so probing bare `npm` raised `FileNotFoundError`. A new `_resolve_probe_command` routes `.cmd`/`.bat` shims through `%COMSPEC% /c`. Actually fixed, not a "harmless quirk."
- **CodeGraph is impossible to miss (and to misinstall) in `doctor`.** Both messages now name it as the shared repo-intelligence layer, give the exact Node/npm command (`npm install -g @colbymchenry/codegraph`), explicitly warn against the unrelated `pip install codegraph`, and point init at `python -m puppetmaster codegraph init --index`.
- **Cursor-SDK token accounting is real now, not a ~500Ã undercount.** `Agent.prompt()`'s `RunResult` carries no usage, so the runner always read `null` and the Python side fell back to a `char/4` estimate that made tokens useless as a cost axis. The runner now drives `Agent.create` + `agent.send({ onDelta })` and accumulates measured input/output/cache tokens off the streaming `turn-ended` delta (verified live: a trivial prompt reports ~10.9k input tokens, not ~20). Cache read/write tokens are preserved for the cost axis; a runtime that reports no usage still falls back to a clearly-labeled estimate (`tokens_estimated: true`) rather than a fake-measured zero.
- **CodeGraph CLI resolves to the current tree in every agentic harness.** Only the Cursor adapter wrapped its worker env with `inject_worker_cli_env` (source root â `PYTHONPATH`); Codex and Claude omitted it, so on a host with a stale pip `puppetmaster` their workers hit `unknown command` on `python -m puppetmaster codegraph` and fell back to grep â defeating the CodeGraph-first directive in their own prompts. Both now match Cursor, with a regression test pinning the invariant across all three harnesses.

## v0.9.49

**Fix: v0.9.48's CodeGraph auto-provisioning could hang the MCP server on any plain-Node host â `doctor` (and every per-worker adapter) synchronously triggered a global `npm install -g` and blocked.** v0.9.48 added the npx leg to `codegraph_available()`, so on a host with Node but no `codegraph` shim and no Cursor (i.e. most non-Cursor users â and the CI runners), the cheap "is CodeGraph ready?" probe started returning **true**. That probe gates hot paths: `doctor` then ran `codegraph status` â `run_codegraph_cli` â `ensure_codegraph_provisioned()` â a blocking `npm install -g @colbymchenry/codegraph` (up to 300s) on the request thread. Caught by red CI on the v0.9.48 `main` lane â `test_parallel_doctor_calls_do_not_kill_mcp_server` failed `windows-latest` with `handshake never returned` (the doctor reply never came back because it was stuck installing), reproducing twice. Full suite **659** green (+1 regression test).

- **`codegraph_available()` is a cheap, no-network probe again.** It counts only what resolves instantly â the `codegraph` shim on PATH or Cursor's bundled Node + installed package â and never the npx leg. npx "availability" means *Node exists*, not that CodeGraph is warm; treating it as ready is what dragged health checks and adapters into a cold install. Restores v0.9.47's fast-skip on non-Cursor hosts.
- **The npx fallback + provisioning now live behind the explicit-command gate only.** `run_codegraph_cli()` gates on `ensure_codegraph_provisioned()`'s return (False only when there's literally no Node), so an *explicit* `puppetmaster codegraph status/search/context` still bootstraps via npx on any Node host â Victor's v0.9.48 win is preserved â while `doctor`, prompt-injection, and per-worker context never pay a provisioning cost.
- **Regression test.** `test_codegraph_available_is_cheap_and_never_provisions` asserts the probe reports not-ready on an npx-only host **and** shells out to nothing (`subprocess.run` asserted uncalled), pinning the invariant that broke.

## v0.9.48

**Fix: CodeGraph is now auto-provisioned on any host with Node â it stops giving up with "codegraph CLI not on PATH" the moment a global shim and Cursor's bundled Node are both absent (field report: Victor on Codex, `IdeaProjects/ff-data-engineering`, no Cursor + no global install â CodeGraph unreachable).** Previously the resolver had exactly two legs (global `codegraph` shim, or Cursor's bundled Node), so a non-Cursor host without the manual `npm install -g` got a hard `ok: false`. Now there's a universal third leg and a one-time provisioner, so the only remaining floor is "no Node at all" â which a Node CLI genuinely cannot cross. Full suite **658** green (+4 tests); verified end-to-end by masking the global shim off PATH and running `python -m puppetmaster codegraph status` through the npx fallback.

- **Universal `npx` fallback.** When neither the shim nor Cursor's Node resolves, CodeGraph runs via `npx -y @colbymchenry/codegraph` â zero manual setup on any machine with Node. Because the package's native `better-sqlite3` is built and run under the *same* (system) Node, the ABI matches, so this path never falls back to slow WASM SQLite (that only happens when crossing Node runtimes). Opt out with `PUPPETMASTER_CODEGRAPH_NO_NPX=1`.
- **One-time provisioning on first use.** `ensure_codegraph_provisioned()` runs once before the first timed CLI call so it doesn't race a cold npx download/native build against a tight timeout. It prefers a persistent global install (`npm install -g @colbymchenry/codegraph` â a real shim on PATH, no per-call npx overhead, this session and every session after); if that can't run or doesn't land on PATH, it warms the npx cache instead. Best-effort and fail-open at every step. Opt out of the global install with `PUPPETMASTER_CODEGRAPH_NO_GLOBAL_INSTALL=1`; tune the bootstrap ceiling with `PUPPETMASTER_CODEGRAPH_PROVISION_TIMEOUT_SECONDS` (default 300).
- **Honest floor + clearer hint.** The passive prompt-injection path stays non-blocking (no provisioning stall on worker dispatch â it still degrades to "no context" gracefully). The only `ok: false` left is a host with no Node, and the hint now says exactly that: install Node 18+, and that Puppetmaster auto-provisions the CLI once Node is present.

## v0.9.47

**Fix: the MCP server no longer self-reaps on a false orphan signal under Codex â the root cause of Victor's recurring "Transport closed."** The input-staleness watcher treated `os.getppid() == 1` as "my host died, reap me" **unconditionally**, even on Codex where idle-reaping is deliberately off. But `ppid == 1` only means the *immediate* parent exited: when a host spawns the server through an intermediate that exits, the server reparents to `launchd` **while the real owner (Codex) is alive and still holding the stdio pipe** â and then kills itself. Codex sees stdin EOF and reports "Transport closed"; Cursor masks the same reap by transparently respawning, which is exactly why Codex was "the only outlier." Reproduced deterministically (grandchild reparented to init + Codex handshake + owner alive holding the pipe â server self-reaps: `reason=sigint_clean_shutdown`), then fixed and re-verified to stay alive. Validated by driving real `codex exec` (codex-cli 0.134.0) against the MCP â doctor, a `start_codex` worker (completed, 2 artifacts), and a 5-call sustained run all clean, no transport drop. Full suite **654** green (+1 regression, 1 stale test flipped).

- **Parent-death reaping is host-gated, like idle-staleness.** The authoritative owner-death signal for a stdio server is **stdin EOF** â the host holds the write end, so when it dies the pipe closes and the main loop exits cleanly on every host, no watcher needed. The `ppid == 1` heuristic now only fires on hosts that transparently respawn a reaped server (Cursor, or an explicit `PUPPETMASTER_MCP_INPUT_STALE_FORCED`), where a wrong reap costs nothing. On Codex/Claude Code a leaked-but-alive server is far cheaper than a false "Transport closed."
- **Live handshake override closes the env-leak hole.** The reap gate freezes at startup from env, but Codex scrubs `CODEX_*` from the server env, so a Codex session launched from a Cursor terminal leaks `CURSOR_*` and is misread as a respawn host. Once the `initialize` handshake reveals a Codex client (`_client_is_codex()`), the server never self-reaps regardless of the startup env guess.
- **Known limits.** This fixes the reproducible transport drop; it does not address the separate "review worker stalled with no output" report (could not reproduce â a Codex worker completes normally and a keyless Cursor worker fast-fails with `preflight_blocked`, not a stall). If that recurs it needs the exact verb and the job's `stderr_path` to trace.

## v0.9.46

**Fix: the auto-invocation hook no longer wedges native tooling â it stops hard-denying the built-in `Task`/`Agent` tool and goes fully silent when no Puppetmaster MCP server is reachable (field reports: Victor on Codex, and a Cursor session, both blocked from delegating to native subagents while the swarm verbs weren't connected).** The pre-tool hook denied every `Task`/`Agent` call and redirected to `puppetmaster_start_*swarm` â but when those MCP tools aren't connected the turn is wedged (native tool blocked, suggested verb uninvokable), and the blanket deny also broke the native subagents Puppetmaster explicitly does **not** replace (`browser-use`, `ci-investigator`, `cursor-guide`, `best-of-n-runner`). Verified end-to-end across cursor/claude/codex hosts; full suite **653** green.

- **Native `Task`/`Agent` is never hard-denied.** Steering toward a swarm stays at the non-blocking prompt-submit layer (inject a directive, never block the tool). The hook payload can't tell a swarm-worthy fan-out from a browser-use run, so blocking the agent tool was both a wedge and an over-reach.
- **No live MCP server â the hook is a complete no-op.** New availability probe reads the per-user MCP server registry; with nothing alive there's nothing to redirect to, so the hook allows every native tool and injects no directive (it never nudges toward a verb the agent can't call). Fails closed to "allow" on any error. `PUPPETMASTER_HOOK_ASSUME_TOOLS=1/0` overrides the probe.
- **The lone remaining redirect is recoverable.** A genuinely recursive/repo-wide *shell* search (`rg -r`, `grep -R`, `find -name`) is still steered to CodeGraph (only when a server is alive), and the deny now names the CLI fallback (`python -m puppetmaster codegraph search '<query>'`) so it's never a dead-end even if the MCP transport is down. Read-only shell (`git log`, `ls`, `cat`) and narrow `grep pattern file` stay allowed as before.
- **Known limits.** The registry probe can't detect a "server process alive but the host's MCP transport silently dropped" state; since the agent-tool deny is gone, the only thing that can fire there is the recursive-shell redirect, which now points at the CLI. The kill switch (`PUPPETMASTER_AUTO_INVOKE_DISABLED=1`) still disables the whole gate.

## v0.9.44

**CI/test reliability: green the macOS release lane â no product behavior change from v0.9.43.** The v0.9.43 *tag* CI went red on `macos-latest` only (the same commit was green on `main`): `test_input_staleness_watcher_resets_when_message_arrives` failed on `self.assertFalse(triggered.wait(timeout=0.1))`, and a rerun reproduced it â so it's environmental, not a rare flake. By construction that test uses `stale_after=0.2s` with a fresh inbound mark, so the idle-staleness path *mathematically cannot* fire inside the 0.1s window; the only other trigger is the watcher's parent-death reap (`os.getppid() == 1`), and loaded macOS GitHub runners transiently reparent a test process to `launchd`. That orthogonal orphan signal was leaking into three idle-focused watcher tests. Full suite **647** green.

- **Idle-staleness tests pin off the parent-death reap.** All three `_InputStalenessWatcher` idle tests now patch `_parent_is_dead -> False`, so each exercises only the idle-staleness guarantee it claims. Parent-death keeps its own dedicated test (which patches it `True`), so coverage is unchanged.
- **Product code untouched.** `mcp_server.py` and every shipping module are byte-identical to v0.9.43; the Codex auto-detach fix from v0.9.43 stands. This release exists solely to carry the test de-flake on a green release tag.

## v0.9.43

**Fix: synchronous worker verbs are now Codex-safe â they auto-detach to a `job_id` instead of blocking past Codex's hard tool timeout (investigation: Victor's recurring "Transport closed" on Codex).** Driving real Codex (codex-cli 0.134.0) against the MCP with full `rmcp=trace` exonerated the prime suspects with receipts: the idle keepalive's `notifications/message` frames are parsed and accepted by rmcp (7 frames over 45s, zero errors), the `2024-11-05` handshake is accepted, and a per-tool timeout firing mid-call does **not** drop the transport (the next call succeeds). The one real Codex gap: Codex enforces a hard `tool_timeout_sec` and sends **no `progressToken`**, so our progress keepalive can never extend it â any synchronous worker verb (cursor/claude/codex/openai reviewÂ·planÂ·implement) that runs past the budget gets cancelled and a healthy job reads as failed. Full suite **647** green (+8 focused tests); fix live-verified end-to-end against real Codex.

- **`run_worker_cli` auto-detaches on hard-timeout hosts.** The four blocking worker verbs (`puppetmaster_cursor_review`/`_cursor_plan`/`_cursor_implement`, `_claude_implement`, `_codex`, `_openai`) now route through a wrapper that, under a Codex host, starts the same worker asynchronously and returns its `job_id` immediately with poll guidance (`puppetmaster_await_job`/`status`/`show`) â the only delivery Codex can actually complete. Work and artifacts are identical; only inline-blocking becomes poll-for-result. Cursor and Claude Code (no hard cap) keep the inline behavior unchanged.
- **Host detected from the `initialize` handshake, not env.** Codex spawns the MCP server with a scrubbed environment (no `CODEX_*` vars), so env sniffing misses it â verified empirically. We now capture `clientInfo` at `initialize` (Codex sends `name: "codex-mcp-client"`, `title: "Codex"`) and key off that, falling back to `CODEX_*` env markers only when the handshake identity is unknown. A known non-Codex client is never misread from stray env vars.
- **Escape hatches.** `PUPPETMASTER_MCP_SYNC_AUTODETACH=0` keeps verbs blocking inline (for users who raised Codex's `tool_timeout_sec` high enough to wait out a run); a per-call `autodetach` boolean overrides both directions.
- **Known limits.** This does not change Victor's root cause if his drop is environmental (still-alpha codex-cli, or a server that can't import puppetmaster from his cwd) â those need his `codex --version` / `python -m puppetmaster mcp list` output. It hardens the one reproducible Codex-specific failure mode found. Claude Code is treated as non-hard-timeout (no field-proven hard cap); revisit if that changes.

## v0.9.42

**Fix: "Cursor SDK not found" on machines where it was installed and working (field report: Zane, with a valid `@cursor/sdk` at `site-packages/puppetmaster/node_modules`).** The diagnostics probe checked exactly one directory level (`parent.parent` of the package â `site-packages/node_modules`), but `cursor_sdk_runner.mjs` resolves the SDK with Node's upward `node_modules` walk, whose *first* hop is the package dir itself. Result: runtime worked, diagnostics reported the SDK missing, detection/setup disagreed with reality. Our dev tree masked the bug because the repo root happens to have `node_modules` at the one level the old probe checked. Full suite **640** green (+1 regression test on the exact reported layout); `ruff` clean; probe live-verified.

- **Probe mirrors Node's resolution.** `_find_cursor_sdk_install` now walks `node_modules/@cursor/sdk` from the package directory up through every ancestor â same algorithm the runner uses â plus the workspace root and `PUPPETMASTER_HOME` as before. Diagnostics and runtime can no longer disagree about where the SDK lives.
- **Doctor advice un-staled.** The cursor-sdk warning said "run `npm install` in the Puppetmaster package dir" â pre-v0.9.39 advice that points pipx users into a venv they shouldn't touch. It now says what works: "run `puppetmaster install-cursor-mcp` to bootstrap @cursor/sdk (needs Node/npm)".
- **Known limits.** The probe checks directory existence, not SDK integrity â a corrupt or half-installed package still reads as present; the preflight generation check remains the runtime truth.

## v0.9.41

**Fix: implement workers no longer look "degraded" after doing the job â the final report now becomes durable artifacts (field report: the v0.9.40 CI fix itself, where a cursor implement worker shipped the right patch and correct diagnosis but the job read "Findings: None").** The cursor implement path never asked for a report and never parsed the agent's final message; Claude's path had the same gap; Codex labeled every prose-reporting write run a degraded RISK. Full suite **639** green (+9 focused tests); `ruff check` clean on touched files.

- **Reporting contract in implement prompts.** Cursor's implement wrapper and Claude worker prompts now end with a contract: close your final message with what changed, files touched, and what you ran to verify. Prompts that already carry the structured JSON artifact contract (swarm review/plan roles) are left alone â no conflicting instructions.
- **Final message parsed into artifacts, with a prose fallback.** `implement_report_artifacts` first tries the structured JSON contract (typed findings/decisions/risks, same parser as analyze mode); anything else is preserved verbatim as a FINDING (`claim` = report headline, `payload.report` = full text, evidence `report:final-message`). Cursor implement, Claude runs, and write-capable Codex runs all route through it on success. Quality verdicts flip from "degraded" to "ok" organically because a substantive artifact now exists.
- **Codex prose semantics split by capability.** A workspace-write/bypass Codex run that reports in prose passes with a report FINDING; read-only (review-style) runs keep the strict degraded-RISK semantics â their whole contract is structured findings.
- **CLI surfaces the report.** `puppetmaster cursor --implement` (and every edit-mode run) prints a `report:` headline after the outcome line, plus the `puppetmaster artifacts <job_id>` pointer to the full report.
- **Known limits.** Reports are capped at 20k chars (tail-biased) inside the FINDING; the full transcript stays in the stdout sidecar. Failed runs (non-zero exit) intentionally emit no report finding â output from a crashed agent isn't a report. The OpenAI adapter's analyze-only degraded semantics are unchanged.

## v0.9.40

**Fix: green CI on Windows runners (the v0.9.39 npm bootstrap built a backslash path the test rightly rejected) plus a timing flake on macOS runners.** Two distinct failures were red on `main`: `test (windows-latest, 3.12)` since v0.9.39, and an intermittent keepalive flake that even hit a README-only commit. Diagnosed from the actual Actions logs, not local guessing â the local macOS suite was green the whole time.

- **Windows: `ensure_cursor_sdk` now passes npm a forward-slash prefix.** `str(Path)` stringifies to backslashes on Windows (`\fake\site-packages`), which both failed the exact-command test and risks Git-Bash-style mangling in the field â the same bug class as the v0.9.34 hook-path fix. `as_posix()` is correct on every platform; npm accepts forward slashes everywhere.
- **Flake: `test_keepalive_emits_progress_only_with_token` polls instead of sleeping.** A fixed 0.12s window assumed the keepalive thread got scheduled promptly; loaded CI runners starved it past the window (observed: `'notifications/message' not found in set()` on a docs-only commit). The test now polls up to 5s for the frames it asserts on â deterministic on slow runners, still fast (~0.05s) locally.
- **Known limits.** The Windows fix is verified by the platform-exact unit test on CI, not by a live `npm install` on a Windows machine. The flake fix removes the observed starvation mode; other timing-sensitive tests in the suite were not audited in this pass.

## v0.9.39

**Fix: PyPI installs never had the Cursor SDK â setup now bootstraps `@cursor/sdk` via npm (field report: our own demo recording showed "cursor (not detected on this machine)" on a Cursor machine).** Wheels can't ship `node_modules`, so every pip/pipx install landed without the SDK that `cursor_sdk_runner.mjs` resolves at runtime: platform detection read cursor as absent and the cursor adapter itself couldn't run. Dev-tree installs masked this for months because the repo has `node_modules` sitting next to the package. Full suite **630** green (+7 focused tests); `ruff check puppetmaster/` clean; verified end to end on a fresh wheel venv â detection True pre-bootstrap, `install-cursor-mcp` npm-fetches the SDK into site-packages, Node resolves it from the runner's directory, MCP handshake 42 tools, `setup` shows `[on ] cursor` unannotated.

- **`ensure_cursor_sdk` bootstrap.** `install-cursor-mcp` (and `setup` step 4, when the platform lock enables cursor) now runs `npm install @cursor/sdk --prefix <package dir>` when the SDK is missing â the same directory Node's resolution walks up to from the runner script, so diagnostics and runtime agree afterward. Idempotent (`unchanged` when resolvable), honest when blocked (`skipped` with remediation when npm is absent, `error` with npm's last line on failure).
- **Detection counts a bootstrappable SDK.** `_detected_platforms` no longer demands the SDK be pre-installed: cursor is detected when `CURSOR_API_KEY` is set and either the SDK resolves *or* npm is available to fetch it â so first-run setup doesn't lock cursor off one step before the bootstrap that would fix it.
- **Step 1 stops overclaiming.** The billing probe printed "Cursor SDK authenticated" while only checking an env var â directly contradicting step 2's "not detected" in the same run. It now says what it verified: "CURSOR_API_KEY is set; work bills against the Cursor plan."
- **Known limits.** The bootstrap needs Node/npm on PATH â without it, cursor is honestly not detected and the skip message says what to install. npm fetches over the network at setup time (one-time, ~5s); air-gapped machines must vendor `node_modules` manually next to the installed package. Detection still does not validate the API key itself â doctor's billing checks remain the auth truth.

## v0.9.38

**Docs: the PyPI/README tagline now credits AWS Bedrock as a Claude Code billing path.** Bedrock support itself shipped in v0.9.27 (posture detection, credential health, live-verified completion through `CLAUDE_CODE_USE_BEDROCK`) but the project description never mentioned it. Docs-only release so the frozen PyPI project page picks it up; no code changes.

- **Known limits.** Bedrock remains a Claude Code billing path, not a standalone adapter â there is no native Bedrock API worker, and Vertex AI (`CLAUDE_CODE_USE_VERTEX`) is still undetected.

## v0.9.37

**Managed rules now mandate CodeGraph-first exploration, not just suggest it.** The installed rules (Cursor `.mdc` + the `AGENTS.md` managed block read by Claude Code and Codex) forced Puppetmaster delegation hard â trigger convention, delegate-first gate, hooks â but CodeGraph got one "prefer" sentence buried in the gate. Now it has its own must-obey section. Full suite **623** green (+1 focused test); `ruff check puppetmaster/` clean; repo `AGENTS.md` block refreshed via `install-rules` live.

- **"CodeGraph-first exploration (must obey)" section in the managed rule body.** Graph every directory you interact with: check `puppetmaster_codegraph_status` before exploring any directory (root or subtree), `puppetmaster_codegraph_init` (`index: true`) if no `.codegraph/`, then answer where/what-calls/what-implements questions from `_search`/`_context`/`_affected`/`_files` instead of crawling the tree.
- **Unsupported-language policy: partial coverage is still coverage.** CodeGraph indexes the languages it supports; ungraphable files simply don't enter the graph. The rule now tells agents to keep answering from the graph for everything it covers, scope native search narrowly to the ungraphed paths only, and reuse that shared context â never let multiple workers/agents each re-crawl directories the graph already covers.
- **Honest carve-outs and fallback baked in.** Native search stays legitimate for plain-text matches, single known file paths, and explicit "just grep"; transport failures route to the ABI-safe `python -m puppetmaster codegraph â¦` passthrough, never a bare `codegraph` shell call.
- **Known limits.** This is rule pressure, not deterministic enforcement â a host agent can still ignore prose; the `install-hooks` deny-redirect gate remains the hard backstop for broad native exploration. Existing installs pick up the new body on the next `puppetmaster install-rules` (or `setup`) run; rules already on disk don't self-update.

## v0.9.36

**Fix: `setup` locks the platform set to what's actually on the machine (field report: "it still says I have cursorâ¦ I assumed it detects them, it simply supports them").** The platform-lock step defaulted to all-on, so a Claude-Code-only Windows user ran for a day with cursor enabled â cursor verbs recommended, cursor preferred by implement routing, "[on ] cursor" in every status display. Full suite **622** green (+4 focused tests); `ruff check puppetmaster/` clean; detection verified live on this machine (cursor+codex+openai found, npx-only claude correctly not; existing lock respected, not stomped).

- **Detection-based first-run default.** On a first run (no `platform.json` yet), the non-interactive path now locks to the platforms detected on the machine; the interactive prompt offers the detected set as the Enter default. Probes are presence checks, not auth audits: cursor = bundled SDK + `CURSOR_API_KEY`; claude-code/codex = CLI resolvable; openai = `OPENAI_API_KEY`.
- **Existing locks are never stomped.** A re-run of `setup` respects a prior platform choice (printed as `unchanged`); explicit `--platforms` still always wins, now with an honest note when it enables something undetected.
- **Status display says why.** Every platform listing in the setup step annotates undetected entries â `[on ] cursor   (not detected on this machine)` â so "why does it say I have cursor" answers itself.
- **Known limits.** Detection is resolvability-based: an npx-only Claude Code (no `claude` on PATH, no `CLAUDE_CODE_COMMAND`) is not detected â set `CLAUDE_CODE_COMMAND` or use `--platforms`. Codex login state is not probed (subscription auth is opaque); a logged-out codex CLI still counts as detected, and doctor's billing checks remain the auth truth. Existing all-on locks created by older setups are left as-is â re-run `puppetmaster setup` after `rm ~/.puppetmaster/platform.json`, or use `puppetmaster platform only ...`, to adopt detection.

## v0.9.35

**Fix: idle self-termination is now Cursor-only (field report: Claude Code "Connection status failed" after an idle gap), plus non-git directories fail fast with a real remediation (field report: `not_a_worktree` in experiment dirs).** Full suite **618** green (+10 focused tests); `ruff check puppetmaster/` clean; live smoke â server handshake under a simulated Claude Code env (42 tools), preflight exercised against real `git rev-parse` calls.

- **Host-gated idle reaping.** The staleness watcher (reap after 10 idle minutes, zero in-flight calls) exists to clean up Cursor's lease-cycle orphans â and only Cursor transparently respawns a reaped server. Claude Code and Codex mark the connection failed and stay dead until the user restarts their session: that was Claude Code's "Connection status failed" this morning and part of Codex's "Transport closed" pattern. Idle reaping now requires Cursor host markers (`CURSOR_*` env) and is vetoed by Claude/Codex markers or any unknown host â a leaked-but-alive server is far cheaper than a dead transport. `PUPPETMASTER_MCP_INPUT_STALE_FORCED=1` re-enables it anywhere; `..._DISABLED=1` still kills it everywhere.
- **Parent-death reaping (every host).** True orphans are still caught, host-agnostically: when the spawning host process dies and the server is reparented to init, it reaps immediately â no 10-minute wait, no host guessing.
- **Worktree preflight on full-edit verbs.** `start_implement` and the cursor/claude/codex implement verbs now check cwd is inside a git work tree *before* spawning a worker, returning a structured error in the same turn instead of a failed job to excavate. Remediation now leads with `git init` (restores diff capture completely); read-only Codex sandboxes are exempt, matching the worker-level guard.
- **`allow_non_worktree` is finally reachable.** The worker-level guard has always documented a `payload.allow_non_worktree` escape hatch that no CLI flag or MCP arg actually exposed â an agent following our own remediation hit a dead end. Now plumbed end-to-end: `--allow-non-worktree` on the cursor/claude/codex CLI commands and an `allow_non_worktree` arg on the implement-capable MCP verbs (schema-visible, so agents discover it).
- **Known limits.** Host detection is env-marker-based and biased toward not reaping: a Cursor host that strips its own `CURSOR_*` vars idle-leaks servers instead of reaping them (the parent-death check still bounds the leak's lifetime). Parent-death detection is POSIX-only â Windows has no reparenting signal, so Windows falls back to idle-only behavior, gated the same way. The Claude Code reap was reproduced by code-path analysis matching the field report's shape, not by a live multi-hour Claude session on this machine.

## v0.9.34

**Fix: hook commands survive Windows â forward-slash python paths instead of backslash escape-layer roulette (field report: Claude Code on Windows, "when claude tried to execute the hook there were no \ at all").** `install-hooks` embedded `sys.executable` verbatim in the hook command string; on Windows that path has to survive two unescape layers (JSON decode, then the POSIX-style shell â Git Bash â that hosts run hook commands through). It survived only the first, so Git Bash ate every backslash and the invocation gate never executed. Full suite **608** green (+3 focused tests); `ruff check puppetmaster/` clean.

- **`_shell_safe_executable`.** The shared gate-command builder (Claude + Cursor hooks) now writes the python path with forward slashes â valid Windows separators at every layer, nothing to escape â and double-quotes it when it contains spaces (`Program Files`-style paths), which is safe in both POSIX shells and cmd.
- **Affected users:** anyone on Windows who ran `puppetmaster setup` or `install-hooks`. Re-run `python -m puppetmaster install-hooks --force` after updating to rewrite the broken command; the merge logic identifies our entries by marker, so user-authored hooks are untouched.
- **Known limits.** macOS/Linux installs are byte-identical unless the python path contains a space (then it gains quotes â harmless, but the entry rewrites once). Verified by unit tests asserting the rendered command shape, not by a live Windows host; Pawel's machine is the live confirmation loop.

## v0.9.33

**Feature: `install-claude-mcp` â `puppetmaster setup` now registers the MCP server with Claude Code (field report: "ran setup, Claude enabled, but no MCP in Claude's list").** Setup wired Cursor and Codex hosts but never Claude Code â the "Claude enabled" line users saw was the platform lock (Claude as a *worker*), not host registration, so driving Puppetmaster *from* Claude Code silently got nothing. Full suite **605** green (+6 focused tests); `ruff check puppetmaster/` clean; verified live end to end â real `claude mcp add` (user scope), `claude mcp get` shows `â Connected`, re-run reports `unchanged`.

- **`puppetmaster install-claude-mcp`.** Mirrors the Codex installer: shells out to `claude mcp add --scope user` (Claude Code owns `~/.claude.json`'s schema â it also stores OAuth state there, so we never hand-edit it), runs the same pre-registration handshake (spawn server, `tools/list`, refuse to register a broken entry), and is idempotent via `claude mcp get`. `--force`, `--dry-run`, `--skip-handshake`, and `--claude <cmd>` (multi-word OK, e.g. `npx -y @anthropic-ai/claude-code`) match the sibling installers; the CLI resolves from `claude` on PATH, then `CLAUDE_CODE_COMMAND`.
- **Wired into `setup` (now 8 steps) and `uninstall`.** Setup step 6 registers with Claude Code when the `claude-code` platform is enabled and the CLI is resolvable â same gating shape as the Codex step. `puppetmaster uninstall` removes the user-scope entry alongside the Cursor and Codex ones.
- **User scope on purpose.** Cursor's installer defaults to workspace-local because `.cursor/mcp.json` travels with the repo; Claude Code registration goes to user scope so the server is available in every project, matching how people drive Puppetmaster from Claude.
- **Known limits.** Only the user scope is managed: an existing local/project-scope `puppetmaster` entry shadows ours in Claude's precedence order and is left untouched. The installer needs the Claude CLI resolvable at install time (`npm install -g @anthropic-ai/claude-code` or `CLAUDE_CODE_COMMAND`); there is no config-file fallback, by design. No timeout tuning is written â Claude Code's MCP timeouts are env-var driven (`MCP_TIMEOUT`/`MCP_TOOL_TIMEOUT`), and the server's own block cap keeps calls short.

## v0.9.32

**Fix: deny-redirect hooks no longer recommend Cursor-only verbs on non-Cursor hosts (field report: Claude Code on Windows, no Cursor installed).** The pre-tool hook denied the native Agent/Task tool and pointed at `puppetmaster_start_cursor_swarm` â a verb that host cannot invoke â so the turn was blocked with an unusable recommendation. Full suite **599** green (+3 focused tests); verified live through the real CLI hook path (`invocation-gate --host claude --event PreToolUse`).

- **Host-portable verb translation.** Hooks now map cursor-specific verbs to the platform-routing equivalents for any non-Cursor host: `start_cursor_swarm`/`_review`/`_plan` â `puppetmaster_start_swarm`, `start_cursor_implement` â `puppetmaster_start_implement`. Applied to both the pre-tool deny reason and the prompt-submit directive; Cursor hosts keep the cursor daily-drivers.
- **Known limits.** Mapping keys off the hook's `--host` flag, not off which platforms are actually installed â a Cursor host with a missing Cursor SDK still gets cursor verbs (the platform lock catches that at execution time, not at recommendation time). The generic verbs assume the MCP server is registered with the host; if only hooks are installed without the MCP, any recommendation remains uninvokable â `PUPPETMASTER_AUTO_INVOKE_DISABLED=1` stays the escape hatch.

## v0.9.31

**Feature: per-model effort levels in the registry, plus an interactive registry wizard (field request: "the same model on different effort can have a huge impact on cost and capability").** Effort variants are now plain registry rows â `codex/gpt-5-5-high` and `codex/gpt-5-5-medium` compete in routing as distinct models with their own capability scores and honest token-burn cost estimates. No source edits required: everything is data in `models.json`, managed via `puppetmaster models setup` (interactive wizard) or `puppetmaster models set` (one-shot). Full suite **596** green (+13 focused tests); `ruff check puppetmaster/` clean; verified live end to end â routed effort variants executed against the real OpenAI API (`reasoning_effort=high` in the request) and the real Codex CLI (`-c model_reasoning_effort=high` on the invocation).

- **`payload_defaults` on registry entries.** A free-form dict merged under the task payload whenever the router picks that entry (explicit task-payload keys always win â single `merge_routing_payload` seam used by all four routing stamp sites). Effort rides the existing adapter knobs: `{"reasoning_effort": "high"}` for openai, `{"extra_args": ["-c", "model_reasoning_effort=high"]}` for codex. ROUTING artifacts record what the entry injected, keeping the audit trail complete. Non-dict values are rejected at registry load, not at routing time.
- **`output_token_multiplier` for honest cost estimates.** Effort changes token *volume*, not per-token price (a high-effort run can burn 3â9x the output tokens of a medium run on the same task â see Artificial Analysis' index measurements). The multiplier scales estimated output tokens in `estimate_cost_usd`, so a high-effort variant can't masquerade as the same price as its medium sibling in routing decisions or budget caps.
- **`puppetmaster models setup` â the interactive wizard.** Numbered table of your registry (with an effort summary column), guided add-effort-variant flow (suggested derived id, prefilled capability score, suggested multiplier per level), field editing, add/remove entries, y/n previews before every mutation, atomic private-perms save. EOF/closed stdin exits cleanly instead of looping; duplicate ids are refused.
- **`puppetmaster models set <id> key=value ...` â the scriptable one-shot.** `effort=high` applies the same per-adapter translation as the wizard, *merging* into existing `payload_defaults` (unrelated keys survive) and swapping the `effort:*` tag. Also accepts `capability_score`, `enabled`, `notes`, `billing`, `output_token_multiplier`, and raw `payload_defaults.<key>=<json>`.
- **Honest platform gaps, enforced in tooling.** Only openai (`none|low|medium|high|xhigh`) and codex (`low|medium|high`) expose an effort knob today. The wizard and `models set` refuse to fabricate effort variants for cursor and claude-code entries with a clear message instead of writing flags those platforms would ignore.
- **Rode along: MCP protocol-stream isolation.** The MCP server now reserves the real stdout fd for JSON-RPC frames and repoints fd 1 at stderr, so a stray `print()` (ours, a library's, or an fd-inheriting child's) can't corrupt the protocol stream â Codex's rmcp client treats the first non-frame byte as a fatal, unrecoverable transport error. Best-effort with a stderr warning when fd isolation is unavailable.
- **Known limits.** Effort for claude-code (thinking budgets) and cursor is not expressible until those CLIs/SDKs grow a knob â entries can still carry arbitrary `payload_defaults`, but nothing downstream consumes an effort field for them. The payload merge is shallow by design: a task that explicitly sets `extra_args` fully replaces the entry's `extra_args` (documented precedence â explicit task values win). Bedrock-billed Claude Code inherits the same no-effort-knob limit; Bedrock posture detection itself is unchanged from v0.9.27 and was not re-verified live this release (no AWS credentials on the release machine). `output_token_multiplier` is a user-asserted estimate, not a measured value.

## v0.9.30

**Community fix wave: stalled jobs can't masquerade as success, diff outcomes are attributable, and MCP diagnostics stop assuming Cursor.** Three contributor PRs (#7, #8, #9 â a community contributor), merged with one post-merge tidy. Full suite **584** green (+4 focused tests); `ruff check puppetmaster/` clean.

- **Stalled `await` is an error (#8).** `stalled` was already a terminal state, but CLI `await` exited 0 and MCP `puppetmaster_await_job` returned `isError: false` for it â automation gating on await would sail past a degraded run. Both entry points now match `wait`'s existing behavior: non-zero exit / `isError: true`, with regression coverage for each.
- **Diff-source outcome reporting (#7).** The ambiguous `diff_present=True` is unpacked into three honest signals on full-edit verification and PATCH payloads, edit-run CLI outcome lines, and status outcome snapshots: `baseline_diff_present` (tree was dirty before the worker), `worker_diff_present` (the worker made an attributable change), `patch_artifact_emitted` (a PATCH artifact actually exists). The patch-emission gate and the new labels share one `snapshot_has_diff` predicate, so they can't drift. `diff_present` is kept as a legacy alias of `patch_artifact_emitted` for existing consumers.
- **Client-neutral MCP diagnostics (#9).** `mcp doctor` / `mcp cleanup` no longer tell every user to "restart MCP in Cursor Settings" â Puppetmaster runs from Codex and Claude Code hosts too. Same failure-mode explanations, host-neutral wording; the no-server remedy now names both installers.
- **Known limits.** `worker_diff_present` is `False` for unattributable changes in a pre-dirty tree without a worker-scoped diff â by design, matching the patch-emission gate. Outcome lines on stderr changed format (`diff_present=` â the three new keys); anything scraping that human-facing line needs updating, while the structured `outcome` snapshot keeps `diff_present`.

## v0.9.29

**Feature: `puppetmaster_dashboard` MCP verb â "show me the job dashboard" is now a first-class ask in any IDE with the MCP registered.** Until now the dashboard only launched via the CLI, and nothing told agents that; an agent fielding "open the dashboard" had to already know the fallback. Full suite **580** green (+4 focused tests); verified live â real server spawn, HTTP probe, idempotent reuse, deep link.

- **The verb.** `puppetmaster_dashboard [job_id] [port]` checks whether a dashboard already answers on the port (reused if so â no duplicate servers), otherwise spawns the CLI server detached (`start_new_session`, loopback-only as always) and waits for it to come up before returning. The response carries the URL (deep-linked via `?job=` when `job_id` is given), pid, state dir, and an explicit `started` / `already_running` so the agent can tell the user what happened. A server that dies on startup returns a structured error with the CLI command to reproduce.
- **Agents are taught the trigger.** The managed rules block (`install-rules`) now includes: when the user asks to see/open the job dashboard, call `puppetmaster_dashboard` and open the returned URL in a browser tab â CLI fallback `python -m puppetmaster dashboard [job_id]`. Docs updated (`CURSOR_AGENT_MCP.md`, `AGENTS.md`).
- **Rode along:** the two pre-existing ruff errors (F541 f-string, F401 unused import) are cleared; `ruff check puppetmaster/` is clean again.
- **Known limits.** Port reuse is honest but blind: an already-listening dashboard may be serving a *different* project's state dir â the response says so rather than pretending. `--allow-external` is deliberately not exposed over MCP; exposing the unauthenticated board beyond loopback stays a manual CLI decision.

## v0.9.28

**Hardening + dashboard release: concurrency/security audit fixes, privacy-by-default state, and a real ops-console dashboard.** Rolls up two audit-driven fix waves (jobs `job_50c71c87c5ff` â `job_21250fad1985` and `job_20c605263497` â `job_2caeeb332399`), three community PRs (#4 parent-process visibility, #5 no-edit classification, #6 hermetic test env), and the dashboard overhaul. Full suite **576** green on all platforms (Windows CI fixed in-release); dedicated end-to-end stress harness ALL GREEN (33 checks: subprocess swarms on both backends, 12-thread claim races, lease fencing, lock TTL, redaction, permissions, live dashboard HTTP + security probes).

- **Concurrency correctness (audit fixes).** SQLite task claims are now a single conditional `UPDATE ... WHERE` (two racing workers can't both win â verified under a 12-thread race); terminal status writes are lease-fenced by `worker_id` on both backends; the worker heartbeat detects a lost lease and aborts instead of publishing artifacts it no longer owns; gated tasks fail **closed** when the gate engine errors (ungated tasks still pass); orchestrator worker subprocesses are always reaped via `try/finally`; SQLite events are written in the same transaction as the rows they describe; file-store locks carry owner+timestamp JSON with TTL-based stale-lock breaking.
- **Privacy/security defaults (hardening pass).** All sensitive state is owner-only on POSIX (dirs `0700`, files `0600` â stores, sidecars, registries, locks; CodeGraph lock was world-readable `0644`); secret-bearing payload keys (`*_api_key`, `*_token`, `*_secret`) are scrubbed at the store serialization seam so credentials never persist while live in-memory payloads keep working; live-log sidecars and shell/OpenAI stdout/stderr tails pass through `redact_secrets` before disk, which now also catches GitHub/AWS/Slack/JWT token shapes and explicitly registered MCP argument keys; the `OPENAI_BASE_URL` host allowlist moved to shared `openai_security.py` and is enforced in `api_discovery` and `preflight` too (no path can send `OPENAI_API_KEY` to an unvalidated endpoint); the CodeGraph usage ledger stores a `sha256[:12]` hash of cwd instead of the raw path; gate commands never touch a shell (`shlex` argv on POSIX, raw CreateProcess string on Windows).
- **Dashboard ops console.** Per-task cards with role/status/model/attempts, readable markdown output (hand-rolled, escape-first renderer with XSS tests executed in Node), color-coded unified-diff viewer from PATCH artifacts, plain-English routing/verification "why" lines, summary bar with per-status chips + total cost, task filters, and flicker-free 1.5s live refresh. Jobs index redesigned as aligned rows with status filter chips and relative timestamps. Token chips (`â in / â out`) now appear for **every** adapter â estimated counts are marked `~` so they're never mistaken for measured; cost/turns/duration chips appear when the adapter records them (Claude Code envelopes).
- **Community PRs.** #4: `mcp list` shows parent PID + process name per server. #5: payloads explicitly marked `read_only`/`no_edit`/`dry_run` classify as analysis (and Codex `read-only` sandboxes keep the worktree guard even with the bypass flag). #6: pytest isolates `PUPPETMASTER_MODELS_PATH` and the platform lock, so personal config can't flip suite results.
- **Known limits.** POSIX file modes are best-effort no-ops on Windows. Payload scrubbing means a worker restarted from *persisted* state must re-read credentials from env (by design). Per-task cost/duration chips require adapter-recorded data â cursor NDJSON runs show token estimates only. Routing receipts predating this release are not rewritten.

## v0.9.27

**Feature: AWS Bedrock account support for Claude Code (field report: a Bedrock-authenticated VSCode-extension user read as "not authenticated" and lost every claude-code model).** `detect_claude_billing` only knew OAuth and `ANTHROPIC_API_KEY`, so a `CLAUDE_CODE_USE_BEDROCK` setup had no recognizable credentials: the probe returned unhealthy, `reconcile_registry` dropped all claude-code models, and `doctor` told a working Bedrock user to sign in. Full suite **537** green (+6 focused tests); verified live end to end â aws-vault STS credentials â probe reports `api`/healthy with region â `doctor` flips to ok â real Claude Code completion through Bedrock (`us.anthropic.claude-3-5-haiku`).

- **Bedrock posture detection.** Bedrock mode is recognized from a truthy `CLAUDE_CODE_USE_BEDROCK` in the process env *or* the `env` block of `~/.claude/settings.json` (how the CLI and VSCode extension persist it), parsed defensively like the OAuth probe. The branch is evaluated before `ANTHROPIC_API_KEY`, matching Claude Code's own routing precedence when both are set.
- **Honest billing classification.** Bedrock bills per-token to the AWS account, so the posture is `api` (out-of-pocket) â never misreported as subscription-covered. Detail includes the AWS region when `AWS_REGION`/`AWS_DEFAULT_REGION` is set.
- **Presence-based credential health.** `healthy=True` when AWS credentials look usable, checked in order with distinct evidence: `AWS_BEARER_TOKEN_BEDROCK` â `AWS_ACCESS_KEY_ID`+`AWS_SECRET_ACCESS_KEY` â `AWS_PROFILE` â non-empty `~/.aws/credentials`/`config`. Bedrock on with no credentials is honestly unhealthy, with an actionable detail (`aws configure` / `AWS_PROFILE` / `AWS_ACCESS_KEY_ID`).
- **Known limits.** Credential checks are presence-only by design (no boto3, no network, matching the pure-probe philosophy) â expired STS/SSO sessions still read healthy and fail at dispatch time instead of preflight. Bedrock enabled solely in the VSCode extension's internal settings (not env or `settings.json`) is invisible to subprocess probes. Vertex AI (`CLAUDE_CODE_USE_VERTEX`) is not yet detected.

## v0.9.26

**Feature: `puppetmaster uninstall` â the exact inverse of `setup` (field report: "How do I uninstall?" had no good answer).** Until now `pip uninstall puppetmaster-ai` removed the code but stranded every host-side integration: dead MCP entries in Cursor/Codex config, `beforeSubmitPrompt` hooks firing a missing module on every prompt submit, and orphaned rules instructing agents to use tools that no longer exist. The new command removes all of it, then tells you to run `pip uninstall puppetmaster-ai` as the final step. Full suite **531** green (+6 focused tests); dry-run verified live against a real install.

- **MCP registrations.** Removes only the `puppetmaster` entry from workspace and global `.cursor/mcp.json` (other servers untouched) and the `[mcp_servers.puppetmaster]` table from `~/.codex/config.toml` â prefers `codex mcp remove`, with a TOML-strip fallback so a missing CLI can't strand the table.
- **Rules.** Deletes `.cursor/rules/puppetmaster.mdc` (owned wholesale) and strips the managed marker block from `AGENTS.md`, `CLAUDE.md`, `~/.claude/CLAUDE.md`, and `~/.codex/instructions.md`, leaving surrounding content byte-identical; files left whitespace-only are deleted.
- **Hooks.** Removes Puppetmaster hooks from `.cursor/hooks.json` / `.claude/settings.json` at both project and global scopes; foreign hooks are preserved.
- **Processes & state.** Kills stale MCP daemons (same logic as `mcp cleanup --kill-stale`). State dirs (`~/.puppetmaster/`, `<cwd>/.puppetmaster/`, `.codegraph/`) are kept unless `--purge-state`.
- **UX.** `--dry-run` previews every action without writing; `--yes` skips confirmation; per-target status lines (`removed` / `unchanged` / `would_remove` / `error`); idempotent â a second run reports `unchanged`; exit 1 if any target errored.
- **Known limits.** Project-scoped artifacts are removed only for the `--cwd` workspace â other repos where `install-rules` / `install-hooks` ran at project scope must run `uninstall` from each of those directories (global-scope artifacts are removed once, for all). The pip package itself is step 2: `pip uninstall puppetmaster-ai`.

## v0.9.25

**Fix: every relative link in the README 404'd on PyPI (field report from Slack â `pypi.org/project/puppetmaster-ai/docs/WHY.md`).** GitHub rewrites relative markdown links into the repo; PyPI's renderer does no such rewriting, so all `docs/*.md` links, directory links, and the three `<img src="docs/...">` tags were broken on the project page. All 27 relative refs are now absolute (`github.com/...` for links, `raw.githubusercontent.com/...` for images). Docs-only; no code changes. (v0.9.24 shipped the absolute-link rewrite; v0.9.25 follows up because PyPI *also* strips heading `id`s â verified against `readme_renderer`, PyPI's own pipeline â so the in-page anchor links `#what-it-does` / `#quickstart` / `#auto-invocation` pointed at nothing and now target the GitHub README's anchors.)

- **Known limits.** Anchor links on the PyPI page now bounce readers to GitHub instead of jumping in-page â the only behavior PyPI supports. PyPI never re-renders a published version's description, hence the two version bumps for a README fix.

## v0.9.23

**Fix: a Claude-Code-plan user's swarms never routed to Claude Code (field report, reproduced with diagnostics).** Three coordinated defects, all fixed: the router costed every model at its *nominal* registry price (so a plan-billed Claude model with real $5/$25 prices lost every cost comparison to a $0 plan peer and got costed out of budgets on dollars the user would never spend); the main routing path (`_apply_auto_routing`) never reconciled detected billing/health onto the registry (OAuth-plan Claude stayed `unknown`-billed, credential-less adapters stayed candidates and could only fail preflight); and even when a plan model was picked, the ROUTING artifact reported the fictional nominal cost, poisoning the savings ledger. Full suite **525** green; cross-platform stress harness ALL GREEN.

- **Marginal-cost routing, honest end to end.** New `ModelSpec.marginal_cost_usd()` â $0 for in-subscription (plan-billed) models, the registry rate otherwise. `route_task` optimizes on marginal cost in the budget gate, every policy's selection keys, and every "pricier than" rejection. `RoutingDecision.estimated_cost_usd` is now the marginal truth, with new `nominal_cost_usd` / `baseline_nominal_cost_usd` fields preserving registry-rate transparency on the artifact; the savings baseline compares marginal-to-marginal.
- **Audited registry reconciliation before routing.** `reconcile_registry()` (platform_billing) upgrades `unknown` billing to each adapter's *detected* posture and drops adapters with no usable credentials â fail-open on detection errors, never returns empty. The orchestrator now runs it on the main routing path, emits a `router.registry_reconciled` event, and appends dropped candidates to each ROUTING artifact's `rejected` list, so "why not X" stays answerable. No silently vanished candidates.
- **TTL-cached billing detection.** `detect_adapter_billing_cached()` (default 300s, `PUPPETMASTER_BILLING_TTL_SECONDS`, `clear_billing_cache()` for tests) makes per-job reconciliation affordable â detection can shell out with a 15s subprocess timeout. The auto-fallback path uses the same cache.
- **Known limits.** Billing posture is cached for up to 5 minutes, so signing into an adapter mid-session may take one TTL window (or a new process) to be noticed. Reconciliation drops adapters only on a *definitive* unhealthy probe; an erroring probe keeps the adapter as a candidate (fail-open by design). Routing receipts created before this release recorded nominal costs for plan-billed picks and are not rewritten.

## v0.9.22

**Feature: Claude Fable 5 is the new frontier tier, with graceful degradation when an account doesn't have it.** Anthropic shipped Claude Fable 5 (API id `claude-fable-5`, 2026-06-09) above Opus 4.8 on effectively every published benchmark â but access is genuinely uneven: fully available on the Claude API and consumption-based Enterprise, included in subscriptions only through 2026-06-22, and absent from many seat-based enterprise plans. Puppetmaster now routes the hardest tasks to Fable 5 wherever it exists and degrades loudly-but-automatically where it doesn't. Full suite **514** green; new cross-platform mock stress harness (`bench/stress_fable5_rollout.py`) ALL GREEN (39 checks, zero spend).

- **Registry seeds.** `cursor/fable-5` (capability 100, plan-billed $0 â SOTA on CursorBench) and `claude-code/fable-5` (`claude-fable-5`, $10/$50 per MTok, 1M context, `billing="unknown"` with honest staged-access notes). Opus 4.8 stays at 99 as the declared fallback tier. Cursor catalog discovery learned a frontier-kin alias (`fable-5` â `claude-fable-5`) so a plan-discovered Fable ranks at its true capability instead of the conservative seed.
- **Classifier ceiling 99 â 100.** `classify_capability_needed` now demands the new flagship for the absolute-hardest tasks instead of saturating one notch below it. Trivial and mid-tier routing is unchanged â the 2Ã price tier is structurally reserved for work that needs it.
- **`model_unavailable` is now a recoverable failure.** Adapters classify provider-shaped "model not on this account" responses (Anthropic `not_found_error` / `permission_error`, Cursor forbidden/unknown-model rejections, OpenAI/Codex `model_not_found`) into `model_unavailable`, and the existing auto-fallback loop re-routes the task to a funded platform with `fallback_reason` recorded on the ROUTING artifact. An enterprise account without Fable degrades to Opus 4.8 instead of failing the task.
- **Known limits.** No pre-dispatch availability probe yet â the first dispatch to a Fable-less account spends one failed worker run before fallback re-routes (deliberate: build the probe when fallback artifacts show real churn, likely after the 2026-06-22 subscription cliff). Fable 5's own server-side safety classifiers route some cyber/bio-flavored prompts to Opus 4.8 (<5% of sessions, per Anthropic) â precisely the security-review/audit roles most likely to score capability 100 â and that handoff is invisible to Puppetmaster's audit trail. Savings receipts now baseline against the pricier flagship, so routing "savings" rise mechanically; read them accordingly.

## v0.9.21

**Fix: Codex couldn't keep the Puppetmaster MCP server alive (field report).** Codex's MCP client enforces a hard per-tool `tool_timeout_sec` â default **60 seconds** â that cancels a call no matter what, while Cursor tolerates arbitrarily long calls as long as bytes flow. Puppetmaster's long-poll tools (`live_artifacts_follow`, `await_job`) passed the caller's `timeout_seconds` straight into a blocking wait, so a Codex agent that asked for a multi-minute block got guillotined mid-wait, saw a dead tool, and concluded Puppetmaster was broken. Three compounding gaps, three layers of fix â verified live against the real Codex client (`codex exec`, gpt-5.5): a 120s requested block now returns capped in 45s with a clean completion. No breaking API changes; full suite **510** green (+8 focused tests).

- **Server-side block cap (the keystone).** `live_artifacts_follow` and `await_job` now clamp their effective block to `PUPPETMASTER_MCP_MAX_BLOCK_SECONDS` (default **45s**, comfortably under Codex's 60s ceiling; `0` disables). Both tools are designed to be re-called (`next_cursor` / `timed_out`), so the cap turns one long block into a sequence of short polls â the push-feeling stream still works, on every client. When the cap shortens a request the response is stamped `capped: true` with `requested_timeout_seconds` / `effective_timeout_seconds`, so the agent reads "nothing yet, call me again" instead of inferring an empty job.
- **Spec-compliant progress notifications.** The tool-call keepalive now reads `params._meta.progressToken` from each `tools/call` and emits strictly-monotonic `notifications/progress` frames alongside the existing `notifications/message` liveness logs â the actual MCP mechanism compliant clients use to keep a long call alive. Only clients that send a token receive progress; Cursor's behavior is unchanged. `initialize` now also advertises the `logging` capability, making the keepalive frames spec-legal for strict clients.
- **Install-time Codex timeouts.** `install-codex-mcp` now writes `startup_timeout_sec = 30` / `tool_timeout_sec = 300` into the `[mcp_servers.puppetmaster]` table (`codex mcp add` exposes no flag for them). Absence-only: an existing user value is never clobbered, and a missing table is a warning, not an error. Cold Python imports no longer race the 10s startup default, and a genuinely-long single call survives up to 300s.
- **Known limits.** The synchronous verbs (`puppetmaster_swarm` et al.) still block until the job finishes by design â on Codex they survive only up to the configured 300s ceiling. For long jobs on Codex, use the async pattern: a `start_*` verb, then bounded `await_job` / `live_artifacts_follow` re-polls. The post-install guidance now says exactly that.

## v0.9.20

**Fix: Codex (and Claude Code) adapter runs looked stalled because they ran behind a flat, silent blocking wait (field report).** A long `codex exec` produced **zero visible output and no liveness signal** until it either finished or hit the 600s timeout â so an actively-working run was indistinguishable from a hung one, and at least one user stopped relying on the Codex adapter for exactly that reason. The Cursor implement adapter already solved this in v0.9.12 (stream output to a live sidecar log + a `still working` heartbeat); Codex and Claude Code never got that treatment and kept using `subprocess.run(..., capture_output=True)`. This routes both through the same proven `run_streamed_subprocess` path. No breaking API changes; full suite **502** green + the E2E stress harness (`bench/stress_invocation.py`) still ALL GREEN.

- **Codex and Claude Code now stream.** Both adapters run via `run_streamed_subprocess`, teeing stdout/stderr line-by-line to `<state>/jobs/<job>/tasks/<task>/{codex_exec,claude_implement}_live.log` and writing a `[puppetmaster] still working: Ns elapsed â¦` heartbeat every 30s, so a multi-minute run is visibly alive. The verification (and timeout) artifacts now carry a `live_log` path for parity with Cursor, so `puppetmaster show <job>` points the operator straight at the streaming log.
- **stdin is closed for every streamed run (the actual stall fix).** The shared runner now launches the child with `stdin=subprocess.DEVNULL`. A CLI that reads stdin on a non-interactive worker would otherwise block forever waiting on terminal input â a silent, indefinite stall that no timeout shorter than the wall-clock cap would surface cleanly. The legacy blocking path passed `input=""` to get this EOF behavior; the streamed path now guarantees it for Codex, Claude Code, and Cursor alike. (Safe no-op for the Cursor node runner, which takes its input via env, not stdin.)
- **Timeout semantics unchanged.** A timed-out run still reports `failed` + `timeout`, preserves any partial diff as a `PATCH`, and now also surfaces the `live_log` so you can see exactly how far it got. The default 600s ceiling is intentionally untouched â the fix is visibility + a closed stdin, not a shorter leash that would fail legitimately-long runs.
- Added 4 focused tests: Codex/Claude route through the streamed runner and never touch the blocking `subprocess.run`, both surface `live_log` (incl. on timeout), and a behavioral test proving a stdin-reading child sees EOF immediately instead of hanging.

## v0.9.19

**Fix: auto-invocation hooks were over-aggressive on read-only inspection (field report).** v0.9.16/0.9.17's pre-tool deny-redirect hard-denied *every* native `Grep`/`Glob`, and any shell command where a search tool was followed by a `/` anywhere â so benign read-only work (a plain `git log`, listing a config dir, grepping a single file, even reading this changelog) got blocked, contradicting the "never wedge the session" contract the hooks promise. The classifier is now scoped to redirect only genuinely broad operations, with an explicit read-only carve-out. No breaking API changes; full suite **498** green + the E2E stress harness (`bench/stress_invocation.py`) extended with carve-out checks.

- **Native search tools (`Grep` / `Glob` / `codebase_search`) are no longer hard-denied.** Their per-call scope isn't visible in the host hook payload, so there's no reliable way to tell "grep one file" / "list one config dir" from a repo-wide sweep â and blocking them all obstructs legitimate inspection. Steering toward Puppetmaster for broad search now rides entirely on the **non-blocking** prompt-submit directive. The built-in `Task` fan-out (unambiguously "should be a swarm") is still redirected.
- **Read-only shell inspection is explicitly carved out** â `git log` / `show` / `diff` / `status` / `blame`, `ls`, `cat`, `head` / `tail`, `tree`, etc. always pass through.
- **Broad-shell detection tightened.** Only a search tool with an explicit recursive signal (`-r` / `-R` / `--recursive`, `**`, or `find -name/-path`) is redirected; `rg pattern src/app.ts` and `grep TODO file.py` are not. The old rule matched any `/` in the command, so a single-file path tripped it.
- Also made a non-hermetic doctor test hermetic â it read the real `~/.codex` / `~/.claude`, which started failing once v0.9.17's `--global-rules` made global rule installs a normal thing. The check itself was correct; the test now pins a clean home.

## v0.9.18

**Semantic review gate â a strictly-stronger model must approve an implement diff before it can COMPLETE.** The hole this closes: when Puppetmaster fans out implement work across many auto-routed (often cheap) workers, the only objective acceptance check was `require_diff` â "files changed", not "the code is good". A worker that exited 0 got a hardcoded `confidence=0.9` regardless of quality (`adapters.py`: `confidence=0.9 if returncode == 0`), and the confidence-based auto-escalation keyed off exactly that self-report, so a confidently-mediocre cheap model sailed through. This adds the missing semantic acceptance control as a non-bypassable, fail-closed completion gate, riding the existing gate chokepoint with no new lifecycle machinery. Off by default (one extra model call is a deliberate, flagged spend); flip `PUPPETMASTER_REVIEW_GATE=1` to enforce. No breaking API changes; full suite **495** green (+23 focused tests).

- **New `review` gate kind (`puppetmaster/gates.py`).** After the cheap gates pass, a judge model reads the actual diff and must approve it before the task reaches COMPLETE. `resolve_judge_model` picks the cheapest model **strictly stronger** than the implementer (the router-stamped `router_model_id`), falling back to the top-tier peer when the implementer is already at the ceiling â so the writer is never its own judge. `build_review_prompt` / `parse_review_verdict` are pure and unit-tested; the live call is isolated behind an injectable `_REVIEW_JUDGE` seam so the suite never hits a model. **Fail-closed:** a judge that runs but returns no parseable verdict, times out, or crashes rejects the diff. The one deliberate fail-*open* is "no judge configured / feature off" â no-op, so an unconfigured environment is never bricked.
- **Auto-attached for implement behind one flag.** `task_gate_specs` adds the review gate to `mode=implement` tasks when `review=true` (per task) or `PUPPETMASTER_REVIEW_GATE` (globally), ordered **last** so a no-op or test-failing task never pays for a judge call. Opt a single task out with `review=false` / `allow_unreviewed`. Cost controls: bounded diff (`max_diff_chars`), deterministic per-task `sample` fraction for spot-check mode on large swarms.
- **Objective escalation (`puppetmaster/orchestrator.py`).** A review rejection now re-routes the task one capability tier up (`_auto_review_escalate` / `_reroute_failed_review`), keyed off the **review GATE result** rather than self-reported confidence â and therefore **on by default**, unlike the confidence path. Bounded by `_MAX_ESCALATION_ATTEMPTS`; a routing artifact records each upgrade.
- **Fail-closed reachability fix.** A review-rejected task is FAILED, which would have made `_run_workers` raise (fail-closed) *before* the escalation sweep ran â leaving the better model no turn. `_review_pending_reroute_ids` treats a rejected task with remaining budget as "pending re-route" (like a recoverable failure) so escalation gets its turn; once the budget is exhausted the job still fails loudly. (Caught by the design swarm's redteam pass and covered by a regression test.)
- **Known limits.** The guarantee is only as strong as the judge you point at it â it's a quality bar, not a proof of correctness; pair it with a `command`/test gate for objective checks. The judge reads a bounded slice of large diffs. Capability scores remain hand-authored (no feedback loop into routing â deliberately not built). With the cursor platform lock + plan-billed models, judge calls bill against the plan ($0 marginal); on api-billed models a rejection's re-implementation is real out-of-pocket spend, capped at the escalation bound.

## v0.9.17

**Global (user-level) auto-invocation hooks â cover every repo without re-running setup per project.** v0.9.16 installed hooks per-workspace (`.cursor/hooks.json` / `.claude/settings.json`), which only protects the repo you ran `setup` in. This adds a `global` scope that writes user-level hooks to `~/.cursor/hooks.json` and `~/.claude/settings.json`, so a single install makes the host agent delegate-aware in *every* repo the user opens. No breaking API changes; full suite **472** green + the E2E stress harness (`bench/stress_invocation.py`) extended with global-scope checks.

- **`puppetmaster install-hooks --global`** and **`puppetmaster setup --global-hooks`** install at user scope instead of the workspace. Only the base directory differs between scopes â the `.cursor` / `.claude` subpaths are identical â and the hook command is an absolute `python -m puppetmaster invocation-gate` (no relative script path), so a user-level Cursor hook (which Cursor runs from `~/.cursor/`) resolves the same as a project one. Idempotent and non-destructive at both scopes; an unknown scope is a loud error rather than a silent no-op.
- **`setup` reports the scope it used** and nudges toward `--global-hooks` when it installed per-repo, so the broader option is discoverable.
- Added 5 focused tests (global writes under `~` not cwd, idempotent + labeled, unknown-scope error, `install-hooks --global`, `setup --global-hooks`) plus a global round-trip in the stress harness.

## v0.9.16

**Auto-invocation: make host agents reach for Puppetmaster on their own, with as little user prompting as possible.** The #1 field complaint was that Cursor / Claude Code / Codex grind multi-file work inline unless the user manually reminds them to delegate â the soft rule text Puppetmaster writes decays with context distance and task momentum. This release adds a layered, classifier-gated enforcement system on top of the rules: a pure delegation gate, deterministic host hooks, and an optional provider proxy â wired into `setup` so a fresh install gets it all. Honest about the ceiling: universal *deterministic* invocation is impossible on closed harnesses (you can't sit on Cursor's provider wire or force an MCP call), so the design is explicitly tiered â soft everywhere, hard where hooks/proxy exist â and fully kill-switchable. No breaking API changes; full suite **467** green + a 6-stage end-to-end stress harness (`bench/stress_invocation.py`).

- **The delegation gate (new `puppetmaster/invocation_gate.py`).** `should_delegate(prompt) -> DelegationDecision` reuses the router's existing pure-function classifier (`classify_capability_needed`) â one capability heuristic in the codebase, no second model, no LLM call, microsecond-scale. It layers the delegate-vs-inline *policy* on top: a trivial-task carve-out first (typos / renames / format / one-liners / quick factual questions stay inline), a conservative default threshold (60), explicit `use puppetmaster` / `do it inline` overrides, a broad-scope override that catches *implied* multi-file work (audit / refactor / migrate / trace / data-flow), and `infer_role_and_verb` mapping each prompt to the right Puppetmaster verb. Dry-run it with `puppetmaster should-delegate "<prompt>"`.
- **Deterministic host hooks (new `puppetmaster/hook_runner.py` + `puppetmaster/hook_installers.py`).** `puppetmaster install-hooks` writes idempotent, non-destructive entries into Cursor's `.cursor/hooks.json` and Claude Code's `.claude/settings.json`. On prompt submit they **inject** a "delegate now with `<verb>`" directive; on a broad native tool call (Grep / Glob / built-in Task / repo-wide shell search) they **deny-redirect** to the Puppetmaster / CodeGraph equivalent â always exempting `puppetmaster_*` and focused reads. Each hook shells into `python -m puppetmaster invocation-gate`, stays import-light, and **fails open** so a hook can never wedge the host session.
- **Optional provider proxy (new `puppetmaster/provider_proxy.py`).** A zero-dependency OpenAI-compatible local proxy (`puppetmaster proxy`) for the API-key / SDK clients that closed harnesses can't hook â runs the gate on inbound prompts and either *advises* (synthetic local delegate reply, no upstream) or *injects* a system directive and forwards to a vetted upstream. An HTTPS + loopback allowlist refuses to forward keys to an arbitrary host. Headroom's `wrap` / proxy referenced as transport prior art only â not adopted (its compression / memory / code-graph layers overlap what Puppetmaster already owns).
- **Sharper soft layer + one-shot setup.** `install-rules` now tells the agent to prefer Puppetmaster *before* native Grep/Glob/Task and to run the gate when unsure; the `puppetmaster_*` MCP tool descriptions self-advertise against the built-in Task tool. `puppetmaster setup` gains a 7th step that installs the hooks, so `pipx install -U puppetmaster-ai && puppetmaster setup` provisions the whole stack. Global kill switch: `PUPPETMASTER_AUTO_INVOKE_DISABLED=1` (alias `PUPPETMASTER_INVOCATION_GATE_DISABLED=1`); tune the bar with `PUPPETMASTER_AUTO_INVOKE_THRESHOLD`.
- Added 28 focused tests (gate policy, hook payload translation, proxy logic + upstream allowlist, idempotent + non-destructive installer, `setup` step gating); full suite **467** green.

## v0.9.15

**Windows hotfix for v0.9.14's per-worktree port isolation.** The B1 `reserve_port` probe set `SO_REUSEADDR`, which has inverted semantics on Windows â it lets `bind()` succeed *over* an actively-listening socket, so the liveness check reported a busy port as free and `reserve_port` handed back occupied ports. On Windows, collision avoidance was effectively a no-op. The probe now only sets `SO_REUSEADDR` on POSIX (where it correctly distinguishes a live listener from a reclaimable `TIME_WAIT` socket); Windows uses the default exclusive bind, which already fails on an occupied port. Verified green on the `windows-latest` CI matrix. POSIX behavior is unchanged. No API changes.

## v0.9.14

**Data-loss guards, parallel-worktree isolation, and progress-aware lifecycle â the safety pass on top of v0.9.13's loud-failure work.** A real multi-worktree migration session surfaced the next tier of sharp edges: state GC that could in principle reach the active worktree, fixed ports that collided when many worktrees ran at once, "implement" tasks that could complete without a diff, generated artifacts polluting worker commits, and long-but-healthy workers killed by a flat timeout. This release hardens the destructive paths, isolates per-worktree runtime, makes completion honest about whether work actually landed, and adds a generic seam for "validate only affected specs." No breaking API changes; full suite **439** green + a 10-scenario end-to-end stress harness (`bench/stress_new_features.py`).

- **State deletion can't escape its job tree (D1) â `puppetmaster/store.py` + `sqlite_store.py`.** `delete_job` now routes through a `_assert_safe_job_dir` containment guard that refuses any path resolving outside the store's jobs root (traversal/symlink/`..`), so a malformed job id can never delete unrelated state. The CLI `gc --force --all-projects` sweep additionally **never hard-deletes the active worktree's own state** â the current project is reported dry-run-only even under a machine-wide force sweep, while other projects reap normally.
- **Per-worktree port isolation (B1) â new `puppetmaster/ports.py`.** Workers no longer share a fixed port. A deterministic hash maps each worktree to a port block (range capped below 32768 to stay clear of the Linux ephemeral range), and a `reserve_port` bind-test-and-increment finds an *actually free* port from that hint â collapsing observed collisions at 16 parallel worktrees from a measured rate to zero by falling back to an OS-assigned port when a block is busy. Injected into the Cursor and Claude adapter subprocess env via `apply_worktree_ports`.
- **Implement tasks must show a diff (A3) â `puppetmaster/gates.py`.** `mode=implement` tasks now default to `require_diff`, so a worker can't report `COMPLETE` after a silent no-op; opt out explicitly only when a no-diff outcome is legitimate.
- **Declarative write-scope + cross-worker conflict prediction (B3/C1) â new `puppetmaster/conflicts.py` + a `write_scope` gate.** A task can declare the path globs it's allowed to touch; the gate fails a worker that writes outside its declared scope. Before launch, the orchestrator predicts overlapping write scopes across parallel tasks and emits a conflict-warning artifact so colliding edits surface up front instead of as a merge surprise.
- **Generated artifacts stay out of commits (C2).** The `committed` gate's auto-commit accepts an `exclude` list: matching paths are unstaged and appended to `.gitignore` instead of being committed, so build output / caches / logs don't pollute a worker's diff.
- **Progress-aware worker timeouts (A4) â `puppetmaster/orchestrator.py`.** The flat `process.wait` is replaced by an adaptive wait that extends a worker's deadline while it's demonstrably progressing (rising event count) and still hard-kills a genuinely wedged worker at a cap â long, healthy runs no longer die on the clock, and stuck ones still get reaped with a clear timeout artifact.
- **Honest terminal-quality signal (A2/F2).** `status` and run completion now surface an `outcome` block â run quality plus whether a diff and a commit are actually present â so a "completed" job that produced nothing is visible at a glance instead of masquerading as success.
- **"Validate only affected specs" seam (B2) â new `puppetmaster/affected.py` + `puppetmaster affected` CLI.** Puppetmaster supplies the changed set (explicit, stdin, or `git diff` range); you supply the changed-fileâspec mapping via declarative rules (with `{stem}`/`{dir}` templating and glob resolution) or a command. Resolves the affected spec/test paths generically without Puppetmaster guessing anyone's test layout.
- **Carries the prior in-flight batch:** `partial_summary` phrasing, collapsed/quieter `logs` output, honest MCP `launcher_pid` reporting, worker memory-distillation in the adapters, and a `--no-edit` run flag â all previously uncommitted, now shipped together.

## v0.9.13

**Loud failures, non-bypassable completion gates, and honest token metering â driven by a long real migration session (35 jobs / 37 workers / 18 worktrees).** The throughline of the field report: Puppetmaster's orchestration was solid but its failure modes were too quiet â silent no-ops on a dirty tree, workers that "succeeded" without committing, degraded SDK results indistinguishable from empty ones, and no token truth for the dominant plan-billed runtime. This release makes failures loud, bakes in an anti-drift gate, meters consumption across every adapter, and adds lifecycle tooling for efforts that sprawl across many worktrees. No breaking API changes.

- **Zero-work runs fail loudly (#1, #10).** A worker that refused to run (`result="blocked"`, e.g. a dirty worktree) or produced only verification/degraded artifacts no longer reports `COMPLETE`. A new `_blocked_verdict` veto forces such tasks to `FAILED`, a built-in `assess_run_quality` classifies every run `ok`/`degraded`/`empty`/`blocked`, and the CLI prints the verdict and exits non-zero so a "completed" job that did nothing can't masquerade as success.
- **Non-bypassable completion gates (#2, #11) â new `puppetmaster/gates.py` + `ArtifactType.GATE`.** An agent can't mark a task `COMPLETE` unless its post-conditions hold: `require_diff` (an edit task must produce a diff), `command` (a semantic oracle must exit 0), `ratchet` (a monotonic metric the runtime owns and only ever tightens â gaming the scalar gets caught by the oracle), and `committed` (clean tree, with optional runtime-performed commit + author). Each gate emits a `GATE` artifact so audits explain exactly why a task passed or failed. **New `puppetmaster gate` CLI + `puppetmaster_gate` MCP verb** replay the same gates against any working tree on demand, for a parent agent or CI.
- **Honest token metering, now universal (#5, #6).** Per-run `tokens_in`/`tokens_out` are captured even when marginal cost is `$0` (plan-billed): measured from the SDK usage object where available, else a clearly-flagged `tokens_estimated` char/4 approximation. Wired through **every adapter** â Cursor and Claude Code via the runner's JSON `usage`, Codex via `turn.completed.usage`, OpenAI via the API `usage` block â so the dominant runtime is no longer invisible. Pre-flight router numbers are now explicitly labeled routing-only estimates, never presented as consumption.
- **Salvage degraded stdout + loud liveness (#3, #9).** When SDK capture comes back empty but the structured result is sitting in raw stdout, the analyze path re-parses stdout before declaring a degraded run. `status` now prints a glanceable liveness verdict (pid alive? heartbeat age?) so a wedged job screams instead of quietly showing `running`.
- **Workers can self-serve the CodeGraph CLI (#4).** Every worker subprocess is handed a `PYTHONPATH` that puts this install first (`inject_worker_cli_env`), so a worker's `python -m puppetmaster codegraph â¦` resolves the same subcommands the parent has instead of a stale pip build.
- **Effort rollup + state GC (#7, #8) â new `puppetmaster/lifecycle.py`.** Jobs spread across many worktrees can be tagged with one `effort_id` (`PUPPETMASTER_EFFORT_ID` / `run --effort`) and aggregated with **`puppetmaster rollup`** (jobs/artifacts/cost/tokens across every project state dir; **`puppetmaster_rollup`** MCP verb). **`puppetmaster gc`** reaps durable state for old terminal jobs so per-worktree state dirs stop piling up â dry-run by default, `--force` to delete, `--all-projects` to sweep the machine (**`puppetmaster_gc`** MCP verb).
- **Windows store hardening.** `read_json`/`write_json` retry briefly on a Windows sharing-violation (`PermissionError`) to fix a flaky CI file-lock race under concurrent worker I/O.
- Added ~30 focused tests (gates, quality verdicts, token aggregation, salvage/liveness, lifecycle GC/rollup, universal Claude metering, gate-replay CLI, gc/rollup/gate MCP verbs); full suite **416** green.

## v0.9.12

**Field-report fix pass: a dead orchestrator can no longer masquerade as a running job, and the run/CLI surface stops hiding read-only swarms and silent worker output.** Driven by a real JAD UI migration session where a backgrounded orchestrator got reaped and left its job wedged in `running` forever, `show` crashed with a raw `Errno 2`, and an analysis swarm's `implement` role wrote nothing while looking like it should. Eleven grounded fixes; no breaking API changes.

- **Stalled-job liveness + reaper (new `puppetmaster/liveness.py`).** The orchestrator now stamps a heartbeat sidecar (`orchestrator.json`: pid/host/time) and refreshes it across worker batches. A new reaper transitions a dead-orchestrator job `running -> stalled` (new `JobStatus.STALLED`) when its pid is provably gone â or when no task holds a live lease and nothing has progressed past `PUPPETMASTER_STALL_AFTER_SECONDS` (default 180) â and **auto-requeues lease-expired tasks** so no manual `recover` is needed. Wired into `status`/`jobs`, plus a new `reap` command. A dead job is never reported as live again.
- **`finalize` / `wait` / graceful `show`.** `show` now degrades to a live preview with a friendly "job not finalized â run `finalize`" note instead of a raw `[Errno 2] â¦ stitched.md`. New `puppetmaster finalize <job>` force-stitches and completes a job whose orchestrator died before stitching. New `puppetmaster wait <job> --timeout` blocks until `complete`/`failed`/`stalled` and exits non-zero on the bad states; `await` now treats `stalled` as terminal.
- **Honest swarm mode banner.** A read-only analysis run no longer looks like it edits code: a mode classifier + one-line banner (`mode=analysis (read-only)` vs `mode=edit`) prints on `run`/`cursor`/`claude`/`codex`/`openai` and emits a `job.mode` event; the analysis-swarm `implement` role is documented as plan-only.
- **`cursor --implement` streams progress.** Implement runs tee stdout/stderr to a live sidecar log line-by-line with a `still working` heartbeat every 30s â no more 0-byte-log-looks-hung. Worker startup failures now leave a trace (`startup_error-*.log` + `worker.startup_failed` event) instead of vanishing.
- **Router on direct adapters.** `cursor`/`claude`/`codex`/`openai` gain `--auto-route` (+ `--routing-policy` / `--max-cost-usd` / `--min-capability`), pinned to the invoked adapter, so a direct run emits a ROUTING artifact + cost stamp like a swarm does.
- **Quality-of-life.** `codegraph` passthrough accepts `--cwd`/`--timeout` after the subcommand (e.g. `codegraph init --cwd â¦`) and disables child pagers when stdout isn't a TTY. New `mcp doctor` distinguishes a dropped stdio pipe (daemon healthy â restart MCP in Cursor) from a genuinely dead server.
- Added 11 focused friction-fix tests; full suite **388** green.

## v0.9.11

**User-feedback pass: fresh-perspective audits, delegate-first agent rules, and first-class Codex verbs.** Driven by field reports that PM audits were inheriting their own prior conclusions (circular self-evaluation) and that IDE chat agents (e.g. JetBrains AI Chat + Codex) kept solving multi-step tasks inline instead of delegating. This release makes evaluative and swarm runs judge fresh by default, hardens the rules `install-rules` writes from a soft nudge into a delegate-first directive, and promotes the existing Codex CLI adapter to first-class MCP verbs. No breaking API changes.

- **Audits/reviews now run with a fresh perspective by default** â evaluative roles (`audit`, `redteam`, `review`, `conflict-auditor`, `test-coverage-reviewer`, â¦) no longer inherit prior promoted conclusions, which previously let an audit anchor on the very claims it was meant to test. Added a `disable_memory` payload override (`True` â always fresh, `False` â always inject, absent â role-based). Implement runs still receive memory for continuity.
- **Swarm runs default to a fresh perspective** â `puppetmaster_start_swarm` / `puppetmaster_start_cursor_swarm` (the read-only analysis entry points) stamp `disable_memory: true` on every worker unless the caller passes `disable_memory: false`; the CLI `run` verb gains `--disable-memory` / `--enable-memory`.
- **Hardened delegate-first agent rules** â `puppetmaster install-rules` now writes a trigger convention (`Use Puppetmaster to â¦` / `PM this â¦`) and a delegate-first gate for multi-file/audit/refactor work, with a tight inline carve-out for trivial edits and a native-tooling fallback. One change updates the Cursor `.mdc`, `AGENTS.md`, Codex instructions, and `CLAUDE.md` alike.
- **First-class Codex MCP verbs** â `puppetmaster_codex` and `puppetmaster_start_codex` mirror the Claude/OpenAI worker verbs, driving the existing `codex exec --json` CLI adapter directly instead of only via `start_implement --adapter codex`.
- Full suite **377** green; `ruff check puppetmaster/` clean.

## v0.9.10

**Workers can now self-serve CodeGraph mid-task; plus the deferred lint cleanup.** Puppetmaster runs each worker in a hermetic SDK sandbox, so CodeGraph reaches workers as an injected one-time context snapshot rather than as live tools â which meant reverse-dependency / blast-radius checks fell back to ripgrep/git once the snapshot went stale. This release tells workers they can refresh that view themselves. No sandbox or behavior change to the orchestrator.

- **Workers told they can refresh their own CodeGraph view.** Every adapter (cursor/claude/codex) injects CodeGraph through one helper, `codegraph_prompt_section`. It now instructs workers that the snapshot is a one-time view and that they can refresh or expand it on demand â to trace callers, reverse dependencies, or a change's blast radius â via the ABI-safe `python -m puppetmaster codegraph search/context/affected` CLI they can already shell to, with a graceful ripgrep/git fallback when the CLI isn't importable in the worker's environment. This is prompt-level guidance only: no change to the `settingSources: []` sandbox and no per-worker MCP boot.
- **Lint cleanup (carried over from the v0.9.9 cycle).** Cleared the pre-existing ruff errors that predated the audit work: hoisted `dashboard.py`'s models/store/stitcher imports to the top of the module (E402) and moved `worker_runtime.py`'s `SwarmStore` import under `TYPE_CHECKING` (F821, zero runtime cost with `from __future__ import annotations`). `ruff check puppetmaster/` is now clean.
- Added `test_codegraph_prompt_section_advertises_self_serve_cli`; full suite **368** green.

## v0.9.9

**Fifth-pass audit: fixes two store regressions the v0.9.8 optimization pass introduced, plus parity hardening.** A follow-up CodeGraph + review swarm against this repo caught that two of the v0.9.8 store changes diverged the SQLite backend from the file backend. This patch restores exact cross-backend parity (with one verified repro fixed) and tightens the new batch APIs. No public API changes.

- **REGRESSION fix â SQLite `retrieve_memory` multi-term queries silently dropped results.** v0.9.8 pushed each query term into SQL as a separate **ANDed** `instr(lower(data), ?)` clause, so a record had to contain *every* term to be fetched â while the file backend keeps any record matching *any* term (score > 0). A two-term query like `"workers nonexistent"` returned matches on the file store but **0 rows** on SQLite. The term clauses are now combined into a single **OR** group, AND'd with the exact-match filters, so SQL is a pure superset prefilter and the existing Python scoring stays authoritative â results now match the file backend exactly.
- **REGRESSION fix â `save_artifacts` event atomicity.** v0.9.8's batch `save_artifacts` wrote all artifact rows in one transaction, then emitted `artifact.saved` events afterward in separate transactions; a crash in between could leave artifacts durable with missing events (unlike `save_tasks`, which writes rows + events atomically). `save_artifacts` now inserts the event rows via `executemany` in the **same** transaction as the artifact upserts.
- **Parity â batch list methods.** The `SwarmStore` base defaults for `list_tasks_for_jobs` / `list_artifacts_for_jobs` now de-duplicate `job_ids` (first-seen order) to match the SQLite overrides; the contract (dedup, no per-job ordering guarantee) is documented on the base methods.
- **Scale â chunked `IN` lists.** `get_artifacts_by_ids` and `list_artifacts_by_type(job_ids=...)` now use the `_chunked` (900) helper so very large id/job windows can't exceed SQLite's bound-variable limit.
- Added four focused parity/edge tests (multi-term memory parity across backends, batch `artifact.saved` event emission, duplicate-`job_id` dedup, chunked `IN` queries); full suite **367** green.

## v0.9.8

**CodeGraph-driven performance audit pass: N+1 query elimination, hot-path optimization, and dead-code cleanup.** A fourth-pass audit (run through Puppetmaster's own CodeGraph + review swarm against this repo) surfaced a batch of read-amplification and recompute issues; this release fixes the high-confidence ones with batched store APIs and per-tick snapshots, plus the usual lint/dead-code sweep. No behavior changes â store contract preserved across both backends.

- **N+1 query elimination across the orchestrator, CLI, audit, and stitcher.** `_reroute_low_confidence` was calling `_latest_verification_confidence` once per completed task, and that helper re-ran `list_artifacts(job.id)` on *every* call â O(tasks Ã all-artifacts) per reroute pass. It now loads artifacts once and builds a `task_id â latest-verification-confidence` map. `cli.artifact_job_id` no longer scans every job calling `list_artifacts` per job; a new `get_artifact_job_id()` store method does a single indexed `SELECT job_id FROM artifacts WHERE id = ?` under SQLite (file backend keeps a direct existence check). `audit.collect_records` now batches via new `list_tasks_for_jobs()` / `list_artifacts_for_jobs()` (SQLite uses chunked `WHERE job_id IN (...)`) instead of two reads per job. Task creation and routing-artifact emission use new batch `save_tasks()` / `save_artifacts()` (SQLite `executemany` + matching events in one transaction) rather than a transaction per row; stitching uses a new batch `promote_memories()`. Every new method is on the `SwarmStore` base with a default loop implementation so both backends satisfy the contract.
- **Hot-path / resource optimization.** The daemon wait loop (a 0.2s poll) now takes one tasks snapshot and one artifacts snapshot per tick and passes them into `_has_hard_failure`, `_daemon_settled`, and `_recoverable_failure_by_task` instead of each re-reading and re-deserializing full state. Router signal patterns (`_HARD/_EASY/_VISION/_DETAILED_VISION_SIGNAL_PATTERNS`) are precompiled with `re.compile()` at module load instead of recompiling on every routing call. The reads/usage ledger loaders (`reads_log.py`, `codegraph_usage.py`) stream the JSONL line-by-line instead of `read_text().splitlines()` so a long-lived log doesn't allocate the whole file on every savings report. `retrieve_memory` pushes term filters into SQL (`instr(lower(data), ?)`) so filtered-out rows aren't JSON-decoded.
- **Dead code & lint.** Removed the unreferenced `codegraph_status_line()` and the legacy `_CODEGRAPH_AUTOHEAL_STATE` alias; dropped unused imports (`CODEGRAPH_COMMAND` in `mcp_server`/`codegraph_index_runner`, `AdapterInfo` in `diagnostics`, `Any` in `installers`, `field` in `savings`); `redact_secrets` returns its final substitution directly (RET504).
- Added `test_batch_store_methods_across_backends` covering the new batch/lookup APIs on **both** the file and SQLite backends; full suite **363** green.
- *Known limits:* the memory-search optimization is the conservative version only â no FTS5 index was added this pass (deferred as too invasive), so very large memory tables still do a full candidate scan after the cheap SQL prefilter.

## v0.9.7

**CodeGraph Node-ABI self-heal + ABI-safe CLI passthrough; removed the stale Cursor extension.**

- **CodeGraph now self-heals the better-sqlite3 Node-ABI break instead of just hinting about it.** The recurring Cursor footgun: a bare `codegraph` call from your shell runs under your shell's Node, whose ABI differs from Cursor's bundled Node that compiled `better-sqlite3`, so it dies with `NODE_MODULE_VERSION` / "compiled against a different Node.js version" (or silently drops to slow WASM). Every CodeGraph call routed through `run_codegraph_cli` (the `puppetmaster_codegraph_*` MCP tools and the new CLI passthrough) now detects that failure, rebuilds the native binding against Cursor's Node, and retries â no manual `repair-codegraph` needed. Opt out with `PUPPETMASTER_CODEGRAPH_AUTOHEAL=0`. Hardening: the trigger uses a **strict** ABI-load signature (`NODE_MODULE_VERSION` / "compiled against a different Node") so an unrelated non-zero exit can't kick off an expensive `npm rebuild`; the rebuild is **claimed under a lock** so concurrent MCP worker threads run at most one at a time; the command is **only retried when the rebuild succeeds**; a *failed* rebuild is gated by a 5-minute cooldown instead of permanently wedging the process, while a *successful* one latches for the process lifetime; and auto-heal is skipped when a custom install is pinned via `PUPPETMASTER_CODEGRAPH_NODE`/`_JS`. The native-broken backend detector still recognizes the hard module-load error surface, not just the WASM-fallback status line.
- **New `python -m puppetmaster codegraph <args>` passthrough.** Runs the CodeGraph CLI under Cursor's bundled Node (via `resolve_codegraph_invocation()`) with the same auto-heal, so `status` / `search` / `context` / `init --index` / etc. work regardless of your shell's Node. By default the passthrough imposes **no timeout** (so long ops like `index` / `affected` aren't cut off at the 30s context default); cap it with `--timeout SECONDS`, and pass CodeGraph's own flags after a literal `--` (e.g. `codegraph -- --version`). This is now the documented MCP-down fallback (AGENTS.md + rules updated); the old guidance to run a bare `codegraph â¦` was the source of the ABI error. `codegraph_available()` also returns true when the Cursor-Node invocation resolves even if the global shim isn't on PATH, and that lookup (which shells out to `npm root -g`) is now memoized so repeated availability checks don't re-probe the filesystem.
- **Removed the Cursor/VS Code extension (`cursor-extension/`).** It was stuck at `0.2.0-beta.1` with a command set predating implement/routing/savings/platform-lock, and added a Node CI leg plus eight doc references for no current value. The MCP tool surface is the supported Cursor integration. (Note: this removes the source only; any published marketplace listing must be unpublished manually.)
- Tests added for auto-heal trigger/skip/disable, strict-predicate gating, env-pinned skip, one-at-a-time + cooldown claim, retry-only-on-success, passthrough routing/no-timeout, and shim-less availability; full suite green.

## v0.9.6

**Cross-platform implement + an audit pass of hardening, correctness, and store performance.**

- **Implement is no longer Claude-Code-only â Cursor can ship code, and a generic `implement` verb routes to whatever platform you're locked to.** Previously a cursor-only platform lock could plan/review/analyze but not implement: the Cursor adapter only ran read-only analysis and the MCP path hard-coded `--dry-run`. Now the Cursor adapter has a full-edit **implement mode** (`payload.mode="implement"`) that mirrors the Claude/Codex contract â clean-worktree guard (override `payload.allow_dirty`), the agent edits files, and the resulting `git diff` is captured as a `PATCH` artifact (partial diffs are still captured on timeout/failure so work isn't lost). New surfaces: CLI `puppetmaster cursor --implement [--allow-dirty]`; MCP `puppetmaster_cursor_implement` / `puppetmaster_start_cursor_implement`; and a platform-agnostic `puppetmaster_start_implement` that picks the enabled full-edit adapter (cursor preferred, then claude-code), rejecting an explicitly-requested adapter that the lock disables.
- **Dashboard binds loopback-only by default.** The unauthenticated dashboard now refuses to bind to a non-loopback host (which would expose durable job state to the local network) unless `allow_external=True` / `--allow-external` / `PUPPETMASTER_DASHBOARD_ALLOW_EXTERNAL=1` makes the exposure a deliberate choice.
- **Orchestrator: no orphaned prerequisite workers.** When a prerequisite worker batch times out or one fails mid-batch, the remaining workers are now terminated (then killed) in a `finally` instead of being left to outlive the job.
- **Self-heal picks the *latest* recoverable failure per task.** `_recoverable_failure_by_task` now compares `created_at` so a stale failure reason can't win over a newer one produced by a retry.
- **Store correctness: torn-write and double-claim fixes.** SQLite `save_task` now writes the task row and its `task.saved` event in a single transaction (no crash window that leaves state with no event). `release_lock(owner=â¦)` only unlinks a lock the caller actually holds, so a late/stale caller can't free another worker's lock and let a second worker double-claim a task. Malformed persisted `confidence` values are coerced to `0.0` instead of crashing memory retrieval.
- **Store performance.** Idempotent SQLite `init()` short-circuits after first run; added `idx_tasks_job_id`, `idx_artifacts_job(id)`, and `idx_artifacts_type`; `last job` is a single indexed query; new `count_artifacts` / `get_artifacts_by_ids` / `list_artifacts_by_type` let status snapshots, the artifact feed, and the savings ledger avoid deserializing every artifact of every job; the claim sweep resolves dependencies from one in-memory task map instead of re-fetching each dependency. `schema_version` is no longer blindly overwritten on init, so a DB written by a newer Puppetmaster is surfaced by `schema_status()` rather than masked.
- Tests added across the implement feature and the store/orchestrator hardening; full suite **345** green.

## v0.9.5

**Cumulative savings ledger + counterfactual dollar headline.** A read-only, local, numbers-only receipt for what Puppetmaster actually saved â measured routing dollars, a counterfactual "avoided spend vs metered APIs" figure, CodeGraph exploration estimates, reliability counts, and $0 follow-up reads. Core stays emission-free; the org-wide rollup lives in a separate private plugin. Also fixes a routing baseline honesty bug and a savings double-counting bug surfaced by live benchmarks.

- **Cumulative savings ledger (`puppetmaster savings`).** A read-only, local, numbers-only receipt for what Puppetmaster actually saved â built so the value is auditable, not asserted. Two measured pillars: (1) **routing dollars saved**, where every routing decision now snapshots a `baseline_cost_usd` (the strongest model you could've used, same tokens) *at decision time* so the ledger compares like-for-like with no recompute drift; only cost-optimizing policies (`balanced`/`cheap`) count, while `quality`/`escalating` show as deliberate spend, never as a loss. (2) **CodeGraph exploration**, via a new global usage log that captures every query through the `puppetmaster_codegraph_*` tools â from *any* platform's agent, not just swarm jobs â recording context tokens fed (measured) plus avoided directory-crawl tokens (estimate, stated baseline). Plus a **reliability** line (real counts, never dollarized): tasks auto-recovered off a dead/unfunded provider and tasks re-run for confidence, read straight from existing fallback/escalation artifacts. Plus **$0 follow-up reads** â a numbers-only count of user-facing result reads (`show`/`artifacts`/`partial_summary`/`feed`) served from durable state at zero model cost; instrumented at the command entry points only (never the store's internal reads) so it can't over-count, and the streaming `feed --follow` long-poll is excluded. Plus a derived **`metrics`** block (rates, no $) for org dashboards â `capability_match_rate`, `escalation_rate`, `fallback_rate`, `reuse_reads_per_job`, `context_tokens_per_job`, each over an explicit `sample` denominator and `null` (never a misleading `0`) when the denominator is empty. Emits nothing over the network. `--window DAYS`, `--all-projects`, `--json`. Tune the estimate with `PUPPETMASTER_EXPLORATION_BASELINE_TOKENS` / `_PRICE_PER_MTOK`; disable the usage log with `PUPPETMASTER_CODEGRAPH_USAGE=0`.
- **Counterfactual "avoided spend" dollar headline.** `savings` now reports a `counterfactual` block that prices the exact token volume you actually routed against a single reference model at metered API rates and subtracts what the work actually cost (`avoided_usd = naive_cost_usd - actual_cost_usd`). On a plan-billed setup actual â $0, so the avoided figure â the naive cost â the big, monotonically-growing number leadership asks for, while staying honest: it's labeled a counterfactual ("what this would have cost on `<reference>` at API rates"), never "cash off your bill". Reference defaults to the highest-capability *priced* model in the registry; override with `PUPPETMASTER_COUNTERFACTUAL_MODEL`. An unpriced reference yields $0 and says so. Computed from the `estimated_tokens_in/out` already stored on each routing artifact â no schema change, no network emission. The org-wide rollup of this number lives in a separate private plugin so the public package stays emission-free.
- **Routing double-counting fix.** `collect_routing_records` now dedups `created_by="router"` artifacts by `task_id`, so a re-dispatched task can't inflate savings dollars or counts â surfaced by a live cursor-only review swarm.
- **Routing baseline honesty fix.** The decision-time savings baseline is now snapshotted from the *same eligible candidate set the pick is drawn from* â after every hard constraint (platform lock, required tags, cost cap, billing gate), not just platform lock. Previously a constrained run (e.g. `required_tags`, or `allow_api_billing=False`) could be measured against a model it could never actually have run, which both under-reported savings on a tag-restricted run and risked *over*-reporting them when the strongest model was billing-gated out. Surfaced by a live routing benchmark. `capability_match_rate` is now judged by model **identity** (ran a model other than the strongest available) rather than by dollars, so it stays meaningful for plan-billed shops where every model is $0. +3 regression tests.

## v0.9.4

**Routing self-audit + docs polish.** Closes the routing loop: a read-only recommender that reads back the artifacts you already store and tells you whether your capability scores still match reality â proposing conservative `models.json` changes you apply by hand. Also adds the "a layer above your agents" diagram to the README.

- **Routing self-audit (`puppetmaster audit`).** A read-only recommender that aggregates the routing/escalation/verification artifacts you already store and reports how each model *actually* behaved (picks, mean confidence, escalation rate, spend). It proposes conservative `models.json` score changes only for the defensible case â an under-delivering model that keeps getting escalated away from or finishing with low confidence â and lowers its score so harder work routes elsewhere. "Over-used" (a strong model on trivial work) is flagged but never auto-adjusted, since proving a cheaper model would've sufficed needs a counterfactual this audit doesn't run. Dry-run by default; `--apply` writes the diff. `--window DAYS` scopes it to recent jobs. Human stays in the loop â the registry is your assertion, not the audit's.

## v0.9.3

**Confidence-based mid-run escalation.** The counterpart to auto-fallback: when a cheap model finishes a task but isn't sure of itself, re-run it one capability tier up before accepting the result â directly addressing "tasks that look simple turn out hard once a worker is in them." Off by default so the cost-saving default is untouched. Also drops the internal `TALKING_POINTS.md`.

- **Confidence-based mid-run escalation** (opt-in). Static upfront routing can under-provision â a task that *looks* simple can turn out hard once a worker is in it, and the cheap model it was routed to says so via a low-confidence `VERIFICATION` artifact. When a confidence floor is configured (`$PUPPETMASTER_ESCALATE_CONFIDENCE=0.7` globally, or per-task `payload.min_confidence`), the orchestrator now re-dispatches a COMPLETE-but-low-confidence task to the cheapest **strictly stronger** funded + platform-enabled model and re-runs it *before* the result is accepted. **Off by default** so the cost-saving promise holds unless you opt in; bounded by `_MAX_ESCALATION_ATTEMPTS` (a task already on the top tier is left as-is); only escalates router-placed tasks (never a hand-pinned model); respects the platform lock and billing posture exactly like auto-fallback. Each escalation writes a `router-escalation` ROUTING artifact (with `escalated_from_model`, `escalated_from_confidence`, `confidence_threshold`) and emits a `router.auto_escalate` event; the local dashboard's reroute panel now surfaces both fallback and escalation. +8 tests; full suite **311** green.
- **Removed `TALKING_POINTS.md`** â it was an internal positioning/messaging cheat-sheet not meant to ship publicly. Dropped the file and the references to it in `README.md`, `bench/README.md`, `docs/CLAIMS.md`, and `docs/CODEGRAPH.md`. The defensible-numbers source of truth remains [docs/CLAIMS.md](CLAIMS.md) + the harnesses in [`bench/`](../bench/).

## v0.9.2

**Platform lock + launch packaging.** Lock Puppetmaster to the platforms you actually pay for (so a stray Claude Code / Codex login can never be picked behind your back), plus the security doc, positioning comparison, and self-healing README hero that make it launch-ready.

- **Platform lock â restrict Puppetmaster to the platforms you actually pay for** (`puppetmaster/platform_lock.py`, `puppetmaster platform â¦`). Single-platform users (e.g. a Cursor plan and nothing else) can now hard-lock routing to one adapter so a stray Claude Code / Codex login can never be picked, auto-discovered, or used for fallback â even if its CLI is installed and funded. Free-tier bouncers can flip several on and rotate across them. New CLI: `platform status` (shows each platform on/off + source), `platform only cursor`, `platform enable claude-code codex`, `platform disable openai`, `platform reset`. State is a tiny denylist persisted next to the model registry (`~/.puppetmaster/platform.json`); default is everything-on (no file, zero behavior change for existing users). Env override `PUPPETMASTER_ONLY_ADAPTERS=cursor,openai` wins for CI/ephemeral use. The lock is enforced at **all three** decision points â routing (`TaskSignals.allowed_adapters` rejects disabled adapters with a clear reason), first-run plan-catalog auto-discovery (disabled platforms are never enumerated), and auto-fallback (a failed run never reroutes onto a disabled platform) â and surfaced in `doctor` (`platform-lock` check). Per-task escape hatch via `payload.allowed_adapters`. +11 tests; full suite **303** green.
- **Security & threat model doc** ([docs/SECURITY.md](SECURITY.md)). The "is it safe to hand it my repo and my plan?" answer a skeptical first user looks for before installing: what Puppetmaster can do (spawn agent subprocesses, edit files, run shell, read local auth), how credentials are handled (uses existing auth; keys never inlined/stored â evidence records presence like `cursor_api_key:set`, never values), the exact edit-permission/sandbox model per adapter with dirty-tree guards, the complete network-egress list (only the providers your workers use; telemetry off by default; no phone-home/analytics), data-at-rest (local SQLite only), hardening recommendations, and honest limitations (it orchestrates autonomous agents â auditable and reversible, not risk-free; no independent audit yet). Linked from both indexes.
- **Launch packaging: positioning + a self-healing hero.** Added [docs/COMPARISON.md](COMPARISON.md) â an honest, calibrated side-by-side answering "why this over LangGraph / CrewAI / Claude Agent SDK / native subagents," with an explicit "pick X instead ifâ¦" section (Puppetmaster orchestrates the agent CLIs you already pay for; it isn't a framework for authoring an agent from primitives). Rebuilt the README hero around **two receipts** â ð¸ cheaper (98.8% live OpenAI A/B) and ð self-healing (the live `job_d82715bebc5d` auto-fallback: a `$0` Claude balance â rerouted to `cursor/gpt-5.5` â completed) â so the differentiated, shareable moment is above the fold. Docs index updated; all internal links verified.

## v0.9.1

**Plan-first for everyone, and a probe that proves it.** Closes the gap where only Cursor users got subscription-contained routing and where the live probe only covered API keys â so the "frontier work always rides the subscription you already pay for, and we verify it can actually serve before spending" promise now holds for Claude Code and Codex users too.

- **Live 1-token probe now covers the plan/subscription path, not just API keys.** The probe's whole reason to exist is the funded-*looking* account that's actually exhausted â and for subscriptions that case is real (a Cursor/ChatGPT/Max plan can be authenticated, expose the model, and still be rate-limited or over its monthly allowance). Claude Code (OAuth) and Codex (ChatGPT) already did a real CLI round-trip; the gap was **Cursor**, whose live probe was only a catalog reachability ping. Added `preflight._probe_cursor` â a minimal real generation through the same `cursor_sdk_runner.mjs` the adapter uses â so a plan that's out of allowance surfaces at preflight instead of mid-job. The probe classifier gained plan-side exhaustion markers (rate limit / usage limit / monthly limit / 429 / too many requests), and the block-only-on-definitive-rejection semantics are now shared across all adapters (`_verdict_from_probe`): a probe that can't reach a verdict (node missing, timeout, transient) degrades to an unverified pass, never a false block. *Verified live: `preflight cursor --live` did a real ~7s generation on the developer's plan and returned `live_probe:ok` (a genuine served token, not a catalog ping).*
- **Clean subscription detection (most users are subscribed, so this is the common path).** Plan-first routing only fires if we can *reliably* tell a subscription is signed in. The old heuristics were fragile: Claude Code detection trusted "`~/.claude.json` exists" (but that file stores onboarding/config state and **survives a logout**, a false positive), and Codex detection shelled out to `codex login status` (slow, text-parsed). Now both read the real local auth files directly: Claude Code parses the `oauthAccount` block (requires an `accountUuid`/`emailAddress`, and surfaces `seatTier` + `organizationName` in the detail/evidence), and Codex reads `~/.codex/auth.json` (`auth_mode`/`tokens` â `apikey` is out-of-pocket, `chatgpt` is plan-covered), falling back to `codex login status` only when that file is absent. Deterministic, subprocess-free for the common case, and `doctor`'s `billing:<adapter>` lines now name the actual subscription (e.g. *"signed in via OAuth (max seat, org 'Acme')"*).
- **Plan-first auto-discovery for Claude Code & Codex (curated catalogs).** Cursor was the only adapter that got first-run plan-catalog auto-discovery, because it's the only platform that self-enumerates its models (`Cursor.models.list()`). The two CLI agent loops â Claude Code (OAuth) and Codex (ChatGPT) â expose *billing mode* but no queryable model list, so a Cursor-less user on a Claude Max / ChatGPT subscription still fell off to a per-token account on hard tasks. New `puppetmaster/static_catalog.py` ships a **hand-curated catalog** of what each of those platforms offers (the one place to update when they ship models) plus the same auto-merge Cursor gets: when an `auto_route` job starts, the registry has no plan-billed frontier, and **Cursor didn't supply one**, the orchestrator detects the first subscription-authenticated CLI loop and merges its curated catalog in as **plan-billed** (`$0` marginal, capability/id/tags preserved from any existing registry row, new models seeded), so frontier work routes through the subscription the user already pays for. Idempotent (per-source discovery marker), never blocks a run (degrades to a loud `router.plan_catalog_unavailable` event), opt-out via `PUPPETMASTER_AUTODISCOVER=0`. Also exposed manually: `python -m puppetmaster models discover --source claude|codex` (billed as the detected subscription/API posture, dry-run by default). +7 tests; full suite **288** green.

## v0.9.0

**Truthful failure status, auto-fallback, live preflight, full-platform discovery, and real observability.** This release closes the gap between "looks healthy" and "actually verified before spending your money," and makes a degraded run re-route itself instead of silently lying.

- **Plan-first by default: first-run catalog auto-discovery.** The promise is "frontier work always routes through the subscription you already pay for, never falls off to a per-token or depleted account." That only holds if the plan-billed frontier models are actually *in* the registry â but a fresh install ships a thin starter registry (`cursor/gpt-5-5` cap 78 as its ceiling) and discovery was historically manual, so any task needing capability â¥ 79 silently fell through to a standalone adapter. Now, when an `auto_route` job starts and the registry has no plan-billed frontier (`capability_score â¥ 85`), the orchestrator enumerates the authenticated Cursor plan's catalog **once** and merges it in (plan-billed, capability inherited by model-name), so a cap-90 audit/redteam/implement task routes to `cursor/claude-opus-4-7` (`$0`, in-subscription) instead of a depleted API account. Idempotent (a discovery-meta marker prevents re-enumeration; steady-state runs pay nothing), never blocks a run (a node/SDK failure degrades to a loud `router.plan_catalog_unavailable` event + the existing `doctor` nudge), and opt-out via `PUPPETMASTER_AUTODISCOVER=0`. *Verified live: a thin 12-model starter â first swarm auto-discovered 28 plan models â `cursor/claude-opus-4-8`/`4-7` became routable; second swarm skipped with no node call.*
- **Fixed a correctness defect: a preflight block / adapter billing rejection now FAILS the task.** `WorkerRuntime.run_once` previously discarded the `AgentRun` returned by `LocalWorker.run` and marked every dispatched task `COMPLETE` â so a preflight-blocked task (or an adapter that came back with a `billing_or_quota`/auth verification artifact) was recorded as a success. That made telemetry lie, made `await_job` report success over a doomed run, and made auto-fallback impossible. The runtime now honors the worker's `FAILED` verdict and converts any recoverable adapter failure (`RECOVERABLE_FAILURES`: billing/quota, preflight-blocked, missing key/CLI, auth) into a truthful `FAILED` status.
- **Auto-fallback on auth/billing failure.** After the main worker pass, the orchestrator re-routes any task that FAILED because *its adapter's account* was unfunded/unauthenticated to the cheapest sufficient model on a *different, verified-funded* adapter, then re-runs it (bounded: `_MAX_FALLBACK_ATTEMPTS=2`, `_MAX_FALLBACK_ROUNDS=3`). Each re-route writes a `router-fallback` ROUTING artifact and emits a `router.auto_fallback` event. Genuine errors (bad adapter, exceptions) still fail closed; a billing failure with no funded alternative surfaces loudly in the stitched **Alerts** section instead of nuking the whole job.
- **Live 1-token preflight probe** (`preflight.live_probe`, `preflight_check(..., live=True)`, `puppetmaster preflight --live`, per-task `payload.live_preflight`). Static detection can't see a funded-*looking* account whose balance is actually $0 â only a real call can. The probe does the smallest possible round-trip per adapter (Claude/Codex CLI, OpenAI `/v1/chat/completions`, Cursor = plan-catalog reachability) and classifies the result with the existing adapter classifiers. Off by default (adds a real call); fully dependency-injected for tests. **A probe only *blocks* on a definitive provider rejection (`billing_or_quota`/`auth`); a probe that can't reach a verdict (missing optional CLI, timeout, network blip) degrades to an "unverified" pass so `--live` never false-blocks a working account.** The OpenAI probe sends `max_completion_tokens` (GPT-5+ rejects the legacy `max_tokens`), with an automatic legacy fallback for older OpenAI-compatible endpoints.
- **Catalog discovery for OpenAI + Anthropic** (`puppetmaster/api_discovery.py`). Both expose `/v1/models`, so `python -m puppetmaster models discover --source openai|anthropic|all` now enumerates them too (additive merge â never drops hand-tuned entries; inherits capability/price from matching registry rows, seeds the rest). Cursor remains the default source.
- **Catalog staleness tracking.** `models discover --write` records per-source `{refreshed_at, count}` in a `models.discovery.json` sidecar; `doctor` gains a `catalog-freshness` check that nudges when a catalog is >30 days stale or never discovered.
- **Real observability** (`puppetmaster/telemetry.py`): OTel **metrics** (`puppetmaster.jobs` / `.tasks` counters + `cost_usd`), **live per-task spans** emitted by workers as they finish (`PUPPETMASTER_OTEL_LIVE`), and **cross-process trace-context propagation** â the orchestrator mints a W3C `traceparent`, exports it to worker subprocesses via `TRACEPARENT`, and anchors the assembled job span to it, so a swarm renders as one correlated trace in Jaeger/Datadog. All gated/zero-dep by default.
- **TypeScript blocking-await client** (`clients/typescript/`). `awaitJob(jobId, opts)` blocks until a job is terminal and returns its final state + stitched summary by driving the durable CLI (`python -m puppetmaster await --json`) â true blocking await for CI/scripts/backends, free of the MCP stdio constraint. Zero runtime deps; typechecks clean under `--strict`.
- **End-to-end validation (live, real adapters).** The marquee resilience flow was proven against real providers, not mocks: a `claude-code` worker hit a genuine `$0` Anthropic balance â classified `billing_or_quota` â the task was marked `FAILED` â `router-fallback` re-routed it to `cursor/gpt-5.5` (plan-billed, `$0`) under the balanced policy â the funded adapter **completed** the task (job `job_d82715bebc5d`; `created_by` audit trail: `worker-implement` â `router-fallback` â `worker-implement`). Concurrency was validated by `bench/mcp_stress.py` (**6/6** scenarios: 64 simultaneous senders, sustained traffic, large payloads, idleâbusyâidle keepalive â 0 missing responses, 0 frame errors, server stayed alive). Benchmark receipts regenerated against this build: `router_savings` **35.1% cheaper** on a mixed workload (100% on routable tasks), `router_live_ab` **98.8% cheaper / 81.1% faster** with real OpenAI token receipts, `followup_cost` **0 adapter calls / 0 tokens** for 32 follow-up reads.
- **Bug fix (live probe false-block).** `preflight openai --live` blocked a fully-funded account because the probe sent the deprecated `max_tokens`, which GPT-5+ rejects with a 400 `unsupported_parameter` â misclassified as `probe_failed`. Fixed to `max_completion_tokens` (+ legacy fallback) and the block-only-on-rejection semantics above. Regression-tested.
- **Local dashboard** (`puppetmaster/dashboard.py`, `python -m puppetmaster dashboard [<job_id>]`). A zero-dependency live web board served from `http.server` â task graph, typed-artifact rollup, estimated cost, **auto-fallback reroutes**, and the same Alerts the stitcher surfaces. The page is fully inlined (no Flask/React/CDN; works offline) and polls every ~1.5 s, so it's live while a swarm runs and instant for a finished one. OTel remains the export path for Jaeger/Datadog; this is the no-collector local view. Data layer (`build_job_snapshot`) is a pure function; an HTTP smoke test drives the real server. **Hardened via dogfooding:** a Cursor swarm reviewing this very module (which itself survived a live `claude-code` `$0` failure â `router-fallback` â `openai/gpt-5.5` completion) flagged three real issues, now fixed â `/api/job` rejects non-job-id requests before the store path join (no `..`/absolute traversal), the catch-all handler returns a generic 500 instead of leaking `str(exc)` (paths/backend details), and the cost rollup tolerates a non-numeric `estimated_cost_usd` instead of 500-ing.
- **Cross-platform CI.** The GitHub Actions matrix now runs the full suite + CLI/demo smokes on **Linux, macOS, and Windows** (Python 3.9 + 3.12) with `shell: bash` so the heredoc steps run identically everywhere. Fixed a Windows-only runtime breaker: `mcp_registry` hard-kill used `signal.SIGKILL` (absent on Windows â `AttributeError`); now falls back to `SIGTERM` (which `os.kill` maps to `TerminateProcess` on Windows). The first live matrix run did its job and surfaced more: a flaky macOS timing assertion in the input-staleness watcher test (the watcher's first check could race the inbound-message mark â fixed by marking before start), and a real cross-platform bug in `codegraph._pid_is_alive` â `os.kill(pid, 0)` doesn't report a missing pid as dead on Windows, so a stale codegraph lock held by a long-gone process was unbreakable; now uses a Win32 `OpenProcess`/`GetExitCodeProcess` probe that distinguishes "missing pid" (dead) from "access denied" (alive, mirrors POSIX EPERM). A follow-up Windows-hardening pass then fixed the real cross-platform defects the matrix exposed: (1) **SQLite connection leak** â every store op used `with self.connect()`, which only commits/rolls back and leaves the handle open; harmless on POSIX but Windows holds a mandatory file lock, so temp-dir cleanup failed with `WinError 32`. A `_session()` context manager now always closes the connection. (2) **`command_parts` mangled Windows paths** â `shlex.split` defaults to POSIX mode and ate backslashes in `C:\â¦\claude.exe`, so every adapter reported `missing_cli`; now splits in non-POSIX mode on Windows. (3) **CodeGraph lock was a no-op on Windows** â the advisory lock was `fcntl`-only, so without `fcntl` *no* mutual exclusion happened; added an `msvcrt` non-blocking byte-range lock so concurrent indexers actually serialize. (4) **`doctor` could crash on Windows** â a CLI probe that raised (e.g. a node-shim that isn't a valid Win32 exe) aborted the whole report; each check is now guarded into an `error` Check. (5) De-flaked the macOS input-staleness watcher test and made the codex/claude adapter test fakes run via `sys.executable` (cross-platform) instead of relying on shebang exec; the two `codex` install tests that stub a **bash** CLI are skipped on Windows (POSIX-only scaffolding, not a product gap). A second pass fixed the last three Windows failures â the `msvcrt` lock was locking the same byte the PID text occupies (mandatory locks block reads, so the busy-check couldn't read the holder PID), now fixed by locking a sentinel byte at a 1 GiB offset; and `diagnostics._sqlite_state_check` leaked its connection the same way the store did. **Windows is now green and `continue-on-error` has been removed â all three OSes are required blocking legs.**
- **Demo.** `scripts/demo.sh` â a 60-second, no-API-key tour (cost routing â 6-role swarm fan-out â stitched summary â `$0` follow-up reads â dashboard pointer) that runs on a clean machine; `scripts/demo.tape` regenerates `docs/demo.gif` via VHS (GIF-as-code), and the rendered `docs/demo.gif` (~1.1 MB, 24 fps) is committed so the README shows it without a local VHS install.

## v0.8.0

**Platform-contained billing + dynamic Cursor catalog discovery.** Puppetmaster now treats the subscription you already pay for (Cursor plan, Claude Max, ChatGPT/Codex) as the default place to spend, and can discover what your Cursor plan actually exposes instead of relying on a hand-maintained registry. Also fixes a **critical packaging bug** that broke the Cursor adapter for every `pip install` user.

> **Packaging fix (affects all prior PyPI releases):** `puppetmaster/cursor_sdk_runner.mjs` â the Node runner the Cursor SDK adapter resolves via `Path(__file__).with_name(...)` â was **never included in the wheel/sdist** (no `package-data` rule), so `pip install puppetmaster-ai` shipped a Cursor adapter that couldn't launch. Added `[tool.setuptools.package-data] puppetmaster = ["*.mjs"]`; verified the runner is now present in both wheel and sdist and resolvable after a clean-venv install. **Anyone using the Cursor adapter from a pip install must upgrade to 0.8.0.**

- **First-class `ModelSpec.billing`** (`plan` | `api` | `unknown`, default `unknown`). Plan = covered by a subscription (no marginal API spend); api = out-of-pocket per-token; unknown = resolve at runtime. Serializes only when non-default; round-trips through `load_registry`/`save_registry`. Starter registry tags Cursor entries `plan` and OpenAI entries `api`. New `is_plan_billed` property.
- **Billing-aware router.** `TaskSignals` gains `prefer_plan_billed` (default **True**) and `allow_api_billing` (default **True**). At sufficient capability the router prefers a plan-billed model over an out-of-pocket one (tie-break across `cheap`/`balanced`/`quality`/`escalating`); `allow_api_billing=False` is a hard plan-only gate that rejects api-billed models with an explicit reason and raises `NoEligibleModelError` if nothing plan-billed qualifies. The picked model's `billing` is now stamped into the `ROUTING` artifact for audit. Overridable per task via `payload.prefer_plan_billed` / `payload.allow_api_billing`.
- **Cursor catalog discovery** (`puppetmaster/cursor_discovery.py` + `cursor_sdk_runner.mjs` `mode: "list-models"`). `python -m puppetmaster models discover` enumerates the authenticated Cursor plan's models via `Cursor.models.list()` and reconciles them into the registry as **plan-billed** entries (`--write` to persist, dry-run by default, `--json` for machines). Cross-adapter **capability inheritance**: a model the plan exposes (e.g. `claude-opus-4-8`) inherits its native capability/context (cap 99) by model-name match, so a plan-billed frontier ranks like the frontier it is. Stale cursor entries no longer in the catalog are dropped; non-cursor entries pass through untouched. *Live result on the developer's plan: 28 plan-billed models discovered, and a hard audit re-routed from `claude-code/opus-4-8` (api, ~$0.13/call) to `cursor/claude-opus-4-8` (plan, $0).*
- **Platform billing/auth detection** (`puppetmaster/platform_billing.py`). Pure, dependency-injected probes for each adapter: Cursor (keyed â plan), Claude Code (`ANTHROPIC_API_KEY` â api, else `~/.claude` OAuth â plan), Codex (`codex login status`: API key â api, ChatGPT â plan), OpenAI (api). Returns `BillingStatus{billing, healthy, detail, evidence}`. `doctor` now prints a `billing:<adapter>` line per platform.
- **Universal preflight** (`puppetmaster/preflight.py` + `python -m puppetmaster preflight <adapter> [--model] [--no-api-billing]`). Verifies an adapter can actually run *before* dispatch â credentials present, plan-vs-api gate, and (Cursor) the routed model is in the live catalog. Catalog-fetch failures degrade to a pass with a note (never block a run because discovery was offline). This is the safety net for the "returned in 391ms with billing failure and zero edits" degraded-run class.
- **Loud failure surfacing.** The stitched summary now leads with an **`## Alerts (action required)`** section that hoists hard failures (`billing_or_quota`, `missing_api_key`, `missing_cli`, `model_unavailable`, `permission_denied`, â¦) to the top with remediation, instead of burying them in a low-confidence verification line.
- **`await_job`.** New `puppetmaster_await_job` MCP tool (bounded long-poll: blocks up to `timeout_seconds` for a terminal state, returns `timed_out` so you can re-call) and `python -m puppetmaster await <job_id>` (true blocking await for the CLI/SDK path, `--timeout-seconds 0` blocks until done).
- **Pre-dispatch preflight gate.** `LocalWorker` now runs the fast (no-network) auth/billing check before dispatching to a paid adapter (cursor/claude-code/codex/openai). An unauthenticated/missing adapter â or an api-billed one under a plan-only task â yields a `blocked` verification artifact (`failure=preflight_blocked`) and a FAILED run instead of a wasted dispatch; opt out with `payload.skip_preflight`. Pairs with billing-aware routing (auto_route jobs already steer hard work to the plan-billed Cursor frontier, so they avoid a depleted API account entirely). Surfaced in the stitcher Alerts section. *Live token probes for the funded-but-zero-balance case remain a follow-up.*
- **Optional OpenTelemetry tracing** (`puppetmaster/telemetry.py`, `pip install 'puppetmaster-ai[otel]'`). Zero-cost and zero-dependency unless enabled via the standard env vars (`OTEL_EXPORTER_OTLP_ENDPOINT`, or `OTEL_TRACES_EXPORTER=console`, with a `PUPPETMASTER_OTEL_ENABLED` override). On completion each job emits a trace â a `puppetmaster.job` session span with `puppetmaster.task` children carrying role, adapter, `gen_ai.request.model`, status, and `puppetmaster.cost_usd`/`gitagent.cost_usd` â assembled from durable records (faithful per-worker tree without threading span context across the subprocess boundary) and exported via OTLP or printed to the console. Trace assembly (`build_job_trace`) is a pure, SDK-free function; a telemetry failure never breaks a swarm. Verified end-to-end with the console exporter.
- **Bug fix:** `_server_version()` looked up the dist as `puppetmaster`, but it's published as `puppetmaster-ai` â pip users got `None` in MCP `serverInfo.version`. Now tries `puppetmaster-ai` first, falls back to the legacy name.
- **Tests:** +27 tests (`214 â 241`) across billing field round-trip, billing-aware routing (plan tie-break, api gate), platform detection (all auth branches), Cursor discovery (catalog fetch/failure modes, overlay + cross-adapter inheritance, stale-drop merge), preflight (ready/blocked/catalog-unavailable), stitcher alerts, and `await_job_state` (terminal + timeout). Full suite green; clean-venv install of the built wheel verified end-to-end.

## v0.7.3

Adds **Anthropic Claude Opus 4.8** (released 2026-05-28) as the router's new frontier flagship â the "big bad" the hardest tasks route to.

- **New starter-registry tier `claude-code/opus-4-8`** (`adapter_model_name: claude-opus-4-8`, `capability_score: 99`, `$5 / $25` per MTok, **1M context window**, tags `frontier, vision, detailed-vision, reasoning, code`). Opus 4.8 ships at the *same price* as 4.7 with across-the-board benchmark gains and a 4x-larger context, so it strictly dominates 4.7 for the hardest work (security audits, red-team, deep reasoning, detailed vision). `claude-code/opus-4-7` is retained (capability 98) so existing routing configs and cost history stay valid, with its `notes` updated to mark it as the previous flagship. Starter registry is now **12 tiers** (was 11). `docs/sample-models.json` aligned.
- **Classifier ceiling raised 98 â 99** in `puppetmaster/router.py:classify_capability_needed`. The max capability-needed score tracks the current flagship's `capability_score`; with 4.7 (98) as the previous top, the hardest tasks saturated at 98 and the balanced policy's equal-cost tie-break (prefer the right-sized, lower-capability model) kept routing them to 4.7. Bumping the ceiling to 99 means the absolute-hardest tasks now *demand* 99 and route to Opus 4.8 â while merely-hard tasks (need â¤ 98) still right-size to 4.7 or below. No change to the tie-break itself, so the `$0` Cursor tier and every other pairing is unaffected.
- **Routing impact**: `route "Security audit across every endpoint" --role audit` (and other top-tier tasks classified at 99) now pick `claude-code/opus-4-8` instead of `claude-code/opus-4-7`. Under `quality` policy the flagship is also 4.8. Detailed-vision tasks below the ceiling (e.g. `OCR every detail of the diagram`, need ~92) still right-size to `claude-code/opus-4-7` since both carry `detailed-vision` at equal cost. The new entry was appended to the developer's existing `~/.puppetmaster/models.json` (preserving all prior entries) and verified live.
- **Tests**: updated the detailed-vision quality-policy assertion to expect `claude-code/opus-4-8`; extended `test_starter_registry_encodes_four_tiers` to assert 4.8 > 4.7, that 4.8 is the single highest-capability model, same price as 4.7, and a larger context window; added `test_starter_registry_routes_hardest_task_to_opus_4_8` locking the flagship as the destination for the hardest tier. Full router/registry subset (33 tests) green.

Also in this release (the previously-deferred "last-mile" setup work):

- **`python -m puppetmaster install-rules`** (new). Writes agent rule files that nudge the host (Cursor, `AGENTS.md`, Codex, Claude Code) to reach for Puppetmaster's MCP tools on the right tasks â the MCP installers give a host the *capability* to call Puppetmaster, but without a rule the agent won't reflexively use it. Auto-detects targets from cwd + tools on PATH; `--target` to pin a subset, `--global` for user-level rule files, `--force` to rewrite, `--dry-run` to preview. Uses a merge-block protocol (`<!-- puppetmaster:rules:begin/end -->`) so it inserts/updates managed content in existing files (e.g. `AGENTS.md`) without clobbering user content. New module `puppetmaster/rules.py` with `RulesInstallResult` / `TargetOutcome`.
- **`python -m puppetmaster setup`** (new). One-shot first-run wizard: `doctor` + `models init` + `install-cursor-mcp` + `install-codex-mcp` + `install-rules`, idempotently, skipping any step whose tool isn't present. This is now the single command the README leads with after `pip install`.
- **`doctor` gains an `agent-rules` check** that flags the half-installed state where an MCP host is registered but no agent rule file exists (returns `optional` when no MCP host is present, `ok` once a rule is found).
- **README thinned from a wall to a scannable page** (~1100 lines removed). Deep content moved into dedicated docs: `docs/MODEL_ROUTING.md`, `docs/CODEGRAPH.md`, `docs/WHY.md`, `docs/TROUBLESHOOTING.md`, `docs/CLI_REFERENCE.md`.

## v0.7.2

One-line MCP installers for Cursor and Codex, plus the previously-deferred Codex MCP documentation that sat ahead of the v0.7.1 tag.

> **First PyPI release** (2026-05-28). Published as `puppetmaster-ai` (https://pypi.org/project/puppetmaster-ai/0.7.2/) because PyPI's PEP-503 name normalization treats `puppetmaster` and `puppet-master` as the same name, and the bare `puppet-master` is held by an [abandoned 2019 single-release project](https://pypi.org/project/puppet-master/) that hasn't had activity in 6+ years. Import name stays `puppetmaster`; CLI, GitHub repo, and README branding are unchanged â only `pip install <name>` differs. Name-reassignment request tracked separately. Install:
>
> ```bash
> pip install puppetmaster-ai
> python -m puppetmaster install-cursor-mcp   # or install-codex-mcp
> ```

- **`python -m puppetmaster install-cursor-mcp`** (new). Resolves the exact Python that has `puppetmaster` importable via `sys.executable` â the single biggest source of "I followed the README but the MCP server won't load" friction was `command: "python"` in `mcp.json` resolving to a different interpreter under Cursor's launch environment than the one the user installed Puppetmaster into. Defaults to `<cwd>/.cursor/mcp.json`; pass `--global` to write `~/.cursor/mcp.json` (visible in every workspace) or `--path PATH` for explicit control. Runs a `tools/list` handshake against the registered Python before writing anything, so a broken interpreter or missing package is caught with a clear error rather than producing a half-broken config. Fully idempotent (re-run reports `unchanged`); `--force` repoints at the current Python even when the existing entry matches. Critically: merges into the existing JSON instead of overwriting â unrelated MCP servers and any pre-existing `env` block on the puppetmaster entry (CURSOR_API_KEY, OPENAI_API_KEY, PYTHONPATH, etc.) are preserved verbatim.
- **`python -m puppetmaster install-codex-mcp`** (new). Same pattern, targets the Codex CLI. Shells out to `codex mcp add puppetmaster -- <sys.executable> -m puppetmaster.mcp_server` so the registration goes through Codex's own CLI (forward-compatible with future TOML schema changes). Runs the same `tools/list` handshake before registration. Idempotent: if `codex mcp get puppetmaster` already reports a matching command + args, returns `unchanged` without touching `~/.codex/config.toml`. Prints the Codex sandbox guidance (interactive TUI approval flow vs `--dangerously-bypass-approvals-and-sandbox` for `codex exec`) as part of "next steps" output.
- **`puppetmaster/installers.py`** (new module). Hosts `handshake_mcp_server()`, `install_cursor_mcp()`, `install_codex_mcp()`, plus the `InstallResult` and `HandshakeResult` dataclasses. Designed so unit tests can stub the `codex` CLI with a shell script and assert on exact argv shape without touching the user's real `~/.codex/config.toml`. Both installers support `--dry-run` (preview without writing) and `--skip-handshake` (rare escape hatch for environments where spawning a subprocess is undesirable, e.g. CI bootstrap).
- **README quickstart updated** to call `install-cursor-mcp` and `install-codex-mcp` as third-and-fourth steps after `doctor` and `models init`. The Cursor and Codex MCP setup sections both lead with the one-line installer and demote the manual `mcp.json` / `codex mcp add` recipes to "equivalent if you prefer". The Codex MCP setup section itself (the one that sat ahead of the v0.7.1 tag) is now packaged in this release.
- **Tests**: +10 new tests in `tests/test_puppetmaster.py::InstallerTests` covering: handshake against the real MCP server (asserts 10+ tools advertised), handshake-with-missing-python failure path, Cursor install into an empty file, Cursor install preserving unrelated servers + existing env keys, Cursor install idempotency (file mtime unchanged on rerun), Cursor `--force` rewrites even when matching, Cursor `--dry-run` does not write, Codex install with missing CLI returns `error`, Codex install argv shape verified via shell-script stub, Codex install idempotency when entry already matches. **All 10 pass in 0.5s isolated.**
- **Live smoke**: both installers exercised end-to-end on a developer machine against a real Cursor `~/.cursor/mcp.json` (3 pre-existing servers, 4-key env block on puppetmaster entry) and a real Codex CLI install (codex 0.134.0). Both installs upgraded the brittle `command: "python"` to `command: "/Users/cary/.pyenv/versions/3.9.7/bin/python"`, preserved all 4 env keys verbatim, and left navdata + portable-llm-wiki MCP server entries untouched. `codex mcp get puppetmaster` confirmed the registration.

## v0.7.1

Polish pass after v0.7.0 â diagnostics, doctor honesty, and README freshness for new readers.

- **`puppetmaster doctor` now actually reflects the v0.7.0 adapter surface.** Added a `codex` check that reports `ok <command>` when the `codex` CLI is on PATH (or `CODEX_COMMAND` resolves) and `optional` with install instructions otherwise. The pre-existing `claude-code` check downgraded its severity from `missing` (which read as an alarm) to `optional` with cleaner install instructions, matching `codex`. Both adapters are genuinely optional; `missing` was misleading when only an alarm-level severity should be used for things doctor needs to function.
- **`puppetmaster adapters` no longer false-reports `openai` and `codex` as `configured=False` despite being usable.** The `adapter_status()` diagnostics function gained explicit branches for both: `openai` is `configured` when `OPENAI_API_KEY` is set; `codex` is `configured` when the CLI is installed AND `OPENAI_API_KEY` is set (a decent proxy for "you have something usable" without introspecting the codex login file outside Puppetmaster's purview). Before this fix, four out of six adapters showed `configured=False` regardless of state â a Cursor engineer skim-reading the output would have concluded nothing worked.
- **README headline benchmark numbers refreshed.** The opening A/B headline previously cited a specific 2026-05-08 run ($0.019530 â $0.000141, 99.3% cheaper / 83.3% faster). Re-running the same harness 3 times on 2026-05-28 against the current registry produced 98.1â98.7% cheaper / 68â88% faster. Updated to today's representative numbers ($0.006900 â $0.000132, 98.1% cheaper / 72.4% faster) and explicitly framed the cost ratio as "98.1â98.7% across 3 consecutive runs" rather than a single-point claim. Honest about variance.
- **README copy synced to the v0.7.0 adapter surface.** Opening sentence now lists all four production adapters (`cursor`, `claude-code`, `openai`, `codex`). Architecture diagram updated to show `Codex CLI` in the inbound row. "11-tier starter registry" called out (was "8-model" / "nine"). Model registry table extended to include the four OpenAI tiers + two Codex tiers (previously only the Cursor + Claude tiers appeared). CodeGraph integration paragraph now lists Codex as a 4th adapter that auto-injects context.
- **TALKING_POINTS.md updated** with the fresh A/B numbers and v0.7.0's four-adapter framing.
- **bench/README.md** sample-receipt table updated to today's run.
- Quickstart `puppetmaster doctor` comment now says "14 health checks" (was "12") and enumerates them so a new reader knows what to expect.
- **Tests**: still 189 passing. No code-behavior changes outside diagnostics.

## v0.7.0

- **Codex is no longer a stub â full Codex CLI integration shipped.** The `codex` slot has been a placeholder `UnconfiguredProviderAdapter("codex", "Codex")` since `puppetmaster/adapters.py` was first written. v0.7.0 promotes it to a real adapter, sibling to `CursorAdapter`, `ClaudeCodeAdapter`, and `OpenAIAdapter`. Puppetmaster now ships **four production adapters** instead of three.
- **`CodexAdapter` shells out to the official OpenAI Codex CLI (`codex exec --json`).** Required: `npm install -g @openai/codex`, then `printenv OPENAI_API_KEY | codex login --with-api-key` (or `codex login` for ChatGPT-account auth). The adapter is modeled on `ClaudeCodeAdapter` for subprocess + git-snapshot + sidecar-spool semantics, with one major addition: it parses Codex's structured JSONL event stream and captures **real billing-grade token telemetry** into the verification artifact payload â `input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_output_tokens`, and `thread_id` per turn. This makes `codex` strictly more telemetry-rich than any other adapter Puppetmaster ships; `claude-code` doesn't surface usage at all, and `openai` only surfaces the basic prompt/completion split.
- **Default execution mode is non-interactive and safe.** `approval_policy="never"` (no automation hangs on approval prompts), `--sandbox workspace-write` (can edit files in `cwd`, not outside), `--ephemeral` (no persistent Codex sessions), `--skip-git-repo-check` (works in non-git directories). Callers can downgrade to `payload.sandbox="read-only"` for review/plan roles, or opt in to `payload.dangerously_bypass_approvals_and_sandbox=true` when the surrounding environment is already externally sandboxed.
- **Two new starter registry tiers.** `codex/gpt-5-5` (capability_score 97, $5/$30 per MTok, 1M context, tags include `frontier` + `agent-loop`) and `codex/gpt-5-4-mini` (capability_score 72, $0.75/$4.50, 400K context, tags include `balanced` + `agent-loop`). Capability scores are set 1 point higher than the matching `openai/*` tiers to encode the agent-loop advantage on multi-file refactors and audits. For pure one-shot reasoning, the router still prefers `openai/*` (no agent-loop round-trip overhead).
- **New `puppetmaster codex` CLI subcommand**, parallel to `puppetmaster cursor`, `puppetmaster claude`, and `puppetmaster openai`. Supports `--model`, `--sandbox`, `--approval-policy`, `--dangerously-bypass-approvals-and-sandbox`, `--executable`, `--timeout-seconds`, `--worker-mode`, `--allow-dirty`, `--disable-codegraph`.
- **End-to-end validated.** Live smoke test through `CodexAdapter` against the real `codex` CLI returned a structured `verification` artifact (result=passed, confidence 0.9, returncode 0) plus a parsed `finding` artifact from the `{"artifacts": [...]}` envelope. Token counts captured from the event stream: 9757 in / 106 out / 8064 cached / 64 reasoning. Thread id captured. No artifact loss.
- **Failure surface mapped.** New `classify_codex_failure()` helper maps Codex error strings into 9 known buckets: `not_authenticated`, `rate_limit`, `billing_or_quota`, `model_unavailable`, `missing_cli`, `approval_denied`, `sandbox_denied`, `timeout`, `network_error`. Failure classification is set on the verification artifact payload so dashboards and rerun heuristics can react.
- **Tests**: +8 new unit tests covering `CodexAdapter` missing-CLI path, command-builder shape (default + danger-bypass), event-stream parser (banner / invalid-line robustness), `last_codex_agent_message` for both multi-message and turn-failed cases, and every failure-classifier bucket. The pre-existing `test_provider_stub_returns_blocked_verification_artifact` was rewritten to exercise `UnconfiguredProviderAdapter` directly (since the codex slot is no longer a stub). **Suite: 189 passing (was 182).**
- **Docs updated**: `docs/ADAPTERS.md` gains a `codex` section and an `openai` section that had been missing; `docs/ROADMAP.md` strikes out the Codex adapter entry as shipped; README "What Works Today" table promotes Codex to a first-class row; README "Live Adapters" section gains a Codex subsection.

## v0.6.3

- **Claude-Code-only users now get tiered routing too.** v0.6.2 shipped routing parity for the Cursor + OpenAI stack but the Claude Code tier only had Opus 4.6 and Opus 4.7 â so a Claude-Code-only user routing a trivial "format these files" task would land on a $5/$25 Opus call. The starter registry now ships `claude-code/haiku-4-5` (capability_score 55, $1/$5 per MTok, 200K context) as the Anthropic-side counterpart to Cursor's `composer-2.5` and OpenAI's `gpt-5-4-nano`. The router still prefers `cursor/composer-2-5` ($0) or `openai/gpt-5-4-nano` ($0.15/$0.90) when those are present in the registry; Haiku is for the case where they aren't.
- **Anthropic Opus 4.6 / 4.7 pricing corrected to current rates.** The starter registry was shipping these at $15/$75 per MTok â the older Opus 4.1 rate schedule. Anthropic's current 4.x rate is $5/$25 (verified against Anthropic's official pricing page and multiple secondary sources, May 2026). `puppetmaster/model_registry.py:starter_registry()` and `docs/sample-models.json` updated to match. **This is a 3x correction**, not a small one â anyone running router cost estimates against the old Opus pricing was overestimating Anthropic spend by 3x.
- **Benchmark receipts re-run against the corrected pricing.** Headline numbers updated where the frontier baseline figure was derived from Opus pricing: `bench/router_savings.py` total savings is still **35.1% cheaper** because both the picked Opus tasks and the frontier baseline scaled together; `bench/followup_cost.py` "always-frontier replay" reference dropped from $4.92 to **$1.64** at the 40-query mark. The README receipts paragraph and the v0.6.0+ routing example are both updated to cite the new $0.127550 figure for "security audit every endpoint" (was $0.382650 under the old Opus rate). The OpenAI A/B in `bench/router_live_ab.py` is unaffected â its $0.019530 â $0.000141 receipt used real OpenAI tokens and OpenAI pricing.
- **Demonstrable end-to-end**: a synthetic Claude-Code-only registry (3 tiers: haiku-4-5, opus-4-6, opus-4-7) routes `format these files` â `claude-code/haiku-4-5` ($0.002), `implement password reset endpoint` â `claude-code/opus-4-6` ($0.078), `security audit every endpoint` â `claude-code/opus-4-7` ($0.128). Same routing logic, same audit trail, same `--model` arg piped to the `claude` CLI as for the Cursor adapter.
- Tests: 182 still passing â the test suite uses synthetic registries with arbitrary pricing, so Haiku addition + Opus repricing has no test impact.

## v0.6.2

- **Receipts (not vibes).** Adds three reproducible benchmark harnesses that put real numbers behind the project's marketing claims, plus a top-level `TALKING_POINTS.md` truth table that pairs every defensible phrasing with the receipt that justifies it. Existing benches (`codegraph_ab.py`, `three_way.py`, `mcp_stress.py`) explicitly disclaimed "we don't capture live token billing" â these new ones close that gap.
- **`bench/router_savings.py`**: dry-run benchmark over a 6-task fixture (2 easy / 2 medium / 2 hard) that runs the production router for each task and compares `Puppetmaster pick` cost vs an "always frontier" baseline using the registry's pricing. On the starter registry under `balanced` policy, the router stayed on frontier for the 2 audit/architect tasks (honest) and picked cheaper-than-frontier for the other 4 â net **35.1% cheaper** at the model layer for the workload, **100% cheaper** on the four routable tasks (Cursor-tier models are $0 because billing rolls into the Cursor plan). Writes markdown + JSON receipt under `bench/results/router_savings_<timestamp>.{md,json}`. No API key required.
- **`bench/router_live_ab.py`**: live OpenAI A/B with **real** `tokens_in` / `tokens_out` pulled from `usage.prompt_tokens` / `usage.completion_tokens` in the API response â not estimates. Arm A pins the strongest OpenAI model (`gpt-5.5`); Arm B lets the router pick from the OpenAI-adapter pool. First production run on a simple definitional task: arm A spent **$0.019530 in 14.957 s**, arm B (router picked `gpt-5.4-nano`) spent **$0.000141 in 2.491 s** â **99.3% cheaper, 83.3% faster**, equivalent finding artifacts. Costs real money (~$0.02 of spend at the default prompt); supports `--dry-run` for routing-only inspection.
- **`bench/followup_cost.py`**: verifies the "0-token follow-ups" claim on a real completed job. Runs K rounds of 4 different reads (`get_job`, `list_artifacts`, filter findings, filter verifications) against the live SQLite store, measures wall time per query, asserts adapter calls and token usage are both 0. First run: 40 queries answered in **20 ms total** (avg **0.5 ms / query**), **0 adapter calls, 0 tokens, $0.00**. The receipt's "what re-running would cost" column references the same router math the other receipts use, so all three benchmarks cite consistent numbers. **Critical bug fix during build**: the harness initially used `SwarmStore(state_dir)` directly (file backend), which silently returns 0 jobs because production writes to the sqlite backend. Switched to `create_store("sqlite", state_dir)`.
- **`README.md` Receipts section.** A new "Receipts (not vibes)" section between the opening pitch and "The Problem" surfaces the headline numbers and links each LinkedIn-style claim to the script that produced it. Includes an explicit row for what is **not** currently defensible ("more accurate" needs a graded eval set we don't have yet).
- **`TALKING_POINTS.md`**: a truth table pairing "use this" phrasings with "avoid" overclaims for anyone posting about Puppetmaster. Includes a rewritten LinkedIn-ready version of the pitch where every quantitative claim has a script behind it.
- **`bench/README.md`**: expanded to register all six harnesses (router_savings, router_live_ab, followup_cost, three_way, codegraph_ab, mcp_stress) with "what it proves" / "what it does NOT prove" sections.

## v0.6.1-beta.2

- **Adapter stdout no longer silently loses the middle bytes.** All three production adapters (`cursor`, `claude-code`, `openai`) shipped a head-or-tail-only capture pattern: the verification artifact kept the last 8KB (12KB for Claude), the degraded risk artifact kept the first 1KB, and anything in between was dropped without trace. A worker that emitted ~50KB of markdown without a `{"artifacts":[...]}` envelope would lose ~41KB of evidence before a human ever saw it. Every adapter now spools the **full** subprocess stdout (and stderr where relevant) to a sidecar log at `<state_dir>/jobs/<job_id>/tasks/<task_id>/<adapter>_stdout.log`, and the verification + degraded risk artifacts both carry a new `stdout_capture` payload with explicit truncation markers: `stdout_total_chars`, `stdout_truncated`, `stdout_head_excerpt`, `stdout_tail_excerpt`, `stdout_sidecar_path`. Spooling is only attempted when content exceeds head+tail, so short outputs stay fully inline (no extra file churn). On a 67KB synthetic Cursor response with no artifacts envelope, the full text â including a middle-marker that the old code dropped â is now recoverable from the sidecar referenced by both artifacts.
- **`worker_runtime` exports `PUPPETMASTER_STATE_DIR`.** Adapter subprocesses inherited the worker's env but never knew which state directory owned the in-flight job. `worker_runtime.main` now resolves `--state-dir` once and stamps the resolved absolute path into `os.environ["PUPPETMASTER_STATE_DIR"]` before constructing the store. This lets `capture_subprocess_stdout` land sidecar logs in the same `jobs/<job_id>/tasks/<task_id>/` tree the store already owns â `puppetmaster show <job_id>` / `artifacts` show them next to everything else for the task without a separate cleanup path.
- **Graceful fallback when the env isn't set** (direct `CursorAdapter().run()` in unit tests, `bench/codegraph_ab.py` invocations, ad-hoc CLI explorations). The capture helper returns `stdout_sidecar_path: null` instead of trying to fall back to the workspace-hashed default state dir (which could land logs in a project that doesn't own the job). The new head/tail/total markers are still emitted so callers can detect â and surface â that bytes were dropped, even without a sidecar file.
- **Starter registry no longer ships placeholder model names.** The first live cursor swarm under v0.6.1-beta.1 routed to `cursor/gpt-5-5` which the registry mapped to `adapter_model_name: "gpt-5"` â Cursor's SDK rejected that with `Cannot use this model: gpt-5. Available models: default, composer-2.5, composer-2, gpt-5.5, ...`. The placeholder strings from v0.6.0 (`composer-1`, `gpt-5`, `claude-opus-4-5` for both Opus 4.6 and 4.7) are replaced with the real IDs the Cursor SDK and Claude Code CLI accept today: `composer-2.5`, `gpt-5.5`, `claude-opus-4-6`, `claude-opus-4-7`. `puppetmaster/model_registry.py:starter_registry()` and `docs/sample-models.json` are aligned, and `notes` fields drop the "PLACEHOLDER:" prefix because the values are now live-callable end-to-end. Live verification: a balanced-policy `puppetmaster_start_cursor_swarm` job picked `cursor/gpt-5-5 â gpt-5.5`, returned `cursor_status: finished`, `result: passed`, and a 0.95-confidence FINDING artifact with concrete code-line evidence â vs the v0.6.1-beta.1 path which failed in ~1 second with `failure: unknown`.
- Tests: 182 passing (added 6 covering the helper directly with short / long / no-state-dir inputs, plus end-to-end CursorAdapter regression tests proving the verification *and* degraded-risk artifacts both carry a sidecar pointer and that the middle bytes survive the round trip).

## v0.6.1-beta.1

- **Native OpenAI adapter.** Puppetmaster ships a third built-in adapter alongside `cursor` and `claude-code`: `openai` calls OpenAI's Chat Completions API directly via `OPENAI_API_KEY`, bypassing the Cursor SDK entirely. No new pip dependencies â pure `urllib` so the install footprint stays the same. Same structured artifact contract as the Cursor SDK adapter (JSON `{"artifacts":[...]}` reply parsed into `FINDING` / `RISK` / `DECISION` artifacts), same CodeGraph context injection, same promoted-memory enrichment. Token usage (`prompt_tokens` / `completion_tokens` / `total_tokens`) is captured on every `VERIFICATION` artifact for real cost accounting, not just estimates.
- **GPT-5 family in the starter registry.** `puppetmaster models init` now writes four new tiers alongside the Cursor/Claude entries â all with the **real** model ids and the public catalog pricing: `openai/gpt-5-5` ($5 / $30 per MTok, cap 96, 1M context, frontier + `detailed-vision`), `openai/gpt-5-4` ($2.50 / $15, cap 86, 1M context, quality workhorse), `openai/gpt-5-4-mini` ($0.75 / $4.50, cap 70, 400K context, balanced subagent), `openai/gpt-5-4-nano` ($0.15 / $0.90, cap 52, 400K context, cheap reader). These replace the v0.6.0 placeholder ids (`composer-1`, `gpt-5`) on the OpenAI tier â for the first time the routing decision picks a model that actually exists end-to-end. `docs/sample-models.json` synced to match.
- **Router pickups change for vision tasks.** Under `balanced`, a "OCR every detail of the diagram" prompt previously routed to `claude-code/opus-4-7` (cap 98, $0.12 estimated). It now routes to `openai/gpt-5-5` (cap 96, $0.048) because both carry the `detailed-vision` tag and the OpenAI tier undercuts Opus 4.7 on price. Audit tasks (need=98) still land on Opus 4.7 because gpt-5-5 caps at 96. Under `quality` policy Opus 4.7 still wins. The detailed-vision routing test was rewritten to assert the *tag* invariant rather than pin a specific model id.
- **New CLI subcommand.** `python -m puppetmaster openai "<prompt>" --model gpt-5.5 --cwd <repo> --max-output-tokens N --reasoning-effort high|medium|low|none|xhigh --temperature 0.4 --base-url <openai-compat-url> --organization <org-id> --legacy-max-tokens --disable-codegraph --timeout-seconds 300`. Daily-driver runs inline by default like the `cursor` / `claude` subcommands. The `--legacy-max-tokens` opt-in is for OpenAI-compatible providers (Together AI, etc.) that still want the deprecated parameter name.
- **Two new MCP tools.** `puppetmaster_openai` (sync) and `puppetmaster_start_openai` (async returning `job_id` immediately) raise the MCP tool surface from 30 to 32. Env passthrough: `openai_api_key`, `openai_base_url`, `openai_organization` MCP args map to `OPENAI_API_KEY` / `OPENAI_BASE_URL` / `OPENAI_ORG_ID` for the spawned worker.
- **`doctor` reports `OPENAI_API_KEY`.** Added alongside the existing `CURSOR_API_KEY` check so the first-time setup story is one `python -m puppetmaster doctor` invocation.
- **GPT-5 reality fixes.** The first live call surfaced two API breaks in the GPT-5 family: (a) `max_tokens` is rejected with `unsupported_parameter` â the adapter now sends `max_completion_tokens` by default and exposes `legacy_max_tokens` for old providers; (b) reasoning models accept a `reasoning_effort` parameter that the adapter now forwards from `payload.reasoning_effort`.
- **Cleanup: project-level `.cursor/mcp.json` removed.** It duplicated entries that the user-level `~/.cursor/mcp.json` already provides and showed up as "Disabled" duplicates in `Cursor Settings â Tools & MCPs`. Single source of truth is now the user-level config.
- Tests: 177 passing (added 11 covering happy-path artifact parsing, missing API key fail-fast, payload key override, HTTP 401/429 classification, timeout handling, base-url/organization/temperature passthrough, `max_completion_tokens` default + `legacy_max_tokens` opt-in, `reasoning_effort` forwarding, failure classifier buckets, and starter-registry tier structure). Live end-to-end smoke test against the real OpenAI API returned 3 artifacts (`VERIFICATION` + 1 `FINDING` + 1 `RISK`) in 4 seconds, `result=passed`, `finish_reason=stop`, tokens captured.

## v0.6.0-beta.3

- **Opus 4.7 starter score 96 â 98.** A real-world audit task scores 98 on the classifier (audit base 85 + `security` +15 + `every endpoint` +10, capped at 98). With the previous 96, every audit dry-run printed a noisy *"NO model meets capability need (98); falling back to highest-capability available"* â cosmetic, not actually broken, but it looked like a misconfiguration. Bumping Opus 4.7 to 98 makes it an exact-clear of the audit bar so the warning only fires when a user explicitly sets `payload.min_capability = 100`. `docs/sample-models.json` synced to the same value.
- **Test isolation: `tests/conftest.py` forces an empty registry during `pytest`.** After v0.6.0-beta.2's `auto_route: True` default on `DEFAULT_WORKERS`, any developer who had run `puppetmaster models init` on their machine would see Orchestrator tests start invoking the real `claude-code` / `cursor` adapters during the suite â tests are now hermetic regardless of `~/.puppetmaster/models.json` state. The fixture sets `PUPPETMASTER_MODELS_PATH` to a nonexistent path, which makes `_apply_auto_routing` a clean no-op. Tests that exercise routing directly still write their own registry into a `TemporaryDirectory` and pass `payload.registry_path` explicitly, so this fixture does not interfere with them.
- 162/162 tests passing on a machine with a populated user registry (previously: 8 regressions).

## v0.6.0-beta.2

- **Auto-routing is now the default on built-in swarm workers.** `DEFAULT_WORKERS` (used by `puppetmaster_start_cursor_swarm`, `puppetmaster_start_swarm`, and `python -m puppetmaster run`) now ship with `payload.auto_route = True`. Any swarm started through Puppetmaster's MCP surface now consults the router automatically â no per-spec opt-in required. If `~/.puppetmaster/models.json` doesn't exist yet, the orchestrator emits one `router.registry_empty` event and falls back to the spec's declared adapter, so this change is safe even before running `models init`.
- **Vision-aware routing.** Classifier now scans the instruction for vision signals (image, screenshot, diagram, chart, OCR, visual, photo) and auto-adds `vision` to the required tags. "Detailed" vision tasks (OCR / "every detail of the diagram" / explicit `detailed` qualifiers) also add `detailed-vision`. Models in the registry that don't carry those tags get filtered out with a clear rejection reason, so a vision request never lands on a text-only model.
- **Starter registry rebuilt to match the user mental model.** `puppetmaster models init` now writes four tiers: `cursor/composer-2-5` (fast / cheap / reading), `cursor/gpt-5-5` (balanced), `claude-code/opus-4-6` (high-quality, vision), `claude-code/opus-4-7` (frontier, detailed-vision). `adapter_model_name` defaults to model ids that already work today (`composer-1`, `gpt-5`, `claude-opus-4-5`); each entry's `notes` field flags what to edit when newer versions land. Tier ids stay stable.
- **Balanced-policy tie-break flipped.** When two sufficient models cost the same (common with `$0` Cursor-plan models), the router now picks the **lower** capability_score instead of the higher one â right-sizing the model to the task instead of wasting capability. Matches user intent ("easy tasks get the cheap tier even when expensive tiers are technically 'free' under my Cursor plan").
- **New `puppetmaster cost <job_id>` CLI + `puppetmaster_job_cost` MCP tool.** Sums `estimated_cost_usd` across all `ROUTING` artifacts for a job and breaks it down per-model. Answers "how much did this swarm cost?" with the same data the router already wrote.
- Tests: 162 passing (added 9 covering vision detection, detailed-vision detection, auto-required vision tag, starter-registry tier structure + monotone capability, balanced tie-break, default-workers opt-in, empty-registry pass-through, and the cost command).

## v0.6.0-beta.1

- **Intelligent model orchestration.** Puppetmaster now ships a task-aware **model router** that picks the right LLM for each task instead of pinning one model per adapter. Every swarm role can opt in by setting `payload.auto_route = true`; the orchestrator then:
  1. Runs a transparent capability classifier over the task's role + instruction + payload to assign a 0..100 score (e.g. `verify-runtime` â 25, `explore` â 50, `implement` â 75, `audit/security-review` â 90+).
  2. Picks a `ModelSpec` from the user-owned registry using one of four policies â `balanced` (default, cheapest sufficient), `cheap` (lowest cost regardless of fit), `quality` (highest capability), `escalating` (ordered chain for retries).
  3. Stamps the chosen `adapter` + model name into the task so the existing adapter pipeline runs the routed model with zero plumbing changes.
  4. Persists an `ArtifactType.ROUTING` artifact recording the chosen model, the classifier output, the estimated USD cost, and the full list of rejected alternatives with the reason each was rejected â so every routing decision is fully auditable in `puppetmaster show` / `puppetmaster artifacts`.
- **User-owned model registry.** Lives at `~/.puppetmaster/models.json` (override with `$PUPPETMASTER_MODELS_PATH`). Users describe their own models, prices, and asserted capability scores; Puppetmaster never hardcodes model names or fetches live prices. `puppetmaster models init` writes a starter registry; `puppetmaster models list` prints it as a table.
- **`puppetmaster route "<instruction>"` CLI** and `puppetmaster_route_task` / `puppetmaster_list_models` MCP tools. Dry-run a routing decision before kicking off a swarm â see which model would run, the estimated cost, and why the cheaper alternatives were rejected.
- **Per-task overrides:** `payload.min_capability` (force classifier output), `payload.max_cost_usd` (hard budget cap), `payload.required_tags` (e.g. `["long-context"]`), and `payload.routing_policy` (one of `balanced`/`cheap`/`quality`/`escalating`).
- **Honest scope:** v1 routes to adapters we already have (`claude-code`, `cursor`) â those alone cover Sonnet/Haiku/Opus and any Cursor SDK model variant. Raw HTTP adapters for additional providers (Gemini, DeepSeek, Kimi, OpenAI direct) slot in as new `adapter` values; the registry + router/classifier framework doesn't need to change. Pricing and capability scores stay user-asserted â Puppetmaster makes the **decision** transparent, not the **value judgments**.
- Tests: 153 passing (added 18 covering classifier behavior across roles, all four policies, tag filters, cost budget caps, registry round-trip, env override, CLI `route --json`, and end-to-end orchestrator integration that emits a `ROUTING` artifact tied to the real task id).

## v0.5.6-beta.1

- **Root-cause fix for "MCP drops on robust questions".** Found via a new live-fire stress harness (`bench/mcp_stress.py`) that drives the real MCP server over stdio with six load patterns. The failing pattern: `puppetmaster_doctor` (which fans out to multiple `subprocess.run` calls for `git`/`node`/`npm`/`codegraph status`) called in parallel from many requests would silently kill the server with `exit_code=0` and `stdin EOF`. Every `subprocess.run`/`subprocess.Popen` in the server-touched code path was inheriting the parent's fd 0 by default. Under concurrent spawn pressure, that inheritance somehow caused the parent's `for line in sys.stdin` loop to receive a phantom EOF and exit cleanly â looking from Cursor's side exactly like "Tool execution error. Not connected". The fix: every subprocess call in `codegraph.py`, `codegraph_repair.py`, `codegraph_index_runner.py`, `state.py`, `diagnostics.py`, and `mcp_server.py` now passes `stdin=subprocess.DEVNULL`, so children never touch the parent's stdin.
- **New stress harness for regression detection.** `python -m bench.mcp_stress` runs six scenarios against a real-spawned MCP server: 20 parallel doctor calls, 64 simultaneous senders, large payload, doctor + codegraph mixed, sustained 5-rps traffic, and idle->busy->idle transitions for the idle keepalive. All six pass on v0.5.6. Run anytime to verify the production server behavior in <90s.
- **New `PUPPETMASTER_MCP_DIAG_EXIT=1` env flag** that prints the main-loop exit reason on stderr (`stdin_eof`, `sigint_clean_shutdown`, `main_loop_exception: ...`). Off by default; turn on temporarily when an orphan server exits unexpectedly to learn why.
- New regression test (`test_parallel_doctor_calls_do_not_kill_mcp_server`) spawns the real server over stdio, sends 30 parallel doctor calls from 30 sender threads, and asserts every response returns and the server stays alive. This is the unit-level guard for the v0.5.6 fix.
- Tests: 135 passing (added 1 regression). The stress harness was the diagnostic that surfaced the bug; the unit test is the day-to-day guard.

## v0.5.5-beta.1

- **CodeGraph indexes are now per-repo, not machine-wide.** The previous lock was over-eager: each repo has its own SQLite DB at `<repo>/.codegraph/codegraph.db`, so two indexers on two different repos can't trash each other's data. The lock now keys on the resolved repo root path hash (`codegraph-indexer-<repo>-<digest>.lock`), so `ff-data-engineering`, `ff-ios`, and `ios-qa-agent-1` can index in parallel. The lock only blocks legitimate overlap on the same SQLite DB. Legacy callers passing no `repo_root` still get the global lock file for backwards compatibility.
- **Stale-PID auto-clear on lock acquire.** If the lock file records a PID that is no longer alive (`os.kill(pid, 0)` raises `ProcessLookupError`), the new claimant truncates the file and retries the `flock` once before reporting busy. This fixes the post-`kill -9` failure mode where a runaway `codegraph init --index` leaves a lock file pointing at a dead PID and every subsequent indexer attempt sees `Another CodeGraph indexer is already running (pid 80417)` indefinitely. Lock files owned by a *different* user are never blown away (treated as alive by design).
- **Idle MCP-pipe keepalive.** Complements v0.5.3's per-tool-call keepalive: a new `_IdleKeepalive` thread emits a small `notifications/message` every 25s when no tool call is in flight and the server is otherwise idle. Some Cursor builds close the stdio MCP transport for a chat that has been quiet for a while, producing `Tool execution error. Not connected` on the agent's very next call â even though the daemon is healthy. Bytes flowing on the pipe defeat that heuristic. Frames suppress automatically while any tool call is running (the per-call keepalive already handles that window) and stop on `BrokenPipeError`. Cost: ~150 bytes per frame, ~22 KB/hour. Tunable via `PUPPETMASTER_MCP_IDLE_KEEPALIVE_INTERVAL_SECONDS` (default 25, minimum 5) and `PUPPETMASTER_MCP_IDLE_KEEPALIVE_DISABLED=1`.
- **Agents now know how to fall back to the CLI when MCP drops.** The Cursor rule (`.cursor/rules/puppetmaster-workflow.mdc`) and `AGENTS.md` both gained a "When MCP fails" section with a complete mapping from every `puppetmaster_*` MCP tool to its `python -m puppetmaster ...` CLI equivalent (plus the bundled `codegraph` commands). The rule explicitly tells agents to **not** stop work on `Tool execution error. Not connected`, and to only ask the user to restart MCP in Cursor Settings if `python -m puppetmaster mcp list` shows zero alive servers. Read-only CLI commands auto-pivot to the project state dir that owns the job (v0.5.4-beta.2), so the fallback works from any cwd with zero manual state-dir wrangling.
- Tests: 134 passing (added 9 covering per-repo lock paths, parallel-different-repo claims, same-repo busy, stale-PID auto-clear, the `_pid_is_alive` helper, idle keepalive emission, suppression-during-tool-call, broken-pipe stop, env disable). End-to-end smoke-tested: `notifications/message` `idle_keepalive` frames arrive on the wire at the configured interval while the server is idle.

## v0.5.4-beta.2

- **Adapter detection now looks where the SDK actually lives.** `puppetmaster adapters` and `puppetmaster doctor` previously reported `cursor: configured=false` from any workspace other than the Puppetmaster install dir, because `_cursor_sdk_installed` only checked `<cwd>/node_modules/@cursor/sdk` â but `cursor_sdk_runner.mjs` resolves the SDK from the Puppetmaster *package* dir at runtime. The check now searches both the workspace and the package install (and an explicit `PUPPETMASTER_HOME` escape hatch), so diagnostics agree with what the swarm actually does.
- **Cross-workspace job lookup for read-only CLI commands.** `puppetmaster show`, `artifacts`, `diff`, `feed`, `logs`, `events`, `status`, `memory`, and `open` now auto-pivot to the project state dir that owns a given `job_id` if it isn't present in the current workspace's state dir. No more `PUPPETMASTER_STATE_DIR=~/Library/.../ff-data-engineering-cfbfad67d9fc python -m puppetmaster show ...` â just paste the job id from any cwd. Explicit `--state-dir` or `$PUPPETMASTER_STATE_DIR` overrides still take precedence (write-side commands always use the caller's workspace, never pivot).
- **New `puppetmaster projects` command + `puppetmaster jobs --all-projects` flag.** `projects` lists every Puppetmaster project state dir on this machine with job counts and last activity. `jobs --all-projects` flattens jobs from every project into one stream with a project column. Together they make "which workspace owns this job?" a one-liner.
- **Orphan self-termination via stdin staleness watcher.** Cursor's MCP "lease" lifecycle periodically re-creates the logical client without killing the previous Python server, so before this release Puppetmaster could accumulate one MCP server per lease cycle â each still holding SQLite handles and competing for the CodeGraph indexer lock. The new `_InputStalenessWatcher` measures inbound JSON-RPC traffic directly (not just process liveness like the heartbeat thread): if no stdin message arrives for 10 minutes **and** there are zero in-flight tool calls, the watcher closes stdin so the main loop sees EOF and exits through the normal `finally` block (deregister, stop heartbeat, shut down executor). No `os._exit`, no leaked tracking files. Tunable via `PUPPETMASTER_MCP_INPUT_STALE_SECONDS`, `PUPPETMASTER_MCP_INPUT_STALE_CHECK_SECONDS`, and `PUPPETMASTER_MCP_INPUT_STALE_DISABLED`.
- **Explicit Cursor-Node invocation for CodeGraph.** New `resolve_codegraph_invocation()` in `puppetmaster.codegraph` returns `[cursor_node, codegraph.js]` whenever Cursor's bundled Node and the global `@colbymchenry/codegraph` install are both discoverable. Every subprocess that previously invoked the bare `codegraph` shim â `codegraph_context`, `codegraph_status_line`, `run_codegraph_cli`, and the background `codegraph_index_runner` â now invokes CodeGraph under Cursor's Node first, with a transparent fallback to the PATH shim when Cursor isn't installed (Linux, headless CI). This closes the 18-hour-runaway-indexer class of bug, where a stray shell invocation under Homebrew Node would fall back to WASM SQLite, lock the DB, and burn 99% CPU for hours. `PUPPETMASTER_CODEGRAPH_NODE` / `PUPPETMASTER_CODEGRAPH_JS` env vars are an escape hatch for non-standard installs.
- **Doctor distinguishes shell-Node WASM from Cursor-Node WASM.** `puppetmaster doctor`'s `codegraph` check used to warn whenever the shim on PATH reported WASM, even after `repair-codegraph` had successfully rebuilt better-sqlite3 for Cursor's Node â leading to misleading "broken" diagnoses when MCP was actually healthy. The check now runs against the same invocation Puppetmaster uses at runtime (`resolve_codegraph_invocation()`) and reports `ok (verified under Cursor's bundled Node)` when the runtime that matters is healthy.
- New tests covering invocation-resolution under Cursor Node, environment overrides, the fallback path, staleness-watcher trigger/hold-off/reset, env-disable, dispatcher counter, doctor's Cursor-Node disambiguation, SDK detection from the package install dir, and cross-workspace job lookup. Total suite at 125 tests, all passing.

## v0.5.3-beta.1

- **Tool-call keepalive notifications.** Every long-running MCP `tools/call` now spawns a per-call `_ToolCallKeepalive` daemon thread that emits MCP-spec `notifications/message` frames every 10 seconds (after a 5-second grace period) for as long as the handler runs. Short calls pay zero protocol cost; the goal is to keep bytes flowing on the stdio pipe so Cursor's MCP client stops treating slow tool calls as a dead transport. This is the prevention complement to v0.5.2's cleanup â together they cover both "stop the drop from happening" and "recover cleanly when it does."
- All keepalive frames are unidentified JSON-RPC notifications (no `id`) and carry a structured `data.kind = tool_call_progress` payload with the tool name, request id, and elapsed time so logs and progress UIs can render them.
- Tunable via `PUPPETMASTER_MCP_KEEPALIVE_AFTER_SECONDS`, `PUPPETMASTER_MCP_KEEPALIVE_INTERVAL_SECONDS`, and `PUPPETMASTER_MCP_KEEPALIVE_DISABLED`. Default behaviour is on and conservative.
- Broken-pipe detection: if the emitter sees a dead stdio (`BrokenPipeError`/`OSError`), the keepalive thread shuts down cleanly instead of spinning. Post-response races are also closed via a stop-check inside the `_STDOUT_LOCK`.
- README troubleshooting section now distinguishes the prevention layer (this release) from the recovery layer (v0.5.2 mcp registry + cleanup tools).

## v0.5.2-beta.1

- **MCP server process registry + orphan cleanup.** Every Puppetmaster MCP server now writes a tracking file (PID, workspace, started_at, last_heartbeat) at startup, bumps its heartbeat from a daemon thread, and removes its file on a clean exit. New servers prune dead tracking files on startup so orphans from prior `Tool execution error. Not connected` cycles get reaped automatically â no more `pkill -f puppetmaster.mcp_server` from a shell.
- New `puppetmaster/mcp_registry.py` module with `register()`, `heartbeat()`, `deregister()`, `list_entries()`, `prune_dead()`, `kill_stale()`, and a `HeartbeatThread`. Per-user storage lives under `~/Library/Caches/puppetmaster/mcp-servers/` on macOS and `$XDG_CACHE_HOME/puppetmaster/mcp-servers/` on Linux; overridable via `PUPPETMASTER_MCP_REGISTRY_DIR`.
- New CLI surface: `python -m puppetmaster mcp list` (with `--json`) and `python -m puppetmaster mcp cleanup` (`--kill-stale`, `--stale-after-seconds`, `--json`). Lists every tracked server with alive/stale/dead flags and reclaims dead entries; `--kill-stale` SIGTERMs (and SIGKILLs after a grace period) servers whose heartbeat is older than the threshold. The current PID is never signalled.
- New MCP tools `puppetmaster_mcp_status` and `puppetmaster_mcp_cleanup` so an agent can self-diagnose and self-heal right after a transport reconnect without you running anything in a shell.
- `puppetmaster doctor` now includes an `mcp-servers` check that warns when dead tracking files or stale-but-alive servers are present, and points at the new cleanup command. This is the smoking gun behind a stale `Tool execution error. Not connected` symptom.
- README: new "`Tool execution error. Not connected` from Cursor" Troubleshooting section explaining the failure mode (Cursor closes the stdio transport while the swarm keeps running), the diagnostic command, the cleanup command, and the durable-state implication that orphan reconnects are recoverable.

## v0.5.1-beta.1

- **Self-healing CodeGraph SQLite repair.** New `python -m puppetmaster repair-codegraph` CLI command and matching `puppetmaster_repair_codegraph` MCP tool that auto-detect Cursor's bundled Node, locate the global `@colbymchenry/codegraph` install, and `npm rebuild better-sqlite3` against the right runtime â then verify the backend reports as native. This closes the most common Cursor footgun: a shell-Node `npm rebuild` builds for the wrong ABI (Homebrew Node 23 vs. Cursor's bundled Node 22), so the Puppetmaster MCP keeps falling back to slow WASM SQLite and emits spurious `database is locked` errors.
- Rewrite `CODEGRAPH_NATIVE_SQLITE_HINT` and `puppetmaster doctor`'s warn message to explain the dual-Node ABI trap and point users at `puppetmaster repair-codegraph` instead of the generic `npm rebuild` command that lands on the wrong runtime.
- New `puppetmaster/codegraph_repair.py` module with `find_cursor_node()`, `find_codegraph_install()`, and `repair_codegraph_sqlite()` â covered by tests for macOS/Linux/Windows candidate paths, explicit overrides, rebuild failure surfacing, and verification parsing.
- README: new Troubleshooting section documenting the dual-Node-ABI gotcha, the ABI tradeoff (rebuilding for Cursor breaks the terminal until you rebuild back), and the one-command fix.

## v0.5.0-beta.1

- **Multi-threaded MCP request dispatch.** Replace the single-threaded `for line in sys.stdin` loop with a `ThreadPoolExecutor` so long-running tool calls never block the stdio transport. This fixes the "Tool execution error. Not connected" failure mode where a heavy CodeGraph call would silently freeze every other agent tool call. Worker count is configurable via `PUPPETMASTER_MCP_WORKERS` (default 8).
- **Background CodeGraph indexer.** `puppetmaster_codegraph_init(index=true)` now runs the fast init synchronously and dispatches the slow `codegraph index` to a detached subprocess via the new `puppetmaster/codegraph_index_runner.py` launcher, returning immediately with a `run_id`, `pid`, and stdout/stderr log paths. Added a dedicated `puppetmaster_codegraph_index` MCP tool for the standalone background-index case.
- **Global indexer lock.** A user-scoped lock file (`~/Library/Caches/puppetmaster/codegraph-indexer.lock` on macOS, `$XDG_CACHE_HOME/puppetmaster/...` on Linux, overridable with `PUPPETMASTER_CODEGRAPH_LOCK_DIR`) serializes CodeGraph indexers so two parallel runs can never trash a SQLite database. Lock-busy returns a clear `CodegraphLockBusy` payload with the holder PID and a `pkill` hint.
- **Broken native-SQLite detection.** `puppetmaster doctor` and `puppetmaster_codegraph_status` now flag the `better-sqlite3` WASM fallback (Node ABI mismatch) and surface the `npm rebuild better-sqlite3` fix-it hint. `codegraph_native_sqlite_broken(status_output)` is the helper.
- Shorten `DEFAULT_INIT_TIMEOUT_SECONDS` from 600 â 60 since synchronous init is now bounded to the fast scaffold-creation step; indexing is always asynchronous.

## v0.4.0-beta.1

- Bundle six CodeGraph CLI commands into the Puppetmaster MCP (`puppetmaster_codegraph_search`, `_context`, `_affected`, `_files`, `_status`, `_init`) so Cursor Agent only needs one MCP server for both orchestration and repo intelligence.
- Auto-inject CodeGraph context into Cursor and Claude Code worker prompts when the target repo is initialized; tag verification artifacts with `context:codegraph` so the operator can confirm shared intelligence was used.
- Make MCP swarm starts asynchronous: `puppetmaster_start_swarm`, `_start_cursor_swarm`, and friends return a `job_id` immediately instead of holding the MCP call open.
- Add push-style live artifact streaming: `puppetmaster_live_artifacts_follow` (MCP) and `python -m puppetmaster feed <job> --follow` (CLI) long-poll the durable SQLite event cursor and return as soon as a new artifact lands.
- Add warm worker daemon mode (`python -m puppetmaster daemon --roles ...`) for local swarms that want to avoid repeated worker process startup.
- Make Puppetmaster the default subagent runtime: `.cursor/rules/puppetmaster-workflow.mdc` (`alwaysApply: true`) plus a top-level `AGENTS.md` direct Cursor Agent and Claude Code to route non-trivial work through Puppetmaster by default.
- Move runtime state out of the repository by default (macOS: `~/Library/Application Support/puppetmaster/projects/...`, Linux: `~/.local/state/puppetmaster/projects/...`). Override with `--state-dir` or `PUPPETMASTER_STATE_DIR`.
- Parse Cursor SDK swarm output into typed artifacts instead of leaving raw stdout blobs.
- Add cost-structure benchmark `bench/three_way.py` (Agent only vs CodeGraph alone vs Puppetmaster + CodeGraph) and prompt-enrichment harness `bench/codegraph_ab.py`. Numbers in the README and `bench/README.md` are reproducible from these scripts.
- Reposition the README so Puppetmaster's standalone identity (durable state for parallel coding-agent swarms) is the headline, with CodeGraph as an explicit optional integration.

## v0.3.0-beta.1

- Ship the Cursor / VS Code extension with a Puppetmaster activity-bar control panel.
- Add the Cursor Agent MCP server so Agent chat can call Puppetmaster tools directly.
- Add MCP tools for `doctor`, Cursor review/plan, Claude Code implementation, logs, artifacts, and partial summaries.
- Add the Claude Code full-edit adapter with dirty-worktree protection and patch artifact capture.
- Fix editable Python install for local source-checkout usage.
- Expand Cursor, MCP, Claude Code, and daily-driver docs.

## v0.2.0-beta.1

- Position Puppetmaster as a supervised daily-driver beta for Cursor swarm workflows.
- Add run-management commands for latest job lookup, logs, reruns, cleanup, patch artifact review, and approval events.
- Add dry-run Cursor workflow support.
- Add full-edit Claude Code CLI adapter and `puppetmaster claude` command.
- Harden job and worker failure handling.
- Add SQLite schema version metadata and doctor validation.
- Retrieve promoted memory into new task payloads.
- Expand production, security, contribution, and release documentation.

## v0.1.0

- Establish the core local swarm runtime.
- Add subprocess workers, structured artifacts, stitching, and memory promotion.
- Add file and SQLite coordination backends.
- Add shell and optional Cursor adapters.
- Add crash recovery demo, CI, and starter docs.

## Planned v0.2.0

- Broaden provider adapters beyond Cursor.
- Improve patch artifact generation and isolated apply flows.
- Add richer watch output and scripting-friendly JSON modes.
