"""Techne telemetry and research log (0.21.4).

Pure Python: no COM and no Windows modules, so it imports anywhere and keeps
working while SolidWorks is busy or gone.

Two append-only files:

  %LOCALAPPDATA%\\Techne\\telemetry.jsonl
      one line per tool call, written by the server. From 0.21.4 a line carries
      a call id (also returned to the agent as `call_id`), the arguments, an
      error class and whether the call was an escape hatch (run_api_script,
      call_api).
  Documents\\Techne\\research\\observations.jsonl
      one line per observation the agent files with record_observation: what
      only the agent can see (a "successful" call that built the wrong thing,
      a workaround, a missing tool). `call_ref` joins it to a telemetry line.
"""

import datetime
import hashlib
import inspect
import itertools
import json
import os
import re

SCHEMA = 2
SESSION = f"{datetime.datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"
ESCAPE_HATCHES = ("run_api_script", "call_api")

CATEGORIES = ("FAIL", "SILENT", "ERRMSG", "SHAPE", "STATE", "NO-API", "REPEAT", "SLOW", "CONFUSE",
              "READBACK", "INTENT", "WISH", "GOLDEN")
SEVERITIES = ("S1", "S2", "S3", "S4")
FAULTS = ("agent", "tool", "solidworks", "environment", "unknown")
CONFIDENCES = ("high", "med", "low")
KINDS = ("obs", "session", "episode")
_SEVERITY_WEIGHT = {"S1": 8, "S2": 4, "S3": 2, "S4": 1}
# categories whose record should quote the error or point at the call it is about
_NEEDS_EVIDENCE = ("FAIL", "ERRMSG", "SHAPE", "SLOW", "SILENT")

_env = {}             # server_version, sw_revision: attached to every observation
_tool_names = set()   # every registered tool, for "never used"
_counter = itertools.count(1)


# --- storage -----------------------------------------------------------------

def data_dir(*parts) -> str:
    base = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Techne", *parts)
    os.makedirs(base, exist_ok=True)
    return base


def research_dir(*parts) -> str:
    """Documents\\Techne\\research (beside snapshots): somewhere the user sees and can sync."""
    base = os.environ.get("TECHNE_RESEARCH_DIR") or os.path.join(
        os.path.expanduser("~"), "Documents", "Techne", "research")
    base = os.path.join(base, *parts)
    os.makedirs(base, exist_ok=True)
    return base


def telemetry_path() -> str:
    return os.path.join(data_dir(), "telemetry.jsonl")


def observations_path() -> str:
    return os.path.join(research_dir(), "observations.jsonl")


def _append(path: str, entry: dict) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")


def _read(path: str, last: int | None = None) -> list:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8", errors="ignore") as fh:
        lines = fh.readlines()
    out = []
    for line in (lines[-last:] if last else lines):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


# --- calls ---------------------------------------------------------------------

def set_env(**values) -> None:
    _env.update({k: v for k, v in values.items() if v is not None})


def set_tool_names(names) -> None:
    _tool_names.update(names)


def new_call_id() -> str:
    """'c-143207-0042': the time the call started and its number in this server run."""
    return f"c-{datetime.datetime.now():%H%M%S}-{next(_counter):04d}"


_ERROR_CLASSES = (
    ("TIMEOUT", ("did not respond within", "still busy with")),
    ("COM_DISCONNECTED", ("disconnected from its clients",)),
    ("RPC_UNAVAILABLE", ("rpc server is unavailable", "remote procedure call failed", "server threw an exception")),
    ("INTERFACE_UNKNOWN", ("interface is unknown", "no interface '")),
    ("ARG_SHAPE", ("attributeerror", "typeerror", "keyerror", "indexerror", "wrong shape", "is an object such as",
                   "is one of", "give ")),
    ("FEATURE_NULL", ("failed (none)", "returned none", "made no ")),
    ("SELECTION_FAILED", ("could not select", "no segment", "no face", "no edge", "no feature '")),
    ("NO_DOCUMENT", ("no active document", "is not an assembly", "is not a part", "open an assembly",
                     "call 'new_part'")),
    ("UNSUPPORTED", ("not supported", "only works on windows")),
)


def classify_error(text) -> str:
    """A coarse class for an error text, so failures can be counted by kind."""
    low = str(text or "").lower()
    for name, needles in _ERROR_CLASSES:
        if any(n in low for n in needles):
            return name
    return "OTHER"


def _brief(value, depth: int = 0):
    """An argument small enough for a log line."""
    if isinstance(value, str):
        return value if len(value) <= 200 else value[:200] + f"...<{len(value)} chars>"
    if isinstance(value, (list, tuple)):
        if depth > 2:
            return f"<list of {len(value)}>"
        head = [_brief(v, depth + 1) for v in value[:12]]
        return head + [f"...<{len(value)} items>"] if len(value) > 12 else head
    if isinstance(value, dict):
        if depth > 2:
            return f"<dict of {len(value)}>"
        return {str(k): _brief(v, depth + 1) for k, v in list(value.items())[:20]}
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return repr(value)[:80]


def brief_args(fn, args, kwargs) -> dict:
    """The call's arguments by parameter name, shortened; {} when they cannot be named."""
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
        named = dict(bound.arguments)
    except (TypeError, ValueError):
        named = {f"arg{i}": a for i, a in enumerate(args)}
        named.update(kwargs)
    return {k: _brief(v) for k, v in named.items() if v is not None}


def stamp(result, call_id: str):
    """Put the call id in a tool's result, where the agent reads it."""
    if isinstance(result, dict) and "call_id" not in result:
        result["call_id"] = call_id
    return result


def log_call(tool: str, result, ms: float, call_id: str | None = None, args: dict | None = None,
             extra: dict | None = None) -> None:
    """One line per tool call in telemetry.jsonl. Never raises: telemetry must not break a tool."""
    try:
        ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
        entry = {"v": SCHEMA, "t": datetime.datetime.now().isoformat(timespec="seconds"), "session": SESSION,
                 "call_id": call_id, "tool": tool, "ok": ok, "ms": round(ms, 1)}
        if tool in ESCAPE_HATCHES:
            entry["escape"] = True
        if args:
            entry["args"] = args
        if not ok and isinstance(result, dict):
            error = str(result.get("error", ""))
            entry["error"] = error[:300]
            entry["error_class"] = classify_error(error)
        try:
            entry["resp_chars"] = len(json.dumps(result, default=str))
        except (TypeError, ValueError):
            pass
        if extra:
            entry.update(extra)
        _append(telemetry_path(), entry)
    except Exception:  # noqa: BLE001
        pass


def find_call(call_id: str):
    """The newest telemetry line with this call id, or None."""
    for entry in reversed(_read(telemetry_path(), 5000)):
        if entry.get("call_id") == call_id:
            return entry
    return None


def save_script(code: str) -> dict:
    """Keep an escape-hatch script: it is the prototype of the tool that is missing."""
    sha = hashlib.sha256(code.encode("utf-8", "replace")).hexdigest()[:12]
    try:
        path = os.path.join(research_dir("scripts"), sha + ".py")
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(code)
        return {"script_sha": sha, "script_file": path}
    except OSError:
        return {"script_sha": sha}


# --- observations --------------------------------------------------------------

_NOISE = (
    (re.compile(r"[A-Za-z]:\\[^\s'\"]+"), "<path>"),
    (re.compile(r"'[^']*'|\"[^\"]*\""), "<name>"),
    (re.compile(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?"), "<n>"),
    (re.compile(r"\s+"), " "),
)


def fingerprint(tool, category: str, text) -> str:
    """The same problem gives the same key: names, numbers and paths are taken out of the text,
    so 'Could not select Line1.' and 'Could not select Line7.' count as one."""
    norm = str(text or "").lower()
    for pattern, repl in _NOISE:
        norm = pattern.sub(repl, norm)
    key = f"{tool or '-'}|{category}|{norm.strip()[:160]}"
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


def _pick(value, allowed, what):
    """(canonical value, error text or None): accepts any letter case."""
    for a in allowed:
        if str(value).strip().lower() == a.lower():
            return a, None
    return None, f"{what} is one of {', '.join(allowed)} (got {value!r})."


def record_observation(category: str = "", observed: str = "", severity: str = "S3", tool: str | None = None,
                       call_ref: str | None = None, part: str | None = None, capability: str | None = None,
                       fault: str = "unknown", confidence: str = "med", kind: str = "obs",
                       details: dict | None = None, script: str | None = None) -> dict:
    """Validate and append one research record; see the record_observation tool."""
    details = dict(details or {})
    kind, err = _pick(kind, KINDS, "kind")
    if err:
        return {"ok": False, "error": err}
    now = datetime.datetime.now()
    entry = {"schema": str(SCHEMA), "type": kind, "id": f"{now:%Y%m%d-%H%M%S}-{next(_counter):03d}",
             "ts": now.isoformat(timespec="seconds"), "session": SESSION, "env": dict(_env)}
    warnings = []

    if kind != "obs":  # a session-start or per-feature line: free fields
        if part:
            entry["part"] = part
        if observed:
            entry["note"] = observed
        entry.update(details)
        _append(observations_path(), entry)
        return {"ok": True, "id": entry["id"], "type": kind, "file": observations_path()}

    category, err = _pick(str(category).replace("_", "-"), CATEGORIES, "category")
    for value, allowed, what, name in ((severity, SEVERITIES, "severity", "severity"),
                                       (fault, FAULTS, "fault", "fault"),
                                       (confidence, CONFIDENCES, "confidence", "confidence")):
        picked, e = _pick(value, allowed, what)
        err = err or e
        entry[name] = picked
    if not err and not str(observed).strip():
        err = "observed is empty: say what happened, facts only (error text, values, counts)."
    if err:
        return {"ok": False, "error": err}

    entry.update({"category": category, "tool": tool, "part": part, "capability": capability,
                  "call_ref": call_ref, "observed": str(observed).strip()})
    call = find_call(call_ref) if call_ref else None
    if call:  # ground the record in what the server itself logged
        entry["call"] = {k: call.get(k) for k in ("t", "tool", "ok", "ms", "args", "error", "error_class",
                                                  "script_sha") if call.get(k) is not None}
        entry["tool"] = tool or call.get("tool")
        if call.get("error") and not details.get("error_text"):
            details["error_text"] = call["error"]
    elif call_ref and str(call_ref).startswith("c-"):
        warnings.append(f"no telemetry line has call_id {call_ref!r}; check it against the tool result.")
    if category in _NEEDS_EVIDENCE and not call and not details.get("error_text") \
            and not (details.get("expected") and details.get("actual")):
        warnings.append(f"{category} records need evidence: pass call_ref (the result's call_id), or "
                        "details.error_text, or details.expected and details.actual.")
    if category == "REPEAT" and not details.get("sequence"):
        warnings.append("REPEAT records need details.sequence (the tool calls), varying_inputs and invariants.")
    if category in ("NO-API", "WISH") and not details.get("wished_signature"):
        warnings.append("add details.wished_signature: the name, parameters (types, units) and returns of "
                        "the tool that should exist.")
    if script:
        details.update(save_script(script))
    entry.update(details)
    entry.setdefault("export_ok", True)
    entry["fingerprint"] = fingerprint(entry["tool"], category, details.get("error_text") or entry["observed"])
    seen = sum(1 for o in _read(observations_path()) if o.get("fingerprint") == entry["fingerprint"])
    entry["count"] = seen + 1
    _append(observations_path(), entry)
    out = {"ok": True, "id": entry["id"], "fingerprint": entry["fingerprint"], "seen": entry["count"],
           "file": observations_path()}
    if call:
        out["matched_call"] = entry["call"]
    if warnings:
        out["warnings"] = warnings
    return out


def observations_summary(last: int = 2000) -> dict:
    """Observations grouped by problem and ranked: count x severity x workaround cost."""
    rows = [o for o in _read(observations_path(), last) if o.get("type", "obs") == "obs"]
    by_category, groups = {}, {}
    for o in rows:
        by_category[o.get("category", "?")] = by_category.get(o.get("category", "?"), 0) + 1
        g = groups.setdefault(o.get("fingerprint") or o.get("id"), {
            "fingerprint": o.get("fingerprint"), "category": o.get("category"), "tool": o.get("tool"),
            "severity": o.get("severity", "S4"), "count": 0, "extra_calls": 0, "minutes": 0.0})
        g["count"] += 1
        g["observed"] = o.get("observed", "")[:200]
        g["proposal"] = (o.get("proposal") or "")[:200] or g.get("proposal")
        g["last_id"] = o.get("id")
        if _SEVERITY_WEIGHT.get(o.get("severity"), 0) > _SEVERITY_WEIGHT.get(g["severity"], 0):
            g["severity"] = o.get("severity")
        work = o.get("workaround") if isinstance(o.get("workaround"), dict) else {}
        try:
            g["extra_calls"] += float(work.get("extra_calls") or 0)
            g["minutes"] += float(work.get("minutes") or 0)
        except (TypeError, ValueError):
            pass
    for g in groups.values():
        g["score"] = round(g["count"] * _SEVERITY_WEIGHT.get(g["severity"], 1)
                           * (1 + g["extra_calls"] / 5.0 / g["count"] + g["minutes"] / 10.0 / g["count"]), 1)
    ranked = sorted(groups.values(), key=lambda g: -g["score"])
    return {"observations": len(rows), "by_category": by_category, "top": ranked[:15],
            "file": observations_path() if rows else None}


# --- summary -------------------------------------------------------------------

def summary(last: int = 1000) -> dict:
    """Per-tool calls, failures and time, plus the figures that show where the tooling is weak."""
    lines = _read(telemetry_path(), last)
    if not lines:
        return {"ok": True, "calls": 0, "session": SESSION, "research": observations_summary()}
    stats, classes = {}, {}
    failed = escape = old = 0
    lost_ms = 0.0
    for e in lines:
        name = e.get("tool", "?")
        s = stats.setdefault(name, {"calls": 0, "failed": 0, "ms": 0.0, "last_error": None, "classes": {}})
        s["calls"] += 1
        s["ms"] += e.get("ms", 0) or 0
        old += "v" not in e
        escape += name in ESCAPE_HATCHES
        if not e.get("ok", True):
            failed += 1
            s["failed"] += 1
            s["last_error"] = e.get("error")
            cls = e.get("error_class") or classify_error(e.get("error"))
            s["classes"][cls] = s["classes"].get(cls, 0) + 1
            classes[cls] = classes.get(cls, 0) + 1
            if cls == "TIMEOUT":
                lost_ms += e.get("ms", 0) or 0
    rows = []
    for name, s in stats.items():
        row = {"tool": name, "calls": s["calls"], "failed": s["failed"],
               "avg_ms": round(s["ms"] / s["calls"], 1), "last_error": s["last_error"]}
        if s["classes"]:
            row["error_classes"] = s["classes"]
        rows.append(row)
    rows.sort(key=lambda r: (-r["failed"], -r["calls"]))
    out = {"ok": True, "calls": len(lines), "failed": failed, "session": SESSION,
           "error_classes": dict(sorted(classes.items(), key=lambda kv: -kv[1])),
           "seconds_lost_to_timeouts": round(lost_ms / 1000.0, 1),
           "escape_hatch_calls": escape, "escape_hatch_rate": round(escape / len(lines), 3),
           "tools": rows, "file": telemetry_path()}
    if _tool_names:
        unused = sorted(_tool_names - set(stats))
        out["never_used"] = {"count": len(unused), "tools": unused}
    if old:
        out["note"] = (f"{old} of these lines were written before 0.21.4: there each Techne tool call was "
                       "logged twice (halve those counts) and run_api_script was not logged at all.")
    out["research"] = observations_summary()
    return out
