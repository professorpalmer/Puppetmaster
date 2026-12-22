"""Live model discovery: new models join the registry with no hand edit.

Sources:

* models.dev (``https://models.dev/api.json``): the model names, prices,
  context sizes and release dates of Anthropic, OpenAI and Google.
* ``codex debug models``: the models that the signed-in Codex account lists.

Each source is read at most once each :data:`REFRESH_SECONDS` and kept in a
small cache under the app state root. A failed read keeps the last good copy
and is not tried again for :data:`RETRY_SECONDS`.

A lane is one adapter, or one adapter plus provider for ``agentic`` and
``hermes`` (see :func:`puppetmaster.pareto_recommend.spec_lane`). The vendor
of a lane gives its candidate names. Two rules add a row:

* **Successor.** A newer version of a family that the lane already has, for
  example ``claude-opus-5-6`` after ``claude-opus-5-5``. The new row is a copy
  of the newest row of that family (capability, tags, billing, payload
  defaults, enabled state, role cards) with the new name, price and context.
  The router then skips the older version on that lane.
* **New family.** A family that the lane does not have yet, for example
  ``gemini-4-neon``, released in the last :data:`NEW_FAMILY_MAX_AGE_DAYS`
  days, with a one-word tier and a known price. Its template is the strongest
  row of the lane that does not cost more. The new row gets one capability
  point below its template, so a proven model wins a tie until there is
  evidence. Raise it with ``puppetmaster models set``.

Discovery never changes or removes a row that is already in the registry.
Turn it off with ``PUPPETMASTER_MODEL_DISCOVERY=0`` (or the older
``PUPPETMASTER_AUTODISCOVER=0``).
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import date
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional

from puppetmaster.model_family import ModelFamily, parse_family
from puppetmaster.model_registry import ModelSpec, normalize_model_token

DISCOVERY_ENV = "PUPPETMASTER_MODEL_DISCOVERY"
AUTODISCOVER_ENV = "PUPPETMASTER_AUTODISCOVER"
MODELS_DEV_URL = "https://models.dev/api.json"
REFRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 3600
NEW_FAMILY_MAX_AGE_DAYS = 365
DISCOVERED_TAG = "discovered"
_MAX_BODY_BYTES = 64 * 1024 * 1024
_CACHE_VERSION = 1
_VENDORS = ("anthropic", "openai", "google")
_RELEASE_DATE = re.compile(r"^\d{4}-\d{2}(?:-\d{2})?$")
_OFF = ("0", "false", "no", "off")

# Single-provider adapters and the vendor whose names they run.
_ADAPTER_VENDOR = {
    "claude-code": "anthropic",
    "codex": "openai",
    "antigravity": "google",
}
# Provider of an ``agentic`` or ``hermes`` row and the vendor of its names.
_PROVIDER_VENDOR = {
    "anthropic": "anthropic",
    "openai": "openai",
    "openai-api": "openai",
    "gemini": "google",
    "google": "google",
    # Codex sign-in: the models of the Codex list.
    "openai-codex": "openai",
}
_CODEX_LIST_PROVIDERS = frozenset({"openai-codex"})
_MULTI_PROVIDER_ADAPTERS = frozenset({"agentic", "hermes"})


def discovery_enabled(env: Optional[Mapping[str, str]] = None) -> bool:
    source = os.environ if env is None else env
    for key in (DISCOVERY_ENV, AUTODISCOVER_ENV):
        if str(source.get(key, "1")).strip().lower() in _OFF:
            return False
    return True


def cache_path() -> Path:
    from puppetmaster.state import app_state_root

    return app_state_root() / "model-discovery" / "live_catalog.json"


@dataclass(frozen=True)
class LiveModel:
    name: str
    input_per_mtok_usd: Optional[float] = None
    output_per_mtok_usd: Optional[float] = None
    context_window: int = 0
    release_date: str = ""


@dataclass
class LiveCatalog:
    """What the live sources said, from the cache or a fresh read."""

    vendors: dict[str, dict[str, LiveModel]] = field(default_factory=dict)
    # None: the Codex list was never read (no CLI, or each read failed).
    codex: Optional[list[str]] = None
    errors: dict[str, str] = field(default_factory=dict)
    fetched: bool = False


# ---------------------------------------------------------------- sources


def _number(value: object) -> Optional[float]:
    """A finite number that is not negative, else None. JSON booleans are not numbers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def _price(value: object) -> Optional[float]:
    return _number(value)


def _release(value: object) -> str:
    """A release date as YYYY-MM-DD, so dates compare as text. A month only is day 1."""
    text = str(value or "").strip()
    if not _RELEASE_DATE.match(text):
        return ""
    if len(text) == 7:
        text += "-01"
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return ""


def _context(value: object) -> int:
    number = _number(value)
    return int(number) if number is not None and number >= 1 else 0


def reduce_models_dev(raw: object) -> dict[str, dict[str, dict]]:
    """Keep the tool-calling models of each vendor that have a known family."""
    out: dict[str, dict[str, dict]] = {}
    if not isinstance(raw, dict):
        return out
    for vendor in _VENDORS:
        block = raw.get(vendor)
        models = block.get("models") if isinstance(block, dict) else None
        if not isinstance(models, dict):
            continue
        kept: dict[str, dict] = {}
        for name, entry in models.items():
            if not isinstance(entry, dict) or entry.get("tool_call") is not True:
                continue
            family = parse_family(str(name))
            if family is None or family.vendor != vendor:
                continue
            cost = entry.get("cost") if isinstance(entry.get("cost"), dict) else {}
            limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
            kept[str(name)] = {
                "input": _price(cost.get("input")),
                "output": _price(cost.get("output")),
                "context": _context(limit.get("context")),
                "release": _release(entry.get("release_date")),
            }
        out[vendor] = kept
    return out


def fetch_models_dev(timeout: float = 10.0) -> dict[str, dict[str, dict]]:
    request = urllib.request.Request(
        MODELS_DEV_URL, headers={"User-Agent": "puppetmaster-model-discovery"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        body = response.read(_MAX_BODY_BYTES + 1)
    if len(body) > _MAX_BODY_BYTES:
        raise RuntimeError("models.dev reply is larger than the size limit")
    return reduce_models_dev(json.loads(body.decode("utf-8")))


def parse_codex_models(text: str) -> list[str]:
    """The names that ``codex debug models`` shows in the model picker."""
    data = json.loads(text)
    models = data.get("models") if isinstance(data, dict) else data
    if not isinstance(models, list):
        raise ValueError("codex debug models gave no model list")
    names: list[str] = []
    for item in models:
        if not isinstance(item, dict) or item.get("visibility") != "list":
            continue
        slug = item.get("slug")
        if isinstance(slug, str) and slug.strip():
            names.append(slug.strip())
    return names


def fetch_codex_models(timeout: float = 15.0) -> Optional[list[str]]:
    """None when there is no Codex CLI on PATH."""
    executable = shutil.which("codex")
    if not executable:
        return None
    completed = subprocess.run(
        [executable, "debug", "models"],
        capture_output=True,
        text=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            f"codex debug models exited {completed.returncode}: "
            f"{(completed.stderr or '').strip()[:200]}"
        )
    return parse_codex_models(completed.stdout)


Fetchers = Mapping[str, Callable[[], object]]


def _default_fetchers() -> dict[str, Callable[[], object]]:
    return {"models.dev": fetch_models_dev, "codex": fetch_codex_models}


# ---------------------------------------------------------------- cache


def _read_cache(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(data, dict):
        return {}
    version = data.get("version")
    if isinstance(version, bool) or version != _CACHE_VERSION:
        return {}
    sources = data.get("sources")
    errors = data.get("errors")
    data["sources"] = (
        {str(k): v for k, v in sources.items() if isinstance(v, dict)}
        if isinstance(sources, dict) else {}
    )
    data["errors"] = (
        {str(k): str(v) for k, v in errors.items()} if isinstance(errors, dict) else {}
    )
    return data


def _age(stamp: object, now: float) -> float:
    """Seconds since ``stamp``. A missing, bad or future stamp counts as never."""
    moment = _number(stamp)
    if moment is None or moment > now:
        return float("inf")
    return now - moment


def _source_age(cache: dict, source: str, now: float) -> float:
    sources = cache.get("sources")
    entry = sources.get(source) if isinstance(sources, dict) else None
    return _age(entry.get("fetched_at"), now) if isinstance(entry, dict) else float("inf")


def _stale_sources(cache: dict, sources: Iterable[str], now: float, force: bool) -> list[str]:
    """The sources to read now. None while a failed attempt is less than an hour old."""
    if not force and _age(cache.get("attempted_at"), now) < RETRY_SECONDS:
        return []
    return [
        source for source in sources
        if force or _source_age(cache, source, now) >= REFRESH_SECONDS
    ]


def _catalog_from_cache(cache: dict) -> LiveCatalog:
    sources = cache.get("sources") or {}
    catalog = LiveCatalog(errors=dict(cache.get("errors") or {}))
    vendors = (sources.get("models.dev") or {}).get("data")
    if isinstance(vendors, dict):
        for vendor, models in vendors.items():
            if not isinstance(models, dict):
                continue
            catalog.vendors[str(vendor)] = {
                str(name): LiveModel(
                    name=str(name),
                    input_per_mtok_usd=_price(entry.get("input")),
                    output_per_mtok_usd=_price(entry.get("output")),
                    context_window=_context(entry.get("context")),
                    release_date=_release(entry.get("release")),
                )
                for name, entry in models.items()
                if isinstance(entry, dict)
            }
    codex = (sources.get("codex") or {}).get("data")
    if isinstance(codex, list):
        catalog.codex = [str(name) for name in codex if isinstance(name, str)]
    return catalog


def load_catalog(
    *,
    now: Optional[float] = None,
    fetch: bool = True,
    force: bool = False,
    fetchers: Optional[Fetchers] = None,
    path: Optional[Path] = None,
) -> LiveCatalog:
    """The live catalog. Reads the sources again when the cache is stale.

    Never raises. A source that fails keeps its last good data.
    """
    from puppetmaster.fs_permissions import write_private_text
    from puppetmaster.interprocess_lock import InterProcessFileLock

    current = time.time() if now is None else now
    target = path or cache_path()
    readers = dict(fetchers) if fetchers is not None else _default_fetchers()
    cache = _read_cache(target)
    if not fetch or not _stale_sources(cache, readers, current, force):
        return _catalog_from_cache(cache)
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with InterProcessFileLock.for_target(target):
            cache = _read_cache(target)
            # Another process may have read the sources while this one waited.
            stale = _stale_sources(cache, readers, current, force)
            if not stale:
                return _catalog_from_cache(cache)
            sources = dict(cache.get("sources") or {})
            errors: dict[str, str] = {}
            for source in stale:
                try:
                    data = readers[source]()
                except Exception as exc:  # a failed source keeps its old data
                    errors[source] = f"{type(exc).__name__}: {exc}"[:300]
                    continue
                sources[source] = {"fetched_at": current, "data": data}
            cache = {
                "version": _CACHE_VERSION,
                "attempted_at": current,
                "sources": sources,
                "errors": errors,
            }
            write_private_text(target, json.dumps(cache), lock=False)
    except Exception as exc:
        catalog = _catalog_from_cache(cache)
        catalog.errors["cache"] = f"{type(exc).__name__}: {exc}"[:300]
        return catalog
    catalog = _catalog_from_cache(cache)
    catalog.fetched = True
    return catalog


# ---------------------------------------------------------------- merge


def lane_of(spec: ModelSpec) -> tuple[str, str]:
    from puppetmaster.pareto_recommend import spec_lane

    adapter, provider = spec_lane(spec)
    return adapter, provider.lower()


def lane_vendor(lane: tuple[str, str]) -> Optional[str]:
    adapter, provider = lane
    if adapter in _MULTI_PROVIDER_ADAPTERS:
        return _PROVIDER_VENDOR.get(provider)
    return _ADAPTER_VENDOR.get(adapter)


def _lane_names(lane: tuple[str, str], catalog: LiveCatalog) -> Optional[list[str]]:
    vendor = lane_vendor(lane)
    if vendor is None:
        return None
    if lane[0] == "codex" or lane[1] in _CODEX_LIST_PROVIDERS:
        return catalog.codex
    models = catalog.vendors.get(vendor)
    return sorted(models) if models else None


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _new_id(template: ModelSpec, name: str, taken: set[str]) -> str:
    """An id in the style of ``template.id``, for example ``claude-code/opus-5-6``."""
    head, _, leaf = template.id.rpartition("/")
    head = head or template.adapter
    old_slug = _slug(template.adapter_model_name)
    new_slug = _slug(name)
    suffix = new_slug
    if leaf and old_slug.endswith(leaf):
        prefix = old_slug[: len(old_slug) - len(leaf)]
        if prefix and new_slug.startswith(prefix) and len(new_slug) > len(prefix):
            suffix = new_slug[len(prefix):]
    candidate = f"{head}/{suffix}"
    if candidate in taken:
        provider = str((template.payload_defaults or {}).get("provider") or "")
        if provider:
            candidate = f"{head}/{_slug(provider)}-{suffix}"
    base, counter = candidate, 2
    while candidate in taken:
        candidate = f"{base}-{counter}"
        counter += 1
    return candidate


def _days_since(release: str, today: date) -> Optional[int]:
    try:
        days = (today - date.fromisoformat(_release(release))).days
    except (TypeError, ValueError):
        return None
    return days if days >= 0 else None


@dataclass(frozen=True)
class Addition:
    spec: ModelSpec
    rule: str  # "successor" or "new_family"
    template_id: str


def rank_is_guess(spec: ModelSpec) -> bool:
    """True while a row keeps the rank that discovery guessed for a new family.

    ``models set`` does not touch ``score_provenance``, so a score that the
    owner sets ends the guess by itself.
    """
    provenance = spec.score_provenance or {}
    if provenance.get("source") != "discovered_new_family":
        return False
    if "guessed_capability" not in provenance:
        return True  # a row from before guessed_capability
    guessed = provenance.get("guessed_capability")
    return isinstance(guessed, int) and not isinstance(guessed, bool) and guessed == spec.capability_score


def _successor(
    template: ModelSpec, live: Optional[LiveModel], name: str, new_id: str, today: date
) -> ModelSpec:
    tags = sorted(set(template.tags) | {DISCOVERED_TAG})
    provenance = {
        key: value
        for key, value in (template.score_provenance or {}).items()
        if key not in ("ranked_below", "settings_from", "priced_like")
    }
    provenance.update({"source": "discovered_successor", "from": template.id})
    provenance.pop("guessed_capability", None)
    if rank_is_guess(template):
        # The rank is still the guess for the new family: the source says so.
        provenance.update({"source": "discovered_new_family",
                           "guessed_capability": template.capability_score})
    return replace(
        template,
        id=new_id,
        adapter_model_name=name,
        input_per_mtok_usd=(
            live.input_per_mtok_usd
            if live and live.input_per_mtok_usd is not None
            else template.input_per_mtok_usd
        ),
        output_per_mtok_usd=(
            live.output_per_mtok_usd
            if live and live.output_per_mtok_usd is not None
            else template.output_per_mtok_usd
        ),
        context_window=(live.context_window if live and live.context_window else template.context_window),
        tags=tags,
        retired=False,
        retirement_reason="",
        retirement_authority="",
        notes=(
            f"Discovered {today.isoformat()}: newer version of {template.adapter_model_name}. "
            f"Copied the settings of {template.id}; the router skips the older version."
        ),
        score_provenance=provenance,
    )


def _new_family(
    settings: ModelSpec,
    anchor: ModelSpec,
    live: LiveModel,
    name: str,
    new_id: str,
    today: date,
) -> ModelSpec:
    """A row for a family the lane does not have.

    ``settings`` is the strongest row of the lane: adapter, provider, effort,
    billing, enabled state and tags come from it. ``anchor`` is the strongest
    proven model of any lane that does not cost more: the rank is one point
    below it.
    """
    tags = sorted(set(settings.tags) | {DISCOVERED_TAG, "new-family"})
    return replace(
        settings,
        id=new_id,
        adapter_model_name=name,
        capability_score=max(0, anchor.capability_score - 1),
        input_per_mtok_usd=(
            settings.input_per_mtok_usd
            if live.input_per_mtok_usd is None
            else float(live.input_per_mtok_usd)
        ),
        output_per_mtok_usd=float(live.output_per_mtok_usd or 0.0),
        context_window=live.context_window or settings.context_window,
        tags=tags,
        notes=(
            f"Discovered {today.isoformat()}: new model family (released "
            f"{live.release_date}). Ranked one point below {anchor.id}, the strongest "
            f"proven model that does not cost more. Settings copied from {settings.id}. "
            "Set a capability with `puppetmaster models set` when you have evidence."
        ),
        role_scorecards={},
        score_provenance={
            "source": "discovered_new_family",
            "ranked_below": anchor.id,
            "settings_from": settings.id,
            "guessed_capability": max(0, anchor.capability_score - 1),
        },
    )


def _price_anchors(registry: list[ModelSpec], catalog: LiveCatalog) -> list[tuple[float, ModelSpec]]:
    """Routable rows with a live output price above zero, from every lane.

    A free model is not an anchor: it costs no more than any family, so it
    would set the rank of each new family.

    A row whose rank discovery guessed (see :func:`rank_is_guess`) is not an
    anchor: a guess must not set the rank of the next new family.
    """
    anchors: list[tuple[float, ModelSpec]] = []
    for spec in registry:
        if not spec.is_routable or rank_is_guess(spec):
            continue
        family = parse_family(spec.adapter_model_name)
        if family is None:
            continue
        live = catalog.vendors.get(family.vendor, {}).get(spec.adapter_model_name.strip().lower())
        if live is not None and live.output_per_mtok_usd:
            anchors.append((live.output_per_mtok_usd, spec))
    return anchors


def _anchor_for(anchors: list[tuple[float, ModelSpec]], output_price: float) -> Optional[ModelSpec]:
    """The strongest proven model that does not cost more, else the cheapest."""
    if not anchors:
        return None
    not_dearer = [spec for price, spec in anchors if price <= output_price]
    if not_dearer:
        return max(not_dearer, key=lambda spec: spec.capability_score)
    return min(anchors, key=lambda item: item[0])[1]


def _newest_names(names: Iterable[str], vendor: str) -> dict[str, tuple[ModelFamily, str]]:
    """The newest live name of each family."""
    newest: dict[str, tuple[ModelFamily, str]] = {}
    for name in names:
        family = parse_family(name)
        if family is None or family.vendor != vendor:
            continue
        held = newest.get(family.family)
        if held is None or family.version > held[0].version:
            newest[family.family] = (family, name)
    return newest


def plan_additions(
    specs: Iterable[ModelSpec], catalog: LiveCatalog, *, today: Optional[date] = None
) -> list[Addition]:
    """The rows that discovery adds. Pure: reads no file and no network.

    Each family gets at most one new row: its newest live version.
    """
    day = today or date.today()
    registry = list(specs)
    taken = {spec.id for spec in registry}
    lanes: dict[tuple[str, str], list[ModelSpec]] = {}
    for spec in registry:
        lanes.setdefault(lane_of(spec), []).append(spec)

    anchors = _price_anchors(registry, catalog)
    additions: list[Addition] = []
    for lane in sorted(lanes):
        names = _lane_names(lane, catalog)
        vendor = lane_vendor(lane)
        if not names or vendor is None:
            continue
        rows = lanes[lane]
        present = {normalize_model_token(spec.adapter_model_name) for spec in rows}
        held: dict[str, tuple[ModelFamily, ModelSpec]] = {}
        for spec in rows:
            family = parse_family(spec.adapter_model_name)
            if family is None or family.vendor != vendor:
                continue
            current = held.get(family.family)
            if current is None or family.version > current[0].version:
                held[family.family] = (family, spec)
        prices = catalog.vendors.get(vendor, {})
        live_names = _newest_names(
            (name for name in names if normalize_model_token(name) not in present), vendor
        )

        lane_added: list[ModelSpec] = []
        for family_name, (family, name) in sorted(live_names.items()):
            current = held.get(family_name)
            if current is None or family.version <= current[0].version:
                continue
            template = current[1]
            new_id = _new_id(template, name, taken)
            spec = _successor(template, prices.get(name), name, new_id, day)
            taken.add(new_id)
            lane_added.append(spec)
            additions.append(Addition(spec=spec, rule="successor", template_id=template.id))

        # A new family must be newer than every model the lane runs now, so
        # an old line that the owner never added does not come in.
        known_releases = [
            _release(prices[spec.adapter_model_name].release_date)
            for spec in rows + lane_added
            if spec.adapter_model_name in prices
            and _release(prices[spec.adapter_model_name].release_date)
        ]
        newest_release = max(known_releases) if known_releases else ""
        lane_rows = [spec for spec in rows if spec.is_routable and not rank_is_guess(spec)]
        if not lane_rows:
            continue
        settings = max(lane_rows, key=lambda spec: spec.capability_score)
        for family_name, (family, name) in sorted(live_names.items()):
            if family_name in held or not family.simple_tier:
                continue
            live = prices.get(name)
            if (
                live is None
                or live.input_per_mtok_usd is None
                or not live.output_per_mtok_usd
                or not live.release_date
            ):
                continue
            age = _days_since(live.release_date, day)
            if age is None or age > NEW_FAMILY_MAX_AGE_DAYS:
                continue
            if newest_release and _release(live.release_date) < newest_release:
                continue
            anchor = _anchor_for(anchors, live.output_per_mtok_usd)
            if anchor is None:
                continue
            new_id = _new_id(settings, name, taken)
            spec = _new_family(settings, anchor, live, name, new_id, day)
            taken.add(new_id)
            additions.append(Addition(spec=spec, rule="new_family", template_id=anchor.id))
    return additions


def _report(additions: list[Addition], catalog: LiveCatalog) -> dict:
    return {
        "added": [
            {
                "id": item.spec.id,
                "model": item.spec.adapter_model_name,
                "rule": item.rule,
                "from": item.template_id,
                "enabled": item.spec.is_routable,
                "capability": item.spec.capability_score,
            }
            for item in additions
        ],
        "errors": dict(catalog.errors),
        "fetched": catalog.fetched,
        "lists_read": any(catalog.vendors.values()) or catalog.codex is not None,
    }


def apply_discovery(
    specs: Iterable[ModelSpec], catalog: LiveCatalog, *, today: Optional[date] = None
) -> tuple[list[ModelSpec], dict]:
    registry = list(specs)
    additions = plan_additions(registry, catalog, today=today)
    return registry + [item.spec for item in additions], _report(additions, catalog)


def refresh_registry_file(
    path: Path,
    *,
    apply: bool = True,
    force: bool = False,
    fetchers: Optional[Fetchers] = None,
    now: Optional[float] = None,
) -> dict:
    """Add the discovered rows to the registry file at ``path``. Never raises.

    The sources are read before the registry lock is taken. The rows are
    appended to the parsed JSON document under the lock, so the rows already
    there, and fields this release does not know, stay as they are. A
    registry file that does not exist is not created.
    """
    from puppetmaster.fs_permissions import write_private_text
    from puppetmaster.interprocess_lock import InterProcessFileLock
    from puppetmaster.model_registry import _spec_to_jsonable, load_registry

    if not force and not discovery_enabled():
        return {"action": "off", "added": []}
    try:
        if not path.is_file():
            return {"action": "no_registry", "added": []}
        catalog = load_catalog(now=now, force=force, fetchers=fetchers)
        today = date.fromtimestamp(now) if now is not None else None
        if not apply:
            additions = plan_additions(load_registry(path), catalog, today=today)
            report = _report(additions, catalog)
            report["action"] = "planned" if additions else _no_additions(report)
            return report
        with InterProcessFileLock.for_target(path):
            additions = plan_additions(load_registry(path), catalog, today=today)
            if additions:
                document = json.loads(path.read_text(encoding="utf-8"))
                rows = document if isinstance(document, list) else document["models"]
                rows.extend(_spec_to_jsonable(item.spec) for item in additions)
                write_private_text(
                    path, json.dumps(document, indent=2, sort_keys=False) + "\n", lock=False
                )
        report = _report(additions, catalog)
    except Exception as exc:  # discovery never stops a run
        return {"action": "unavailable", "added": [], "error": f"{type(exc).__name__}: {exc}"[:300]}
    report["action"] = "added" if report["added"] else _no_additions(report)
    return report


def _no_additions(report: dict) -> str:
    """'current' only when a live list was read: no list proves nothing."""
    return "current" if report.get("lists_read") else "no_lists"
