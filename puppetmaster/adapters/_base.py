from __future__ import annotations

import os
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol, Union

from puppetmaster.codegraph import inject_worker_cli_env
from puppetmaster.fs_permissions import mkdir_private, write_private_text
from puppetmaster.models import Artifact, ArtifactType, Task
from puppetmaster.ports import apply_worktree_ports
from puppetmaster.redaction import redact_secrets

from ._facade import facade
from ._streaming import (
    StreamedProcess,
    OUTPUT_LIMIT_COUNTED_STREAM,
    _STDOUT_TAIL_CHARS,
    _redacted_tail,
    _resolve_sidecar_state_dir,
    capture_dir,
    capture_subprocess_stdout,
    run_streamed_subprocess,
)

_PATCH_INLINE_CHARS = 20000


def build_patch_payload(
    *,
    task: Task,
    before: dict,
    after: dict,
    status: str,
    change: str,
    sidecar_name: str,
) -> dict[str, Any]:
    """Build a PATCH artifact payload from before/after git snapshots.

    Centralizes three previously-missing safeguards for full-edit runs:

    - **Redaction**: the unified diff is scrubbed for secrets before it is
      persisted (a diff that adds a key to a ``.env`` would otherwise leak it).
    - **No silent truncation**: large diffs are spooled in full to a sidecar
      and only an excerpt is kept inline, with explicit ``diff_truncated`` /
      ``diff_total_chars`` metadata, instead of slicing to the last 20k chars
      and producing an unapplyable patch.
    - **Untracked visibility**: untracked files are surfaced alongside changed
      files so a run that only creates new files is still attributable.
    """
    raw_diff = str(
        after.get("worker_diff")
        if after.get("worker_diff") is not None
        else after.get("diff") or ""
    )
    diff_source = diff_source_payload(before, after)
    redacted = redact_secrets(raw_diff) or ""
    total = len(redacted)
    truncated = total > _PATCH_INLINE_CHARS
    inline = redacted[-_PATCH_INLINE_CHARS:] if truncated else redacted
    payload: dict[str, Any] = {
        "change": change,
        "files": after.get("worker_changed_files", after.get("changed_files", [])),
        "untracked_files": after.get("worker_untracked_files", after.get("untracked_files", [])),
        "unified_diff": inline,
        **diff_source,
        "diff_total_chars": total,
        "diff_truncated": truncated,
        "base_sha": before.get("sha"),
        "head_sha": after.get("sha"),
        "base_tree": before.get("tree"),
        "head_tree": after.get("tree"),
        "status": status,
        "revert": (
            "Review the diff, then use git restore / git checkout or your VCS "
            "workflow to revert unwanted changes."
        ),
    }
    if truncated:
        payload["unified_diff_sidecar_path"] = _spool_patch_sidecar(
            task=task, sidecar_name=sidecar_name, diff=redacted
        )
    return payload


def snapshot_has_diff(snapshot: dict) -> bool:
    """True when a git snapshot reports any tracked or untracked diff."""
    return bool(
        str(snapshot.get("diff") or "").strip()
        or snapshot.get("changed_files")
        or snapshot.get("untracked_files")
    )


def diff_source_payload(before: dict, after: dict) -> dict[str, Any]:
    """Label whether a diff existed before the worker and whether it changed."""
    if after.get("write_capable") is False:
        return {"repository_diff_attribution": "none"}
    worker_diff = after.get("worker_diff")
    if worker_diff is not None:
        worker_diff_present = bool(str(worker_diff).strip())
    elif facade("snapshot_has_diff")(before):
        worker_diff_present = False
    else:
        worker_diff_present = facade("snapshot_has_diff")(after)
    return {
        "baseline_diff_present": facade("snapshot_has_diff")(before),
        "worker_diff_present": worker_diff_present,
        # True only when the run's own delta was computed from the tree it
        # started on; ``worker_diff_present`` alone cannot tell "no change"
        # from "not measured".
        "worker_delta_attributed": worker_diff is not None,
    }


def dirty_worktree_paths_note(
    changed_files: object,
    untracked_files: object,
    *,
    limit: int = 10,
) -> str:
    """A short, named sample of the paths that make the tree dirty.

    The clean-tree guard is correct to block, but a bare "dirty worktree"
    reads like a real failure when the only offender is a stray ``__pycache__/``.
    Naming the paths in the message (not just the payload fields) lets a user
    see at a glance whether it's junk or real work without drilling in.
    """
    labeled = [f"{path} (modified)" for path in (changed_files or [])]
    labeled += [f"{path} (untracked)" for path in (untracked_files or [])]
    if not labeled:
        return ""
    shown = labeled[:limit]
    overflow = len(labeled) - len(shown)
    suffix = f" (+{overflow} more)" if overflow > 0 else ""
    return " Offending paths: " + ", ".join(shown) + suffix + "."


def make_patch_artifact(
    task: Task,
    worker_id: str,
    before: dict,
    after: dict,
    *,
    adapter: str,
    status: str,
    change: str,
    sidecar_name: str,
    evidence_adapter: Optional[str] = None,
) -> Artifact:
    label = evidence_adapter or adapter
    return Artifact(
        job_id=task.job_id,
        task_id=task.id,
        type=ArtifactType.PATCH,
        created_by=worker_id,
        confidence=0.8 if status == "applied" else 0.5,
        evidence=[f"adapter:{label}", f"base:{before['sha']}"],
        payload=build_patch_payload(
            task=task,
            before=before,
            after=after,
            status=status,
            change=change,
            sidecar_name=sidecar_name,
        ),
    )


def dirty_worktree_guard(
    task: Task,
    worker_id: str,
    adapter: str,
    before: dict,
    *,
    adapter_label: Optional[str] = None,
    extra_message: str = "",
) -> Optional[list[Artifact]]:
    if task.payload.get("allow_dirty", False):
        return None
    if not (before["changed_files"] or before["untracked_files"]):
        return None
    label = adapter_label or adapter
    return [
        verification_artifact(
            task=task,
            worker_id=worker_id,
            adapter=adapter,
            check=task.instruction,
            result="blocked",
            confidence=0.8,
            evidence=[f"adapter:{label}", "status:dirty-repo"],
            payload={
                "failure": "dirty_worktree",
                "message": (
                    f"{label} full-edit runs require a clean working tree by default "
                    "so Puppetmaster can attribute the resulting diff correctly. Commit, "
                    "stash, use a worktree, or set payload.allow_dirty=true."
                    + extra_message
                    + dirty_worktree_paths_note(
                        before["changed_files"], before["untracked_files"]
                    )
                ),
                "changed_files": before["changed_files"],
                "untracked_files": before["untracked_files"],
                **diff_source_payload(before, {}),
            },
        )
    ]


def missing_cli_artifact(
    task: Task,
    worker_id: str,
    adapter: str,
    executable: object,
    message: str,
) -> list[Artifact]:
    return [
        verification_artifact(
            task=task,
            worker_id=worker_id,
            adapter=adapter,
            check=task.instruction,
            result="blocked",
            confidence=0.45,
            evidence=[f"adapter:{adapter}", "status:missing-cli"],
            payload={
                "failure": "missing_cli",
                "message": message,
                "executable": executable,
            },
        )
    ]


def _note_withheld_env(artifacts: list, withheld: list) -> list:
    """Name the withheld secret variables on a sign-in failure, where the operator looks first."""
    from puppetmaster.failure import NOT_AUTHENTICATED
    from puppetmaster.worker_env import withheld_hint

    if not withheld:
        return artifacts
    for artifact in artifacts:
        payload = artifact.payload if isinstance(artifact.payload, dict) else None
        if payload is not None and payload.get("failure") == NOT_AUTHENTICATED:
            payload["env_withheld"] = list(withheld)
            payload["env_hint"] = withheld_hint(withheld)
    return artifacts


def failure_verification(
    task: Task,
    worker_id: str,
    adapter: str,
    evidence: list[str],
    failure: str,
    stderr: str,
    *,
    returncode: Optional[int] = None,
    confidence: float = 0.55,
    extra: Optional[dict[str, Any]] = None,
) -> Artifact:
    payload: dict[str, Any] = {
        "failure": failure,
        "returncode": returncode,
        "stderr": _redacted_tail(stderr, _STDOUT_TAIL_CHARS),
    }
    if extra:
        payload.update(extra)
    return verification_artifact(
        task=task,
        worker_id=worker_id,
        adapter=adapter,
        check=task.instruction,
        result="failed",
        confidence=confidence,
        evidence=evidence,
        payload=payload,
    )


class FullEditWorkerAdapter:
    """Shared git snapshot + worktree/dirty guards for full-edit adapter runs."""

    name: str

    @staticmethod
    def guard_full_edit_run(
        task: Task,
        worker_id: str,
        adapter: str,
        cwd: Path,
        *,
        adapter_label: Optional[str] = None,
        extra_dirty_message: str = "",
    ) -> tuple[Optional[list[Artifact]], dict]:
        before = facade("git_snapshot")(cwd)
        blocked = facade("worktree_guard")(task, worker_id, adapter, cwd, before)
        if blocked is not None:
            return blocked, before
        dirty = dirty_worktree_guard(
            task,
            worker_id,
            adapter,
            before,
            adapter_label=adapter_label,
            extra_message=extra_dirty_message,
        )
        if dirty is not None:
            return dirty, before
        return None, before


@dataclass
class CliInvocation:
    """Prepared CLI subprocess state for :class:`CliWorkerAdapter`."""

    command: list[str]
    sidecar_name: str
    env: Optional[dict] = None
    subprocess_kwargs: dict[str, Any] = field(default_factory=dict)
    extras: dict[str, Any] = field(default_factory=dict)


class CliWorkerAdapter(FullEditWorkerAdapter):
    """Shared snapshot → guard → CLI invoke → snapshot → artifact lifecycle."""

    default_timeout_seconds: int = 600

    accounts_invocations = True

    def timeout_for(self, task: Task) -> int:
        """The longest timeout this adapter applies to ``task``; the supervisor waits at least this long."""
        return int(task.payload.get("timeout_seconds", self.default_timeout_seconds))

    def _run_cli_lifecycle(
        self,
        task: Task,
        goal: str,
        worker_id: str,
        *,
        pre_guard: bool = False,
    ) -> list[Artifact]:
        cwd = Path(task.payload.get("cwd") or ".").resolve()
        timeout_seconds = self.timeout_for(task)
        before: dict = {}
        if pre_guard:
            blocked, before = self._early_run_guard(task, worker_id, cwd)
            if blocked is not None:
                return blocked

        executable_label, resolved = self._resolve_cli_executable(task)
        if resolved is None:
            return self._missing_cli(task, worker_id, executable_label)

        prepared = self._prepare_cli_invocation(
            task, goal, worker_id, cwd, resolved
        )
        if isinstance(prepared, list):
            return prepared
        try:
            return self._run_prepared_cli(
                task, goal, worker_id, cwd, prepared,
                pre_guard=pre_guard, before=before, timeout_seconds=timeout_seconds,
            )
        finally:
            lease = prepared.extras.get("session_lease")
            if lease is not None:
                lease.release()

    def _run_prepared_cli(
        self,
        task: Task,
        goal: str,
        worker_id: str,
        cwd: Path,
        prepared: CliInvocation,
        *,
        pre_guard: bool,
        before: dict,
        timeout_seconds: int,
    ) -> list[Artifact]:
        if not pre_guard:
            blocked, before = self._apply_pre_run_guards(task, worker_id, cwd, prepared)
            if blocked is not None:
                return blocked
        elif not before:
            before = facade("git_snapshot")(cwd)

        from puppetmaster.invocation import invoke_cli

        completed = invoke_cli(
            self._invoke_cli, task=task, prepared=prepared,
            cwd=cwd, timeout_seconds=timeout_seconds,
            accounting_adapter=self.name,
            accounting_model=prepared.extras.get("model"),
        )
        after = facade("git_snapshot")(
            cwd, base_tree=str(before.get("tree") or "") or None, base_manifest=before.get("manifest"),
        )
        # Snapshot deltas can belong to a concurrent writer. Only adapters
        # declared write-capable may attribute them to this invocation.
        if prepared.extras.get("write_capable", True) is False:
            if isinstance(after, dict):
                after = {**after, "write_capable": False}
            else:
                setattr(after, "write_capable", False)
        blocked = output_limit_artifact(
            task, worker_id, self.name, completed,
            extra={
                "write_capable": prepared.extras.get("write_capable", True) is not False,
                **diff_source_payload(before, after),
            },
        )
        if blocked is not None:
            artifacts = [blocked]
            if _should_emit_patch_artifact(before, after):
                artifacts.append(
                    Artifact(
                        job_id=task.job_id,
                        task_id=task.id,
                        type=ArtifactType.PATCH,
                        created_by=worker_id,
                        confidence=0.9,
                        evidence=[f"adapter:{self.name}", "runtime_budget:max_output_bytes"],
                        payload=build_patch_payload(
                            task=task,
                            before=before,
                            after=after,
                            status="partial",
                            change="Worker changed files before the output budget stopped it.",
                            sidecar_name=f"{prepared.sidecar_name}_budget",
                        ),
                    )
                )
            return artifacts
        artifacts = self._finalize_cli_run(
            task, worker_id, goal, prepared, before, after, completed
        )
        return _note_withheld_env(artifacts, completed.env_withheld)

    def _resolve_cli_executable(self, task: Task) -> tuple[str, Optional[str]]:
        raise NotImplementedError

    def _missing_cli(
        self, task: Task, worker_id: str, executable_label: str
    ) -> list[Artifact]:
        raise NotImplementedError

    def _prepare_cli_invocation(
        self,
        task: Task,
        goal: str,
        worker_id: str,
        cwd: Path,
        resolved: str,
    ) -> Union[list[Artifact], CliInvocation]:
        raise NotImplementedError

    def _early_run_guard(
        self, task: Task, worker_id: str, cwd: Path
    ) -> tuple[Optional[list[Artifact]], dict]:
        return None, {}

    def _apply_pre_run_guards(
        self,
        task: Task,
        worker_id: str,
        cwd: Path,
        prepared: CliInvocation,
    ) -> tuple[Optional[list[Artifact]], dict]:
        return self.guard_full_edit_run(
            task,
            worker_id,
            self.name,
            cwd,
            adapter_label=prepared.extras.get("adapter_label"),
            extra_dirty_message=prepared.extras.get("extra_dirty_message", ""),
        )

    def _base_env(self, task: Task) -> dict:
        """The environment that the CLI of ``task`` starts from."""
        return os.environ.copy()

    def _invoke_cli(
        self,
        task: Task,
        prepared: CliInvocation,
        cwd: Path,
        timeout_seconds: int,
    ) -> StreamedProcess:
        env = prepared.env
        if env is None:
            env = inject_worker_cli_env(apply_worktree_ports(self._base_env(task), cwd))
        kwargs = dict(prepared.subprocess_kwargs)
        kwargs.setdefault("cwd", str(cwd))
        return facade("run_streamed_subprocess")(
            command=prepared.command,
            env=env,
            task=task,
            sidecar_name=prepared.sidecar_name,
            timeout_seconds=timeout_seconds,
            max_output_bytes=payload_output_limit(task),
            **kwargs,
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
        raise NotImplementedError


def _spool_patch_sidecar(*, task: Task, sidecar_name: str, diff: str) -> Optional[str]:
    """Write the full (already-redacted) diff to a sidecar file next to the
    task's other spooled output. Returns the path, or ``None`` if no state dir
    is in scope or the write fails."""
    state_dir = _resolve_sidecar_state_dir()
    if state_dir is None:
        return None
    try:
        sidecar_dir = capture_dir(state_dir, task)
        mkdir_private(sidecar_dir)
        sidecar_path = sidecar_dir / f"{sidecar_name}.patch"
        write_private_text(sidecar_path, diff)
        return str(sidecar_path)
    except OSError:
        return None


@dataclass(frozen=True)
class AdapterInfo:
    name: str
    status: str
    description: str
    requires: list[str]
    runtime_limits: tuple[str, ...] = ()
    runtime_limit_notes: str = ""


class WorkerAdapter(Protocol):
    name: str

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        """Execute a task and return structured artifacts."""


def is_on(value: object) -> bool:
    """A switch of the payload; a text such as "false" or "off" is no yes."""
    if isinstance(value, str):
        return value.strip().lower() not in ("", "0", "false", "off", "no", "none")
    return bool(value)


def wants_web(payload: Optional[Mapping[str, Any]]) -> bool:
    """True for a task that must be able to search and read the web."""
    return is_on((payload or {}).get("allow_web"))


def payload_output_limit(task: Task) -> Optional[int]:
    """The positive ``max_output_bytes`` cap on the task, or ``None``."""
    value = task.payload.get("max_output_bytes")
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def resume_receipt_fields(task: Task) -> dict[str, Any]:
    """The resume record, so a fresh run says why a requested resume did not happen."""
    record = task.payload.get("resume")
    return {"resume": record} if isinstance(record, dict) else {}


def output_limit_artifact(
    task: Task, worker_id: str, adapter: str, completed: Any, extra: Optional[dict] = None
) -> Optional[Artifact]:
    """The blocked receipt for a run that the byte cap stopped, else ``None``."""
    # Strict identity: a MagicMock that never set output_limit_hit is truthy.
    # A timeout stays a timeout unless the run tripped the byte ceiling.
    if getattr(completed, "output_limit_hit", False) is not True:
        return None
    return verification_artifact(
        task=task,
        worker_id=worker_id,
        adapter=adapter,
        check=task.instruction,
        result="blocked",
        confidence=1.0,
        evidence=["runtime_budget:max_output_bytes"],
        payload={
            "failure": "runtime_budget_exceeded",
            "limit": "max_output_bytes",
            "max_output_bytes": task.payload.get("max_output_bytes"),
            "counted_stream": OUTPUT_LIMIT_COUNTED_STREAM,
            "returncode": completed.returncode,
            "stderr": _redacted_tail(completed.stderr, _STDOUT_TAIL_CHARS),
            "live_log": completed.live_log_path,
            "attempt_id": getattr(completed, "attempt_id", None),
            "dispatch_receipt": getattr(completed, "dispatch_receipt", None),
            **resume_receipt_fields(task),
            **(extra or {}),
        },
    )


def verification_artifact(
    *,
    task: Task,
    worker_id: str,
    adapter: str,
    check: str,
    result: str,
    confidence: float,
    evidence: list[str],
    payload: dict,
    evaluator_slot: str = "",
    evaluator_version: int = 0,
) -> Artifact:
    body = {
        "adapter": adapter,
        "check": check,
        "result": result,
        **payload,
    }
    if body.get("repository_diff_attribution") == "none":
        for key in (
            "baseline_diff_present", "worker_diff_present", "base_sha", "head_sha",
            "base_tree", "head_tree", "changed_files", "untracked_files",
        ):
            body.pop(key, None)
    if evaluator_slot:
        body["evaluator_slot"] = evaluator_slot
    if evaluator_version:
        body["evaluator_version"] = evaluator_version
    artifact = Artifact(
        job_id=task.job_id,
        task_id=task.id,
        type=ArtifactType.VERIFICATION,
        created_by=worker_id,
        confidence=confidence,
        evidence=evidence,
        payload=body,
    )
    # Stamp provenance and criteria separately so a criteria failure cannot
    # silently hide a provenance failure on the chat hot path.
    try:
        from puppetmaster.execution_provenance import stamp_execution_provenance

        artifact = stamp_execution_provenance(artifact, task=task)
    except Exception as exc:
        from dataclasses import replace as _replace

        from puppetmaster.execution_provenance import (
            PROVENANCE_KEY,
            unknown_provenance_error,
        )

        fail_closed = dict(artifact.payload or {})
        fail_closed[PROVENANCE_KEY] = unknown_provenance_error(exc)
        artifact = _replace(artifact, payload=fail_closed, sha256=None)
    resolved_criteria: Optional[list[str]] = None
    try:
        from puppetmaster.acceptance_criteria import (
            acceptance_criteria_for_task,
            stamp_verification_acceptance_criteria,
        )

        resolved_criteria = acceptance_criteria_for_task(task)
        artifact = stamp_verification_acceptance_criteria(artifact, task)
    except Exception:
        from dataclasses import replace as _replace

        from puppetmaster.acceptance_criteria import (
            unknown_criterion_status_records,
        )

        # Fail closed: never leak raw worker-supplied criterion rows when
        # canonical task-scoped stamping raises. Do not re-call the resolver
        # here — it may be the same failing seam.
        safe = dict(artifact.payload or {})
        if resolved_criteria:
            safe["acceptance_criteria"] = unknown_criterion_status_records(
                resolved_criteria
            )
        else:
            safe.pop("acceptance_criteria", None)
        artifact = _replace(artifact, payload=safe, sha256=None)
    return artifact


def command_parts(command: object) -> list[str]:
    if isinstance(command, list) and all(isinstance(part, str) for part in command):
        return command
    if isinstance(command, str):
        if os.path.isfile(os.path.expanduser(command)):
            return [command]
        # POSIX-mode shlex treats backslashes as escapes, which mangles Windows
        # paths like ``C:\Users\me\claude.exe`` into an unresolvable token. Split
        # in non-POSIX mode on Windows so native paths survive intact.
        return shlex.split(command, posix=(os.name != "nt"))
    raise ValueError("provider executable must be a string or list of strings")


def resolve_command(executable: str) -> Optional[str]:
    path = Path(executable).expanduser()
    if path.exists():
        return str(path)
    return shutil.which(executable)


def tool_list(value: object) -> str:
    if isinstance(value, list):
        return ",".join(str(item) for item in value)
    return str(value)


def _should_emit_patch_artifact(before: dict, after: dict) -> bool:
    """True when a PATCH can be attributed to the worker run."""
    if after.get("write_capable") is False:
        return False
    worker_diff = after.get("worker_diff")
    if worker_diff is not None:
        return bool(str(worker_diff).strip())
    if facade("snapshot_has_diff")(before):
        return False
    return bool(str(after.get("diff") or "").strip())
