# Adapters

Puppetmaster adapters let different agent/tool providers plug into the same worker runtime.

> **Pilots vs adapters.** A *pilot* (Cursor Agent chat, Claude Desktop, Hermes,
> Grok Bot) calls MCP tools to start and supervise jobs. An *adapter* is a
> leased subprocess worker that claims tasks. Grok Bot is a pilot that needs
> remote MCP — see [GROK_BOT.md](GROK_BOT.md). Pi is a stdio TUI/pilot ([PI.md](PI.md)). There is no `grok-bot` worker adapter until Grok Bot ships a task-dispatch API, and there is no `pi` worker adapter (Pi stays the TUI).

Every adapter receives:

- `Task`
- `goal`
- `worker_id`

Every adapter returns structured `Artifact` objects.

## Built In

### `local`

Deterministic local artifacts for demos and contract tests.

### `shell`

Runs bounded shell commands and emits verification artifacts.

```json
{
  "role": "verify-runtime",
  "instruction": "Verify Python is available.",
  "adapter": "shell",
  "payload": {
    "command": ["python", "--version"],
    "timeout_seconds": 10
  }
}
```

### `cursor`

Runs a local Cursor SDK one-shot agent through `@cursor/sdk`.

Requirements:

- Node
- `npm install`
- `CURSOR_API_KEY`

```json
{
  "role": "repo-agent",
  "instruction": "Ask Cursor to inspect the repository.",
  "adapter": "cursor",
  "payload": {
    "prompt": "Inspect this repo and recommend the next engineering step.",
    "model": "default",
    "cwd": ".",
    "timeout_seconds": 300
  }
}
```

### `claude-code`

Runs the Claude Code CLI in non-interactive mode and allows real repository edits. The prompt is piped on stdin (`claude --print` with no positional) so a large enriched prompt stays under Windows' 32767-character `CreateProcess` cap.

Requirements:

- Claude Code CLI installed as `claude`, or `CLAUDE_CODE_COMMAND` / `payload.executable` set.
- Claude Code authenticated locally.
- A reviewed workflow config, because this adapter can modify files.

Quick setup without a global install:

```bash
npx -y @anthropic-ai/claude-code --version
CLAUDE_CODE_COMMAND="npx -y @anthropic-ai/claude-code" puppetmaster claude "Review this repo" --permission-mode acceptEdits
```

If the adapter returns `failure=not_authenticated`, run Claude Code interactively and complete `/login`, then retry.
If it returns `failure=billing_or_quota`, Claude Code is authenticated but the configured billing/quota cannot run the request yet.
If it returns `failure=dirty_worktree`, run from a clean repo/worktree or set `payload.allow_dirty=true` after reviewing the existing diff.

Default permission mode is `acceptEdits`, which is intentionally edit-capable. Use `bypassPermissions` only in isolated worktrees or disposable sandboxes.

A headless `acceptEdits` run cannot answer permission prompts, so any shell command without an allow rule is refused. Unless the payload sets `allowed_tools`, write-capable runs get a default allow-list for verifying and committing their own work: local git (`status`, `diff`, `log`, `show`, `add`, `commit`, `restore`) and the usual test/typecheck runners (`npx tsc`/`vitest`/`eslint`, `npm`/`pnpm` scripts, `pytest`, `unittest`, `uv run`, `make test`, `go test`, `cargo test`/`check`). `git push`, network and destructive commands stay refused. An explicit `allowed_tools` replaces the default.

```json
{
  "role": "claude-implement",
  "instruction": "Use Claude Code to implement the requested change.",
  "adapter": "claude-code",
  "payload": {
    "prompt": "Implement the change and run the relevant tests.",
    "cwd": ".",
    "permission_mode": "acceptEdits",
    "allowed_tools": ["Read", "Edit", "Bash"],
    "timeout_seconds": 900
  }
}
```

If Claude Code edits tracked files, Puppetmaster records a `patch` artifact containing the resulting unified diff, changed files, base SHA, and revert guidance.

#### Lean worker profile (default since v1.52.0)

A worker gets the project, not the person. Claude Code loads your personal memory files (`~/.claude/CLAUDE.md`, `~/.claude/rules/`), your skills and your MCP servers into each session. That context is for you as the pilot. A worker has its own brief, and it pays for that context on each start.

By default, Puppetmaster starts each Claude Code worker with these arguments:

| Argument | Effect |
| --- | --- |
| `--setting-sources project,local` | The worker reads the `CLAUDE.md` and the settings of the repository. It does not read your personal memory files, skills or MCP servers. |
| `--settings <your settings.json>` | Your environment block, credential helpers, permission rules and hooks stay active. |
| `--strict-mcp-config` | No MCP server starts for the worker, unless you name one with `--mcp-config` in `payload.extra_args`. |

What changes for you:

- A convention that a worker must obey belongs in the `CLAUDE.md` of the repository. A convention that is only in your personal memory files does not reach a worker.
- A value in your `settings.json` now has priority over the same key in a project settings file. Permission rules of all files still add together.
- An argument in `payload.extra_args` wins. Puppetmaster adds no second `--setting-sources` or `--settings`.

To turn the profile off, set `PUPPETMASTER_CLAUDE_LEAN=0` for all workers, or `payload.lean_profile: false` for one task. A worker that ran with the profile has `profile:lean` in the evidence of its verification artifact.

Measured on one machine (Claude Code 2.1.316, about 155 KB of personal rules, three MCP servers): the context of a worker start went from 108,700 to 33,500 tokens. One small edit task had an API-equivalent cost of $0.362 without the profile and $0.049 with it, with the same tool calls and the same result. Your numbers depend on the size of your personal memory files.

### `openai`

Calls the OpenAI Chat Completions API directly with `OPENAI_API_KEY` (or `OPENAI_BASE_URL` for compatible providers). Returns the same finding / risk / decision / verification artifact shape as the other adapters, plus `tokens_in` / `tokens_out` / `tokens_total` captured from the API's `usage` payload — the only adapter besides `codex` that gives you billing-grade token telemetry.

Requirements:

- `OPENAI_API_KEY`, or pass `payload.openai_api_key`.
- Optional: `OPENAI_BASE_URL` / `OPENAI_ORG_ID` / `payload.openai_organization`.

```json
{
  "role": "explore",
  "instruction": "Summarize the auth module.",
  "adapter": "openai",
  "payload": {
    "prompt": "Inspect the auth module and emit a finding per concrete risk.",
    "model": "gpt-5.4-mini",
    "cwd": ".",
    "timeout_seconds": 300
  }
}
```

### `codex`

Shells out to the official OpenAI Codex CLI (`codex exec --json`) — the OpenAI-side analog of the Claude Code CLI. The Codex CLI ships a real coding-agent loop (file edits, shell, search, tool use) on top of `gpt-5.5` / `gpt-5.4` / `gpt-5.4-mini`, so the adapter can act on the repo, not just answer. The prompt is piped on stdin (`codex exec -`) so a large enriched prompt stays under Windows' 32767-character `CreateProcess` cap.

This adapter is the most telemetry-rich of the four live adapters: it parses Codex's structured JSONL event stream (`--json`) and captures real `input_tokens`, `output_tokens`, `cached_input_tokens`, `reasoning_output_tokens`, and `thread_id` from `turn.completed.usage` into the verification artifact payload. The full event stream is spooled to a sidecar log so nothing is silently dropped.

Requirements:

- Codex CLI installed: `npm install -g @openai/codex` (binary: `codex`), or `CODEX_COMMAND` / `payload.executable` set to a custom path.
- Codex CLI authenticated locally. The simplest path is `printenv OPENAI_API_KEY | codex login --with-api-key` (or `codex login` for ChatGPT-account auth).
- A reviewed workflow config, because this adapter can modify files in the configured `cwd` under the default `workspace-write` sandbox.

For Puppetmaster MCP inside Codex, install selected credential env explicitly:

```bash
python -m puppetmaster install-codex-mcp --inherit-env OPENAI_API_KEY,CODEX_HOME
python -m puppetmaster install-codex-mcp --map-env CODEX_HOME=MY_CODEX_API_HOME
python -m puppetmaster install-codex-mcp --env-file ~/.config/puppetmaster/env.zsh
```

Keep secrets in a private env file (`chmod 600`) instead of inline MCP config. `CODEX_HOME` is Codex's canonical auth-home variable, not a Puppetmaster requirement; use `--map-env CODEX_HOME=YOUR_LOCAL_NAME` if your machine uses a different local variable name. `puppetmaster doctor --json` reports credential visibility and billing-source evidence without printing values, and Codex billing detection reads `$CODEX_HOME/auth.json` before falling back to `~/.codex/auth.json`.

Defaults are tuned for non-interactive automation: `approval_policy="never"`, `--sandbox workspace-write`, `--ephemeral`, `--skip-git-repo-check`. Use `payload.sandbox="read-only"` for explore / plan tasks that should never touch the worktree. Opt in to `payload.dangerously_bypass_approvals_and_sandbox=true` only when the surrounding environment is already externally sandboxed.

A fresh Codex worker runs `--ephemeral` unless one of these rules applies.
The first rule that applies wins:

| Rule | Result | `ephemeral_source` |
| --- | --- | --- |
| The worker resumes a thread | Session kept | `resume` |
| `payload.ephemeral` is set (by the caller or the selected model's registry defaults) | That value | `payload` |
| `payload.review_loop` is true | Session kept | `review_loop` |
| `PUPPETMASTER_CODEX_EPHEMERAL=0` or `1` | That value | `operator_default` |
| None of these | `--ephemeral` | `default` |

Set `PUPPETMASTER_CODEX_EPHEMERAL=0` to keep the sessions of all fresh Codex
workers, including unpinned starts, which get no registry defaults. Any
other value than `0` or `1` fails the launch. Each Codex receipt records
`ephemeral` and `ephemeral_source`.

If the adapter returns `failure=not_authenticated`, run `printenv OPENAI_API_KEY | codex login --with-api-key` once.
If it returns `failure=dirty_worktree`, run from a clean tree, or set `payload.allow_dirty=true`, or downgrade to `payload.sandbox="read-only"`.
If it returns `failure=missing_cli`, install the CLI with `npm install -g @openai/codex`.

```json
{
  "role": "codex-implement",
  "instruction": "Use Codex to implement the requested change and run tests.",
  "adapter": "codex",
  "payload": {
    "prompt": "Implement the change and run the relevant tests.",
    "model": "gpt-5.4-mini",
    "cwd": ".",
    "sandbox": "workspace-write",
    "timeout_seconds": 900
  }
}
```

Like Claude Code, when Codex edits tracked files, Puppetmaster records a `patch` artifact alongside the verification artifact.

### `fx`

Shells out to the [fx](https://fx.sh) CLI (`fx ask --json`). One JSON object on stdout carries billing-grade `usage.input_tokens` / `output_tokens`. The prompt goes on stdin, never argv.

Requirements:

- fx CLI on PATH (`FX_COMMAND` or `payload.executable` to override).
- A configured fx model provider. There is no `--model` flag. `payload.model` is forwarded as `FX_MODEL`; the verification payload records the model fx reports as `model` and keeps the request in `model_requested`.

Defaults for unattended runs: `--auto` (fx's own safety reviewer) and `--no-save`. `--full-access` is opt-in and never inferred from write capability.

| `payload` key | effect |
|---|---|
| `permission_mode` | `auto` (default), `full-access`, or `ask` |
| `full_access` | shorthand for `permission_mode="full-access"` |
| `model` | forwarded as `FX_MODEL` |
| `save_session` | keep the fx session instead of `--no-save` |
| `resume_session_id` | continue an existing fx session (`--resume-id`) |
| `system_prompt` | replace fx's built-in base prompt (`--system`) |
| `max_worker_depth` | allow fx-inside-Puppetmaster-inside-fx (default `0`) |
| `allow_mcp` | load the operator MCP profile (default off via `FX_DISABLE_MCP=1`) |

`ask` has no read-only flag, so an analyze task is instructed read-only (`enforcement: "prompt-only"`) and stamped `write_capable=False`. Auto-pick never prefers fx: it is last in `IMPLEMENT_ADAPTER_PRIORITY`, and `adapter_is_available` is false unless the CLI is on PATH.

Failure codes: `fx_unparseable_result`, `fx_exit_code`, `nested_fx_worker`, `missing_cli`.

```json
{
  "role": "fx-implement",
  "instruction": "Implement the requested change and run the relevant tests.",
  "adapter": "fx",
  "payload": {
    "prompt": "Implement the change and run the relevant tests.",
    "cwd": ".",
    "permission_mode": "auto",
    "timeout_seconds": 900
  }
}
```

When fx edits or creates files, Puppetmaster records a `patch` artifact alongside the verification artifact, including untracked files added by the worker.

### `hermes`

Shells out to the NousResearch [Hermes](https://hermes-agent.nousresearch.com) CLI (`hermes chat`) — a personal AI agent with its own terminal, browser, memory, and skills. The adapter runs Hermes headlessly (`-q`/`--quiet`/`--cli`) as either an **analyze** worker (read-only findings) or a **full-edit** worker (`payload.mode="implement"`), mirroring the Claude Code / Codex subprocess, git-snapshot, sidecar-spool, and PATCH-attribution semantics.

Two Hermes quirks the adapter handles explicitly:

- **Process-group isolation.** Hermes kills its own process group on exit, so every run uses `start_new_session=True` — teardown can never reach the orchestrator parent.
- **Unreliable exit codes.** A non-zero exit after a successful edit is common (provider flakiness, pgroup teardown). Implement-mode success is therefore determined from the captured **git diff**, and analyze-mode success is parsed from stdout — not from the exit code alone.

Like the other CodeGraph-aware adapters, a Hermes worker gets task-relevant CodeGraph context auto-injected into its prompt when `.codegraph/` exists; the verification artifact's `evidence` then includes `context:codegraph`.

**Preferred browser adapter.** Hermes exposes a `browser` toolset (`hermes chat -t browser`), and the adapter passes `payload.toolsets` straight through. The first-class **browser swarm** (`puppetmaster browser` / `puppetmaster_start_browser_swarm`, built on `puppetmaster/browser.py`) prefers Hermes for that reason, including Hermes' local-engine fallback for private/VPN-only hosts. The keys-only `agentic` adapter is the fallback (stdlib CDP; see below). Cursor/Claude Code/Codex have no headless browser toolset wired in Puppetmaster. See `docs/CLI_REFERENCE.md` (Browser swarm) for the guardrails (React-controlled inputs, network-truth, strong-model floor) and the acting-agent safety posture.

Requirements:

- Hermes CLI installed and on PATH (binary: `hermes`), or `HERMES_COMMAND` / `payload.executable` set to a custom path.
- Hermes authenticated with at least one inference provider (`~/.hermes/.env` API keys or `~/.hermes/auth.json` OAuth state). `puppetmaster doctor` reports Hermes credential visibility without printing values.

Register the Puppetmaster MCP inside Hermes so the Hermes agent can drive swarms:

```bash
python -m puppetmaster install-hermes-mcp
```

One command makes Hermes a **full auto-invocation host**: it registers the MCP server in `~/.hermes/config.yaml`, wires Hermes' native `pre_llm_call` / `pre_tool_call` shell hooks (so focused single edits auto-steer to `puppetmaster_edit` and broad work to a swarm), and installs the bundled `puppetmaster` skill into `~/.hermes/skills` (durable procedural knowledge — verb decision tree, CodeGraph-first flow, trust gate). All three steps are idempotent and non-destructive; an existing customized skill is left untouched unless you pass `--force`. `puppetmaster setup` does the same as part of first-run.

If the adapter returns `failure=missing_cli`, install Hermes or set `HERMES_COMMAND` / `payload.executable`.
If it returns `failure=dirty_worktree` in implement mode, run from a clean tree or set `payload.allow_dirty=true`.

```json
{
  "role": "hermes-analyze",
  "instruction": "Use Hermes to map the auth flow and emit evidenced findings.",
  "adapter": "hermes",
  "payload": {
    "cwd": ".",
    "toolsets": [],
    "timeout_seconds": 240
  }
}
```

When a Hermes implement worker edits tracked files, Puppetmaster records a `patch` artifact alongside the verification artifact.

### `antigravity`

Runs the Google Antigravity CLI (`agy`) headlessly. The prompt is sent on stdin as one stream-json user event (`--input-format stream-json` + `--output-format stream-json`) so Windows `CreateProcess` does not hit argv-length WinError 206. Do not pass `-p=`. Supports Gemini 3.7 Flash (`gemini-3.7-flash`), Gemini 3.6 Flash, Gemini 3.5 Flash, and Gemini 3.1 Pro. Model slugs that already encode effort (`gemini-3.7-flash-high`) do not also get `--effort`. Live `agy` 1.1.18 rejects `--effort` on Gemini 3.5 Flash, so that slug never receives it. The task workspace is passed once as `--add-dir` (a real CLI flag on 1.1.18); `extra_args` cannot inject additional dirs.

CLI: `python -m puppetmaster antigravity "Goal" --mode analyze` (alias `agy`). Enable a restricted lock with `puppetmaster platform enable antigravity` — nothing enables antigravity in anyone's lock by default. Discover the curated catalog with `models discover --source antigravity` after `agy` is installed; `models init` does not seed antigravity starter-registry rows.

Two execution modes:
- **`plan`** (analyze / read-only): Audit or inspection without modifying the working tree.
- **`accept-edits`** (implement / full-edit): Headless `agy` 1.1.18 keeps `toolPermission=request-review` even with `--mode accept-edits`, so command/write tools are auto-denied unless `--dangerously-skip-permissions` is passed. Implement mode adds that flag by default; set `payload.dangerously_skip_permissions=false` to opt out. Never added in plan mode.

Telemetry and Billing:
- Captures input tokens, output tokens, thinking/reasoning tokens, and cache read tokens from the final `event==result` payload (same shape as `--output-format json`).
- Billing is `plan` when `~/.gemini/antigravity-cli` contains session files, or `api` when `GEMINI_API_KEY` / `GOOGLE_API_KEY` is set *and* `agy` is on PATH. An empty settings directory or a stray Gemini key without `agy` is **not** healthy. `agy` merely on PATH is **not** an authenticated session.

Requirements:
- `agy` CLI installed and on PATH, or `AGY_COMMAND` / `ANTIGRAVITY_COMMAND` / `payload.executable` set.
- **Account login:** sign in through `agy` so session files exist under `~/.gemini/antigravity-cli` (an empty directory is not a login).
- **API key (agy 1.1.18):** set `"modelProvider": "gemini"` in `~/.gemini/antigravity-cli/settings.json` **and** export `GEMINI_API_KEY`. A key alone has no effect. Live `agy` reads `GEMINI_API_KEY` from the environment, not `.env` files. `GOOGLE_API_KEY` is a Puppetmaster billing signal only when `agy` is on PATH; the CLI does not consume it.

```json
{
  "role": "gemini-audit",
  "instruction": "Audit auth module and identify token expiration issues.",
  "adapter": "antigravity",
  "payload": {
    "model": "gemini-3.7-flash",
    "effort": "high",
    "mode": "plan",
    "cwd": ".",
    "timeout_seconds": 300
  }
}
```

### `agentic`

Runs Puppetmaster's **standalone, provider-agnostic worker**: an in-process tool-use loop that calls provider HTTP APIs directly with your own API key (or AWS IAM for Bedrock). No external agent CLI (no Cursor, Claude Code, Codex, or Hermes binary required) — just a visible provider credential such as `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `OPENROUTER_API_KEY`, `OPENCODE_GO_API_KEY`, `ZAI_API_KEY` / `GLM_API_KEY` / `Z_AI_API_KEY`, `MINIMAX_API_KEY`, `NVIDIA_API_KEY`, or AWS Bedrock (`AWS_BEARER_TOKEN_BEDROCK` / `AWS_ACCESS_KEY_ID`+`AWS_SECRET_ACCESS_KEY` / `~/.aws`, with `provider=bedrock`).

**OpenCode Go (v1.21.9+).** First-class `provider=opencode-go` uses the same `OPENCODE_GO_API_KEY` subscription credential as Marionette against `https://opencode.ai/zen/go/v1` (not OpenRouter). Model ids are flat (`deepseek-v4-flash`, `kimi-k3`, `gpt-5.6-luna`, …). The published endpoint table is honored: most models use `/chat/completions`, MiniMax/Qwen use `/messages`, and GPT 5.6 Luna uses the stdlib OpenAI Responses client (`/responses`, Bearer auth only — no ChatGPT-only headers). Upstream `Request blocked by upstream provider` 401s are treated as retryable vendor blocks, not dead keys.

**Z.AI / MiniMax / NVIDIA NIM (v1.21.12+).** First-class `provider=zai`, `provider=minimax`, and `provider=nvidia` reuse the same keys Marionette keyed pilots already hold. Z.AI and NVIDIA speak the OpenAI wire (`https://api.z.ai/api/paas/v4`, `https://integrate.api.nvidia.com/v1`); MiniMax speaks the Anthropic wire at `https://api.minimax.io/anthropic` (driver normalizes `/v1` before `/messages`).

**AWS Bedrock (v1.19+).** First-class `provider=bedrock` uses the Bedrock **Converse** API (Claude, Nova, DeepSeek, Z.AI, Moonshot, Qwen, … — whatever your account allow-lists). Model ids are discovered at runtime via `ListFoundationModels` / `ListInferenceProfiles` and merged into the agentic registry (`models discover --source agentic`). Prompt caching stamps Converse `cachePoint`s (same `PUPPETMASTER_PROMPT_CACHE` kill switch as Anthropic); token and cost meters fold cache reads into `tokens_cached` / `price_job` / `puppetmaster savings` exactly like other providers.

Two modes share one loop:

* **analyze** (read-only): read/search the tree — including `graph_search` / `graph_context` over the CodeGraph symbol index when the repo is graphed — and emit the same finding/risk/decision artifacts as other adapters. A clean run that returns unstructured prose gets one stricter JSON-only reprompt before it is accepted as degraded (`retry:recovered` / `retry:exhausted` evidence).
* **implement** (full-edit): additionally gets `write_file` / `edit_file` (with `replace_all`) / `delete_file` and a self-verify `run_terminal` (on by default in implement mode; opt out with `payload.allow_terminal=false`), plus the opt-in web tools. Git-diff PATCH attribution runs through the same machinery as the CLI adapters. A run that stops without touching a file is nudged once to actually implement, and is reported **`degraded`** (never `passed`) when it still produces no diff — so a no-op can't masquerade as success.

**Web research (v1.59.0+).** With `payload.allow_web=true`, both modes get two tools that need no key and no browser:

* `web_search(query)` gives titles, addresses and snippets, at most 8. With no setup it asks `html.duckduckgo.com`. That site publishes no limit, and it can answer a program with a check for a person after a small number of searches. Puppetmaster does not go around that check. All workers of a machine share one queue for the site (one search starts each second). After a refusal the site gets no search for 10 minutes or longer, and all searches use the search of Wikipedia, which is open to programs. The answer then says so.
* `web_search(query, source)` asks an open index of another kind (v1.61.0+). `papers` is Crossref, `forum` is Hacker News, `code` is the repositories of GitHub, and `archive` is the texts of the Internet Archive. They need no key and do not use the queue above. They get the words of the query also when you set your own search service.
* For a research swarm, set up a search service that allows many searches. `PUPPETMASTER_WEB_SEARCH_URL` is its address, with `{query}` for the words, and it gets each search at once. A SearXNG server: `http://127.0.0.1:8888/search?format=json&q={query}`. A service with a key also needs `PUPPETMASTER_WEB_SEARCH_AUTH_TOKEN`, a header line. Brave Search: `https://api.search.brave.com/res/v1/web/search?q={query}` with `X-Subscription-Token: <key>`.
* `web_fetch(url)` gives the readable text of a page, at most 16,000 characters. For a longer text, `start` names the character to read on from (v1.61.0+). It connects only to public addresses. A private, loopback, link-local or cloud metadata address is refused, also when a name or a redirect leads there. It also reads PDF files (`pypdf` comes with the package since v1.61.0).

**Different starting places (v1.61.0+).** When two or more read-only workers of a job have `allow_web`, each one starts at another kind of place: a general search, papers, independent sites, forums, another field or language, code, old archives, or the reference list of a survey. With more than eight workers the places repeat. The task of the worker comes first, and it can leave its place when that has nothing. A worker with dependencies, an editor and a browser worker get no place by themselves. To set the place of a worker yourself, use `payload.web_start`: the name of a place (`general`, `papers`, `independent`, `forum`, `other-fields`, `code`, `archive`, `references`), a place in your own words, or `false`. This works with each adapter that has a web.

**`allow_web` with the other adapters (v1.59.0+).** Send `payload.allow_web=true`, and `payload.read_only=true` for research. The working folder can be an empty folder with no git repository.

| Adapter | What the worker gets |
| --- | --- |
| `agentic` | `web_search` and `web_fetch`, as above |
| `claude-code` | a permission rule for `WebSearch` and `WebFetch`, added to `payload.allowed_tools` |
| `codex` | the live web search of Codex (`-c web_search="live"`) |
| `hermes` | the `web` toolset, added to `payload.toolsets` |
| `shell` | no change: a shell task is your own program |
| each other adapter | the job is refused before a worker starts, because the model would answer from memory. Auto-routing skips these adapters. |

**Many workers on one key (v1.59.0+).** A provider that has no room answers 429. The worker then waits for `Retry-After`, or for a random time that grows, and tries again for up to 900 s for each call. A 429 does not open the circuit breaker, and it does not use the retries for real faults. `payload.rate_limit_wait_seconds` or `PUPPETMASTER_RATE_LIMIT_WAIT_SECONDS` changes the 900 s. A spent quota is still a failure at once, and a task with `failover_models` goes to the next model instead of a wait.

**Browser-capable (v1.22.6+).** When a spec sets `payload.allow_browser` or lists `browser` in `payload.toolsets`, the agentic loop exposes the stdlib CDP toolset (`browser_navigate` / `snapshot` / `click` / `type` / `scroll` / `back` / `get_text` / `network` / `screenshot`) from `puppetmaster/browser_cdp.py`. That is the keys/OpenRouter path for `puppetmaster browser --adapter agentic`. Same swarm guardrails as Hermes: native value setter + `input`/`change` for React-controlled fields, real MouseEvents, `browser_network` for request/response truth, and the strong-model floor. Chrome/Chromium must be installed (or set `PM_BROWSER_CHROME`); navigation to internal URLs is refused unless `PM_BROWSER_ALLOW_LOCAL=1`.

**Worker-grade guardrails (lifted from the Hermes agent core).** Because a headless worker has no human to confirm, the loop bounds itself and defends the tree: a budget governor caps turns (analyze 14 / implement 50 by default), wall time (300s / 900s), and an optional cumulative `payload.token_budget`; filesystem tools are `cwd`-confined with symlink-escape and binary-read/write protection; and `run_terminal` refuses an unambiguously destructive command (e.g. `rm -rf /`, fork bombs, `mkfs`, `dd of=/dev/…`, `git push --force`, pipe-to-shell) via a conservative denylist. This is the provider-native worker that can power a standalone harness ("providers, not platforms"), not a keys-only toy — but it is still newer than the mature vendor CLIs, so prefer those when you want their full tool surface, and reach for `agentic` for keys-only portability or a host with no external CLI installed.

Per-task budget/behavior knobs: `max_turns`, `timeout_seconds`, `token_budget`, `allow_terminal`, `allow_web`, `provider_max_retries`, `rate_limit_wait_seconds`, `analyze_retry` (default on), `noop_nudge` (default on).

Requirements:

- At least one provider API key visible to the process (see above). `puppetmaster doctor` reports credential visibility without printing values.
- For implement mode: a git work tree (or `payload.allow_non_worktree=true`).

Setting keys (`puppetmaster keys`):

When you drive agentic through the Cursor MCP client, the "process" that resolves the key is the MCP server Cursor launches — so a key only reaches the worker if it lives in the `env` block of the `puppetmaster` entry in a Cursor `mcp.json`. The `keys` command walks you through that instead of hand-editing JSON:

```bash
python -m puppetmaster keys                 # interactive wizard over the known providers
python -m puppetmaster keys status          # show which keys are visible/stored (values hidden)
python -m puppetmaster keys set openai       # set one provider (hidden prompt, or --stdin)
```

Keys are written to `~/.cursor/mcp.json` by default (`--workspace` targets `<cwd>/.cursor/mcp.json`, `--target PATH` overrides). Values are registered as secrets and never echoed, and the config file is tightened to `0600` because it now holds a credential. Restart the Cursor MCP server (or reload the window) so new keys reach workers, then `puppetmaster models discover --source agentic --write` to seed models. Existing `env` entries and neighbouring MCP servers are preserved.

CLI and MCP:

```bash
python -m puppetmaster agentic "Audit the auth module" --mode analyze --provider anthropic --model claude-sonnet-4-5
python -m puppetmaster agentic "Fix the typo in README" --mode implement --provider openai --model gpt-5.4-mini
```

MCP verbs: `puppetmaster_agentic` (sync) and `puppetmaster_start_agentic` (async).

```json
{
  "role": "agentic-analyze",
  "instruction": "Map risks in the payments module.",
  "adapter": "agentic",
  "payload": {
    "prompt": "Inspect payments/ and emit structured findings.",
    "mode": "analyze",
    "provider": "anthropic",
    "model": "claude-sonnet-4-5",
    "cwd": ".",
    "timeout_seconds": 300
  }
}
```

When an agentic implement worker edits tracked files, Puppetmaster records a `patch` artifact alongside the verification artifact.

## Universal runtime contracts

These apply to every registered adapter (`local`, `shell`, `openai`, `agentic`,
`cursor`, `claude-code`, `codex`, `hermes`, `antigravity` / `agy`):

- Optional terminal `VERDICT: PASS|FAIL|PARTIAL - reason` lines and structured
  `worker_verdict` objects. Missing or conflicting verdicts stay absent.
- File-claim admission around write-capable runs.
- `payload.failure_policy` / spec `on_fail`: `abort`, `continue` (`SKIPPED`),
  or `retry(n)` with `n<=10`.
- `puppetmaster steer <job> "<msg>"` / `broadcast` queue follow-ups. Mid-turn
  delivery is used when the adapter has a live channel; otherwise the next
  boundary or a successor task consumes the command.
- Opt-in `payload.review_loop` and `payload.cleanup`.

## Adding A Provider

1. Implement a class with `run(task, goal, worker_id) -> list[Artifact]`.
2. Register it in `ADAPTERS` in `puppetmaster/adapters.py`.
3. Add `AdapterInfo` so `puppetmaster adapters` and `puppetmaster doctor` can surface setup requirements.
4. Add tests that prove provider failures become artifacts.

Provider adapters should avoid raw transcript dumps. Return claims, decisions, patches, risks, or verification results with evidence.
