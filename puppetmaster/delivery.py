"""Shared lifecycle-to-delivery contract for CLI and MCP observers."""

from __future__ import annotations

from typing import Any, Iterable, Optional, Union

from puppetmaster.models import DeliveryVerdict, JobStatus, TaskStatus, task_is_satisfied


def unfinished_work(tasks: Iterable[Any]) -> dict[str, bool]:
    """The ``incomplete_tasks`` and ``partial`` facts of a job's tasks."""
    unfinished = [task.status for task in tasks if not task_is_satisfied(task.status)]
    return {"incomplete_tasks": bool(unfinished),
            "partial": all(status == TaskStatus.FAILED for status in unfinished)}


def delivery_verdict(
    status: Union[JobStatus, str],
    *,
    quality: Optional[str] = None,
    stale_tasks: Iterable[str] = (),
    incomplete_tasks: bool = False,
    required_artifacts: bool = True,
    partial: bool = False,
) -> dict[str, Any]:
    """Return one conservative operator verdict without hiding raw status.

    ``partial``: each unfinished task failed, so the others' results are all there is.
    """
    raw = str(status)
    stale = list(stale_tasks)
    if raw in {str(JobStatus.QUEUED), str(JobStatus.RUNNING), str(JobStatus.STITCHING)}:
        verdict = DeliveryVerdict.PENDING
    elif raw in {str(JobStatus.FAILED), str(JobStatus.STALLED), str(JobStatus.CANCELLED)}:
        verdict = DeliveryVerdict.BLOCKED
    elif (
        stale
        or (incomplete_tasks and not partial)
        or not required_artifacts
        or quality is None
        or quality in {"blocked", "empty"}
    ):
        verdict = DeliveryVerdict.BLOCKED
    elif incomplete_tasks or quality in {"degraded", "untrusted"}:
        verdict = DeliveryVerdict.DEGRADED
    else:
        verdict = DeliveryVerdict.DELIVERED
    return {
        "verdict": str(verdict),
        "successful": verdict == DeliveryVerdict.DELIVERED,
        "status": raw,
        "quality": quality,
        "stale_task_ids": stale,
        "incomplete_tasks": bool(incomplete_tasks),
        "required_artifacts": bool(required_artifacts),
    }
