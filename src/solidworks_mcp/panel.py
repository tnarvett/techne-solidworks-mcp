"""The panel link (0.22.0): how a person watching SolidWorks talks back to these tools.

A panel is anything that shows a person what the tools are doing and lets them answer: a task
pane inside SolidWorks, a window beside it, a phone. This module never assumes one exists. It
is a mailbox of small JSON files in %LOCALAPPDATA%\\Techne\\panel:

  presence.json   written by a panel every few seconds while it is open: {"panel": "...", "t": epoch}
                  (0.24.0: "auto": true while the person has full auto on: nothing waits for them)
  hold.json       written by a panel: {"state": "run" | "pause" | "stop", "t": epoch, "note": "..."}
  out/<id>.json   written here: a question or a note for the person
                  {"id", "kind": "ask" | "approve" | "show", "t", "expires", ...}
  in/<id>.json    written by the panel: the person's answer {"id", "answer": ..., "t"}
  progress.json   written here while a long tool works through its parts (0.23.0):
                  {"tool", "done", "total", "say", "t", "pid"}; removed when the call ends

Rules, the same as HQ's terminal bridge: files are written under another name and renamed, so a
reader never sees half a file; anything older than its expiry is ignored; nothing over 64 KB is
read. With no panel present every function answers at once, so the tools behave exactly as
before. Docs/panel-link.md describes the format for anyone building their own panel.
"""

import json
import os
import time
import uuid

PRESENT_FOR_S = 20.0      # a panel that has not written presence.json for this long is gone
MAX_FILE = 64 * 1024
PAUSE_LIMIT_S = 600.0     # a paused call gives up after ten minutes and says so

# Tools that only read or record, which run while paused or stopped.
UNGATED = {"get_status", "record_observation", "telemetry_summary", "job_status", "get_selection",
           "ask_user", "show_user", "solidworks_session", "api_lookup"}

# Tools that throw work away. With a panel open, the person approves each one first.
DESTRUCTIVE = {"delete_feature", "delete_component", "delete_mate", "delete_equation",
               "restore_checkpoint", "undo_steps", "undo_to"}


def folder(*parts) -> str:
    base = os.environ.get("TECHNE_PANEL_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "Techne", "panel")
    path = os.path.join(base, *parts)
    os.makedirs(path, exist_ok=True)
    return path


def _read(path: str):
    try:
        if os.path.getsize(path) > MAX_FILE:
            return None
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write(path: str, data: dict) -> None:
    tmp = f"{path}.{uuid.uuid4().hex[:6]}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, default=str)
    os.replace(tmp, path)


def _presence():
    """presence.json when a panel wrote it in the last 20 s, else None."""
    data = _read(os.path.join(folder(), "presence.json"))
    try:
        return data if data and time.time() - float(data.get("t", 0)) < PRESENT_FOR_S else None
    except (TypeError, ValueError):
        return None


def present() -> bool:
    """True while a panel is open (it wrote presence.json in the last 20 s)."""
    return _presence() is not None


AUTO_NOTE = ("Full auto is on in the panel: the person asked you to work through the whole job without "
             "stopping for them. Make the most reasonable choice yourself, say which one you made, and go on.")


def auto() -> bool:
    """True while a panel is open with full auto on (0.24.0): the person asked Claude to work through
    without stopping, so questions answer at once with AUTO_NOTE and nothing waits for an OK."""
    here = _presence()
    return bool(here and here.get("auto") is True)


def hold_state() -> str:
    """'run', 'pause' or 'stop'. 'run' when no panel has said otherwise."""
    data = _read(os.path.join(folder(), "hold.json")) or {}
    state = str(data.get("state", "run")).lower()
    return state if state in ("run", "pause", "stop") else "run"


def set_hold(state: str, note: str = "", by: str = "tools") -> dict:
    data = {"state": state, "t": time.time(), "note": note, "by": by}
    _write(os.path.join(folder(), "hold.json"), data)
    return data


# True for a call a person asked for directly (a panel button, `solidworks-mcp call --by-person`):
# it is not held by Pause or Stop and needs no OK, because the person is the one asking.
BY_PERSON = False


def gate(tool: str, wait=time.sleep, clock=time.monotonic):
    """None when `tool` may run now; otherwise the result dict to return instead.

    Stop refuses at once (until the person resumes or sends their next message, which sets
    'run'). Pause waits, then refuses after ten minutes. Read-only tools are never held.
    """
    if tool in UNGATED or BY_PERSON:
        return None
    state = hold_state()
    if state == "run":
        return None
    if state == "stop":
        return {"ok": False, "stopped": True,
                "error": "Stopped from the panel. The person pressed Stop: don't call more SolidWorks tools "
                         "until they write to you again; tell them where you got to."}
    end = clock() + PAUSE_LIMIT_S
    while clock() < end:
        wait(0.5)
        state = hold_state()
        if state == "run":
            return None
        if state == "stop":
            return gate(tool, wait, clock)
    return {"ok": False, "paused": True,
            "error": "Paused from the panel for 10 minutes and not resumed. Ask the person whether to go on."}


def post(kind: str, payload: dict, expires_s: float = 300.0) -> str:
    """Put a question or note in the panel's mailbox; returns its id."""
    item_id = f"{kind}-{time.strftime('%H%M%S')}-{uuid.uuid4().hex[:6]}"
    now = time.time()
    data = {"id": item_id, "kind": kind, "t": now, "expires": now + expires_s}
    data.update(payload)
    _write(os.path.join(folder("out"), f"{item_id}.json"), data)
    return item_id


def wait_answer(item_id: str, timeout_s: float, wait=time.sleep, clock=time.monotonic):
    """The panel's answer to `item_id` (a dict), or None after `timeout_s`. The question is
    withdrawn either way."""
    answer_path = os.path.join(folder("in"), f"{item_id}.json")
    end = clock() + timeout_s
    try:
        while clock() < end:
            data = _read(answer_path)
            if data is not None:
                return data
            if hold_state() == "stop":
                return {"answer": None, "stopped": True}
            wait(0.25)
        return None
    finally:
        for path in (answer_path, os.path.join(folder("out"), f"{item_id}.json")):
            try:
                os.remove(path)
            except OSError:
                pass


def ask(question: str, choices=None, pick=None, timeout_s: float = 300.0, context: dict | None = None) -> dict:
    """Ask the person in the panel and wait. With no panel open, says so at once."""
    here = _presence()
    if here is None:
        return {"ok": True, "answered": False, "panel": False,
                "note": "No panel is open, so nobody saw this. Ask the person in the chat instead."}
    if here.get("auto") is True:
        return {"ok": True, "answered": False, "panel": True, "auto": True, "note": AUTO_NOTE}
    if here.get("asks") is False:
        return {"ok": True, "answered": False, "panel": True,
                "note": "The person turned off questions in the panel. Ask in the chat instead."}
    payload = {"question": question, "choices": list(choices or []), "pick": pick}
    if context:
        payload["context"] = context
    item_id = post("ask", payload, timeout_s)
    data = wait_answer(item_id, timeout_s)
    if data is None:
        return {"ok": True, "answered": False, "panel": True, "note": f"No answer in the panel within {int(timeout_s)} s."}
    if data.get("stopped"):
        return {"ok": False, "stopped": True, "error": "Stopped from the panel while waiting for an answer."}
    out = {"ok": True, "answered": True, "panel": True, "answer": data.get("answer")}
    if data.get("pick") is not None:
        out["picked"] = data["pick"]
    return out


def approve(tool: str, args: dict, timeout_s: float = 300.0):
    """None when `tool` may go ahead; otherwise the refusal to return. Asks only with a panel open."""
    if BY_PERSON or tool not in DESTRUCTIVE:
        return None
    here = _presence()
    if here is None or here.get("auto") is True:  # no panel, or the person chose full auto
        return None
    item_id = post("approve", {"tool": tool, "args": args,
                               "question": f"Claude wants to run {tool}. Allow it?"}, timeout_s)
    data = wait_answer(item_id, timeout_s)
    if data is None:
        return {"ok": False, "declined": True, "error": f"{tool} needs the person's OK in the panel and got no answer."}
    if data.get("stopped"):
        return {"ok": False, "stopped": True, "error": "Stopped from the panel."}
    answer = data.get("answer")
    if answer is True or str(answer).lower() in ("allow", "yes", "ok", "true"):
        return None
    return {"ok": False, "declined": True,
            "error": f"The person declined {tool} in the panel." + (f" They said: {data['note']}" if data.get("note") else "")}


def show(title: str, text: str = "", items=None) -> dict:
    """A note in the panel. Does not wait."""
    if not present():
        return {"ok": True, "shown": False, "panel": False, "note": "No panel is open; nothing was shown."}
    item_id = post("show", {"title": title, "text": text, "items": list(items or [])}, 600.0)
    return {"ok": True, "shown": True, "panel": True, "id": item_id}


# --- progress (0.23.0) ---------------------------------------------------------------------
_progress = {"last": 0.0, "wrote": False}


def progress(tool: str, done: int, total: int, say: str = "") -> None:
    """How far a long tool is, for a panel's progress bar: progress.json. Written at most five
    times a second (the first and last always), and only while a panel is open."""
    now = time.time()
    if 0 < done < total and now - _progress["last"] < 0.2:
        return
    if not present():
        return
    _progress["last"] = now
    try:
        _write(os.path.join(folder(), "progress.json"),
               {"tool": tool, "done": max(0, int(done)), "total": max(1, int(total)), "say": str(say)[:200],
                "t": now, "pid": os.getpid()})
        _progress["wrote"] = True
    except OSError:
        pass


def clear_progress() -> None:
    """When a call ends: removes progress.json if this process wrote one."""
    if not _progress["wrote"]:
        return
    _progress["wrote"] = False
    try:
        os.remove(os.path.join(folder(), "progress.json"))
    except OSError:
        pass
