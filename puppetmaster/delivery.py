"""Shared lifecycle-to-delivery contract for CLI and MCP observers."""

from __future__ import annotations

from typing import Any, Iterable, Optional, Union

from puppetmaster.models import DeliveryVerdict, JobStatus, TaskStatus, task_is_satisfied


def unfinished_work(tasks: Iterable[Any]) -> dict[str, bool]:
    """The ``incomplete_tasks`` and ``partial`` facts of a job's tasks."""
    statuses = [task.status for task in tasks]
    unfinished = {status for status in statuses if not task_is_satisfied(status)}
    return {"incomplete_tasks": bool(unfinished),
            "partial": unfinished == {TaskStatus.FAILED} and TaskStatus.COMPLETE in statuses}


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

    ``partial``: each unfinished task failed, and another one completed.
    """
    raw = str(status)
    stale = list(stale_tasks)
    if raw in {str(JobStatus.QUEUED), str(JobStatus.RUNNING), str(JobStatus.STITCHING)}:
        verdict = DeliveryVerdict.PENDING
    elif raw != str(JobStatus.COMPLETE):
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
