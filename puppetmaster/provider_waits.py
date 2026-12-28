"""How long a worker waits after a provider call that failed for a moment.

A rate limit is no fault of the call. With many workers on one key the
provider answers some of them and refuses the others, so a refused worker waits
for its turn: as long as ``Retry-After`` asks, else for a random time that
grows. That wait has a limit in seconds (``payload.rate_limit_wait_seconds``)
and no limit in tries; 0 means that the call fails at once. Any other passing
fault (5xx, timeout, network) keeps the count of tries
(``payload.provider_max_retries``).
"""
from __future__ import annotations

import math
import os
import random
import re
from typing import Any, Optional

from puppetmaster.failure import BILLING_OR_QUOTA, RATE_LIMIT, classify_adapter_failure
from puppetmaster.provider_circuit import CIRCUIT_OPEN_BODY
from puppetmaster.providers import ProviderError, is_retryable_provider_error, provider_retry_backoff_seconds

RATE_LIMIT_WAIT_ENV = "PUPPETMASTER_RATE_LIMIT_WAIT_SECONDS"
DEFAULT_RATE_LIMIT_WAIT_SECONDS = 900.0
_PROBE_POLL_SECONDS = 1.0
_REFUSED_MAX_SECONDS = 30.0
# Many workers get the same Retry-After; they must not come back together.
_SPREAD_MAX_SECONDS = 10.0


def _seconds(value: Any) -> Optional[float]:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


def rate_limit_wait_seconds(payload: Optional[dict] = None) -> float:
    """The limit for one provider call: the payload, else the environment, else 900 s."""
    for value in ((payload or {}).get("rate_limit_wait_seconds"), os.environ.get(RATE_LIMIT_WAIT_ENV)):
        seconds = _seconds(value)
        if seconds is not None:
            return seconds
    return DEFAULT_RATE_LIMIT_WAIT_SECONDS


class ProviderWaits:
    """The waits of one provider call. ``next_wait`` gives None when the call must fail.

    With ``rate_limit_seconds=None`` a rate limit counts as a try, as each other fault.
    """

    def __init__(self, max_retries: int, rate_limit_seconds: Optional[float]) -> None:
        self.max_retries = max_retries
        self.rate_limit_left = rate_limit_seconds
        self.retries = 0
        self.refusals = 0

    def next_wait(self, error: ProviderError) -> Optional[float]:
        if not is_retryable_provider_error(error):
            return None
        if error.failure == RATE_LIMIT:
            if _is_spent_quota(error):
                return None
            if self.rate_limit_left is not None:
                # An open breaker counts server faults, so it is no rate limit;
                # without a time, another worker tests the provider now.
                if error.body != CIRCUIT_OPEN_BODY or error.retry_after is None or not self.rate_limit_left:
                    return self._rate_limit_wait(error)
        if self.retries >= self.max_retries:
            return None
        wait = provider_retry_backoff_seconds(self.retries)
        self.retries += 1
        if error.body == CIRCUIT_OPEN_BODY:
            wait += error.retry_after or 0.0
        return wait

    def _rate_limit_wait(self, error: ProviderError) -> Optional[float]:
        asked = error.retry_after
        if not self.rate_limit_left:
            return None
        if error.body == CIRCUIT_OPEN_BODY:
            return self._spend(random.uniform(0.5, 1.5) * _PROBE_POLL_SECONDS)
        if asked is None:
            wait = random.uniform(0.5, min(_REFUSED_MAX_SECONDS, 3.0 * 2 ** min(self.refusals, 8)))
        elif asked > self.rate_limit_left:
            # The provider says that it will refuse longer than this call can wait.
            return None
        else:
            spread = min(_SPREAD_MAX_SECONDS, max(1.0, asked / 2) * (self.refusals + 1))
            wait = asked + random.uniform(0, spread)
        self.refusals += 1
        return self._spend(wait)

    def _spend(self, wait: float) -> float:
        wait = min(wait, self.rate_limit_left)
        self.rate_limit_left -= wait
        return wait


def _is_spent_quota(error: ProviderError) -> bool:
    """True for a 429 that means "no credit left": a wait does not help it.

    A provider that names a time after which it answers again has a limit for
    each minute, also when it calls it a quota.
    """
    if error.retry_after is not None:
        return False
    body = (error.body or "").lower()
    if "insufficient_quota" in body:
        return True
    # Also "GenerateRequestsPerMinutePerProject", the name of a Gemini limit.
    unit = r"(?:(?:\d+(?:\.\d+)?[\s-]*)?(?i:min|sec)(?i:ute|ond)?s?|\d+(?:\.\d+)?\s*m?s)(?![a-z])"
    if re.search(rf"(?:(?<![a-z])(?i:per|an?|each|every)|Per|/)[\s_-]*{unit}", error.body or ""):
        return False
    return (
        not re.search(r"(?<![a-z])rate(?:[\s_-]*limit|(?![a-z]))", body)
        # The status in the text would be read as a rate limit.
        and classify_adapter_failure("openai", re.sub(r"\b429\b", "", body)) == BILLING_OR_QUOTA
    )
