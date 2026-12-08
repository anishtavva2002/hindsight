"""Config + persistence for drills tied to services found by `scan`.

hindsight.json (repo root):
{
  "services": {
    "orders-service": {
      "target": "http://localhost:8080/checkout",
      "upstream": "localhost:9000",
      "listen": 9001,
      "requests": 20, "concurrency": 4, "timeout": 4, "settle": 3
    }
  }
}
Keys are service paths as shown by `hindsight scan`. The service's dependency URL
must point at the `listen` port (default 9001).
"""
from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

import re

from .actuator import ActuatorClient
from .drill import ProxyThread, _hostport, check_safe, run_drill
from .history import GitError, git

_lock = threading.Lock()
STALE_DAYS = 30
_SHA = re.compile(r"^[0-9a-f]{7,40}$")


class ConfigError(ValueError):
    pass


def config_path(repo, override=None) -> Path:
    return Path(override) if override else Path(repo) / "hindsight.json"


def load_config(repo, override=None) -> dict:
    p = config_path(repo, override)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ConfigError(f"{p}: {e}") from e
    services = raw.get("services") if isinstance(raw, dict) else None
    if not isinstance(services, dict):
        raise ConfigError(f'{p}: expected {{"services": {{...}}}}')
    for key, c in services.items():
        if not isinstance(c, dict) or not isinstance(c.get("target"), str) or not isinstance(c.get("upstream"), str):
            raise ConfigError(f'{p}: service "{key}" needs string "target" and "upstream"')
        if not c["target"].startswith(("http://", "https://")):
            raise ConfigError(f'{p}: service "{key}" target must be an http(s) URL')
        try:
            _hostport(c["upstream"])
        except ValueError as e:
            raise ConfigError(f'{p}: service "{key}" upstream must be host:port') from e
        if "actuator" in c and (not isinstance(c["actuator"], str) or not c["actuator"].startswith(("http://", "https://"))):
            raise ConfigError(f'{p}: service "{key}" actuator must be an http(s) URL such as http://localhost:8080/actuator')
        if "allow_remote" in c and not isinstance(c["allow_remote"], bool):
            raise ConfigError(f'{p}: service "{key}" allow_remote must be true or false')
        if "repeats" in c and (not isinstance(c["repeats"], int) or isinstance(c["repeats"], bool) or c["repeats"] < 1):
            raise ConfigError(f'{p}: service "{key}" repeats must be an integer >= 1')
    return services


def load_config_safe(repo, override=None) -> tuple[dict, str | None]:
    try:
        return load_config(repo, override), None
    except ConfigError as e:
        return {}, str(e)


def _store(repo) -> Path:
    return Path(repo) / ".hindsight" / "drills.json"


def load_drills(repo) -> dict:
    try:
        return json.loads(_store(repo).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_drill(repo, key: str, result: dict) -> None:
    with _lock:
        data = load_drills(repo)
        data[key] = result
        p = _store(repo)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, p)


def _head(repo) -> str | None:
    try:
        return git(repo, "rev-parse", "HEAD").strip()
    except GitError:
        return None


def drill_service(repo, key: str, cfg: dict, log=None, allow_remote: bool = False, repeats: int | None = None) -> dict:
    """Run the drill for one configured service and persist the result.

    Raises UnsafeTarget (a ValueError) for non-loopback hosts unless allowed."""
    check_safe(cfg["target"], cfg["upstream"], cfg.get("listen_host", "127.0.0.1"),
               allow_remote or cfg.get("allow_remote") is True, cfg.get("actuator"))
    uh, up = _hostport(cfg["upstream"])
    px = ProxyThread(uh, up, cfg.get("listen_host", "127.0.0.1"), int(cfg.get("listen", 9001)),
                     seed=int(cfg.get("seed", 7))).start()
    try:
        data = cfg.get("data")
        res = run_drill(
            cfg["target"], px,
            requests=int(cfg.get("requests", 20)), concurrency=int(cfg.get("concurrency", 4)),
            timeout=float(cfg.get("timeout", 4.0)), method=cfg.get("method", "GET"),
            data=data.encode() if data else None, settle=float(cfg.get("settle", 3.0)), log=log,
            repeats=repeats or int(cfg.get("repeats", 1)),
            actuator=ActuatorClient(cfg["actuator"]) if cfg.get("actuator") else None,
        )
    finally:
        px.stop()
    res["at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    res["commit"] = _head(repo)  # note: uncommitted changes are not captured
    save_drill(repo, key, res)
    return res


def staleness(repo, key: str, d: dict) -> list[str]:
    """Reasons a stored drill no longer reflects the code (empty list = fresh)."""
    reasons = []
    sha = d.get("commit")
    if isinstance(sha, str) and sha:
        if not _SHA.match(sha):  # drills.json lives in the repo: never pass it to git unchecked
            reasons.append("drill record has an invalid commit id")
        else:
            spec = [] if key in ("", ".") else ["--", key]
            try:
                n = int(git(repo, "rev-list", "--count", f"{sha}..HEAD", *spec).strip())
                if n:
                    reasons.append(f"{n} commit{'s' if n != 1 else ''} touched this service since the drill")
            except (GitError, ValueError):
                reasons.append("drilled commit is no longer in history")
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(d["at"])).days
        if age > STALE_DAYS:
            reasons.append(f"drill is {age} days old")
    except (KeyError, ValueError, TypeError):
        pass
    return reasons


def summarize(d: dict | None) -> dict | None:
    if not d:
        return None
    return {
        "at": d.get("at"), "score": d["score"], "grade": d["grade"], "target": d.get("target"),
        "repeats": d.get("repeats", 1), "warnings": d.get("warnings", []),
        "scenarios": [
            {"scenario": s["scenario"], "verdict": s["verdict"], "points": s["points"], "note": s["note"]}
            for s in d["scenarios"]
        ],
    }
