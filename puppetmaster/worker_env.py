"""The secret variables that reach a worker agent.

A worker agent runs commands that a model writes, and each of those commands
can read the environment of the agent (``printenv``, a crash dump, a log, a
request to a host). So a variable whose name has the shape of a secret reaches
the agent only when its own CLI needs it to sign in, or when the operator passes
it with ``PUPPETMASTER_WORKER_ENV_PASS``. Each other variable passes unchanged.

A shell startup file (``~/.zshenv``, ``~/.zshrc``) can export a secret again in
the agent's own shell. So the shell of a Codex or Claude Code worker also drops
each secret-named variable of the env that started it (see
:func:`shell_secret_names`), the CLI's own sign-in too: a model-written command
does not sign the CLI in. A secret that only a startup file exports, and that
the env of Puppetmaster does not have, is outside what Puppetmaster can see.

This limits what a prompt-injected worker can read from its environment. It is
not a sandbox: a worker with a shell can still read files of the user.
"""
from __future__ import annotations

import fnmatch
import os
import re
import secrets
import shlex
import signal
import subprocess
from pathlib import Path
from typing import Iterable, Mapping, Optional

PASS_ENV = "PUPPETMASTER_WORKER_ENV_PASS"

# A secret word is the last word of the name (GH_TOKEN, NPM_CONFIG__AUTH,
# SIGNING_KEY, OPENAI_API_KEY_2), a TOKEN or BEARER word before a last qualifier
# word (AWS_BEARER_TOKEN_BEDROCK, GH_TOKEN_PROD), or one of the words that only a
# secret has appears anywhere (AWS_SECRET_ACCESS_KEY, DB_PASSWORD_FILE). A word
# that only counts or sizes a secret stays: PUPPETMASTER_SKILL_TOKEN_BUDGET,
# MAX_TOKENS, TOKEN_LIMIT.
_SIZE_WORDS = "BUDGET|LIMIT|LIMITS|COUNT|COUNTS|MAX|MIN|SIZE|LEN|LENGTH|RATE|RATIO|USAGE|CAP|WINDOW"
_SECRET_NAME = re.compile(
    r"(?:^|_)(?:TOKEN|AUTHTOKEN|AUTH|KEY)(?:_\d+)?$"
    r"|(?:^|_)(?:TOKEN|BEARER)_(?!(?:" + _SIZE_WORDS + r")(?:_\d+)?$)[A-Z0-9]+(?:_\d+)?$"
    r"|API_?KEY|ACCESS_KEY|PRIVATE_KEY|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL",
    re.IGNORECASE,
)

# The sign-in variables that each agent CLI reads: from the Claude Code binary, the
# Codex and fx source, and the Antigravity CLI docs (antigravity.google/docs/cli/install).
_SIGN_IN = {
    "claude-code": (
        "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_FOUNDRY_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
    ),
    "codex": ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN"),
    "cursor": ("CURSOR_API_KEY",),
    # Antigravity reads only GEMINI_API_KEY; the ADC file only with AGY_ADC_AUTH (below).
    # AGY_ADC_AUTH is the ADC switch; its name has the shape of a secret.
    "antigravity": ("GEMINI_API_KEY", "AGY_ADC_AUTH"),
    # fx calls models only through the Vercel AI Gateway (src/*.zig reads no provider key).
    "fx": ("AI_GATEWAY_API_KEY", "FX_AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"),
}

# Cloud sign-in of Claude Code: kept only while its switch is on, so the cloud
# keys of a user who does not run Claude Code on that cloud stay out.
_CLAUDE_CLOUD = {
    "CLAUDE_CODE_USE_BEDROCK": (
        "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
        "AWS_BEARER_TOKEN_BEDROCK", "AWS_SHARED_CREDENTIALS_FILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    ),
    "CLAUDE_CODE_USE_VERTEX": ("GOOGLE_APPLICATION_CREDENTIALS",),
    "CLAUDE_CODE_USE_FOUNDRY": (
        "AZURE_TOKEN_CREDENTIALS", "AZURE_FEDERATED_TOKEN_FILE", "AZURE_CLIENT_SECRET",
    ),
}

_ON = {"1", "true", "yes", "on"}


# Puppetmaster's own settings whose names have the shape of a secret.
# PM_BROWSER_ISOLATE_KEY is "job_id:task_id" (browser_cdp.stamp_worker_isolate).
_NOT_SECRET = frozenset({"PM_BROWSER_ISOLATE_KEY"})


def is_secret_name(name: str) -> bool:
    return name not in _NOT_SECRET and bool(_SECRET_NAME.search(name))


def _model_provider_keys() -> set:
    """Each key variable of each model provider that Puppetmaster knows, with its rotation siblings."""
    from puppetmaster.providers import PROVIDER_REGISTRY, _numbered_env_names

    names: set = set()
    for desc in PROVIDER_REGISTRY.values():
        for var in desc.api_key_env_vars:
            names.update(_numbered_env_names(var))
    return names


def sign_in_names(adapter: Optional[str], env: Mapping[str, str]) -> frozenset:
    """The secret-named variables that the CLI of ``adapter`` can need to sign in.

    An adapter that is not in the table (Hermes, a registered one) can call any
    model provider, so it keeps each model provider key, and no other secret.
    None means no CLI: nothing is kept.
    """
    if adapter is None:
        return frozenset()
    if adapter not in _SIGN_IN:
        return frozenset(_model_provider_keys())
    names = set(_SIGN_IN[adapter])
    if adapter == "claude-code":
        for switch, cloud in _CLAUDE_CLOUD.items():
            if str(env.get(switch, "")).strip().lower() in _ON:
                names.update(cloud)
    elif adapter == "antigravity":
        if str(env.get("AGY_ADC_AUTH", "")).strip().lower() in _ON:
            names.add("GOOGLE_APPLICATION_CREDENTIALS")
    elif adapter == "codex":
        from puppetmaster import codex_home

        names.update(codex_home.provider_env_keys(env))
    return frozenset(names)


def _pass_patterns(env: Mapping[str, str]) -> list:
    raw = str(env.get(PASS_ENV, ""))
    return [part.strip() for part in raw.split(",") if part.strip()]


def withhold_secrets(
    env: Mapping[str, str], *, keep: Iterable[str] = ()
) -> "tuple[dict, list]":
    """``env`` without its secret-named variables, except ``keep`` and the operator's pass list.

    Returns the new env and the withheld names, sorted. Names only: a value is
    never read. ``PUPPETMASTER_WORKER_ENV_PASS`` is a comma list of names or
    shell patterns (``GH_TOKEN,NPM_*``); ``*`` passes every variable.
    """
    kept = set(keep)
    patterns = _pass_patterns(env)
    out: dict = {}
    withheld: list = []
    for name, value in env.items():
        if (is_secret_name(name) and name not in kept
                and not any(fnmatch.fnmatchcase(name, p) for p in patterns)):
            withheld.append(name)
            continue
        out[name] = value
    return out, sorted(withheld)


def worker_env(env: Mapping[str, str], adapter: Optional[str]) -> "tuple[dict, list]":
    """The env for a worker of ``adapter``, and the withheld names (see the module text)."""
    return withhold_secrets(env, keep=sign_in_names(adapter, env))


def withheld_hint(names: Iterable[str]) -> str:
    """The text for a sign-in failure of a worker whose env had names withheld, else ""."""
    names = sorted(names)
    if not names:
        return ""
    return (
        f"Puppetmaster withheld {len(names)} secret-named variable(s) from this worker: "
        f"{', '.join(names)}. If the CLI signs in with one of them, pass it with "
        f"{PASS_ENV}=<NAME> (a comma list; * passes all)."
    )


def shell_secret_names(env: Mapping[str, str]) -> list:
    """The secret-named variables of ``env`` that the agent's shell must not get (pass list aside)."""
    return withhold_secrets(env)[1]


def write_claude_shell_file(env: dict, names: Iterable[str], path: Path) -> None:
    """Make Claude Code unset ``names`` before each Bash command, with ``CLAUDE_ENV_FILE``.

    Claude Code sources that file after the shell starts, so a startup file that
    exports a secret again does not win. A file the caller set runs first. The
    file holds names only. A failed write leaves ``env`` as it was.
    """
    from puppetmaster.fs_permissions import write_private_text

    lines = ["# Puppetmaster: secret-named variables the worker's shell does not get (worker_env.py)."]
    previous = env.get("CLAUDE_ENV_FILE")
    if previous and os.path.realpath(previous) != os.path.realpath(path):
        lines.append(f"[ -f {shlex.quote(previous)} ] && . {shlex.quote(previous)}")
    lines.append("unset " + " ".join(sorted(n for n in names if _NAME.fullmatch(n))))
    try:
        write_private_text(path, "\n".join(lines) + "\n", lock=False)
    except OSError:
        return
    env["CLAUDE_ENV_FILE"] = str(path)


# The user's shell answers which names its startup files export: no shell
# grammar of ours. The child prints names only (awk over ENVIRON), so no
# value leaves it. "every" is a plain `$SHELL -c` (zsh reads ~/.zshenv there,
# so each worker command shell gets it); "login" adds what a login or
# interactive shell exports on top.
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# A random marker line comes first: text that a startup file prints goes
# before it and is not read as a name.
_LIST_NAMES = "printf '\\n%s\\n' {marker}; awk 'BEGIN {{ for (k in ENVIRON) print k }}'"
SHELL_PROBE_SECONDS = 10.0
_PROBE_MODES = (("every", ("-c",)), ("login", ("-l", "-i", "-c")))


def _shell_names(shell: str, flags: tuple, home: Path, timeout: float) -> set:
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "SHELL": shell, "TERM": "dumb"}
    for key in ("USER", "LOGNAME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    marker = "PM_NAMES_" + secrets.token_hex(8)
    proc = subprocess.Popen([shell, *flags, _LIST_NAMES.format(marker=marker)], env=env, cwd=str(home), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)  # An interactive startup file can start children.
        except OSError:
            pass
        proc.communicate()
        raise
    lines = out.decode("utf-8", "replace").split("\n")
    if proc.returncode != 0 or marker not in lines:
        raise OSError(f"the shell exited {proc.returncode} with no name list")
    tail = lines[len(lines) - 1 - lines[::-1].index(marker) + 1:]
    return {n for n in tail if _NAME.fullmatch(n)}


def shell_exported_secrets(home: Path, shell: Optional[str] = None,
                           timeout: Optional[float] = None) -> dict:
    """``{"shell", "every", "login", "errors"}``: the secret-named variables that ``shell`` exports from its startup files. Names only.

    ``login`` lists only the names that ``every`` does not. ``errors`` names
    each mode that gave no answer (no POSIX shell, a timeout, a start failure).
    """
    shell = shell or os.environ.get("SHELL") or "/bin/sh"
    result: dict = {"shell": shell, "every": [], "login": [], "errors": {}}
    if os.name == "nt" or not os.path.isabs(shell) or not os.access(shell, os.X_OK):
        result["errors"] = {mode: "no POSIX shell" for mode, _ in _PROBE_MODES}
        return result
    seen: set = set()
    for mode, flags in _PROBE_MODES:
        try:
            names = _shell_names(shell, flags, home, SHELL_PROBE_SECONDS if timeout is None else timeout)
        except subprocess.TimeoutExpired:
            result["errors"][mode] = "the shell did not answer"
            continue
        except OSError as exc:
            result["errors"][mode] = str(exc) if str(exc).startswith("the shell") else type(exc).__name__
            continue
        result[mode] = sorted(n for n in names - seen if is_secret_name(n))
        seen |= names
    return result
