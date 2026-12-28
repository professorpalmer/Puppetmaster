from __future__ import annotations

import http.client
import json
import os
import socket
import urllib.error
import urllib.request
from typing import Any

from puppetmaster import http_pool
from puppetmaster.cancellation import check_cancellation
from puppetmaster.codegraph import enrich_prompt_with_codegraph
from puppetmaster.failure import NOT_AUTHENTICATED, classify_openai_failure
from puppetmaster.invocation import current_attempt
from puppetmaster.models import Artifact, ArtifactType, Task
from puppetmaster.openai_security import (
    DEFAULT_OPENAI_BASE_URL,
    validate_openai_base_url_for_task,
)
from puppetmaster.redaction import redact_secrets

from ._base import verification_artifact
from ._facade import facade
from ._prompts import (
    prompt_with_memory,
    structured_prompt_for_task,
    with_job_brief,
)
from ._streaming import (
    _STDOUT_HEAD_CHARS,
    _STDOUT_TAIL_CHARS,
    _redacted_tail,
    capture_subprocess_stdout,
)
from .cursor import cursor_result_artifacts

DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"


def _count(value: object) -> Any:
    """A reported token count, or None when absent or not a non-negative int."""
    return value if type(value) is int and value >= 0 else None


class OpenAIAdapter:
    """Calls the OpenAI Chat Completions API directly via OPENAI_API_KEY.

    Mirrors CursorAdapter semantics: enrich the prompt with CodeGraph + promoted
    memory, demand a strict JSON artifact contract, then parse and emit the same
    finding/risk/decision artifacts that the rest of Puppetmaster reasons over.
    """

    name = "openai"
    accounts_invocations = True

    def timeout_for(self, task: Task) -> int:
        """The timeout ``run`` applies to ``task``; the supervisor waits at least this long."""
        return int(task.payload.get("timeout_seconds", 300))

    def run(self, task: Task, goal: str, worker_id: str) -> list[Artifact]:
        base_prompt = task.payload.get("prompt") or task.instruction
        cwd = task.payload.get("cwd")
        model = task.payload.get("model") or DEFAULT_OPENAI_MODEL
        prompt, codegraph_used = facade("enrich_prompt_with_codegraph")(
            prompt_with_memory(
                facade("with_repo_census")(
                    with_job_brief(
                        structured_prompt_for_task(task, prompt=base_prompt),
                        task,
                    ),
                    cwd,
                ),
                task,
            ),
            task_description=task.payload.get("codegraph_task") or task.instruction or goal,
            cwd=cwd,
            disabled=bool(task.payload.get("disable_codegraph", False)),
        )

        api_key = task.payload.get("openai_api_key") or os.environ.get("OPENAI_API_KEY")
        base_url = (
            task.payload.get("openai_base_url")
            or os.environ.get("OPENAI_BASE_URL")
            or DEFAULT_OPENAI_BASE_URL
        ).rstrip("/")
        organization = task.payload.get("openai_organization") or os.environ.get(
            "OPENAI_ORG_ID"
        )
        timeout_seconds = self.timeout_for(task)
        evidence_base = [
            "adapter:openai",
            f"model:{model}",
        ] + (["context:codegraph"] if codegraph_used else [])

        if not api_key:
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.5,
                    evidence=evidence_base + [NOT_AUTHENTICATED],
                    payload={
                        "returncode": None,
                        "model": model,
                        "failure": NOT_AUTHENTICATED,
                        "stderr": (
                            "OPENAI_API_KEY is not set. Export it or pass openai_api_key "
                            "in the task payload."
                        ),
                    },
                )
            ]

        base_url_error = validate_openai_base_url_for_task(base_url, task)
        if base_url_error is not None:
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.5,
                    evidence=evidence_base + ["untrusted_base_url"],
                    payload={
                        "returncode": None,
                        "model": model,
                        "failure": "untrusted_base_url",
                        "stderr": base_url_error,
                    },
                )
            ]

        body = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "response_format": {"type": "json_object"},
        }
        # Optional knobs — only included when the caller explicitly opts in.
        # OpenAI's GPT-5+ family deprecated `max_tokens` in favor of
        # `max_completion_tokens`. We send the new name by default and let
        # the caller force the legacy name for OpenAI-compatible providers
        # that still require it.
        max_completion = task.payload.get(
            "max_output_tokens",
            task.payload.get("max_completion_tokens", task.payload.get("max_tokens")),
        )
        if max_completion is not None:
            if task.payload.get("legacy_max_tokens"):
                body["max_tokens"] = int(max_completion)
            else:
                body["max_completion_tokens"] = int(max_completion)
        if "temperature" in task.payload:
            body["temperature"] = float(task.payload["temperature"])
        if task.payload.get("reasoning_effort"):
            body["reasoning_effort"] = str(task.payload["reasoning_effort"])

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "puppetmaster-openai-adapter",
        }
        if organization:
            headers["OpenAI-Organization"] = str(organization)

        request = urllib.request.Request(
            f"{base_url}/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

        try:
            from puppetmaster.invocation import invocation, check_external_dispatch

            with invocation(adapter="openai", model=model, billing="api") as capture:
                check_external_dispatch()
                with http_pool.urlopen(request, timeout=timeout_seconds) as response:
                    status_code = response.getcode()
                    try:
                        raw_body = response.read().decode("utf-8", errors="replace")
                    except Exception:
                        check_cancellation()  # A Stop closes the connection.
                        raise
                try:
                    response_data = json.loads(raw_body)
                except ValueError:
                    response_data = {}
                if not isinstance(response_data, dict):
                    response_data = {}
                capture.observe(response_data.get("usage"), cost_basis=(
                    "api_equivalent" if capture.billing == "plan"
                    else capture.billing or "unknown"), final=True)
        except urllib.error.HTTPError as exc:  # 4xx/5xx
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.55,
                    evidence=evidence_base + [f"http_status:{exc.code}"],
                    payload={
                        "returncode": exc.code,
                        "model": model,
                        "attempt_id": current_attempt(task),
                        "failure": classify_openai_failure(err_body, exc.code),
                        "stderr": _redacted_tail(err_body, 8000),
                    },
                )
            ]
        except (socket.timeout, TimeoutError):
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.55,
                    evidence=evidence_base + ["timeout"],
                    payload={
                        "returncode": None,
                        "model": model,
                        "attempt_id": current_attempt(task),
                        "failure": "timeout",
                        "stderr": f"OpenAI request exceeded {timeout_seconds}s",
                    },
                )
            ]
        except (OSError, http.client.HTTPException) as exc:
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.55,
                    evidence=evidence_base + ["network_error"],
                    payload={
                        "returncode": None,
                        "model": model,
                        "attempt_id": current_attempt(task),
                        "failure": "network_error",
                        "stderr": str(exc),
                    },
                )
            ]

        try:
            data = json.loads(raw_body)
            if not isinstance(data, dict):
                raise ValueError("the answer is no JSON object")
        except ValueError:
            return [
                verification_artifact(
                    task=task,
                    worker_id=worker_id,
                    adapter="openai",
                    check=task.instruction,
                    result="failed",
                    confidence=0.55,
                    evidence=evidence_base + ["malformed_response"],
                    payload={
                        "returncode": status_code,
                        "model": model,
                        "attempt_id": current_attempt(task),
                        "failure": "malformed_response",
                        "stderr": _redacted_tail(raw_body, 8000),
                    },
                )
            ]

        choices = data.get("choices")
        choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        result_text = str(message.get("content") or "").strip()
        finish_reason = (
            choice.get("finish_reason")
        )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        details = usage.get("prompt_tokens_details")
        cached_tokens = _count(details.get("cached_tokens")) if isinstance(details, dict) else None
        # An unreported count is unknown (unpriced), not a measured zero.
        prompt_tokens = _count(usage.get("prompt_tokens"))
        completion_tokens = _count(usage.get("completion_tokens"))
        total_tokens = _count(usage.get("total_tokens"))
        if total_tokens is None and prompt_tokens is not None and completion_tokens is not None:
            total_tokens = prompt_tokens + completion_tokens

        parsed_artifacts = cursor_result_artifacts(task, worker_id, result_text, adapter="openai")
        degraded = not parsed_artifacts
        failed = finish_reason not in (None, "stop", "length") and not parsed_artifacts

        stdout_capture = capture_subprocess_stdout(
            text=result_text,
            task=task,
            sidecar_name="openai_response",
        )

        verification = verification_artifact(
            task=task,
            worker_id=worker_id,
            adapter="openai",
            check=task.instruction,
            result=(
                "failed"
                if failed
                else "degraded"
                if degraded
                else "passed"
            ),
            confidence=0.55 if failed else 0.65 if degraded else 0.9,
            evidence=evidence_base + [f"finish:{finish_reason}"] if finish_reason else evidence_base,
            payload={
                "returncode": status_code,
                "model": model,
                "attempt_id": current_attempt(task),
                "finish_reason": finish_reason,
                "stdout": (redact_secrets(result_text) or "")[-_STDOUT_TAIL_CHARS:],
                "stderr": "",
                "stdout_capture": stdout_capture,
                "tokens_in": prompt_tokens,
                "tokens_out": completion_tokens,
                "tokens_total": total_tokens,
                # Input-inclusive cache reads, priced at the cache rate.
                **({"tokens_cached": cached_tokens} if cached_tokens is not None else {}),
                "failure": (
                    "unexpected_finish_reason"
                    if failed
                    else "empty_or_unstructured_openai_result"
                    if degraded
                    else None
                ),
            },
        )
        artifacts: list[Artifact] = [verification]
        if degraded:
            artifacts.append(
                Artifact(
                    job_id=task.job_id,
                    task_id=task.id,
                    type=ArtifactType.RISK,
                    created_by=worker_id,
                    confidence=0.85,
                    evidence=["adapter:openai", "result:empty-or-unstructured"],
                    payload={
                        "risk": "OpenAI call completed without structured Puppetmaster findings.",
                        "mitigation": (
                            "Treat this swarm as degraded; rerun with a stricter prompt or "
                            "inspect the repo directly before implementation."
                        ),
                        "stdout_excerpt": (redact_secrets(result_text) or "")[:_STDOUT_HEAD_CHARS],
                        "stdout_capture": stdout_capture,
                    },
                )
            )
        artifacts.extend(parsed_artifacts)
        return artifacts
