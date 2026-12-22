"""User-owned registry of LLM models for the Puppetmaster router.

This is intentionally a **declarative, user-managed** registry instead
of a hardcoded list of model names + prices. Model availability and
pricing change constantly, every user has different keys and rate
limits, and capability is subjective. The right shape: the user
describes their own models, the router uses what they describe.

The registry lives at ``~/.puppetmaster/models.json`` by default
(overridable with ``PUPPETMASTER_MODELS_PATH`` or ``--registry-path``).
It is **not** committed to the repo because it can contain pricing
preferences and references to environment-variable names that resolve
to API keys.

Each entry pairs:

* a stable user-chosen ``id`` (e.g. ``anthropic/claude-opus``)
* the Puppetmaster ``adapter`` that knows how to invoke it
  (``claude-code``, ``cursor``, or a future raw HTTP adapter)
* ``adapter_model_name``: the literal string the adapter passes
  through to the underlying SDK / CLI / API
* user-asserted ``capability_score`` (0–100)
* ``input_per_mtok_usd`` / ``output_per_mtok_usd`` for cost estimation
* ``context_window`` in tokens
* free-form ``tags`` for policy matching (e.g. ``frontier``, ``cheap``,
  ``long-context``, ``reasoning``, ``code``)
* optional ``payload_defaults`` injected into task payloads whenever this
  entry is routed (for adapter-specific knobs such as effort)
* optional ``output_token_multiplier`` for honest cost estimates when a
  variant burns more or fewer output tokens than its base model
"""
from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
import math
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

from puppetmaster.fs_permissions import write_private_text
from puppetmaster.interprocess_lock import InterProcessFileLock

REGISTRY_ENV = "PUPPETMASTER_MODELS_PATH"
REGISTRY_SCHEMA_VERSION = 1

# Discovery names are user-facing source names, while registry entries use
# adapter names. Keep this mapping in the shared registry layer so diagnostics,
# CLI discovery, and preflight cannot silently disagree about which entries a
# catalog describes.
DISCOVERY_SOURCE_TO_ADAPTER: dict[str, str] = {
    "cursor": "cursor",
    "openai": "openai",
    "anthropic": "claude-code",
    "claude": "claude-code",
    "codex": "codex",
    "hermes": "hermes",
    "agentic": "agentic",
    "antigravity": "antigravity",
    "agy": "antigravity",
}

# Registry rows are executable authority, so adapter aliases and arbitrary
# future strings are not accepted here.  New model-backed adapters must first
# become canonical discovery/runtime adapters and then be added to this set.
REGISTRY_ADAPTERS = frozenset(DISCOVERY_SOURCE_TO_ADAPTER.values())


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    """A real number that a float can hold (an int such as 10**400 is not)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        float(value)
    except OverflowError:
        return False
    return True


@dataclass(frozen=True)
class ModelSpec:
    """One model in the registry.

    See module docstring for field semantics. ``id`` is user-chosen and
    must be unique within the registry. ``adapter`` must be the name
    of a Puppetmaster adapter that exists at runtime — bad names will
    surface as routing failures, not silent fallbacks.
    """

    id: str
    adapter: str
    adapter_model_name: str
    capability_score: int = 50
    input_per_mtok_usd: float = 0.0
    output_per_mtok_usd: float = 0.0
    context_window: int = 0
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    enabled: bool = True
    disabled_reason: str = ""
    disabled_authority: str = ""
    # Retirement is a durable, user-authorized quarantine.  It is deliberately
    # separate from ``enabled``: a temporary disable may later be toggled,
    # while discovery must never infer that a retired identity is available.
    retired: bool = False
    retirement_reason: str = ""
    retirement_authority: str = ""
    payload_defaults: dict[str, Any] = field(default_factory=dict)
    output_token_multiplier: float = 1.0
    # Billing source for routing cost-containment. ``plan`` = covered by a
    # subscription the user already pays for (Cursor plan, Claude Max,
    # ChatGPT/Codex sub) so marginal spend stays inside that package;
    # ``api`` = billed per-token to a raw provider key (out-of-pocket);
    # ``unknown`` = depends on runtime auth and should be resolved by
    # :mod:`puppetmaster.platform_billing` detection. The router prefers
    # ``plan`` at sufficient capability unless the caller opts into API spend.
    billing: str = "unknown"
    # Optional per-role evidence cards keyed by TaskSignals.role. A card's
    # ``capability`` (int 0-100) overrides ``capability_score`` for that role
    # only; ``capability_score`` stays the explicit manual fallback.
    role_scorecards: dict[str, dict] = field(default_factory=dict)
    # Optional provenance for imported / calibrated cards. ``source`` is one of
    # manual, community_baseline, local_audit, none.
    score_provenance: dict = field(default_factory=dict)

    _VALID_BILLING = ("plan", "api", "unknown")

    def __post_init__(self) -> None:
        for field_name, value in (
            ("id", self.id),
            ("adapter", self.adapter),
            ("adapter_model_name", self.adapter_model_name),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
            if value != value.strip():
                raise ValueError(f"{field_name} must not contain surrounding whitespace")
        if not isinstance(self.enabled, bool):
            raise ValueError(f"enabled for {self.id} must be a boolean")
        if not isinstance(self.retired, bool):
            raise ValueError(f"retired for {self.id} must be a boolean")
        for field_name, value in (
            ("disabled_reason", self.disabled_reason),
            ("disabled_authority", self.disabled_authority),
            ("retirement_reason", self.retirement_reason),
            ("retirement_authority", self.retirement_authority),
        ):
            if not isinstance(value, str):
                raise ValueError(f"{field_name} for {self.id} must be a string")
            if value and not value.strip():
                raise ValueError(f"{field_name} for {self.id} must not be blank")
        if bool(self.disabled_reason.strip()) != bool(self.disabled_authority.strip()):
            missing = "authority" if self.disabled_reason.strip() else "reason"
            raise ValueError(f"disabled {missing} for {self.id} must be non-empty")
        if self.retired:
            if not isinstance(self.retirement_reason, str) or not self.retirement_reason.strip():
                raise ValueError(f"retirement reason for {self.id} must be non-empty")
            if (
                not isinstance(self.retirement_authority, str)
                or not self.retirement_authority.strip()
            ):
                raise ValueError(f"retirement authority for {self.id} must be non-empty")
            if self.enabled:
                raise ValueError(f"retired model {self.id} must have enabled=false")
        if not _is_int(self.capability_score):
            raise ValueError(f"capability_score for {self.id} must be a whole number")
        if not _is_int(self.context_window):
            raise ValueError(f"context_window for {self.id} must be a whole number")
        for field_name in ("input_per_mtok_usd", "output_per_mtok_usd", "output_token_multiplier"):
            if not _is_number(getattr(self, field_name)):
                raise ValueError(f"{field_name} for {self.id} must be a number")
        if not isinstance(self.tags, list) or not all(isinstance(tag, str) for tag in self.tags):
            raise ValueError(f"tags for {self.id} must be a list of strings")
        if not isinstance(self.notes, str):
            raise ValueError(f"notes for {self.id} must be a string")
        if not 0 <= self.capability_score <= 100:
            raise ValueError(
                f"capability_score for {self.id} must be 0..100, got {self.capability_score}"
            )
        for price in (self.input_per_mtok_usd, self.output_per_mtok_usd):
            if not math.isfinite(price) or price < 0:
                raise ValueError(f"per-token cost for {self.id} must be finite and non-negative")
        if self.context_window < 0:
            raise ValueError(f"context_window for {self.id} must not be negative")
        if not math.isfinite(self.output_token_multiplier) or self.output_token_multiplier <= 0:
            raise ValueError(
                f"output_token_multiplier for {self.id} must be greater than 0"
            )
        if not isinstance(self.payload_defaults, dict):
            raise ValueError(
                f"payload_defaults for {self.id} must be a JSON object, "
                f"got {type(self.payload_defaults).__name__}"
            )
        if not isinstance(self.role_scorecards, dict):
            raise ValueError(
                f"role_scorecards for {self.id} must be a JSON object, "
                f"got {type(self.role_scorecards).__name__}"
            )
        if not isinstance(self.score_provenance, dict):
            raise ValueError(
                f"score_provenance for {self.id} must be a JSON object, "
                f"got {type(self.score_provenance).__name__}"
            )
        if self.billing not in self._VALID_BILLING:
            raise ValueError(
                f"billing for {self.id} must be one of {self._VALID_BILLING}, got {self.billing!r}"
            )

    @property
    def is_routable(self) -> bool:
        """Whether routing and direct-pin resolution may use this model."""
        return self.enabled and not self.retired

    @property
    def is_plan_billed(self) -> bool:
        """True when this model is covered by a subscription (no marginal API spend)."""
        return self.billing == "plan"

    def estimate_cost_usd(self, tokens_in: int, tokens_out: int) -> float:
        """USD cost estimate for one call. Linear; ignores caching / batching."""
        scaled_tokens_out = tokens_out * self.output_token_multiplier
        return (
            (tokens_in / 1_000_000.0) * self.input_per_mtok_usd
            + (scaled_tokens_out / 1_000_000.0) * self.output_per_mtok_usd
        )

    def marginal_cost_usd(self, tokens_in: int, tokens_out: int) -> float:
        """Marginal USD this call adds to the user's bill; subscription-covered models add nothing."""
        if self.is_plan_billed:
            return 0.0
        return self.estimate_cost_usd(tokens_in, tokens_out)

    def routing_cost_usd(self, tokens_in: int, tokens_out: int) -> float:
        """Nominal usage cost used to rank models within a shared plan pool.

        Plan-billed models have zero marginal USD, but Cursor still consumes
        finite first-party usage at model-specific rates. Routing uses the
        nominal rate for quality/cost decisions while accounting continues to
        report the true marginal bill via :meth:`marginal_cost_usd`.
        """
        return self.estimate_cost_usd(tokens_in, tokens_out)


def default_registry_path() -> Path:
    """Where the registry lives by default.

    Honors ``$PUPPETMASTER_MODELS_PATH`` first; otherwise uses
    ``~/.puppetmaster/models.json``. We deliberately keep this OUT of
    the per-project state dir because models are a per-user concept.
    """
    env = os.environ.get(REGISTRY_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".puppetmaster" / "models.json"


def load_registry(path: Optional[Path] = None) -> list[ModelSpec]:
    """Read and atomically validate the user-owned registry authority.

    Both documented shapes are accepted: a top-level list of model objects,
    and an object containing a ``models`` list.  Unknown model fields remain
    forward-compatible, but malformed envelopes, rows, identities, and
    adapters fail closed instead of returning a partial or empty registry.
    """
    resolved = path or default_registry_path()
    if not resolved.is_file():
        return []
    try:
        raw = json.loads(resolved.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"models registry at {resolved} is not valid JSON: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise RuntimeError(f"models registry at {resolved} is not UTF-8: {exc}") from exc
    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        if "models" not in raw:
            raise RuntimeError(
                f"models registry at {resolved} must contain a 'models' list"
            )
        entries = raw["models"]
        version = raw.get("schema_version", REGISTRY_SCHEMA_VERSION)
        if type(version) is not int or version != REGISTRY_SCHEMA_VERSION:
            raise RuntimeError(
                f"models registry at {resolved} has unsupported schema_version "
                f"{version!r}; expected {REGISTRY_SCHEMA_VERSION}"
            )
    else:
        raise RuntimeError(
            f"models registry at {resolved} must be a list or an object containing 'models'"
        )
    if not isinstance(entries, list):
        raise RuntimeError(f"models registry at {resolved} field 'models' must be a list")

    specs: list[ModelSpec] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, Mapping):
            raise RuntimeError(
                f"models registry at {resolved} entry {index} must be an object"
            )
        missing = [
            name
            for name in ("id", "adapter", "adapter_model_name")
            if name not in entry
        ]
        if missing:
            raise RuntimeError(
                f"models registry at {resolved} entry {index} is missing required "
                f"field(s): {', '.join(missing)}"
            )
        kwargs = {
            k: v for k, v in entry.items() if k in ModelSpec.__dataclass_fields__
        }
        try:
            specs.append(ModelSpec(**kwargs))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"models registry at {resolved} entry {index} is invalid: {exc}"
            ) from exc
    try:
        validate_registry(specs)
    except ValueError as exc:
        raise RuntimeError(f"models registry at {resolved} is invalid: {exc}") from exc
    return specs


def save_registry(
    specs: Iterable[ModelSpec], path: Optional[Path] = None
) -> Path:
    """Persist the registry. Creates parent dirs. Returns the written path."""
    resolved = path or default_registry_path()
    materialized = list(specs)
    validate_registry(materialized)
    payload: dict[str, Any] = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "models": [_spec_to_jsonable(spec) for spec in materialized],
    }
    # A registry is user-global. Serialize writers even when callers provide
    # an explicit path, and publish the complete JSON document atomically.
    with InterProcessFileLock.for_target(resolved):
        write_private_text(
            resolved, json.dumps(payload, indent=2, sort_keys=False) + "\n", lock=False
        )
    return resolved


def _spec_to_jsonable(spec: ModelSpec) -> dict[str, Any]:
    data = asdict(spec)
    # Drop fields equal to their default to keep the file readable.
    for k, default_value in [
        ("enabled", True),
        ("disabled_reason", ""),
        ("disabled_authority", ""),
        ("retired", False),
        ("retirement_reason", ""),
        ("retirement_authority", ""),
        ("notes", ""),
        ("tags", []),
        ("context_window", 0),
        ("billing", "unknown"),
        ("payload_defaults", {}),
        ("output_token_multiplier", 1.0),
        ("role_scorecards", {}),
        ("score_provenance", {}),
    ]:
        if data.get(k) == default_value:
            data.pop(k)
    return data


def _execution_identity(spec: ModelSpec) -> tuple[str, str, str]:
    """Return the adapter-scoped identity that a direct pin can execute.

    Payload defaults are part of the identity because effort/provider variants
    intentionally share a wire model name.  Two otherwise identical normalized
    identities are ambiguous authority and therefore rejected.
    """
    defaults = json.dumps(
        spec.payload_defaults or {}, sort_keys=True, separators=(",", ":")
    )
    return (
        spec.adapter,
        _normalize_model_token(spec.adapter_model_name),
        defaults,
    )


def validate_registry(specs: Iterable[ModelSpec]) -> None:
    """Validate a complete registry without accepting a partial authority."""
    ids: set[str] = set()
    identities: dict[tuple[str, str, str], str] = {}
    for index, spec in enumerate(specs):
        if not isinstance(spec, ModelSpec):
            raise ValueError(
                f"entry {index} must be ModelSpec, got {type(spec).__name__}"
            )
        if spec.adapter not in REGISTRY_ADAPTERS:
            known = ", ".join(sorted(REGISTRY_ADAPTERS))
            raise ValueError(
                f"adapter for {spec.id} must be canonical and supported; "
                f"got {spec.adapter!r} (known: {known})"
            )
        if spec.id in ids:
            raise ValueError(f"duplicate model id: {spec.id}")
        ids.add(spec.id)

        identity = _execution_identity(spec)
        prior_id = identities.get(identity)
        if prior_id is not None:
            raise ValueError(
                "duplicate or ambiguous model identity for adapter "
                f"{spec.adapter!r}: {prior_id!r} and {spec.id!r} normalize to "
                f"{identity[1]!r}"
            )
        identities[identity] = spec.id


def registry_digest(specs: Iterable[ModelSpec]) -> str:
    """Return a deterministic SHA-256 digest of routing authority.

    JSON object order is normalized, while registry row order is deliberately
    preserved because it remains routing precedence for otherwise equal
    candidates.  Material model fields, including capability, lifecycle state,
    retirement provenance, and payload defaults, remain digest inputs so
    recovery/audit can detect drift.
    """
    materialized = list(specs)
    validate_registry(materialized)
    canonical = {
        "schema_version": REGISTRY_SCHEMA_VERSION,
        "models": [asdict(spec) for spec in materialized],
    }
    encoded = json.dumps(
        canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def starter_registry() -> list[ModelSpec]:
    """A starter registry organized into the four tiers most users
    actually think in: fast/cheap, balanced, high-quality, frontier.

    Tier IDs (``cursor/composer-2-5``, ``cursor/grok-4-5``,
    ``cursor/grok-4-6``, ``cursor/gpt-5-6-luna``,
    ``cursor/gpt-5-6-terra``, ``cursor/gpt-5-6-sol``,
    ``claude-code/opus-4-6``, ``claude-code/opus-4-7``,
    ``claude-code/opus-4-8``, ``cursor/claude-opus-5``,
    ``claude-code/opus-5``, ``cursor/claude-fable-5``,
    ``claude-code/fable-5``)
    reflect a common mental model where the cheap tier is Cursor's house
    model, the balanced tier is GPT, the Cursor workhorse for ambitious
    and agentic work is Grok 4.6 (Sol-class at Grok pricing) with Grok 4.5
    kept as the prior Opus-class rung for right-sized mid-90s work, and
    the tip-of-stack frontier is Anthropic Opus 5 (near-Fable everyday) /
    Fable 5 (absolute tip).
    ``adapter_model_name`` values are the literal strings each adapter
    passes through to its SDK / CLI today (verified against Cursor's
    runtime model catalog and Anthropic's claude CLI), so the starter
    registry is callable end-to-end without edits.

    Capability scores are normalized routing scores informed by agentic coding
    benchmarks; nominal prices mirror Cursor's public model-rate table. Edit
    either to match a private plan, negotiated pool, or local measurements.
    """
    return [
        ModelSpec(
            id="cursor/composer-2-5",
            adapter="cursor",
            adapter_model_name="composer-2.5",
            capability_score=55,
            input_per_mtok_usd=0.5,
            output_per_mtok_usd=2.5,
            context_window=0,
            billing="plan",
            tags=["tools", "cursor", "cheapest", "cheap", "fast", "reading", "code", "workhorse"],
            notes=(
                "Cheapest Cursor tier and default workhorse for grunt work: "
                "verification, exploration, formatting, cleanup, and other "
                "low-stakes tasks. It is intentionally not the quality choice. "
                "Cursor plan usage is subscription-covered; the 'cheapest' tag "
                "captures relative plan/credit preference, not marginal USD."
            ),
        ),
        ModelSpec(
            id="cursor/gpt-5-6-luna",
            adapter="cursor",
            adapter_model_name="gpt-5.6-luna",
            capability_score=85,
            input_per_mtok_usd=0.2,
            output_per_mtok_usd=1.2,
            context_window=1_050_000,
            billing="plan",
            tags=["tools", "cursor", "affordable", "balanced", "fast", "vision", "code"],
            notes=(
                "Affordable GPT-5.6 Cursor tier. Prefer for capable everyday "
                "implementation and subagent work before Terra/Sol; plan-billed "
                "with no marginal API USD. Agent Arena Pareto workhorse on "
                "lanes that actually expose Luna (2026-08-24 snapshot, xHigh "
                "$0.07/task); Cursor has no effort knob, so xHigh is ranking "
                "only."
            ),
        ),
        ModelSpec(
            id="cursor/gpt-5-6-terra",
            adapter="cursor",
            adapter_model_name="gpt-5.6-terra",
            capability_score=94,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=12.0,
            context_window=1_050_000,
            billing="plan",
            tags=["tools", "cursor", "expensive", "quality", "vision", "code", "reasoning"],
            notes=(
                "Pretty-expensive GPT-5.6 Cursor quality tier. Reserve for "
                "difficult reviews and implementation where Luna/Grok are not "
                "enough; plan-billed with no marginal API USD."
            ),
        ),
        ModelSpec(
            id="cursor/gpt-5-6-sol",
            adapter="cursor",
            adapter_model_name="gpt-5.6-sol",
            capability_score=96,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            billing="plan",
            tags=["tools", "cursor", "very-expensive", "frontier", "vision", "code", "reasoning"],
            notes=(
                "Very-expensive GPT-5.6 Sol Cursor frontier tier. Reserve for "
                "the hardest reasoning and codebase-scale work; plan-billed with "
                "no marginal API USD."
            ),
        ),
        ModelSpec(
            id="cursor/grok-4-5",
            adapter="cursor",
            adapter_model_name="grok-4.5",
            capability_score=97,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=6.0,
            context_window=0,
            billing="plan",
            # Live SDK identity is grok-4.5; High+Fast is the catalog default
            # variant (params), not an expanded alias like cursor-grok-4.5-high-fast.
            payload_defaults={
                "params": [
                    {"id": "effort", "value": "high"},
                    {"id": "fast", "value": "true"},
                ]
            },
            tags=[
                "tools",
                "cursor",
                "xai",
                "frontier",
                "fast",
                "code",
                "reasoning",
                "agentic",
                "effort:high",
                "param:fast",
            ],
            notes=(
                "Previous Cursor Opus-class workhorse (released 2026-07-08); "
                "superseded as the ambitious/agentic workhorse by "
                "cursor/grok-4-6, and kept so existing pins, allowlists, and "
                "cost history stay valid. SpaceXAI Grok 4.5 via the Cursor "
                "SDK — trained alongside Cursor; ~80 TPS with ~2x token "
                "efficiency vs Opus-class peers. CursorBench 3.2 High scores "
                "66.7% (above Opus 4.8 Max at 62.3%, below Fable 5 Max at "
                "70.5%) at ~$1.51/task vs Opus Max ~$5.77 and Fable Max "
                "~$17.32; Cursor notes a training-data asterisk on that "
                "leaderboard. API list price is $2/$6 per MTok, but this "
                "entry is plan-billed ($0 marginal). capability_score=97 sits "
                "just under Opus 4.7/4.8 and under Grok 4.6, so balanced "
                "routing still right-sizes mid-90s Cursor work here instead "
                "of reaching for a Sol-class model. Default variant is "
                "High+Fast via payload_defaults.params."
            ),
        ),
        ModelSpec(
            id="cursor/grok-4-6",
            adapter="cursor",
            adapter_model_name="grok-4.6",
            capability_score=99,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=6.0,
            context_window=500_000,
            billing="plan",
            # Live SDK identity is grok-4.6; the Fast variant is a param at 2x
            # list price, not a separate catalog id.
            payload_defaults={
                "params": [
                    {"id": "effort", "value": "high"},
                    {"id": "fast", "value": "true"},
                ]
            },
            tags=[
                "tools",
                "cursor",
                "xai",
                "frontier",
                "fast",
                "code",
                "reasoning",
                "agentic",
                "workhorse",
                "vision",
                "effort:high",
                "param:fast",
            ],
            notes=(
                "Cursor workhorse for ambitious and agentic work (released "
                "2026-08-12; Cursor catalog id grok-4.6). SpaceXAI Grok 4.6 "
                "via the Cursor SDK, aimed at long-running agents and "
                "visual/interactive work; matches GPT-5.6 Sol on the "
                "Artificial Analysis Intelligence Index at Grok's $2/$6 per "
                "MTok list price (Fast is 2x via param, not a separate id). "
                "Plan-billed here, so $0 marginal. capability_score=99 puts "
                "it on the Sol / Opus 4.8 rung, so balanced routing prefers "
                "it over Sol ($5/$30) on cost for Sol-class work while Grok "
                "4.5 (97) stays the right-sized pick in the mid-90s; Opus 5 / "
                "Fable 5 remain the tip at 100. Default variant is High+Fast "
                "via payload_defaults.params."
            ),
        ),
        ModelSpec(
            id="claude-code/haiku-4-5",
            adapter="claude-code",
            adapter_model_name="claude-haiku-4-5",
            capability_score=55,
            input_per_mtok_usd=1.0,
            output_per_mtok_usd=5.0,
            context_window=200_000,
            tags=["tools", "claude", "cheap", "fast", "vision", "reading", "code"],
            notes=(
                "Cheap/fast tier. Anthropic Haiku 4.5 via the Claude Code "
                "CLI — the Anthropic-side counterpart to Cursor's "
                "composer-2.5, except it bills per token ($1/$5 per MTok) "
                "instead of rolling into a subscription. The router prefers "
                "cursor/composer-2-5 ($0) or openai/gpt-5-4-nano ($0.15/"
                "$0.90) over this entry whenever they exist in the "
                "registry; this entry ensures Claude-Code-only users still "
                "get a cheap-tier routing option instead of falling "
                "through to Opus on trivial tasks."
            ),
        ),
        ModelSpec(
            id="claude-code/opus-4-6",
            adapter="claude-code",
            adapter_model_name="claude-opus-4-6",
            capability_score=88,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=25.0,
            context_window=200_000,
            tags=["tools", "claude", "quality", "vision", "code", "reasoning"],
            notes=(
                "High-quality tier. Anthropic Opus 4.6 via the Claude "
                "Code CLI. Workhorse for implementation, refactoring, "
                "and review when you want Anthropic-grade reasoning "
                "without the frontier price. Pricing reflects the "
                "Anthropic 4.x rate schedule ($5/$25 per MTok), not the "
                "older Opus 4.1 rate ($15/$75) the starter registry "
                "shipped before v0.6.3."
            ),
        ),
        ModelSpec(
            id="claude-code/opus-4-7",
            adapter="claude-code",
            adapter_model_name="claude-opus-4-7",
            capability_score=98,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=25.0,
            context_window=200_000,
            tags=["tools", 
                "claude",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
            ],
            notes=(
                "Previous frontier flagship. Anthropic Opus 4.7 via the "
                "Claude Code CLI. Superseded by claude-code/opus-4-8 (same "
                "price, better benchmarks, 4x larger context) — kept in the "
                "registry so existing routing configs and cost history stay "
                "valid. Pricing reflects the Anthropic 4.x rate schedule "
                "($5/$25 per MTok)."
            ),
        ),
        ModelSpec(
            id="claude-code/opus-4-8",
            adapter="claude-code",
            adapter_model_name="claude-opus-4-8",
            capability_score=99,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=25.0,
            context_window=1_000_000,
            tags=["tools", 
                "claude",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Previous frontier flagship. Anthropic Opus 4.8 via the "
                "Claude Code CLI, released 2026-05-28. Builds on Opus 4.7 with "
                "across-the-board benchmark gains, a 1M-token context window, "
                "and codebase-scale parallel-subagent work — at the SAME $5/$25 "
                "per-MTok price as 4.7. Superseded by claude-code/opus-5 "
                "(capability_score=100, same price, near-Fable intelligence) "
                "for tip-of-stack work; kept so existing routing configs and "
                "cost history stay valid and it remains the best fallback when "
                "Opus 5 / Fable 5 are unavailable on an account. A faster, "
                "pricier 'fast mode' ($10/$50 per MTok) exists for "
                "latency-sensitive work — add it as a separate entry if you "
                "want the router to consider it."
            ),
        ),
        ModelSpec(
            id="cursor/claude-opus-5",
            adapter="cursor",
            adapter_model_name="claude-opus-5",
            capability_score=100,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=25.0,
            context_window=0,
            billing="plan",
            tags=["tools",
                "cursor",
                "frontier",
                "reasoning",
                "code",
                "long-context",
                "vision",
                "detailed-vision",
            ],
            notes=(
                "Previous everyday frontier on Cursor, superseded by "
                "cursor/claude-opus-5-5. Anthropic Claude Opus 5 via the "
                "Cursor SDK (API id claude-opus-5, released 2026-07-24). "
                "Near-Fable 5 intelligence at half Fable's token price "
                "($5/$25 vs $10/$50 per MTok) and the same price as Opus 4.8. "
                "capability_score=100 shares the tip ceiling with Fable; "
                "balanced/cheap routing prefers Opus 5 on cost. New default "
                "for Claude Max; strongest model on Claude Pro. Plan-billed "
                "when your Cursor catalog exposes it."
            ),
        ),
        ModelSpec(
            id="claude-code/opus-5",
            adapter="claude-code",
            adapter_model_name="claude-opus-5",
            capability_score=100,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=25.0,
            context_window=1_000_000,
            billing="unknown",
            tags=["tools",
                "claude",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Previous everyday flagship, superseded by claude-code/opus-5-5. "
                "Anthropic Claude Opus 5 via the "
                "Claude Code CLI (API id claude-opus-5, released 2026-07-24). "
                "Near-Fable 5 on coding/knowledge work at Opus 4.8's $5/$25 "
                "per-MTok price (half of Fable 5). No 30-day data-retention "
                "requirement for general access. capability_score=100 shares "
                "the tip ceiling with Fable; cost-aware policies pick Opus 5 "
                "first. Fast mode (~2.5x speed at 2x price) can be added as a "
                "separate entry. Fallback when unavailable: claude-code/opus-4-8 "
                "or a plan-billed cursor/* alternate."
            ),
        ),
        ModelSpec(
            id="cursor/claude-fable-5",
            adapter="cursor",
            adapter_model_name="claude-fable-5",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=0,
            billing="plan",
            tags=["tools", 
                "cursor",
                "frontier",
                "mythos-class",
                "reasoning",
                "code",
                "long-context",
                "vision",
                "detailed-vision",
            ],
            notes=(
                "Absolute tip on Cursor. Anthropic Claude Fable 5 via the "
                "Cursor SDK (released 2026-06-09). Billed through your Cursor "
                "plan at the most expensive usage tier ($10/$50 nominal). "
                "Shares capability_score=100 with Opus 5; prefer Opus 5 for "
                "everyday tip-of-stack and reserve Fable for the most "
                "ambitious work when your plan exposes claude-fable-5."
            ),
        ),
        ModelSpec(
            id="claude-code/fable-5",
            adapter="claude-code",
            adapter_model_name="claude-fable-5",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=1_000_000,
            billing="unknown",
            tags=["tools", 
                "claude",
                "frontier",
                "mythos-class",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Previous tip flagship, superseded by claude-code/fable-5-1. "
                "Anthropic Claude Fable 5 via the Claude "
                "Code CLI (API id claude-fable-5, released 2026-06-09). "
                "Priced at $10/$50 per MTok — 2x Opus 5 for marginal gains on "
                "the hardest work. Everyday tip-of-stack should prefer "
                "claude-code/opus-5 (near-Fable at half price). Expect "
                "model_unavailable and auto-fallback to claude-code/opus-5 or "
                "claude-code/opus-4-8 (or a plan-billed cursor/* alternate) "
                "when absent."
            ),
        ),
        ModelSpec(
            id="claude-code/haiku-5-5",
            adapter="claude-code",
            adapter_model_name="claude-haiku-5-5",
            capability_score=80,
            input_per_mtok_usd=0.1,
            output_per_mtok_usd=0.5,
            context_window=1_000_000,
            billing="unknown",
            tags=[
                "tools",
                "claude",
                "cheap",
                "fast",
                "vision",
                "reading",
                "code",
                "long-context",
            ],
            notes=(
                "Cheap/fast tier. Anthropic Claude Haiku 5.5 via the Claude Code "
                "CLI (API id claude-haiku-5-5, released 2026-10-07). $0.10/$0.50 "
                "per MTok, a tenth of Haiku 4.5 on input, with a 1M context. "
                "Leading small model on independent indexes, still well below "
                "Sonnet 5.5 on agentic coding."
            ),
        ),
        ModelSpec(
            id="claude-code/sonnet-5-5",
            adapter="claude-code",
            adapter_model_name="claude-sonnet-5-5",
            capability_score=99,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_000_000,
            billing="unknown",
            tags=[
                "tools",
                "claude",
                "balanced",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Balanced frontier tier. Anthropic Claude Sonnet 5.5 via the "
                "Claude Code CLI (API id claude-sonnet-5-5, released 2026-09-28). "
                "Within a few points of Opus 5.5 on most published tests at "
                "$2/$10 per MTok, so cost-aware policies prefer it below the tip."
            ),
        ),
        ModelSpec(
            id="claude-code/opus-5-5",
            adapter="claude-code",
            adapter_model_name="claude-opus-5-5",
            capability_score=100,
            input_per_mtok_usd=4.0,
            output_per_mtok_usd=20.0,
            context_window=1_000_000,
            billing="unknown",
            tags=[
                "tools",
                "claude",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Everyday frontier flagship. Anthropic Claude Opus 5.5 via the "
                "Claude Code CLI (API id claude-opus-5-5). $4/$20 per MTok, below "
                "Opus 5. The default claude-code model and the savings reference."
            ),
        ),
        ModelSpec(
            id="claude-code/fable-5-1",
            adapter="claude-code",
            adapter_model_name="claude-fable-5-1",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=1_000_000,
            billing="unknown",
            tags=[
                "tools",
                "claude",
                "frontier",
                "mythos-class",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Absolute tip flagship. Anthropic Claude Fable 5.1 via the Claude "
                "Code CLI (API id claude-fable-5-1, released 2026-09-01). $10/$50 "
                "per MTok, 2.5x Opus 5.5. Reserve it for the most ambitious work."
            ),
        ),
        ModelSpec(
            id="cursor/claude-haiku-5-5",
            adapter="cursor",
            adapter_model_name="claude-haiku-5-5",
            capability_score=80,
            input_per_mtok_usd=0.1,
            output_per_mtok_usd=0.5,
            context_window=0,
            billing="plan",
            tags=[
                "tools",
                "cursor",
                "cheap",
                "fast",
                "vision",
                "reading",
                "code",
                "long-context",
            ],
            notes=(
                "Cheap/fast tier on Cursor. Anthropic Claude Haiku 5.5 via the "
                "Cursor SDK (live catalog id claude-haiku-5-5). Plan-billed; the "
                "rates are nominal list prices for ranking."
            ),
        ),
        ModelSpec(
            id="cursor/claude-sonnet-5-5",
            adapter="cursor",
            adapter_model_name="claude-sonnet-5-5",
            capability_score=99,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=0,
            billing="plan",
            tags=[
                "tools",
                "cursor",
                "balanced",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Balanced frontier tier on Cursor. Anthropic Claude Sonnet 5.5 via "
                "the Cursor SDK (live catalog id claude-sonnet-5-5). Plan-billed; "
                "the rates are nominal list prices for ranking."
            ),
        ),
        ModelSpec(
            id="cursor/claude-opus-5-5",
            adapter="cursor",
            adapter_model_name="claude-opus-5-5",
            capability_score=100,
            input_per_mtok_usd=4.0,
            output_per_mtok_usd=20.0,
            context_window=0,
            billing="plan",
            tags=[
                "tools",
                "cursor",
                "frontier",
                "reasoning",
                "code",
                "long-context",
                "vision",
                "detailed-vision",
            ],
            notes=(
                "Everyday frontier on Cursor. Anthropic Claude Opus 5.5 via the "
                "Cursor SDK (live catalog id claude-opus-5-5). Plan-billed; the "
                "rates are nominal list prices for ranking. Supersedes "
                "cursor/claude-opus-5."
            ),
        ),
        ModelSpec(
            id="cursor/claude-fable-5-1",
            adapter="cursor",
            adapter_model_name="claude-fable-5-1",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=0,
            billing="plan",
            tags=[
                "tools",
                "cursor",
                "frontier",
                "mythos-class",
                "reasoning",
                "code",
                "long-context",
                "vision",
                "detailed-vision",
            ],
            notes=(
                "Absolute tip on Cursor. Anthropic Claude Fable 5.1 via the Cursor "
                "SDK (live catalog id claude-fable-5-1). Plan-billed; the rates are "
                "nominal list prices for ranking. Supersedes cursor/claude-fable-5."
            ),
        ),
        # OpenAI tier — uses the openai adapter directly with OPENAI_API_KEY,
        # bypassing Cursor's SDK entirely. Pricing and model IDs are
        # the publicly-listed GPT-5.4 / GPT-5.5 / GPT-5.6 catalog.
        ModelSpec(
            id="openai/gpt-6-luna",
            adapter="openai",
            adapter_model_name="gpt-6-luna",
            capability_score=88,
            input_per_mtok_usd=0.1,
            output_per_mtok_usd=0.5,
            context_window=1_050_000,
            billing="api",
            tags=[
                "tools",
                "openai",
                "balanced",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-6 Luna (released 2026-09-22). Cheap tier at $0.10/$0.50 "
                "per MTok, about GPT-5.6 Terra level on independent indexes."
            ),
        ),
        ModelSpec(
            id="openai/gpt-6-sol",
            adapter="openai",
            adapter_model_name="gpt-6-sol",
            capability_score=97,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            billing="api",
            tags=[
                "tools",
                "openai",
                "quality",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-6 Sol (released 2026-09-22). $2/$10 per MTok. "
                "Superseded by gpt-6.1-sol at the same price."
            ),
        ),
        ModelSpec(
            id="openai/gpt-6-1-sol",
            adapter="openai",
            adapter_model_name="gpt-6.1-sol",
            capability_score=99,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            billing="api",
            tags=[
                "tools",
                "openai",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-6.1 Sol (released 2026-09-29). One index point below "
                "GPT-6 Astra at a fifth of its price ($2/$10 per MTok)."
            ),
        ),
        ModelSpec(
            id="openai/gpt-6-astra",
            adapter="openai",
            adapter_model_name="gpt-6-astra",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=1_050_000,
            billing="api",
            tags=[
                "tools",
                "openai",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-6 Astra (released 2026-09-03), the OpenAI flagship. "
                "$10/$50 per MTok. Prefer gpt-6.1-sol unless the work needs Astra."
            ),
        ),
        ModelSpec(
            id="codex/gpt-6-luna",
            adapter="codex",
            adapter_model_name="gpt-6-luna",
            capability_score=89,
            input_per_mtok_usd=0.1,
            output_per_mtok_usd=0.5,
            context_window=1_050_000,
            tags=[
                "tools",
                "codex",
                "balanced",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI driving gpt-6-luna. One step above openai/gpt-6-luna "
                "for the in-CLI agent loop."
            ),
        ),
        ModelSpec(
            id="codex/gpt-6-sol",
            adapter="codex",
            adapter_model_name="gpt-6-sol",
            capability_score=98,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            tags=[
                "tools",
                "codex",
                "quality",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI driving gpt-6-sol. One step above openai/gpt-6-sol "
                "for the in-CLI agent loop."
            ),
        ),
        ModelSpec(
            id="codex/gpt-6-1-sol",
            adapter="codex",
            adapter_model_name="gpt-6.1-sol",
            capability_score=99,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            tags=[
                "tools",
                "codex",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI driving gpt-6.1-sol. One step above openai/gpt-6-1-sol "
                "for the in-CLI agent loop."
            ),
        ),
        ModelSpec(
            id="codex/gpt-6-astra",
            adapter="codex",
            adapter_model_name="gpt-6-astra",
            capability_score=100,
            input_per_mtok_usd=10.0,
            output_per_mtok_usd=50.0,
            context_window=1_050_000,
            tags=[
                "tools",
                "codex",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI driving gpt-6-astra. One step above openai/gpt-6-astra "
                "for the in-CLI agent loop."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-6-sol",
            adapter="openai",
            adapter_model_name="gpt-5.6-sol",
            capability_score=96,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            billing="api",
            tags=["tools", 
                "openai",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-5.6 Sol — frontier coding/reasoning flagship "
                "(API id gpt-5.6-sol, alias gpt-5.6). 1.05M context, 128K "
                "max output. Some accounts still return limited-preview 404 "
                "until rollout completes; the entry lights up when access "
                "lands. Routes through the openai adapter (OPENAI_API_KEY)."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-6",
            adapter="openai",
            adapter_model_name="gpt-5.6",
            capability_score=96,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            billing="api",
            tags=["tools", 
                "openai",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "Alias for GPT-5.6 Sol (adapter_model_name gpt-5.6 routes to "
                "the same flagship as openai/gpt-5-6-sol). Same pricing and "
                "capability; use when your client or docs reference gpt-5.6."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-6-terra",
            adapter="openai",
            adapter_model_name="gpt-5.6-terra",
            capability_score=95,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=12.0,
            context_window=1_050_000,
            billing="api",
            tags=["tools", 
                "openai",
                "quality",
                "vision",
                "code",
                "reasoning",
                "long-context",
            ],
            notes=(
                "OpenAI GPT-5.6 Terra — balanced tier. 1.05M context. "
                "Competitive with GPT-5.5 at half the output cost. Some "
                "accounts still return limited-preview 404 until rollout "
                "completes."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-6-luna",
            adapter="openai",
            adapter_model_name="gpt-5.6-luna",
            capability_score=90,
            input_per_mtok_usd=0.2,
            output_per_mtok_usd=1.2,
            context_window=1_050_000,
            billing="api",
            tags=["tools", "openai", "balanced", "fast", "vision", "code", "long-context"],
            notes=(
                "OpenAI GPT-5.6 Luna — cheap/fast tier. 1.05M context. "
                "Strong value for implementation and subagent work. Some "
                "accounts still return limited-preview 404 until rollout "
                "completes."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-5",
            adapter="openai",
            adapter_model_name="gpt-5.5",
            capability_score=95,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=30.0,
            context_window=1_000_000,
            billing="api",
            tags=["tools", 
                "openai",
                "frontier",
                "vision",
                "detailed-vision",
                "reasoning",
                "code",
                "long-context",
            ],
            notes=(
                "OpenAI frontier coding/reasoning model. 1M context, 128K "
                "max output. Comparable capability to Opus 4.7 but cheaper. "
                "Routes through the openai adapter (needs OPENAI_API_KEY)."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-4",
            adapter="openai",
            adapter_model_name="gpt-5.4",
            capability_score=86,
            input_per_mtok_usd=2.5,
            output_per_mtok_usd=15.0,
            context_window=1_000_000,
            billing="api",
            tags=["tools", 
                "openai",
                "quality",
                "fast",
                "vision",
                "code",
                "reasoning",
                "long-context",
            ],
            notes=(
                "OpenAI workhorse model. Same 1M context as GPT-5.5 at half "
                "the price. Good default for implementation tasks where you "
                "don't need frontier reasoning."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-4-mini",
            adapter="openai",
            adapter_model_name="gpt-5.4-mini",
            capability_score=70,
            input_per_mtok_usd=0.75,
            output_per_mtok_usd=4.5,
            context_window=400_000,
            billing="api",
            tags=["tools", "openai", "balanced", "fast", "vision", "code"],
            notes=(
                "OpenAI mini for coding, computer use, and subagents. 400K "
                "context. Cheap enough to run as a default for exploration "
                "and verification while staying capable."
            ),
        ),
        ModelSpec(
            id="openai/gpt-5-4-nano",
            adapter="openai",
            adapter_model_name="gpt-5.4-nano",
            capability_score=52,
            input_per_mtok_usd=0.2,
            output_per_mtok_usd=1.25,
            context_window=400_000,
            billing="api",
            tags=["tools", "openai", "cheap", "fast", "reading"],
            notes=(
                "OpenAI nano tier. Cheapest member of the GPT-5 family for "
                "high-throughput reading, classification, and trivial edits. "
                "Pricing is an estimate; update once nano pricing is public."
            ),
        ),
        ModelSpec(
            id="codex/gpt-5-6-sol",
            adapter="codex",
            adapter_model_name="gpt-5.6-sol",
            capability_score=97,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=10.0,
            context_window=1_050_000,
            tags=["tools", 
                "codex",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI driving gpt-5.6-sol. Same underlying model "
                "and billing as openai/gpt-5-6-sol, but ships an in-CLI agent "
                "loop. Capability_score is 1 higher than openai/gpt-5-6-sol to "
                "reflect the agent-loop advantage on multi-file refactors."
            ),
        ),
        ModelSpec(
            id="codex/gpt-5-6-terra",
            adapter="codex",
            adapter_model_name="gpt-5.6-terra",
            capability_score=96,
            input_per_mtok_usd=2.0,
            output_per_mtok_usd=12.0,
            context_window=1_050_000,
            tags=["tools", 
                "codex",
                "quality",
                "vision",
                "code",
                "reasoning",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "Codex CLI driving gpt-5.6-terra. Balanced tier with the Codex "
                "agent loop enabled. Capability_score is 1 higher than "
                "openai/gpt-5-6-terra for the same agent-loop reason as "
                "codex/gpt-5-6-sol."
            ),
        ),
        ModelSpec(
            id="codex/gpt-5-6-luna",
            adapter="codex",
            adapter_model_name="gpt-5.6-luna",
            capability_score=91,
            input_per_mtok_usd=0.2,
            output_per_mtok_usd=1.2,
            context_window=1_050_000,
            tags=["tools", "codex", "balanced", "vision", "code", "agent-loop", "long-context"],
            notes=(
                "Codex CLI driving gpt-5.6-luna. Cheap/fast tier with the "
                "Codex agent loop. Capability_score is 1 higher than "
                "openai/gpt-5-6-luna."
            ),
        ),
        ModelSpec(
            id="codex/gpt-5-5",
            adapter="codex",
            adapter_model_name="gpt-5.5",
            capability_score=96,
            input_per_mtok_usd=5.0,
            output_per_mtok_usd=30.0,
            context_window=1_000_000,
            tags=["tools", 
                "codex",
                "frontier",
                "vision",
                "reasoning",
                "code",
                "agent-loop",
                "long-context",
            ],
            notes=(
                "OpenAI Codex CLI (`codex exec --json`) driving gpt-5.5. "
                "Same underlying model and billing as openai/gpt-5-5, but "
                "ships an in-CLI agent loop (file edits, shell, search) so "
                "the model can act, not just answer. Capability_score is "
                "set 1 higher than openai/gpt-5-5 to reflect the agent-loop "
                "advantage on multi-file refactors and codebase audits; for "
                "pure one-shot reasoning, prefer openai/gpt-5-5 (cheaper "
                "per-task because no tool-use round-trips)."
            ),
        ),
        ModelSpec(
            id="codex/gpt-5-4-mini",
            adapter="codex",
            adapter_model_name="gpt-5.4-mini",
            capability_score=72,
            input_per_mtok_usd=0.75,
            output_per_mtok_usd=4.5,
            context_window=400_000,
            tags=["tools", "codex", "balanced", "vision", "code", "agent-loop"],
            notes=(
                "Codex CLI driving gpt-5.4-mini. Mini-tier coding agent "
                "with the same per-token cost as openai/gpt-5-4-mini, but "
                "with the Codex agent loop enabled (file edits, shell, "
                "search). Slightly higher capability_score than its "
                "openai/* counterpart for the same reason as codex/gpt-5-5."
            ),
        ),
    ]


def discovery_meta_path(registry_path: Optional[Path] = None) -> Path:
    """Sidecar file that records when each catalog source was last discovered.

    Kept separate from ``models.json`` so discovery bookkeeping never perturbs
    the hand-editable registry (or its round-trip tests)."""
    resolved = registry_path or default_registry_path()
    return resolved.with_name(resolved.stem + ".discovery.json")


DISCOVERY_ORIGIN_LIVE = "live"
DISCOVERY_ORIGIN_CURATED = "curated"
DISCOVERY_ORIGINS = frozenset({DISCOVERY_ORIGIN_LIVE, DISCOVERY_ORIGIN_CURATED})

# Sources whose "discovery" re-applies CURATED_CATALOGS. A pre-field sidecar
# for these was never a live fetch; cursor/openai/anthropic stay live.
_CURATED_DISCOVERY_SOURCES = frozenset(
    {"claude", "codex", "hermes", "agentic", "antigravity"}
)


def discovery_origin(meta: dict[str, Any], source: str) -> str:
    """How ``source``'s recorded snapshot was obtained.

    Explicit garbage (an unrecognized ``origin`` value) defaults to ``"live"``
    so a typo cannot silently flip a live fetch into curated treatment.

    When the entry exists and ``origin`` is missing or empty — not garbage —
    claude/codex/hermes/agentic read as ``"curated"``: those platforms have
    never had a queryable catalog. cursor/openai/anthropic missing origin
    stay ``"live"``.
    """
    entry = meta.get(source)
    if not isinstance(entry, dict):
        return DISCOVERY_ORIGIN_LIVE
    if "origin" not in entry or entry.get("origin") in (None, ""):
        if source in _CURATED_DISCOVERY_SOURCES:
            return DISCOVERY_ORIGIN_CURATED
        return DISCOVERY_ORIGIN_LIVE
    value = str(entry.get("origin"))
    return value if value in DISCOVERY_ORIGINS else DISCOVERY_ORIGIN_LIVE


def read_discovery_meta(registry_path: Optional[Path] = None) -> dict[str, Any]:
    """Return ``{source: {refreshed_at, count}}`` recorded by ``models discover``."""
    path = discovery_meta_path(registry_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def write_discovery_meta(
    source: str,
    count: int,
    registry_path: Optional[Path] = None,
    *,
    now_iso: Optional[str] = None,
    model_ids: Optional[Iterable[str]] = None,
    catalog_hash: Optional[str] = None,
    mode: str = "apply",
    pending_diff: Optional[dict[str, Any]] = None,
    origin: str = DISCOVERY_ORIGIN_LIVE,
) -> Path:
    """Record that ``source`` (e.g. ``cursor``/``openai``/``anthropic``) was
    just discovered, with how many models it returned and when.

    ``model_ids`` is an optional membership snapshot. Keeping it beside the
    timestamp lets diagnostics distinguish an old catalog from a registry
    whose entries have drifted away from the last known live catalog.

    ``origin`` records *how* the snapshot was obtained. ``"live"`` means the
    platform was actually queried (Cursor's plan endpoint, ``/v1/models``).
    ``"curated"`` means it came from :data:`puppetmaster.static_catalog.
    CURATED_CATALOGS` -- a hand-maintained list compiled into the package,
    because that platform has no queryable model API. Without this the two are
    indistinguishable in the sidecar: a curated apply writes a fresh
    ``refreshed_at`` that reads as a successful live refresh, so `doctor`
    reports the catalog "fresh" and re-running ``models discover`` looks like
    it should surface new models when it can only ever re-apply the same
    compiled-in list. Legacy entries written before this field are read by
    :func:`discovery_origin`.
    """
    from datetime import datetime, timezone

    if mode not in {"apply", "probe"}:
        raise ValueError("discovery metadata mode must be 'apply' or 'probe'")
    if origin not in DISCOVERY_ORIGINS:
        raise ValueError(
            "discovery metadata origin must be one of "
            f"{sorted(DISCOVERY_ORIGINS)}"
        )
    path = discovery_meta_path(registry_path)
    meta = read_discovery_meta(registry_path)
    stamp = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    entry: dict[str, Any] = {
        "refreshed_at": stamp,
        "count": count,
        "origin": origin,
    }
    if model_ids is not None:
        normalized_ids = sorted(
            {str(model_id) for model_id in model_ids if str(model_id)}
        )
        entry["model_ids"] = normalized_ids
        entry["catalog_hash"] = catalog_hash or catalog_membership_hash(normalized_ids)
        previous = meta.get(source)
        previous_applied = (
            previous.get("last_applied_hash")
            if isinstance(previous, dict)
            else None
        )
        if mode == "apply":
            entry["last_applied_hash"] = entry["catalog_hash"]
            entry["pending_diff"] = {}
        else:
            entry["last_applied_hash"] = (
                previous_applied
                or (previous.get("catalog_hash") if isinstance(previous, dict) else None)
            )
            entry["pending_diff"] = pending_diff or {}
    if mode == "probe":
        entry["probe_status"] = "ok"
        entry["mode"] = "probe"
    else:
        entry["mode"] = "apply"
    meta[source] = entry
    write_private_text(path, json.dumps(meta, indent=2) + "\n")
    return path


def catalog_membership_hash(model_ids: Iterable[str]) -> str:
    """Return a stable hash for a source's normalized model membership."""
    normalized = sorted({str(model_id) for model_id in model_ids if str(model_id)})
    return "sha256:" + hashlib.sha256(
        "\n".join(normalized).encode("utf-8")
    ).hexdigest()


def catalog_content_hash(catalog: Iterable[object]) -> str:
    """Return a stable hash for full catalog records, including pricing metadata."""
    normalized = json.dumps(
        list(catalog),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def discovery_registry_diff(
    specs: Iterable[ModelSpec],
    source: str,
    model_ids: Iterable[str],
) -> dict[str, Any]:
    """Describe catalog membership not represented by enabled registry entries."""
    adapter = DISCOVERY_SOURCE_TO_ADAPTER.get(source, source)
    registered = {
        spec.adapter_model_name
        for spec in specs
        if spec.adapter == adapter and spec.enabled
    }
    discovered = {str(model_id) for model_id in model_ids if str(model_id)}
    added = sorted(discovered - registered)
    removed = sorted(registered - discovered)
    return {
        "source": source,
        "adapter": adapter,
        "status": "drift" if added or removed else "match",
        "added": added,
        "removed": removed,
    }


def discovery_catalog_changed(
    meta: dict[str, Any], source: str
) -> bool:
    """Whether a probe observed a catalog different from the last apply."""
    entry = meta.get(source)
    if not isinstance(entry, dict):
        return False
    current = entry.get("catalog_hash")
    applied = entry.get("last_applied_hash")
    if current and applied:
        return current != applied
    return bool(entry.get("pending_diff"))


def discovery_registry_drift(
    registry_path: Optional[Path] = None,
    *,
    source: str = "cursor",
) -> dict[str, Any]:
    """Compare enabled registry entries with the last discovered catalog.

    Returns ``status='unknown'`` when the discovery sidecar predates
    membership snapshots, ``status='match'`` when the two sets agree, or
    ``status='drift'`` with stale/new model names when they do not.
    """
    meta = read_discovery_meta(registry_path)
    entry = meta.get(source)
    if not isinstance(entry, dict) or not isinstance(entry.get("model_ids"), list):
        return {"status": "unknown", "source": source}

    adapter = DISCOVERY_SOURCE_TO_ADAPTER.get(source, source)
    try:
        registered = {
            spec.adapter_model_name
            for spec in load_registry(registry_path)
            if spec.adapter == adapter and spec.enabled
        }
    except (RuntimeError, OSError):
        return {"status": "unknown", "source": source}
    discovered = {str(model_id) for model_id in entry["model_ids"]}
    stale = sorted(registered - discovered)
    unregistered = sorted(discovered - registered)
    return {
        "status": "drift" if stale or unregistered else "match",
        "source": source,
        "stale_registry_models": stale,
        "unregistered_catalog_models": unregistered,
    }


def catalog_staleness_days(
    meta: dict[str, Any], source: str, *, now: Optional["object"] = None
) -> Optional[float]:
    """Age in days since ``source`` was last discovered, or None if never."""
    from datetime import datetime, timezone

    entry = meta.get(source) or {}
    refreshed = entry.get("refreshed_at")
    if not refreshed:
        return None
    try:
        when = datetime.strptime(refreshed, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=timezone.utc
        )
    except (ValueError, TypeError):
        return None
    current = now or datetime.now(timezone.utc)
    return max(0.0, (current - when).total_seconds() / 86400.0)


def enabled_specs(specs: Iterable[ModelSpec]) -> list[ModelSpec]:
    return [s for s in specs if s.is_routable]


def _normalize_model_token(value: str) -> str:
    import re

    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def normalize_model_token(value: str) -> str:
    """Public slug form of a model id / adapter name (``grok-4.5`` → ``grok-4-5``)."""
    return _normalize_model_token(value)


def model_identity_tokens(value: str) -> set[str]:
    """Expand a model pin into comparable identity tokens.

    Accepts registry ids (``cursor/grok-4-5``), adapter names (``grok-4.5``),
    and slug-equivalent forms (``grok-4-5``).
    """
    text = (value or "").strip()
    if not text:
        return set()
    tokens = {text, _normalize_model_token(text)}
    if "/" in text:
        tail = text.rsplit("/", 1)[-1]
        tokens.add(tail)
        tokens.add(_normalize_model_token(tail))
    return {token for token in tokens if token}


def model_id_allowed(spec: ModelSpec, allowed: Optional[Iterable[str]]) -> bool:
    """Match qualified identities exactly; retain bare SDK slug aliases.

    Empty/None means unrestricted here; routing admission rejects an explicit
    empty allowlist before calling this helper.
    """
    if allowed is None:
        return True
    allowed_list = [str(item).strip() for item in allowed if str(item).strip()]
    if not allowed_list:
        return True
    provider = str((spec.payload_defaults or {}).get("provider") or "").strip()
    spec_id = tuple(_normalize_model_token(part) for part in spec.id.split("/"))
    model_id = tuple(_normalize_model_token(part) for part in spec.adapter_model_name.split("/"))
    for raw in allowed_list:
        if ":" in raw or "/" in raw:
            # Preserve namespace boundaries while allowing punctuation aliases
            # within each component (gpt-5.6-luna and gpt-5-6-luna).
            if ":" not in raw and tuple(_normalize_model_token(part) for part in raw.split("/")) == spec_id:
                return True
            raw_provider, _, raw_model = raw.partition(":" if ":" in raw else "/")
            if (
                provider
                and _normalize_model_token(raw_provider) == _normalize_model_token(provider)
                and tuple(_normalize_model_token(part) for part in raw_model.split("/")) == model_id
            ):
                return True
            continue
        if model_identity_tokens(raw) & model_identity_tokens(spec.adapter_model_name):
            return True
    return False


@dataclass(frozen=True)
class ResolvedModelPin:
    """A user model pin resolved to one enabled registry entry."""

    registry_id: str
    adapter_model_name: str
    adapter: str
    spec: ModelSpec


class AmbiguousModelPinError(ValueError):
    """Raised when a model pin matches more than one enabled registry entry."""


def resolve_model_pin(
    model: str,
    registry: Iterable[ModelSpec],
    *,
    adapter: Optional[str] = None,
) -> Optional[ResolvedModelPin]:
    """Resolve a durable registry id or adapter model name to one registry entry.

    Accepts both ``cursor/grok-4-5`` and ``grok-4.5`` (and slug-equivalent
    forms such as ``grok-4-5``) and returns the canonical registry id plus the
    adapter/provider model name to pass through to the underlying SDK/CLI.
    """
    needle = (model or "").strip()
    if not needle:
        return None

    eligible = [
        spec
        for spec in enabled_specs(registry)
        if adapter is None or spec.adapter == adapter
    ]
    exact_ids = [spec for spec in eligible if spec.id == needle]

    token = _normalize_model_token(needle.split("/")[-1])
    candidates: list[ModelSpec] = list(exact_ids)
    if not candidates:
        for spec in eligible:
            if spec.adapter_model_name == needle:
                candidates.append(spec)
                continue
            if token and (
                _normalize_model_token(spec.adapter_model_name) == token
                or _normalize_model_token(spec.id.split("/")[-1]) == token
            ):
                candidates.append(spec)

    if not candidates:
        return None
    if len(candidates) > 1:
        ids = ", ".join(sorted(spec.id for spec in candidates))
        raise AmbiguousModelPinError(
            f"model pin {model!r} is ambiguous across enabled registry entries: {ids}"
        )
    spec = candidates[0]
    return ResolvedModelPin(
        registry_id=spec.id,
        adapter_model_name=spec.adapter_model_name,
        adapter=spec.adapter,
        spec=spec,
    )


def stamp_model_billing(
    payload: dict,
    spec: Optional[ModelSpec] = None,
    *,
    registry: Optional[Iterable[ModelSpec]] = None,
    previous_adapter: Optional[str] = None,
) -> dict:
    """Carry explicit billing only across the same resolved model identity."""
    merged = dict(payload or {})
    if spec is None:
        merged["billing"] = merged.get("billing") if merged.get("billing") in ("plan", "api") else "unknown"
        return merged
    adapter = DISCOVERY_SOURCE_TO_ADAPTER.get(previous_adapter, previous_adapter)
    authority = list(registry) if registry is not None else [spec]
    original = next((entry for entry in authority if entry.id == spec.id), spec)
    needle = str(merged.get("router_model_id") or merged.get("model") or "").strip()
    eligible = [entry for entry in enabled_specs(authority)
                if adapter is None or entry.adapter == adapter]
    matches = [entry for entry in eligible if entry.id == needle]
    if not matches:
        matches = [entry for entry in eligible if entry.adapter_model_name == needle]
    same = len(matches) == 1 and matches[0].id == spec.id
    source = merged.get("billing_source")
    explicit = same and merged.get("billing") in ("plan", "api") and source in (None, "explicit")
    # Resolve override authority from the caller, then probe the launch payload.
    caller = merged
    merged = {**(spec.payload_defaults or {}), **merged}
    if spec.payload_defaults:
        # Catalog effort defaults are not caller pins: stamp provenance from
        # the caller payload before the merge hides which keys were whose.
        from puppetmaster.swarm_reasoning import apply_swarm_reasoning

        apply_swarm_reasoning(merged, caller, adapter=spec.adapter)
    billing = merged["billing"] if explicit else original.billing
    source = "explicit" if explicit else "registry"
    if billing not in ("plan", "api"):
        from puppetmaster.platform_billing import detect_adapter_billing
        try:
            env = dict(os.environ)
            if spec.adapter == "openai" and merged.get("openai_api_key"):
                env["OPENAI_API_KEY"] = str(merged["openai_api_key"])
            command_context = {}
            if spec.adapter == "codex" and merged.get("executable"):
                command_context["codex_command"] = merged["executable"]
            status = detect_adapter_billing(spec.adapter, env=env, **command_context)
            billing = status.billing if status.healthy else "unknown"
            # API transports cannot consume a CLI subscription credential.
            if spec.adapter in ("openai", "agentic") and billing == "plan":
                billing = "unknown"
            source = "launch_auth" if billing in ("plan", "api") else "inconclusive"
        except Exception:
            billing, source = "unknown", "inconclusive"
    merged.update(billing=billing if billing in ("plan", "api") else "unknown",
                  registry_billing=original.billing, billing_source=source)
    # Persist only closed-vocabulary evidence, never detector text, paths or credentials.
    merged["billing_evidence"] = [source + ":" + merged["billing"]]
    return merged


def stamp_resolved_model_pin(
    payload: dict, pin: ResolvedModelPin,
    *, registry: Optional[Iterable[ModelSpec]] = None,
) -> dict:
    """Persist both the canonical registry id and adapter model name.

    Registry ``payload_defaults`` (e.g. agentic ``provider=openrouter``) merge
    under the caller's explicit payload keys — same precedence as
    :func:`puppetmaster.orchestrator.merge_routing_payload` — so a bare
    ``--model`` pin still gets catalog wire defaults without clobbering
    caller overrides such as an explicit ``--provider``.
    """
    return {
        **stamp_model_billing(payload, pin.spec, registry=registry,
                              previous_adapter=pin.adapter),
        "model": pin.adapter_model_name,
        "router_model_id": pin.registry_id,
        "pinned_model": pin.registry_id,
        "pinned_adapter_model_name": pin.adapter_model_name,
    }


def apply_model_pin(
    payload: dict,
    model: str,
    *,
    adapter: str,
    registry: Optional[Iterable[ModelSpec]] = None,
) -> dict:
    """Stamp an explicit pin for ``adapter`` into a durable task payload.

    Adapter dispatch receives the provider/SDK model name while
    ``pinned_model`` / ``router_model_id`` keep the canonical registry id for
    cost and audit. Ambiguous pins raise :class:`AmbiguousModelPinError`
    (fail closed) rather than being forwarded as a raw model string.
    """
    registry = list(registry if registry is not None else load_registry())
    pin = resolve_model_pin(
        model,
        registry,
        adapter=adapter,
    )
    if pin is None:
        return {**(payload or {}), "model": model}
    return stamp_resolved_model_pin(payload, pin, registry=registry)


def apply_cursor_model_pin(
    payload: dict,
    model: str,
    *,
    registry: Optional[Iterable[ModelSpec]] = None,
) -> dict:
    """Stamp an explicit Cursor pin into a durable task payload.

    Adapter dispatch receives ``grok-4.5`` while ``pinned_model`` /
    ``router_model_id`` keep the canonical registry id for cost and audit.
    Ambiguous pins raise :class:`AmbiguousModelPinError` (fail closed) rather
    than being forwarded as a raw model string.
    """
    return apply_model_pin(
        payload, model, adapter="cursor", registry=registry
    )


def apply_agentic_model_pin(
    payload: dict,
    model: str,
    *,
    registry: Optional[Iterable[ModelSpec]] = None,
) -> dict:
    """Stamp an explicit agentic pin (merges registry ``payload_defaults``).

    Bare ``--model meta/muse-spark-1.1`` must carry ``provider=openrouter``
    from the catalog when present; without that, ``AgenticAdapter`` falls
    back to ``openai`` and OpenRouter-only models 400.

    Generic GPT-5* pins harden to ``provider=openai-codex`` (never
    ``openai-api``) and ``gpt-5.6-*-pro`` remaps to the base wire id while
    preserving ``reasoning_effort``. Provider-qualified exact identities
    (``agentic/openai/...``, ``agentic/openai-api/...``) remain authoritative.
    """
    stamped = apply_model_pin(
        payload, model, adapter="agentic", registry=registry
    )
    from puppetmaster.openai_codex import harden_agentic_openai_payload

    return harden_agentic_openai_payload(stamped)


# Role-scorecard helpers live in :mod:`puppetmaster.scorecards` so this module
# stays the registry type/IO surface. Re-exported for callers that already
# import from here.
from puppetmaster.scorecards import (  # noqa: E402
    default_community_baseline_path,
    effective_capability_score,
    import_community_baseline,
    load_community_baseline,
)
