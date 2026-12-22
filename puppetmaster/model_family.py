"""Model family and version, read from a model name.

A family is one product line of one vendor, for example ``claude-opus`` or
``gpt-sol`` or ``gemini-neon``. Two names in one family differ only in their
version. ``claude-opus-5-6`` is a newer version of ``claude-opus-5-5``.

Discovery (:mod:`puppetmaster.live_catalog`) uses this to give a new model
the place of the model it replaces. The router uses it to skip an older
version when a newer version of the same family can run on the same lane.

A name that does not match one of the three vendor patterns has no family.
Such a model is never a successor and is never replaced.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

# Words that mark a variant or an alias, not a product line of its own.
_VARIANT_WORDS = frozenset(
    {
        "latest",
        "preview",
        "exp",
        "experimental",
        "image",
        "live",
        "tts",
        "audio",
        "realtime",
        "transcribe",
        "embedding",
        "translate",
        "search",
        "healthcare",
        "default",
    }
)

_VERSION_PART = r"\d{1,2}"
_CLAUDE = re.compile(
    rf"^claude-(?P<tier>[a-z]+)-(?P<major>{_VERSION_PART})(?:-(?P<minor>{_VERSION_PART}))?$"
)
_GPT = re.compile(
    rf"^gpt-(?P<major>{_VERSION_PART})(?:\.(?P<minor>{_VERSION_PART}))?"
    r"(?:-(?P<tier>[a-z]+(?:-[a-z]+)*))?$"
)
_GEMINI = re.compile(
    rf"^gemini-(?:(?P<major>{_VERSION_PART})(?:\.(?P<minor>{_VERSION_PART}))?-)?"
    r"(?P<tier>[a-z]+(?:-[a-z]+)*)$"
)


@dataclass(frozen=True)
class ModelFamily:
    vendor: str
    family: str
    version: tuple[int, ...]
    # True when the tier is one word. Discovery adds a family it has not seen
    # only when this is true, so "flash-lite" or a two-word variant comes in
    # only as a newer version of a family that the registry already has.
    simple_tier: bool


def parse_family(name: str) -> Optional[ModelFamily]:
    """The family of ``name``, or None when the name has no known shape."""
    text = str(name or "").strip().lower()
    if not text:
        return None
    match = _CLAUDE.match(text)
    if match:
        vendor, base = "anthropic", "claude"
    else:
        match = _GPT.match(text)
        if match:
            vendor, base = "openai", "gpt"
        else:
            match = _GEMINI.match(text)
            if not match:
                return None
            vendor, base = "google", "gemini"
    tier = match.group("tier") or ""
    if any(word in _VARIANT_WORDS for word in tier.split("-")):
        return None
    version: tuple[int, ...] = ()
    if match.group("major") is not None:
        version = (int(match.group("major")), int(match.group("minor") or 0))
    family = f"{base}-{tier}" if tier else base
    return ModelFamily(
        vendor=vendor,
        family=family,
        version=version,
        simple_tier=bool(tier) and "-" not in tier,
    )
