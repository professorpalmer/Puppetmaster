from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Union

from puppetmaster.codegraph import enrich_prompt_with_codegraph
from puppetmaster.failure import (
    BILLING_OR_QUOTA,
    claude_code_diagnosis,
    classify_claude_code_failure,
    json_output_diagnostic,
)
from puppetmaster.models import Artifact, ArtifactType, Task
from puppetmaster.rate_limit_headers import RateLimitSnapshot, RateLimitWindow
from puppetmaster.usage import token_usage
from puppetmaster.worker_attribution import (
    attribution_payload,
    claude_tool_use_references,
    event_lines,
)
from puppetmaster.worker_resume import resolved_resume, task_resume_record

from ._base import (
    CliInvocation,
    CliWorkerAdapter,
    build_patch_payload,
    command_parts,
    diff_source_payload,
    failure_verification,
    make_patch_artifact,
    missing_cli_artifact,
    tool_list,
    verification_artifact,
)
from ._base import _should_emit_patch_artifact
from ._facade import facade
from ._prompts import (
    TASK_INSTRUCTION_HEADER,
    build_cli_implement_prompt,
    build_cli_review_prompt,
    prompt_with_memory,
    wants_review_contract,
    with_job_brief,
    with_report_contract,
)
from ._streaming import (
    StreamedProcess,
    _STDOUT_TAIL_CHARS,
    _redacted_tail,
    capture_subprocess_stdout,
)
from .cursor import (
    cursor_result_text,
    implement_report_artifacts,
    sdk_usage_from_stdout,
)

DEFAULT_CLAUDE_CODE_MODEL = "claude-opus-5-5"


_BEDROCK_MODEL_ID = re.compile(
    r"^(?:"
    r"arn:aws[\w-]*:bedrock:"
    # Foundation / Marketplace ids: provider.model (amazon., deepseek., zai., …)
    r"|(?:amazon|anthropic|cohere|deepseek|meta|minimax|mistral|moonshot|"
    r"moonshotai|openai|qwen|zai)\."
    # Cross-region inference profiles: us.anthropic.… / apac.meta.… / global.anthropic.…
    r"|(?:(?:[a-z]{2}|apac|global)(?:-[a-z0-9]+)*)\.[a-z0-9][a-z0-9.-]*\."
    r")"
)


def is_bedrock_model_id(model: object) -> bool:
    """True when ``model`` is a Bedrock foundation / inference-profile id or ARN.

    Accepts any provider-shaped id (``amazon.nova-…``, ``deepseek.v3.2``,
    ``zai.glm-5``, ``us.anthropic.claude-…``) and ``arn:aws:bedrock:…`` ARNs.
    Rejects short Claude Code names like ``claude-opus-4-8`` (no provider dot)
    and OpenRouter-style ``org/model`` slugs.
    """
    if not model:
        return False
    text = str(model).strip()
    if text.startswith("arn:aws") and ":bedrock:" in text:
        return True
    if "/" in text:
        return False
    return bool(_BEDROCK_MODEL_ID.match(text))


def resolve_claude_code_model(
    payload: "Optional[dict]" = None,
    *,
    env: "Optional[Any]" = None,
    home: Optional[Path] = None,
) -> "tuple[Optional[str], Optional[str]]":
    """Pick the model id to hand the ``claude`` CLI, Bedrock-aware.

    Returns ``(model, note)``. ``model`` is ``None`` when ``--model`` must be
    omitted so the CLI uses its own ``ANTHROPIC_MODEL`` / configured default;
    ``note`` is a diagnostic to record as evidence, or ``None``.

    Off Bedrock, behavior is unchanged — the requested model or the default. On
    Bedrock we never forward a non-Bedrock short name (precisely what the CLI
    rejects). Precedence: an explicit Bedrock override (``payload.bedrock_model``
    or ``ANTHROPIC_MODEL``) > a requested id already Bedrock-shaped > omit
    ``--model`` with a clear, actionable note. An exact pin
    (``payload.pinned_model``) never takes ``ANTHROPIC_MODEL``; a pin that is
    not a Bedrock id returns ``None`` and the adapter refuses the launch.
    """
    payload = payload or {}
    env = env if env is not None else os.environ
    requested = payload.get("model") or DEFAULT_CLAUDE_CODE_MODEL

    from puppetmaster.platform_billing import _claude_bedrock_enabled

    home_path = home if home is not None else facade("Path").home()
    if not _claude_bedrock_enabled(env, home_path):
        return str(requested), None

    pinned = payload.get("pinned_model")
    override = payload.get("bedrock_model") or (None if pinned else env.get("ANTHROPIC_MODEL"))
    if override:
        return str(override), None
    if is_bedrock_model_id(requested):
        return str(requested), None
    if pinned:
        return (
            None,
            (
                f"CLAUDE_CODE_USE_BEDROCK is on and the task pinned {str(pinned)!r}, "
                f"but {str(requested)!r} is not a Bedrock model id. A pinned model is "
                "never replaced. Pin a Bedrock inference-profile id or set "
                "payload.bedrock_model."
            ),
        )
    return (
        None,
        (
            f"CLAUDE_CODE_USE_BEDROCK is on but {str(requested)!r} is not a Bedrock "
            "model id; omitting --model so the CLI uses its configured Bedrock "
            "default. Set ANTHROPIC_MODEL (or payload.bedrock_model) to a Bedrock "
            "inference-profile, e.g. us.anthropic.claude-opus-4-1-20250805-v1:0."
        ),
    )


# Claude Code uses each of these before its own sign-in.
_NOT_PLAN_ENV = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
)


def claude_plan_env(payload: dict, env: "Optional[Any]" = None, home: Optional[Path] = None) -> dict:
    """The environment of a run with ``payload.billing: "plan"``.

    An API key in the environment wins over the plan sign-in of the CLI. The
    run then bills the key, or it fails when the host keeps another kind of
    token under that name. So a plan run does not get those variables. With no
    plan sign-in on the machine, the environment stays as it is.
    """
    env = dict(os.environ if env is None else env)
    if payload.get("billing") != "plan":
        return env
    from puppetmaster.platform_billing import detect_claude_billing

    kept = {name: value for name, value in env.items() if name not in _NOT_PLAN_ENV}
    signed_in = kept.get("CLAUDE_CODE_OAUTH_TOKEN") or detect_claude_billing(
        kept, home if home is not None else facade("Path").home()).billing == "plan"
    return kept if signed_in else env


class ClaudeCodeAdapter(CliWorkerAdapter):
    name = "claude-code"
    default_timeout_seconds = 600

    def _base_env(self, task: Task) -> dict:
        return claude_plan_env(task.payload)

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return self._run_cli_lifecycle(task, goal, worker_id)

    def _resolve_cli_executable(self, task: Task) -> tuple[str, Optional[str]]:
        executable = (
            task.payload.get("executable")
            or os.environ.get("CLAUDE_CODE_COMMAND")
            or "claude"
        )
        command_base = command_parts(executable)
        resolved = facade("resolve_command")(command_base[0])
        if resolved is None:
            return str(executable), None
        return str(executable), resolved

    def _missing_cli(
        self, task: Task, worker_id: str, executable_label: str
    ) -> list[Artifact]:
        return missing_cli_artifact(
            task,
            worker_id,
            "claude-code",
            executable_label,
            (
                "Claude Code CLI was not found. Install it or set "
                "CLAUDE_CODE_COMMAND / payload.executable."
            ),
        )

    def _prepare_cli_invocation(
        self,
        task: Task,
        goal: str,
        worker_id: str,
        cwd: Path,
        resolved: str,
    ) -> Union[list[Artifact], CliInvocation]:
        # An API-billed run does not use the plan window of the sign-in.
        held = "" if task.payload.get("billing") == "api" else plan_hold_message(cwd)
        if held:
            # The window belongs to the sign-in: a new run can only fail the
            # same way, so no CLI starts and recovery moves to another adapter.
            return [
                failure_verification(
                    task, worker_id, "claude-code",
                    ["adapter:claude-code", "status:plan-hold"],
                    BILLING_OR_QUOTA, "", extra={"provider_body": held},
                )
            ]
        # Marker seam so memory / CodeGraph land before the per-task instruction
        # (static-first prefix caching). Report contract injects before the marker.
        raw_instruction = task.payload.get("prompt") or task.instruction
        resume_record = task_resume_record(task.payload, "claude-code")
        resume = resolved_resume(resume_record, "claude-code")
        delta = str(task.payload["resume_prompt"]) if resume is not None and task.payload.get("resume_prompt") else ""
        if delta:
            # A flow revisit: the session already holds the original task, its
            # contract, write scope and criteria. Send only what changed.
            base_prompt = delta
        elif wants_review_contract(task.payload):
            base_prompt = build_cli_review_prompt(task, prompt=raw_instruction)
        elif _claude_write_capable(task.payload):
            base_prompt = build_cli_implement_prompt(task, prompt=raw_instruction)
        else:
            base_prompt = with_report_contract(
                f"{TASK_INSTRUCTION_HEADER}\n{raw_instruction}"
            )
        disable_codegraph = bool(task.payload.get("disable_codegraph", False))
        # A builder gets task-scoped CodeGraph context; the job-wide goal brief
        # only dilutes it.
        shared_brief = disable_codegraph or not _claude_write_capable(task.payload)
        if resume is not None:
            # The resumed session already holds memory and CodeGraph context.
            prompt = base_prompt if delta else with_job_brief(base_prompt, task, shared_brief=shared_brief)
            codegraph_used = False
        else:
            prompt, codegraph_used = facade("enrich_prompt_with_codegraph")(
                with_job_brief(prompt_with_memory(base_prompt, task), task, shared_brief=shared_brief),
                task_description=task.payload.get("codegraph_task") or task.instruction or goal,
                cwd=cwd,
                disabled=disable_codegraph,
            )
        executable = (
            task.payload.get("executable")
            or os.environ.get("CLAUDE_CODE_COMMAND")
            or "claude"
        )
        command_base = command_parts(executable)
        model_for_cli, model_note = resolve_claude_code_model(
            task.payload, env=claude_plan_env(task.payload))
        if model_for_cli is None and task.payload.get("pinned_model"):
            return [
                failure_verification(
                    task, worker_id, "claude-code",
                    ["adapter:claude-code", "status:pin-refused"],
                    "model_unavailable", str(model_note),
                )
            ]
        effective_permission_mode = _claude_permission_mode(task.payload)
        write_capable = effective_permission_mode != "plan"
        # Our own id, so a run that times out before its result still names
        # its session for a follow-up. The resolver checks it is on disk.
        session_id = str(uuid.uuid4())
        command_kwargs: dict[str, Any] = {"session_id": session_id}
        lean_args = claude_lean_args(task.payload)
        if resume is not None:
            command_kwargs["resume_session_id"] = str(resume["session_id"])
        # Each run streams: a write-capable run's tool use lets the write_scope
        # gate tell its writes from a concurrent writer's, and only the stream
        # carries the plan account state (``rate_limit_event``).
        output_format = task.payload.get("output_format") or "stream-json"
        command = facade("build_claude_code_command")(
            prompt=prompt,
            executable=[resolved, *command_base[1:]],
            model=model_for_cli,
            output_format=output_format,
            permission_mode=cli_permission_mode(effective_permission_mode),
            allowed_tools=implement_allowed_tools(task.payload, write_capable=write_capable),
            disallowed_tools=read_only_disallowed_tools(task.payload, write_capable=write_capable),
            extra_args=[*lean_args, *command_parts(task.payload.get("extra_args") or [])],
            **command_kwargs,
        )
        return CliInvocation(
            command=command,
            sidecar_name="claude_implement",
            # The prompt travels on stdin, not argv — see build_claude_code_command.
            subprocess_kwargs={"stdin_data": prompt},
            extras={
                "prompt": prompt,
                "codegraph_used": codegraph_used,
                "model_note": model_note,
                "permission_mode": effective_permission_mode,
                "lean_profile": bool(lean_args),
                "resume": resume_record,
                "resumed": resume is not None,
                "session_id": session_id,
                "write_capable": write_capable,
                "extra_dirty_message": (
                    " For focused edits on a dirty tree (docs, tests), use puppetmaster_edit — it edits "
                    "in place and needs no clean tree."
                ),
            },
        )

    def _apply_pre_run_guards(
        self,
        task: Task,
        worker_id: str,
        cwd: Path,
        prepared: CliInvocation,
    ) -> tuple[Optional[list[Artifact]], dict]:
        if not prepared.extras.get("write_capable", True):
            return None, facade("git_snapshot")(cwd)
        return super()._apply_pre_run_guards(task, worker_id, cwd, prepared)

    def _invoke_cli(
        self,
        task: Task,
        prepared: CliInvocation,
        cwd: Path,
        timeout_seconds: int,
    ) -> StreamedProcess:
        result = super()._invoke_cli(task, prepared, cwd, timeout_seconds)
        # A resumed (forked) session's result reports the session's cost to
        # date; its usage counts are this run's own.
        result.session_cumulative_cost = bool(prepared.extras.get("resumed"))
        return result

    def _finalize_cli_run(
        self,
        task: Task,
        worker_id: str,
        goal: str,
        prepared: CliInvocation,
        before: dict,
        after: dict,
        completed: StreamedProcess,
    ) -> list[Artifact]:
        prompt = str(prepared.extras.get("prompt") or "")
        codegraph_used = bool(prepared.extras.get("codegraph_used"))
        model_note = prepared.extras.get("model_note")
        permission_mode = str(
            prepared.extras.get("permission_mode")
            or task.payload.get("permission_mode", "acceptEdits")
        )
        resume_record = prepared.extras.get("resume")
        resume_fields = {"resume": resume_record} if resume_record else {}
        resumed = bool(prepared.extras.get("resumed"))
        write_capable = bool(prepared.extras.get("write_capable", True))
        launched_session = prepared.extras.get("session_id")
        cwd = Path(task.payload.get("cwd") or ".").resolve()
        timeout_seconds = self.timeout_for(task)
        # Tool-use blocks name the files this run edited and the commands it
        # ran, so the write_scope gate can tell its writes from a concurrent
        # writer's in a shared checkout. The default json output format carries
        # none, and then the gate keeps judging the whole delta.
        attribution = attribution_payload(
            claude_tool_use_references(completed.stdout, cwd), before
        )
        if completed.timed_out:
            stdout = completed.stdout
            stderr = completed.stderr
            stdout_capture = capture_subprocess_stdout(
                text=stdout,
                task=task,
                sidecar_name="claude_stdout_timeout",
            )
            stderr_capture = capture_subprocess_stdout(
                text=stderr,
                task=task,
                sidecar_name="claude_stderr_timeout",
            )
            artifacts: list[Artifact] = [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="claude-code",
                    check=task.instruction,
                    result="failed",
                    confidence=0.6,
                    evidence=(
                        ["adapter:claude-code", "timeout"]
                        + (["context:resumed"] if resumed else [])
                        + (["profile:lean"] if prepared.extras.get("lean_profile") else [])
                    ),
                    payload={
                        "failure": "timeout",
                        "returncode": None,
                        "session_id": claude_session_id_from_stdout(stdout) or launched_session,
                        **resume_fields,
                        "write_capable": write_capable,
                        "stdout": _redacted_tail(stdout, _STDOUT_TAIL_CHARS),
                        "stderr": _redacted_tail(stderr, _STDOUT_TAIL_CHARS),
                        "stdout_capture": stdout_capture,
                        "stderr_capture": stderr_capture,
                        "live_log": completed.live_log_path,
                        "attempt_id": getattr(completed, "attempt_id", None),
                        "dispatch_receipt": getattr(completed, "dispatch_receipt", None),
                        "timeout_seconds": timeout_seconds,
                        "base_sha": before["sha"],
                        "head_sha": after["sha"],
                        "changed_files": after["changed_files"],
                        "untracked_files": after["untracked_files"],
                        **diff_source_payload(before, after),
                        **attribution,
                    },
                )
            ]
            if _should_emit_patch_artifact(before, after):
                artifacts.append(
                    Artifact(
                        job_id=task.job_id,
                        task_id=task.id,
                        type=ArtifactType.PATCH,
                        created_by=worker_id,
                        confidence=0.5,
                        evidence=["adapter:claude-code", f"base:{before['sha']}", "timeout"],
                        payload=build_patch_payload(
                            task=task,
                            before=before,
                            after=after,
                            status="failed",
                            change="Claude Code modified repository files before timing out.",
                            sidecar_name="claude_implement_timeout",
                        ),
                    )
                )
            return artifacts

        stdout_capture = capture_subprocess_stdout(
            text=completed.stdout,
            task=task,
            sidecar_name="claude_stdout",
            tail_chars=12000,
        )
        stderr_capture = capture_subprocess_stdout(
            text=completed.stderr,
            task=task,
            sidecar_name="claude_stderr",
        )
        # The final result event: the whole stdout of ``json``, the last line
        # of ``stream-json``.
        result_event = claude_result_event(completed.stdout)
        result_json = json.dumps(result_event) if result_event is not None else completed.stdout
        usage = token_usage(
            sdk_usage=sdk_usage_from_stdout(result_json),
            prompt_text=prompt,
            output_text=completed.stdout,
        )
        # A cold run's total_cost_usd is this attempt's own; a resumed (forked)
        # session reports the session's cost to date. On a subscription it is
        # a notional API price, not spend.
        provider_cost = (result_event or {}).get("total_cost_usd")
        if (task.payload.get("billing") == "api" and not resumed
                and isinstance(provider_cost, (int, float)) and not isinstance(provider_cost, bool)):
            usage["real_cost_usd"] = float(provider_cost)
        # The CLI can end on an error result; the exit code alone does not say so.
        succeeded = completed.returncode == 0 and not (result_event or {}).get("is_error")
        rate_limit = claude_rate_limit_info(completed.stdout)
        failure = None
        plan_limit = ""
        if not succeeded:
            failure = classify_claude_code_failure(
                completed.stderr + "\n" + json_output_diagnostic(completed.stdout, claude_code_diagnosis))
            plan_limit = plan_limit_message(rate_limit)
            if plan_limit:
                # The window belongs to the sign-in, so each Claude model shares
                # it: the task must move to another adapter, not another model.
                failure = BILLING_OR_QUOTA
        if task.payload.get("billing") != "api":
            record_plan_window(cwd, rate_limit, refused=bool(plan_limit), succeeded=succeeded)
        # A stream with no result event was cut off: its events are not a message.
        cut_off = result_event is None and is_event_stream(completed.stdout)
        last_message = "" if cut_off else cursor_result_text(result_json)[1]
        verification = verification_artifact(
            task=task,
            worker_id=worker_id,
            adapter="claude-code",
            check=task.instruction,
            result="passed" if succeeded else "failed",
            confidence=0.9 if succeeded else 0.55,
            evidence=(
                [
                    "adapter:claude-code",
                    f"permission_mode:{permission_mode}",
                ]
                + (["context:codegraph"] if codegraph_used else [])
                + (["context:resumed"] if resumed else [])
                + (["profile:lean"] if prepared.extras.get("lean_profile") else [])
                + (["bedrock:model-omitted"] if model_note else [])
            ),
            payload={
                "failure": failure,
                **({"provider_body": plan_limit} if plan_limit else {}),
                **({"rate_limit": rate_limit} if rate_limit else {}),
                "returncode": completed.returncode,
                "session_id": claude_session_id_from_stdout(completed.stdout) or launched_session,
                **resume_fields,
                "write_capable": write_capable,
                "stdout": _redacted_tail(completed.stdout, 12000),
                "last_message": _redacted_tail(last_message, _STDOUT_TAIL_CHARS),
                "stderr": _redacted_tail(completed.stderr, _STDOUT_TAIL_CHARS),
                "stdout_capture": stdout_capture,
                "stderr_capture": stderr_capture,
                "live_log": completed.live_log_path,
                "attempt_id": getattr(completed, "attempt_id", None),
                "dispatch_receipt": getattr(completed, "dispatch_receipt", None),
                "cwd": str(cwd),
                "permission_mode": permission_mode,
                **({"bedrock_model_note": model_note} if model_note else {}),
                "base_sha": before["sha"],
                "head_sha": after["sha"],
                "changed_files": after["changed_files"],
                "untracked_files": after["untracked_files"],
                **diff_source_payload(before, after),
                **attribution,
                **usage,
            },
        )
        artifacts = [verification]
        if succeeded:
            artifacts.extend(
                implement_report_artifacts(
                    task, worker_id, last_message, adapter="claude-code"
                )
            )
        if _should_emit_patch_artifact(before, after):
            artifacts.append(
                Artifact(
                    job_id=task.job_id,
                    task_id=task.id,
                    type=ArtifactType.PATCH,
                    created_by=worker_id,
                    confidence=0.8 if succeeded else 0.5,
                    evidence=["adapter:claude-code", f"base:{before['sha']}"],
                    payload=build_patch_payload(
                        task=task,
                        before=before,
                        after=after,
                        status="applied" if succeeded else "failed",
                        change="Claude Code modified repository files.",
                        sidecar_name="claude_implement",
                    ),
                )
            )
        return artifacts


# A headless full-edit run has nobody to answer a permission prompt, so under
# acceptEdits every shell command without an allow rule is refused: the worker
# could edit but never typecheck, test or commit its own work, and handed back
# unverified, uncommitted diffs. These rules let it verify and commit locally;
# anything else (push, network, rm) stays refused. An explicit allowed_tools
# payload replaces the default.
IMPLEMENT_VERIFY_TOOLS = (
    "Bash(cd:*)", "Bash(ls:*)", "Bash(pwd)",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "Bash(git add:*)", "Bash(git commit:*)", "Bash(git restore:*)", "Bash(git stash list:*)",
    "Bash(npx tsc:*)", "Bash(npx vitest:*)", "Bash(npx eslint:*)", "Bash(npx vite build:*)",
    "Bash(npm test:*)", "Bash(npm run:*)", "Bash(pnpm test:*)", "Bash(pnpm run:*)", "Bash(yarn test:*)",
    "Bash(pytest:*)", "Bash(python -m pytest:*)", "Bash(python3 -m pytest:*)",
    "Bash(python -m unittest:*)", "Bash(python3 -m unittest:*)",
    "Bash(.venv/bin/python -m pytest:*)", "Bash(.venv/bin/python -m unittest:*)",
    "Bash(uv run:*)", "Bash(make test:*)", "Bash(go test:*)", "Bash(go vet:*)",
    "Bash(cargo test:*)", "Bash(cargo check:*)",
)


# Read-only workers do not run in Claude Code's plan mode: plan mode writes the
# worker's report to ~/.claude/plans and may leave stdout with only a pointer,
# losing the report and littering the user's plans folder. ``dontAsk`` with a
# read-only allowlist denies everything else and keeps the report on stdout.
READ_ONLY_CLI_PERMISSION_MODE = "dontAsk"
READ_ONLY_TOOLS = ("Read", "Grep", "Glob")
READ_ONLY_DENIED_TOOLS = ("Edit", "Write", "NotebookEdit")


def cli_permission_mode(permission_mode: str) -> str:
    """The ``--permission-mode`` flag for a Puppetmaster permission mode."""
    return READ_ONLY_CLI_PERMISSION_MODE if permission_mode == "plan" else permission_mode


def implement_allowed_tools(payload: dict, *, write_capable: bool) -> object:
    explicit = payload.get("allowed_tools")
    if explicit is not None:
        return explicit
    return list(IMPLEMENT_VERIFY_TOOLS if write_capable else READ_ONLY_TOOLS)


def read_only_disallowed_tools(payload: dict, *, write_capable: bool) -> object:
    requested = payload.get("disallowed_tools")
    if write_capable:
        return requested
    if isinstance(requested, str):
        names = [name.strip() for name in requested.split(",") if name.strip()]
    else:
        names = [str(name) for name in requested or []]
    return list(dict.fromkeys([*names, *READ_ONLY_DENIED_TOOLS]))


def claude_session_id_from_stdout(stdout: Optional[str]) -> Optional[str]:
    """The provider ``session_id`` from ``--output-format json`` or ``stream-json`` stdout.

    For stream-json the final ``result`` event wins over the ``system`` init
    event, which carries the same id when the run completes.
    """
    text = "" if stdout is None else str(stdout)
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict):
        session_id = payload.get("session_id")
        return str(session_id) if session_id else None
    found: Optional[str] = None
    for raw in event_lines(text):
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or not event.get("session_id"):
            continue
        if event.get("type") == "result":
            return str(event["session_id"])
        if found is None and event.get("type") == "system":
            found = str(event["session_id"])
    return found


def is_event_stream(stdout: Optional[str]) -> bool:
    """True when ``stdout`` starts with an event of ``stream-json``."""
    lines = event_lines(str(stdout or "").strip())
    try:
        first = json.loads(lines[0]) if lines else None
    except ValueError:
        return False
    return isinstance(first, dict) and isinstance(first.get("type"), str)


def claude_result_event(stdout: Optional[str]) -> Optional[dict]:
    """The final ``result`` event from ``json`` or ``stream-json`` stdout."""
    text = "" if stdout is None else str(stdout)
    try:
        payload = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict):
        return payload
    found: Optional[dict] = None
    for raw in event_lines(text):
        line = raw.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "result":
            found = event
    return found


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_LAST_EPOCH_SECOND = 253402300799  # 9999-12-31 23:59:59 UTC, the last time datetime can hold


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:  # json.loads gives an int of any length
        return None
    return number if math.isfinite(number) else None


def claude_rate_limit_info(stdout: Optional[str]) -> Optional[dict]:
    """The plan account state from the last ``rate_limit_event`` of ``stream-json`` stdout, or None.

    On a plan sign-in Claude Code sends one each turn: the status of the
    account window (``allowed``, ``allowed_warning``, ``rejected``), its type
    (``five_hour``, ``seven_day``), its reset time and the used share. The
    record keeps only fields of the right type.
    """
    found: Optional[dict] = None
    for raw in event_lines(stdout):
        line = raw.strip()
        if not line.startswith("{") or "rate_limit_event" not in line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "rate_limit_event" \
                and isinstance(event.get("rate_limit_info"), dict):
            found = event["rate_limit_info"]
    if found is None:
        return None
    record: dict[str, Any] = {}
    if isinstance(found.get("status"), str):
        record["status"] = found["status"]
    window = found.get("rateLimitType")
    if isinstance(window, str):
        record["window"] = window
    resets_at = _number(found.get("resetsAt"))
    if resets_at is not None and 0 < resets_at <= _LAST_EPOCH_SECOND:
        record["resets_at"] = int(resets_at)
    windows = found.get("unifiedWindows")
    detail = windows.get(window) if isinstance(windows, dict) and isinstance(window, str) else None
    utilization = _number(detail.get("utilization")) if isinstance(detail, dict) else None
    if utilization is not None:
        record["utilization"] = utilization
    return record or None


def plan_limit_message(rate_limit: Optional[dict]) -> str:
    """The alert text for a run that the plan account window refused, or "" when it did not."""
    if not rate_limit or rate_limit.get("status") != "rejected":
        return ""
    window = rate_limit.get("window") or "usage"
    text = f"Claude plan limit reached ({window} window)."
    if rate_limit.get("resets_at"):
        when = _EPOCH + timedelta(seconds=rate_limit["resets_at"])
        text += f" It resets at {when.strftime('%Y-%m-%d %H:%M UTC')}."
    return text + (" Each Claude model on this sign-in shares the limit."
                   " After an account switch, run `claude auth login`.")


def _plan_hold_key(cwd: "Union[str, Path]") -> str:
    """The quota admission key of the Claude sign-in that workers run on.

    The plan window belongs to the account, so every model shares one key.
    The key holds a hash of the account file path and the account id, so an
    account switch (``claude auth login``) gets a new key and no old hold.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    path = Path(os.path.abspath(Path(cwd) / config_dir / ".claude.json")) if config_dir \
        else Path.home() / ".claude.json"
    account = ""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        found = data.get("oauthAccount", {}).get("accountUuid") if isinstance(data, dict) else None
        account = found if isinstance(found, str) else ""
    except (OSError, ValueError, AttributeError):
        pass
    scope = hashlib.sha256(f"{path}\0{account}".encode("utf-8")).hexdigest()[:16]
    return f"claude-code\x1f\x1fplan\x1f{scope}"


# The longest Claude plan window is the seven-day one. A stated reset beyond this
# bound is not a window of the plan (a stray or invalid value), so it starts no
# hold and an older hold with such a reset is ignored.
_PLAN_HOLD_MAX_AHEAD_SECONDS = 8 * 24 * 3600
# While a hold stands, one worker may start each interval to test it. A run that
# finished clears the hold, which no other path can do while all workers wait.
_PLAN_HOLD_PROBE_SECONDS = 600


def plan_hold_message(cwd: "Union[str, Path]", *, now: Optional[float] = None) -> str:
    """The refusal text while a failed run recorded a spent plan window, else ""."""
    from puppetmaster import rate_limit_state

    if not rate_limit_state.admission_enabled():
        return ""
    clock = time.time() if now is None else float(now)
    try:
        store = rate_limit_state.get_rate_limit_store()
        key = _plan_hold_key(cwd)
        record = store.get(key)
        reset = record.blocking_reset_at(now=clock) if record is not None else None
        if reset is None or reset - clock > _PLAN_HOLD_MAX_AHEAD_SECONDS:
            return ""
        # The first worker after each interval is the probe. Its claim moves the time of the
        # row, so a worker that read the same row at the same moment stays held.
        if clock - record.updated_at >= _PLAN_HOLD_PROBE_SECONDS and store.claim(
                key, seen_updated_at=record.updated_at, now=clock):
            return ""
    except Exception:
        return ""
    return plan_limit_message({"status": "rejected", "resets_at": int(reset)}) + (
        " No worker started. One worker tries again every"
        f" {_PLAN_HOLD_PROBE_SECONDS // 60} minutes. To start workers before the reset, set"
        " PUPPETMASTER_RATE_LIMIT_ADMISSION=0."
    )


def record_plan_window(
    cwd: "Union[str, Path]",
    rate_limit: Optional[dict],
    *,
    refused: bool,
    succeeded: bool,
    now: Optional[float] = None,
) -> None:
    """Record or clear the plan hold of the sign-in. Never raises.

    Only a run that the window refused, with a stated reset, starts a hold.
    A run that finished clears it: the sign-in works again (for example with
    overage on), even when the window still says ``rejected``.
    """
    from puppetmaster import rate_limit_state

    if not rate_limit_state.harvest_enabled():
        return
    reset = (rate_limit or {}).get("resets_at")
    clock = time.time() if now is None else float(now)
    try:
        store = rate_limit_state.get_rate_limit_store()
        key = _plan_hold_key(cwd)
        if refused and reset and reset - clock > _PLAN_HOLD_MAX_AHEAD_SECONDS:
            return
        if refused and reset:
            window = RateLimitWindow(kind="requests", limit=None, remaining=0, reset_at=float(reset))
        elif succeeded:
            prior = store.get(key)
            if prior is None or prior.blocking_reset_at(now=now) is None:
                return
            window = RateLimitWindow(kind="requests", limit=None, remaining=None, reset_at=None)
        else:
            return
        store.upsert(admission_key=key, provider="claude-code",
                     snapshot=RateLimitSnapshot(requests=window), now=now)
    except Exception:
        return


def build_claude_code_command(
    *,
    prompt: Optional[str] = None,
    executable: Union[str, list[str]] = "claude",
    model: object = None,
    output_format: str = "json",
    permission_mode: str = "acceptEdits",
    allowed_tools: object = None,
    disallowed_tools: object = None,
    extra_args: object = None,
    resume_session_id: Optional[str] = None,
    session_id: Optional[str] = None,
) -> list[str]:
    """Build the non-interactive ``claude --print`` argv.

    ``resume_session_id`` continues a prior session with ``--fork-session`` so
    the earlier session record stays intact and this attempt gets its own id.
    ``session_id`` names that id (or a cold run's id) up front. The CLI accepts
    ``--session-id`` with ``--resume`` only together with ``--fork-session``.
    ``stream-json`` with ``--print`` needs ``--verbose``.

    ``--print`` with no prompt positional makes the CLI read its prompt from
    stdin, which the caller supplies via
    ``CliInvocation.subprocess_kwargs['stdin_data']``. Keeping the prompt out of
    argv is what makes a large enriched prompt spawnable on Windows, where
    ``CreateProcess`` rejects any command line past 32767 characters with
    ``[WinError 206]``. ``prompt`` is accepted and ignored so this exported
    signature stays source-compatible.
    """
    command = command_parts(executable)
    command.extend(["--print", "--output-format", output_format])
    if output_format == "stream-json":
        command.append("--verbose")
    if resume_session_id:
        command.extend(["--resume", str(resume_session_id), "--fork-session"])
    if session_id:
        command.extend(["--session-id", str(session_id)])
    if model:
        command.extend(["--model", str(model)])
    if permission_mode:
        command.extend(["--permission-mode", permission_mode])
    if allowed_tools:
        command.extend(["--allowedTools", tool_list(allowed_tools)])
    if disallowed_tools:
        command.extend(["--disallowedTools", tool_list(disallowed_tools)])
    if extra_args:
        command.extend(command_parts(extra_args))
    return command


LEAN_PROFILE_ENV = "PUPPETMASTER_CLAUDE_LEAN"
LEAN_SETTING_SOURCES = "project,local"
_LEAN_OFF_WORDS = ("0", "false", "off", "no")


def claude_lean_enabled(payload: dict, env: "Optional[Any]" = None) -> bool:
    """True when a worker runs with the lean profile.

    ``payload.lean_profile`` wins, then ``PUPPETMASTER_CLAUDE_LEAN``. The text
    0, false, off or no in one of them turns the profile off. The default is on.
    """
    explicit = payload.get("lean_profile")
    if explicit is None:
        env = os.environ if env is None else env
        explicit = env.get(LEAN_PROFILE_ENV, "1")
    if isinstance(explicit, str):
        return explicit.strip().lower() not in _LEAN_OFF_WORDS
    return bool(explicit)


def claude_user_settings_file(
    env: "Optional[Any]" = None,
    home: Optional[Path] = None,
    cwd: "Optional[Union[str, Path]]" = None,
) -> Optional[Path]:
    """The user's Claude Code ``settings.json`` when it holds a JSON object.

    The path is absolute. A relative ``CLAUDE_CONFIG_DIR`` is read from
    ``cwd``, the directory of the worker, because the CLI of the worker reads
    it from there.
    """
    env = os.environ if env is None else env
    config_dir = env.get("CLAUDE_CONFIG_DIR")
    root = Path(config_dir) if config_dir else (home if home is not None else Path.home()) / ".claude"
    path = Path(os.path.abspath(Path(cwd or Path.cwd()) / root / "settings.json"))
    try:
        # utf-8-sig: an editor on Windows can save the file with a byte order
        # mark, and Claude Code reads such a file.
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return path if isinstance(data, dict) else None


def _flag_value(args: "list[str]", flag: str) -> Optional[str]:
    """The value of ``flag`` in ``args`` (both ``--f v`` and ``--f=v``), or None when absent."""
    for index, arg in enumerate(args):
        if arg == flag:
            return args[index + 1] if index + 1 < len(args) else ""
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1:]
    return None


def claude_lean_args(
    payload: dict,
    *,
    env: "Optional[Any]" = None,
    home: Optional[Path] = None,
) -> "list[str]":
    """CLI arguments of the lean worker profile, or ``[]`` when it is off.

    A worker gets the project, not the person. Claude Code loads the user's
    memory files (``CLAUDE.md``, ``rules/``), skills and MCP servers into each
    session by default. That context is for the pilot. On a measured machine
    it was 75,000 of 109,000 start tokens, and three MCP servers started for
    each worker.

    The profile loads the project and local setting sources only and no MCP
    server that the caller did not name. It passes the user's ``settings.json``
    with ``--settings``, so the environment block, the credential helpers, the
    permission rules and the hooks stay active. A value from that file then has
    priority over the same key in a project settings file.

    An argument that the caller gives in ``payload.extra_args`` wins: the
    profile adds no second ``--setting-sources`` or ``--settings``.
    """
    if not claude_lean_enabled(payload, env):
        return []
    given = command_parts(payload.get("extra_args") or [])
    args: list[str] = []
    sources = _flag_value(given, "--setting-sources")
    if sources is None:
        sources = LEAN_SETTING_SOURCES
        args.extend(["--setting-sources", sources])
    user_loaded = "user" in [name.strip() for name in sources.split(",")]
    if not user_loaded and _flag_value(given, "--settings") is None:
        settings = claude_user_settings_file(env, home, payload.get("cwd"))
        if settings is not None:
            args.extend(["--settings", str(settings)])
    if "--strict-mcp-config" not in given:
        args.append("--strict-mcp-config")
    return args


def _claude_permission_mode(payload: dict) -> str:
    if payload.get("permission_mode") is not None:
        return str(payload["permission_mode"])
    if payload.get("read_only") or payload.get("sandbox") == "read-only":
        return "plan"
    return "acceptEdits"


def _claude_write_capable(payload: dict) -> bool:
    return _claude_permission_mode(payload) != "plan"
