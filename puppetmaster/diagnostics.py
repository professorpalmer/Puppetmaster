from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Optional, AbstractSet

from puppetmaster.adapters import ADAPTER_INFO
from puppetmaster.child_python import DROP_CWD
from puppetmaster.codegraph import (
    codegraph_available,
    codegraph_freshness,
    codegraph_initialized,
    codegraph_native_sqlite_broken,
    codegraph_status_command,
    resolve_codegraph_invocation,
)
from puppetmaster.mcp_registry import list_entries as registry_list_entries
from puppetmaster.state import resolve_state_dir


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str
    evidence: list[str] = field(default_factory=list)


def _guard(name: str, fn: "Callable[[], Check]") -> Check:
    """Run a check, converting any exception into an ``error`` Check.

    A probe that shells out to a CLI can raise on some platforms (e.g. a
    Windows node-shim that isn't a valid executable raises ``OSError`` /
    ``FileNotFoundError``). Doctor must always return a full report rather
    than crashing because one optional probe blew up.
    """
    try:
        return fn()
    except Exception as exc:  # never let one probe abort the whole report
        return Check(name, "error", f"check raised: {type(exc).__name__}: {exc}")


def _guard_many(fn: "Callable[[], list[Check]]") -> list[Check]:
    try:
        return list(fn())
    except Exception as exc:
        return [Check("billing", "error", f"billing checks raised: {type(exc).__name__}: {exc}")]


def run_doctor(root: Path, state_dir: Optional[Path] = None) -> list[Check]:
    state_path = state_dir or resolve_state_dir(cwd=root)
    checks = [
        Check("python", "ok", sys.version.split()[0]),
        Check("sqlite", "ok", sqlite3.sqlite_version),
        _guard("git", lambda: _command_check("git", ["git", "--version"])),
        _guard("node", lambda: _optional_tool_check("node", ["node", "--version"])),
        _guard("npm", lambda: _optional_tool_check("npm", ["npm", "--version"])),
        _guard("cursor-sdk", lambda: _cursor_sdk_check(root)),
        _guard("claude-code", _claude_code_check),
        _guard("codex", _codex_check),
        _guard("fx", _fx_check),
        _guard("antigravity", _antigravity_check),
        _guard("codegraph", lambda: _codegraph_check(root)),
        _guard("mcp-servers", _mcp_servers_check),
        _guard("CURSOR_API_KEY", lambda: _env_check("CURSOR_API_KEY")),
        _guard("OPENAI_API_KEY", lambda: _env_check("OPENAI_API_KEY")),
        _guard("sqlite-state", lambda: _sqlite_state_check(state_path / "state.sqlite3")),
        _guard("state-identity", lambda: _state_identity_check(root, state_path)),
        _guard("git-status", lambda: _git_clean_check(root)),
        _guard("agent-rules", lambda: _agent_rules_check(root)),
        _guard("hooks", lambda: _hooks_check(root)),
        _guard("host-command-cwd", lambda: _host_command_cwd_check(root)),
    ]
    checks.extend(_guard_many(_credential_env_checks))
    checks.extend(_guard_many(_billing_checks))
    checks.append(_guard("catalog-freshness", _catalog_freshness_check))
    checks.append(_guard("registry-starter-sync", _registry_starter_sync_check))
    checks.append(_guard("platform-lock", _platform_lock_check))
    checks.append(_guard("grok-bot-path", lambda: grok_bot_path_check(root)))
    checks.append(_guard("pi-pilot", lambda: pi_pilot_check()))
    checks.append(_guard("omp-pilot", lambda: omp_pilot_check()))
    checks.append(_guard("rate-limit-harvest", _rate_limit_harvest_check))
    checks.append(_guard("worker-env", _worker_env_check))
    checks.append(_guard("shell-startup-secrets", _shell_startup_secrets_check))
    return checks


def _shell_startup_secrets_check(home: Optional[Path] = None, shell: Optional[str] = None) -> Check:
    """Name the secrets the user's shell exports from its startup files, which an env filter cannot hold back."""
    from puppetmaster.worker_env import shell_exported_secrets

    found = shell_exported_secrets(home or Path.home(), shell)
    every, login, errors = found["every"], found["login"], found["errors"]
    name = Path(found["shell"]).name
    evidence = [f"every:{n}" for n in every] + [f"login:{n}" for n in login]
    advice = "Keep a secret out of shell startup files (for example in the macOS Keychain)."
    if errors and all(why == "no POSIX shell" for why in errors.values()):
        return Check("shell-startup-secrets", "ok", f"{name}: no POSIX shell, startup files not checked")
    if errors:
        # A mode with no answer: a name cannot be placed, so nothing reads as safe.
        reasons = "; ".join(f"{mode}: {why}" for mode, why in errors.items())
        seen = ", ".join(sorted(set(every) | set(login))) or "none"
        return Check("shell-startup-secrets", "warn",
                     f"{name} startup files not fully checked ({reasons}). Secret names seen: {seen}. {advice}",
                     evidence=evidence)
    if every:
        return Check("shell-startup-secrets", "warn",
                     f"{name} exports {', '.join(every)} for every shell, so the commands of Codex, Hermes, "
                     f"fx and Cursor workers get them (Claude Code workers unset them). {advice}",
                     evidence=evidence)
    if login:
        return Check("shell-startup-secrets", "ok",
                     f"{name} login and interactive shells export {', '.join(login)}. Codex and Claude Code "
                     f"workers drop these in their shells; a nested login or interactive shell reads them "
                     f"again. {advice}", evidence=evidence)
    return Check("shell-startup-secrets", "ok", f"{name} exports no secret-named variable from its startup files")


def _worker_env_check() -> Check:
    """Name the secret variables of this env that a worker agent does not get (values never read)."""
    from puppetmaster.worker_env import PASS_ENV, withhold_secrets

    _, withheld = withhold_secrets(os.environ)
    passed = os.environ.get(PASS_ENV, "")
    if not withheld:
        return Check("worker-env", "ok", "no secret-named variable is withheld from workers"
                     + (f" ({PASS_ENV}={passed})" if passed else ""))
    return Check(
        "worker-env", "ok",
        f"{len(withheld)} secret-named variable(s) reach a worker only as its own CLI sign-in: "
        f"{', '.join(withheld)}. Pass one to every worker with {PASS_ENV}=<NAME>.",
        evidence=[f"withheld:{name}" for name in withheld],
    )


def _rate_limit_harvest_check() -> Check:
    """Surface exhausted harvested provider windows (passive x-ratelimit-*)."""
    from puppetmaster.rate_limit_state import doctor_rate_limit_summary, harvest_enabled

    detail = doctor_rate_limit_summary()
    if not harvest_enabled():
        return Check("rate-limit-harvest", "ok", detail)
    if detail.startswith("exhausted"):
        return Check("rate-limit-harvest", "warn", detail)
    if detail.startswith("unavailable"):
        return Check("rate-limit-harvest", "warn", detail)
    return Check("rate-limit-harvest", "ok", detail)


def grok_bot_path_check(
    root: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    enabled: Optional[AbstractSet[str]] = None,
) -> Check:
    """Grok Bot contained path: agentic keys without Cursor is healthy.

    Cursor-only platform lock + no Cursor fails closed with the unlock fix.
    """
    from puppetmaster import platform_lock as pl
    from puppetmaster.workers import (
        CURSOR_ONLY_LOCK_FIX,
        adapter_is_available,
        agentic_provider_keys_visible,
    )

    probe_env = env if env is not None else os.environ
    enabled_set = enabled if enabled is not None else pl.enabled_adapters()
    cursor_runnable = adapter_is_available("cursor", env=probe_env, root=root)
    agentic_keys = agentic_provider_keys_visible(probe_env)
    agentic_enabled = "agentic" in enabled_set
    implement_enabled = {
        name
        for name in ("cursor", "claude-code", "codex", "hermes", "antigravity", "agentic")
        if name in enabled_set
    }
    cursor_only = implement_enabled == {"cursor"}
    if cursor_only and not cursor_runnable:
        return Check(
            "grok-bot-path",
            "error",
            "cursor-only platform lock but Cursor is not runnable. "
            f"Fix: {CURSOR_ONLY_LOCK_FIX}.",
        )
    if not cursor_runnable and agentic_enabled and agentic_keys:
        return Check(
            "grok-bot-path",
            "ok",
            "healthy Grok Bot path — Cursor SDK not installed; "
            "default implement/swarm adapter is agentic (keys-only, in-process). "
            "Prefer remote MCP + worker subprocesses on this box.",
        )
    if cursor_runnable:
        return Check(
            "grok-bot-path",
            "ok",
            "Cursor SDK runnable (preferred); Grok Bot may still use remote MCP.",
        )
    if agentic_enabled and not agentic_keys:
        return Check(
            "grok-bot-path",
            "warn",
            "Cursor is not runnable and no agentic provider key is visible "
            "(OPENAI_API_KEY, ANTHROPIC_API_KEY, GEMINI_API_KEY, GOOGLE_API_KEY, "
            "or OPENROUTER_API_KEY).",
        )
    return Check(
        "grok-bot-path",
        "warn",
        "no Cursor SDK and agentic is not enabled — "
        f"Fix: {CURSOR_ONLY_LOCK_FIX}.",
    )


def _platform_lock_check() -> Check:
    """Report whether a platform lock is narrowing the adapter set.

    When active, only the listed platforms can be routed to, auto-discovered,
    or used for fallback — a disabled platform can never run, even if its CLI
    is installed and funded. Off by default (every platform enabled)."""
    from puppetmaster import platform_lock as pl

    enabled = pl.enabled_adapters()
    if not pl.is_restricted():
        return Check("platform-lock", "ok", "off — all platforms enabled")
    disabled = sorted(set(pl.KNOWN_ADAPTERS) - enabled)
    detail = (
        f"active — only {', '.join(sorted(enabled)) or '(none)'} "
        f"(disabled: {', '.join(disabled) or 'none'})"
    )
    if (os.environ.get(pl.ONLY_ENV) or "").strip():
        detail += f"; via ${pl.ONLY_ENV}"
    return Check("platform-lock", "ok", detail)


def _registry_starter_sync_check(registry_path: Optional[Path] = None) -> Check:
    """Warn when the registry lacks entries that the starter registry has.

    A registry that an old release wrote does not get the starter entries of
    later releases. A pin on one of those ids then fails at launch."""
    from puppetmaster.registry_sync import SYNC_COMMAND, sync_starter_registry

    name = "registry-starter-sync"
    try:
        plan = sync_starter_registry(registry_path)
    except RuntimeError as exc:
        return Check(name, "warn", f"registry unreadable: {exc}")
    if not plan.registry_exists:
        return Check(
            name,
            "optional",
            f"no model registry at {plan.path} — run `puppetmaster models init`.",
        )
    if not plan.additions:
        return Check(name, "ok", "registry has every starter entry")
    counts = ", ".join(
        f"{adapter} {len(additions)}"
        for adapter, additions in plan.by_adapter().items()
    )
    return Check(
        name,
        "warn",
        f"{len(plan.additions)} starter model id(s) are absent from {plan.path} "
        f"({counts}). Run `{SYNC_COMMAND}` to list them, then "
        f"`{SYNC_COMMAND} --apply` to add them with enabled=false.",
        evidence=[addition.spec.id for addition in plan.additions],
    )


def _catalog_freshness_check() -> Check:
    """Nudge when a discovered model catalog or registry is stale.

    Model catalogs drift — platforms add/retire models. ``models discover``
    records when each source was last enumerated and its model membership;
    this surfaces a reminder before routing quietly uses an out-of-date view."""
    from puppetmaster.model_registry import (
        DISCOVERY_ORIGIN_CURATED,
        catalog_staleness_days,
        discovery_catalog_changed,
        discovery_origin,
        discovery_registry_drift,
        read_discovery_meta,
    )

    meta = read_discovery_meta()
    if not meta:
        return Check(
            "catalog-freshness",
            "optional",
            "no catalog discovery recorded yet — run `puppetmaster models discover "
            "--probe` to inspect reachable catalogs without changing routing.",
        )
    try:
        stale_threshold = float(os.environ.get("PUPPETMASTER_CATALOG_STALE_DAYS", "7"))
    except ValueError:
        stale_threshold = 7.0
    stale: list[str] = []
    fresh: list[str] = []
    curated: list[str] = []
    drift: list[str] = []
    changed: list[str] = []
    for source in meta:
        age = catalog_staleness_days(meta, source)
        if age is None:
            continue
        label = f"{source} {age:.0f}d"
        if discovery_origin(meta, source) == DISCOVERY_ORIGIN_CURATED:
            # A curated catalog is compiled into the package: it does not go
            # stale with wall-clock time and re-running discovery can never
            # surface a model the installed version does not already list.
            # Ageing it would nag the user toward a refresh that cannot help;
            # calling it "fresh" would claim a live check that never happened.
            curated.append(source)
        else:
            (stale if age > stale_threshold else fresh).append(label)
        if discovery_catalog_changed(meta, source):
            changed.append(source)
        membership = discovery_registry_drift(source=source)
        if membership["status"] == "unknown":
            drift.append(f"{source} membership unverified")
        elif membership["status"] == "drift":
            stale_models = membership.get("stale_registry_models") or []
            drift.append(
                f"{source} registry drift"
                + (f" ({', '.join(stale_models[:3])})" if stale_models else "")
            )
    if stale or drift or changed:
        details = []
        if stale:
            details.append(f"catalog stale (>{stale_threshold:.0f}d): {', '.join(stale)}")
        if drift:
            details.append("registry " + "; ".join(drift))
        if changed:
            details.append("catalog changed since last apply: " + ", ".join(changed))
        return Check(
            "catalog-freshness",
            "warn",
            ". ".join(details)
            + ". Run `puppetmaster models discover --probe` to review, then "
            "`puppetmaster models discover --write` to apply.",
        )
    details = []
    if fresh:
        details.append(f"catalog fresh ({', '.join(fresh)})")
    if curated:
        details.append(
            f"curated (compiled into this build, not queryable): {', '.join(sorted(curated))}"
        )
    return Check(
        "catalog-freshness",
        "ok",
        ". ".join(details) or "catalog fresh (recently discovered)",
    )


def _billing_checks() -> list[Check]:
    """Report each adapter's billing posture: plan (in-subscription) vs api
    (out-of-pocket) vs unknown/unauthenticated. This is the at-a-glance answer
    to "will this cost me extra, and can it even run?"."""
    from puppetmaster.platform_billing import detect_adapter_billing
    from puppetmaster.provider_health import bedrock_health_report

    checks: list[Check] = []
    for adapter in ("agentic", "cursor", "claude-code", "codex", "hermes", "openai", "antigravity"):
        try:
            status = detect_adapter_billing(adapter)
        except Exception as exc:  # pragma: no cover - defensive
            checks.append(Check(f"billing:{adapter}", "warn", f"probe failed: {exc}"))
            continue
        state = "ok" if status.healthy else "warn"
        checks.append(
            Check(
                f"billing:{adapter}",
                state,
                f"{status.billing} — {status.detail}",
                evidence=list(status.evidence),
            )
        )
    try:
        bedrock = bedrock_health_report()
    except Exception as exc:  # pragma: no cover - defensive
        checks.append(Check("billing:bedrock", "warn", f"probe failed: {exc}"))
    else:
        if bedrock.get("credentials_present"):
            if bedrock.get("auto_routable"):
                checks.append(
                    Check(
                        "billing:bedrock",
                        "ok",
                        f"api — {bedrock.get('detail')}",
                        evidence=list(bedrock.get("evidence") or [])
                        + [f"invoke_health:{bedrock.get('invoke_health')}"],
                    )
                )
            else:
                checks.append(
                    Check(
                        "billing:bedrock",
                        "warn",
                        f"api — {bedrock.get('detail')}",
                        evidence=list(bedrock.get("evidence") or [])
                        + [f"invoke_health:{bedrock.get('invoke_health')}"],
                    )
                )
        else:
            checks.append(
                Check(
                    "billing:bedrock",
                    "optional",
                    "api — no AWS Bedrock credentials visible "
                    "(AWS_PROFILE/default ~/.aws, AWS_ACCESS_KEY_ID/"
                    "AWS_SECRET_ACCESS_KEY, or AWS_BEARER_TOKEN_BEDROCK)",
                    evidence=["bedrock_credentials:absent"],
                )
            )
    return checks


_PROVIDER_CREDENTIAL_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "agentic": (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
    ),
    "cursor": ("CURSOR_API_KEY",),
    "openai": ("OPENAI_API_KEY",),
    "codex": ("CODEX_HOME", "OPENAI_API_KEY"),
    "claude-code": (
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_USE_BEDROCK",
        "AWS_PROFILE",
        "AWS_BEARER_TOKEN_BEDROCK",
    ),
    "antigravity": (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ),
}


def _credential_env_checks() -> list[Check]:
    checks: list[Check] = []
    seen: set[tuple[str, str]] = set()
    for provider, keys in _PROVIDER_CREDENTIAL_ENV_KEYS.items():
        for key in keys:
            marker = (provider, key)
            if marker in seen:
                continue
            seen.add(marker)
            status = "ok" if os.environ.get(key) else "optional"
            detail = (
                f"{key} visible to this process (value hidden)"
                if status == "ok"
                else f"{key} not visible to this process"
            )
            checks.append(
                Check(
                    f"credential-env:{provider}:{key}",
                    status,
                    detail,
                    evidence=[f"provider:{provider}", f"env:{key}", f"visible:{status == 'ok'}"],
                )
            )
    return checks


def _home_relative(path: Path) -> str:
    # A string prefix test is wrong for a sibling such as /x/ab of home /x/a.
    home = Path.home()
    if path.is_relative_to(home):
        return str(path.relative_to(home))
    return str(path)


def _codex_mcp_keys(env: Mapping[str, str]) -> Optional[dict]:
    """The keys of the Puppetmaster MCP table in the Codex config, or None with no table."""
    from puppetmaster.codex_home import table_keys
    from puppetmaster.installers import _codex_config_path

    try:
        text = _codex_config_path(env).read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return None
    return table_keys(text, ("mcp_servers", "puppetmaster"))


def _codex_mcp_registered() -> bool:
    return _codex_mcp_keys(os.environ) is not None


def _json_mcp_registered(path: Path) -> bool:
    """True when the JSON host file has a Puppetmaster entry in ``mcpServers``."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return isinstance(servers, dict) and "puppetmaster" in servers


def _claude_mcp_registered() -> bool:
    return _json_mcp_registered(Path.home() / ".claude.json")


def _agent_rules_check(root: Path) -> Check:
    """Warn when MCP is wired but no agent rule file is present.

    The MCP installers give Cursor / Codex / Claude Code the *capability*
    to call Puppetmaster, but a host agent won't reflexively reach for
    those tools without a workspace rule nudging it. This check catches
    the common half-installed state where `install-cursor-mcp` or
    `install-codex-mcp` was run but `install-rules` was not.

    Returns ``optional`` rather than ``warn`` if no MCP integration is
    detected either (no MCP = no point in rules), and ``ok`` once any
    rule file is present at one of the canonical locations.
    """
    from puppetmaster.rules import codex_global_rules_path

    candidate_paths = [
        root / ".cursor" / "rules" / "puppetmaster.mdc",
        root / "AGENTS.md",
        root / "CLAUDE.md",
        codex_global_rules_path(),
        Path.home() / ".claude" / "CLAUDE.md",
    ]
    rule_present_paths: list[Path] = []
    for path in candidate_paths:
        try:
            if not path.is_file():
                continue
            if path.name == "puppetmaster.mdc":
                rule_present_paths.append(path)
                continue
            text = path.read_text(encoding="utf-8")
            if "puppetmaster:rules:begin" in text or "puppetmaster_route_task" in text:
                rule_present_paths.append(path)
        except (OSError, ValueError):
            continue
    if rule_present_paths:
        rel = ", ".join(_home_relative(p) for p in rule_present_paths[:2])
        return Check("agent-rules", "ok", f"agent rule present ({rel})")
    cursor_mcp = any(_json_mcp_registered(base / ".cursor" / "mcp.json") for base in (root, Path.home()))
    if not (cursor_mcp or _codex_mcp_registered() or _claude_mcp_registered()):
        return Check(
            "agent-rules",
            "optional",
            "no agent rule files detected (run `puppetmaster install-rules` after registering an MCP host)",
        )
    return Check(
        "agent-rules",
        "warn",
        (
            "Puppetmaster MCP is registered but no agent rule file was found — "
            "the host agent will not reflexively reach for Puppetmaster on multi-file tasks. "
            "Fix: `puppetmaster install-rules` (workspace) or `puppetmaster install-rules --global` (user-level)."
        ),
    )


def _probe_hook_interpreter(exe: str) -> tuple[bool, str]:
    """Return ``(ok, reason)`` for a hook interpreter's ``import puppetmaster``."""
    # The installer writes a leading ~ unquoted, or a bare name: the host shell
    # expands the ~ and finds a bare name on PATH.
    path = Path(exe).expanduser()
    if os.sep not in exe and "/" not in exe:
        found = shutil.which(exe)
        if not found:
            return False, "missing"  # The shell looks on PATH only, not in the cwd.
        path = Path(found)
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    if not exists:
        return False, "missing"
    try:
        proc = subprocess.run(
            [str(path), "-c", DROP_CWD + "; import puppetmaster"],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, "unusable"
    if proc.returncode != 0:
        return False, "cannot-import"
    return True, "ok"


def _hooks_check(root: Path, home: Optional[Path] = None) -> Check:
    """Warn when a Puppetmaster-owned hook interpreter cannot import the package.

    Existence-only checks miss Homebrew python that is still on disk but no
    longer has puppetmaster installed. Quiet when no owned hooks are present.
    """
    from puppetmaster.hook_installers import owned_hook_interpreters

    rows = owned_hook_interpreters(root, home=home)
    if not rows:
        return Check("hooks", "optional", "no Puppetmaster-owned host hooks")

    by_exe: dict[str, list[str]] = {}
    for label, exe in rows:
        by_exe.setdefault(exe, []).append(label)

    broken: list[tuple[str, str, list[str]]] = []
    healthy = 0
    for exe, labels in by_exe.items():
        ok, reason = _probe_hook_interpreter(exe)
        if ok:
            healthy += 1
            continue
        broken.append((exe, reason, labels))

    if not broken:
        return Check(
            "hooks",
            "ok",
            f"{healthy} Puppetmaster hook interpreter(s) import puppetmaster",
            evidence=[f"interpreter:{exe}" for exe in by_exe],
        )

    lines = []
    evidence = []
    for exe, reason, labels in broken:
        where = ", ".join(labels)
        if reason == "missing":
            lines.append(f"{exe} (in {where}) is missing")
        else:
            lines.append(f"{exe} (in {where}) cannot import puppetmaster")
        evidence.append(f"interpreter:{exe}")
        evidence.extend(f"file:{label}" for label in labels)
    detail = (
        "; ".join(lines)
        + ". reinstall with `puppetmaster setup` or `puppetmaster install-hooks --force` "
        "so hooks use a python that can import puppetmaster"
    )
    return Check("hooks", "warn", detail, evidence=evidence)


def _legacy_mcp_entries(
    root: Path,
    home: Path,
    env: Mapping[str, str],
) -> list[tuple[str, str]]:
    """``(file, fix command)`` for each Puppetmaster MCP entry in the old ``-m`` form."""
    from puppetmaster.child_python import is_legacy_host_args
    from puppetmaster.codex_home import array_strings
    from puppetmaster.installers import (
        _codex_config_path,
        hermes_config_path,
        omp_agent_dir,
        pi_agent_dir,
    )

    json_files = (
        (root / ".cursor" / "mcp.json", "puppetmaster install-cursor-mcp --workspace"),
        (home / ".cursor" / "mcp.json", "puppetmaster install-cursor-mcp --global"),
        (home / ".claude.json", "puppetmaster install-claude-mcp"),
        (pi_agent_dir(env) / "mcp.json", "puppetmaster install-pi-mcp"),
        (omp_agent_dir(env) / "mcp.json", "puppetmaster install-omp-mcp"),
    )
    found: list[tuple[str, str]] = []
    for path, fix in json_files:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
        except (OSError, ValueError):
            continue
        servers = data.get("mcpServers") if isinstance(data, dict) else None
        entry = servers.get("puppetmaster") if isinstance(servers, dict) else None
        if isinstance(entry, dict) and is_legacy_host_args(entry.get("args") or []):
            found.append((str(path), fix))
    hermes = hermes_config_path(env)
    if hermes.is_file():
        try:
            import yaml  # type: ignore

            config = yaml.safe_load(hermes.read_text(encoding="utf-8"))
        except Exception:
            config = None
        servers = config.get("mcp_servers") if isinstance(config, dict) else None
        entry = servers.get("puppetmaster") if isinstance(servers, dict) else None
        if isinstance(entry, dict) and is_legacy_host_args(entry.get("args") or []):
            found.append((str(hermes), "puppetmaster install-hermes-mcp"))
    codex_args = array_strings((_codex_mcp_keys(env) or {}).get("args", ""))
    if is_legacy_host_args(codex_args):
        found.append((str(_codex_config_path(env)), "puppetmaster install-codex-mcp"))
    return found


def _host_command_cwd_check(
    root: Path,
    home: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Check:
    """Warn when an installed MCP entry or hook command starts with ``python -m``.

    Releases up to 1.53.1 wrote that form. The host starts it in the user
    repository, so a repository ``json.py`` or ``puppetmaster/`` loads first."""
    from puppetmaster.hook_installers import owned_legacy_hook_files

    name = "host-command-cwd"
    home_dir = home if home is not None else Path.home()
    probe_env = env if env is not None else os.environ
    fixes: list[str] = []
    evidence: list[str] = []
    for path, fix in _legacy_mcp_entries(root, home_dir, probe_env):
        fixes.append(f"{path} (run `{fix}`)")
        evidence.append(f"file:{path}")
    for label in owned_legacy_hook_files(root, home=home):
        if label.startswith("~/"):
            fix = "puppetmaster install-hooks --global"
        elif label.startswith("."):
            fix = "puppetmaster install-hooks"
        else:
            fix = "puppetmaster install-hooks --global --target codex"
        fixes.append(f"{label} (run `{fix}`)")
        evidence.append(f"file:{label}")
    if not fixes:
        return Check(name, "ok", "no installed MCP entry or hook command starts with `python -m`")
    return Check(
        name,
        "warn",
        "these host commands start with `python -m`, so a file in the user repository "
        "can replace a Puppetmaster module: " + "; ".join(fixes),
        evidence=evidence,
    )


def _codex_check() -> Check:
    if _codex_cli_installed():
        return Check("codex", "ok", _codex_command())
    return Check(
        "codex",
        "optional",
        (
            "install the OpenAI Codex CLI with `npm install -g @openai/codex` "
            "then `printenv OPENAI_API_KEY | codex login --with-api-key`, or "
            "set CODEX_COMMAND to its path. Required only if you want to "
            "route to codex/* tiers."
        ),
    )


def _mcp_servers_check() -> Check:
    """Flag dead-but-tracked or stale-but-alive Puppetmaster MCP servers.

    Either condition is the smoking gun behind a stale `Tool execution
    error. Not connected` symptom: dead entries mean a prior server
    crashed and left state behind; stale-but-alive entries mean a
    Cursor parent went away but the MCP child is still consuming
    resources.
    """
    try:
        entries = registry_list_entries()
    except Exception as exc:
        return Check("mcp-servers", "warn", f"registry unreadable: {exc}")
    alive = [entry for entry in entries if entry.is_alive()]
    dead = [entry for entry in entries if not entry.is_alive()]
    stale_alive = [entry for entry in alive if entry.is_stale()]
    if dead and stale_alive:
        return Check(
            "mcp-servers",
            "warn",
            (
                f"{len(dead)} dead tracking file(s) and {len(stale_alive)} stale-but-alive "
                "server(s) detected. Run `python -m puppetmaster mcp cleanup --kill-stale` "
                "to clean up; this is the common root cause of `Tool execution error. "
                "Not connected` after a Cursor MCP restart."
            ),
        )
    if dead:
        return Check(
            "mcp-servers",
            "warn",
            (
                f"{len(dead)} dead tracking file(s) from prior MCP server crashes. "
                "Run `python -m puppetmaster mcp cleanup` to reclaim them."
            ),
        )
    if stale_alive:
        return Check(
            "mcp-servers",
            "warn",
            (
                f"{len(stale_alive)} Puppetmaster MCP server(s) alive but stale "
                "(no heartbeat in >5min). Cursor parent likely gone. Run "
                "`python -m puppetmaster mcp cleanup --kill-stale` to terminate."
            ),
        )
    if alive:
        return Check("mcp-servers", "ok", f"{len(alive)} healthy server(s) tracked")
    return Check("mcp-servers", "ok", "no MCP servers currently tracked")


def _codegraph_check(root: Path) -> Check:
    """Verify codegraph is healthy from the runtime Puppetmaster MCP uses.

    Pre-v0.5.4 this called ``codegraph status`` via the shim on PATH,
    which on macOS-with-Homebrew machines is invoked under Homebrew's
    Node — a *different* runtime from the one Puppetmaster's MCP server
    actually runs ``codegraph`` under after v0.5.4. The shell-side
    backend could report WASM (because better-sqlite3 was built for
    Cursor's Node) while MCP's backend was happily native, producing a
    misleading ``warn``.

    We now verify against the same invocation Puppetmaster uses at
    runtime: :func:`resolve_codegraph_invocation` returns Cursor's Node
    + ``codegraph.js`` when available. That is the *real* signal that
    matters for MCP operation.
    """
    if not codegraph_available():
        return Check(
            "codegraph",
            "optional",
            "codegraph not found — it powers the shared repo intelligence injected "
            "into every worker (CodeGraph search/context). It is a Node/npm package: "
            "`npm install -g @colbymchenry/codegraph` (or run via `npx "
            "@colbymchenry/codegraph`). Note: do NOT `pip install codegraph` — the "
            "PyPI package of that name is unrelated and will not work.",
        )
    if not codegraph_initialized(root):
        return Check(
            "codegraph",
            "optional",
            "codegraph installed but this repo isn't indexed yet — run "
            "`python -m puppetmaster codegraph init --index` here to enable shared "
            "context (always invoke via `python -m puppetmaster codegraph …`, never a "
            "bare `codegraph`, so it runs under the runtime Node).",
        )
    status = codegraph_status_command(root)
    combined = (status.get("stdout") or "") + "\n" + (status.get("stderr") or "")
    if codegraph_native_sqlite_broken(combined):
        return Check(
            "codegraph",
            "warn",
            "native better-sqlite3 broken under the runtime Puppetmaster MCP uses; "
            "codegraph is falling back to slow WASM SQLite. "
            "Fix with `python -m puppetmaster repair-codegraph` (rebuilds against "
            "the runtime Node so MCP picks it up). Common cause: shell Node "
            "ABI differs from the runtime Node ABI.",
        )
    freshness = codegraph_freshness(root)
    if freshness.is_stale:
        return Check(
            "codegraph",
            "warn",
            "index is STALE — "
            + (freshness.warning_text() or "the working tree moved since indexing")
            + " A stale index silently misses recent code; refresh with "
            "`python -m puppetmaster codegraph sync` (Puppetmaster also "
            "auto-syncs in the background unless PUPPETMASTER_CODEGRAPH_AUTOSYNC=0).",
        )
    invocation = resolve_codegraph_invocation()
    detail = "codegraph installed and target workspace initialized"
    if len(invocation) >= 2:
        node_name = invocation[0]
        if "Cursor.app" in node_name:
            detail += " (verified under Cursor's bundled Node)"
        else:
            detail += " (verified under the harness Node runtime)"
    if freshness.state == "fresh":
        detail += "; index fresh"
    return Check("codegraph", "ok", detail)


def adapter_status(root: Path) -> list[dict[str, object]]:
    cursor_installed = _cursor_sdk_installed(root)
    cursor_key = bool(os.environ.get("CURSOR_API_KEY"))
    claude_installed = _claude_code_installed()
    codex_installed = _codex_cli_installed()
    antigravity_installed = _antigravity_installed()
    fx_installed = _fx_cli_installed()
    openai_key = bool(os.environ.get("OPENAI_API_KEY"))
    hermes_installed = _hermes_cli_installed()
    try:
        from puppetmaster.adapters import hermes_credentials_available
        from puppetmaster.providers import available_providers

        hermes_creds = hermes_credentials_available()
        agentic_providers = available_providers()
    except Exception:
        hermes_creds = False
        agentic_providers = set()
    try:
        from puppetmaster.platform_billing import detect_codex_billing

        codex_auth = detect_codex_billing()
    except Exception:
        codex_auth = None
    rows = []
    for info in ADAPTER_INFO:
        configured = info.status == "built-in"
        if info.name == "cursor":
            configured = cursor_installed and cursor_key
        elif info.name == "claude-code":
            configured = claude_installed
        elif info.name == "openai":
            configured = openai_key
        elif info.name == "codex":
            # Availability is intentionally separate from billing context.
            # The CLI plus *any* credential signal — an OPENAI_API_KEY in the
            # environment, or a healthy Codex auth context ($CODEX_HOME/auth.json
            # or `codex login`) — marks Codex usable. Which account work bills to
            # is reported on its own by the `billing:codex` doctor check, so an
            # OPENAI_API_KEY-only setup is never silently demoted to "unconfigured".
            configured = codex_installed and (
                openai_key or bool(codex_auth and codex_auth.healthy)
            )
        elif info.name == "hermes":
            # Usable when the CLI is on PATH and at least one provider credential
            # is reachable (env var, ~/.hermes/.env, or `hermes login` OAuth).
            configured = hermes_installed and hermes_creds
        elif info.name == "agentic":
            configured = bool(agentic_providers)
        elif info.name == "antigravity":
            configured = antigravity_installed
        elif info.name == "fx":
            configured = fx_installed
        if info.status == "stub":
            configured = False
        rows.append(
            {
                "name": info.name,
                "status": info.status,
                "configured": configured,
                "description": info.description,
                "requires": info.requires,
            }
        )
    return rows


def starter_config() -> str:
    return """{
  "lease_seconds": 5,
  "workers": [
    {
      "role": "explore",
      "instruction": "Map the goal and emit evidenced findings."
    },
    {
      "role": "verify-runtime",
      "instruction": "Verify Python is available before deeper work.",
      "adapter": "shell",
      "depends_on": ["explore"],
      "payload": {
        "command": ["python", "--version"],
        "timeout_seconds": 10
      }
    },
    {
      "role": "architect",
      "instruction": "Choose the smallest useful architecture and record decisions.",
      "depends_on": ["verify-runtime"]
    }
  ]
}
"""


def _resolve_probe_command(command: list[str]) -> Optional[list[str]]:
    """Resolve ``command`` to a form ``subprocess`` can actually launch.

    ``shutil.which`` honors ``PATHEXT``, so on Windows it locates the
    ``npm.cmd`` / ``npx.cmd`` shims that a bare ``npm`` would miss. But
    ``subprocess`` with ``shell=False`` cannot launch a batch shim directly
    (``CreateProcess`` only runs PE binaries), so probing bare ``npm`` there
    raised ``FileNotFoundError`` (WinError 2) even though npm was installed —
    surfacing a misleading ``error`` row in ``doctor``. Route a resolved
    ``.cmd`` / ``.bat`` through the command processor instead.

    Returns ``None`` when the executable isn't on PATH.
    """
    resolved = shutil.which(command[0])
    if resolved is None:
        return None
    if os.name == "nt" and resolved.lower().endswith((".cmd", ".bat")):
        comspec = os.environ.get("COMSPEC", "cmd.exe")
        return [comspec, "/c", resolved, *command[1:]]
    return [resolved, *command[1:]]


# Node/npm are required only by the Cursor adapter (its bundled SDK runner) and
# CodeGraph (a Node package). The local/OpenAI/Hermes/Claude-Code core flows do
# not need them, so a missing Node must read as an adapter-scoped "optional"
# rather than a top-level "missing" that makes the whole install look broken.
_OPTIONAL_TOOL_SCOPE = (
    "needed only for the Cursor adapter (@cursor/sdk runner) and CodeGraph "
    "(`@colbymchenry/codegraph`); not required for local / OpenAI / Hermes / "
    "Claude Code core flows"
)


def _optional_tool_check(name: str, command: list[str]) -> Check:
    """Probe an optional, adapter-scoped tool (node/npm).

    Reports ``optional`` (not ``missing``) when absent and names the flows that
    actually need it, so a deliberately non-Node install doesn't look broken.
    """
    resolved = _resolve_probe_command(command)
    if resolved is None:
        return Check(
            name,
            "optional",
            f"{command[0]} not found on PATH — {_OPTIONAL_TOOL_SCOPE}.",
        )
    return _command_check(name, command)


def _command_check(name: str, command: list[str]) -> Check:
    resolved = _resolve_probe_command(command)
    if resolved is None:
        return Check(name, "missing", f"{command[0]} not found on PATH")
    # stdin=DEVNULL is critical when this runs inside the MCP server: by
    # default subprocess inherits fd 0 from the parent, and certain
    # children (or just the kernel under fd pressure from many parallel
    # spawns) can cause the parent's stdin reader to receive a phantom
    # EOF — silently exiting the server with code 0. See
    # bench/mcp_stress.py for the repro.
    completed = subprocess.run(
        resolved,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (completed.stdout or completed.stderr).strip()
    status = "ok" if completed.returncode == 0 else "warn"
    return Check(name, status, output or f"exit code {completed.returncode}")


def _cursor_sdk_check(root: Path) -> Check:
    location = _find_cursor_sdk_install(root)
    if location is not None:
        return Check("cursor-sdk", "ok", f"@cursor/sdk installed ({location})")
    return Check(
        "cursor-sdk",
        "optional",
        "run `puppetmaster install-cursor-mcp` to bootstrap @cursor/sdk (needs Node/npm)",
    )


def _cursor_sdk_installed(root: Path) -> bool:
    """Whether the @cursor/sdk package is resolvable for Puppetmaster's runtime.

    This intentionally checks BOTH the user's workspace ``root/node_modules``
    AND the Puppetmaster package install dir, because the SDK is bundled
    with the Puppetmaster package itself (`cursor_sdk_runner.mjs` resolves
    `@cursor/sdk` from there at runtime) — not from whatever repo the
    user happens to be cd'd in. Before this fix, ``puppetmaster doctor``
    and ``puppetmaster adapters`` would falsely report
    ``cursor: configured=false`` from any non-Puppetmaster workspace.
    """
    return _find_cursor_sdk_install(root) is not None


def _find_cursor_sdk_install(root: Optional[Path]) -> Optional[Path]:
    """Return the on-disk location of @cursor/sdk, or None if not found."""
    from puppetmaster.cursor_sdk_home import home_sdk, packaged_sdk

    candidates: list[Path] = []
    if root is not None:
        candidates.append(Path(root) / "node_modules" / "@cursor" / "sdk")
    # What the adapter can actually run against: Node's upward walk from the
    # packaged runner, then the version-independent SDK home.
    for found in (packaged_sdk(), home_sdk()):
        if found is not None:
            candidates.append(found)
    # An editable install ($PUPPETMASTER_HOME / install dir) may live
    # somewhere else entirely; honor an explicit override so users on
    # weird layouts can self-correct without code changes.
    env_root = os.environ.get("PUPPETMASTER_HOME")
    if env_root:
        candidates.append(Path(env_root).expanduser() / "node_modules" / "@cursor" / "sdk")
    # A directory without package.json is a partial npm install that Node
    # cannot import; it must not stop the bootstrap from a repair.
    for candidate in candidates:
        if (candidate / "package.json").is_file():
            return candidate
    return None


def _claude_code_check() -> Check:
    if _claude_code_installed():
        return Check("claude-code", "ok", _claude_code_command())
    return Check(
        "claude-code",
        "optional",
        (
            "install Claude Code (`npm install -g @anthropic-ai/claude-code` or "
            "`npx -y @anthropic-ai/claude-code`) or set CLAUDE_CODE_COMMAND. "
            "Required only if you want to route to claude-code/* tiers."
        ),
    )


def _command_path_exists(first: str) -> bool:
    # A bare name is resolved on PATH only. A path test on it would look in
    # the current directory and accept a file or folder with that name.
    seps = [sep for sep in (os.sep, os.altsep) if sep]
    if not first.startswith("~") and not any(sep in first for sep in seps):
        return False
    return Path(first).expanduser().exists()


def _claude_code_installed() -> bool:
    command = shlex.split(_claude_code_command())
    if not command:
        return False
    first = command[0]
    if _command_path_exists(first):
        return True
    return shutil.which(first) is not None


def _claude_code_command() -> str:
    return os.environ.get("CLAUDE_CODE_COMMAND", "claude")


def _codex_cli_installed() -> bool:
    command = shlex.split(_codex_command())
    if not command:
        return False
    first = command[0]
    if _command_path_exists(first):
        return True
    return shutil.which(first) is not None


def _codex_command() -> str:
    return os.environ.get("CODEX_COMMAND", "codex")


def _hermes_cli_installed() -> bool:
    command = shlex.split(_hermes_command())
    if not command:
        return False
    first = command[0]
    if _command_path_exists(first):
        return True
    return shutil.which(first) is not None


def _hermes_command() -> str:
    return os.environ.get("HERMES_COMMAND", "hermes")


def _fx_check() -> Check:
    if _fx_cli_installed():
        return Check("fx", "ok", _fx_command())
    return Check(
        "fx",
        "optional",
        "install fx from https://fx.sh or set FX_COMMAND. "
        "Required only if you want to route to the fx adapter.",
    )


def _fx_cli_installed() -> bool:
    command = shlex.split(_fx_command())
    if not command:
        return False
    first = command[0]
    if _command_path_exists(first):
        return True
    return shutil.which(first) is not None


def _fx_command() -> str:
    return os.environ.get("FX_COMMAND", "fx")


def _antigravity_check() -> Check:
    if _antigravity_installed():
        return Check("antigravity", "ok", _antigravity_command())
    return Check(
        "antigravity",
        "optional",
        "install the Antigravity CLI (agy) or set AGY_COMMAND / ANTIGRAVITY_COMMAND. "
        "Required only if you want to route to antigravity/* tiers.",
    )


def _antigravity_installed() -> bool:
    command = shlex.split(_antigravity_command())
    if not command:
        return False
    first = command[0]
    if _command_path_exists(first):
        return True
    return shutil.which(first) is not None


def _antigravity_command() -> str:
    return os.environ.get("AGY_COMMAND") or os.environ.get("ANTIGRAVITY_COMMAND") or "agy"


def _env_check(name: str) -> Check:
    if os.environ.get(name):
        return Check(name, "ok", "set", evidence=[f"env:{name}", "visible:true"])
    return Check(name, "optional", "not set", evidence=[f"env:{name}", "visible:false"])


def _mcp_env_check(name: str) -> Check:
    if os.environ.get(name):
        return Check(f"mcp-env:{name}", "ok", "visible to this process (value hidden)")
    return Check(f"mcp-env:{name}", "optional", "not visible to this process")


def _sqlite_state_check(path: Path) -> Check:
    if not path.exists():
        return Check("sqlite-state", "optional", "no local sqlite state yet")
    from puppetmaster.sqlite_store import SQLiteSwarmStore

    store = SQLiteSwarmStore(path.parent)
    # Bounded read-only quick_check first — locked/corrupt/unavailable stores
    # must warn, never crash doctor.
    try:
        integrity = store.integrity_status()
    except Exception as exc:  # noqa: BLE001 — doctor surface stays non-fatal
        return Check(
            "sqlite-state",
            "warn",
            f"unavailable; quick_check={type(exc).__name__}: {exc}",
        )
    integrity_flag = integrity.get("integrity_status", "warn")
    quick_check = integrity.get("quick_check", "unknown")
    if integrity_flag == "unavailable":
        return Check(
            "sqlite-state",
            "warn",
            f"unavailable; quick_check={quick_check}",
        )
    if integrity_flag != "ok":
        return Check(
            "sqlite-state",
            "warn",
            f"quick_check={quick_check}",
        )

    try:
        # Open through the store so doctor sees the same per-connection PRAGMA
        # policy applied on every fresh connect(). Close explicitly — Windows
        # holds a mandatory lock on an open DB handle (WinError 32 on unlink).
        connection = store.connect()
        try:
            row = connection.execute(
                "SELECT value FROM metadata WHERE key = 'schema_version'"
            ).fetchone()
            journal = connection.execute("PRAGMA journal_mode").fetchone()
            busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()
            foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()
            synchronous = connection.execute("PRAGMA synchronous").fetchone()
        finally:
            connection.close()
    except (sqlite3.Error, OSError) as exc:
        return Check(
            "sqlite-state",
            "warn",
            f"unavailable; quick_check={quick_check}; error={exc}",
        )

    version = row[0] if row else "unknown"
    expected = str(SQLiteSwarmStore.schema_version)
    journal_mode = str(journal[0]).lower() if journal else "unknown"
    busy_timeout_value = str(busy_timeout[0]) if busy_timeout else "unknown"
    foreign_keys_value = str(foreign_keys[0]) if foreign_keys else "unknown"
    synchronous_value = str(synchronous[0]) if synchronous else "unknown"
    expected_busy = str(store.busy_timeout_ms)
    expected_foreign_keys = "1"
    expected_synchronous = str(store._synchronous_pragma_value())
    schema_mismatch = version != "unknown" and version != expected
    pragma_mismatch = (
        journal_mode != "wal"
        or busy_timeout_value != expected_busy
        or foreign_keys_value != expected_foreign_keys
        or synchronous_value != expected_synchronous
    )
    status = "ok" if not schema_mismatch and not pragma_mismatch else "warn"
    detail = (
        f"schema={version}; expected={expected}; "
        f"journal={journal_mode}; busy_timeout={busy_timeout_value}; "
        f"foreign_keys={foreign_keys_value}; synchronous={synchronous_value}; "
        f"quick_check={quick_check}"
    )
    if schema_mismatch:
        detail += (
            f"; persisted schema version differs from SQLiteSwarmStore "
            f"expected version {expected}"
        )
    if pragma_mismatch:
        detail += (
            f"; connection PRAGMA policy mismatch "
            f"(expected journal=wal busy_timeout={expected_busy} "
            f"foreign_keys={expected_foreign_keys} "
            f"synchronous={expected_synchronous})"
        )
    return Check("sqlite-state", status, detail)


def _state_identity_check(root: Path, state_dir: Path) -> Check:
    """Warn when the active state dir looks like a fork of a nested repo's.

    ``default_state_dir`` hashes ``git root or cwd``. Opening a session one
    level above the real checkout makes the ``or`` fallback fire, splitting a
    single logical project into two state dirs — the sqlite-state row above
    then reports the near-empty wrong one as a benign "no local sqlite state
    yet" optional. This row names the busy dir instead.

    Detect-only: nothing here changes what any path resolves to. ``state_dir``
    is passed explicitly by ``run_doctor``, which keeps the probe git-free —
    doctor adds no git subprocess for this check.
    """
    from puppetmaster.state_health import (
        GUARD_VERDICTS,
        VERDICT_NEW,
        VERDICT_NOT_PROJECT_SCOPED,
        VERDICT_UNAVAILABLE,
        diagnose_state_dir,
    )

    diagnosis = diagnose_state_dir(cwd=root, state_dir=state_dir)
    evidence = list(diagnosis.evidence)

    if diagnosis.verdict == VERDICT_UNAVAILABLE:
        return Check(
            "state-identity",
            "warn",
            f"state dir identity probe unavailable; {'; '.join(evidence)}",
            evidence,
        )

    if diagnosis.suspect and diagnosis.candidates:
        best = diagnosis.candidates[0]
        return Check(
            "state-identity",
            "warn",
            (
                f"{state_dir.name} holds {diagnosis.active.job_count} job(s) but "
                f"{best.state_dir.name} holds {best.job_count}; this folder is not a "
                f"git repository, so state forked to a second project dir. "
                f"Re-run from the git root ({best.workspace.name}), pass an explicit "
                f"--state-dir, or use `puppetmaster projects` and "
                f"`puppetmaster dashboard --all-projects` to reach the other history."
            ),
            evidence,
        )

    # A brand-new project has nothing to compare against yet, and an
    # explicitly pinned state dir is out of scope by construction.
    if diagnosis.verdict in {VERDICT_NEW, VERDICT_NOT_PROJECT_SCOPED}:
        return Check(
            "state-identity",
            "optional",
            f"{diagnosis.verdict}; {state_dir.name}",
            evidence,
        )

    guarded = "guarded" if diagnosis.verdict in GUARD_VERDICTS else "healthy"
    return Check(
        "state-identity",
        "ok",
        f"{guarded}: {diagnosis.verdict}; {state_dir.name} "
        f"({diagnosis.active.job_count} job(s))",
        evidence,
    )


def _git_clean_check(root: Path) -> Check:
    if shutil.which("git") is None:
        return Check("git-status", "optional", "git not available")
    completed = subprocess.run(
        ["git", "status", "--short"],
        cwd=root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        return Check("git-status", "optional", "not a git repository")
    detail = completed.stdout.strip()
    return Check("git-status", "ok" if not detail else "warn", detail or "clean")

def _pi_cli_command(env: Optional[Mapping[str, str]] = None) -> str:
    probe = env if env is not None else os.environ
    return (probe.get("PI_COMMAND") or "pi").strip() or "pi"


# Windows PATHEXT suffixes we treat as the same CLI as a bare name.
# shutil.which already honors PATHEXT, but a stub named ``pi`` (no extension)
# is invisible on Windows, and a real ``pi.exe`` fails a naive
# ``name == "pi" or name.startswith("pi-")`` check.
_PI_PATHEXT = (".exe", ".cmd", ".bat", ".com")


def _pi_cli_name_ok(name: str) -> bool:
    """Accept resolved basenames ``pi``, ``pi.exe``, and ``pi-*`` (plus PATHEXT)."""
    n = (name or "").lower()
    stem = n
    for ext in _PI_PATHEXT:
        if stem.endswith(ext):
            stem = stem[: -len(ext)]
            break
    return stem == "pi" or stem.startswith("pi-") or n == "pi" or n.startswith("pi-")


def _pi_which_on_path(command: str, path_value: Optional[str], pathext: Optional[str]) -> Optional[str]:
    """Locate the Pi CLI without assuming POSIX ``which`` semantics.

    Order: ``shutil.which`` on the given command, then ``pi.exe`` when the
    command is the bare CLI, then a PATH-directory scan for either filename
    (and PATHEXT variants). A file literally named ``pi`` with no extension
    is a valid stub on Windows CI.
    """
    names: list[str] = []
    # Honor an explicit PI_COMMAND path first (absolute or with a separator).
    direct = Path(command).expanduser()
    if os.path.isabs(str(direct)) or os.sep in command or (os.altsep and os.altsep in command):
        try:
            if direct.is_file():
                return str(direct)
        except OSError:
            pass
    found = shutil.which(command, path=path_value)
    if found:
        return found

    cmd_name = Path(command).name
    if cmd_name:
        names.append(cmd_name)
    if cmd_name.lower() in ("", "pi", "pi.exe"):
        for extra in ("pi", "pi.exe"):
            if extra.lower() not in {n.lower() for n in names} and extra.lower() != command.lower():
                names.append(extra)

    search_path = path_value
    for name in names:
        found = shutil.which(name, path=search_path)
        if found:
            return found

    exts: list[str] = []
    raw_ext = pathext if pathext is not None else os.environ.get("PATHEXT", "")
    if raw_ext:
        exts = [e for e in raw_ext.split(os.pathsep) if e]

    for directory in (search_path or "").split(os.pathsep):
        if not directory:
            continue
        folder = Path(directory)
        try:
            if not folder.is_dir():
                continue
        except OSError:
            continue
        for name in names:
            candidate = folder / name
            try:
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                pass
            for ext in exts:
                if name.lower().endswith(ext.lower()):
                    continue
                extra = folder / f"{name}{ext}"
                try:
                    if extra.is_file():
                        return str(extra)
                except OSError:
                    continue
    return None


def _pi_cli_visible(env: Optional[Mapping[str, str]] = None) -> bool:
    probe = env if env is not None else os.environ
    command = _pi_cli_command(probe)
    resolved = _pi_which_on_path(command, probe.get("PATH"), probe.get("PATHEXT"))
    if resolved is None:
        candidate = Path(command).expanduser()
        try:
            if candidate.is_file():
                return _pi_cli_name_ok(candidate.name)
        except OSError:
            return False
        return False
    return _pi_cli_name_ok(Path(resolved).name)


def _pi_package_files_ok(pkg: Optional[Path]) -> bool:
    if pkg is None:
        return False
    return (
        (pkg / "package.json").is_file()
        and (pkg / "extensions" / "puppetmaster-mcp.ts").is_file()
        and (pkg / "skills" / "puppetmaster-pilot" / "SKILL.md").is_file()
    )


def pi_pilot_check(*, env=None) -> Check:
    """Pi TUI/pilot health: CLI visible + package listed + MCP reachable."""
    from puppetmaster.installers import (
        bundled_pi_package_dir,
        handshake_mcp_server,
        pi_agent_dir,
        _read_json_object,
        _settings_has_package,
    )

    probe_env = env if env is not None else os.environ
    fixes = []
    pieces = []
    cli_ok = _pi_cli_visible(probe_env)
    if cli_ok:
        pieces.append("pi CLI visible")
    else:
        fixes.append("install the Pi CLI (@earendil-works/pi-coding-agent) and put pi on PATH")
    agent = pi_agent_dir(probe_env)
    settings_path = agent / "settings.json"
    mcp_path = agent / "mcp.json"
    pkg = bundled_pi_package_dir()
    files_ok = _pi_package_files_ok(pkg)
    listed = False
    if pkg is not None and settings_path.is_file():
        try:
            settings = _read_json_object(settings_path)
        except Exception:
            settings = {}
        listed = _settings_has_package(settings, pkg)
    package_ok = files_ok and listed
    if package_ok:
        pieces.append("pi-package extension+skill listed in settings.json")
    else:
        pkg_hint = str(pkg) if pkg is not None else "<bundled puppetmaster/pi_package>"
        if not files_ok:
            fixes.append("restore the bundled Pi package (reinstall puppetmaster-ai); expected extension + skill under " + pkg_hint)
        if not listed:
            fixes.append("load the package/extension: puppetmaster install-pi-mcp (or pi install " + pkg_hint + ")")
    mcp_ok = False
    mcp_detail = ""
    if mcp_path.is_file():
        try:
            mcp = _read_json_object(mcp_path)
        except Exception as exc:
            mcp_detail = "mcp.json unreadable: " + repr(exc)
            mcp = {}
        servers = mcp.get("mcpServers") if isinstance(mcp, dict) else {}
        entry = servers.get("puppetmaster") if isinstance(servers, dict) else None
        if isinstance(entry, dict) and entry.get("command"):
            from puppetmaster.installers import HandshakeResult
            skip = str(probe_env.get("PUPPETMASTER_PI_SKIP_HANDSHAKE") or "") == "1"
            handshake = HandshakeResult(ok=True, tool_count=-1) if skip else handshake_mcp_server(str(entry.get("command")))
            mcp_ok = handshake.ok
            if handshake.ok:
                mcp_detail = "MCP reachable (%s tools)" % handshake.tool_count
            else:
                mcp_detail = "MCP not reachable: " + handshake.error
        else:
            mcp_detail = "no puppetmaster stdio entry in mcp.json"
    else:
        mcp_detail = "no " + str(mcp_path)
    if mcp_ok:
        pieces.append(mcp_detail)
    else:
        fixes.append("make Puppetmaster MCP reachable: puppetmaster install-pi-mcp. " + mcp_detail)
    if cli_ok and package_ok and mcp_ok:
        return Check("pi-pilot", "ok", "healthy Pi pilot -- " + "; ".join(pieces) + ". Pi stays the TUI, not a worker.")
    if not cli_ok and not package_ok and not mcp_ok:
        return Check("pi-pilot", "warn", "Pi pilot not installed. Fix: " + " ".join(fixes))
    return Check("pi-pilot", "error", "Pi pilot incomplete. Fix: " + " ".join(fixes))


def _omp_cli_name_ok(name: str) -> bool:
    n = (name or "").strip().lower()
    if n.endswith(".exe"):
        n = n[:-4]
    return n in {"omp", "ohmypi", "oh-my-pi"}


def _omp_cli_visible(env: Optional[Mapping[str, str]] = None) -> bool:
    """True when an omp/ohmypi CLI is on PATH (including Windows omp.exe)."""
    probe = env if env is not None else os.environ
    command = (probe.get("OMP_COMMAND") or "omp").strip() or "omp"
    path_value = probe.get("PATH")
    found = shutil.which(command, path=path_value)
    if found and _omp_cli_name_ok(Path(found).name):
        return True
    names = ["omp", "omp.exe"]
    cmd_name = Path(command).name
    if cmd_name and cmd_name.lower() not in {n.lower() for n in names}:
        names.insert(0, cmd_name)
        if not cmd_name.lower().endswith(".exe"):
            names.insert(1, cmd_name + ".exe")
    for name in names:
        hit = shutil.which(name, path=path_value)
        if hit and _omp_cli_name_ok(Path(hit).name):
            return True
    for directory in (path_value or "").split(os.pathsep):
        if not directory:
            continue
        folder = Path(directory)
        try:
            if not folder.is_dir():
                continue
        except OSError:
            continue
        for name in names:
            try:
                if (folder / name).is_file() and _omp_cli_name_ok(name):
                    return True
            except OSError:
                continue
    return False


def omp_pilot_check(*, env=None) -> Check:
    """OMP / oh-my-pi TUI/pilot health: optional when absent, never CI-fail.

    Status is optional/ok/warn only. Missing ``omp`` CLI is not an error.
    """
    from puppetmaster.installers import (
        handshake_mcp_server,
        omp_agent_dir,
        _read_json_object,
    )

    probe_env = env if env is not None else os.environ
    cli_ok = _omp_cli_visible(probe_env)
    agent = omp_agent_dir(probe_env)
    mcp_path = agent / "mcp.json"
    mcp_ok = False
    mcp_detail = ""
    if mcp_path.is_file():
        try:
            mcp = _read_json_object(mcp_path)
        except Exception as exc:
            mcp_detail = "mcp.json unreadable: " + repr(exc)
            mcp = {}
        servers = mcp.get("mcpServers") if isinstance(mcp, dict) else {}
        entry = servers.get("puppetmaster") if isinstance(servers, dict) else None
        if isinstance(entry, dict) and entry.get("command"):
            from puppetmaster.installers import HandshakeResult
            skip = str(probe_env.get("PUPPETMASTER_OMP_SKIP_HANDSHAKE") or "") == "1"
            handshake = HandshakeResult(ok=True, tool_count=-1) if skip else handshake_mcp_server(str(entry.get("command")))
            mcp_ok = handshake.ok
            if handshake.ok:
                mcp_detail = "MCP reachable (%s tools)" % handshake.tool_count
            else:
                mcp_detail = "MCP not reachable: " + handshake.error
        else:
            mcp_detail = "no puppetmaster stdio entry in mcp.json"
    else:
        mcp_detail = "no " + str(mcp_path)
    if mcp_ok:
        extra = "omp CLI visible" if cli_ok else "omp CLI not required"
        return Check(
            "omp-pilot",
            "ok",
            "healthy OMP pilot -- " + extra + "; " + mcp_detail
            + ". OMP stays the TUI, not a worker.",
        )
    if not cli_ok and not mcp_ok:
        return Check(
            "omp-pilot",
            "optional",
            "OMP / oh-my-pi TUI not installed. Optional: puppetmaster install-omp-mcp "
            "(writes ~/.omp/agent/mcp.json). Missing omp CLI is not a failure.",
        )
    return Check(
        "omp-pilot",
        "warn",
        "OMP pilot incomplete. Fix: puppetmaster install-omp-mcp. " + mcp_detail,
    )
