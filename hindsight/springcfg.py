"""Minimal Spring Boot config reader for application*.yml / .yaml / .properties.

Stdlib only, so it handles the common block-mapping YAML subset: nested maps,
multi-document files (`---`), comments, quoted values, `${VAR:default}` placeholders.
Lists and flow-style values are skipped rather than guessed at.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

CONFIG_NAME = re.compile(r"^(application|bootstrap)([-_.][\w.-]+)?\.(ya?ml|properties)$", re.I)

LONG_TIMEOUT_MS = 30_000
RETRY_STORM_ATTEMPTS = 4


@dataclass
class Setting:
    key: str    # normalized: lowercase, no '-' or '_' (relaxed binding)
    raw: str    # dotted path as written
    value: str
    line: int


def norm(key: str) -> str:
    return re.sub(r"[-_]", "", key).lower()


_PLACEHOLDER = re.compile(r"^\$\{[^:}]+:([^}]*)\}$")


def clean_value(v: str) -> str | None:
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"":
        v = v[1:-1]
    m = _PLACEHOLDER.match(v)
    if m:
        return m.group(1).strip()
    if v.startswith("${"):
        return None  # unresolved env placeholder: value unknown
    return v


def _strip_comment(line: str) -> str:
    quote = None
    for i, c in enumerate(line):
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def parse_properties(text: str) -> list[Setting]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s[0] in "#!":
            continue
        m = re.match(r"^([^=:\s]+)\s*[=:]\s*(.*)$", s)
        if not m:
            continue
        val = clean_value(m.group(2))
        if val is not None:
            out.append(Setting(norm(m.group(1)), m.group(1), val, n))
    return out


_YAML_KV = re.compile(r"""^("[^"]+"|'[^']+'|[^:\s][^:]*?)\s*:(?:\s+(.*))?$""")


def parse_yaml(text: str) -> list[Setting]:
    out: list[Setting] = []
    stack: list[tuple[int, str]] = []
    skip_indent: int | None = None
    for n, line in enumerate(text.splitlines(), 1):
        s = _strip_comment(line).rstrip()
        if not s.strip():
            continue
        if s.strip() == "---" and s == s.lstrip():
            stack, skip_indent = [], None
            continue
        indent = len(s) - len(s.lstrip(" "))
        body = s.strip()
        if skip_indent is not None:
            if indent > skip_indent:
                continue
            skip_indent = None
        if body.startswith("- ") or body == "-":
            skip_indent = indent  # list items (and their nested maps) are ignored
            continue
        m = _YAML_KV.match(body)
        if not m:
            continue
        key = m.group(1).strip("\"'")
        val = (m.group(2) or "").strip()
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = ".".join([k for _, k in stack] + [key])
        if val == "":
            stack.append((indent, key))
        elif val[0] in "|>":
            skip_indent = indent
        else:
            cv = clean_value(val)
            if cv is not None:
                out.append(Setting(norm(path), path, cv, n))
    return out


def parse_config(text: str, filename: str) -> list[Setting]:
    return parse_properties(text) if filename.lower().endswith(".properties") else parse_yaml(text)


_UNIT_MS = {"ns": 1e-6, "us": 1e-3, "ms": 1.0, "s": 1000.0, "m": 60_000.0, "h": 3_600_000.0, "d": 86_400_000.0}


def to_ms(value: str) -> float | None:
    """Spring Duration: bare number = milliseconds; also 5s, 500ms, 2m, PT5S."""
    v = value.strip().lower()
    if re.fullmatch(r"-?\d+(\.\d+)?", v):
        return float(v)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)(ns|us|ms|s|m|h|d)", v)
    if m:
        return float(m.group(1)) * _UNIT_MS[m.group(2)]
    m = re.fullmatch(r"pt(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?", v)
    if m and any(m.groups()):
        h, mi, s = (float(g) if g else 0.0 for g in m.groups())
        return (h * 3600 + mi * 60 + s) * 1000
    return None


def _fmt_ms(ms: float) -> str:
    return f"{ms / 1000:g}s" if ms >= 1000 else f"{ms:g}ms"


FEIGN_T = re.compile(r"^(?:spring\.cloud\.openfeign|feign)\.client\.config\.[^.]+\.(connecttimeout|readtimeout)$")
HTTP_T = re.compile(
    r"^(?:spring\.http\.clients?\.(?:.+\.)?(?:connecttimeout|readtimeout)"
    r"|spring\.cloud\.gateway\.httpclient\.(?:connecttimeout|responsetimeout))$"
)
TL_T = re.compile(r"^resilience4j\.timelimiter\.(?:instances|configs)\.[^.]+\.timeoutduration$")
RETRY_K = re.compile(r"^resilience4j\.retry\.(?:instances|configs)\.([^.]+)\.(\w+)$")
CB_K = re.compile(r"^resilience4j\.circuitbreaker\.(?:instances|configs)\.[^.]+\.\w+$")
FEIGN_CB = "spring.cloud.openfeign.circuitbreaker.enabled"


def analyze(settings: list[Setting]) -> dict:
    """-> flags, the interesting settings, and findings as (kind, severity, line, message)."""
    res = {"feign_timeout": False, "general_timeout": False, "retry": False, "breaker": False,
           "interesting": [], "findings": []}
    attempts: dict[str, Setting] = {}
    backoff: dict[str, bool] = {}
    for s in settings:
        is_feign, is_general = bool(FEIGN_T.match(s.key)), bool(HTTP_T.match(s.key) or TL_T.match(s.key))
        if is_feign or is_general:
            res["interesting"].append(s)
            ms = to_ms(s.value)
            if ms is None:
                continue
            res["feign_timeout"] |= is_feign
            res["general_timeout"] |= is_general
            if ms <= 0:
                res["findings"].append(("infinite-timeout", "HIGH", s.line,
                                        f"{s.raw} = {s.value} means no timeout at all; a stuck dependency blocks callers forever"))
            elif ms > LONG_TIMEOUT_MS:
                res["findings"].append(("long-timeout", "MEDIUM", s.line,
                                        f"{s.raw} = {_fmt_ms(ms)} is very long; threads pile up before the call gives up"))
            continue
        m = RETRY_K.match(s.key)
        if m:
            res["retry"] = True
            res["interesting"].append(s)
            inst, prop = m.group(1), m.group(2)
            if prop == "maxattempts":
                attempts[inst] = s
            elif prop == "enableexponentialbackoff":
                backoff[inst] = s.value.strip().lower() == "true"
            continue
        if CB_K.match(s.key) or (s.key == FEIGN_CB and s.value.strip().lower() == "true"):
            res["breaker"] = True
            res["interesting"].append(s)
    for inst, s in attempts.items():
        try:
            n = int(float(s.value))
        except ValueError:
            continue
        if n >= RETRY_STORM_ATTEMPTS and not backoff.get(inst):
            res["findings"].append(("retry-no-backoff", "LOW", s.line,
                                    f"Retry '{inst}' makes {n} attempts without exponential backoff; "
                                    "synchronized retries can amplify an outage"))
    return res
