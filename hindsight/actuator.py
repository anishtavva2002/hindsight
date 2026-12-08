"""Read Spring Boot Actuator (resilience4j) circuit breaker state and events.

Expected endpoints under the actuator base URL:
  /circuitbreakers       -> {"circuitBreakers": {"name": {"state": "CLOSED", ...}}}
  /circuitbreakerevents  -> {"circuitBreakerEvents": [{"circuitBreakerName", "type",
                             "creationTime", "stateTransition"?}, ...]}
Both come from resilience4j-spring-boot (expose them via management.endpoints.web.exposure.include).
"""
from __future__ import annotations

import json
from collections import Counter
from urllib.request import urlopen

OPEN_SUFFIXES = ("_TO_OPEN", "_TO_FORCED_OPEN")
OPEN_STATES = ("OPEN", "FORCED_OPEN")


class ActuatorClient:
    def __init__(self, base: str, timeout: float = 2.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _get(self, path: str):
        try:
            with urlopen(self.base + path, timeout=self.timeout) as r:
                return json.loads(r.read(2_000_000))
        except Exception:  # any failure just means "not available"
            return None

    def snapshot(self) -> dict | None:
        """Breaker states plus a multiset of events, or None if neither endpoint answers."""
        states, events = self._get("/circuitbreakers"), self._get("/circuitbreakerevents")
        if not isinstance(states, dict) and not isinstance(events, dict):
            return None
        st: dict[str, str] = {}
        cbs = states.get("circuitBreakers") if isinstance(states, dict) else None
        if isinstance(cbs, dict):
            for name, v in cbs.items():
                if isinstance(v, dict):
                    st[str(name)] = str(v.get("state", "UNKNOWN"))
        ev: Counter = Counter()
        lst = events.get("circuitBreakerEvents") if isinstance(events, dict) else None
        if isinstance(lst, list):
            for e in lst:
                if isinstance(e, dict):
                    ev[(str(e.get("circuitBreakerName")), str(e.get("type")),
                        str(e.get("creationTime")), str(e.get("stateTransition", "")))] += 1
        return {"states": st, "events": ev}


def diff(before: dict, after: dict) -> dict:
    """What the breakers did between two snapshots. Event buffers are bounded, so only
    newly appearing events count (a multiset difference, tolerant of old ones falling off)."""
    new = after["events"] - before["events"]
    opened = {k[0] for k, _ in new.items() if k[1] == "STATE_TRANSITION" and k[3].endswith(OPEN_SUFFIXES)}
    opened |= {n for n, s in after["states"].items() if s in OPEN_STATES}
    names = set(after["states"]) | set(before["states"]) | {k[0] for k in after["events"]}
    return {
        "registered": len(names),
        "opened": sorted(opened),
        "short_circuited": sum(n for k, n in new.items() if k[1] == "NOT_PERMITTED"),
        "states": {n: {"before": before["states"].get(n), "after": after["states"].get(n)} for n in sorted(names)},
    }
