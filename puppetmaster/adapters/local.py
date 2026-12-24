from __future__ import annotations

import os
from pathlib import Path

from puppetmaster.cancellation import check_cancellation
from puppetmaster.models import Artifact, ArtifactType, Task, new_id
from puppetmaster.owned_command import run_owned_command
from puppetmaster.redaction import redact_secrets

from ._base import (
    _should_emit_patch_artifact,
    diff_source_payload,
    make_patch_artifact,
    verification_artifact,
)
from ._facade import facade
from ._streaming import _redacted_tail

class LocalAdapter:
    name = "local"

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        role_map = {
            "explore": self._explore,
            "architect": self._architect,
            "plan": self._plan,
            "implement": self._implement,
            "verify": self._verify,
            "redteam": self._redteam,
            "test": self._test,
        }
        return role_map.get(task.role, self._explore)(task, goal, worker_id)

    def _explore(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.FINDING,
                created_by=worker_id,
                confidence=0.9,
                evidence=["concept:independent-workers", "concept:structured-artifacts"],
                payload={
                    "claim": "The swarm should share durable state, not inherited transcript.",
                    "goal": goal,
                    "implication": "Workers can stay small, replayable, and independently replaceable.",
                },
            ),
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.FINDING,
                created_by=worker_id,
                confidence=0.84,
                evidence=["concept:redis-gunicorn-analogy"],
                payload={
                    "claim": "Redis/Gunicorn is a useful operating model for agent swarms.",
                    "implication": "Use streams, locks, worker runs, and artifacts as first-class objects.",
                },
            ),
        ]

    def _architect(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.DECISION,
                created_by=worker_id,
                confidence=0.88,
                evidence=["mvp:local-filesystem", "mvp:no-runtime-dependencies"],
                payload={
                    "decision": "Start with a file-backed store that mirrors Redis key spaces.",
                    "why": "It makes jobs, streams, artifacts, and memory inspectable before adding Redis.",
                    "next": "Swap the store adapter for Redis Streams when live coordination matters.",
                },
            ),
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.DECISION,
                created_by=worker_id,
                confidence=0.86,
                evidence=["rule:state-not-context"],
                payload={
                    "decision": "Synthesis reads JSON artifacts only.",
                    "why": "The final agent should not need raw worker transcripts to reconstruct state.",
                    "goal": goal,
                },
            ),
        ]

    def _plan(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        """Hermetic prewalk plan role: emit formattable decision/plan artifacts."""
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.DECISION,
                created_by=worker_id,
                confidence=0.9,
                evidence=["prewalk:local-plan", f"goal:{goal[:80]}"],
                payload={
                    "decision": f"Implement the goal with the smallest durable change: {goal}",
                    "why": (
                        "LocalAdapter plan role supplies a concrete decision/plan "
                        "artifact so hermetic prewalk handoff can inject it."
                    ),
                    "plan": [
                        "Inspect the relevant modules named by the goal",
                        "Apply the minimal code change that satisfies the goal",
                        "Run the focused verification implied by the goal",
                    ],
                    "files": [],
                    "goal": goal,
                },
            )
        ]

    def _implement(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.PATCH,
                created_by=worker_id,
                confidence=0.82,
                evidence=["module:orchestrator", "module:store", "module:stitcher"],
                payload={
                    "change": "Create a CLI that spawns role-specific workers and writes artifacts.",
                    "files": [
                        "puppetmaster/orchestrator.py",
                        "puppetmaster/store.py",
                        "puppetmaster/stitcher.py",
                    ],
                    "goal": goal,
                },
            )
        ]

    def _verify(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        """Hermetic prewalk verify role: emit a verification artifact."""
        return [
            verification_artifact(
                task=task,
                worker_id=worker_id,
                adapter="local",
                check=f"Verify goal satisfaction for: {goal}",
                result="designed",
                confidence=0.85,
                evidence=["prewalk:local-verify", "test:prewalk-handoff"],
                payload={
                    "goal": goal,
                    "summary": (
                        "LocalAdapter verify role confirms the implement stage "
                        "produced inspectable artifacts for the goal."
                    ),
                },
            )
        ]

    def _redteam(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.RISK,
                created_by=worker_id,
                confidence=0.8,
                evidence=["risk:artifact-quality"],
                payload={
                    "risk": "If workers emit vague prose, stitching collapses into summary theater.",
                    "mitigation": "Validate artifact type, confidence, evidence, and payload shape.",
                    "goal": goal,
                },
            ),
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.RISK,
                created_by=worker_id,
                confidence=0.76,
                evidence=["risk:write-conflicts"],
                payload={
                    "risk": "Independent workers can collide when touching the same scope.",
                    "mitigation": "Use locks for file scopes and promote memory only after synthesis.",
                },
            ),
        ]

    def _test(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            Artifact(
                job_id=task.job_id,
                task_id=task.id,
                type=ArtifactType.VERIFICATION,
                created_by=worker_id,
                confidence=0.81,
                evidence=["test:job-produces-artifacts", "test:stitcher-promotes-memory"],
                payload={
                    "check": "A run should produce tasks, artifacts, a stitched summary, and promoted memory.",
                    "result": "designed",
                    "goal": goal,
                },
            )
        ]


class ShellAdapter:
    name = "shell"

    def timeout_for(self, task: Task) -> int:
        """The timeout ``run`` applies to ``task``; the supervisor waits at least this long."""
        return int(task.payload.get("timeout_seconds", 30))

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        command = task.payload.get("command")
        if not isinstance(command, list) or not all(isinstance(part, str) for part in command):
            raise ValueError("shell adapter requires payload.command as a list of strings")

        timeout_seconds = self.timeout_for(task)
        cwd = task.payload.get("cwd")
        # A scoped shell node is a writer: its scope gate judges the delta it made.
        observe = Path(cwd or ".").resolve() if task.payload.get("write_scope") else None
        before = facade("git_snapshot")(observe) if observe else None
        try:
            returncode, stdout, stderr, interrupted = run_owned_command(
                command, cwd=str(Path(cwd)) if cwd else None, env=os.environ, owner=new_id("process"),
                timeout=timeout_seconds,
            )
            stdout, stderr = (text.replace("\r\n", "\n").replace("\r", "\n") for text in (stdout, stderr))
            if interrupted == "cancelled":
                check_cancellation()  # Raises: the worker settles the stopped task.
            if interrupted:
                return [
                    verification_artifact(
                        task=task,
                        worker_id=worker_id,
                        adapter="shell",
                        check=task.instruction,
                        result="failed",
                        confidence=0.7,
                        evidence=[f"command:{' '.join(command)}", "timeout"],
                        payload={
                            "returncode": None,
                            "failure": "timeout",
                            "stdout": _redacted_tail(stdout, 4000),
                            "stderr": _redacted_tail(stderr, 4000),
                            "timeout_seconds": timeout_seconds,
                        },
                    )
                ]
        except OSError as exc:
            # A missing executable or invalid cwd raises OSError
            # (FileNotFoundError/NotADirectoryError) before any output exists.
            # Surface a failed verification artifact instead of letting the
            # exception escape and crash the worker run.
            message = redact_secrets(f"{type(exc).__name__}: {exc}") or "spawn_error"
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="shell",
                    check=task.instruction,
                    result="failed",
                    confidence=0.7,
                    evidence=[f"command:{' '.join(command)}", "spawn_error"],
                    payload={
                        "returncode": None,
                        "failure": "spawn_error",
                        "executable": command[0] if command else None,
                        "cwd": str(cwd) if cwd else None,
                        "message": message,
                    },
                )
            ]
        attribution: dict = {}
        patch: list[Artifact] = []
        if before is not None:
            after = facade("git_snapshot")(
                observe, base_tree=str(before.get("tree") or "") or None, base_manifest=before.get("manifest"),
            )
            attribution = diff_source_payload(before, after)
            if _should_emit_patch_artifact(before, after):
                patch.append(make_patch_artifact(
                    task, worker_id, before, after, adapter="shell", status="applied",
                    change="Shell command changed files.", sidecar_name="shell",
                ))
        return [
            verification_artifact(
                task=task,
                worker_id=worker_id,
                adapter="shell",
                check=task.instruction,
                result="passed" if returncode == 0 else "failed",
                confidence=0.95 if returncode == 0 else 0.65,
                evidence=[f"command:{' '.join(command)}"],
                payload={
                    "returncode": returncode,
                    "stdout": _redacted_tail(stdout, 4000),
                    "stderr": _redacted_tail(stderr, 4000),
                    **attribution,
                },
            ),
            *patch,
        ]


class UnconfiguredProviderAdapter:
    def __init__(self, name: str, description: str) -> None:
        self.name = name
        self.description = description

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        return [
            verification_artifact(
                task=task,
                worker_id=worker_id,
                adapter=self.name,
                check=task.instruction,
                result="blocked",
                confidence=0.4,
                evidence=[f"adapter:{self.name}", "status:not-configured"],
                payload={
                    "message": (
                        f"{self.description} is a provider stub. Add a concrete adapter "
                        "implementation before using it for live work."
                    )
                },
            )
        ]

