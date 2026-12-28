from __future__ import annotations

from typing import Optional

from puppetmaster.platform_lock import canonicalize_adapter

from ._base import AdapterInfo, WorkerAdapter
from .agentic import AgenticAdapter
from .antigravity import AntigravityAdapter
from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .cursor import CursorAdapter
from .fx import FxAdapter
from .hermes import HermesAdapter
from .local import LocalAdapter, ShellAdapter
from .openai import OpenAIAdapter

ADAPTERS: dict[str, WorkerAdapter] = {
    "local": LocalAdapter(),
    "shell": ShellAdapter(),
    "agentic": AgenticAdapter(),
    "cursor": CursorAdapter(),
    "claude-code": ClaudeCodeAdapter(),
    "openai": OpenAIAdapter(),
    "codex": CodexAdapter(),
    "fx": FxAdapter(),
    "hermes": HermesAdapter(),
    "antigravity": AntigravityAdapter(),
    "agy": AntigravityAdapter(),
}


ADAPTER_INFO = [
    AdapterInfo(
        name="local",
        status="built-in",
        description="Deterministic structured artifacts for demo/runtime roles.",
        requires=[],
    ),
    AdapterInfo(
        name="agentic",
        status="built-in",
        description=(
            "Standalone provider-agnostic worker: runs its own tool-use loop "
            "against a provider API directly (OpenAI-compatible, Anthropic, or "
            "AWS Bedrock Converse) for analyze and full-edit implement modes. "
            "No external agent CLI required — provider keys or AWS IAM auth."
        ),
        requires=[
            "a provider API key (e.g. ANTHROPIC_API_KEY, OPENAI_API_KEY, "
            "GEMINI_API_KEY, OPENROUTER_API_KEY) or AWS Bedrock credentials "
            "(AWS_ACCESS_KEY_ID / ~/.aws / AWS_BEARER_TOKEN_BEDROCK)"
        ],
    ),
    AdapterInfo(
        name="shell",
        status="built-in",
        description="Runs bounded shell commands and emits verification artifacts.",
        requires=[],
    ),
    AdapterInfo(
        name="cursor",
        status="optional",
        description="Runs local Cursor SDK one-shot agents.",
        requires=["node", "npm install", "CURSOR_API_KEY"],
    ),
    AdapterInfo(
        name="claude-code",
        status="optional",
        description="Runs the Claude Code CLI in non-interactive full-edit mode.",
        requires=["claude CLI", "Claude Code auth"],
    ),
    AdapterInfo(
        name="openai",
        status="optional",
        description="Calls the OpenAI Chat Completions API directly with OPENAI_API_KEY.",
        requires=["OPENAI_API_KEY"],
    ),
    AdapterInfo(
        name="codex",
        status="optional",
        description=(
            "Runs the official OpenAI Codex CLI (`codex exec --json`) "
            "non-interactively. Captures billing-grade token counts from the "
            "structured event stream and emits Puppetmaster artifacts plus a "
            "PATCH artifact when the agent edits files."
        ),
        requires=[
            "codex CLI (`npm install -g @openai/codex`)",
            "OPENAI_API_KEY or `codex login`",
        ],
    ),
    AdapterInfo(
        name="fx",
        status="optional",
        description=(
            "Runs the fx CLI (`fx ask --json`) non-interactively. Usage is "
            "parsed from one JSON object (`input_tokens` / `output_tokens`), "
            "not estimated. MCP is off unless payload.allow_mcp is true. A "
            "depth guard fails closed on fx-inside-Puppetmaster-inside-fx."
        ),
        requires=[
            "fx CLI on PATH (`FX_COMMAND` or payload.executable to override)",
            "fx model provider configured (fx login / FX_MODEL)",
        ],
    ),
    AdapterInfo(
        name="hermes",
        status="optional",
        description=(
            "Runs the NousResearch Hermes CLI (`hermes chat`) headlessly for "
            "analyze and full-edit implement modes. Launches in an isolated "
            "process session and attributes file edits via git diff rather "
            "than exit code."
        ),
        requires=[
            "hermes CLI on PATH",
            "provider credential in ~/.hermes/.env or `hermes login` OAuth",
        ],
    ),
    AdapterInfo(
        name="antigravity",
        status="optional",
        description=(
            "Runs the Google Antigravity CLI (`agy`) headlessly via stream-json "
            "stdin for analyze (`--mode plan`) and full-edit (`--mode accept-edits`) "
            "worker tasks. Extracts structured token/thinking usage and attributes "
            "file edits via git diff."
        ),
        requires=[
            "agy CLI on PATH",
            "Antigravity CLI authenticated",
        ],
    ),
]


def has_web_access(name: str) -> bool:
    """True when a worker of this adapter can search the web.

    A shell task is a program of the caller with the network of this machine.
    An adapter says it with ``web_access = True``; without web access a model
    would answer a web question from memory.
    """
    try:
        adapter = get_adapter(name)
    except ValueError:
        return True  # The unknown name has its own error.
    return name == "shell" or getattr(type(adapter), "web_access", False) is True


def no_web_access_reason(name: str) -> str:
    able = ", ".join(sorted(other for other in ADAPTERS if other != "shell" and has_web_access(other)))
    return f"payload.allow_web needs an adapter that can search the web, and {name!r} cannot; use one of: {able}"


def get_adapter(name: str) -> WorkerAdapter:
    canonical = canonicalize_adapter(name)
    if canonical in ADAPTERS:
        return ADAPTERS[canonical]
    if name in ADAPTERS:
        return ADAPTERS[name]
    raise ValueError(f"unsupported adapter: {name}")


