from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping, Optional, Union

from puppetmaster.codegraph import enrich_prompt_with_codegraph, inject_worker_cli_env
from puppetmaster.ports import apply_worktree_ports
from puppetmaster.failure import UNKNOWN, classify_codex_failure
from puppetmaster.models import Artifact, ArtifactType, Task
from puppetmaster.redaction import redact_secrets
from puppetmaster.usage import selected_token_usage
from puppetmaster.session_lease import SessionLease, acquire_codex_thread
from puppetmaster.worker_attribution import attribution_payload, codex_event_references, json_events
from puppetmaster.worker_resume import is_fork, resolved_resume, task_resume_record
from puppetmaster.worker_env import shell_secret_names, worker_env

from . import codex_rollout

from ._base import (
    is_on,
    wants_web,
    CliInvocation,
    CliWorkerAdapter,
    build_patch_payload,
    command_parts,
    diff_source_payload,
    make_patch_artifact,
    missing_cli_artifact,
    verification_artifact,
)
from ._git import git_snapshot
from ._facade import facade
from ._prompts import (
    prompt_with_memory,
    build_cli_implement_prompt,
    build_cli_review_prompt,
    structured_prompt_for_task,
    wants_review_contract,
    with_job_brief,
)
from ._streaming import (
    StreamedProcess,
    _STDOUT_HEAD_CHARS,
    _STDOUT_TAIL_CHARS,
    _redacted_tail,
    capture_subprocess_stdout,
)
from ._base import _should_emit_patch_artifact
from .cursor import (
    cursor_result_artifacts,
    implement_report_artifacts,
)

_CODEX_NPM_ENTRYPOINT = Path("node_modules") / "@openai" / "codex" / "bin" / "codex.js"


def _is_windows() -> bool:
    return os.name == "nt"


def _configured_codex_executable(task: Task) -> object:
    return task.payload.get("executable") or os.environ.get("CODEX_COMMAND") or "codex"


def _default_codex_command_base(resolved: str) -> Optional[list[str]]:
    """Resolve the default Codex command without a Windows batch intermediary.

    Global npm installs expose ``codex.CMD`` on Windows. Launching that shim
    inserts ``cmd.exe`` between Puppetmaster and the long-lived Node process,
    weakening signal, pipe, and timeout ownership. Resolve the package's real
    JavaScript entrypoint and invoke it with Node directly instead.
    """
    resolved_path = Path(resolved)
    if not _is_windows() or resolved_path.suffix.lower() not in {".cmd", ".bat"}:
        return [resolved]

    entrypoint = resolved_path.parent / _CODEX_NPM_ENTRYPOINT
    node = facade("resolve_command")("node")
    if node is None or not entrypoint.is_file():
        return None
    return [node, str(entrypoint)]


def _codex_command_base(task: Task, resolved: str) -> Optional[list[str]]:
    """Build the launch prefix while preserving explicit user commands."""
    executable = _configured_codex_executable(task)
    command = command_parts(executable)
    if task.payload.get("executable") or os.environ.get("CODEX_COMMAND"):
        return [resolved, *command[1:]]
    return _default_codex_command_base(resolved)


class CodexAdapter(CliWorkerAdapter):
    """Shells out to the official OpenAI Codex CLI (``codex exec --json``).

    Codex is the closest OpenAI-side analog to the Claude Code CLI: a
    coding-agent loop that reads a prompt, plans, calls tools (file edits,
    shell, search), and produces a final agent message. This adapter mirrors
    :class:`ClaudeCodeAdapter` for subprocess + git-snapshot + sidecar-spool
    semantics, and additionally parses Codex's structured JSONL event stream
    to extract real ``input_tokens`` / ``output_tokens`` from
    ``turn.completed.usage`` — telemetry the ``claude`` CLI does not surface.

    Default execution mode is non-interactive: ``--ephemeral``,
    ``--skip-git-repo-check``, ``approval_policy="never"``, sandbox
    ``workspace-write``. The agent runs in an isolated session, can edit
    files in ``cwd``, and never blocks on approval prompts. Callers can
    downgrade to ``--sandbox read-only`` for review-style tasks via
    ``payload.sandbox`` or opt in to
    ``--dangerously-bypass-approvals-and-sandbox`` for environments that are
    already externally sandboxed.
    """

    name = "codex"
    web_access = True
    default_timeout_seconds = 600

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return self._run_cli_lifecycle(task, goal, worker_id)

    def _resolve_cli_executable(self, task: Task) -> tuple[str, Optional[str]]:
        executable = _configured_codex_executable(task)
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
            "codex",
            executable_label,
            (
                "Codex CLI was not found. Install it with "
                "`npm install -g @openai/codex`, then `printenv "
                "OPENAI_API_KEY | codex login --with-api-key`, or "
                "set CODEX_COMMAND / payload.executable."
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
        base_prompt = task.payload.get("prompt") or task.instruction
        resume_record = task_resume_record(task.payload, "codex")
        resume = resolved_resume(resume_record, "codex")
        lease = None
        fork = resume is not None and is_fork(resume)
        if resume is not None and not fork:
            # A fork leaves its source thread as it was; only an in-place resume holds it.
            resume_record, lease = _lease_codex_thread(resume_record)
            resume = resolved_resume(resume_record, "codex")
        try:
            # A flow revisit: the thread already holds the original task, its contract,
            # write scope and criteria. Send only what changed.
            delta = str(task.payload["resume_prompt"]) if resume is not None and task.payload.get("resume_prompt") else ""
            sandbox = str(task.payload.get("sandbox")
                          or ("read-only" if is_on(task.payload.get("read_only")) else "workspace-write"))
            bypass = is_on(task.payload.get("dangerously_bypass_approvals_and_sandbox"))
            write_capable = sandbox != "read-only" or bypass
            review_mode = not write_capable and wants_review_contract(task.payload)
            disable_codegraph = is_on(task.payload.get("disable_codegraph"))
            if delta:
                task_prompt = delta
            elif write_capable:
                # A builder gets task-scoped CodeGraph context; the job-wide census
                # and goal brief only dilute it.
                task_prompt = with_job_brief(
                    build_cli_implement_prompt(task, prompt=base_prompt),
                    task,
                    shared_brief=disable_codegraph,
                )
            elif review_mode:
                task_prompt = with_job_brief(build_cli_review_prompt(task, prompt=base_prompt), task)
            else:
                task_prompt = with_job_brief(
                    structured_prompt_for_task(
                        task,
                        prompt=base_prompt,
                        final_message_note=True,
                    ),
                    task,
                )
            if resume is not None:
                # The resumed thread already holds memory, census and CodeGraph context.
                prompt, codegraph_used = task_prompt, False
            else:
                if not write_capable:
                    task_prompt = facade("with_repo_census")(task_prompt, cwd)
                prompt, codegraph_used = facade("enrich_prompt_with_codegraph")(
                    prompt_with_memory(task_prompt, task),
                    task_description=task.payload.get("codegraph_task") or task.instruction or goal,
                    cwd=cwd,
                    disabled=disable_codegraph,
                )
            executable = _configured_codex_executable(task)
            command_base = _codex_command_base(task, resolved)
            if command_base is None:
                if lease is not None:
                    lease.release()
                return self._missing_cli(task, worker_id, str(executable))
            # The command builders append to the list that command_parts returns.
            app_server_base = list(command_base)
            # Unpinned: the user's configured Codex model, else Codex's own default.
            model = str(task.payload.get("model") or _codex_home().configured_model())
            approval_policy = str(task.payload.get("approval_policy") or "never")
            ephemeral, ephemeral_source = worker_ephemeral(task.payload or {}, resumed=resume is not None)
            skip_git_repo_check = is_on(task.payload.get("skip_git_repo_check", True))
            if resume is not None:
                command = build_codex_resume_command(
                    executable=command_base,
                    session_id=str(resume["session_id"]),
                    fork=fork,
                    model=model,
                    sandbox=sandbox,
                    approval_policy=approval_policy,
                    skip_git_repo_check=skip_git_repo_check,
                    dangerously_bypass=bypass,
                    extra_args=[*shell_exclude_args(), *web_search_args(task.payload), *command_parts(task.payload.get("extra_args") or [])],
                )
            else:
                command = build_codex_exec_command(
                    executable=command_base,
                    model=model,
                    cwd=cwd,
                    sandbox=sandbox,
                    approval_policy=approval_policy,
                    ephemeral=ephemeral,
                    skip_git_repo_check=skip_git_repo_check,
                    dangerously_bypass=bypass,
                    extra_args=[*shell_exclude_args(), *web_search_args(task.payload), *command_parts(task.payload.get("extra_args") or [])],
                )
            return CliInvocation(
                command=command,
                sidecar_name="codex_exec",
                # The prompt travels on stdin, not argv — see build_codex_exec_command.
                subprocess_kwargs={"stdin_data": prompt},
                extras={
                    "prompt": prompt,
                    "command_base": app_server_base,
                    "codegraph_used": codegraph_used,
                    "model": model,
                    "sandbox": sandbox,
                    "approval_policy": approval_policy,
                    "bypass": bypass,
                    "ephemeral": ephemeral,
                    "ephemeral_source": ephemeral_source,
                    "resume": resume_record,
                    "resumed": resume is not None,
                    "fork": fork,
                    "session_lease": lease,
                    "write_capable": write_capable,
                    # Builders and verdict reviewers answer in free text, not findings JSON.
                    "report_mode": write_capable or review_mode,
                    "extra_dirty_message": (
                        " Or pass payload.sandbox='read-only' for review-only tasks. For focused edits "
                        "on a dirty tree (docs, tests), use puppetmaster_edit — it edits in place and "
                        "needs no clean tree."
                    ),
                },
            )
        except BaseException:
            # A failure after the lease (a bad payload) must not keep the thread locked.
            if lease is not None:
                lease.release()
            raise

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

    @staticmethod
    def _worker_home(prepared: CliInvocation) -> Optional[Path]:
        """The CODEX_HOME this run uses, or None for the inherited one (see codex_home)."""
        from puppetmaster import codex_home

        if not codex_home.enabled():
            return None
        resume = prepared.extras.get("resume") if prepared.extras.get("resumed") else None
        resuming = isinstance(resume, dict) and bool(resume.get("session_id"))
        if resuming:
            # A thread resumes in the home that holds it.
            found = codex_home.home_for_session(str(resume["session_id"]))
            home = found if found == codex_home.worker_home_root() else None
        else:
            try:
                home = codex_home.prepare()
            except Exception:
                # Best effort: any failure runs the worker in the user's own home.
                return None
        if home is not None and "exec" in prepared.command:
            try:
                codex_home.ensure_system_skills(home, prepared.command[:prepared.command.index("exec")])
            except Exception:
                pass  # Best effort: stock Codex still installs the bundle itself.
        if home is not None and (not resuming or prepared.extras.get("fork")) \
                and prepared.command[-2:] == list(STDIN_PROMPT):
            # Bounded workers never fork subagents, and must not accrue memories.
            prepared.command = [*prepared.command[:-2], "--disable", "memories",
                                "--disable", "multi_agent", *STDIN_PROMPT]
        return home

    def _invoke_cli(
        self,
        task: Task,
        prepared: CliInvocation,
        cwd: Path,
        timeout_seconds: int,
    ) -> StreamedProcess:
        host = _host_for(task, prepared)
        if host is not None:
            from puppetmaster.invocation import check_external_dispatch

            check_external_dispatch()
            hosted = self._invoke_host(task, prepared, cwd, timeout_seconds, host)
            if hosted is not None:
                return hosted
        if prepared.extras.get("resumed") or not bool((task.payload or {}).get("native_steer")):
            home = self._worker_home(prepared)
            from puppetmaster import codex_home

            if home is not None:
                env = dict(prepared.env) if prepared.env is not None else inject_worker_cli_env(
                    apply_worktree_ports(os.environ.copy(), cwd))
                env["CODEX_HOME"] = str(home)
                prepared.env = env
            rollout_home = home if home is not None else codex_home.user_home(prepared.env)
            resume_record = prepared.extras.get("resume") if prepared.extras.get("resumed") else None
            baseline = _rollout_baseline(rollout_home, resume_record)
            try:
                result = super()._invoke_cli(task, prepared, cwd, timeout_seconds)
            finally:
                if home is not None and home == codex_home.worker_home_root():
                    codex_home.sync_back()
            result.attempt_usage = _rollout_attempt_usage(
                rollout_home, resume_record, baseline, result.stdout)
            return result
        from puppetmaster.cancellation import JobCancelled, is_cancelled
        from puppetmaster.invocation import check_external_dispatch

        check_external_dispatch()
        try:
            return self._invoke_app_server(task, prepared, cwd, timeout_seconds,
                                           cancelled=lambda: is_cancelled(task.job_id))
        except JobCancelled:
            raise
        except Exception:
            return super()._invoke_cli(task, prepared, cwd, timeout_seconds)

    def _invoke_host(self, task: Task, prepared: CliInvocation, cwd: Path,
                     timeout_seconds: int, host: dict) -> Optional[StreamedProcess]:
        """Run the turn as a thread on the flow's shared host (see codex_host).

        Returns None when the host fails before the turn starts: the caller
        then runs ``codex exec``. The turn is reported as ``codex exec --json``
        events, with the file changes and commands Codex made.
        """
        from puppetmaster.adapters.codex_session import run_host_turn
        from puppetmaster.adapters.codex_ws import HostSocket
        from puppetmaster.cancellation import JobCancelled, is_cancelled
        from puppetmaster.fs_permissions import mkdir_private, write_private_text
        from puppetmaster.invocation import current_attempt
        from puppetmaster.swarm_reasoning import caller_pinned_effort
        from ._streaming import _resolve_sidecar_state_dir, _write_dispatch_receipt, capture_dir

        config = _host_config([*web_search_args(task.payload), *command_parts(task.payload.get("extra_args") or [])])
        prompt = str(prepared.extras.get("prompt") or task.instruction or "")
        env = prepared.env
        if env is None:
            env = inject_worker_cli_env(apply_worktree_ports(os.environ.copy(), cwd))
        env, env_withheld = worker_env(env, "codex")
        config["shell_environment_policy"] = _host_shell_policy(env)
        resume_record = prepared.extras.get("resume") if prepared.extras.get("resumed") else None
        session_id = _resumed_session_id(resume_record)
        home = Path(host["home"]) if host.get("home") else _codex_home().user_home(env)
        baseline = _rollout_baseline(home, resume_record)
        state_dir = _resolve_sidecar_state_dir()
        log_dir = capture_dir(state_dir, task) if state_dir is not None else None
        log_path = None
        if log_dir is not None:
            mkdir_private(log_dir)
            log_path = log_dir / "codex_host.log"
        receipt = _write_dispatch_receipt(
            log_dir, task=task, sidecar_name="codex_host",
            command=["codex-host", str(host.get("socket")), "resume" if session_id else "start"],
            cwd=str(cwd), env=env, stdin_data=prompt, pid=int(host["pid"]), env_withheld=env_withheld)
        budget = task.payload.get("max_output_bytes")
        requested_at = time.time()
        result = run_host_turn(
            lambda: HostSocket(str(host["socket"]), timeout=10.0),
            cwd, prompt,
            model=str(prepared.extras.get("model") or "") or None,
            sandbox=str(prepared.extras.get("sandbox") or "workspace-write"),
            approval_policy=str(prepared.extras.get("approval_policy") or "never"),
            config=config,
            effort=caller_pinned_effort(task.payload),
            ephemeral=bool(prepared.extras.get("ephemeral", True)),
            resume_thread=session_id,
            timeout=float(timeout_seconds),
            cancellation_check=lambda: is_cancelled(task.job_id),
            protocol_log_path=log_path,
            max_output_bytes=budget if isinstance(budget, int) and not isinstance(budget, bool) and budget > 0 else None,
        )
        if result.thread_id is None and result.status == "failed":
            return None
        if log_dir is not None:
            # Lab observation: host start, this request and its own turn start.
            write_private_text(log_dir / "codex_host_turn.json", json.dumps({
                "host_pid": host.get("pid"), "host_started_at": host.get("started_at"),
                "host_ready_at": host.get("ready_at"), "requested_at": requested_at,
                "thread_started_at": result.thread_started_at,
                "turn_started_at": result.turn_started_at, "finished_at": time.time(),
                "thread_id": result.thread_id, "resumed": session_id is not None,
                "status": result.status}), lock=False)
        if result.status == "cancelled":
            raise JobCancelled(task.job_id)
        stdout = _app_server_events(result)
        usage = None
        if session_id is not None or not prepared.extras.get("ephemeral", True):
            usage = _rollout_attempt_usage(home, resume_record, baseline, stdout)
        if usage is None and session_id is None:
            usage = _app_server_attempt_usage(result)
        output_limit = result.status == "output_limit"
        return StreamedProcess(
            returncode=0 if result.status == "completed" else 1,
            stdout=stdout,
            stderr=result.error or "",
            timed_out=result.status == "timeout" or output_limit,
            live_log_path=str(log_path) if log_path is not None else None,
            spawn_error=None,
            output_limit_hit=output_limit,
            attempt_id=current_attempt(task),
            dispatch_receipt=receipt,
            attempt_usage=usage,
            env_withheld=env_withheld,
        )

    def _invoke_app_server(self, task: Task, prepared: CliInvocation, cwd: Path,
                           timeout_seconds: int, cancelled) -> StreamedProcess:
        """Run the native_steer turn and report it as a ``codex exec --json`` stream."""
        from puppetmaster.adapters.codex_session import run_codex_session
        from puppetmaster.cancellation import JobCancelled
        from puppetmaster.state import resolve_state_dir
        from puppetmaster.steering import native_steer_items
        from puppetmaster.store_factory import create_store
        from puppetmaster.swarm_reasoning import caller_pinned_effort
        from puppetmaster.fs_permissions import mkdir_private
        from puppetmaster.invocation import current_attempt
        from ._streaming import _resolve_sidecar_state_dir, _write_dispatch_receipt, capture_dir

        store = create_store("sqlite", resolve_state_dir())
        pending = lambda: native_steer_items(store, task)
        prompt = str(prepared.extras.get("prompt") or task.instruction or "")
        env = prepared.env
        if env is None:
            env = inject_worker_cli_env(apply_worktree_ports(os.environ.copy(), cwd))
        env, env_withheld = worker_env(env, "codex")
        state_dir = _resolve_sidecar_state_dir()
        log_dir = capture_dir(state_dir, task) if state_dir is not None else None
        log_path = None
        if log_dir is not None:
            mkdir_private(log_dir)
            log_path = log_dir / "codex_app_server.log"
        receipt: dict = {}

        def spawned(command: list, child_env: dict, pid: int) -> None:
            receipt["path"] = _write_dispatch_receipt(
                log_dir, task=task, sidecar_name="codex_app_server", command=command,
                cwd=str(cwd), env=child_env, stdin_data=prompt, pid=pid, env_withheld=env_withheld)

        budget = task.payload.get("max_output_bytes")
        excluded = shell_exclude()
        result = run_codex_session(
            command_prefix=prepared.extras.get("command_base") or prepared.command[:1],
            cwd=cwd,
            prompt=prompt,
            model=str(prepared.extras.get("model") or _codex_home().configured_model()) or None,
            sandbox=str(prepared.extras.get("sandbox") or "workspace-write"),
            approval_policy=str(prepared.extras.get("approval_policy") or "never"),
            effort=caller_pinned_effort(task.payload),
            ephemeral=bool(prepared.extras.get("ephemeral", True)),
            timeout=float(timeout_seconds),
            env=env,
            config={
                **({"shell_environment_policy.exclude": excluded} if excluded else {}),
                **_host_config(web_search_args(task.payload)),
                **(_host_config(task.payload.get("extra_args")) or {}),
            } or None,
            cancellation_check=cancelled,
            pending_steering=pending,
            protocol_log_path=log_path,
            max_output_bytes=budget if isinstance(budget, int) and not isinstance(budget, bool) and budget > 0 else None,
            on_spawn=spawned,
        )
        if result.status == "cancelled":
            raise JobCancelled(task.job_id)
        output_limit = result.status == "output_limit"
        return StreamedProcess(
            returncode=0 if result.status == "completed" else 1,
            stdout=_app_server_events(result),
            stderr=result.error or "",
            timed_out=result.status == "timeout" or output_limit,
            live_log_path=str(log_path) if log_path is not None else None,
            spawn_error=None if result.status != "failed" or result.messages else result.error,
            output_limit_hit=output_limit,
            attempt_id=current_attempt(task),
            dispatch_receipt=receipt.get("path"),
            attempt_usage=_app_server_attempt_usage(result),
            env_withheld=env_withheld,
        )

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
        model = str(prepared.extras.get("model") or "codex-default")
        sandbox = str(prepared.extras.get("sandbox") or "workspace-write")
        approval_policy = str(prepared.extras.get("approval_policy") or "never")
        bypass = bool(prepared.extras.get("bypass"))
        ephemeral = bool(prepared.extras.get("ephemeral", True))
        ephemeral_source = str(prepared.extras.get("ephemeral_source") or "default")
        codegraph_used = bool(prepared.extras.get("codegraph_used"))
        write_capable = bool(prepared.extras.get("write_capable", True))
        report_mode = bool(prepared.extras.get("report_mode", write_capable))
        resume_record = prepared.extras.get("resume")
        resume_fields = {"resume": resume_record} if resume_record else {}
        resumed = bool(prepared.extras.get("resumed"))
        # A fork reports its own new thread, never the one it copied.
        expected_thread = resume_record if resumed and not prepared.extras.get("fork") else None
        timeout_seconds = self.timeout_for(task)
        cwd = Path(task.payload.get("cwd") or ".").resolve()

        events = parse_codex_events(completed.stdout)
        # Codex names the files it edited and the commands it ran, so the
        # write_scope gate can tell this run's writes from a concurrent
        # writer's in a shared checkout.
        attribution = attribution_payload(codex_event_references(events, cwd), before)

        if completed.timed_out:
            stdout = completed.stdout
            stderr = completed.stderr
            # A persisted thread survives the timeout; record it so a follow-up
            # can resume it. The resolver still checks the session is on disk.
            timeout_thread_id = observed_thread_id(events, expected_thread)
            stdout_capture = capture_subprocess_stdout(
                text=stdout,
                task=task,
                sidecar_name="codex_stdout_timeout",
                tail_chars=12000,
            )
            stderr_capture = capture_subprocess_stdout(
                text=stderr,
                task=task,
                sidecar_name="codex_stderr_timeout",
            )
            artifacts: list[Artifact] = [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="codex",
                    check=task.instruction,
                    result="failed",
                    confidence=0.6,
                    evidence=["adapter:codex", "timeout"] + (["context:resumed"] if resumed else []),
                    payload={
                        "failure": "timeout",
                        "returncode": None,
                        "write_capable": write_capable,
                        **resume_fields,
                        "ephemeral": ephemeral,
                        "ephemeral_source": ephemeral_source,
                        "thread_id": timeout_thread_id,
                        "model": model,
                        "sandbox": sandbox,
                        "approval_policy": approval_policy,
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
                        evidence=["adapter:codex", f"base:{before['sha']}", "timeout"],
                        payload=build_patch_payload(
                            task=task,
                            before=before,
                            after=after,
                            status="failed",
                            change="Codex modified repository files before timing out.",
                            sidecar_name="codex_implement_timeout",
                        ),
                    )
                )
            return artifacts

        usage = next(
            (
                ev.get("usage", {})
                for ev in reversed(events)
                if ev.get("type") == "turn.completed" and isinstance(ev.get("usage"), dict)
            ),
            {},
        )
        accounting = _attempt_accounting(getattr(completed, "attempt_usage", None), usage, resumed)
        counts = accounting.pop("usage")
        tokens_in = counts["input_tokens"]
        tokens_out = counts["output_tokens"]

        last_message = last_codex_agent_message(events)
        turn_failed = any(ev.get("type") == "turn.failed" for ev in events)
        turn_failure_message = next(
            (
                str((ev.get("error") or {}).get("message") or "")
                for ev in events
                if ev.get("type") == "turn.failed"
            ),
            "",
        )
        thread_id = observed_thread_id(events, expected_thread)

        stdout_capture = capture_subprocess_stdout(
            text=completed.stdout,
            task=task,
            sidecar_name="codex_events",
            tail_chars=12000,
        )
        stderr_capture = capture_subprocess_stdout(
            text=completed.stderr,
            task=task,
            sidecar_name="codex_stderr",
        )
        last_message_capture = capture_subprocess_stdout(
            text=last_message,
            task=task,
            sidecar_name="codex_last_message",
        )

        parsed_artifacts = cursor_result_artifacts(task, worker_id, last_message, adapter="codex")
        process_failed = completed.returncode != 0 or turn_failed
        failure = classify_codex_failure(
            completed.stderr + "\n" + codex_diagnostic_text(completed.stdout, events)
            + "\n" + turn_failure_message
        ) if process_failed else None
        if turn_failed and failure == UNKNOWN:
            failure = "codex_turn_failed"
        # For a build worker a bare terminal verdict is not a report; its
        # free-text report must still become an artifact.
        report_artifacts = [
            artifact for artifact in parsed_artifacts
            if not report_mode or (artifact.payload or {}).get("kind") != "worker_verdict"
        ]
        unstructured = not process_failed and not report_artifacts and bool(last_message.strip())
        degraded = unstructured and not report_mode

        verification = verification_artifact(
            task=task,
            worker_id=worker_id,
            adapter="codex",
            check=task.instruction,
            result=(
                "failed"
                if process_failed
                else "degraded"
                if degraded
                else "passed"
            ),
            confidence=(
                0.55 if process_failed else 0.65 if degraded else 0.9
            ),
            evidence=(
                [
                    "adapter:codex",
                    f"model:{model}",
                    f"sandbox:{sandbox}",
                    f"approval_policy:{approval_policy}",
                ]
                + (["context:codegraph"] if codegraph_used else [])
                + (["context:resumed"] if resumed else [])
                + (["bypass:dangerously-bypass-approvals-and-sandbox"] if bypass else [])
            ),
            payload={
                "returncode": completed.returncode,
                "write_capable": write_capable,
                "model": model,
                "sandbox": sandbox,
                "approval_policy": approval_policy,
                "ephemeral": ephemeral,
                "ephemeral_source": ephemeral_source,
                "thread_id": thread_id,
                **resume_fields,
                "stdout": _redacted_tail(completed.stdout, _STDOUT_TAIL_CHARS),
                "stderr": _redacted_tail(completed.stderr, _STDOUT_TAIL_CHARS),
                "stdout_capture": stdout_capture,
                "stderr_capture": stderr_capture,
                "live_log": completed.live_log_path,
                "attempt_id": getattr(completed, "attempt_id", None),
                "dispatch_receipt": getattr(completed, "dispatch_receipt", None),
                "last_message": _redacted_tail(last_message, _STDOUT_TAIL_CHARS),
                "last_message_capture": last_message_capture,
                **selected_token_usage(_selected_input(counts, usage, accounting)),
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "tokens_total": None if tokens_in is None or tokens_out is None else tokens_in + tokens_out,
                "cached_input_tokens": counts["cached_input_tokens"],
                "cache_write_input_tokens": counts["cache_write_input_tokens"],
                "reasoning_output_tokens": counts["reasoning_output_tokens"],
                **accounting,
                "turn_failed": turn_failed,
                "turn_failure_message": turn_failure_message,
                "cwd": str(cwd),
                "base_sha": before["sha"],
                "head_sha": after["sha"],
                "changed_files": after["changed_files"],
                "untracked_files": after["untracked_files"],
                **diff_source_payload(before, after),
                **attribution,
                "failure": failure,
            },
        )
        artifacts: list[Artifact] = [verification]
        if unstructured and report_mode:
            # implement_report_artifacts re-parses the verdict itself.
            parsed_artifacts = []
            artifacts.extend(
                implement_report_artifacts(task, worker_id, last_message, adapter="codex")
            )
        elif degraded:
            artifacts.append(
                Artifact(
                    job_id=task.job_id,
                    task_id=task.id,
                    type=ArtifactType.RISK,
                    created_by=worker_id,
                    confidence=0.85,
                    evidence=["adapter:codex", "result:empty-or-unstructured"],
                    payload={
                        "risk": "Codex call completed without structured Puppetmaster findings.",
                        "mitigation": (
                            "Treat this swarm as degraded; rerun with a stricter prompt or "
                            "inspect the repo directly before implementation."
                        ),
                        "stdout_excerpt": (redact_secrets(last_message) or "")[:_STDOUT_HEAD_CHARS],
                        "last_message_capture": last_message_capture,
                    },
                )
            )
        artifacts.extend(parsed_artifacts)
        if _should_emit_patch_artifact(before, after):
            artifacts.append(
                make_patch_artifact(
                    task,
                    worker_id,
                    before,
                    after,
                    adapter="codex",
                    status="applied" if not process_failed else "failed",
                    change="Codex modified repository files.",
                    sidecar_name="codex_implement",
                )
            )
        return artifacts


# The stdin prompt positional. ``--`` ends option parsing first: ``--image``
# is variadic and would otherwise take the bare ``-`` as another image path.
STDIN_PROMPT = ("--", "-")


def _attempt_accounting(attempt: object, sdk_usage: dict, resumed: bool) -> dict:
    """This attempt's counters plus where they came from.

    The SDK's ``turn.completed`` usage is kept beside them under ``sdk_*`` and
    labeled with its own scope; it is never added to or subtracted from the
    attempt counters.
    """
    sdk = {field: codex_rollout.count(sdk_usage.get(field)) for field in codex_rollout.FIELDS}
    if isinstance(attempt, dict):
        out = {key: value for key, value in attempt.items()}
        out["usage"] = dict(attempt.get("usage") or {})
        out.setdefault("usage_unlinked_reason", None)
    elif not resumed:
        out = {
            "usage_scope": "attempt",
            "usage_provenance": "sdk_turn_completed" if sdk_usage else None,
            "usage_unlinked_reason": None if sdk_usage else "sdk_usage_missing",
            "rollout_turn_id": None,
            "rollout_request_count": None,
            "usage": dict(sdk),
            "usage_partial_fields": sorted(f for f, v in sdk.items() if v is None),
            "usage_disputed_fields": [],
            "usage_conflicts": [],
        }
    else:
        out = codex_rollout.unlinked("rollout_not_read")
    out["sdk_usage_scope"] = "session_cumulative" if resumed else "attempt"
    out.update({"sdk_" + field: value for field, value in sdk.items()})
    return out


def _app_server_events(result: Any) -> str:
    """An app-server session as ``codex exec --json`` events.

    The finalizer then reads the thread id, the last agent message and a
    failure the same way for both paths. Agent text stays inside ``item.*``
    events, so failure classification never reads the transcript.
    """
    events: list[dict] = []
    if result.thread_id:
        events.append({"type": "thread.started", "thread_id": result.thread_id})
    events.append({"type": "turn.started"})
    events.extend({"type": "item.completed", "item": item} for item in getattr(result, "items", ()))
    events.extend({"type": "item.completed", "item": {"type": "agent_message", "text": text}}
                  for text in result.messages)
    if result.status == "failed":
        events.append({"type": "turn.failed", "error": {"message": result.error or ""}})
    elif result.status == "completed":
        events.append({"type": "turn.completed"})
    return "\n".join(json.dumps(event) for event in events) + "\n"


def _host_for(task: Task, prepared: CliInvocation) -> Optional[dict]:
    """The flow's live shared host when this run can be a thread on it, else None.

    A fork, a native-steer run, a bypass run, extra arguments other than
    ``-c key=value`` and a thread held in another home run ``codex exec``.
    """
    from puppetmaster import codex_host

    host = codex_host.current()
    if host is None or prepared.extras.get("fork") or prepared.extras.get("bypass") \
            or (task.payload or {}).get("executable"):
        return None
    if bool((task.payload or {}).get("native_steer")) or _host_config(task.payload.get("extra_args")) is None:
        return None
    resume = prepared.extras.get("resume") if prepared.extras.get("resumed") else None
    session_id = _resumed_session_id(resume)
    if session_id is not None:
        home = _codex_home().home_for_session(session_id)
        if home is None or str(home) != str(host.get("home")):
            return None
    return host


def _host_config(extra_args: object) -> Optional[dict]:
    """``-c key=value`` arguments as a thread config, or None for any other argument."""
    parts = command_parts(extra_args) if extra_args else []
    config: dict = {}
    index = 0
    while index < len(parts):
        if parts[index] != "-c" or index + 1 >= len(parts) or "=" not in parts[index + 1]:
            return None
        key, raw = parts[index + 1].split("=", 1)
        raw = raw.strip()
        try:
            value: Any = json.loads(raw) if raw not in ("NaN", "Infinity", "-Infinity") else raw
        except ValueError:
            if raw[:1] in ("[", "{"):
                return None  # A TOML list or table that is no JSON: ``codex exec`` reads it.
            value = raw.strip("'")
        config[key.strip()] = value
        index += 2
    return config


def _host_shell_policy(env: Mapping[str, str]) -> dict:
    """The thread shell environment: this worker's env where it differs from the host's."""
    host_env, _ = worker_env(inject_worker_cli_env(os.environ.copy()), "codex")
    changed = {key: value for key, value in env.items() if host_env.get(key) != value}
    policy: dict = {"inherit": "all", "set": changed}
    dropped = sorted(set(key for key in host_env if key not in env) | set(shell_exclude()))
    if dropped:
        policy["exclude"] = dropped
    return policy


def shell_exclude(env: Optional[Mapping[str, str]] = None) -> list:
    """The ``shell_environment_policy.exclude`` for a worker thread: the user's own list
    and each secret-named variable of the env (see worker_env.shell_secret_names).

    Codex applies it to its shell snapshot too, so a secret that ``~/.zshrc``
    exports again stays out of a model-written command. Empty when both are empty.
    """
    env = os.environ if env is None else env
    names = set(shell_secret_names(env))
    try:
        text = (_codex_home().user_home(env) / "config.toml").read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        text = ""
    table = _codex_home().table_keys(text, ["shell_environment_policy"]) or {}
    names.update(_codex_home().array_strings(table.get("exclude") or ""))
    return sorted(names)


def web_search_args(payload: Mapping[str, Any]) -> list:
    """The option that lets ``codex exec`` search the live web; ``--search`` exists only without ``exec``."""
    return ["-c", 'web_search="live"'] if wants_web(payload) else []


def shell_exclude_args(env: Optional[Mapping[str, str]] = None) -> list:
    """``-c shell_environment_policy.exclude=[...]`` for ``codex exec``, or [] when there is none."""
    names = shell_exclude(env)
    # A JSON string is a TOML basic string, except for a surrogate pair escape
    # (ensure_ascii=False keeps the character) and a raw DEL (escaped here).
    value = json.dumps(names, ensure_ascii=False).replace("\x7f", "\\u007f")
    return ["-c", "shell_environment_policy.exclude=" + value] if names else []


def _app_server_attempt_usage(result: Any) -> Optional[dict]:
    """The app-server's token counts as attempt usage, or None when it sent none.

    native_steer runs only cold, so the thread total is this attempt's own.
    """
    usage = {field: None for field in codex_rollout.FIELDS}
    usage.update(input_tokens=result.input_tokens, output_tokens=result.output_tokens,
                 cached_input_tokens=result.cached_input_tokens)
    if all(value is None for value in usage.values()):
        return None
    return {
        "usage_scope": "attempt",
        "usage_provenance": "app_server_token_usage",
        "usage_unlinked_reason": None,
        "rollout_turn_id": None,
        "rollout_request_count": None,
        "usage": usage,
        "usage_partial_fields": sorted(field for field, value in usage.items() if value is None),
        "usage_disputed_fields": [],
        "usage_conflicts": [],
    }


def _selected_input(counts: dict, sdk_usage: dict, accounting: dict) -> dict:
    """Presence-preserving input/output counts; an estimate flag only rides SDK counts."""
    selected = {k: counts[k] for k in ("input_tokens", "output_tokens") if counts[k] is not None}
    if accounting.get("usage_provenance") == "sdk_turn_completed" and "tokens_estimated" in sdk_usage:
        selected["tokens_estimated"] = sdk_usage["tokens_estimated"]
    return selected


def _resumed_session_id(resume_record: object) -> Optional[str]:
    sid = resume_record.get("session_id") if isinstance(resume_record, dict) else None
    return str(sid) if sid else None


def _rollout_baseline(home: Path, resume_record: object) -> Optional[frozenset]:
    """Turn ids already in the resumed session's rollout before this attempt."""
    sid = _resumed_session_id(resume_record)
    if sid is None:
        return None
    try:
        return codex_rollout.turn_ids(codex_rollout.rollout_path(home, sid))
    except Exception:
        return None


def _rollout_attempt_usage(
    home: Path, resume_record: object, baseline: Optional[frozenset], stdout: str,
) -> Optional[dict]:
    """This attempt's usage from its rollout records, or None to keep the SDK's.

    A resumed run always answers (linked or NULL with a reason): its
    ``turn.completed`` usage is session-cumulative. A cold run's SDK usage is
    already attempt-local, so it is replaced only by a linked rollout sum.
    """
    sid = _resumed_session_id(resume_record)
    try:
        if sid is not None and is_fork(resume_record):
            # The fork's rollout copies the source's turns; its own is the new one.
            path = codex_rollout.rollout_path(home, observed_thread_id(parse_codex_events(stdout or "")))
            if path is None:
                return codex_rollout.unlinked("fork_rollout_not_found")
            return codex_rollout.attempt_usage(path, baseline or frozenset())
        if sid is not None:
            return codex_rollout.attempt_usage(
                codex_rollout.rollout_path(home, sid), baseline or frozenset())
        thread_id = observed_thread_id(parse_codex_events(stdout or ""))
        path = codex_rollout.rollout_path(home, thread_id)
        if path is None:
            return None
        found = codex_rollout.attempt_usage(path, frozenset())
        return found if found.get("usage_scope") == "attempt" else None
    except Exception:
        # Best effort: accounting never fails a worker run.
        return codex_rollout.unlinked("rollout_unreadable") if sid is not None else None


def observed_thread_id(events: list[dict], resume: object = None) -> Optional[str]:
    """The one thread this run started, or None when missing or ambiguous.

    Several distinct ``thread.started`` ids, or a resumed run reporting a thread
    other than the one it resumed, record nothing rather than a guess.
    """
    ids = {str(ev["thread_id"]) for ev in events
           if ev.get("type") == "thread.started" and ev.get("thread_id")}
    if len(ids) != 1:
        return None
    thread_id = ids.pop()
    expected = resume.get("session_id") if isinstance(resume, dict) else None
    if expected and str(expected) != thread_id:
        return None
    return thread_id


CODEX_EPHEMERAL_ENV = "PUPPETMASTER_CODEX_EPHEMERAL"


def worker_ephemeral(payload: Mapping[str, Any], *, resumed: bool,
                     env: Optional[Mapping[str, str]] = None) -> tuple[bool, str]:
    """Whether a Codex worker runs ``--ephemeral``, and the source of that choice.

    The first rule that applies wins:

    1. ``resume``: a resumed thread stays resumable, so never ephemeral.
    2. ``payload``: an explicit ``ephemeral`` from the caller, or from the
       defaults of the selected registry model.
    3. ``review_loop``: a review-loop task keeps its thread for a repair.
    4. ``operator_default``: ``PUPPETMASTER_CODEX_EPHEMERAL`` (``0`` or ``1``).
       It covers unpinned starts, which get no registry defaults.
    5. ``default``: ephemeral.
    """
    if resumed:
        return False, "resume"
    if payload.get("ephemeral") is not None:
        return is_on(payload["ephemeral"]), "payload"
    if is_on(payload.get("review_loop")):
        return False, "review_loop"
    raw = ((os.environ if env is None else env).get(CODEX_EPHEMERAL_ENV) or "").strip().lower()
    if raw in ("0", "false", "no", "off"):
        return False, "operator_default"
    if raw in ("1", "true", "yes", "on"):
        return True, "operator_default"
    if raw:
        raise ValueError(f"{CODEX_EPHEMERAL_ENV} must be 0 or 1, not {raw!r}")
    return True, "default"


def build_codex_exec_command(
    *,
    executable: Union[str, list[str]] = "codex",
    prompt: Optional[str] = None,
    model: Optional[str] = None,
    cwd: Optional[Path] = None,
    sandbox: str = "workspace-write",
    approval_policy: str = "never",
    ephemeral: bool = True,
    skip_git_repo_check: bool = True,
    dangerously_bypass: bool = False,
    extra_args: object = None,
) -> list[str]:
    """Build the non-interactive ``codex exec`` argv.

    The prompt is **not** part of the command: the trailing ``-`` positional
    tells ``codex exec`` to read its instructions from stdin, and the caller
    feeds them through ``CliInvocation.subprocess_kwargs['stdin_data']``. An
    enriched Puppetmaster prompt routinely runs past Windows' 32767-character
    ``CreateProcess`` command-line cap, which fails the spawn outright with
    ``[WinError 206]``; stdin has no such limit. ``prompt`` is accepted and
    ignored so this exported signature stays source-compatible.
    """
    command = command_parts(executable)
    command.append("exec")
    command.extend(["--json"])
    command.extend(["-c", f'approval_policy="{approval_policy}"'])
    if sandbox:
        command.extend(["--sandbox", sandbox])
    if dangerously_bypass:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    if ephemeral:
        command.append("--ephemeral")
    if skip_git_repo_check:
        command.append("--skip-git-repo-check")
    if cwd is not None:
        command.extend(["-C", str(cwd)])
    if model:
        command.extend(["-m", str(model)])
    if extra_args:
        command.extend(command_parts(extra_args))
    # Read the prompt from stdin. Never pass a prompt positional as well: codex
    # then appends the piped text as a separate `<stdin>` block instead of
    # treating it as the instruction.
    command.extend(STDIN_PROMPT)
    return command


def build_codex_resume_command(
    *,
    executable: Union[str, list[str]] = "codex",
    session_id: str,
    fork: bool = False,
    model: Optional[str] = None,
    sandbox: str = "workspace-write",
    approval_policy: str = "never",
    skip_git_repo_check: bool = True,
    dangerously_bypass: bool = False,
    extra_args: object = None,
) -> list[str]:
    """Build the ``codex exec resume <thread_id>`` argv.

    ``exec resume`` rejects ``--sandbox`` and ``-C``: the sandbox travels as a
    ``-c sandbox_mode`` override and cwd comes from the subprocess. It never
    takes ``--ephemeral``, so the resumed thread stays resumable for the next
    revision. The prompt is read from stdin via the trailing ``-- -``.
    ``fork`` builds ``codex exec fork <thread_id>`` (same options): a new
    thread that starts from a copy of the source, which stays as it was.
    """
    command = command_parts(executable)
    command.extend(["exec", "fork" if fork else "resume", str(session_id), "--json"])
    command.extend(["-c", f'approval_policy="{approval_policy}"'])
    if sandbox:
        command.extend(["-c", f'sandbox_mode="{sandbox}"'])
    if dangerously_bypass:
        command.append("--dangerously-bypass-approvals-and-sandbox")
    if skip_git_repo_check:
        command.append("--skip-git-repo-check")
    if model:
        command.extend(["-m", str(model)])
    if extra_args:
        command.extend(command_parts(extra_args))
    command.extend(STDIN_PROMPT)
    return command


def parse_codex_events(stdout: str) -> list[dict[str, Any]]:
    """Parse Codex's ``--json`` event stream from captured stdout.

    Codex CLI mixes a couple of human-readable banner lines into the stream
    on non-TTY stdin (notably "Reading additional input from stdin..." and
    occasional ``ERROR``-tagged warnings from the websocket layer). Skip
    anything that does not start with ``{`` and tolerate JSON decode
    failures so a single malformed line never loses the whole turn.
    """
    return json_events(stdout)


def codex_diagnostic_text(stdout: str, events: list[dict[str, Any]]) -> str:
    """The parts of a ``--json`` stdout that diagnose a failure.

    Non-JSON lines (CLI banners and errors) and ``error`` event messages.
    ``item.*`` events are the worker's own transcript: an edit to a login
    module is not a logout.
    """
    lines = [raw for raw in (stdout or "").splitlines() if not raw.strip().startswith("{")]
    lines.extend(str(ev.get("message") or "") for ev in events if ev.get("type") == "error")
    return "\n".join(lines)


def last_codex_agent_message(events: list[dict[str, Any]]) -> str:
    """Return the final turn's most recent ``item.completed`` ``agent_message``.

    Codex emits multiple ``item.completed`` events per turn (tool calls,
    reasoning summaries, the final agent message); we only want the final
    user-visible reply. Items before the last ``turn.started`` (startup notices,
    or anything a resumed thread echoes) are not this run's reply.
    """
    start = max(
        (index for index, ev in enumerate(events) if ev.get("type") == "turn.started"),
        default=-1,
    )
    for ev in reversed(events[start + 1:]):
        if ev.get("type") != "item.completed":
            continue
        item = ev.get("item") or {}
        if not isinstance(item, dict):
            continue
        if item.get("type") == "agent_message":
            text = item.get("text")
            if text is None:
                continue
            return str(text)
    return ""


def _lease_codex_thread(record: dict) -> tuple[dict, Optional[SessionLease]]:
    """Hold the resumed thread for this run, or fall back to a fresh session.

    Contention is settled before any model call or side effect: the losing
    worker runs fresh with an ``unavailable`` record saying why.
    """
    session_id = str(record.get("session_id"))
    try:
        lease = acquire_codex_thread(session_id)
    except OSError as exc:
        return {**record, "status": "unavailable", "reason": f"codex thread lease unavailable: {exc}"}, None
    if lease is None:
        return {
            **record,
            "status": "unavailable",
            "reason": (
                f"codex thread {session_id} is being resumed by another live worker; "
                "codex resume continues a thread in place"
            ),
        }, None
    return record, lease


def _codex_home():
    from puppetmaster import codex_home

    return codex_home
