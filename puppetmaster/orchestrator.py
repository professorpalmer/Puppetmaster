from __future__ import annotations

import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from puppetmaster.budget import BudgetPolicy, rebill_allowance, stamp_payload_budget_allowance
from puppetmaster.child_python import module_argv
from puppetmaster.hermes_spawn_tree import emit_spawn_tree
from puppetmaster.failure_policy import failure_policy_pending, task_failure_policy
from puppetmaster.liveness import record_orchestrator_heartbeat
from puppetmaster.models import (
    Artifact,
    ArtifactType,
    Job,
    JobStatus,
    SATISFIED_TASK_STATUSES,
    Task,
    TaskStatus,
    now_iso,
)
from puppetmaster.owned_command import stop_orphans
from puppetmaster.stitcher import Stitcher
from puppetmaster.state import bind_state_dir
from puppetmaster.store import SwarmStore
from puppetmaster.swarm_reasoning import NO_EFFORT_ADAPTERS, apply_swarm_reasoning
from puppetmaster.worker_fence import stamp_worker_env
from puppetmaster.worker_runtime import WorkerRuntime
from puppetmaster.workers import (
    SAME_ADAPTER_MODEL_REROUTE,
    WorkerSpec,
    specs_for_roles,
    swarm_is_acting,
    swarm_mode,
)

# How many times the orchestrator will re-route a single task to a different
# funded adapter after an auth/billing/quota rejection before giving up, and
# how many whole-job fallback sweeps it will run. Bounded so a systematically
# broken environment (every adapter unfunded) can't loop forever.
_MAX_FALLBACK_ATTEMPTS = 2
# A refusal at the first call (model not in the plan, plan used up, key rejected)
# costs no work, so a task can try more models after one.
_MAX_REFUSAL_ATTEMPTS = 8
_REFUSALS = frozenset({"model_unavailable", "billing_or_quota", "not_authenticated"})
_MAX_FALLBACK_ROUNDS = _MAX_REFUSAL_ATTEMPTS + 1
# Respawns for a worker that died attaching to the store (it claimed nothing).
_ATTACH_RESPAWN_LIMIT = 2
# A wait that ends this much too late means that this process was paused.
_LATE_WAKE_SECONDS = 5.0

# How many times a single COMPLETE-but-low-confidence task will be re-dispatched
# one capability tier up before its result is accepted as-is. Bounded so a
# genuinely-hard task that no available model is confident about can't loop
# forever (and can't quietly run up a frontier-model bill).
_MAX_ESCALATION_ATTEMPTS = 2
# A task behind a failed one waits, or the store ended it with that failure.
_WAITS_BEHIND = (TaskStatus.BLOCKED, TaskStatus.QUEUED, TaskStatus.FAILED)

# Limits how many workers of one job run at once as threads (worker mode
# inline). Not set: no limit, each ready worker runs.
_INLINE_WORKERS_ENV = "PUPPETMASTER_INLINE_WORKERS"

# Roles that judge or verify the system should not inherit prior promoted
# conclusions — that would circularly feed audits their own past claims.
_FRESH_JUDGMENT_ROLES = frozenset(
    {
        "audit",
        "conflict-auditor",
        "cursor-plan",
        "cursor-review",
        "decision-explainer",
        "plan",
        "redteam",
        "review",
        "reviewer",
        "security-review",
        "test",
        "test-coverage-reviewer",
    }
)

_MEMORY_MAX_AGE_DAYS = 14
_MEMORY_MAX_AGE_ENV = "PUPPETMASTER_MEMORY_MAX_AGE_DAYS"

_MEMORY_MIN_OVERLAP = 0.2
_MEMORY_MIN_OVERLAP_ENV = "PUPPETMASTER_MEMORY_MIN_OVERLAP"


def _memory_max_age_days() -> Optional[int]:
    raw = os.environ.get(_MEMORY_MAX_AGE_ENV)
    if raw is None:
        return _MEMORY_MAX_AGE_DAYS
    try:
        value = int(raw)
    except ValueError:
        return _MEMORY_MAX_AGE_DAYS
    if value <= 0:
        return None
    return value


def _memory_min_overlap() -> float:
    """Relevance floor for memory injection; negative disables, invalid falls back."""
    raw = os.environ.get(_MEMORY_MIN_OVERLAP_ENV)
    if raw is None:
        return _MEMORY_MIN_OVERLAP
    try:
        value = float(raw)
    except ValueError:
        return _MEMORY_MIN_OVERLAP
    if value < 0:
        return 0.0
    return value


def _memory_injection_enabled(spec: WorkerSpec) -> bool:
    override = spec.payload.get("disable_memory")
    if override is True:
        return False
    if override is False:
        return True
    return spec.role not in _FRESH_JUDGMENT_ROLES


# Skill injection (skill -> worker, the return leg of the learn flywheel) is
# OFF by default — it changes per-turn cost and is Hermes-specific. Opt in via
# env or per-spec payload; an explicit per-spec ``inject_skills`` always wins.
_SKILL_INJECTION_ENV = "PUPPETMASTER_INJECT_HERMES_SKILLS"
_SKILL_TOKEN_BUDGET_ENV = "PUPPETMASTER_SKILL_TOKEN_BUDGET"
_SKILL_COUNT_CAP_ENV = "PUPPETMASTER_SKILL_COUNT_CAP"
_SKILL_OPT_IN_VALUES = {"1", "true", "yes", "on"}


def _skill_injection_enabled(spec: WorkerSpec) -> bool:
    override = spec.payload.get("inject_skills")
    if override is True:
        return True
    if override is False:
        return False
    return os.environ.get(_SKILL_INJECTION_ENV, "").strip().lower() in _SKILL_OPT_IN_VALUES


def _resolved_output_style(spec: WorkerSpec) -> Optional[tuple[str, str]]:
    """The active ``(label, directive)`` for a spec, or ``None`` when off.

    Explicit payload wins over the env, and a verbatim custom directive
    (``output_style_text`` / the env TEXT or FILE) wins over the built-in tiers.
    """
    from puppetmaster.output_style import (
        OUTPUT_STYLE_ENV,
        OUTPUT_STYLE_FILE_ENV,
        OUTPUT_STYLE_TEXT_ENV,
        read_style_file,
        resolve_output,
    )

    env_text = os.environ.get(OUTPUT_STYLE_TEXT_ENV)
    if not (env_text or "").strip():
        env_text = read_style_file(os.environ.get(OUTPUT_STYLE_FILE_ENV))
    return resolve_output(
        payload_style=spec.payload.get("output_style"),
        payload_text=spec.payload.get("output_style_text"),
        env_style=os.environ.get(OUTPUT_STYLE_ENV),
        env_text=env_text,
    )


def _whole_seconds(value: object) -> Optional[int]:
    """The positive limit in ``value``, read as the adapters read it (900.0 is 900), or None."""
    if isinstance(value, bool):
        return None
    try:
        seconds = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError, OverflowError):
        return None
    return seconds if seconds > 0 else None


def _adapter_timeout(task: Task) -> Optional[int]:
    """The timeout the task's adapter applies when the task sets none, or None."""
    from puppetmaster.adapters.registry import get_adapter

    try:
        adapter = get_adapter(task.adapter)
    except ValueError:
        return None
    resolve = getattr(adapter, "timeout_for", None)
    return int(resolve(task)) if callable(resolve) else None


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def merge_routing_payload(
    payload: dict, decision, extra_fields: Optional[dict] = None,
    *, registry=None, previous_adapter: Optional[str] = None,
) -> dict:
    """Stamp a routing decision while letting explicit task payload keys win."""
    from puppetmaster.model_registry import stamp_model_billing

    caller = dict(payload or {})
    # A reroute must take the new model's payload_defaults (e.g. its provider).
    # Keys the previous route injected are not caller-explicit, so they must not
    # outrank the new defaults: a fallback off opencode-go stayed on opencode-go.
    previous = caller.get("router_model_id")
    if previous and previous != decision.model.id:
        prior = next((spec for spec in (registry or ()) if spec.id == previous), None)
        for key, value in ((prior.payload_defaults or {}).items() if prior is not None else ()):
            if caller.get(key) == value:
                caller.pop(key)
    merged = {
        **stamp_model_billing(caller, decision.model, registry=registry,
                              previous_adapter=previous_adapter),
        "model": decision.model.adapter_model_name,
        "router_model_id": decision.model.id,
        "route_revision": int(caller.get("route_revision", 0)) + 1,
        "router_policy": decision.policy,
        "router_capability_needed": decision.capability_needed,
        "router_estimated_cost_usd": decision.estimated_cost_usd,
    }
    # Snapshot the effective allowlist at selection time so reroutes cannot
    # drift if ~/.pmharness/routing.json changes mid-job.
    if decision.allowed_model_ids is not None:
        merged["allowed_model_ids"] = list(decision.allowed_model_ids)
    effective = getattr(decision, "effective_capability_score", None)
    if effective is not None:
        merged["router_effective_capability"] = effective
    score_source = getattr(decision, "score_source", None)
    if score_source:
        merged["router_score_source"] = score_source
    provenance = getattr(decision, "score_provenance", None)
    if provenance:
        merged["router_score_provenance"] = dict(provenance)
    if extra_fields:
        merged.update(extra_fields)
        caller.update(extra_fields)
    apply_swarm_reasoning(
        merged,
        caller,
        adapter=getattr(decision.model, "adapter", None),
    )
    if merged.get("budget_allowance"):
        merged["budget_allowance"] = rebill_allowance(merged["budget_allowance"], merged.get("billing"))
    return merged


def _payload_has_explicit_model_pin(payload: dict) -> bool:
    """True when the task carries a user pin that must not be re-routed."""
    return bool(
        payload.get("pinned_model")
        or (payload.get("model") and not payload.get("auto_route"))
    )


def _is_lane_adapter_lock(payload: dict) -> bool:
    """True when allowed_adapters is a generated launch lane, not a hard pin."""
    return str((payload or {}).get("adapter_lock") or "") == "lane"


def _fallback_route_signals(task):
    """Signals for recoverable fallback.

    Generated swarms stamp allowed_adapters to the launch adapter so the
    first route cannot silently hop. That lane must not also reject a
    funded cross-adapter recovery after billing_or_quota.
    """
    from puppetmaster.router import signals_from_worker_spec

    signals = signals_from_worker_spec(task)
    if _is_lane_adapter_lock(getattr(task, "payload", None) or {}):
        return replace(signals, allowed_adapters=None)
    return signals


_MODEL_BACKED_ADAPTERS = frozenset(
    {"agentic", "openai", "cursor", "codex", "claude-code", "hermes", "antigravity"}
)


def _auto_route_must_resolve_model(spec: WorkerSpec) -> bool:
    """True when auto_route must pick a model before dispatch can succeed."""
    payload = spec.payload or {}
    if not payload.get("auto_route"):
        return False
    if spec.adapter not in _MODEL_BACKED_ADAPTERS:
        return False
    return True


def _auto_route_failure_message(
    spec: WorkerSpec,
    *,
    registry_path: Optional[Path],
    reason: str,
) -> str:
    path_hint = f" at {registry_path}" if registry_path else ""
    next_step = (
        "Run `python -m puppetmaster models init` to enable per-task model routing."
        if reason == "model registry is empty"
        else "Review the routing constraints and configured model registry."
    )
    return (
        f"auto-route failed for role={spec.role!r} adapter={spec.adapter!r}: "
        f"{reason}{path_hint}. {next_step}"
    )


@dataclass(frozen=True)
class RunResult:
    job: Job
    artifacts: list[Artifact]
    summary: str
    summary_path: Path
    recovered_tasks: int = 0
    rerouted_tasks: int = 0
    # "edit" when a worker could change files, "analysis" when the swarm is
    # read-only (emits artifacts only). Lets the CLI print an honest banner.
    mode: str = "analysis"
    # True when a worker acts on the world beyond the repo (e.g. drives a live
    # browser). Read-only on files (mode stays "analysis") but an acting agent
    # with side effects, so the CLI banner flags it instead of "harmless".
    acting: bool = False
    # One text, with the reason, for each task that failed or that a Stop ended.
    unfinished_tasks: list[str] = field(default_factory=list)


def _tag_job_effort(store: SwarmStore, job_id: str) -> None:
    """Stamp a new job with the ambient effort id (if any) so jobs spread across
    many worktrees can later be rolled up as one effort. Best-effort."""
    try:
        from puppetmaster.lifecycle import current_effort_id, tag_job_effort

        tag_job_effort(store, job_id, current_effort_id())
    except Exception:
        pass


def _snapshot_evaluator_epoch(store: SwarmStore, job: Job) -> None:
    """Persist the active evaluator set at job start. Best-effort; never raises."""
    try:
        from puppetmaster.evaluators import active_evaluators
        from puppetmaster.models import Artifact, ArtifactType

        root = getattr(store, "root", None)
        state_dir = str(root) if root is not None else ""
        if not state_dir:
            return
        active = active_evaluators(state_dir)
        if not active:
            return
        evaluators = [
            {
                "slot_id": spec.slot_id,
                "version": spec.version,
                "role": spec.role,
                "instruction": spec.instruction,
                "criteria": dict(spec.criteria),
            }
            for spec in sorted(active.values(), key=lambda item: item.slot_id)
        ]
        artifact = Artifact(
            job_id=job.id,
            task_id=job.id,
            type=ArtifactType.DECISION,
            created_by="evaluator-registry",
            confidence=1.0,
            evidence=["evaluator:epoch"],
            payload={
                "kind": "evaluator_epoch",
                "decision": "freeze evaluator epoch at job start",
                "why": "RQGM epoch freezing v1",
                "evaluators": evaluators,
            },
        )
        store.save_artifact(artifact)
    except Exception:
        pass


def _paused_seconds(asked: float, wait: float) -> float:
    """How long this process was paused in a ``wait`` that began at ``asked``."""
    late = time.monotonic() - asked - wait
    return late if late > _LATE_WAKE_SECONDS else 0.0


class JobStopped(RuntimeError):
    """A Stop ended work of the job, so nothing new may start for it."""


class Orchestrator:
    def __init__(self, store: SwarmStore) -> None:
        self.store = store
        # W3C traceparent for the active job, propagated to worker subprocesses
        # so live per-task spans correlate into one trace (telemetry, opt-in).
        self._traceparent: Optional[str] = None

    def run(
        self,
        goal: str,
        roles: Optional[list[str]] = None,
        specs: Optional[list[WorkerSpec]] = None,
        lease_seconds: int = 5,
        worker_mode: str = "subprocess",
        on_job_created: Optional[Callable[[Job], None]] = None,
        label: Optional[str] = None,
        launch_key: Optional[str] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        *,
        origin: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> RunResult:
        if launch_key is None:
            launch_key = os.environ.get("PUPPETMASTER_LAUNCH_KEY")
        if origin is None:
            origin = os.environ.get("PUPPETMASTER_JOB_ORIGIN")
        if project_id is None:
            project_id = os.environ.get("PUPPETMASTER_JOB_PROJECT_ID")
        if session_id is None:
            session_id = os.environ.get("PUPPETMASTER_JOB_SESSION_ID")
        launch_specs = specs or specs_for_roles(roles)
        if budget_policy is not None:
            launch_specs = [
                replace(
                    spec,
                    payload=stamp_payload_budget_allowance(
                        budget_policy, spec.payload, adapter=spec.adapter,
                    ),
                )
                for spec in launch_specs
            ]
        output_limit = os.environ.get("PUPPETMASTER_MAX_OUTPUT_BYTES")
        if output_limit:
            try:
                parsed_output_limit = int(output_limit)
            except ValueError:
                parsed_output_limit = 0
            if parsed_output_limit > 0:
                launch_specs = [
                    replace(
                        spec,
                        payload={
                            **spec.payload,
                            "max_output_bytes": parsed_output_limit,
                        },
                    )
                    for spec in launch_specs
                ]
        self._ensure_store_schema()
        fingerprint = self.store.launch_fingerprint(
            goal,
            label,
            request={
                "specs": launch_specs,
                "lease_seconds": lease_seconds,
                "worker_mode": worker_mode,
            },
        )
        job, created = self.store.create_or_get_job(
            goal,
            label=label,
            origin=origin,
            project_id=project_id,
            session_id=session_id,
            launch_key=launch_key,
            launch_fingerprint=fingerprint,
            budget_policy=budget_policy,
        )
        if on_job_created is not None:
            on_job_created(job)
        if not created:
            artifacts = self.store.list_artifacts(job.id)
            summary_path = self.store.job_dir(job.id) / "summaries" / "stitched.md"
            summary = (
                summary_path.read_text(encoding="utf-8")
                if summary_path.is_file()
                else Stitcher(self.store).preview(job.id)
            )
            return RunResult(
                job=job,
                artifacts=artifacts,
                summary=summary,
                summary_path=summary_path,
                mode=swarm_mode(launch_specs),
                acting=swarm_is_acting(launch_specs),
            )
        _tag_job_effort(self.store, job.id)
        _snapshot_evaluator_epoch(self.store, job)
        record_orchestrator_heartbeat(self.store, job.id, started=True)
        self._begin_trace()
        try:
            specs, tasks = self._prepare_tasks(job, goal, launch_specs)
            return self._drive(job, specs, tasks, lease_seconds=lease_seconds, worker_mode=worker_mode)
        except Exception:
            self.store.update_job_status(job.id, JobStatus.FAILED)
            raise
        finally:
            self._traceparent = None

    def adopt(self, job_id: str, *, lease_seconds: int = 5, worker_mode: str = "subprocess",
              poll_seconds: float = 1.0, specs: Optional[list[WorkerSpec]] = None,
              stall_seconds: float = 300.0) -> RunResult:
        """Finish a durable job whose coordinator died.

        Workers that outlived the coordinator keep renewing their leases, so
        wait for them rather than compete; recover tasks whose leases lapsed;
        then drive whatever is still queued and stitch the result. A job that
        already reached a terminal status is returned as is. ``specs`` creates
        the tasks of a job whose coordinator died before creating them. A
        RUNNING task that makes no progress for ``stall_seconds`` stops the
        wait, so adoption can fail but never hang.
        """
        job = self.store.get_job(job_id)
        if job.status in (JobStatus.COMPLETE, JobStatus.FAILED, JobStatus.CANCELLED):
            return self._existing_result(job)
        # Claim the job before waiting: the reaper reads a dead coordinator's
        # heartbeat as a stalled job.
        record_orchestrator_heartbeat(self.store, job_id, started=True)
        last_change, last_view = time.monotonic(), None
        while True:
            record_orchestrator_heartbeat(self.store, job_id)
            self.store.recover_stale_tasks(job_id)
            tasks = self.store.list_tasks(job_id)
            running = [task for task in tasks if task.status == TaskStatus.RUNNING]
            if not running:
                break
            view = tuple((task.id, task.status, task.lease_expires_at, task.updated_at) for task in tasks)
            if view != last_view:
                last_view, last_change = view, time.monotonic()
            elif time.monotonic() - last_change > stall_seconds:
                self.store.emit(job_id, "job.adopt_stalled", {"running": [task.id for task in running]})
                break
            time.sleep(poll_seconds)
        self._begin_trace()
        try:
            if not tasks and specs:
                specs, tasks = self._prepare_tasks(job, job.goal, list(specs))
            specs = specs or [
                WorkerSpec(role=task.role, instruction=task.instruction, adapter=task.adapter,
                           payload=dict(task.payload or {}))
                for task in tasks
            ]
            pending = [task for task in tasks if task.status in (TaskStatus.QUEUED, TaskStatus.BLOCKED)]
            self.store.emit(job_id, "job.adopted", {"pending": len(pending), "tasks": len(tasks)})
            self.store.update_job_status(job.id, JobStatus.RUNNING)
            return self._drive(job, specs, pending, lease_seconds=lease_seconds, worker_mode=worker_mode)
        except Exception:
            self.store.update_job_status(job.id, JobStatus.FAILED)
            raise
        finally:
            self._traceparent = None

    def _prepare_tasks(self, job: Job, goal: str,
                       launch_specs: list[WorkerSpec]) -> tuple[list[WorkerSpec], list[Task]]:
        """Give specs the memory, skills, style and brief of every launch, then create the tasks."""
        specs = self._with_retrieved_memory(launch_specs, goal, job_id=job.id)
        specs = self._with_injected_skills(job, specs)
        specs = self._with_output_style(specs)
        self._announce_mode(job, specs)
        self._ensure_plan_catalog(job, specs)
        self._ensure_job_brief(job, goal, specs)
        self.store.update_job_status(job.id, JobStatus.RUNNING)
        tasks = self._create_tasks(job, specs)
        self._maybe_record_already_answered(job, goal, specs, tasks)
        return specs, tasks

    def _existing_result(self, job: Job) -> RunResult:
        summary_path = self.store.job_dir(job.id) / "summaries" / "stitched.md"
        summary = (
            summary_path.read_text(encoding="utf-8")
            if summary_path.is_file()
            else Stitcher(self.store).preview(job.id)
        )
        return RunResult(
            job=job, artifacts=self.store.list_artifacts(job.id),
            summary=summary, summary_path=summary_path,
            unfinished_tasks=self._unfinished_tasks(job),
        )

    def _drive(self, job: Job, specs: list[WorkerSpec], tasks: list[Task], *,
               lease_seconds: int, worker_mode: str) -> RunResult:
        """Run a created job's tasks to a terminal status and stitch the result."""
        rerouted, stopped = 0, False
        try:
            self._run_workers_and_successors(
                job, tasks, lease_seconds=lease_seconds, worker_mode=worker_mode
            )
            # Explicit failure edges are coordinator-owned. Apply them before
            # fallback/review so retry/continue cannot be multiplied by those
            # older recovery mechanisms, and let retry generations run.
            self._settle_failure_policies(job, lease_seconds=lease_seconds, worker_mode=worker_mode)
        except JobStopped:
            stopped = True
        if swarm_mode(specs) == "analysis":
            self._enforce_analysis_no_worker_diff(job, tasks)
        # After a Stop: no repair and no fallback. Stitch what the workers finished.
        repairs = () if stopped else (
            self._auto_fallback, self._auto_escalate, self._quality_review_repair, self._auto_review_escalate)
        try:
            for repair in repairs:
                rerouted += repair(job, lease_seconds=lease_seconds, worker_mode=worker_mode)
            if repairs:
                # A rerouted task can fail too. Its retries are counted for the whole job.
                self._settle_failure_policies(job, lease_seconds=lease_seconds, worker_mode=worker_mode)
        except JobStopped:
            pass
        artifacts = self.store.list_artifacts(job.id)

        self.store.update_job_status(job.id, JobStatus.STITCHING)
        summary = Stitcher(self.store).stitch(job.id)
        completed = self.store.update_job_status(
            job.id, self._final_job_status(job)
        )
        self._emit_hermes_spawn_tree(completed, artifacts, specs)
        summary_path = self.store.job_dir(job.id) / "summaries" / "stitched.md"
        self._emit_telemetry(completed, artifacts)
        return RunResult(
            job=completed,
            artifacts=artifacts,
            summary=summary,
            summary_path=summary_path,
            rerouted_tasks=rerouted,
            unfinished_tasks=self._unfinished_tasks(job),
            mode=swarm_mode(specs),
            acting=swarm_is_acting(specs),
        )

    def _settle_failure_policies(self, job: Job, *, lease_seconds: int, worker_mode: str) -> None:
        """Apply each ``on_fail`` edge, and run the tasks that it opens.

        A retry opens the task again, and a ``continue`` opens the tasks behind
        it. The job fails here when a task has no retry left.
        """
        while True:
            tasks = self.store.list_tasks(job.id)
            pending = any(failure_policy_pending(task) for task in tasks)
            self.store.apply_pending_failure_policies(job.id)
            self.store.refresh_blocked_tasks(job.id)
            if not pending:
                return
            tasks = self.store.list_tasks(job.id)
            allowed = {task.id for task in tasks}
            queued = [task for task in tasks if task.status == TaskStatus.QUEUED]
            if queued:
                self._run_workers_and_successors(
                    job, queued, lease_seconds=lease_seconds, allowed_task_ids=allowed, worker_mode=worker_mode
                )
            elif any(failure_policy_pending(task) for task in tasks):
                time.sleep(0.1)  # Another process holds the lock of the task.
            else:
                self._settle_end(job, allowed)

    def _announce_mode(self, job: Job, specs: list[WorkerSpec]) -> str:
        """Emit a one-line banner classifying the swarm as edit vs analysis so a
        read-only run is never mistaken for one that writes code.

        Returns the mode (``"edit"`` / ``"analysis"``)."""
        mode = swarm_mode(specs)
        if mode == "edit":
            detail = "mode=edit — workers may modify files in the working tree."
        else:
            detail = (
                "mode=analysis (read-only) — no files will be edited; this swarm "
                "only emits artifacts. Use an implement verb or an edit-capable "
                "adapter to land code."
            )
        # A browser worker edits no files (mode stays analysis) but acts on a
        # live system — logins, form fills, navigation. Flag it as an acting
        # agent so the read-only framing above is never mistaken for "harmless".
        acting = swarm_is_acting(specs)
        if acting:
            detail += (
                " ACTING AGENT — at least one worker drives a real browser "
                "against a live system (external side effects). Treat with "
                "implement-style approval; this is not a no-op read-only run."
            )
        self.store.emit(
            job.id, "job.mode", {"mode": mode, "detail": detail, "acting": acting}
        )
        return mode

    def _ensure_job_brief(
        self, job: Job, goal: str, specs: Optional[list[WorkerSpec]] = None
    ) -> None:
        """Compute once and persist the shared job CodeGraph / repo brief.

        Sibling workers read the same bytes from the job state dir and inject
        them via ``with_job_brief`` / ``insert_before_task``. Best-effort; never
        raises. Kill switch: ``PUPPETMASTER_JOB_BRIEF=0``.
        """
        try:
            from puppetmaster.job_brief import write_job_brief

            cwd: Optional[str] = None
            for spec in specs or []:
                payload = getattr(spec, "payload", None) or {}
                candidate = payload.get("cwd")
                if candidate:
                    cwd = str(candidate)
                    break
            if not cwd:
                cwd = os.getcwd()
            path = write_job_brief(self.store.job_dir(job.id), goal, cwd)
            if path is not None:
                self.store.emit(
                    job.id,
                    "job.brief",
                    {"path": str(path), "bytes": path.stat().st_size},
                )
        except Exception:
            pass

    def run_crash_recovery_demo(
        self,
        goal: str,
        crash_role: str = "implement",
        roles: Optional[list[str]] = None,
        budget_policy: Optional[BudgetPolicy] = None,
        *,
        origin: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> RunResult:
        job = self.store.create_job(goal, budget_policy=budget_policy,
                                    origin=origin, project_id=project_id, session_id=session_id)
        _tag_job_effort(self.store, job.id)
        _snapshot_evaluator_epoch(self.store, job)
        self._begin_trace()
        try:
            specs = self._with_retrieved_memory(specs_for_roles(roles), goal, job_id=job.id)
            specs = self._with_injected_skills(job, specs)
            specs = self._with_output_style(specs)
            self._ensure_job_brief(job, goal, specs)
            self.store.update_job_status(job.id, JobStatus.RUNNING)
            tasks = self._create_tasks(job, specs)
            self._run_prerequisites(job, tasks, crash_role, lease_seconds=2)
            self.store.refresh_blocked_tasks(job.id)

            target = next((task for task in self.store.list_tasks(job.id) if task.role == crash_role), None)
            if target is None:
                raise RuntimeError(f"crash role not found: {crash_role}")
            while not self.store.dependencies_complete(target):
                current_tasks = self.store.list_tasks(job.id)
                dependencies = self._dependency_closure(current_tasks, target.id)
                self._run_workers(job, dependencies, lease_seconds=2)
                self.store.refresh_blocked_tasks(job.id)
                target = self.store.get_task_by_id(target.id)
            claimed = self.store.claim_task(
                target.id,
                worker_id=f"crashed-{crash_role}-worker",
                lease_seconds=1,
            )
            if claimed is None:
                raise RuntimeError(f"crash role was not claimable: {crash_role}")
            self.store.emit(
                job.id,
                "worker.crashed_after_claim",
                {
                    "worker_id": f"crashed-{crash_role}-worker",
                    "task_id": target.id,
                    "role": crash_role,
                },
            )
            time.sleep(1.2)
            recovered = self.store.recover_stale_tasks(job.id)

            self._run_workers(job, tasks, lease_seconds=2)
            artifacts = self.store.list_artifacts(job.id)
            self.store.update_job_status(job.id, JobStatus.STITCHING)
            summary = Stitcher(self.store).stitch(job.id)
            completed = self.store.update_job_status(job.id, JobStatus.COMPLETE)
            summary_path = self.store.job_dir(job.id) / "summaries" / "stitched.md"
            self._emit_telemetry(completed, artifacts)
            return RunResult(
                job=completed,
                artifacts=artifacts,
                summary=summary,
                summary_path=summary_path,
                recovered_tasks=len(recovered),
            )
        except Exception:
            self.store.update_job_status(job.id, JobStatus.FAILED)
            raise

    def _ensure_plan_catalog(self, job: Job, specs: list[WorkerSpec]) -> None:
        """First-run guarantee that auto-routed work can land on the user's
        subscription. If any spec opts into ``auto_route`` and the registry has
        no plan-billed frontier yet, discover the Cursor plan catalog once so
        frontier work routes through the plan instead of falling off to a
        per-token / depleted account. Never raises; loud (event) when it can't.

        Opt out with ``PUPPETMASTER_AUTODISCOVER=0``.
        """
        if os.environ.get("PUPPETMASTER_AUTODISCOVER", "1") in ("0", "false", "no"):
            return
        if not any((s.payload or {}).get("auto_route") for s in specs):
            return

        from puppetmaster.model_registry import default_registry_path
        from puppetmaster.platform_lock import is_adapter_enabled

        override = next(
            (
                (s.payload or {}).get("registry_path")
                for s in specs
                if (s.payload or {}).get("registry_path")
            ),
            None,
        )
        registry_path = (
            Path(str(override)).expanduser() if override else default_registry_path()
        )

        # Respect the platform lock: only discover catalogs for enabled
        # platforms so a disabled adapter is never auto-added behind the
        # user's back. The lock is a global per-user setting, so it is read
        # from its canonical location regardless of any per-job registry
        # override (keeping it consistent with routing + fallback).
        report: dict = {"action": "skipped"}
        if is_adapter_enabled("cursor"):
            try:
                from puppetmaster.cursor_discovery import ensure_cursor_plan_catalog

                report = ensure_cursor_plan_catalog(registry_path)
            except Exception as exc:
                report = {"action": "unavailable", "error": str(exc)}
            self._emit_plan_catalog_event(job, report, "Cursor plan", "cursor")

        # If Cursor didn't supply a plan frontier (no Cursor plan, it's not
        # authenticated, or it's disabled), fall back to the curated
        # subscription catalogs so Claude Code (OAuth) / Codex (ChatGPT) users
        # still get plan-first routing — but only for enabled platforms.
        if report.get("action") != "discovered" and (
            is_adapter_enabled("claude-code") or is_adapter_enabled("codex")
        ):
            try:
                from puppetmaster.static_catalog import (
                    ensure_subscription_plan_catalog,
                )

                sub_report = ensure_subscription_plan_catalog(registry_path)
            except Exception as exc:
                sub_report = {"action": "unavailable", "error": str(exc)}
            label = sub_report.get("adapter") or "subscription"
            self._emit_plan_catalog_event(
                job, sub_report, f"{label} subscription", sub_report.get("source")
            )

    def _emit_plan_catalog_event(
        self, job: Job, report: dict, label: str, source: Optional[str]
    ) -> None:
        """Emit a loud event describing a plan-catalog auto-merge outcome."""
        action = report.get("action")
        if action == "discovered":
            self.store.emit(
                job.id,
                "router.plan_catalog_discovered",
                {
                    "source": source,
                    "discovered_count": report.get("discovered_count"),
                    "detail": (
                        f"Auto-discovered the {label} catalog so frontier work "
                        "routes through your subscription (plan-billed, $0 marginal)."
                    ),
                },
            )
        elif action == "unavailable":
            self.store.emit(
                job.id,
                "router.plan_catalog_unavailable",
                {
                    "source": source,
                    "error": report.get("error"),
                    "hint": (
                        f"Could not enumerate the {label} catalog; routing falls "
                        "back to the existing registry. Run `python -m puppetmaster "
                        "models discover --write` once the platform is authenticated "
                        "to keep frontier work on your plan."
                    ),
                },
            )

    def _emit_agentic_catalog_event(self, job: Job, report: dict) -> None:
        """Emit a loud event describing agentic catalog auto-reconciliation."""
        action = report.get("action")
        if action == "merged":
            self.store.emit(
                job.id,
                "router.agentic_catalog_merged",
                {
                    "added": report.get("added"),
                    "discovered_count": report.get("discovered_count"),
                    "available_providers": report.get("available_providers"),
                    "detail": (
                        "Merged curated agentic models for available providers "
                        "so auto-route can pick direct-API models without a "
                        "manual `models discover --source agentic`."
                    ),
                },
            )
        elif action == "refreshed":
            self.store.emit(
                job.id,
                "router.agentic_catalog_refreshed",
                {
                    "refreshed": report.get("refreshed"),
                    "discovered_count": report.get("discovered_count"),
                    "available_providers": report.get("available_providers"),
                    "detail": (
                        "Refreshed existing agentic catalog rows without adding "
                        "models so fallback reloads the same registry epoch."
                    ),
                },
            )
        elif action == "unavailable":
            self.store.emit(
                job.id,
                "router.agentic_catalog_unavailable",
                {
                    "error": report.get("error"),
                    "hint": (
                        "Could not reconcile the agentic catalog; routing uses "
                        "the existing registry. Run `python -m puppetmaster "
                        "models discover --source agentic --write` to seed "
                        "standalone models explicitly."
                    ),
                },
            )
        elif action == "skip" and report.get("reason") == "no_provider_available":
            self.store.emit(
                job.id,
                "router.agentic_catalog_unavailable",
                {
                    "reason": "no_provider_available",
                    "hint": (
                        "No direct-API provider credentials are available, so "
                        "the agentic catalog was not seeded. Set a provider key "
                        "(e.g. OPENCODE_GO_API_KEY, ANTHROPIC_API_KEY) or run "
                        "`python -m puppetmaster models discover --source agentic "
                        "--write` once keys are configured."
                    ),
                },
            )

    def _begin_trace(self) -> None:
        """Mint a W3C traceparent for this job when telemetry is enabled.

        Stored on the orchestrator so ``_spawn_worker`` can hand it to worker
        subprocesses (live per-task spans) and ``_emit_telemetry`` can anchor
        the assembled end-of-job trace to the same trace id."""
        self._traceparent = None
        try:
            from puppetmaster.telemetry import new_traceparent, telemetry_enabled

            if telemetry_enabled():
                self._traceparent = new_traceparent()
        except Exception:
            self._traceparent = None

    def _emit_telemetry(self, job: Job, artifacts: list[Artifact]) -> None:
        """Emit an OTel trace + metrics for the finished job. No-op unless
        tracing is on; never lets a telemetry failure break the run."""
        try:
            from puppetmaster.telemetry import (
                record_job_metrics,
                record_job_trace,
                telemetry_enabled,
            )

            if not telemetry_enabled():
                return
            tasks = self.store.list_tasks(job.id)
            record_job_trace(job, tasks, artifacts, traceparent=self._traceparent)
            record_job_metrics(job, tasks, artifacts)
        except (OSError, TypeError, ValueError):
            pass

    def _emit_hermes_spawn_tree(
        self, job: Job, artifacts: list[Artifact], specs: list[WorkerSpec]
    ) -> None:
        """Best-effort Hermes `/agents` replay snapshot for completed swarms."""
        try:
            emit_spawn_tree(self.store, job, artifacts, specs)
        except (OSError, TypeError, ValueError) as exc:
            try:
                self.store.emit(job.id, "hermes.spawn_tree_ignored", {"error": str(exc)})
            except OSError:
                pass

    def _auto_fallback(
        self, job: Job, *, lease_seconds: int, worker_mode: str
    ) -> int:
        """Re-route tasks that hit an auth/billing/quota rejection.

        After the main worker pass, any task left FAILED because *its adapter's
        account* was unfunded/unauthenticated (not because the task itself was
        bad) is re-routed to the cheapest sufficient model on a different,
        verified-funded adapter and re-run. Bounded by
        :data:`_MAX_FALLBACK_ROUNDS` and per-task :data:`_MAX_FALLBACK_ATTEMPTS`
        so a fully-broken environment surfaces loudly (via the stitched Alerts
        section) instead of looping. Returns the number of re-routes performed.
        """
        total = 0
        for _ in range(_MAX_FALLBACK_ROUNDS):
            rerouted = self._reroute_recoverable_failures(job)
            if not rerouted:
                break
            total += rerouted
            self.store.emit(job.id, "job.auto_fallback_round", {"rerouted": rerouted})
            self._run_workers_and_successors(
                job,
                self.store.list_tasks(job.id),
                lease_seconds=lease_seconds,
                worker_mode=worker_mode,
            )
        return total

    def _host_local_receipts(self):
        """Same-host latency/confidence/success observations. No averages."""
        from puppetmaster.audit import collect_records
        from puppetmaster.scorecards import local_receipts_from_records

        records, _jobs = collect_records(self.store)
        return local_receipts_from_records(records)

    def _reroute_recoverable_failures(self, job: Job) -> int:
        """Re-queue each FAILED task with a recoverable failure onto a funded
        adapter. Returns the count re-queued (0 when nothing is re-routable)."""
        from puppetmaster.platform_billing import detect_adapter_billing_cached
        from puppetmaster.routing_authority import load_current_registry
        from puppetmaster.router import (
            NoEligibleModelError,
            api_billing_allowed,
            route_task,
        )

        failed = [
            task
            for task in self.store.list_tasks(job.id)
            if task.status == TaskStatus.FAILED
        ]
        if not failed:
            return 0

        failure_by_task = self._recoverable_failure_by_task(job)

        def _tries_left(task: Task) -> bool:
            limit = _MAX_REFUSAL_ATTEMPTS if failure_by_task[task.id] in _REFUSALS else _MAX_FALLBACK_ATTEMPTS
            return int((task.payload or {}).get("fallback_attempts", 0)) < limit

        failed = [t for t in failed if t.id in failure_by_task and _tries_left(t)]
        if not failed:
            return 0

        billing_cache: dict[str, object] = {}

        def _funded(adapter: str) -> object:
            if adapter not in billing_cache:
                try:
                    billing_cache[adapter] = detect_adapter_billing_cached(adapter)
                except Exception:
                    billing_cache[adapter] = None
            return billing_cache[adapter]

        from puppetmaster.failure import RUN_STATUS_ERROR
        from puppetmaster.platform_lock import is_adapter_enabled
        from puppetmaster.preflight import adapter_cli_present

        rerouted = 0
        for task in failed:
            failed_adapter = task.adapter
            reason = failure_by_task[task.id]
            allow_api = api_billing_allowed(task.payload or {})
            payload = task.payload or {}
            # Never silently re-route an explicit hand pin. Router-placed work
            # (auto_route + router_model_id) may still fall back to another model.
            if _payload_has_explicit_model_pin(payload):
                continue
            # Work the router never placed has no bound registry to re-route
            # within; its own outcome stands.
            if not payload.get("registry_path") and not payload.get("router_model_id"):
                continue
            registry_path, bound_registry, registry_epoch = load_current_registry(
                payload
            )
            registry = [spec for spec in bound_registry if spec.is_routable]
            if not registry:
                continue
            tried_models = set(payload.get("tried_models") or [])
            current_model_id = str(payload.get("router_model_id") or "")
            if current_model_id:
                tried_models.add(current_model_id)
            run_status_same_adapter_reroutes = int(
                payload.get("run_status_error_same_adapter_reroutes", 0)
            )
            allow_same_adapter = reason in SAME_ADAPTER_MODEL_REROUTE
            if reason == RUN_STATUS_ERROR and run_status_same_adapter_reroutes >= 1:
                allow_same_adapter = False
            # Agentic hosts many providers behind one adapter. A Bedrock (or
            # other provider) auth denial, or a used-up plan, must be able to
            # recover onto another auto-routable provider without requiring a
            # different CLI adapter. route_task's available_providers gate drops
            # the denied provider; `spent_provider` drops the used-up one.
            spent_provider = None
            if failed_adapter == "agentic" and reason in ("not_authenticated", "billing_or_quota"):
                allow_same_adapter = True
                if reason == "billing_or_quota":
                    spent_provider = payload.get("provider")

            def _eligible(spec, *, same_adapter_ok: bool) -> bool:
                if spec.id in tried_models:
                    return False
                if spec.adapter == failed_adapter:
                    if not same_adapter_ok:
                        return False
                    if spent_provider and (spec.payload_defaults or {}).get("provider") == spent_provider:
                        return False
                if not is_adapter_enabled(spec.adapter):
                    return False
                status = _funded(spec.adapter)
                if status is None or not getattr(status, "healthy", False):
                    return False
                if getattr(status, "billing", "unknown") == "api" and not allow_api:
                    return False
                if not adapter_cli_present(spec.adapter):
                    # Billing can read healthy off a stale auth file long after
                    # the CLI was uninstalled; never cascade into a missing
                    # binary (the failure Rishi hit when fallback chose an
                    # uninstalled Codex).
                    return False
                return True

            # Prefer a different funded platform (billing/auth recovery). When
            # none exists, or the task may not use it (allowed_adapters,
            # allowed_model_ids), and the failure is model-shaped, try another
            # model on the same adapter (single-platform / OMP-style chains).
            # Agentic auth recovery also uses the same-adapter path so a denied
            # Bedrock fingerprint can fall through to OpenAI/Anthropic/etc.
            policy = payload.get("router_policy") or "balanced"
            decision = None
            for same_adapter_ok in ((False, True) if allow_same_adapter else (False,)):
                candidates = [
                    spec for spec in registry
                    if _eligible(spec, same_adapter_ok=same_adapter_ok)
                ]
                if not candidates:
                    continue
                try:
                    decision = route_task(
                        _fallback_route_signals(task),
                        candidates,
                        policy=policy,
                        local_receipts=self._host_local_receipts(),
                        generation_presence=registry,
                    )
                    break
                except NoEligibleModelError:
                    continue
            if decision is None:
                continue
            if decision.model.id in tried_models:
                continue

            attempts = int(payload.get("fallback_attempts", 0)) + 1
            tried_out = sorted(tried_models | {decision.model.id, current_model_id} - {""})
            fallback_extra = {
                "fallback_attempts": attempts,
                "fallback_from_adapter": failed_adapter,
                "fallback_from_model": current_model_id or None,
                "tried_models": tried_out,
            }
            if _is_lane_adapter_lock(payload):
                fallback_extra["allowed_adapters"] = [decision.model.adapter]
            if (
                reason == RUN_STATUS_ERROR
                and decision.model.adapter == failed_adapter
            ):
                fallback_extra["run_status_error_same_adapter_reroutes"] = (
                    run_status_same_adapter_reroutes + 1
                )
            new_payload = merge_routing_payload(
                payload,
                decision,
                fallback_extra,
                registry=registry, previous_adapter=task.adapter,
            )
            requeued = replace(
                task,
                adapter=decision.model.adapter,
                payload=new_payload,
                status=TaskStatus.QUEUED,
                attempts=0,
                lease_owner=None,
                lease_expires_at=None,
                completed_at=None,
                updated_at=now_iso(),
            )
            self.store.save_task(requeued)

            artifact_payload = decision.to_artifact_payload(
                effective_billing=new_payload["billing"],
            )
            artifact_payload.update({key: new_payload.get(key) for key in
                                     ("registry_billing", "billing_source", "billing_evidence")})
            artifact_payload["route_revision"] = new_payload["route_revision"]
            artifact_payload["role"] = task.role
            artifact_payload["fallback_from_adapter"] = failed_adapter
            if current_model_id:
                artifact_payload["fallback_from_model"] = current_model_id
            artifact_payload["fallback_reason"] = reason
            artifact_payload["fallback_attempt"] = attempts
            artifact_payload["registry_path"] = str(registry_path)
            artifact_payload["registry_digest"] = registry_epoch
            self.store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router-fallback",
                    payload=artifact_payload,
                    confidence=0.9,
                    evidence=[
                        f"fallback_from:{failed_adapter}",
                        f"reason:{reason}",
                        f"to:{decision.model.id}",
                    ],
                )
            )
            self.store.emit(
                job.id,
                "router.auto_fallback",
                {
                    "task_id": task.id,
                    "role": task.role,
                    "from_adapter": failed_adapter,
                    "to_adapter": decision.model.adapter,
                    "to_model": decision.model.adapter_model_name,
                    "reason": reason,
                    "attempt": attempts,
                    "same_adapter": decision.model.adapter == failed_adapter,
                },
            )
            rerouted += 1
        return rerouted

    def _auto_escalate(
        self, job: Job, *, lease_seconds: int, worker_mode: str
    ) -> int:
        """Re-dispatch COMPLETE-but-low-confidence tasks one capability tier up.

        Static upfront routing can under-provision: a task that *looked* simple
        can turn out hard once a worker is in it, and the cheap model it was
        routed to will say so via a low-confidence VERIFICATION artifact. When a
        confidence threshold is configured (per-task ``payload.min_confidence``
        or ``$PUPPETMASTER_ESCALATE_CONFIDENCE``; **off by default** so the
        cost-saving promise holds unless the user opts in), this re-routes such a
        task to the cheapest *strictly stronger* funded + platform-enabled model
        and re-runs it before its result is accepted. Bounded by
        :data:`_MAX_ESCALATION_ATTEMPTS`; a task already on the top tier (no
        stronger model exists) is left as-is. Returns the number of re-routes.
        """
        total = 0
        for _ in range(_MAX_ESCALATION_ATTEMPTS):
            rerouted = self._reroute_low_confidence(job)
            if not rerouted:
                break
            total += rerouted
            self.store.emit(job.id, "job.auto_escalate_round", {"rerouted": rerouted})
            self._run_workers_and_successors(
                job,
                self.store.list_tasks(job.id),
                lease_seconds=lease_seconds,
                worker_mode=worker_mode,
            )
        return total

    def _reroute_low_confidence(self, job: Job) -> int:
        """Re-queue each COMPLETE task whose verification confidence is below its
        configured threshold onto the cheapest strictly-stronger funded model.
        Returns the count re-queued (0 when nothing qualifies)."""
        from puppetmaster.platform_billing import detect_adapter_billing
        from puppetmaster.platform_lock import is_adapter_enabled
        from puppetmaster.preflight import adapter_cli_present
        from puppetmaster.routing_authority import load_current_registry
        from puppetmaster.scorecards import effective_capability_score
        from puppetmaster.router import (
            NoEligibleModelError,
            api_billing_allowed,
            route_task,
            signals_from_worker_spec,
        )

        billing_cache: dict[str, object] = {}

        def _funded(adapter: str) -> object:
            if adapter not in billing_cache:
                try:
                    billing_cache[adapter] = detect_adapter_billing(adapter)
                except Exception:
                    billing_cache[adapter] = None
            return billing_cache[adapter]

        rerouted = 0
        artifacts = self.store.list_artifacts(job.id)
        confidence_by_task = self._verification_confidence_by_task(artifacts)
        for task in self.store.list_tasks(job.id):
            if task.status != TaskStatus.COMPLETE:
                continue
            payload = task.payload or {}
            threshold = self._escalation_threshold(task)
            if threshold is None:
                continue  # feature not enabled for this task
            if int(payload.get("escalation_attempts", 0)) >= _MAX_ESCALATION_ATTEMPTS:
                continue
            # Only escalate work the router placed — don't override a model the
            # user pinned by hand (including stamped Cursor pins that also set
            # router_model_id for cost/audit).
            if _payload_has_explicit_model_pin(payload):
                continue
            # Work the router never placed has no bound registry to re-route
            # within; its own outcome stands.
            if not payload.get("registry_path") and not payload.get("router_model_id"):
                continue
            registry_path, bound_registry, registry_epoch = load_current_registry(
                payload
            )
            registry = [spec for spec in bound_registry if spec.is_routable]
            by_model_id = {spec.id: spec for spec in registry}
            current_model_id = payload.get("router_model_id")
            current_spec = by_model_id.get(current_model_id) if current_model_id else None
            if current_spec is None:
                continue
            confidence = confidence_by_task.get(task.id)
            if confidence is None or confidence >= threshold:
                continue

            allow_api = api_billing_allowed(payload)
            candidates = []
            for spec in registry:
                if not is_adapter_enabled(spec.adapter):
                    continue
                status = _funded(spec.adapter)
                if status is None or not getattr(status, "healthy", False):
                    continue
                if getattr(status, "billing", "unknown") == "api" and not allow_api:
                    continue
                if not adapter_cli_present(spec.adapter):
                    continue
                candidates.append(spec)
            if not candidates:
                continue

            # Demand strictly more role-effective capability than the current
            # model; global manual scores do not override qualified role cards.
            receipts = self._host_local_receipts()
            current_capability = effective_capability_score(
                current_spec,
                task.role,
                receipts=receipts,
                candidates=candidates,
            )
            signals = replace(
                signals_from_worker_spec(task),
                explicit_min_capability=current_capability + 1,
            )
            policy = payload.get("router_policy") or "balanced"
            try:
                decision = route_task(
                    signals,
                    candidates,
                    policy=policy,
                    local_receipts=receipts,
                    generation_presence=registry,
                )
            except NoEligibleModelError:
                continue
            # `balanced` degrades to the highest-available model when nothing
            # meets the floor — guard so we only act on a genuine upgrade.
            if (
                decision.model.id == current_model_id
                or effective_capability_score(
                    decision.model,
                    task.role,
                    receipts=receipts,
                    candidates=candidates,
                )
                <= current_capability
            ):
                continue

            attempts = int(payload.get("escalation_attempts", 0)) + 1
            new_payload = merge_routing_payload(
                payload,
                decision,
                {
                    "escalation_attempts": attempts,
                    "escalated_from_model": current_model_id,
                    "escalated_from_confidence": confidence,
                },
                registry=registry, previous_adapter=task.adapter,
            )
            requeued = replace(
                task,
                adapter=decision.model.adapter,
                payload=new_payload,
                status=TaskStatus.QUEUED,
                attempts=0,
                lease_owner=None,
                lease_expires_at=None,
                completed_at=None,
                updated_at=now_iso(),
            )
            self.store.save_task(requeued)

            artifact_payload = decision.to_artifact_payload(
                effective_billing=new_payload["billing"],
            )
            artifact_payload.update({key: new_payload.get(key) for key in
                                     ("registry_billing", "billing_source", "billing_evidence")})
            artifact_payload["route_revision"] = new_payload["route_revision"]
            artifact_payload["role"] = task.role
            artifact_payload["escalated_from_model"] = current_model_id
            artifact_payload["escalated_from_confidence"] = round(confidence, 3)
            artifact_payload["confidence_threshold"] = threshold
            artifact_payload["escalation_attempt"] = attempts
            artifact_payload["registry_path"] = str(registry_path)
            artifact_payload["registry_digest"] = registry_epoch
            self.store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router-escalation",
                    payload=artifact_payload,
                    confidence=0.9,
                    evidence=[
                        f"escalated_from:{current_model_id}",
                        f"confidence:{confidence:.2f}<{threshold:.2f}",
                        f"to:{decision.model.id}",
                    ],
                )
            )
            self.store.emit(
                job.id,
                "router.auto_escalate",
                {
                    "task_id": task.id,
                    "role": task.role,
                    "from_model": current_model_id,
                    "to_model": decision.model.id,
                    "confidence": round(confidence, 3),
                    "threshold": threshold,
                    "attempt": attempts,
                },
            )
            rerouted += 1
        return rerouted

    def _auto_review_escalate(
        self, job: Job, *, lease_seconds: int, worker_mode: str
    ) -> int:
        """Re-dispatch tasks a *review gate* rejected onto a stronger model.

        This is the objective counterpart to ``_auto_escalate``: where that
        keys off the worker's *self-reported* confidence (and is off by
        default), this keys off a binding judgment from a strictly-stronger
        model — the ``review`` GATE artifact's ``passed=False``. A rejected diff
        already FAILED the task at the gate; rather than leave the lackluster
        work dead, re-route it one capability tier up and let the better model
        redo it. On by default precisely because the trigger is objective, not a
        cheap model grading its own homework. Bounded by
        :data:`_MAX_ESCALATION_ATTEMPTS`."""
        total = 0
        for _ in range(_MAX_ESCALATION_ATTEMPTS):
            rerouted = self._reroute_failed_review(job)
            if not rerouted:
                break
            total += rerouted
            self.store.emit(job.id, "job.auto_review_escalate_round", {"rerouted": rerouted})
            self._run_workers_and_successors(
                job,
                self.store.list_tasks(job.id),
                lease_seconds=lease_seconds,
                worker_mode=worker_mode,
            )
        return total

    def _review_pending_reroute_ids(
        self, job: Job, *, artifacts: Optional[list[Artifact]] = None
    ) -> set[str]:
        """FAILED tasks a review gate rejected that still have escalation budget.

        These are *not* terminal failures — the post-worker review-escalation
        sweep will re-route them one tier up — so they must be excluded from the
        fail-closed verdict exactly like recoverable adapter-billing failures.
        Without this a review rejection would make ``_run_workers`` raise before
        :meth:`_auto_review_escalate` ever runs, and the better model would never
        get its turn. A task that has exhausted its attempts is omitted, so the
        job still fails loudly when even the strongest model can't pass review."""
        if artifacts is None:
            artifacts = self.store.list_artifacts(job.id)
        rejected = self._failed_review_task_ids(artifacts)
        if not rejected:
            return set()
        pending: set[str] = set()
        for task in self.store.list_tasks(job.id):
            payload = task.payload or {}
            if task.id not in rejected or task.status != TaskStatus.FAILED:
                continue
            if payload.get("review_loop"):
                from puppetmaster.quality_loop import review_loop_limit

                if int(payload.get("review_loop_attempts") or 0) < review_loop_limit(payload):
                    pending.add(task.id)
                continue
            if (
                payload.get("router_model_id")
                and not _payload_has_explicit_model_pin(payload)
                and int(payload.get("review_escalation_attempts", 0))
                < _MAX_ESCALATION_ATTEMPTS
            ):
                pending.add(task.id)
        return pending

    @staticmethod
    def _failed_review_task_ids(artifacts: list[Artifact]) -> set[str]:
        """Task ids whose latest ``review`` GATE artifact rejected the diff.

        A required review that never ran (no diff, no judge) fails its gate too.
        A stronger model does not help there.
        """
        latest: dict[str, tuple[str, bool]] = {}
        for artifact in artifacts:
            if artifact.type != ArtifactType.GATE:
                continue
            payload = artifact.payload or {}
            if payload.get("kind") != "review":
                continue
            previous = latest.get(artifact.task_id)
            if previous is None or artifact.created_at >= previous[0]:
                ran = payload.get("review_status") not in ("unavailable", "skipped", "independence_failed")
                latest[artifact.task_id] = (artifact.created_at, ran and not payload.get("passed"))
        return {task_id for task_id, (_, rejected) in latest.items() if rejected}

    def _reroute_failed_review(self, job: Job) -> int:
        """Re-queue each review-rejected task onto the cheapest strictly-stronger
        funded model. Returns the count re-queued (0 when nothing qualifies)."""
        from puppetmaster.preflight import DispatchReadiness
        from puppetmaster.routing_authority import load_current_registry
        from puppetmaster.scorecards import effective_capability_score
        from puppetmaster.router import (
            NoEligibleModelError,
            api_billing_allowed,
            route_task,
            signals_from_worker_spec,
        )

        artifacts = self.store.list_artifacts(job.id)
        failed_review = self._failed_review_task_ids(artifacts)
        if not failed_review:
            return 0

        ready = DispatchReadiness()

        rerouted = 0
        for task in self.store.list_tasks(job.id):
            if task.status != TaskStatus.FAILED or task.id not in failed_review:
                continue
            payload = task.payload or {}
            if payload.get("review_loop"):
                continue
            if int(payload.get("review_escalation_attempts", 0)) >= _MAX_ESCALATION_ATTEMPTS:
                continue
            # Only re-route work the router placed — never override a hand-pinned
            # model (the user chose it deliberately).
            if _payload_has_explicit_model_pin(payload):
                continue
            # Work the router never placed has no bound registry to re-route
            # within; its own outcome stands.
            if not payload.get("registry_path") and not payload.get("router_model_id"):
                continue
            registry_path, bound_registry, registry_epoch = load_current_registry(
                payload
            )
            registry = [spec for spec in bound_registry if spec.is_routable]
            by_model_id = {spec.id: spec for spec in registry}
            current_model_id = payload.get("router_model_id")
            current_spec = by_model_id.get(current_model_id) if current_model_id else None
            if current_spec is None:
                continue

            allow_api = api_billing_allowed(payload)
            candidates = [
                spec for spec in registry if ready(spec, allow_api_billing=allow_api)
            ]
            if not candidates:
                continue

            receipts = self._host_local_receipts()
            current_capability = effective_capability_score(
                current_spec,
                task.role,
                receipts=receipts,
                candidates=candidates,
            )
            signals = replace(
                signals_from_worker_spec(task),
                explicit_min_capability=current_capability + 1,
            )
            policy = payload.get("router_policy") or "balanced"
            try:
                decision = route_task(
                    signals,
                    candidates,
                    policy=policy,
                    local_receipts=receipts,
                    generation_presence=registry,
                )
            except NoEligibleModelError:
                continue
            if (
                decision.model.id == current_model_id
                or effective_capability_score(
                    decision.model,
                    task.role,
                    receipts=receipts,
                    candidates=candidates,
                )
                <= current_capability
            ):
                continue  # no genuine upgrade available — leave it FAILED

            attempts = int(payload.get("review_escalation_attempts", 0)) + 1
            new_payload = merge_routing_payload(
                payload,
                decision,
                {
                    "review_escalation_attempts": attempts,
                    "review_escalated_from_model": current_model_id,
                },
                registry=registry, previous_adapter=task.adapter,
            )
            requeued = replace(
                task,
                adapter=decision.model.adapter,
                payload=new_payload,
                status=TaskStatus.QUEUED,
                attempts=0,
                lease_owner=None,
                lease_expires_at=None,
                completed_at=None,
                updated_at=now_iso(),
            )
            self.store.save_task(requeued)

            artifact_payload = decision.to_artifact_payload(
                effective_billing=new_payload["billing"],
            )
            artifact_payload.update({key: new_payload.get(key) for key in
                                     ("registry_billing", "billing_source", "billing_evidence")})
            artifact_payload["route_revision"] = new_payload["route_revision"]
            artifact_payload["role"] = task.role
            artifact_payload["review_escalated_from_model"] = current_model_id
            artifact_payload["review_escalation_attempt"] = attempts
            artifact_payload["registry_path"] = str(registry_path)
            artifact_payload["registry_digest"] = registry_epoch
            self.store.save_artifact(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router-review-escalation",
                    payload=artifact_payload,
                    confidence=0.9,
                    evidence=[
                        f"review_rejected_on:{current_model_id}",
                        f"to:{decision.model.id}",
                    ],
                )
            )
            self.store.emit(
                job.id,
                "router.auto_review_escalate",
                {
                    "task_id": task.id,
                    "role": task.role,
                    "from_model": current_model_id,
                    "to_model": decision.model.id,
                    "attempt": attempts,
                },
            )
            rerouted += 1
        return rerouted

    @staticmethod
    def _escalation_threshold(task: Task) -> Optional[float]:
        """The confidence floor below which ``task`` should escalate, or ``None``
        when escalation is disabled (the default).

        Per-task ``payload.min_confidence`` wins; otherwise
        ``$PUPPETMASTER_ESCALATE_CONFIDENCE`` enables it globally. Both must be a
        float in ``(0, 1]`` to take effect."""
        payload = task.payload or {}
        raw = payload.get("min_confidence")
        if raw is None:
            raw = os.environ.get("PUPPETMASTER_ESCALATE_CONFIDENCE")
        if raw is None or raw == "":
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        return value if 0 < value <= 1 else None

    @staticmethod
    def _verification_confidence_by_task(
        artifacts: list[Artifact],
    ) -> dict[str, float]:
        latest: dict[str, tuple[str, float]] = {}
        for artifact in artifacts:
            if artifact.type != ArtifactType.VERIFICATION:
                continue
            previous = latest.get(artifact.task_id)
            if previous is None or artifact.created_at >= previous[0]:
                latest[artifact.task_id] = (artifact.created_at, artifact.confidence)
        return {task_id: confidence for task_id, (_, confidence) in latest.items()}

    def _latest_verification_confidence(
        self,
        job: Job,
        task_id: str,
        artifacts: Optional[list[Artifact]] = None,
    ) -> Optional[float]:
        """Confidence of the task's most recent VERIFICATION artifact (the run's
        own self-assessment), or ``None`` if it never emitted one."""
        if artifacts is None:
            artifacts = self.store.list_artifacts(job.id)
        return self._verification_confidence_by_task(artifacts).get(task_id)

    def _recoverable_failure_by_task(
        self,
        job: Job,
        artifacts: Optional[list[Artifact]] = None,
    ) -> dict[str, str]:
        """Map task_id -> recoverable failure class of the task's current attempt."""
        # An ``on_fail`` edge that was applied is final: no fallback multiplies it.
        settled = {task.id for task in self.store.list_tasks(job.id)
                   if task.status == TaskStatus.FAILED and task_failure_policy(task.payload) is not None
                   and not failure_policy_pending(task)}
        return {task_id: failure for task_id, failure
                in self.store.recoverable_failures(job.id, artifacts=artifacts).items() if task_id not in settled}

    def _incomplete_tasks_error(self, job: Job, allowed_task_ids: set[str]) -> RuntimeError:
        message = "swarm exited with incomplete tasks"
        parts = self._unfinished_tasks(job, allowed_task_ids)
        return RuntimeError(f"{message}: {'; '.join(parts)}" if parts else message)

    def _unfinished_tasks(self, job: Job, allowed_task_ids: Optional[set[str]] = None) -> list[str]:
        """Name each unfinished task with its status and the last failure a worker recorded.

        The bare message hid why a task ended FAILED: the worker's own
        ``worker.failed_task`` / ``worker.gate_failed`` event held the reason.
        """
        reasons: dict[str, str] = {}
        try:
            for event in self.store.read_events(job.id):
                if event.get("event") not in ("worker.failed_task", "worker.gate_failed"):
                    continue
                payload = event.get("payload") or {}
                task_id = str(payload.get("task_id") or "")
                reason = payload.get("error") or payload.get("failure") or payload.get("reason") or event["event"]
                if task_id:
                    reasons[task_id] = str(reason)[:300]
        except Exception:
            pass
        def _why(task: Task) -> str:
            if task.status != TaskStatus.FAILED or task.id not in reasons:
                return ""
            tried = (task.payload or {}).get("tried_models") or []
            models = f"; models tried: {', '.join(tried)}" if len(tried) > 1 else ""
            return f" ({reasons[task.id]}{models})"

        return [
            f"{task.role} {task.id} {task.status.value}{_why(task)}"
            for task in self.store.list_tasks(job.id)
            if task.status not in SATISFIED_TASK_STATUSES
            and (allowed_task_ids is None or task.id in allowed_task_ids)
        ]

    def _ready_tasks(self, job: Job, allowed_task_ids: set[str]) -> list[Task]:
        """The tasks that a worker can take or has. A Stop keeps a waiting task from its start."""
        tasks = self.store.list_tasks(job.id)
        by_id = {task.id: task for task in tasks}
        stopped = self.store.stopped_tasks(job.id, tasks)
        return [
            task for task in tasks
            if task.id in allowed_task_ids and (
                task.status == TaskStatus.RUNNING
                or (task.status == TaskStatus.QUEUED and task.id not in stopped
                    and self.store.dependencies_complete(task, by_id)))
        ]

    def _settle_end(self, job: Job, allowed_task_ids: set[str]) -> None:
        """No worker can go on: raise when the job failed or was stopped, else return.

        On a return, everything is complete, or the open failures are for the
        fallback sweeps or cost only their own part.
        """
        if self._should_fail_closed(job, allowed_task_ids):
            raise self._incomplete_tasks_error(job, allowed_task_ids)
        if self.store.stopped_tasks(job.id, self.store.list_tasks(job.id)):
            raise JobStopped(f"job {job.id} was stopped")

    @staticmethod
    def _fails_alone(task: Task, tasks: list[Task]) -> bool:
        """True when a failed task costs only its own part of the job.

        Not so when a task waits for it, or when its edge says ``abort``.
        """
        return (
            task.status == TaskStatus.FAILED
            and (task_failure_policy(task.payload) or {}).get("action") != "abort"
            and not any(task.id in other.depends_on and other.status not in SATISFIED_TASK_STATUSES
                        for other in tasks)
        )

    def _should_fail_closed(self, job: Job, allowed_task_ids: set[str]) -> bool:
        """Terminal-point verdict: should the orchestrator raise (fail the job)?

        Called after workers have exited and no recovery/unblock/next-task
        progress is possible. Raise when any incomplete task is *not* explained
        by a recoverable adapter-billing failure or a Stop: a genuinely stuck
        QUEUED/RUNNING task, a task blocked on a hard-failed upstream, or a hard
        error. A hard error that costs only its own part (``_fails_alone``) does
        not count while another task completed, but a refused review does.
        Recoverable-failed tasks and the tasks blocked behind them are left for
        the auto-fallback sweep (or surfaced in the stitched Alerts section)."""
        tasks = self.store.list_tasks(job.id)
        by_id = {t.id: t for t in tasks}
        recoverable = set(self._recoverable_failure_by_task(job)) | self._review_pending_reroute_ids(job)
        # An old failure does not excuse a task that waits or runs now.
        recoverable = {task.id for task in tasks if task.status == TaskStatus.FAILED and task.id in recoverable}
        recoverable |= self.store.stopped_tasks(job.id, tasks)
        succeeded = any(task.status == TaskStatus.COMPLETE for task in tasks)
        refused = self._failed_review_task_ids(self.store.list_artifacts(job.id))
        # An on_fail edge can still retry the task or let the tasks behind it run.
        recoverable |= {task.id for task in by_id.values() if failure_policy_pending(task)}

        def _blocked_on_recoverable(task: Task, seen: set[str]) -> bool:
            if task.id in seen:
                return False
            seen.add(task.id)
            for dep_id in task.depends_on:
                dep = by_id.get(dep_id)
                if dep is None or dep.status in SATISFIED_TASK_STATUSES:
                    continue
                if dep.id in recoverable:
                    return True
                if dep.status in _WAITS_BEHIND and _blocked_on_recoverable(dep, seen):
                    return True
            return False

        for task in by_id.values():
            if task.id not in allowed_task_ids or task.status in SATISFIED_TASK_STATUSES:
                continue
            if task.id in recoverable:
                continue
            if task.status in _WAITS_BEHIND and _blocked_on_recoverable(task, set()):
                continue
            if succeeded and task.id not in refused and self._fails_alone(task, tasks):
                continue
            return True
        return False

    def _daemon_settled(
        self,
        job: Job,
        allowed_task_ids: set[str],
        tasks: Optional[list[Task]] = None,
    ) -> bool:
        """True when no daemon/external worker can make further progress.

        Returns False while any task is QUEUED/RUNNING (work remains) or any
        BLOCKED task still has an upstream that could complete and unblock it —
        so the wait loop keeps polling. Returns True once everything is COMPLETE
        or terminally stuck (FAILED, or BLOCKED behind a terminal dep), letting
        the caller hand off to the auto-fallback sweep."""
        if tasks is None:
            tasks = self.store.list_tasks(job.id)
        by_id = {t.id: t for t in tasks}
        # A Stop keeps a waiting task from its start; a running one still has to end.
        ended = {t.id for t in tasks if t.status == TaskStatus.FAILED} | {
            t.id for t in tasks if t.status != TaskStatus.RUNNING
        } & self.store.stopped_tasks(job.id, tasks)

        def stuck(task: Task, seen: frozenset = frozenset()) -> bool:
            """Blocked behind a failed or stopped task, maybe with other blocked tasks between."""
            return task.status == TaskStatus.BLOCKED and task.id not in seen and any(
                d in ended or stuck(by_id[d], seen | {task.id})
                for d in task.depends_on if d in by_id
            )

        for task in by_id.values():
            if task.id not in allowed_task_ids or task.id in ended:
                continue
            if task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}:
                return False
            if task.status == TaskStatus.BLOCKED:
                deps = [by_id[d] for d in task.depends_on if d in by_id]
                if any(
                    d.status in {TaskStatus.QUEUED, TaskStatus.RUNNING, TaskStatus.BLOCKED}
                    and d.id not in ended and not stuck(d)
                    for d in deps
                ):
                    return False
        return True

    def _create_tasks(self, job: Job, specs: list[WorkerSpec]) -> list[Task]:
        specs, routing_decisions = self._apply_auto_routing(job, specs)
        specs = self._bind_explicit_model_pins(specs)
        self._enforce_platform_lock(job, specs)
        self._enforce_web_access(specs)
        # After the routing: where a worker starts does not make its task harder.
        from puppetmaster.web_starts import with_web_starts

        specs = with_web_starts(specs)
        created: list[Task] = []
        resumed_sessions: dict[str, str] = {}
        for spec in specs:
            payload = dict(spec.payload or {})
            from puppetmaster.failure_policy import normalize_failure_policy

            if spec.on_fail is not None:
                payload["failure_policy"] = normalize_failure_policy(spec.on_fail)
            elif "failure_policy" in payload:
                payload["failure_policy"] = normalize_failure_policy(
                    payload["failure_policy"]
                )
            # Every model-backed task must carry an executable reasoning
            # dialect before it is persisted. Auto-routed tasks already pass
            # through ``merge_routing_payload``; explicit model pins and
            # generated configs do not. Without this central stamp, a Codex
            # worker silently inherits the host config (for example xhigh)
            # instead of the Puppetmaster swarm default (medium).
            if spec.adapter in _MODEL_BACKED_ADAPTERS:
                from puppetmaster.model_registry import stamp_model_billing

                payload = stamp_model_billing(payload)
                apply_swarm_reasoning(payload, payload, adapter=spec.adapter)
            elif spec.adapter in NO_EFFORT_ADAPTERS:
                # No per-run effort control: record adapter_unsupported, and
                # let an enforced operator effort refuse the task, as routed
                # fx/local tasks already do.
                apply_swarm_reasoning(payload, payload, adapter=spec.adapter)
            # Optional acceptance_criteria: structured field wins; else parse an
            # explicit "Acceptance criteria:" block. Instruction text is unchanged.
            from puppetmaster.acceptance_criteria import normalize_acceptance_criteria, parse_acceptance_criteria_block

            if not normalize_acceptance_criteria(payload.get("acceptance_criteria")):
                # A list of blank lines is no list: it must not hide the block.
                criteria = parse_acceptance_criteria_block(spec.instruction or "")
                if criteria:
                    payload["acceptance_criteria"] = criteria
            from puppetmaster.worker_resume import claim_resumed_session, resolve_worker_resume

            resume = resolve_worker_resume(self.store, payload, spec.adapter)
            if resume is not None:
                payload["resume"] = claim_resumed_session(resume, resumed_sessions, spec.role)
            created.append(Task(
                job_id=job.id,
                role=spec.role,
                instruction=spec.instruction,
                adapter=spec.adapter,
                payload=payload,
            ))

        # Several workers can share a role name ("research" for each part of a
        # question). Each spec is its own task, and a dependency on a shared
        # name waits for all of them.
        tasks_by_role: dict[str, list[Task]] = {}
        for task in created:
            tasks_by_role.setdefault(task.role, []).append(task)

        tasks = []
        for spec, base in zip(specs, created):
            # A job can start with a part of the known roles, so a role that it
            # does not have is no dependency.
            depends_on = list(dict.fromkeys(
                task.id
                for role in spec.depends_on_roles
                for task in tasks_by_role.get(role, ())
                if task is not base or len(tasks_by_role[role]) == 1
            ))
            initial_status = self._initial_task_status(depends_on)
            tasks.append(
                Task(
                    id=base.id,
                    job_id=base.job_id,
                    role=base.role,
                    instruction=base.instruction,
                    adapter=base.adapter,
                    payload=base.payload,
                    depends_on=depends_on,
                    status=initial_status,
                    created_at=base.created_at,
                    updated_at=base.updated_at,
                )
            )
        self._validate_task_graph(tasks)
        self.store.save_tasks(tasks)
        routed = self._emit_routing_artifacts(job, tasks, routing_decisions)
        for task in tasks:
            if task.id not in routed and task.payload.get("router_model_id"):
                self.store.save_artifact(Artifact(
                    job_id=job.id, task_id=task.id,
                    type=ArtifactType.VERIFICATION,
                    created_by="orchestrator", confidence=1.0,
                    evidence=["persisted task billing"],
                    payload={"check": "execution_billing", "result": "recorded",
                             "model_id": task.payload["router_model_id"],
                             "billing": task.payload["billing"],
                             "registry_digest": task.payload.get("registry_digest"),
                             **{key: task.payload.get(key) for key in
                                ("registry_billing", "billing_source", "billing_evidence")}},
                ))
        self._emit_predicted_conflicts(job, tasks)
        return tasks

    @staticmethod
    def _bind_explicit_model_pins(specs: list[WorkerSpec]) -> list[WorkerSpec]:
        """Resolve non-routed model pins before any task is persisted."""
        from puppetmaster.routing_authority import resolve_and_bind_explicit_pin

        bound: list[WorkerSpec] = []
        for spec in specs:
            payload = dict(spec.payload or {})
            if (
                payload.get("auto_route")
                or not str(payload.get("model") or payload.get("pinned_model") or "").strip()
                or spec.adapter not in _MODEL_BACKED_ADAPTERS
            ):
                bound.append(spec)
                continue
            bound.append(
                replace(
                    spec,
                    payload=resolve_and_bind_explicit_pin(
                        payload,
                        adapter=spec.adapter,
                    ),
                )
            )
        return bound

    def _final_job_status(self, job: Job) -> JobStatus:
        """COMPLETE only when at least one task actually completed and no Stop ended one.

        A swarm whose every worker failed (e.g. all fast-failed with
        ``no_model`` because routing found nothing) used to stitch and read
        COMPLETE -- a fully dead run rendered as green "done" at $0, the worst
        failure mode because it looks like success. Partial failure stays
        COMPLETE (the stitched summary carries the surviving findings). An
        ``on_fail: continue`` skip is a failure too; a cut or a gate skip is not.

        A job that the user stopped, or whose every open task the user cut, is
        CANCELLED: nothing went wrong in it."""
        tasks = self.store.list_tasks(job.id)
        if any(
            (artifact.payload or {}).get("failure") == "analysis_worker_diff"
            for artifact in self.store.list_artifacts(job.id)
        ):
            return JobStatus.FAILED
        if self.store.stopped_tasks(job.id, tasks):
            return JobStatus.CANCELLED

        def skipped_by(action: str) -> list[Task]:
            return [t for t in tasks if t.status == TaskStatus.SKIPPED
                    and (t.payload.get("failure_policy_last_decision") or {}).get("action") == action]

        succeeded = any(t.status == TaskStatus.COMPLETE for t in tasks)
        failed = any(t.status == TaskStatus.FAILED for t in tasks) or skipped_by("continue")
        if failed and not succeeded:
            self.store.emit(
                job.id,
                "job.all_tasks_failed",
                {"task_count": len(tasks)},
            )
            return JobStatus.FAILED
        return JobStatus.COMPLETE if succeeded or not skipped_by("cut") else JobStatus.CANCELLED

    def _enforce_analysis_no_worker_diff(self, job: Job, tasks: list[Task]) -> None:
        """Make read-only intent an orchestration postcondition.

        Adapter flags are defense in depth.  A worker-side snapshot is the
        authoritative attribution boundary: pre-existing dirty files are not a
        violation, but a diff attributed to an analysis worker is blocked.
        """
        violating = []
        for task in tasks:
            for artifact in self.store.list_artifacts(job.id):
                if artifact.task_id != task.id:
                    continue
                if (artifact.payload or {}).get("worker_diff_present"):
                    violating.append(task)
                    break
        if not violating:
            return
        representative = violating[0]
        self.store.emit(
            job.id,
            "analysis.worker_diff_blocked",
            {"task_ids": [task.id for task in violating]},
        )
        self.store.save_artifact(
            Artifact(
                job_id=job.id,
                task_id=representative.id,
                type=ArtifactType.VERIFICATION,
                created_by="orchestrator",
                confidence=1.0,
                evidence=["orchestrator:analysis-no-worker-diff", "worker_diff_present"],
                payload={
                    "adapter": "orchestrator",
                    "check": "analysis.no_worker_diff",
                    "result": "blocked",
                    "failure": "analysis_worker_diff",
                    "task_ids": [task.id for task in violating],
                },
            )
        )

    def _enforce_platform_lock(self, job: Job, specs: list[WorkerSpec]) -> None:
        """Kernel-level platform lock: refuse to create tasks on disabled adapters.

        Every dispatch path funnels through ``_create_tasks``, so this is the one
        gate that guarantees a lock-disabled platform never runs work -- even when
        a verb hardcodes its adapter or the router falls through without routing
        (e.g. no eligible model). Failing the job loudly beats silently running on
        a platform the user explicitly turned off (field report: an agentic-only
        lock still ran a swarm on Cursor because only routing consulted the lock).
        """
        from puppetmaster.platform_lock import (
            PlatformLockedError,
            enabled_adapters,
            is_adapter_enabled,
        )

        blocked = sorted({s.adapter for s in specs if not is_adapter_enabled(s.adapter)})
        if not blocked:
            return
        enabled = enabled_adapters()
        self.store.emit(
            job.id,
            "platform.locked",
            {"adapters": blocked, "enabled": sorted(enabled)},
        )
        raise PlatformLockedError(set(blocked), enabled)

    @staticmethod
    def _enforce_web_access(specs: list[WorkerSpec]) -> None:
        """Refuse a web task on an adapter with no web: its model would answer from memory."""
        from puppetmaster.adapters import wants_web
        from puppetmaster.adapters.registry import has_web_access, no_web_access_reason

        for spec in specs:
            if wants_web(spec.payload) and not has_web_access(spec.adapter):
                raise ValueError(f"role {spec.role!r}: {no_web_access_reason(spec.adapter)}")

    def _emit_predicted_conflicts(self, job: Job, tasks: list[Task]) -> None:
        """Warn at planning time when two tasks declare overlapping write-scopes
        (B3/C1) — overlapping hot files are the source of the hand-merge tax and
        cross-wave regressions. Best-effort; never blocks planning."""
        try:
            from puppetmaster.conflicts import predict_write_conflicts

            scoped = [
                (task.id, task.payload.get("write_scope") or [])
                for task in tasks
                if task.payload.get("write_scope")
            ]
            for conflict in predict_write_conflicts(scoped):
                self.store.emit(job.id, "conflict.predicted", conflict)
        except Exception:
            pass

    def _emit_routing_artifacts(
        self,
        job: Job,
        tasks: list[Task],
        routing_decisions: list[tuple[str, dict]],
    ) -> set[str]:
        """Persist one ROUTING artifact per auto-routed task; return the ids of these tasks.

        Done after task creation so the artifact carries the real
        ``task_id`` (rather than a placeholder), keeping the audit
        story consistent with the rest of the store.
        """
        routing_artifacts: list[Artifact] = []
        # Decisions are in the order of the tasks. A task of the same role that
        # was not routed has no revision, so it does not take a decision.
        waiting: dict[str, list[Task]] = {}
        for task in tasks:
            waiting.setdefault(task.role, []).append(task)
        for role, artifact_payload in routing_decisions:
            same_role = waiting.get(role) or []
            revision = artifact_payload.get("route_revision")
            model_id = artifact_payload.get("model_id")
            task = next((task for task in same_role
                         if task.payload.get("route_revision") == revision
                         and task.payload.get("router_model_id")
                         and model_id in (None, task.payload["router_model_id"])), None)
            if task is None:
                continue
            same_role.remove(task)
            routing_artifacts.append(
                Artifact(
                    job_id=job.id,
                    task_id=task.id,
                    type=ArtifactType.ROUTING,
                    created_by="router",
                    payload=artifact_payload,
                    confidence=0.9,
                    evidence=[
                        f"role:{role}",
                        f"policy:{artifact_payload.get('policy')}",
                        f"capability_needed:{artifact_payload.get('capability_needed')}",
                    ],
                )
            )
        if routing_artifacts:
            self.store.save_artifacts(routing_artifacts)
        return {artifact.task_id for artifact in routing_artifacts}

    def _last_routed_model_id(self, job: Job) -> Optional[str]:
        """Return the most recent ROUTING pick on this job, if any.

        Used for cache affinity across waves (later auto_route specs should
        stick to a sibling model that still meets capability). Best-effort.
        """
        try:
            lister = getattr(self.store, "list_artifacts_by_type", None)
            if lister is not None:
                arts = lister(ArtifactType.ROUTING, job_ids=[job.id])
            else:
                arts = [
                    artifact
                    for artifact in self.store.list_artifacts(job.id)
                    if getattr(artifact, "type", None) == ArtifactType.ROUTING
                ]
            if not arts:
                return None
            arts.sort(key=lambda artifact: getattr(artifact, "created_at", "") or "")
            payload = getattr(arts[-1], "payload", None) or {}
            model_id = payload.get("model_id")
            if model_id:
                return str(model_id)
        except Exception:
            return None
        return None

    def _apply_auto_routing(
        self, job: Job, specs: list[WorkerSpec]
    ) -> tuple[list[WorkerSpec], list[tuple[str, dict]]]:
        """Resolve ``payload.auto_route`` specs through the model router.

        Specs opt in by setting ``payload["auto_route"] = True``. When set:

        * The router picks a :class:`ModelSpec` based on the spec's role +
          instruction + payload overrides (``min_capability``,
          ``max_cost_usd``, ``required_tags``, ``routing_policy``).
        * The chosen ``adapter`` and model name are stamped into the
          spec so the existing adapter pipeline runs the right model
          without any further plumbing.
        * Routing decisions are returned so the caller can persist them
          as :class:`ArtifactType.ROUTING` artifacts after task creation
          (when real ``task_id``s exist).

        Specs that don't opt in are passed through unchanged. The
        router never silently overrides an explicit choice — opt-in
        only. Model-backed specs that opt in without an explicit model
        pin fail the job when the registry is empty or no model qualifies,
        instead of passing through to dispatch and surfacing ``no_model``
        later.
        """
        from puppetmaster.model_registry import (
            default_registry_path,
            load_registry,
            save_registry,
        )
        from puppetmaster.platform_billing import RegistryReconciliation, reconcile_registry
        from puppetmaster.router import (
            NoEligibleModelError,
            route_task,
            signals_from_worker_spec,
        )

        result: list[WorkerSpec] = []
        decisions: list[tuple[str, dict]] = []
        registry_cache: Optional[list] = None
        registry_authority_cache: Optional[list] = None
        registry_path: Optional[Path] = None
        registry_reconciliation: Optional[RegistryReconciliation] = None
        empty_registry_announced = False
        last_model_id = self._last_routed_model_id(job)
        for spec in specs:
            payload = dict(spec.payload or {})
            if not payload.get("auto_route"):
                result.append(spec)
                continue
            # auto_route is authoritative. Clear every stale explicit-pin and
            # prior-route identity before classification so an old pin cannot
            # suppress later fallback/escalation or override the fresh pick.
            prior_identity = {
                key: payload[key] for key in ("model", "router_model_id") if key in payload
            }
            for stale_key in (
                "model",
                "router_model_id",
                "pinned_model",
                "pinned_adapter_model_name",
            ):
                payload.pop(stale_key, None)
            spec = replace(spec, payload=payload)
            registry_path_override = payload.get("registry_path")
            requested_registry_path = (
                Path(str(registry_path_override)).expanduser().resolve()
                if registry_path_override
                else default_registry_path().expanduser().resolve()
            )
            if registry_cache is None or registry_path != requested_registry_path:
                registry_path = requested_registry_path
                registry_reconciliation = None
                from puppetmaster.live_catalog import refresh_registry_file

                discovery_report = refresh_registry_file(registry_path)
                if discovery_report.get("added"):
                    self.store.emit(job.id, "router.models_discovered", discovery_report)
                registry_cache = load_registry(registry_path)
                from puppetmaster.static_catalog import reconcile_agentic_catalog

                registry_before_agentic = list(registry_cache)
                registry_cache, agentic_report = reconcile_agentic_catalog(
                    registry_cache
                )
                if registry_cache != registry_before_agentic:
                    # Persist every refreshed authority, not only newly added
                    # models. Fallback reloads this exact bound epoch.
                    try:
                        save_registry(registry_cache, registry_path)
                    except Exception:
                        pass
                # Bind the same coherent registry epoch that supplied the
                # route. Later billing/CLI eligibility views may filter or
                # annotate candidates, but must not trigger a second authority
                # read that can race with registry replacement.
                registry_authority_cache = list(registry_cache)
                self._emit_agentic_catalog_event(job, agentic_report)
                if registry_cache:
                    registry_reconciliation = reconcile_registry(registry_cache)
                    registry_cache = registry_reconciliation.specs
                    if (
                        registry_reconciliation.upgraded
                        or registry_reconciliation.dropped
                    ):
                        self.store.emit(
                            job.id,
                            "router.registry_reconciled",
                            {
                                "upgraded": registry_reconciliation.upgraded,
                                "dropped": registry_reconciliation.dropped,
                            },
                        )
                    # Billing detection can't see an uninstalled CLI (a stale
                    # auth file keeps it "healthy"). Drop adapters whose binary
                    # isn't on PATH so the router never first-picks a model it
                    # can't launch — but never fail closed: if that would empty
                    # the registry (e.g. CI with no CLIs at all), keep it intact
                    # and let dispatch/fallback surface the precise error.
                    from puppetmaster.preflight import adapter_cli_present

                    installed = [
                        spec
                        for spec in registry_cache
                        if adapter_cli_present(spec.adapter)
                    ]
                    if installed and len(installed) < len(registry_cache):
                        missing = sorted(
                            {spec.adapter for spec in registry_cache}
                            - {spec.adapter for spec in installed}
                        )
                        self.store.emit(
                            job.id,
                            "router.adapter_cli_missing",
                            {"adapters": missing},
                        )
                        registry_cache = installed
            if not registry_cache:
                # No registry on disk yet (user hasn't run `models init`).
                # Local/shell adapters and explicit model pins may pass through;
                # model-backed auto-route specs must fail before dispatch.
                if not empty_registry_announced:
                    self.store.emit(
                        job.id,
                        "router.registry_empty",
                        {
                            "registry_path": str(registry_path)
                            if registry_path
                            else None,
                            "hint": (
                                "Run `python -m puppetmaster models init` "
                                "to enable per-task model routing."
                            ),
                        },
                    )
                    empty_registry_announced = True
                if _auto_route_must_resolve_model(spec):
                    raise NoEligibleModelError(
                        _auto_route_failure_message(
                            spec,
                            registry_path=registry_path,
                            reason="model registry is empty",
                        )
                    )
                result.append(spec)
                continue
            policy = payload.get("routing_policy") or "balanced"
            if not payload.get("skip_cache_affinity"):
                prefer = (
                    str(payload.get("prefer_model_id") or "").strip()
                    or last_model_id
                )
                if prefer:
                    payload["prefer_model_id"] = prefer
                    spec = replace(spec, payload=payload)
            signals = signals_from_worker_spec(replace(spec, payload={**payload, **prior_identity}))
            try:
                decision = route_task(
                    signals,
                    registry_cache,
                    generation_presence=registry_authority_cache,
                    policy=policy,
                    shadow_policy=payload.get("shadow_policy"),
                    local_receipts=self._host_local_receipts(),
                )
            except NoEligibleModelError as exc:
                self.store.emit(
                    job.id,
                    "router.no_eligible_model",
                    {
                        "role": spec.role,
                        "policy": policy,
                        "reason": str(exc),
                        "registry_path": str(registry_path) if registry_path else None,
                    },
                )
                if _auto_route_must_resolve_model(spec):
                    raise NoEligibleModelError(
                        _auto_route_failure_message(
                            spec,
                            registry_path=registry_path,
                            reason="no eligible model in registry",
                        )
                    ) from exc
                result.append(spec)
                continue

            from puppetmaster.routing_authority import bind_registry_authority

            authority_registry = list(registry_authority_cache or [])
            selected_authority = next(
                (
                    model
                    for model in authority_registry
                    if model.id == decision.model.id and model.is_routable
                ),
                None,
            )
            if selected_authority is None:
                from puppetmaster.routing_authority import RegistryAuthorityError

                raise RegistryAuthorityError(
                    "initial route selected a model absent or unroutable in "
                    f"the bound registry snapshot: {decision.model.id}"
                )
            new_payload = bind_registry_authority(
                merge_routing_payload(
                    {**payload, **prior_identity}, decision,
                    registry=authority_registry, previous_adapter=spec.adapter,
                ),
                registry_path,
                authority_registry,
            )
            routed_spec = replace(
                spec,
                adapter=decision.model.adapter,
                payload=new_payload,
            )
            result.append(routed_spec)

            artifact_payload = decision.to_artifact_payload(
                effective_billing=new_payload["billing"],
            )
            artifact_payload.update({key: new_payload.get(key) for key in
                                     ("registry_billing", "billing_source", "billing_evidence")})
            if registry_reconciliation and registry_reconciliation.dropped:
                artifact_payload["rejected"] = list(artifact_payload.get("rejected") or [])
                # When no adapter is healthy, reconcile keeps every row (fail
                # open): a kept row was not rejected, the chosen one least of all.
                kept = {kept_spec.id for kept_spec in registry_reconciliation.specs}
                listed = {str(item.get("id")) for item in artifact_payload["rejected"]
                          if isinstance(item, dict)}
                for entry in registry_reconciliation.dropped:
                    if entry["model_id"] in kept or entry["model_id"] in listed:
                        continue
                    listed.add(entry["model_id"])
                    artifact_payload["rejected"].append(
                        {"id": entry["model_id"], "reason": entry["reason"]}
                    )
            artifact_payload["route_revision"] = new_payload["route_revision"]
            artifact_payload["role"] = spec.role
            artifact_payload["registry_path"] = str(registry_path) if registry_path else None
            artifact_payload["registry_digest"] = new_payload["registry_digest"]
            decisions.append((spec.role, artifact_payload))
            last_model_id = decision.model.id

        return result, decisions

    def _with_retrieved_memory(
        self,
        specs: list[WorkerSpec],
        goal: str,
        *,
        job_id: Optional[str] = None,
    ) -> list[WorkerSpec]:
        if not any(_memory_injection_enabled(spec) for spec in specs):
            return specs
        memory = self.store.retrieve_memory(
            goal,
            max_age_days=_memory_max_age_days(),
            min_overlap=_memory_min_overlap(),
        )
        if not memory:
            return specs
        if job_id:
            try:
                from puppetmaster.memory_cost_log import record_memory_injection

                injected_roles = [
                    spec.role
                    for spec in specs
                    if _memory_injection_enabled(spec)
                ]
                record_memory_injection(
                    job_id=job_id,
                    record_count=len(memory),
                    memory=memory,
                    role=injected_roles[0] if len(injected_roles) == 1 else None,
                )
            except Exception:
                pass
        result: list[WorkerSpec] = []
        for spec in specs:
            if not _memory_injection_enabled(spec):
                result.append(spec)
                continue
            result.append(
                replace(
                    spec,
                    payload={
                        **spec.payload,
                        "retrieved_memory": memory,
                    },
                )
            )
        return result

    def _with_output_style(self, specs: list[WorkerSpec]) -> list[WorkerSpec]:
        """Prepend the optional Signal-maximizer directive to worker prompts.

        Mirrors ``_with_retrieved_memory``: a single adapter-agnostic seam that
        edits ``instruction`` (every adapter funnels through
        ``payload["prompt"] or instruction``). Off by default; gated by env or
        per-spec ``output_style`` / ``output_style_text``. The directive is a
        fixed block applied to every candidate model equally, and the router
        scores the task without it (``output_style.without_directive``).
        """
        from puppetmaster.output_style import CUSTOM

        result: list[WorkerSpec] = []
        for spec in specs:
            resolved = _resolved_output_style(spec)
            if resolved is None:
                result.append(spec)
                continue
            label, directive = resolved
            payload = {**spec.payload, "output_style": label}
            if label == CUSTOM:
                # The router finds the block by its text and leaves it out of the score.
                payload["output_style_text"] = directive
            if isinstance(payload.get("prompt"), str) and payload["prompt"]:
                # Adapters send payload.prompt in place of instruction.
                payload["prompt"] = f"{directive}\n\n{payload['prompt']}"
            result.append(
                replace(
                    spec,
                    instruction=f"{directive}\n\n{spec.instruction}",
                    payload=payload,
                )
            )
        return result

    def _with_injected_skills(
        self, job: Job, specs: list[WorkerSpec]
    ) -> list[WorkerSpec]:
        """Hand opt-in workers the user's live Hermes skills (skill -> worker).

        The return leg of the learn flywheel and a SECOND CONSUMER of the
        trusted-planner injection seam (mirrors ``_with_retrieved_memory``).
        Runs BEFORE ``_create_tasks`` -> ``_apply_auto_routing`` so the per-turn
        packet cost is folded into ``estimated_tokens_in`` pre-route — which the
        router reads directly (``router.estimate_tokens_in``) for both the chosen
        model's cost and the savings baseline, keeping the receipt honest by
        construction. Selection is instruction -> skill-description (available
        pre-route, so no circular dependency). Off by default.

        See ``docs/specs/hermes-skill-injection.md``.
        """
        if not any(_skill_injection_enabled(spec) for spec in specs):
            return specs

        from puppetmaster.router import estimate_tokens_in, signals_from_worker_spec
        from puppetmaster.skill_injection import (
            DEFAULT_SKILL_COUNT_CAP,
            DEFAULT_SKILL_TOKEN_BUDGET,
            discover_hermes_skills,
            estimate_tokens,
            packet_from_docs,
            render_skill_packet_from_docs,
            select_skills_for_task,
        )

        skills = discover_hermes_skills()
        if not skills:
            # Observable failure, not a silent no-op: if Hermes reorganized skill
            # storage (the one coupling point), this surfaces in the ledger.
            self.store.emit(
                job.id,
                "skills.none_discovered",
                {"hint": "injection enabled but no live Hermes skills were found"},
            )
            return specs

        token_budget = _env_int(_SKILL_TOKEN_BUDGET_ENV, DEFAULT_SKILL_TOKEN_BUDGET)
        max_count = _env_int(_SKILL_COUNT_CAP_ENV, DEFAULT_SKILL_COUNT_CAP)

        result: list[WorkerSpec] = []
        for spec in specs:
            if not _skill_injection_enabled(spec):
                result.append(spec)
                continue
            selected = select_skills_for_task(
                spec.instruction, skills,
                token_budget=token_budget, max_count=max_count,
            )
            if not selected:
                result.append(spec)
                continue
            packet_tokens = estimate_tokens(render_skill_packet_from_docs(selected))
            existing = spec.payload.get("estimated_tokens_in")
            base = (
                existing
                if existing is not None
                else estimate_tokens_in(signals_from_worker_spec(spec))
            )
            result.append(
                replace(
                    spec,
                    payload={
                        **spec.payload,
                        "injected_skills": packet_from_docs(selected),
                        "estimated_tokens_in": base + packet_tokens,
                    },
                )
            )
            self.store.emit(
                job.id,
                "skills.injected",
                {
                    "role": spec.role,
                    "skills": [skill.name for skill in selected],
                    "packet_tokens": packet_tokens,
                },
            )
        return result

    @staticmethod
    def _initial_task_status(depends_on: list[str]) -> TaskStatus:
        return TaskStatus.BLOCKED if depends_on else TaskStatus.QUEUED

    @staticmethod
    def _validate_task_graph(tasks: list[Task]) -> None:
        task_ids = {task.id for task in tasks}
        for task in tasks:
            if task.id in task.depends_on:
                raise ValueError(f"task cannot depend on itself: {task.id}")
            missing = set(task.depends_on) - task_ids
            if missing:
                raise ValueError(f"task has missing dependencies: {task.id}")

        visiting: set[str] = set()
        visited: set[str] = set()
        by_id = {task.id: task for task in tasks}

        def visit(task_id: str) -> None:
            if task_id in visited:
                return
            if task_id in visiting:
                raise ValueError("task dependency graph contains a cycle")
            visiting.add(task_id)
            for dependency_id in by_id[task_id].depends_on:
                visit(dependency_id)
            visiting.remove(task_id)
            visited.add(task_id)

        for task in tasks:
            visit(task.id)

    def _run_workers_and_successors(
        self,
        job: Job,
        tasks: list[Task],
        lease_seconds: int = 5,
        allowed_task_ids: Optional[set[str]] = None,
        worker_mode: str = "subprocess",
    ) -> None:
        """Run the ready set, then any steering successors those workers spawned."""
        from puppetmaster.steering import spawn_successors_for_job

        self._run_workers(
            job,
            tasks,
            lease_seconds=lease_seconds,
            allowed_task_ids=allowed_task_ids,
            worker_mode=worker_mode,
        )
        for _ in range(8):
            spawn_successors_for_job(self.store, job.id)
            extra = [
                task
                for task in self.store.list_tasks(job.id)
                if task.status in {TaskStatus.QUEUED, TaskStatus.RUNNING}
                and (task.payload or {}).get("steering_successor")
            ]
            if not extra:
                break
            extra_ids = {task.id for task in extra}
            if allowed_task_ids is not None:
                extra_ids |= set(allowed_task_ids)
            self._run_workers(
                job,
                extra,
                lease_seconds=lease_seconds,
                allowed_task_ids=extra_ids,
                worker_mode=worker_mode,
            )

    def _quality_review_repair(
        self, job: Job, *, lease_seconds: int, worker_mode: str
    ) -> int:
        """Same-adapter dirty repair for opt-in ``review_loop`` tasks."""
        from puppetmaster.quality_loop import maybe_requeue_review_repair

        total = 0
        for _ in range(10):
            repaired = maybe_requeue_review_repair(self.store, job.id)
            if not repaired:
                break
            total += len(repaired)
            self.store.emit(
                job.id, "job.quality_review_repair_round", {"rerouted": len(repaired)}
            )
            self._run_workers_and_successors(
                job,
                repaired,
                lease_seconds=lease_seconds,
                worker_mode=worker_mode,
            )
        return total

    def _maybe_record_already_answered(
        self,
        job: Job,
        goal: str,
        specs: list[WorkerSpec],
        tasks: Optional[list[Task]] = None,
    ) -> None:
        """Observe-only V2 receipt on the launched analysis job. Never raises."""
        try:
            if swarm_mode(specs) != "analysis" or swarm_is_acting(specs):
                return
            from puppetmaster.jev.edges import record_already_answered_on_job

            cwd = ""
            for spec in specs or []:
                payload = getattr(spec, "payload", None) or {}
                candidate = payload.get("cwd")
                if candidate:
                    cwd = str(candidate)
                    break
            if not cwd:
                cwd = os.getcwd()
            task_id = ""
            if tasks:
                task_id = str(getattr(tasks[0], "id", "") or "")
            record_already_answered_on_job(
                self.store, job.id, goal, cwd, task_id=task_id
            )
        except Exception:
            return

    def _maybe_gate_conflict_auditor(self, job: Job) -> None:
        """Apply the conflict-auditor edge. Opt-in may skip that model call."""
        try:
            from puppetmaster.jev.edges import apply_ready_conflict_auditor_gates

            apply_ready_conflict_auditor_gates(self.store, job.id)
        except Exception:
            return

    def _run_workers(
        self,
        job: Job,
        tasks: list[Task],
        lease_seconds: int = 5,
        allowed_task_ids: Optional[set[str]] = None,
        worker_mode: str = "subprocess",
    ) -> None:
        self._ensure_store_schema()
        if worker_mode == "inline":
            self._run_inline_workers(
                job,
                tasks,
                lease_seconds=lease_seconds,
                allowed_task_ids=allowed_task_ids,
            )
            return
        if worker_mode == "daemon":
            self._wait_for_daemon_workers(job, tasks, allowed_task_ids=allowed_task_ids)
            return
        if worker_mode != "subprocess":
            raise ValueError(f"unsupported worker mode: {worker_mode}")

        if allowed_task_ids is None:
            allowed_task_ids = {task.id for task in tasks}
        tasks = self._ready_tasks(job, allowed_task_ids)
        if not tasks:
            self.store.refresh_blocked_tasks(job.id)
            tasks = self._ready_tasks(job, allowed_task_ids)
        if not tasks:
            return self._settle_end(job, allowed_task_ids)

        self._maybe_gate_conflict_auditor(job)
        tasks = self._ready_tasks(job, allowed_task_ids)
        if not tasks:
            return self._settle_end(job, allowed_task_ids)

        # One worker for each ready task: tasks can share a role name.
        roles = sorted(task.role for task in tasks)
        record_orchestrator_heartbeat(self.store, job.id)
        processes = [
            (role, self._spawn_worker(job.id, role, lease_seconds=lease_seconds))
            for role in roles
        ]
        try:
            self._await_workers(job, tasks, processes, lease_seconds=lease_seconds)

            if self.store.has_incomplete_tasks(job.id):
                recovered = self.store.recover_stale_tasks(job.id)
                unblocked = self.store.refresh_blocked_tasks(job.id)
                next_tasks = self._ready_tasks(job, allowed_task_ids)
                claimable = any(
                    task.status == TaskStatus.QUEUED for task in next_tasks
                )
                if recovered or unblocked or claimable:
                    self._run_workers(
                        job,
                        next_tasks,
                        lease_seconds=lease_seconds,
                        allowed_task_ids=allowed_task_ids,
                        worker_mode=worker_mode,
                    )
                elif next_tasks:
                    poll_interval = 0.2
                    remaining_lease = float(lease_seconds)
                    for task in next_tasks:
                        if task.lease_expires_at:
                            from puppetmaster.models import parse_iso

                            delta = (
                                parse_iso(task.lease_expires_at)
                                - datetime.now(timezone.utc)
                            ).total_seconds()
                            remaining_lease = min(remaining_lease, max(0.0, delta))
                    time.sleep(min(remaining_lease, poll_interval))
                    self._run_workers(
                        job,
                        next_tasks,
                        lease_seconds=lease_seconds,
                        allowed_task_ids=allowed_task_ids,
                        worker_mode=worker_mode,
                    )
                else:
                    self._settle_end(job, allowed_task_ids)
        finally:
            self._end_workers(job, processes)

    def _run_inline_workers(
        self,
        job: Job,
        tasks: list[Task],
        lease_seconds: int = 5,
        allowed_task_ids: Optional[set[str]] = None,
    ) -> None:
        if allowed_task_ids is None:
            allowed_task_ids = {task.id for task in tasks}
        with bind_state_dir(self.store.root):
            while True:
                record_orchestrator_heartbeat(self.store, job.id)
                self.store.recover_stale_tasks(job.id)
                self.store.refresh_blocked_tasks(job.id)
                self._maybe_gate_conflict_auditor(job)
                ready_tasks = self._ready_tasks(job, allowed_task_ids)
                if not ready_tasks:
                    # Either fully complete, or only recoverable adapter-billing
                    # failures remain — hand back to the auto-fallback sweep.
                    return self._settle_end(job, allowed_task_ids)

                roles = sorted(task.role for task in ready_tasks)
                completed = self._dispatch_inline_role_workers(
                    job, roles, lease_seconds=lease_seconds
                )
                if completed == 0:
                    # No progress and only recoverable failures left — stop spinning
                    # and let auto_fallback re-route on a funded adapter.
                    return self._settle_end(job, allowed_task_ids)

    def _dispatch_inline_role_workers(
        self,
        job: Job,
        roles: list[str],
        *,
        lease_seconds: int,
    ) -> int:
        """Run one idle loop per entry of *roles* at once; the sum drives no-progress exit.

        A role that several ready tasks share is in *roles* once for each of them.
        """
        if not roles:
            return 0

        def _run_role(role: str, number: int) -> int:
            suffix = "" if number == 1 else f"-{number}"
            try:
                runtime = WorkerRuntime(
                    store=self.store,
                    job_id=job.id,
                    role=role,
                    worker_id=f"worker-{role}-inline{suffix}",
                    lease_seconds=lease_seconds,
                )
                return runtime.run_until_idle()
            except Exception:
                raise
            except BaseException as exc:
                # SystemExit(77) is the crash_after_claim test hook. Inline
                # workers share the Marionette backend process — do not let
                # BaseException kill the host. Re-raise as Exception so
                # Orchestrator.run can mark the job failed.
                raise RuntimeError(
                    f"inline worker {role!r} aborted: {type(exc).__name__}: {exc}"
                ) from exc

        limit = max(1, _env_int(_INLINE_WORKERS_ENV, len(roles)))
        pool_size = min(len(roles), limit)
        keep = getattr(self.store, "keep_connections", nullcontext)
        with keep(), ThreadPoolExecutor(max_workers=pool_size) as executor:
            futures = [
                executor.submit(copy_context().run, _run_role, role, roles[:index].count(role) + 1)
                for index, role in enumerate(roles)
            ]
            completed = 0
            errors: list[BaseException] = []
            for future in futures:
                try:
                    completed += int(future.result() or 0)
                except Exception as exc:
                    errors.append(exc)
            if errors:
                raise errors[0]
            return completed

    def _wait_for_daemon_workers(
        self,
        job: Job,
        tasks: list[Task],
        allowed_task_ids: Optional[set[str]] = None,
    ) -> None:
        if allowed_task_ids is None:
            allowed_task_ids = {task.id for task in tasks}
        timeout_seconds = self._worker_wait_timeout(tasks)
        deadline = time.monotonic() + timeout_seconds
        self.store.emit(
            job.id,
            "job.waiting_for_daemon_workers",
            {"timeout_seconds": timeout_seconds},
        )
        while time.monotonic() < deadline:
            record_orchestrator_heartbeat(self.store, job.id)
            self.store.recover_stale_tasks(job.id)
            self.store.refresh_blocked_tasks(job.id)
            all_tasks = self.store.list_tasks(job.id)
            if any(task.id in allowed_task_ids for task in all_tasks) and self._daemon_settled(
                job, allowed_task_ids, tasks=all_tasks
            ):
                return self._settle_end(job, allowed_task_ids)
            asked = time.monotonic()
            time.sleep(0.2)
            deadline += _paused_seconds(asked, 0.2)
        raise RuntimeError("timed out waiting for daemon workers")

    def _run_prerequisites(
        self,
        job: Job,
        tasks: list[Task],
        target_role: str,
        lease_seconds: int = 5,
    ) -> None:
        # Tasks can share a role name; each one needs its own prerequisites.
        needed = {
            dependency.id: dependency
            for target in tasks if target.role == target_role
            for dependency in self._dependency_closure(tasks, target.id)
        }
        if not needed:
            return
        dependencies = list(needed.values())
        roles = sorted(task.role for task in dependencies)
        self._ensure_store_schema()
        processes = [
            (role, self._spawn_worker(job.id, role, lease_seconds=lease_seconds))
            for role in roles
        ]
        try:
            self._await_workers(
                job, dependencies, processes, lease_seconds=lease_seconds,
                phase="prerequisite worker",
                timeout=self._worker_wait_timeout(dependencies),
            )
        finally:
            # If a wait timed out or a prerequisite failed mid-batch, don't
            # leave the remaining workers running as orphans — terminate (then
            # kill) any that are still alive so they don't outlive the job.
            self._end_workers(job, processes)

    @staticmethod
    def _dependency_closure(tasks: list[Task], task_id: str) -> list[Task]:
        by_id = {task.id: task for task in tasks}
        collected: dict[str, Task] = {}

        def collect(current_id: str) -> None:
            for dependency_id in by_id[current_id].depends_on:
                if dependency_id in collected:
                    continue
                collected[dependency_id] = by_id[dependency_id]
                collect(dependency_id)

        collect(task_id)
        return list(collected.values())

    def _spawn_worker(
        self,
        job_id: str,
        role: str,
        lease_seconds: int = 5,
        crash_after_claim: bool = False,
    ) -> subprocess.Popen:
        command = module_argv(
            "puppetmaster.worker_runtime",
            "--state-dir",
            str(self.store.root),
            "--backend",
            self.store.backend_name,
            "--job-id",
            job_id,
            "--role",
            role,
            "--lease-seconds",
            str(lease_seconds),
        )
        if crash_after_claim:
            command.append("--crash-after-claim")
        # Always hand the worker (and any agent it spawns) a PYTHONPATH that puts
        # this install first, so a self-served `python -m puppetmaster codegraph`
        # can't resolve a stale pip build that lacks the subcommand (#4).
        from puppetmaster.codegraph import inject_worker_cli_env

        env = inject_worker_cli_env(dict(os.environ))
        stamp_worker_env(env, job_id=job_id, role=role)
        if self._traceparent:
            env["TRACEPARENT"] = self._traceparent
            env["PUPPETMASTER_TRACEPARENT"] = self._traceparent
        return subprocess.Popen(command, env=env)

    def _await_workers(
        self,
        job: Job,
        tasks: list[Task],
        processes: list[tuple[str, subprocess.Popen]],
        *,
        lease_seconds: int,
        phase: str = "worker",
        timeout: Optional[float] = None,
    ) -> None:
        """Wait for every worker; respawn roles whose worker never attached.

        ``timeout`` is a fixed limit for each worker. Without it, a worker that
        shows progress gets more time (``_wait_for_worker``).

        A worker that exits ``WORKER_ATTACH_FAILED_EXIT`` claimed nothing, so its
        role is respawned (bounded). Other failures are raised only after every
        sibling has finished: raising on the first one used to terminate
        siblings mid-task and strand their tasks ``running`` on a dead lease.
        A worker whose task ``_fails_alone`` does not end a job that has other work.
        ``processes`` gains the respawned workers so the caller's cleanup sees them.
        """
        from puppetmaster.worker_runtime import WORKER_ATTACH_FAILED_EXIT

        respawns: dict[str, int] = {}
        failure: Optional[RuntimeError] = None
        blamed: list[list[Task]] = []
        # Each worker that ended badly, with the tasks that failed with it.
        lost: dict[subprocess.Popen, list[Task]] = {}

        def settle_ended() -> None:
            # A dead worker looks alive until its parent polls it. It then keeps
            # its command and its workspace claim, and the worker that is waited
            # for can be the one that queues for that claim.
            for ended_role, ended in processes:
                if ended.poll() and ended not in lost:
                    lost[ended] = self._fail_tasks_of_dead_worker(job, ended_role, ended)

        index = 0
        while index < len(processes):
            role, process = processes[index]
            index += 1
            try:
                if timeout is None:
                    self._wait_for_worker(process, job, tasks, settle_ended)
                else:
                    self._wait_beside(process, timeout, settle_ended)
            except (RuntimeError, subprocess.TimeoutExpired):
                # The job fails here, and the tasks of its workers end with them.
                self._end_workers(job, processes)
                for ended_role, ended in processes:
                    if ended.returncode:
                        self._fail_tasks_of_dead_worker(job, ended_role, ended)
                raise
            if process.returncode == 0:
                continue
            attempts = respawns.get(role, 0)
            if process.returncode == WORKER_ATTACH_FAILED_EXIT and attempts < _ATTACH_RESPAWN_LIMIT:
                respawns[role] = attempts + 1
                self.store.emit(job.id, "worker.attach_respawned", {
                    "role": role, "attempt": attempts + 1, "pid": process.pid,
                })
                time.sleep(0.2 * (attempts + 1))
                processes.append((role, self._spawn_worker(job.id, role, lease_seconds=lease_seconds)))
                continue
            settle_ended()
            if lost[process] and all(map(failure_policy_pending, lost[process])):
                continue  # The ``on_fail`` edge decides.
            if failure is None:
                failure = self._worker_exit_error(job.id, role, process, phase=phase)
            blamed.append(lost[process])
        if failure is None:
            return
        current = self.store.list_tasks(job.id)
        others = any(task.status not in (TaskStatus.FAILED, TaskStatus.SKIPPED) for task in current)
        if not others or not all(held and all(self._fails_alone(task, current) for task in held) for held in blamed):
            raise failure

    def _fail_tasks_of_dead_worker(self, job: Job, role: str, process: subprocess.Popen) -> list[Task]:
        """Fail the tasks that an ended worker still holds, and give them."""
        from puppetmaster.worker_runtime import worker_id_for

        stop_orphans(self.store.job_dir(job.id))
        # The worker can end after it stored its result and before the status.
        self.store.reconcile_completions(job.id)
        owner = worker_id_for(role, process.pid)
        held = [
            task for task in self.store.list_tasks(job.id)
            if task.status == TaskStatus.RUNNING and task.lease_owner == owner
        ]
        failed = []
        for task in held:
            failed.append(self.store.update_task_status(task, TaskStatus.FAILED, worker_id=owner))
            self.store.emit(job.id, "worker.failed_task", {
                "worker_id": owner, "task_id": task.id, "role": task.role, "failure": "worker_exited",
                "error": f"the worker process ended with exit code {process.returncode}",
            })
        return failed

    def _end_workers(self, job: Job, processes: list[tuple[str, subprocess.Popen]]) -> None:
        """Stop each worker that still runs, and the command that a killed one left."""
        for _role, process in processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        continue
        stop_orphans(self.store.job_dir(job.id))

    def _worker_exit_error(
        self,
        job_id: str,
        role: str,
        process: subprocess.Popen,
        *,
        phase: str = "worker",
    ) -> RuntimeError:
        """Include the worker's durable failure traceback when one exists."""
        message = f"{phase} {role!r} failed with exit code {process.returncode}"
        expected = f"startup_error-worker-{role}-{process.pid}.log"
        task_dir = self.store.job_dir(job_id) / "tasks"
        try:
            error_file = next(
                path for path in task_dir.glob("startup_error-*.log")
                if path.name == expected
            )
            detail = error_file.read_text(encoding="utf-8", errors="replace").strip()
        except (OSError, StopIteration):
            detail = ""
        if detail:
            message += f"\n{detail[-8000:]}"
        return RuntimeError(message)

    @staticmethod
    def _worker_wait_timeout(tasks: list[Task]) -> int:
        """The supervisor's base wait: never shorter than a worker's own timeout.

        An explicit ``timeout_seconds`` is used as given. Without one, the bound
        is what the task's adapter applies (Codex 600 s): the old 30 s guess made
        the base 90 s and the hard cap 270 s, so the supervisor killed workers
        before their adapter timed out.
        """
        task_timeouts = []
        for task in tasks:
            if "timeout_seconds" in task.payload:
                resolved = _whole_seconds(task.payload["timeout_seconds"])
            else:
                resolved = _adapter_timeout(task)
            if resolved is not None:
                task_timeouts.append(resolved)
        return max([60, *task_timeouts]) + 30

    def _ensure_store_schema(self) -> None:
        """Supervisor-only schema ensure before workers attach or spawn."""
        ensure = getattr(self.store, "ensure_schema", None)
        if callable(ensure):
            ensure()

    def _tick_supervisor_recovery(self, job: Job) -> None:
        """Reclaim stale short-lease workers and unblock while the supervisor waits."""
        self.store.recover_stale_tasks(job.id)
        self.store.refresh_blocked_tasks(job.id)

    @staticmethod
    def _worker_hard_cap(tasks: list[Task], base_timeout: int) -> int:
        """The absolute ceiling a worker may run to even while showing progress.

        A4: a worker actively making progress past its base timeout (e.g. a long
        but legitimate e2e verify phase) is extended rather than SIGKILL'd, but
        only up to this cap so a wedged-yet-heartbeating worker can't run forever.
        Honors an explicit ``payload.max_timeout_seconds``; otherwise 3x base.

        "Honors" used to mean ``max(base * 3, explicit)``, so an explicit cap
        could only ever *raise* the ceiling: asking for 1800s on a 630s base
        silently got you 1890s, and there was no way to bound a run more tightly
        than 3x. An explicit ceiling is now used as given, floored at
        ``base_timeout`` because a cap below the base would kill the worker
        before its own timeout and make ``timeout_seconds`` meaningless.
        """
        caps = [_whole_seconds(task.payload.get("max_timeout_seconds")) for task in tasks]
        explicit = [cap for cap in caps if cap is not None]
        if not explicit:
            return base_timeout * 3
        if len(explicit) < len(tasks):
            # A batch mixes roles. Any task without its own ceiling still keeps
            # the 3x default, so one role's tight cap can't silently strip the
            # extension headroom from a sibling that never asked for one.
            return max(base_timeout * 3, max(explicit))
        return max(base_timeout, max(explicit))

    def _job_progress_cursor(self, job_id: str) -> int:
        """Monotonic event cursor for a job — the cheap, backend-agnostic
        progress signal. A growing cursor between polls means the worker is
        still doing work (heartbeats, lease renewals, saved tasks/artifacts).

        Read this as **liveness, not productivity**. ``worker_runtime`` emits
        ``run.heartbeat`` + ``task.lease_renewed`` every couple of seconds for a
        worker's whole life, so any process that is still up advances the
        cursor. That is deliberate: a single agent turn can spend minutes inside
        one provider call and legitimately produce nothing else, so demanding
        artifacts here would SIGKILL exactly the long-but-healthy runs the
        extension exists to protect. The consequence is that the extension is
        granted to essentially every live worker, which makes ``hard_cap`` -- not
        ``base_timeout`` -- the number that decides when a run dies.

        Uses ``event_cursor`` (SQLite ``MAX(id)``, file backend's size-keyed
        cache) rather than ``len(read_events())`` so a long-running worker's
        wait loop stays O(1) per poll instead of re-reading and deserializing
        the entire event stream each tick — the SwarmStore cursor-read contract
        in AGENTS.md."""
        try:
            return self.store.event_cursor(job_id)
        except Exception:
            return 0

    @staticmethod
    def _wait_beside(
        process: subprocess.Popen, timeout: float, settle_ended: Optional[Callable[[], None]]
    ) -> None:
        """``process.wait(timeout)`` that calls ``settle_ended`` two times a second."""
        deadline = time.monotonic() + timeout
        while settle_ended is not None and deadline - time.monotonic() > 0.5:
            asked = time.monotonic()
            try:
                process.wait(timeout=0.5)
                return
            except subprocess.TimeoutExpired:
                deadline += _paused_seconds(asked, 0.5)
                settle_ended()
        process.wait(timeout=max(0.0, deadline - time.monotonic()))

    def _wait_for_worker(
        self,
        process: subprocess.Popen,
        job: Job,
        tasks: list[Task],
        settle_ended: Optional[Callable[[], None]] = None,
    ) -> None:
        """Wait for a worker, extending past its base timeout only while it shows
        demonstrable progress, up to a hard cap (A4).

        The historical behavior — SIGKILL exactly at ``base_timeout`` — silently
        murdered long-but-legitimate verify phases mid-run, leaving partial edits
        and no rollback. Here a worker that keeps emitting events past the base
        timeout is granted extensions (with a ``worker.timeout_extended`` event)
        instead, while a genuinely wedged worker that goes quiet is still killed.
        """
        base_timeout = self._worker_wait_timeout(tasks)
        hard_cap = self._worker_hard_cap(tasks, base_timeout)
        poll = max(5, min(30, base_timeout // 4 or 5))
        start = time.monotonic()
        last_progress = self._job_progress_cursor(job.id)
        extended = False
        while True:
            self._tick_supervisor_recovery(job)
            elapsed = time.monotonic() - start
            wait_for = poll if elapsed < base_timeout else min(poll, max(1.0, hard_cap - elapsed))
            asked = time.monotonic()
            try:
                self._wait_beside(process, wait_for, settle_ended)
                return
            except subprocess.TimeoutExpired:
                # The limits count the time that this process ran. A worker that
                # was paused with it had no time to show progress.
                paused = _paused_seconds(asked, wait_for)
                start += paused
                elapsed = time.monotonic() - start
                if elapsed < base_timeout or (paused and elapsed < hard_cap):
                    continue
                progress = self._job_progress_cursor(job.id)
                progressed = progress > last_progress
                last_progress = progress
                if progressed and elapsed < hard_cap:
                    if not extended:
                        self.store.emit(
                            job.id,
                            "worker.timeout_extended",
                            {
                                "base_timeout_seconds": base_timeout,
                                "hard_cap_seconds": hard_cap,
                                "elapsed_seconds": int(elapsed),
                                "reason": (
                                    "worker process still alive and emitting "
                                    "events; will be killed at hard_cap_seconds"
                                ),
                            },
                        )
                        extended = True
                    continue
                # Which limit ended it, decided here where the real (float)
                # elapsed and the branch taken are both known. Deriving it later
                # from int(elapsed) vs hard_cap misclassifies a cap kill at
                # 269.7s as "went quiet".
                if hard_cap > base_timeout and elapsed >= hard_cap:
                    # The ceiling is what set this poll's wake deadline
                    # (`wait_for` is clamped to `hard_cap - elapsed`), so
                    # reaching it is a cap kill regardless of whether this
                    # particular poll happened to catch a heartbeat. Checked
                    # before `extended` because a ceiling within one poll of the
                    # base is hit on the first post-base check, so no extension
                    # is ever recorded -- and calling that "hit its base timeout
                    # without further progress" is exactly the misdescription
                    # this record exists to remove. The `hard_cap > base_timeout`
                    # guard keeps the degenerate equal case honest: with no
                    # extension window at all, the base is what ended it.
                    limit_hit = "hard_cap"
                elif extended:
                    limit_hit = "went_quiet_after_extension"
                else:
                    limit_hit = "base_timeout"
                raise self._kill_and_report_timeout(
                    process,
                    job,
                    tasks,
                    base_timeout,
                    elapsed_seconds=int(elapsed),
                    hard_cap_seconds=hard_cap,
                    extended=extended,
                    limit_hit=limit_hit,
                )

    def _kill_and_report_timeout(
        self,
        process: subprocess.Popen,
        job: Job,
        tasks: list[Task],
        timeout_seconds: int,
        *,
        elapsed_seconds: Optional[int] = None,
        hard_cap_seconds: Optional[int] = None,
        extended: bool = False,
        limit_hit: Optional[str] = None,
    ) -> RuntimeError:
        """Terminate a timed-out worker, emit the timeout event + blocked
        artifact, and return the error for the caller to raise.

        ``timeout_seconds`` is the *base* timeout. It used to be the only number
        reported, so an extended run that survived to the 3x hard cap still said
        "killed after 90s" -- off by a factor of three, and it hid the fact that
        an extension had been granted at all. ``elapsed_seconds`` is what
        actually happened; the base and the cap are reported alongside it so the
        message explains which limit was hit. The keyword arguments are optional
        so existing direct callers (and tests) keep working.
        """
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        self.store.emit(
            job.id,
            "worker.timed_out",
            {
                "returncode": process.returncode,
                "timeout_seconds": timeout_seconds,
                "base_timeout_seconds": timeout_seconds,
                "elapsed_seconds": elapsed_seconds,
                "hard_cap_seconds": hard_cap_seconds,
                "extended": extended,
                "limit_hit": limit_hit
                or self._timeout_limit_hit(elapsed_seconds, hard_cap_seconds, extended),
            },
        )
        self._emit_timeout_artifact(
            job,
            tasks,
            timeout_seconds,
            elapsed_seconds=elapsed_seconds,
            hard_cap_seconds=hard_cap_seconds,
            extended=extended,
            limit_hit=limit_hit,
        )
        return RuntimeError("worker process timed out")

    @staticmethod
    def _timeout_limit_hit(
        elapsed_seconds: Optional[int],
        hard_cap_seconds: Optional[int],
        extended: bool,
    ) -> str:
        """Which limit actually ended the run.

        Deliberately derived from ``elapsed`` against the cap, not from
        ``extended``. Because the progress signal is really a liveness signal
        (see ``_job_progress_cursor``), nearly every worker gets extended, so
        keying off that flag would report "hit the hard cap" for runs that went
        quiet far below it -- the same misreporting this record exists to fix.
        """
        # The cap can only be what ended a run that was extended past its base
        # timeout in the first place; an unextended kill is always the base.
        if not extended:
            return "base_timeout"
        if elapsed_seconds is not None and hard_cap_seconds is not None:
            # `elapsed_seconds` is int(float elapsed), so a kill at 269.7s
            # against a 270s cap arrives here as 269. Allow one second of
            # truncation rather than mislabelling a cap kill as "went quiet".
            if elapsed_seconds >= hard_cap_seconds - 1:
                return "hard_cap"
        return "went_quiet_after_extension"

    @staticmethod
    def _timeout_message(
        roles: list[str],
        timeout_seconds: int,
        elapsed_seconds: Optional[int],
        hard_cap_seconds: Optional[int],
        limit_hit: str,
        extended: bool = False,
    ) -> str:
        """One line saying how long the worker actually ran and which limit ended it."""
        ran = f"{elapsed_seconds}s" if elapsed_seconds is not None else f"{timeout_seconds}s"
        if limit_hit == "hard_cap":
            # `extended` is False when the ceiling sits within one poll of the
            # base: it is reached on the first post-base check, before any
            # extension is recorded. Saying "was extended" there would
            # contradict `extended: false` in the same payload.
            passed = (
                "was extended past its"
                if extended
                else "passed its"
            )
            limit = (
                f"it {passed} {timeout_seconds}s base timeout while still alive "
                f"and hit the {hard_cap_seconds}s hard cap"
            )
        elif limit_hit == "went_quiet_after_extension":
            limit = (
                f"it passed its {timeout_seconds}s base timeout while still alive "
                f"and was extended, then stopped emitting events before the "
                f"{hard_cap_seconds}s hard cap"
            )
        else:
            limit = f"it hit its {timeout_seconds}s base timeout without further progress"
        # Point at the knob that actually moves the deadline that was hit.
        # Raising timeout_seconds does nothing to a cap kill until it is pushed
        # past the ceiling.
        knob = (
            "raising the task's max_timeout_seconds, and timeout_seconds with it"
            if limit_hit == "hard_cap"
            else "raising the task's timeout_seconds"
        )
        return (
            f"Worker for roles {roles} was killed after {ran}: {limit}. "
            f"Results are partial and must not be trusted; re-run after {knob}, "
            f"or split the work."
        )

    def _emit_timeout_artifact(
        self,
        job: Job,
        tasks: list[Task],
        timeout_seconds: int,
        *,
        elapsed_seconds: Optional[int] = None,
        hard_cap_seconds: Optional[int] = None,
        extended: bool = False,
        limit_hit: Optional[str] = None,
    ) -> None:
        """Record an explicit *blocked* VERIFICATION artifact when a worker is
        killed on timeout.

        Without it a timed-out run leaves only a ``worker.timed_out`` event,
        which the quality assessment never reads — so a SIGKILL'd run (partial
        edits, no rollback) could masquerade as done if a stray artifact landed.
        A blocked verification forces ``assess_run_quality`` to classify the run
        untrustworthy and gives ``show`` a clear "I timed out" line. Best-effort:
        a failure to persist must not mask the original timeout error.
        """
        representative = tasks[0] if tasks else None
        if representative is None:
            return
        roles = sorted({task.role for task in tasks})
        resolved_limit = limit_hit or self._timeout_limit_hit(
            elapsed_seconds, hard_cap_seconds, extended
        )
        artifact = Artifact(
            job_id=job.id,
            task_id=representative.id,
            type=ArtifactType.VERIFICATION,
            created_by="orchestrator",
            confidence=0.9,
            evidence=[
                "orchestrator:worker-timeout",
                f"timeout_seconds:{timeout_seconds}",
                f"elapsed_seconds:{elapsed_seconds if elapsed_seconds is not None else timeout_seconds}",
            ],
            payload={
                "adapter": "orchestrator",
                "check": "worker.timeout",
                "result": "blocked",
                "failure": "worker_timeout",
                "roles": roles,
                "timeout_seconds": timeout_seconds,
                "base_timeout_seconds": timeout_seconds,
                "elapsed_seconds": elapsed_seconds,
                "hard_cap_seconds": hard_cap_seconds,
                "extended": extended,
                "limit_hit": resolved_limit,
                "message": self._timeout_message(
                    roles,
                    timeout_seconds,
                    elapsed_seconds,
                    hard_cap_seconds,
                    resolved_limit,
                    extended,
                ),
            },
        )
        try:
            self.store.save_artifact(artifact)
        except Exception:
            pass
