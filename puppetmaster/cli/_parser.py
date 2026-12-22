from __future__ import annotations

import argparse
import dataclasses
import json
import subprocess
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional, TextIO

from puppetmaster.budget import BUDGET_FIELDS
from puppetmaster.codegraph_repair import repair_codegraph_sqlite
from puppetmaster.config import load_config
from puppetmaster.diagnostics import adapter_status, run_doctor, starter_config
from puppetmaster import platform_lock as _platform_lock

_PLATFORM_ADAPTER_HELP = ", ".join(_platform_lock.KNOWN_ADAPTERS)
from puppetmaster.installers import (
    CLAUDE_NEXT_STEPS_GUIDANCE,
    CODEX_SANDBOX_GUIDANCE,
    CURSOR_NEXT_STEPS_GUIDANCE,
    HERMES_NEXT_STEPS_GUIDANCE,
    InstallResult,
    UninstallResult,
    ensure_cursor_sdk,
    install_claude_mcp,
    install_codex_mcp,
    install_cursor_mcp,
    install_hermes_mcp,
    install_hermes_plugin,
    install_hermes_skill,
    list_skill_candidates,
    promote_skill_candidate,
    resolve_claude_command,
    set_hermes_mcp_env,
    uninstall_claude_mcp,
    uninstall_codex_mcp,
    uninstall_cursor_mcp,
    uninstall_hermes_mcp,
)
from puppetmaster.rules import (
    VALID_TARGETS,
    RulesInstallResult,
    install_rules,
    uninstall_rules,
)
from puppetmaster.hook_installers import (
    VALID_HOOK_TARGETS,
    install_hermes_hooks,
    install_hooks,
    uninstall_hermes_hooks,
    uninstall_hooks,
)
from puppetmaster.mcp_registry import (
    kill_stale as registry_kill_stale,
    list_entries as registry_list_entries,
    prune_dead as registry_prune_dead,
    summarize as registry_summarize,
)
from puppetmaster.redaction import redact_secrets
from puppetmaster.orchestrator import Orchestrator
from puppetmaster.state import (
    find_state_dir_for_job,
    list_project_state_dirs,
    resolve_state_dir,
)
from puppetmaster.store_factory import create_store
from puppetmaster.stitcher import Stitcher
from puppetmaster.worker_runtime import WorkerDaemon
from puppetmaster.workers import WorkerSpec


def _positive_seconds(value: str) -> int:
    """argparse type for a timeout: a positive whole number of seconds.

    Worker payload timeouts are handed straight to ``subprocess.wait(timeout=)``
    by the adapters, so ``--timeout-seconds 0`` or a negative kills every worker
    the instant it starts. Fail at parse time with a readable message instead of
    stamping the value onto every role. Mirrors ``_positive_int_arg`` on the MCP
    side.
    """
    import argparse as _argparse

    try:
        seconds = int(value)
    except (TypeError, ValueError):
        raise _argparse.ArgumentTypeError(f"expected a whole number of seconds, got {value!r}")
    if seconds <= 0:
        raise _argparse.ArgumentTypeError(
            f"must be a positive number of seconds, got {seconds}"
        )
    return seconds


def _positive_int(value: str) -> int:
    import argparse as _argparse

    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise _argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    if parsed <= 0:
        raise _argparse.ArgumentTypeError(f"must be positive, got {parsed}")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="puppetmaster",
        description="Run independent agent workers that write structured artifacts.",
    )
    parser.add_argument("--store-incarnation", help=argparse.SUPPRESS)
    parser.add_argument("--job-ref", help="Versioned JobRef JSON; validates and pins the store incarnation.")
    parser.add_argument(
        "--state-dir",
        help=(
            "Directory for jobs, streams, artifacts, locks, and promoted memory. "
            "Defaults to per-workspace app state outside the repository."
        ),
    )
    parser.add_argument(
        "--backend",
        choices=["file", "sqlite"],
        default="sqlite",
        help="Coordination backend.",
    )
    parser.add_argument(
        "--emit-job-id-early",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--launch-key",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--max-output-bytes",
        type=_positive_int,
        help=(
            "Hard limit, in bytes, for the whole worker CLI output stream "
            "(stdout+stderr), where the adapter streams. The count includes "
            "JSON events, tool calls, and tool output, not only the answer. "
            "Small caps stop most coding workers early."
        ),
    )

    for name in ("origin", "project_id", "session_id"):
        parser.add_argument("--" + name.replace("_", "-"), help="Explicit job scope metadata.")

    subcommands = parser.add_subparsers(dest="command", required=True)

    def _add_routing_flags(adapter_parser: argparse.ArgumentParser) -> None:
        """Expose the model router on a direct adapter subcommand.

        Without these, a direct ``cursor``/``claude``/``codex``/``openai`` run
        bypassed routing entirely — no auto_route, no ROUTING artifact, no cost
        stamp — so "why this model / what did it cost" was unanswerable for
        anything but a swarm. ``--auto-route`` opts the single worker into the
        same router the swarms use, which stamps a ROUTING artifact.
        """
        group = adapter_parser.add_argument_group("routing")
        group.add_argument(
            "--auto-route",
            action="store_true",
            help="Let the router pick the model (emits a ROUTING artifact + cost stamp).",
        )
        group.add_argument(
            "--routing-policy",
            choices=[
                "balanced",
                "cheap",
                "absolute-cheapest",
                "quality",
                "escalating",
            ],
            help=(
                "Routing policy when --auto-route is set: cheap selects the "
                "cheapest sufficient model; absolute-cheapest explicitly "
                "allows an insufficient lowest-cost model. Default: balanced."
            ),
        )
        group.add_argument(
            "--max-cost-usd",
            type=float,
            help="Hard cap on the routed model's estimated USD/call.",
        )
        group.add_argument(
            "--min-capability",
            type=int,
            help="Force the routing capability floor (0..100).",
        )
        group.add_argument(
            "--allowed-models",
            dest="allowed_models",
            action="append",
            default=[],
            help=(
                "Restrict auto-routing to these model identities (registry id "
                "or adapter name, e.g. grok-4.5). Repeatable."
            ),
        )

    def _add_quality_flags(adapter_parser: argparse.ArgumentParser) -> None:
        group = adapter_parser.add_argument_group("quality")
        group.add_argument(
            "--review-loop",
            action="store_true",
            help="Re-run the same adapter/model on a dirty tree when review rejects (bounded).",
        )
        group.add_argument(
            "--review-loop-limit",
            type=int,
            default=None,
            help="Max same-adapter review repairs (default 3, cap 10).",
        )
        group.add_argument(
            "--cleanup",
            action="store_true",
            help="Best-effort lint --fix on edited paths after the worker returns.",
        )
        group.add_argument(
            "--cleanup-max-usd",
            type=float,
            default=None,
            help="Optional USD cap for a cheap-model cleanup pass.",
        )

    def _add_budget_arguments(job_parser: argparse.ArgumentParser) -> None:
        for field, kind in BUDGET_FIELDS.items():
            job_parser.add_argument(
                "--budget-" + field.replace("_", "-"), type=kind, default=None,
                help="Positive cumulative job-total limit; separate from --max-cost-usd.",
            )

    def _add_label_argument(job_parser: argparse.ArgumentParser) -> None:
        _add_budget_arguments(job_parser)
        job_parser.add_argument(
            "--label",
            default=None,
            help="Optional human-readable job label for the dashboard.",
        )

    def _add_playbook_argument(
        job_parser: argparse.ArgumentParser, *, extras: bool = False
    ) -> None:
        from puppetmaster.playbooks import PLAYBOOK_IDS

        job_parser.add_argument(
            "--playbook",
            choices=list(PLAYBOOK_IDS),
            default=None,
            help=(
                "Optional universal recipe: investigation, bug-fix, feature, "
                "interrogate, hillclimb. Adapter-agnostic; not a Cursor plugin."
            ),
        )
        if extras:
            job_parser.add_argument(
                "--ratchet-command",
                dest="ratchet_command",
                default=None,
                help="Hillclimb: command that prints the metric (requires --metric).",
            )
            job_parser.add_argument(
                "--metric",
                default=None,
                help="Hillclimb: metric name to ratchet (requires --ratchet-command).",
            )

    subcommands.add_parser("init", help="Create the local Puppetmaster state store.")
    subcommands.add_parser("state", help="Print the resolved Puppetmaster state directory.")
    doctor_parser = subcommands.add_parser("doctor", help="Check local runtime dependencies.")
    doctor_parser.add_argument("--json", action="store_true", help="Emit structured JSON.")
    self_update_parser = subcommands.add_parser(
        "self-update",
        help="Upgrade puppetmaster-ai with pip (requires an MCP server restart afterward).",
    )
    self_update_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the pip command that would run without executing it.",
    )
    subcommands.add_parser("adapters", help="List available worker adapters.")

    install_codex = subcommands.add_parser(
        "install-codex-mcp",
        help="Register Puppetmaster as an MCP server in the OpenAI Codex CLI.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  puppetmaster install-codex-mcp --inherit-env OPENAI_API_KEY,CODEX_HOME\n"
            "  puppetmaster install-codex-mcp --map-env CODEX_HOME=MY_CODEX_API_HOME\n"
            "  puppetmaster install-codex-mcp --env-file ~/.config/puppetmaster/env.zsh\n"
            "\n"
            "Recommended: keep secrets in a private env file (`chmod 600`) rather "
            "than inline MCP JSON/TOML. Use --map-env when your local variable "
            "name differs from the provider's canonical variable."
        ),
    )
    install_codex.add_argument(
        "--force",
        action="store_true",
        help="Replace any existing puppetmaster MCP entry even if it already matches.",
    )
    install_codex.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be registered without modifying any config.",
    )
    install_codex.add_argument(
        "--skip-handshake",
        action="store_true",
        help="Do not spawn the MCP server to verify it responds before registering.",
    )
    install_codex.add_argument(
        "--codex",
        default=None,
        help="Override the `codex` CLI path (defaults to the first `codex` on PATH).",
    )
    install_codex.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help=(
            "Set a selected MCP-server environment variable. Intended for "
            "non-secret values; repeat for multiple keys."
        ),
    )
    install_codex.add_argument(
        "--inherit-env",
        action="append",
        default=[],
        metavar="KEY[,KEY...]",
        help=(
            "Copy only these environment variables from the installer process "
            "into the MCP server environment."
        ),
    )
    install_codex.add_argument(
        "--env-file",
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "Read selected MCP-server env from a shell-style env file, for "
            "example ~/.config/puppetmaster/env.zsh. File contents are never printed."
        ),
    )
    install_codex.add_argument(
        "--map-env",
        action="append",
        default=[],
        metavar="TARGET=SOURCE",
        help=(
            "Map a canonical MCP-server env key from a local installer env key, "
            "for example CODEX_HOME=MY_CODEX_API_HOME."
        ),
    )
    install_codex.add_argument(
        "--force-env",
        action="store_true",
        help="Allow requested env values to override existing puppetmaster MCP env keys.",
    )

    install_claude = subcommands.add_parser(
        "install-claude-mcp",
        help="Register Puppetmaster as a user-scope MCP server in Claude Code.",
    )
    install_claude.add_argument(
        "--force",
        action="store_true",
        help="Replace any existing puppetmaster MCP entry even if it already matches.",
    )
    install_claude.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be registered without modifying any config.",
    )
    install_claude.add_argument(
        "--skip-handshake",
        action="store_true",
        help="Do not spawn the MCP server to verify it responds before registering.",
    )
    install_claude.add_argument(
        "--claude",
        default=None,
        help=(
            "Override the Claude Code CLI command (defaults to `claude` on PATH, "
            "then CLAUDE_CODE_COMMAND; may be multi-word)."
        ),
    )

    install_pi = subcommands.add_parser(
        "install-pi-mcp",
        help="Register Puppetmaster as a Pi TUI/pilot package (stdio MCP + pi-package). Not a worker adapter.",
    )
    install_pi.add_argument("--force", action="store_true", help="Rewrite even if the entry already matches.")
    install_pi.add_argument("--dry-run", action="store_true", help="Print what would be written without modifying files.")
    install_pi.add_argument("--skip-handshake", action="store_true", help="Do not spawn the MCP server to verify it responds.")
    install_pi.add_argument("--path", default=None, help="Explicit Pi agent dir (defaults to $PI_CODING_AGENT_DIR or ~/.pi/agent).")

    install_omp = subcommands.add_parser(
        "install-omp-mcp",
        help="Register Puppetmaster as an OMP/oh-my-pi TUI MCP server (~/.omp/agent/mcp.json). Not a worker adapter.",
    )
    install_omp.add_argument("--force", action="store_true", help="Rewrite even if the entry already matches.")
    install_omp.add_argument("--dry-run", action="store_true", help="Print what would be written without modifying files.")
    install_omp.add_argument("--skip-handshake", action="store_true", help="Do not spawn the MCP server to verify it responds.")
    install_omp.add_argument("--path", default=None, help="Explicit OMP agent dir (defaults to $OMP_AGENT_DIR, profile, or ~/.omp/agent).")

    install_hermes = subcommands.add_parser(
        "install-hermes-mcp",
        help="Register Puppetmaster as an MCP server in Hermes' config.yaml.",
    )
    install_hermes.add_argument(
        "--force",
        action="store_true",
        help="Replace any existing puppetmaster MCP entry even if it already matches.",
    )
    install_hermes.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be registered without modifying any config.",
    )
    install_hermes.add_argument(
        "--skip-handshake",
        action="store_true",
        help="Do not spawn the MCP server to verify it responds before registering.",
    )
    install_hermes.add_argument(
        "--path",
        default=None,
        help="Explicit path to Hermes' config.yaml (defaults to $HERMES_HOME or ~/.hermes/config.yaml).",
    )

    install_cursor = subcommands.add_parser(
        "install-cursor-mcp",
        help="Register Puppetmaster as an MCP server in a Cursor mcp.json file.",
    )
    scope_group = install_cursor.add_mutually_exclusive_group()
    scope_group.add_argument(
        "--global",
        dest="install_global",
        action="store_true",
        help="Install into ~/.cursor/mcp.json (visible in every workspace).",
    )
    scope_group.add_argument(
        "--workspace",
        dest="install_workspace",
        action="store_true",
        help="Install into <cwd>/.cursor/mcp.json (workspace-local). Default.",
    )
    install_cursor.add_argument(
        "--path",
        default=None,
        help="Explicit path to the Cursor mcp.json (overrides --global/--workspace).",
    )
    install_cursor.add_argument(
        "--force",
        action="store_true",
        help="Rewrite the puppetmaster entry even if it already matches.",
    )
    install_cursor.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be written without modifying any file.",
    )
    install_cursor.add_argument(
        "--skip-handshake",
        action="store_true",
        help="Do not spawn the MCP server to verify it responds before registering.",
    )

    install_rules_parser = subcommands.add_parser(
        "install-rules",
        help="Write agent rule files (Cursor / AGENTS.md / Codex / Claude / Hermes) that nudge hosts to reach for Puppetmaster on the right tasks.",
    )
    install_rules_parser.add_argument(
        "--target",
        default=None,
        help=(
            "Comma-separated subset of targets to install. "
            f"Valid: {', '.join(sorted(VALID_TARGETS))}. "
            "Default: auto-detect from cwd + tools on PATH."
        ),
    )
    install_rules_parser.add_argument(
        "--global",
        dest="rules_global",
        action="store_true",
        help="Also write user-level rules ($CODEX_HOME/AGENTS.md, ~/.claude/CLAUDE.md, ~/.hermes/SOUL.md) when those tools are detected.",
    )
    install_rules_parser.add_argument(
        "--force",
        action="store_true",
        help="Re-write rule blocks even when they already match the current version.",
    )
    install_rules_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be written without modifying any file.",
    )

    setup_parser = subcommands.add_parser(
        "setup",
        help="One-shot first-run: doctor + models init + install-cursor-mcp + install-codex-mcp + install-claude-mcp + install-hermes-mcp (+ Hermes hooks) + install-pi-mcp when --platforms includes pi + install-omp-mcp when --platforms includes omp/ohmypi + install-rules + install-hooks. Skips steps where the tool isn't present.",
    )
    setup_parser.add_argument(
        "--verify-first-run", metavar="codex/<model>",
        help="Only verify one live first run on this exact Codex model; do not install anything.",
    )
    setup_parser.add_argument(
        "--skip-doctor",
        action="store_true",
        help="Skip the opening doctor pass.",
    )
    setup_parser.add_argument(
        "--skip-models",
        action="store_true",
        help="Skip `models init` (useful if you've already customized your registry).",
    )
    setup_parser.add_argument(
        "--skip-rules",
        action="store_true",
        help="Skip writing agent rule files.",
    )
    setup_parser.add_argument(
        "--skip-hooks",
        action="store_true",
        help="Skip installing deterministic auto-invocation hooks (.cursor/hooks.json, .claude/settings.json).",
    )
    setup_parser.add_argument(
        "--global-rules",
        action="store_true",
        help="Pass --global to install-rules.",
    )
    setup_parser.add_argument(
        "--global-hooks",
        action="store_true",
        help=(
            "Install user-level auto-invocation hooks (~/.cursor/hooks.json, "
            "~/.claude/settings.json) that cover every repo, instead of just this "
            "workspace."
        ),
    )
    setup_parser.add_argument(
        "--force",
        action="store_true",
        help="Pass --force through to MCP installers and rule installer.",
    )
    setup_parser.add_argument(
        "--platforms",
        default=None,
        help=(
            "Comma-separated platforms to enable out of the gate "
            "(e.g. 'cursor' or 'cursor,claude-code'); every other platform is "
            "disabled. Non-interactive — skips the platform prompt."
        ),
    )
    setup_parser.add_argument(
        "--skip-platforms",
        action="store_true",
        help="Skip the platform-lock selection step (leave the lock unchanged).",
    )
    setup_parser.add_argument(
        "--skip-hermes-advanced",
        action="store_true",
        help=(
            "Skip the optional in-depth Hermes setup branch (learn flywheel, skill "
            "injection env knobs) during `setup` step 7."
        ),
    )

    uninstall_parser = subcommands.add_parser(
        "uninstall",
        help=(
            "Remove Puppetmaster host integrations (MCP registrations, hooks, rules) "
            "before `pip uninstall puppetmaster-ai`. Idempotent."
        ),
    )
    uninstall_parser.add_argument(
        "--cwd",
        default=".",
        help="Workspace root for project-scoped artifacts. Default: current dir.",
    )
    uninstall_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print every action without writing or deleting anything.",
    )
    uninstall_parser.add_argument(
        "--purge-state",
        action="store_true",
        help=(
            "Also remove ~/.puppetmaster/, <cwd>/.puppetmaster/, and <cwd>/.codegraph/. "
            "Left intact by default."
        ),
    )
    uninstall_parser.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt.",
    )

    init_config = subcommands.add_parser("init-config", help="Write a starter workflow config.")
    init_config.add_argument(
        "--path",
        default="puppetmaster.json",
        help="Destination path for the generated config.",
    )
    init_config.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing config file.",
    )

    run = subcommands.add_parser("run", help="Run a local swarm against a goal.")
    for name in ("origin", "project_id", "session_id"):
        run.add_argument("--" + name.replace("_", "-"), default=argparse.SUPPRESS,
                         help="Explicit job scope metadata.")
    run.add_argument("goal", nargs="?", help="The swarm goal (interactive compatibility form).")
    run.add_argument(
        "--goal-file",
        help="Internal launch transport for large goals; mutually exclusive with the positional form.",
    )
    run.add_argument(
        "--launch-key",
        default=argparse.SUPPRESS,
        help="Optional caller-generated idempotency key for this asynchronous launch.",
    )
    run.add_argument(
        "--effort",
        help="Tag this job with an effort id so it can be rolled up across "
        "worktrees later (sets PUPPETMASTER_EFFORT_ID for this run).",
    )
    run.add_argument(
        "--workers",
        nargs="+",
        help="Worker roles to run. Defaults to explore architect implement redteam test.",
    )
    run.add_argument("--config", help="Path to a Puppetmaster JSON workflow config.")
    run.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="subprocess",
        help="Use subprocess workers, inline workers, or wait for warm daemon workers.",
    )
    run.add_argument(
        "--timeout-seconds",
        type=_positive_seconds,
        default=None,
        help=(
            "Base per-worker timeout, stamped onto every role's payload. A "
            "worker still alive past this point is extended rather than killed, "
            "so the actual kill deadline is --max-timeout-seconds (default 3x "
            "the base, where base = this value + 30s grace). Without this flag "
            "the orchestrator falls back to a 90s base / 270s ceiling, far "
            "shorter than a real agent turn."
        ),
    )
    run.add_argument(
        "--max-timeout-seconds",
        type=_positive_seconds,
        default=None,
        help=(
            "Absolute ceiling a worker may reach while still showing progress. "
            "Used as given (floored at the base timeout). Defaults to 3x the "
            "base timeout, which is --timeout-seconds plus a 30s grace."
        ),
    )
    run.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection on all workers (fresh swarm perspective).",
    )
    run.add_argument(
        "--enable-memory",
        action="store_true",
        help="Force promoted shared-memory injection on all workers.",
    )
    _add_label_argument(run)

    for command in ('job-summaries', 'job-summary-changes', 'selected-economics'):
        bounded = subcommands.add_parser(command, help='Read one bounded metadata result without source hydration.')
        bounded.add_argument('--json', action='store_true')
        if command == 'selected-economics':
            bounded.add_argument('--expected-summary-revision', type=int)
        else:
            bounded.add_argument('--cursor')
            bounded.add_argument('--limit', type=int, default=100)
            bounded.add_argument('--max-scan', type=int, default=1000)
            bounded.add_argument('--max-bytes', type=int, default=262144)
            for name in ('status', 'origin', 'project-id', 'session-id'):
                bounded.add_argument('--' + name)
            if command == 'job-summary-changes':
                bounded.add_argument('--after-revision', type=int, default=0)

    jobs_parser = subcommands.add_parser("jobs", help="List known jobs.")
    jobs_parser.add_argument(
        "--all-projects",
        action="store_true",
        help=(
            "List jobs across every Puppetmaster project state dir on this "
            "machine instead of just the workspace's. Useful when you ran a "
            "swarm in one repo and want to find the job from another shell."
        ),
    )
    last = subcommands.add_parser("last", help="Print the most recent job id in this state_dir.")
    last.add_argument(
        "--json",
        action="store_true",
        help=(
            "Print a bind object (job_id, status, state_dir, goal_preview, "
            "role_count, finding_count). Default stays id-only."
        ),
    )
    subcommands.add_parser(
        "projects",
        help=(
            "List every Puppetmaster project state dir on this machine with "
            "job counts and last activity. Helps you find which workspace "
            "owns a job without exporting PUPPETMASTER_STATE_DIR."
        ),
    )

    status = subcommands.add_parser("status", help="Show task, artifact, and stale lease state.")
    status.add_argument("job_id")
    status.add_argument(
        "--compact",
        action="store_true",
        help=(
            "Omit high-churn prompt bodies from JSON output and replace them "
            "with deterministic char-count/SHA-256 refs."
        ),
    )

    watch = subcommands.add_parser("watch", help="Poll status for a job.")
    watch.add_argument("job_id")
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--ticks", type=int, default=5)

    recover = subcommands.add_parser("recover", help="Requeue stale leased tasks for a job.")
    recover.add_argument("job_id")

    events = subcommands.add_parser("events", help="Print the event stream for a job as JSON.")
    events.add_argument("job_id")

    logs = subcommands.add_parser("logs", help="Print event logs for a job, defaulting to the latest.")
    logs.add_argument("job_id", nargs="?")
    logs.add_argument(
        "-a",
        "--all",
        action="store_true",
        help="Include high-frequency heartbeat events (lease_renewed/run.heartbeat/"
        "task.saved). They are collapsed to a one-line summary by default.",
    )
    logs.add_argument(
        "--event-type",
        action="append",
        metavar="EVENT",
        help="Only show events whose name contains this substring. Repeatable; "
        "implies --all so a heartbeat type can be matched.",
    )

    feed = subcommands.add_parser("feed", help="Print live artifact feed for a job, defaulting to latest.")
    feed.add_argument("job_id", nargs="?")
    feed.add_argument("--limit", type=int, help="Limit feed to the most recent N artifacts.")
    feed.add_argument("--json", action="store_true", help="Print feed as JSON.")
    feed.add_argument(
        "--follow",
        action="store_true",
        help="Long-poll for new artifacts and stream them as they arrive.",
    )
    feed.add_argument(
        "--since",
        type=int,
        default=0,
        help="Resume the follow stream from this event cursor (defaults to 0).",
    )
    feed.add_argument(
        "--follow-timeout-seconds",
        type=float,
        default=0.0,
        help="Stop following after this many seconds of inactivity (0 = run until interrupted).",
    )
    feed.add_argument(
        "--follow-poll-seconds",
        type=float,
        default=0.1,
        help="Polling interval between cursor checks while following.",
    )

    deltas = subcommands.add_parser(
        "deltas",
        help="Stream an agentic job's live token deltas (subprocess/CLI streaming).",
    )
    deltas.add_argument("job_id", nargs="?")
    deltas.add_argument("--task-id", help="Only stream deltas for this task id.")
    deltas.add_argument("--json", action="store_true", help="Print each delta record as JSON.")
    deltas.add_argument(
        "--follow",
        action="store_true",
        help="Tail the delta files for new tokens as they arrive.",
    )
    deltas.add_argument(
        "--follow-timeout-seconds",
        type=float,
        default=0.0,
        help="Stop following after this many seconds of inactivity (0 = until interrupted).",
    )
    deltas.add_argument(
        "--follow-poll-seconds",
        type=float,
        default=0.1,
        help="Polling interval between delta-file checks while following.",
    )

    eval_cmd = subcommands.add_parser(
        "eval",
        help="Run the seeded-bug eval harness against an implement adapter (pass-rate + diff quality).",
    )
    _add_budget_arguments(eval_cmd)
    eval_cmd.add_argument(
        "--adapter", default="agentic",
        help="Adapter to evaluate (default: agentic). Also accepts cursor / claude-code.",
    )
    eval_cmd.add_argument("--model", help="Model to route the adapter to (default: adapter default).")
    eval_cmd.add_argument("--provider", help="Provider override for the model (e.g. gemini, openai).")
    eval_cmd.add_argument(
        "--cases",
        help="Comma-separated case names to run (default: all built-in cases).",
    )
    eval_cmd.add_argument(
        "--no-verify-loop",
        action="store_true",
        help="Do not hand the case's verify command to the agentic verify-before-submit loop.",
    )
    eval_cmd.add_argument("--json", action="store_true", help="Print the report as JSON.")

    open_cmd = subcommands.add_parser("open", help="Open or print a local job artifact path.")
    open_cmd.add_argument("job_id", nargs="?")
    open_cmd.add_argument(
        "--kind",
        choices=["summary", "state"],
        default="summary",
        help="Which path to open.",
    )

    show = subcommands.add_parser("show", help="Show the stitched or live summary for a job.")
    show.add_argument("job_id")
    show.add_argument(
        "--partial",
        action="store_true",
        help="Render a live summary from current artifacts without waiting for final stitching.",
    )

    receipt = subcommands.add_parser(
        "receipt",
        help="Show objective run-efficiency metrics for a job.",
    )
    receipt.add_argument("job_id")
    receipt.add_argument("--json", action="store_true", help="Emit JSON.")

    observe_scm = subcommands.add_parser(
        "observe-scm",
        help=(
            "One-shot host SCM observe: record CI/review/conflict facts for a "
            "job and enqueue same-job follow-ups. Not a live TUI paste."
        ),
    )
    observe_scm.add_argument("job_id")
    observe_scm.add_argument(
        "--cwd",
        default=str(Path.cwd()),
        help="Repo whose current-branch PR to inspect via gh.",
    )
    observe_scm.add_argument("--json", action="store_true", help="Emit JSON.")
    observe_scm.add_argument(
        "--no-enqueue",
        action="store_true",
        help="Record observations only; do not enqueue follow-up tasks.",
    )

    finalize = subcommands.add_parser(
        "finalize",
        help=(
            "Force-stitch a job's artifacts into its summary and mark it "
            "complete. Use to recover a job whose orchestrator died before it "
            "could finalize (e.g. a wedged/stalled run)."
        ),
    )
    finalize.add_argument("job_id")

    reap = subcommands.add_parser(
        "reap",
        help=(
            "Scan running jobs and transition any whose orchestrator is dead "
            "(or wedged with no live lease) to 'stalled', requeuing their "
            "lease-expired tasks. Don't represent a dead job as running."
        ),
    )
    reap.add_argument(
        "--stall-after-seconds",
        type=int,
        default=None,
        help="No-progress window before a leaseless job is called stalled.",
    )
    reap.add_argument("--json", action="store_true", help="Emit JSON.")

    wait = subcommands.add_parser(
        "wait",
        help=(
            "Block until a job reaches a terminal state (complete/failed/"
            "stalled), then exit. Exit code is non-zero when the job did not "
            "complete cleanly. Runs the stalled-job reaper while waiting."
        ),
    )
    wait.add_argument("job_id")
    wait.add_argument(
        "--timeout",
        dest="timeout_seconds",
        type=float,
        default=0.0,
        help="Give up after N seconds (0 = block until terminal). Default: 0.",
    )
    wait.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=0.5,
        help="How often to re-check job state / run the reaper. Default: 0.5.",
    )
    wait.add_argument(
        "--stall-after-seconds",
        type=int,
        default=None,
        help="No-progress window before a leaseless job is called stalled.",
    )

    gc = subcommands.add_parser(
        "gc",
        help=(
            "Reap durable state for old terminal jobs (complete/failed/stalled) "
            "so per-project state dirs stop piling up. Dry-run by default."
        ),
    )
    gc.add_argument(
        "--older-than-days",
        type=float,
        default=7.0,
        help="Only reap terminal jobs finished more than N days ago. Default: 7.",
    )
    gc.add_argument(
        "--all-projects",
        action="store_true",
        help="Sweep every Puppetmaster project state dir on this machine.",
    )
    gc.add_argument(
        "--force",
        action="store_true",
        help="Actually delete. Without this, gc only reports what it would reap.",
    )
    gc.add_argument("--json", action="store_true", help="Emit JSON.")

    affected = subcommands.add_parser(
        "affected",
        help=(
            "Resolve which spec/test paths a set of changed files affects, using "
            "your own changed-file->spec mapping (declarative rules or a command). "
            "Puppetmaster supplies the blast radius; you supply the layout."
        ),
    )
    affected.add_argument(
        "--config",
        help="Path to a JSON mapping with 'rules' and/or 'command'.",
    )
    affected.add_argument(
        "--changed",
        nargs="*",
        help="Changed file paths. If omitted, read newline-separated paths from stdin.",
    )
    affected.add_argument(
        "--git-range",
        help="Derive changed files from `git diff --name-only <range>` (e.g. HEAD~1..HEAD).",
    )
    affected.add_argument(
        "--rule",
        action="append",
        default=[],
        help="Inline rule shorthand 'match=>spec1,spec2' (repeatable; merged with --config).",
    )
    affected.add_argument("--cwd", default=".", help="Repo root for globbing/command/git.")
    affected.add_argument("--json", action="store_true", help="Emit JSON instead of newline-separated paths.")

    rollup = subcommands.add_parser(
        "rollup",
        help=(
            "Aggregate jobs/artifacts/cost/tokens across many worktree state "
            "dirs for one logical effort. Tag jobs via PUPPETMASTER_EFFORT_ID "
            "or `run --effort`, then roll them up here."
        ),
    )
    rollup.add_argument(
        "--effort",
        help="Only include jobs tagged with this effort id. Omit to include all.",
    )
    rollup.add_argument(
        "--all-projects",
        action="store_true",
        help="Aggregate across every project state dir (the usual case for an "
        "effort that spanned multiple worktrees).",
    )
    rollup.add_argument("--json", action="store_true", help="Emit JSON.")

    effort_index = subcommands.add_parser(
        "effort-index",
        help=(
            "Queryable effort-level artifact index: compact refs across jobs "
            "and worktrees. Omit --effort to use the most recently tagged "
            "effort. Never returns worker transcripts; omit --expand to keep "
            "payload bodies out."
        ),
    )
    effort_index.add_argument(
        "--effort",
        help="Effort id to index. Omit to use the most recently tagged effort.",
    )
    effort_index.add_argument(
        "--type",
        dest="artifact_type",
        help="Only include artifacts of this type (finding, decision, ...).",
    )
    effort_index.add_argument(
        "--query",
        help="Substring filter on claim, check, or decision (case-insensitive).",
    )
    effort_index.add_argument(
        "--expand",
        action="store_true",
        help="Include full payload bodies. Default is compact refs only.",
    )
    effort_index.add_argument(
        "--all-projects",
        action="store_true",
        help="Index every project state dir (usual for a multi-worktree effort).",
    )
    effort_index.add_argument("--json", action="store_true", help="Emit JSON.")

    gate = subcommands.add_parser(
        "gate",
        help=(
            "Replay the non-bypassable completion gates against a working tree, "
            "outside a worker run. Same engine the runtime enforces at task "
            "completion: require_diff / command oracle / monotonic ratchet / "
            "committed. Exits non-zero if any gate fails."
        ),
    )
    gate.add_argument(
        "--cwd",
        default=".",
        help="Working tree to evaluate gates against. Default: current dir.",
    )
    gate.add_argument(
        "--require-diff",
        action="store_true",
        help="Fail unless the tree has a non-empty diff (an edit happened).",
    )
    gate.add_argument(
        "--command",
        dest="gate_command",
        help="Oracle command; must exit 0 (e.g. the test/parity suite).",
    )
    gate.add_argument(
        "--ratchet-command",
        help="Command printing JSON metrics on stdout for the ratchet gate.",
    )
    gate.add_argument(
        "--metric",
        help="Metric key the ratchet enforces (monotonic; may only shrink).",
    )
    gate.add_argument(
        "--committed",
        action="store_true",
        help="Fail if the tree has uncommitted changes after the run.",
    )
    gate.add_argument(
        "--gates-json",
        help=(
            "Full gate spec as a JSON array of {kind,...} objects, for gates the "
            "convenience flags don't cover. Merged with any flags above."
        ),
    )
    gate.add_argument("--json", action="store_true", help="Emit JSON.")

    wait.add_argument("--json", action="store_true", help="Emit JSON.")
    wait.add_argument(
        "--summary",
        action="store_true",
        help="Also print the job summary when it finishes.",
    )

    dashboard_cmd = subcommands.add_parser(
        "dashboard",
        help=(
            "Serve a live, zero-dependency local web board for a job (or the "
            "job list) from durable state. No OTLP collector required."
        ),
    )
    dashboard_cmd.add_argument(
        "job_id",
        nargs="?",
        help="Job to open. Omit to land on the job list.",
    )
    dashboard_cmd.add_argument(
        "--port",
        type=int,
        default=None,
        help=(
            "Port. Default: auto-picks the next free port starting at 8787 "
            "(so a second project's dashboard never silently shadows the "
            "first). An explicit --port is strict: it fails if busy unless "
            "--port-search is also given."
        ),
    )
    dashboard_cmd.add_argument(
        "--port-search",
        action="store_true",
        help=(
            "With an explicit --port, search upward from it instead of "
            "failing when it is busy."
        ),
    )
    dashboard_cmd.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1).")
    dashboard_cmd.add_argument(
        "--no-open",
        action="store_true",
        help="Do not auto-open a browser tab.",
    )
    dashboard_cmd.add_argument(
        "--allow-external",
        action="store_true",
        help=(
            "Allow binding to a non-loopback host. The dashboard is "
            "unauthenticated, so this exposes job state to the network — only "
            "use on a trusted network."
        ),
    )
    dashboard_cmd.add_argument(
        "--all-projects",
        action="store_true",
        help="Show jobs from every Puppetmaster project state dir on this machine.",
    )
    dashboard_cmd.add_argument(
        "--mobile",
        action="store_true",
        help=(
            "Serve on a phone-reachable address: auto-detect a Tailscale IP "
            "(falls back to LAN IP), bind it (implies --allow-external), and "
            "print the URL. The board stays unauthenticated and read-only — only "
            "use over Tailscale or a trusted LAN."
        ),
    )
    dashboard_cmd.add_argument(
        "--qr",
        action="store_true",
        help=(
            "With --mobile, also print a scannable QR of the URL (needs the QR "
            "extra: pip install 'puppetmaster-ai[mobile]')."
        ),
    )
    dashboard_cmd.add_argument(
        "--background",
        "-b",
        action="store_true",
        help=(
            "Run the server detached (like a backend service) and return to the "
            "prompt instead of holding the terminal. Prints the URL (and QR with "
            "--qr), then keeps serving until `dashboard --stop`."
        ),
    )
    dashboard_cmd.add_argument(
        "--stop",
        action="store_true",
        help="Stop the detached background dashboard started with --background.",
    )
    dashboard_cmd.add_argument(
        "--status",
        action="store_true",
        help="Report whether a background dashboard is running for this state dir.",
    )
    dashboard_cmd.add_argument(
        "--write-runfile",
        action="store_true",
        help=argparse.SUPPRESS,  # internal contract: set by the --background
        # parent on the child it spawns, so the *serving* process is the one
        # that records its own (possibly bumped) port. Not for direct use.
    )

    from puppetmaster.cli.commands_flow import add_flow_parser

    add_flow_parser(subcommands)

    from puppetmaster import bakeoff

    bakeoff.add_parser(subcommands)

    from puppetmaster import collapse

    collapse.add_parser(subcommands)

    await_cmd = subcommands.add_parser(
        "await",
        help=(
            "Block until a job reaches a terminal state (complete/failed), then "
            "print a compact digest (or the full summary with --summary full). "
            "True blocking await for the CLI/SDK path."
        ),
    )
    await_cmd.add_argument("job_id")
    await_cmd.add_argument(
        "--timeout-seconds",
        type=float,
        default=0.0,
        help="Give up after N seconds (0 = block until the job finishes). Default: 0.",
    )
    await_cmd.add_argument(
        "--poll-interval-seconds",
        type=float,
        default=0.25,
        help="How often to re-check job state while blocked. Default: 0.25.",
    )
    await_cmd.add_argument(
        "--summary",
        choices=("compact", "full", "none"),
        default=None,
        help=(
            "compact (default): counts, exceptions, headlines and a pointer to the "
            "stitched summary; full: the whole stitched summary; none: state only. "
            "PUPPETMASTER_AWAIT_SUMMARY sets the default."
        ),
    )
    await_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    artifacts = subcommands.add_parser("artifacts", help="Print artifacts for a job as JSON.")
    artifacts.add_argument("job_id")
    artifacts.add_argument(
        "--refs",
        action="store_true",
        help=(
            "Emit compact artifact refs (id/type/task_id/sha256/confidence/"
            "created_at, concise claim/check/decision, evidence summary, "
            "validation metadata) instead of full payloads. Default remains "
            "full artifact JSON for backward compatibility."
        ),
    )

    graph = subcommands.add_parser(
        "graph",
        help="Print the read-only execution/provenance graph (nodes + edges) for a job as JSON.",
    )
    graph.add_argument("job_id")

    reset_subgraph = subcommands.add_parser(
        "reset-subgraph",
        help=(
            "Lease-safe selective rerun: reset selected tasks (and their consumer "
            "closure) to QUEUED/BLOCKED while retaining upstream work and all "
            "artifacts. Prior produced outputs are labeled superseded (not deleted)."
        ),
    )
    reset_subgraph.add_argument("job_id")
    reset_subgraph.add_argument(
        "--task",
        action="append",
        dest="task_ids",
        required=True,
        metavar="TASK_ID",
        help="Task id to reset (repeatable). Downstream consumers are included by default.",
    )
    reset_subgraph.add_argument(
        "--no-descendants",
        action="store_true",
        help="Reset only the named tasks; do not include the consumer closure.",
    )

    cut = subcommands.add_parser(
        "cut", help="Cooperatively cut one task generation and mark it SKIPPED."
    )
    cut.add_argument("job_id")
    cut.add_argument("--task", required=True, dest="task_id")
    cut.add_argument("--request-id")

    restore = subcommands.add_parser(
        "restore", help="Restore a cut task and its consumer closure."
    )
    restore.add_argument("job_id")
    restore.add_argument("--task", required=True, dest="task_id")

    steer = subcommands.add_parser(
        "steer", help="Queue a follow-up instruction for a running job or task."
    )
    steer.add_argument("job_id")
    steer.add_argument("message")
    steer.add_argument("--task", dest="task_id", help="Limit the steer to one task.")

    broadcast = subcommands.add_parser(
        "broadcast", help="Queue the same steer for every live task in a job."
    )
    broadcast.add_argument("job_id")
    broadcast.add_argument("message")

    memory = subcommands.add_parser("memory", help="List or prune promoted memory.")
    memory.add_argument("--json", action="store_true", help="Emit full JSON dump.")
    memory.add_argument("--prune", action="store_true", help="Delete matching memory records.")
    memory.add_argument("--scope", help="Filter by scope (list or prune).")
    memory.add_argument(
        "--older-than-days",
        type=int,
        help="Prune records older than N days.",
    )
    memory.add_argument(
        "--yes",
        action="store_true",
        help="Confirm unfiltered prune (delete all promoted memory).",
    )

    diff = subcommands.add_parser("diff", help="Print patch/diff artifacts for a job.")
    diff.add_argument("job_id", nargs="?")

    approve = subcommands.add_parser("approve", help="Approve patch artifacts for a job or artifact.")
    approve.add_argument("target", help="Job id or artifact id.")
    approve.add_argument(
        "--worktree",
        help="Optional existing worktree path where unified diffs should be applied.",
    )

    reject = subcommands.add_parser("reject", help="Reject patch artifacts for a job or artifact.")
    reject.add_argument("target", help="Job id or artifact id.")
    reject.add_argument("--reason", default="Rejected by operator.")

    rerun = subcommands.add_parser("rerun", help="Rerun the goal from a previous job.")
    _add_budget_arguments(rerun)
    rerun.add_argument("job_id", nargs="?")
    rerun.add_argument("--config", help="Path to a Puppetmaster JSON workflow config.")

    clean = subcommands.add_parser("clean", help="Delete completed or failed local job records.")
    clean.add_argument("--all", action="store_true", help="Delete all jobs.")
    clean.add_argument(
        "--completed",
        action="store_true",
        help="Delete complete and failed jobs only.",
    )

    daemon = subcommands.add_parser("daemon", help="Run warm workers that claim tasks from running jobs.")
    daemon.add_argument(
        "--roles",
        nargs="+",
        help="Optional task roles to claim. Defaults to any role.",
    )
    daemon.add_argument("--job-id", help="Optional job id to watch.")
    daemon.add_argument("--worker-id", help="Stable worker id prefix for this daemon.")
    daemon.add_argument("--lease-seconds", type=int, default=10)
    daemon.add_argument("--poll-seconds", type=float, default=0.25)
    daemon.add_argument(
        "--max-tasks",
        type=int,
        help="Exit after processing this many tasks. Useful for tests and one-shot warm workers.",
    )
    daemon.add_argument(
        "--max-idle-seconds",
        type=float,
        help="Exit after being idle this long. Omit to keep the daemon running.",
    )

    cursor = subcommands.add_parser("cursor", help="Run a Cursor daily-driver one-shot worker.")
    cursor.add_argument("prompt", help="Prompt for the Cursor worker.")
    cursor.add_argument("--cwd", default=str(Path.cwd()), help="Workspace for the Cursor SDK agent.")
    cursor.add_argument("--model", default="default")
    cursor.add_argument("--timeout-seconds", type=_positive_seconds, default=600)
    cursor.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Cursor daily-driver runs default to inline orchestration to avoid an extra Python worker cold start.",
    )
    cursor.add_argument(
        "--no-edit",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Analysis-only: produce findings/plan/review artifacts but don't modify "
        "the working tree. The deliverable is still produced — '--dry-run' is the "
        "legacy alias and is a misnomer for plan/review, whose output IS the point.",
    )
    cursor.add_argument(
        "--review",
        action="store_true",
        help="Ask Cursor for repo findings, risks, and verification suggestions.",
    )
    cursor.add_argument(
        "--plan",
        action="store_true",
        help="Ask Cursor for decisions and a task graph without implementation.",
    )
    cursor.add_argument(
        "--implement",
        action="store_true",
        help="Full-edit mode: let the Cursor agent modify files and capture the diff as a PATCH artifact.",
    )
    cursor.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow an --implement run to start in a dirty working tree.",
    )
    cursor.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow an --implement run outside a git work tree (no diff attribution).",
    )
    cursor.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection for a fresh perspective.",
    )
    _add_routing_flags(cursor)
    _add_quality_flags(cursor)
    _add_label_argument(cursor)
    _add_playbook_argument(cursor, extras=True)

    claude = subcommands.add_parser("claude", help="Run a full-featured Claude Code worker.")
    claude.add_argument("prompt", help="Prompt for the Claude Code worker.")
    claude.add_argument("--cwd", default=str(Path.cwd()), help="Workspace for Claude Code.")
    claude.add_argument("--model", help="Claude model name to pass through.")
    claude.add_argument(
        "--permission-mode",
        default="acceptEdits",
        help="Claude Code permission mode. Defaults to acceptEdits for real repo edits.",
    )
    claude.add_argument("--allowed-tools", help="Comma-separated Claude Code allowed tools.")
    claude.add_argument("--disallowed-tools", help="Comma-separated Claude Code disallowed tools.")
    claude.add_argument(
        "--effort",
        choices=["low", "medium", "high", "xhigh", "max"],
        help="Reasoning effort level passed to the claude CLI (requires "
        "Claude Code >= 2.1.204).",
    )
    claude.add_argument("--executable", help="Claude Code executable or command.")
    claude.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    claude.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Claude daily-driver runs default to inline orchestration while Claude Code remains a separate process.",
    )
    claude.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow Claude Code to run in a dirty working tree.",
    )
    claude.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow Claude Code to run outside a git work tree (no diff attribution).",
    )
    claude.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection for a fresh perspective.",
    )
    _add_routing_flags(claude)
    _add_quality_flags(claude)
    _add_label_argument(claude)
    _add_playbook_argument(claude, extras=True)

    openai = subcommands.add_parser(
        "openai",
        help="Run an OpenAI worker via the Chat Completions API (uses OPENAI_API_KEY).",
    )
    openai.add_argument("prompt", help="Prompt for the OpenAI worker.")
    openai.add_argument(
        "--cwd",
        default=str(Path.cwd()),
        help="Workspace path used for CodeGraph context enrichment.",
    )
    openai.add_argument(
        "--model",
        default="gpt-5.4-mini",
        help=(
            "OpenAI model id (gpt-5.6-sol, gpt-5.6-terra, gpt-5.6-luna, "
            "gpt-5.5, gpt-5.4, gpt-5.4-mini, gpt-5.4-nano, ...)."
        ),
    )
    openai.add_argument(
        "--base-url",
        help="Override the OpenAI base URL (e.g. for OpenAI-compatible providers).",
    )
    openai.add_argument(
        "--organization",
        help="Optional OpenAI organization id.",
    )
    openai.add_argument(
        "--max-output-tokens",
        type=int,
        help="Cap on completion tokens. Off by default to let the model finish.",
    )
    openai.add_argument(
        "--legacy-max-tokens",
        action="store_true",
        help=(
            "Send the deprecated `max_tokens` field instead of `max_completion_tokens`. "
            "Use for OpenAI-compatible providers that haven't migrated yet."
        ),
    )
    openai.add_argument(
        "--temperature",
        type=float,
        help="Sampling temperature override (only sent if provided).",
    )
    openai.add_argument(
        "--reasoning-effort",
        choices=["none", "low", "medium", "high", "xhigh", "max"],
        help="Reasoning effort level for GPT-5+ models.",
    )
    openai.add_argument("--timeout-seconds", type=_positive_seconds, default=300)
    openai.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="OpenAI daily-driver runs default to inline orchestration.",
    )
    openai.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo prompts).",
    )
    openai.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection for a fresh perspective.",
    )
    _add_routing_flags(openai)
    _add_quality_flags(openai)
    _add_label_argument(openai)
    _add_playbook_argument(openai, extras=True)

    codex = subcommands.add_parser(
        "codex",
        help="Run a full-featured Codex CLI worker (codex exec --json).",
    )
    codex.add_argument("prompt", help="Prompt for the Codex worker.")
    codex.add_argument("--cwd", default=str(Path.cwd()), help="Workspace for Codex.")
    codex.add_argument(
        "--model",
        default=None,
        help=(
            "Model passed to `codex exec -m`. Default: the model in your Codex "
            "config.toml, else Codex's own default."
        ),
    )
    codex.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write", "danger-full-access"],
        default="workspace-write",
        help="Codex sandbox mode. Defaults to workspace-write for real repo edits.",
    )
    codex.add_argument(
        "--approval-policy",
        default="never",
        help="Codex approval policy (codex -c approval_policy=...). Defaults to 'never' for non-interactive automation.",
    )
    codex.add_argument(
        "--dangerously-bypass-approvals-and-sandbox",
        action="store_true",
        help="Disable Codex's sandbox AND approval prompts. Only safe when the surrounding environment is externally sandboxed.",
    )
    codex.add_argument("--executable", help="Override the codex executable / command.")
    codex.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    codex.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Codex daily-driver runs default to inline orchestration while Codex remains a separate process.",
    )
    codex.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow Codex to run in a dirty working tree.",
    )
    codex.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow Codex to run outside a git work tree (no diff attribution).",
    )
    codex.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo prompts).",
    )
    codex.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection for a fresh perspective.",
    )
    _add_routing_flags(codex)
    _add_quality_flags(codex)
    codex.add_argument(
        "--native-steer",
        action="store_true",
        help="Use Codex app-server so queued steers can reach the active turn.",
    )
    _add_label_argument(codex)
    _add_playbook_argument(codex, extras=True)

    hermes = subcommands.add_parser(
        "hermes",
        help="Run a NousResearch Hermes CLI worker (hermes chat) headlessly.",
    )
    hermes.add_argument("prompt", help="Prompt for the Hermes worker.")
    hermes.add_argument("--cwd", default=str(Path.cwd()), help="Workspace for Hermes.")
    hermes.add_argument(
        "--mode",
        choices=["implement", "analyze"],
        default="implement",
        help="implement = full-edit with git-diff PATCH attribution; analyze = read-only structured findings.",
    )
    hermes.add_argument(
        "--model",
        help="Model passed to `hermes chat -m` (e.g. gemini-2.5-flash, claude-sonnet-4-5, gpt-5).",
    )
    hermes.add_argument(
        "--provider",
        help="Hermes provider (e.g. gemini, anthropic, openai-api). Routes credentials/wire protocol.",
    )
    hermes.add_argument(
        "--max-turns",
        type=int,
        help="Cap on Hermes tool-use iterations (`hermes chat --max-turns`).",
    )
    hermes.add_argument(
        "--toolsets",
        help="Override the comma-separated Hermes toolsets. Defaults exclude memory/session_search for worker isolation.",
    )
    hermes.add_argument("--executable", help="Override the hermes executable / command.")
    hermes.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    hermes.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Hermes runs default to inline orchestration while Hermes remains a separate process.",
    )
    hermes.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow Hermes to run in a dirty working tree.",
    )
    hermes.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow Hermes to run outside a git work tree (no diff attribution).",
    )
    hermes.add_argument(
        "--use-hermes-rules",
        action="store_true",
        help="Opt OUT of worker isolation: let Hermes inject its own AGENTS.md/memory and expose the memory tool. Off by default so workers stay hermetic.",
    )
    hermes.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo prompts).",
    )
    _add_routing_flags(hermes)
    _add_quality_flags(hermes)
    _add_label_argument(hermes)
    _add_playbook_argument(hermes, extras=True)

    antigravity = subcommands.add_parser(
        "antigravity",
        aliases=["agy"],
        help="Run a Google Antigravity CLI worker (agy) headlessly.",
    )
    antigravity.add_argument("prompt", help="Prompt for the Antigravity worker.")
    antigravity.add_argument(
        "--cwd", default=str(Path.cwd()), help="Workspace for Antigravity."
    )
    antigravity.add_argument(
        "--mode",
        choices=["implement", "analyze"],
        default="implement",
        help=(
            "implement = full-edit (`--mode accept-edits`) with git-diff PATCH "
            "attribution; analyze = read-only (`--mode plan`)."
        ),
    )
    antigravity.add_argument(
        "--model",
        help="Model passed to `agy --model` (e.g. gemini-3.7-flash, gemini-3.7-flash-high).",
    )
    antigravity.add_argument(
        "--effort",
        choices=["low", "medium", "high"],
        help=(
            "Reasoning effort. Omitted when the model slug already ends in "
            "-high/-medium/-low."
        ),
    )
    antigravity.add_argument(
        "--executable", help="Override the agy executable / command."
    )
    antigravity.add_argument("--timeout-seconds", type=_positive_seconds, default=600)
    antigravity.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Antigravity runs default to inline orchestration while agy remains a separate process.",
    )
    antigravity.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow Antigravity to run in a dirty working tree.",
    )
    antigravity.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow Antigravity to run outside a git work tree (no diff attribution).",
    )
    antigravity.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo prompts).",
    )
    _add_routing_flags(antigravity)
    _add_quality_flags(antigravity)
    _add_label_argument(antigravity)
    _add_playbook_argument(antigravity, extras=True)

    agentic = subcommands.add_parser(
        "agentic",
        help=(
            "Run a standalone provider-agnostic worker (keys-only, no external CLI). "
            "Calls the provider HTTP API directly for analyze or implement modes."
        ),
    )
    agentic.add_argument("prompt", help="Prompt for the agentic worker.")
    agentic.add_argument("--cwd", default=str(Path.cwd()), help="Workspace for the worker.")
    agentic.add_argument(
        "--mode",
        choices=["implement", "analyze"],
        default="implement",
        help="implement = full-edit with git-diff PATCH attribution; analyze = read-only structured findings.",
    )
    agentic.add_argument(
        "--provider",
        help="Provider slug (openai, anthropic, gemini, openrouter, opencode-go, ...). Routes credentials/wire protocol.",
    )
    agentic.add_argument(
        "--model",
        help="Model name passed to the provider API.",
    )
    agentic.add_argument(
        "--max-turns",
        type=int,
        help="Cap on tool-use iterations (default 12).",
    )
    agentic.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    agentic.add_argument(
        "--temperature",
        type=float,
        help="Sampling temperature override.",
    )
    agentic.add_argument(
        "--reasoning-effort",
        choices=["none", "low", "medium", "high", "xhigh", "max"],
        help="Reasoning effort level for OpenAI-style models.",
    )
    agentic.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="inline",
        help="Agentic runs default to inline orchestration.",
    )
    agentic.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow the worker to run in a dirty working tree.",
    )
    agentic.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow the worker to run outside a git work tree (no diff attribution).",
    )
    agentic.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo prompts).",
    )
    agentic.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection for a fresh perspective.",
    )
    _add_routing_flags(agentic)
    _add_quality_flags(agentic)
    _add_label_argument(agentic)
    _add_playbook_argument(agentic, extras=True)

    edit = subcommands.add_parser(
        "edit",
        help=(
            "Single in-place edit: cheapest sufficient model + CodeGraph, edits "
            "the working tree directly, captures a reviewable PATCH. The "
            "lightweight verb between an inline edit and a full implement job."
        ),
    )
    edit.add_argument("instruction", help="What to change, in plain language.")
    edit.add_argument("--cwd", default=str(Path.cwd()), help="Workspace to edit in.")
    edit.add_argument(
        "--adapter",
        help=(
            "Force a full-edit adapter (cursor | claude-code | codex | hermes | antigravity | agentic). "
            "Default: the highest-priority adapter the platform lock enables."
        ),
    )
    edit.add_argument(
        "--model",
        help="Pin the model (overrides cheap auto-routing).",
    )
    edit.add_argument(
        "--provider",
        help="Inference provider (Hermes or agentic adapter only; routes credentials).",
    )
    edit.add_argument("--timeout-seconds", type=_positive_seconds, default=300)
    edit.add_argument(
        "--routing-policy",
        default="cheap",
        choices=["cheap", "absolute-cheapest", "balanced", "quality", "escalating"],
        help="Router policy when not pinning --model (default: cheap).",
    )
    edit.add_argument(
        "--no-auto-route",
        dest="auto_route_edit",
        action="store_false",
        help="Disable routing; use the adapter's default model.",
    )
    edit.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection (e.g. for non-repo edits).",
    )
    edit.add_argument("--executable", help="Override the adapter executable / command.")
    edit.add_argument(
        "--allowed-models",
        dest="allowed_models",
        action="append",
        default=[],
        help=(
            "Restrict auto-routing to these model identities (registry id or "
            "adapter name). Repeatable."
        ),
    )
    _add_quality_flags(edit)
    _add_label_argument(edit)

    prewalk = subcommands.add_parser(
        "prewalk",
        help=(
            "Plan-then-cheap implement-then-verify: quality-routed read-only plan "
            "worker, cheap edit-capable implement worker that applies the plan, "
            "then a read-only verify worker that checks implement artifacts "
            "(OMP-style prewalk via depends_on_roles)."
        ),
    )
    prewalk.add_argument(
        "goal", help="What to plan, implement, and then verify."
    )
    prewalk.add_argument("--cwd", default=str(Path.cwd()), help="Workspace to work in.")
    prewalk.add_argument(
        "--adapter",
        help=(
            "Force the implement adapter (cursor | claude-code | codex | hermes | "
            "antigravity | agentic). Default: highest-priority enabled implement adapter."
        ),
    )
    prewalk.add_argument(
        "--plan-adapter",
        help=(
            "Force the plan adapter (analysis-capable). Default: local + auto_route "
            "so the router picks a quality model."
        ),
    )
    prewalk.add_argument(
        "--verify-adapter",
        help=(
            "Force the verify adapter (read-only). Default: same as --plan-adapter "
            "(or local)."
        ),
    )
    prewalk.add_argument(
        "--model",
        help="Pin the implement model (overrides cheap auto-routing).",
    )
    prewalk.add_argument(
        "--plan-model",
        help="Pin the plan model (overrides quality auto-routing).",
    )
    prewalk.add_argument(
        "--verify-model",
        help="Pin the verify model (overrides balanced auto-routing).",
    )
    prewalk.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    prewalk.add_argument(
        "--verify-timeout-seconds",
        type=_positive_seconds,
        default=None,
        help="Verify-stage timeout (default: --timeout-seconds or 600).",
    )
    prewalk.add_argument(
        "--no-auto-route",
        dest="auto_route_prewalk",
        action="store_false",
        help="Disable routing; use each adapter's default model.",
    )
    prewalk.add_argument(
        "--allowed-models",
        dest="allowed_models",
        action="append",
        default=[],
        help=(
            "Restrict auto-routing to these model identities (registry id or "
            "adapter name). Repeatable."
        ),
    )
    prewalk.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow the implement worker to run in a dirty working tree.",
    )
    prewalk.add_argument(
        "--allow-non-worktree",
        action="store_true",
        help="Allow implement outside a git work tree (no diff attribution).",
    )
    prewalk.add_argument(
        "--disable-codegraph",
        action="store_true",
        help="Skip CodeGraph context injection.",
    )
    prewalk.add_argument(
        "--disable-memory",
        action="store_true",
        help="Skip promoted shared-memory injection.",
    )
    prewalk.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="subprocess",
        help=(
            "subprocess (default) runs plan, implement, then verify as separate "
            "processes."
        ),
    )
    _add_label_argument(prewalk)

    swarm = subcommands.add_parser(
        "swarm",
        help=(
            "One-shot multi-role analysis swarm (CLI twin of "
            "puppetmaster_start_swarm). Detaches by default and prints "
            "job_id immediately — use this when MCP returns Not connected. "
            "Do not hand-author a JSON config."
        ),
    )
    swarm.add_argument("goal", help="Swarm goal / audit prompt.")
    swarm.add_argument(
        "--cwd",
        default=str(Path.cwd()),
        help="Workspace for worker cwd + CodeGraph context.",
    )
    swarm.add_argument(
        "--adapter",
        default="cursor",
        choices=[
            "cursor",
            "agentic",
            "local",
            "claude-code",
            "codex",
            "hermes",
            "openai",
            "antigravity",
        ],
        help="Analysis adapter (default: cursor).",
    )
    swarm.add_argument(
        "--roles",
        nargs="+",
        help="Legacy worker role names; use a generated config for structured assignments.",
    )
    swarm.add_argument(
        "--launch-key",
        default=argparse.SUPPRESS,
        help="Optional idempotency key for detached launch recovery.",
    )
    swarm.add_argument("--model", help="Optional model pin (disables auto-route unless --auto-route).")
    swarm.add_argument(
        "--timeout-seconds",
        type=_positive_seconds,
        default=900,
        help=(
            "Base per-worker timeout (default 900). A worker still alive past "
            "this point is extended, so the actual kill deadline is "
            "--max-timeout-seconds."
        ),
    )
    swarm.add_argument(
        "--max-timeout-seconds",
        type=_positive_seconds,
        default=None,
        help=(
            "Absolute ceiling a worker may reach while still showing progress, "
            "and the value it is actually killed at. Used as given (floored at "
            "the base timeout). Defaults to 3x the base timeout, where base = "
            "--timeout-seconds plus a 30s grace."
        ),
    )
    swarm.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="subprocess",
    )
    swarm.add_argument(
        "--auto-route",
        action="store_true",
        default=None,
        help="Force auto-route even when --model is pinned.",
    )
    swarm.add_argument(
        "--no-auto-route",
        action="store_true",
        help="Disable auto-route (use adapter default / pinned model).",
    )
    swarm.add_argument(
        "--routing-policy",
        choices=["balanced", "cheap", "absolute-cheapest", "quality", "escalating"],
        help="Override per-role routing policy for all workers.",
    )
    swarm.add_argument(
        "--wait",
        action="store_true",
        help="Block until the swarm finishes (default: detach and print job_id).",
    )
    swarm.add_argument(
        "--disable-memory",
        action="store_true",
        default=True,
        help="Skip promoted memory injection (default: on).",
    )
    swarm.add_argument(
        "--enable-memory",
        action="store_true",
        help="Force promoted memory injection.",
    )
    swarm.add_argument("--json", action="store_true", help="Emit the start receipt as JSON.")
    _add_label_argument(swarm)
    _add_playbook_argument(swarm)

    review = subcommands.add_parser(
        "review",
        help=(
            "Run one read-only review assignment. Uses --adapter/--platform when "
            "provided, otherwise the configured default reviewer; fails closed "
            "when neither is set. Detaches by default and prints job_id."
        ),
    )
    review.add_argument("goal", help="Review goal / audit prompt.")
    review.add_argument(
        "--cwd",
        default=str(Path.cwd()),
        help="Workspace for worker cwd + CodeGraph context.",
    )
    review.add_argument(
        "--adapter",
        type=_platform_lock.canonicalize_adapter,  # the nickname agy is antigravity
        choices=list(_platform_lock.KNOWN_ADAPTERS),
        help="Explicit reviewer platform; overrides the configured default.",
    )
    review.add_argument(
        "--platform",
        type=_platform_lock.canonicalize_adapter,  # the nickname agy is antigravity
        choices=list(_platform_lock.KNOWN_ADAPTERS),
        help="Alias for --adapter; pass only one.",
    )
    review.add_argument(
        "--launch-key",
        default=argparse.SUPPRESS,
        help="Optional idempotency key for detached launch recovery.",
    )
    review.add_argument(
        "--model", help="Optional model pin (disables auto-route unless --auto-route)."
    )
    review.add_argument("--timeout-seconds", type=_positive_seconds, default=900)
    review.add_argument("--max-timeout-seconds", type=_positive_seconds, default=None)
    review.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="subprocess",
    )
    review.add_argument("--auto-route", action="store_true", default=None)
    review.add_argument(
        "--no-auto-route",
        action="store_true",
        help="Disable auto-route (use adapter default / pinned model).",
    )
    review.add_argument(
        "--routing-policy",
        choices=["balanced", "cheap", "absolute-cheapest", "quality", "escalating"],
    )
    review.add_argument(
        "--wait",
        action="store_true",
        help="Block until review finishes (default: detach and print job_id).",
    )
    review.add_argument(
        "--disable-memory",
        action="store_true",
        default=True,
        help="Skip promoted memory injection (default: on).",
    )
    review.add_argument(
        "--enable-memory",
        action="store_true",
        help="Force promoted memory injection.",
    )
    review.add_argument("--json", action="store_true", help="Emit the start receipt as JSON.")
    _add_label_argument(review)
    _add_playbook_argument(review)

    browser = subcommands.add_parser(
        "browser",
        help=(
            "Browser-QA swarm: N parallel workers, each driving a real "
            "browser against a live site to capture real network payloads. "
            "Hermes is preferred; agentic/OpenRouter uses the stdlib CDP "
            "engine. Bakes in the React-controlled-input, network-truth, and "
            "strong-model guardrails. ACTING AGENT — has external side effects."
        ),
    )
    browser.add_argument(
        "tasks",
        nargs="+",
        help="One or more QA missions; each runs as its own parallel browser worker.",
    )
    browser.add_argument(
        "--cwd", default=str(Path.cwd()), help="Workspace for repo context."
    )
    browser.add_argument(
        "--adapter",
        choices=["hermes", "agentic"],
        help=(
            "Browser adapter. Hermes is preferred (agent-browser CLI). "
            "agentic uses the stdlib CDP engine (OpenRouter / standalone keys). "
            "Omit to prefer Hermes, falling back to agentic if Hermes is locked out."
        ),
    )
    browser.add_argument(
        "--model",
        help="Pin the model (overrides the strong-model routing floor).",
    )
    browser.add_argument(
        "--provider",
        help=(
            "Provider slug (Hermes: anthropic/…; agentic: openrouter/openai/…). "
            "Routes credentials/wire protocol."
        ),
    )
    browser.add_argument(
        "--toolsets",
        help="Override toolsets (default: file,web,vision,browser).",
    )
    browser.add_argument(
        "--min-capability",
        type=int,
        help="Override the strong-model capability floor (default 80, 0..100).",
    )
    browser.add_argument(
        "--timeout-seconds",
        type=_positive_seconds,
        default=1200,
        help="Per-worker timeout (default 1200; live browser flows are slow).",
    )
    browser.add_argument(
        "--routing-policy",
        default="balanced",
        choices=["cheap", "absolute-cheapest", "balanced", "quality", "escalating"],
        help="Router policy above the capability floor (default: balanced).",
    )
    browser.add_argument(
        "--worker-mode",
        choices=["subprocess", "inline", "daemon"],
        default="subprocess",
        help="subprocess (default) runs the workers in parallel; inline serializes them.",
    )
    browser.add_argument(
        "--executable",
        help="Override the hermes executable / command (Hermes adapter only).",
    )
    _add_label_argument(browser)

    research = subcommands.add_parser(
        "research",
        help=(
            "Durable Autoresearch: claim / run / publish / verify experiment loops "
            "against the Puppetmaster store (not an ephemeral shared transcript)."
        ),
    )
    research.add_argument(
        "--worker-id",
        help="Optional stable worker id for claim leases and result attribution.",
    )
    research_sub = research.add_subparsers(dest="research_command", required=True)

    research_init = research_sub.add_parser(
        "init",
        help="Open a research lab job for a goal.",
    )
    research_init.add_argument("goal", help="Research goal / question.")
    research_init.add_argument(
        "--label",
        help="Job label (default: autoresearch-lab).",
    )
    research_init.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_announce = research_sub.add_parser(
        "announce",
        help="Post a lab announcement (decision artifact).",
    )
    research_announce.add_argument("job_id", help="Research lab job id.")
    research_announce.add_argument("message", help="Announcement text.")
    research_announce.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_think = research_sub.add_parser(
        "think",
        help=(
            "Zero-token artifact recall: status, hypotheses, insights, and "
            "leaderboard from durable store state (no nested LLM)."
        ),
    )
    research_think.add_argument("job_id", help="Research lab job id.")
    research_think.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_claim = research_sub.add_parser(
        "claim",
        help="Exclusively claim an experiment fingerprint (optional --run).",
    )
    research_claim.add_argument("job_id", help="Research lab job id.")
    research_claim.add_argument("hypothesis", help="Hypothesis label / name.")
    research_claim.add_argument(
        "--harness",
        help="Harness id (default: toy-compression).",
    )
    research_claim.add_argument(
        "--config",
        help="Experiment config as a JSON object.",
    )
    research_claim.add_argument(
        "--run",
        action="store_true",
        help="Run the claimed experiment immediately after claiming.",
    )
    research_claim.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_publish = research_sub.add_parser(
        "publish",
        help="Publish metrics for a claimed task (--metrics JSON and/or --run).",
    )
    research_publish.add_argument("job_id", help="Research lab job id.")
    research_publish.add_argument(
        "--task-id",
        required=True,
        dest="task_id",
        help="Claimed research-runner task id.",
    )
    research_publish.add_argument(
        "--metrics",
        help="Metrics JSON object (bits_per_byte, …).",
    )
    research_publish.add_argument(
        "--run",
        action="store_true",
        help="Run the claimed task to obtain metrics when --metrics is omitted.",
    )
    research_publish.add_argument(
        "--no-keep",
        action="store_true",
        help="Do not mark the published result as a keep candidate.",
    )
    research_publish.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_insight = research_sub.add_parser(
        "insight",
        help="Post a durable lab insight.",
    )
    research_insight.add_argument("job_id", help="Research lab job id.")
    research_insight.add_argument("insight", help="Insight claim text.")
    research_insight.add_argument(
        "--why",
        default="",
        help="Optional rationale.",
    )
    research_insight.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_hypothesis = research_sub.add_parser(
        "hypothesis",
        help="Publish a candidate hypothesis for the lab.",
    )
    research_hypothesis.add_argument("job_id", help="Research lab job id.")
    research_hypothesis.add_argument("hypothesis", help="Hypothesis label / name.")
    research_hypothesis.add_argument(
        "--why",
        default="",
        help="Optional rationale.",
    )
    research_hypothesis.add_argument(
        "--config",
        help="Optional suggested config as a JSON object.",
    )
    research_hypothesis.add_argument(
        "--harness",
        help="Optional harness id hint.",
    )
    research_hypothesis.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_verify = research_sub.add_parser(
        "verify",
        help="Re-run and verify a published result artifact.",
    )
    research_verify.add_argument("job_id", help="Research lab job id.")
    research_verify.add_argument(
        "artifact_id",
        help="Result artifact id to verify.",
    )
    research_verify.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_status = research_sub.add_parser(
        "status",
        help="Print research lab status JSON (counts by research_kind, …).",
    )
    research_status.add_argument("job_id", help="Research lab job id.")

    research_leaderboard = research_sub.add_parser(
        "leaderboard",
        help="Print kept results ranked by bits_per_byte (lower is better).",
    )
    research_leaderboard.add_argument("job_id", help="Research lab job id.")
    research_leaderboard.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    research_demo = research_sub.add_parser(
        "demo",
        help=(
            "Run an end-to-end ToyCompressionHarness lab demo "
            "(claim / run / publish / verify) and write a durable brief."
        ),
        description=(
            "Run an end-to-end ToyCompressionHarness lab demo: claim, run, "
            "publish, and verify against the durable store, then write a brief."
        ),
    )
    research_demo.add_argument(
        "--goal",
        help="Override the demo goal (default built into ResearchLab.run_demo).",
    )
    research_demo.add_argument(
        "--brief-path",
        dest="brief_path",
        help="Where to write the demo brief markdown.",
    )
    research_demo.add_argument(
        "--label",
        help="Job label (default: autoresearch-lab).",
    )
    research_demo.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON.",
    )

    demo = subcommands.add_parser("demo", help="Run the Puppetmaster concept demo.")
    _add_budget_arguments(demo)
    demo.add_argument(
        "--goal",
        default="Build Puppetmaster: agentic swarms meets Redis/Gunicorn.",
    )

    crash_demo = subcommands.add_parser(
        "crash-demo",
        help="Run a subprocess swarm where one worker crashes and the task is recovered.",
    )
    _add_budget_arguments(crash_demo)
    crash_demo.add_argument(
        "--goal",
        default="Prove Puppetmaster can recover abandoned agent work.",
    )
    crash_demo.add_argument("--crash-role", default="implement")

    repair = subcommands.add_parser(
        "repair-codegraph",
        help=(
            "Rebuild CodeGraph's better-sqlite3 native module for Cursor's bundled "
            "Node so the MCP server stops falling back to slow WASM SQLite."
        ),
    )
    repair.add_argument(
        "--cursor-node",
        "--runtime-node",
        dest="cursor_node",
        help=(
            "Path to the Node binary to rebuild CodeGraph against. Auto-detected "
            "if omitted (PUPPETMASTER_CODEGRAPH_NODE, then Cursor's bundled Node, "
            "then `node` on PATH). Works for any harness, not just Cursor."
        ),
    )
    repair.add_argument(
        "--codegraph-install",
        help=(
            "Path to the global @colbymchenry/codegraph install directory. "
            "Resolved from `npm root -g` if omitted."
        ),
    )
    repair.add_argument(
        "--npm-command",
        default="npm",
        help="npm binary to use (default: npm).",
    )
    repair.add_argument(
        "--rebuild-timeout-seconds",
        type=_positive_seconds,
        default=180,
        help="Hard timeout for the rebuild step (default: 180).",
    )
    repair.add_argument(
        "--no-verify",
        dest="verify",
        action="store_false",
        help="Skip the post-rebuild `codegraph status` check.",
    )
    repair.add_argument(
        "--verify-cwd",
        help=(
            "Target repo to run the verification `codegraph status` in. "
            "Defaults to the current working directory."
        ),
    )
    repair.add_argument(
        "--json",
        action="store_true",
        help="Print the full repair payload as JSON instead of a human-readable summary.",
    )

    codegraph_cmd = subcommands.add_parser(
        "codegraph",
        help=(
            "ABI-safe passthrough to the codegraph CLI. Runs under Cursor's "
            "bundled Node (not your shell's Node) so better-sqlite3 loads, and "
            "auto-rebuilds it on a Node ABI mismatch. Use this instead of a bare "
            "`codegraph ...` call from your shell."
        ),
    )
    codegraph_cmd.add_argument(
        "--cwd",
        help="Target repo to run codegraph in (default: current directory).",
    )
    codegraph_cmd.add_argument(
        "--timeout",
        type=int,
        default=0,
        help=(
            "Seconds before the codegraph call is killed. 0 (default) means no "
            "limit, so long operations like `index` / `affected` aren't cut off."
        ),
    )
    codegraph_cmd.add_argument(
        "cg_args",
        nargs=argparse.REMAINDER,
        help=(
            "codegraph subcommand and arguments, e.g. `search foo`, `status`, "
            "`context 'task'`. Prefix with `--` to pass codegraph's own flags, "
            "e.g. `codegraph -- --version`."
        ),
    )

    mcp = subcommands.add_parser(
        "mcp",
        help=(
            "Inspect or clean up tracked Puppetmaster MCP servers. Use after a "
            "`Tool execution error. Not connected` to see if orphan servers are left over."
        ),
    )
    mcp_sub = mcp.add_subparsers(dest="mcp_command", required=True)

    mcp_list = mcp_sub.add_parser(
        "list",
        help="List every Puppetmaster MCP server tracked on this machine.",
    )
    mcp_list.add_argument(
        "--json",
        action="store_true",
        help="Print the full registry payload as JSON.",
    )

    mcp_doctor = mcp_sub.add_parser(
        "doctor",
        help=(
            "Diagnose a `Tool execution error. Not connected`: distinguish "
            "'daemon healthy, stdio pipe dropped (restart the MCP client)' from "
            "'no MCP server alive'."
        ),
    )
    mcp_doctor.add_argument("--json", action="store_true", help="Emit JSON.")

    mcp_cleanup = mcp_sub.add_parser(
        "cleanup",
        help=(
            "Prune dead tracking files; with --kill-stale, terminate stale-but-alive "
            "MCP servers whose parent client is gone."
        ),
    )
    mcp_cleanup.add_argument(
        "--kill-stale",
        action="store_true",
        help="SIGTERM (then SIGKILL after grace) stale-but-alive Puppetmaster MCP servers.",
    )
    mcp_cleanup.add_argument(
        "--stale-after-seconds",
        type=int,
        default=300,
        help="Heartbeat age that defines a stale server (default: 300).",
    )
    mcp_cleanup.add_argument(
        "--pid",
        dest="pids",
        type=int,
        action="append",
        help="Explicit MCP server PID to terminate; may be repeated and intersects other selectors.",
    )
    mcp_cleanup.add_argument(
        "--workspace",
        help="Explicit workspace selector to terminate; normalized before matching.",
    )
    mcp_cleanup.add_argument(
        "--idle-after-seconds",
        type=float,
        help="Terminate only servers with no inbound MCP message for this many seconds.",
    )
    mcp_cleanup.add_argument(
        "--json",
        action="store_true",
        help="Print the before/after registry payload as JSON.",
    )

    mcp_serve_remote = mcp_sub.add_parser(
        "serve-remote",
        help=(
            "Serve the Puppetmaster MCP tool surface over streamable HTTP "
            "(and legacy SSE) for remote pilots such as Grok Bot. Stdio MCP "
            "is unchanged. Default scope is supervise (no implement/edit)."
        ),
    )
    mcp_serve_remote.add_argument(
        "--host",
        default=None,
        help="Bind host (default 127.0.0.1; override with PUPPETMASTER_MCP_REMOTE_HOST).",
    )
    mcp_serve_remote.add_argument(
        "--port",
        type=int,
        default=None,
        help="Bind port (default 8743; override with PUPPETMASTER_MCP_REMOTE_PORT).",
    )
    mcp_serve_remote.add_argument(
        "--token",
        default=None,
        help="Bearer token (or set PUPPETMASTER_MCP_TOKEN). Generated if omitted.",
    )
    mcp_serve_remote.add_argument(
        "--token-file",
        default=None,
        help="Read bearer token from a file (chmod 600 recommended).",
    )
    mcp_serve_remote.add_argument(
        "--scope",
        choices=["supervise", "implement"],
        default=None,
        help=(
            "Tool scope: supervise (default) omits implement/edit; implement "
            "exposes the full stdio surface. Or set PUPPETMASTER_MCP_REMOTE_SCOPE."
        ),
    )
    mcp_serve_remote.add_argument(
        "--allow-origin",
        action="append",
        default=None,
        dest="allow_origins",
        help="Allowed Origin header (repeatable). Use * for tunnel/browser PoCs.",
    )
    mcp_serve_remote.add_argument(
        "--rate-limit",
        type=int,
        default=None,
        help="Max requests per client IP per minute (default 120; 0 disables).",
    )
    mcp_serve_remote.add_argument(
        "--audit-log",
        default=None,
        help="Append JSONL audit records to this path (also logged on stderr).",
    )
    mcp_serve_remote.add_argument(
        "--print-token",
        action="store_true",
        help="Print the bearer token on stdout once at startup (for scripting).",
    )
    mcp_serve_remote.add_argument(
        "--print-connector",
        action="store_true",
        help=(
            "Print the Grok Bot connector JSON and exit without serving "
            "(requires --token or PUPPETMASTER_MCP_TOKEN)."
        ),
    )

    models_cmd = subcommands.add_parser(
        "models",
        help=(
            "Manage the LLM model registry the router uses. Lives at "
            "~/.puppetmaster/models.json by default (override with "
            "$PUPPETMASTER_MODELS_PATH)."
        ),
    )
    models_sub = models_cmd.add_subparsers(dest="models_command", required=True)
    models_init = models_sub.add_parser(
        "init",
        help="Write a starter models.json with claude-code + cursor entries.",
    )
    models_init.add_argument("--registry-path", help="Override the registry path.")
    models_init.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing registry file.",
    )
    models_sync = models_sub.add_parser(
        "sync",
        help=(
            "List the starter registry entries that this registry lacks. "
            "With --apply, append them and leave each existing entry as it is."
        ),
    )
    models_sync.add_argument("--registry-path", help="Override the registry path.")
    models_sync.add_argument(
        "--apply",
        action="store_true",
        help=(
            "Append the absent entries. Without --enable, each new entry is "
            "written with enabled=false, so auto-routing does not change."
        ),
    )
    models_sync.add_argument(
        "--enable",
        action="store_true",
        help=(
            "Write the new entries enabled. An entry on an adapter that the "
            "platform lock disables is always written with enabled=false."
        ),
    )
    models_sync.add_argument("--json", action="store_true", help="Emit JSON.")
    models_refresh = models_sub.add_parser(
        "refresh",
        help=(
            "Read the live model lists now (models.dev and `codex debug models`) "
            "and add the new versions and new families to the registry. Job "
            "routing does this by itself every 6 hours."
        ),
    )
    models_refresh.add_argument("--registry-path", help="Override the registry path.")
    models_refresh.add_argument(
        "--dry-run", action="store_true", help="Show the additions. Do not write them."
    )
    models_refresh.add_argument("--json", action="store_true", help="Emit JSON.")
    models_list = models_sub.add_parser(
        "list",
        help="Print the model registry.",
    )
    models_list.add_argument("--registry-path", help="Override the registry path.")
    models_list.add_argument("--json", action="store_true", help="Emit JSON.")
    models_path = models_sub.add_parser(
        "path",
        help="Print the resolved model registry path.",
    )
    models_path.add_argument("--registry-path", help="Override the registry path.")
    models_discover = models_sub.add_parser(
        "discover",
        help=(
            "Enumerate the Cursor plan's model catalog and reconcile it into the "
            "registry as plan-billed entries (requires CURSOR_API_KEY + node)."
        ),
    )
    models_discover.add_argument("--registry-path", help="Override the registry path.")
    models_discover.add_argument(
        "--source",
        choices=["cursor", "openai", "anthropic", "claude", "codex", "hermes", "agentic", "antigravity", "all"],
        default=None,
        help=(
            "Which platform catalog to enumerate. Default: derived from the "
            "platform lock — a single locked platform is discovered directly; "
            "otherwise every reachable source ('all'). cursor (plan, needs "
            "CURSOR_API_KEY + node), openai (GET /v1/models, needs OPENAI_API_KEY), "
            "anthropic (needs ANTHROPIC_API_KEY for discovery), claude / codex "
            "(curated catalogs for the CLI agent loops that can't self-enumerate; "
            "billed as your detected subscription/API posture), hermes (curated "
            "multi-provider catalog, API-billed via your own keys), agentic "
            "(curated keys-only catalog filtered by visible provider keys), "
            "antigravity (curated Gemini catalog for the agy CLI), or all."
        ),
    )
    models_discover.add_argument(
        "--write",
        action="store_true",
        help="Persist the merged registry (default: dry-run, just print the diff).",
    )
    models_discover.add_argument(
        "--probe",
        action="store_true",
        help=(
            "Persist catalog snapshots and pending diffs only; never change "
            "models.json. Review with doctor, then use --write to apply."
        ),
    )
    models_discover.add_argument(
        "--prune",
        action="store_true",
        help=(
            "Explicitly remove registry entries absent from a live catalog "
            "(currently meaningful for Cursor); without this flag refreshes "
            "preserve stale entries and only report drift."
        ),
    )
    models_discover.add_argument("--json", action="store_true", help="Emit JSON.")
    models_setup = models_sub.add_parser(
        "setup",
        help="Interactively manage the model registry without editing JSON.",
    )
    models_setup.add_argument("--registry-path", help="Override the registry path.")
    models_set = models_sub.add_parser(
        "set",
        help="Update one registry entry with key=value assignments.",
    )
    models_set.add_argument("--registry-path", help="Override the registry path.")
    models_set.add_argument("model_id", help="Model id to update.")
    models_set.add_argument("assignments", nargs="+", help="key=value updates.")
    models_recommend = models_sub.add_parser(
        "recommend",
        help=(
            "Stamp the registry from the packaged Agent Arena Pareto snapshot, "
            "intersected with each hooked stream (adapter + provider). Cursor "
            "Sol never enables Codex or agentic-codex models."
        ),
    )
    models_recommend.add_argument("--registry-path", help="Override the registry path.")
    models_recommend.add_argument(
        "--write",
        action="store_true",
        help="Persist the stamped registry (default: dry-run).",
    )
    models_recommend.add_argument(
        "--available",
        help=(
            "Comma-separated live ids (Marionette Settings toggles, or "
            "discover catalog). Prefer registry ids like cursor/gpt-5.6-sol. "
            "Bare names only count on the spec they already belong to."
        ),
    )
    models_recommend.add_argument(
        "--stamp-scores",
        action="store_true",
        help=(
            "Overwrite capability_score from the snapshot when provenance is "
            "empty or already arena_pareto. Off by default."
        ),
    )
    models_recommend.add_argument(
        "--no-stamp-effort",
        action="store_true",
        help="Do not write adapter effort payload_defaults from the snapshot.",
    )
    models_recommend.add_argument("--json", action="store_true", help="Emit JSON.")
    models_import = models_sub.add_parser(
        "import-baseline",
        help=(
            "Import adapter-scoped community role scorecards into the registry. "
            "Never overwrites capability_score. Existing local cards win unless "
            "--replace-cards."
        ),
    )
    models_import.add_argument("--registry-path", help="Override the registry path.")
    models_import.add_argument(
        "path",
        nargs="?",
        default=None,
        help=(
            "Baseline JSON path (default: docs/baselines/role-scorecards-v1.json "
            "from the package/repo)."
        ),
    )
    models_import.add_argument(
        "--replace-cards",
        action="store_true",
        help="Overwrite existing per-role cards instead of keeping local cards.",
    )
    models_import.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the import report without writing the registry.",
    )
    models_import_obs = models_sub.add_parser(
        "import-observations",
        help=(
            "Import a versioned community observation bundle (StrongOrc-shaped). "
            "Writes ~/.puppetmaster/community-observations.json only. "
            "Never writes capability_score. Exact identity only."
        ),
    )
    models_import_obs.add_argument("--registry-path", help="Ignored; observations are not registry rows.")
    models_import_obs.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Observation bundle JSON path (default: the packaged StrongOrc ranking-v1 bundle).",
    )
    models_import_obs.add_argument(
        "--store-path",
        help="Override the observation store path.",
    )
    models_import_obs.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and report without writing the observation store.",
    )

    evaluators_cmd = subcommands.add_parser(
        "evaluators",
        help="Manage RQGM evaluator slots (registry, promotion).",
    )
    evaluators_sub = evaluators_cmd.add_subparsers(dest="evaluators_command", required=True)
    evaluators_list = evaluators_sub.add_parser(
        "list",
        help="Print active evaluator slots.",
    )
    evaluators_list.add_argument("--json", action="store_true", help="Emit JSON.")
    evaluators_promote = evaluators_sub.add_parser(
        "promote",
        help="Promote an evaluator slot after passing the anchor battery.",
    )
    evaluators_promote.add_argument("--slot-id", required=True, help="Evaluator slot id.")
    evaluators_promote.add_argument(
        "--instruction",
        required=True,
        help="Instruction text for the promoted evaluator version.",
    )
    evaluators_promote.add_argument(
        "--anchor-set",
        help="Path to anchor battery JSON (default: docs/sample-anchor-set.json).",
    )
    evaluators_promote.add_argument(
        "--min-pass-rate",
        type=float,
        default=1.0,
        help="Minimum anchor pass rate required to promote (default: 1.0).",
    )
    evaluators_promote.add_argument(
        "--parent-version",
        type=int,
        default=None,
        help="Explicit parent version (default: current active version).",
    )
    evaluators_promote.add_argument(
        "--criteria-json",
        default="{}",
        help='JSON object of criteria thresholds (default: "{}").',
    )
    evaluators_promote.add_argument(
        "--from-drafts",
        action="store_true",
        help="Fold draft criteria from failed reviews into the promoted version.",
    )
    evaluators_drafts = evaluators_sub.add_parser(
        "drafts",
        help="List draft criteria captured from failed epoch reviews.",
    )
    evaluators_drafts.add_argument(
        "slot_id",
        nargs="?",
        default=None,
        help="Optional slot id filter.",
    )
    drafts_output = evaluators_drafts.add_mutually_exclusive_group()
    drafts_output.add_argument("--json", action="store_true", help="Emit JSON.")
    drafts_output.add_argument(
        "--clear",
        metavar="SLOT_ID",
        help="Clear all drafts for the given slot id.",
    )
    evaluators_epoch = evaluators_sub.add_parser(
        "epoch",
        help="Show the evaluator epoch frozen for a job.",
    )
    evaluators_epoch.add_argument("job_id", help="Job id.")

    keys_cmd = subcommands.add_parser(
        "keys",
        help=(
            "Set agentic provider API keys into the Cursor MCP config so "
            "direct-API workers can reach them (no external CLI required). "
            "Run with no subcommand for an interactive wizard."
        ),
    )
    keys_cmd.add_argument(
        "--target",
        help="Path to the mcp.json to write (default: ~/.cursor/mcp.json).",
    )
    keys_cmd.add_argument(
        "--workspace",
        action="store_true",
        help="Write to <cwd>/.cursor/mcp.json instead of the global config.",
    )
    keys_sub = keys_cmd.add_subparsers(dest="keys_command", required=False)
    keys_status = keys_sub.add_parser(
        "status",
        help="Show which provider keys are visible/stored (values hidden).",
    )
    # SUPPRESS: a value given before the subcommand must not be reset here.
    keys_status.add_argument(
        "--target", default=argparse.SUPPRESS, help="Path to the mcp.json to inspect."
    )
    keys_status.add_argument(
        "--workspace", action="store_true", default=argparse.SUPPRESS,
        help="Inspect <cwd>/.cursor/mcp.json.",
    )
    keys_set = keys_sub.add_parser(
        "set",
        help="Set one provider's key (prompts hidden, or read from --stdin).",
    )
    keys_set.add_argument("provider", help="Provider slug, e.g. openai, anthropic, gemini.")
    keys_set.add_argument(
        "--target", default=argparse.SUPPRESS, help="Path to the mcp.json to write."
    )
    keys_set.add_argument(
        "--workspace", action="store_true", default=argparse.SUPPRESS,
        help="Write to <cwd>/.cursor/mcp.json.",
    )
    keys_set.add_argument(
        "--stdin",
        action="store_true",
        help="Read the key value from stdin instead of a hidden prompt.",
    )

    platform_cmd = subcommands.add_parser(
        "platform",
        help=(
            "Restrict which platforms (adapters) Puppetmaster may use. Lock to "
            "the one plan you pay for, or toggle several on to bounce tiers."
        ),
    )
    platform_sub = platform_cmd.add_subparsers(dest="platform_command", required=True)
    platform_status = platform_sub.add_parser(
        "status", help="Show which platforms are enabled or disabled."
    )
    platform_status.add_argument("--registry-path", help="Override the registry path.")
    platform_status.add_argument("--json", action="store_true", help="Emit JSON.")
    platform_only = platform_sub.add_parser(
        "only", help="Enable exactly these platforms; disable all others."
    )
    platform_only.add_argument("adapters", nargs="+", help=_PLATFORM_ADAPTER_HELP)
    platform_only.add_argument("--registry-path", help="Override the registry path.")
    platform_enable = platform_sub.add_parser(
        "enable", help="Turn these platforms back on."
    )
    platform_enable.add_argument("adapters", nargs="+", help=_PLATFORM_ADAPTER_HELP)
    platform_enable.add_argument("--registry-path", help="Override the registry path.")
    platform_disable = platform_sub.add_parser(
        "disable", help="Turn these platforms off (never routed or discovered)."
    )
    platform_disable.add_argument("adapters", nargs="+", help=_PLATFORM_ADAPTER_HELP)
    platform_disable.add_argument("--registry-path", help="Override the registry path.")
    platform_reset = platform_sub.add_parser(
        "reset", help="Clear the lock; enable every platform again."
    )
    platform_reset.add_argument("--registry-path", help="Override the registry path.")
    platform_reviewer = platform_sub.add_parser(
        "reviewer",
        aliases=["default-reviewer", "set-reviewer", "set-default-reviewer"],
        help=(
            "Show or set the default platform for generic reviews. There is no "
            "built-in reviewer platform; unset fails closed."
        ),
    )
    platform_reviewer.add_argument(
        "reviewer_adapter",
        nargs="?",
        type=_platform_lock.canonicalize_adapter,  # the nickname agy is antigravity
        choices=list(_platform_lock.KNOWN_ADAPTERS),
        help="Reviewer platform to persist. Omit to show the current setting.",
    )
    platform_reviewer.add_argument(
        "--clear",
        dest="clear_reviewer",
        action="store_true",
        help="Unset the default reviewer so generic review fails closed.",
    )
    platform_reviewer.add_argument("--registry-path", help="Override the registry path.")
    platform_reviewer.add_argument("--json", action="store_true", help="Emit JSON.")

    skills_cmd = subcommands.add_parser(
        "skills",
        help=(
            "Review and promote Hermes skill CANDIDATES distilled by the "
            "puppetmaster-learn flywheel. Promotion is always explicit — nothing "
            "is ever auto-promoted into a live skill."
        ),
    )
    skills_sub = skills_cmd.add_subparsers(dest="skills_command", required=True)
    skills_list = skills_sub.add_parser(
        "list-candidates", help="List review-ready skill candidates."
    )
    skills_list.add_argument("--json", action="store_true", help="Emit JSON.")
    skills_promote = skills_sub.add_parser(
        "promote-candidate",
        help="Promote a reviewed candidate into a live Hermes skill (by slug or dir name).",
    )
    skills_promote.add_argument(
        "slug", help="Candidate slug (e.g. fix-the-thing) or exact directory name."
    )
    skills_promote.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing live skill that differs from the candidate.",
    )
    skills_promote.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be promoted without writing anything.",
    )

    preflight_cmd = subcommands.add_parser(
        "preflight",
        help=(
            "Check whether an adapter can actually run before dispatch: auth "
            "present, plan-vs-api billing, and (Cursor) model in the live catalog."
        ),
    )
    preflight_cmd.add_argument(
        "adapter",
        help=f"Adapter to check ({_PLATFORM_ADAPTER_HELP}).",
    )
    preflight_cmd.add_argument("--model", help="Model id to validate (Cursor catalog).")
    preflight_cmd.add_argument(
        "--no-api-billing",
        action="store_true",
        help="Treat api-billed adapters as blocked (plan-only).",
    )
    preflight_cmd.add_argument(
        "--live",
        action="store_true",
        help=(
            "Run a real 1-token probe to catch a funded-looking account whose "
            "balance is actually exhausted (adds a real call + latency)."
        ),
    )
    preflight_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    audit_cmd = subcommands.add_parser(
        "audit",
        help=(
            "Analyze how routing actually behaved across past jobs and propose "
            "(never auto-apply) conservative capability-score adjustments."
        ),
    )
    audit_cmd.add_argument(
        "--window",
        type=float,
        default=None,
        metavar="DAYS",
        help="Only consider jobs created within this many days (default: all).",
    )
    audit_cmd.add_argument("--registry-path", help="Override the registry path.")
    audit_cmd.add_argument(
        "--apply",
        action="store_true",
        help="Write the suggested score changes to models.json (default: dry-run).",
    )
    audit_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    savings_cmd = subcommands.add_parser(
        "savings",
        help=(
            "Cumulative savings receipt: routing dollars saved (measured, "
            "policy-aware) + CodeGraph exploration savings. Read-only, local."
        ),
    )
    savings_cmd.add_argument(
        "--window",
        type=float,
        default=None,
        metavar="DAYS",
        help="Only count jobs/queries from the last N days (default: all time).",
    )
    savings_cmd.add_argument(
        "--all-projects",
        action="store_true",
        help="Aggregate across every workspace's state dir (default: just this one).",
    )
    savings_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    route_cmd = subcommands.add_parser(
        "route",
        help=(
            "Show which model the router would pick for an instruction, "
            "including estimated cost and rejected alternatives."
        ),
    )
    route_cmd.add_argument("instruction", help="The task instruction text.")
    route_cmd.add_argument(
        "--role",
        default="explore",
        help="Task role (drives the capability classifier). Default: explore.",
    )
    route_cmd.add_argument(
        "--policy",
        default="balanced",
        choices=["balanced", "cheap", "absolute-cheapest", "quality", "escalating"],
        help=(
            "Routing policy: cheap selects the cheapest sufficient model; "
            "absolute-cheapest explicitly selects the lowest-cost model even "
            "when insufficient. Default: balanced."
        ),
    )
    route_cmd.add_argument(
        "--min-capability",
        type=int,
        help="Force the classifier output to this value (0..100).",
    )
    route_cmd.add_argument(
        "--max-cost-usd",
        type=float,
        help="Hard cap on estimated USD cost per call.",
    )
    route_cmd.add_argument(
        "--required-tag",
        action="append",
        default=[],
        help="Filter to models whose tags include this. Repeat for multiple.",
    )
    route_cmd.add_argument(
        "--allowed-models",
        dest="allowed_models",
        action="append",
        default=[],
        help=(
            "Restrict routing to these model identities (registry id or "
            "adapter name, e.g. grok-4.5 / composer-2.5). Repeatable."
        ),
    )
    route_cmd.add_argument(
        "--registry-path",
        help="Override the registry path.",
    )
    route_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    cost_cmd = subcommands.add_parser(
        "cost",
        help=(
            "Sum the estimated USD cost of router decisions for a job. "
            "Reads ROUTING artifacts that the orchestrator wrote at task "
            "creation. Auto-pivots across project state dirs."
        ),
    )
    cost_cmd.add_argument("job_id", help="Puppetmaster job id.")
    cost_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    delegate_cmd = subcommands.add_parser(
        "should-delegate",
        help=(
            "Run the classifier-backed invocation gate on a prompt: should the "
            "host agent delegate this to a Puppetmaster verb, or stay inline? "
            "Pure, local, no LLM. Pairs with the install-hooks deterministic hooks."
        ),
    )
    delegate_cmd.add_argument("prompt", help="The user prompt / task text.")
    delegate_cmd.add_argument("--role", default=None, help="Override the inferred task role.")
    delegate_cmd.add_argument(
        "--threshold", type=int, default=None, help="Delegate at/above this capability score."
    )
    delegate_cmd.add_argument("--json", action="store_true", help="Emit JSON.")
    _add_playbook_argument(delegate_cmd)

    sizing_cmd = subcommands.add_parser(
        "sizing",
        help=(
            "Sizing gate: from a plan (units with status and independent) and the "
            "elapsed time, decide stay_solo, handoff, or delegate_upfront against "
            "the model's calibrated solo horizon. Pure, local, no LLM."
        ),
    )
    sizing_cmd.add_argument("plan", help="Plan JSON file, or - for stdin.")
    sizing_cmd.add_argument("--elapsed", type=float, default=0.0, help="Seconds since the work began.")
    sizing_cmd.add_argument("--context-frac", type=float, default=0.0,
                            help="Pilot prompt tokens / model context window.")
    sizing_cmd.add_argument("--model", default="", help="Pilot model id for calibration lookup.")
    sizing_cmd.add_argument("--json", action="store_true", help="Emit JSON.")

    gate_hook = subcommands.add_parser(
        "invocation-gate",
        help=(
            "Host-hook entry point: read a Cursor/Claude hook payload as JSON on "
            "stdin and print the host-specific verdict. Wired up by install-hooks; "
            "rarely run by hand."
        ),
    )
    gate_hook.add_argument("--host", default="cursor", help="cursor | claude")
    gate_hook.add_argument("--event", default="user-prompt", help="Host event name.")

    install_hooks_parser = subcommands.add_parser(
        "install-hooks",
        help=(
            "Install deterministic auto-invocation hooks into Cursor "
            "(.cursor/hooks.json) and Claude Code (.claude/settings.json). These "
            "inject a delegate directive on prompt submit and deny-redirect "
            "recursive shell searches + Task fan-out to Puppetmaster equivalents "
            "(read-only inspection and native Grep/Glob pass through). Default scope is "
            "this workspace; pass --global for user-level hooks covering every repo."
        ),
    )
    install_hooks_parser.add_argument(
        "--target",
        default=None,
        help=f"Comma-separated subset. Valid: {', '.join(sorted(VALID_HOOK_TARGETS))}. Default: every enabled host (codex only with --global).",
    )
    install_hooks_parser.add_argument(
        "--global",
        dest="global_scope",
        action="store_true",
        help=(
            "Install user-level hooks (~/.cursor/hooks.json, ~/.claude/settings.json, "
            "$CODEX_HOME/hooks.json) that cover every repo you open, instead of just this workspace."
        ),
    )
    install_hooks_parser.add_argument("--force", action="store_true", help="Rewrite even if current.")
    install_hooks_parser.add_argument("--dry-run", action="store_true", help="Print without writing.")

    proxy_cmd = subcommands.add_parser(
        "proxy",
        help=(
            "Run a local OpenAI-compatible proxy that runs the invocation gate on "
            "inbound prompts — the deterministic enforcement path for API-key/SDK "
            "clients that closed harnesses can't offer."
        ),
    )
    proxy_cmd.add_argument("--host", default="127.0.0.1", help="Bind host.")
    proxy_cmd.add_argument("--port", type=int, default=8788, help="Bind port.")
    proxy_cmd.add_argument(
        "--mode",
        choices=["advise", "inject"],
        default="advise",
        help="advise: synthetic local delegate reply (no upstream). inject: forward to a vetted upstream.",
    )
    proxy_cmd.add_argument(
        "--upstream-base-url",
        default="",
        help="Required for inject mode; must be loopback or an allowlisted HTTPS host.",
    )

    return parser
