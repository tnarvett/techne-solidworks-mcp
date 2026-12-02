"""0.22.0: the panel link (pause, stop, approvals, questions) and step records."""
import json, os, sys, threading, time  # noqa: E401

sys.path.insert(0, os.path.dirname(__file__))
import test_research  # noqa: E402,F401  - Windows stand-ins

import pytest  # noqa: E402
from solidworks_mcp import panel, telemetry  # noqa: E402
from solidworks_mcp import session as session_mod  # noqa: E402


@pytest.fixture
def box(tmp_path, monkeypatch):
    monkeypatch.setenv("TECHNE_PANEL_DIR", str(tmp_path))
    return tmp_path


def _present(box):
    (box / "presence.json").write_text(json.dumps({"panel": "test", "t": time.time()}))


def test_no_panel_means_everything_runs_as_before(box):
    assert not panel.present()
    assert panel.gate("add_box") is None
    assert panel.approve("delete_feature", {"name": "Boss"}) is None
    assert panel.ask("Which face?")["answered"] is False
    assert panel.show("Plan")["shown"] is False


def test_stop_refuses_at_once_and_read_tools_still_run(box):
    panel.set_hold("stop")
    out = panel.gate("add_box")
    assert out["ok"] is False and out["stopped"]
    assert panel.gate("get_status") is None


def test_pause_waits_then_goes_on_resume(box):
    panel.set_hold("pause")
    t = {"now": 0.0}
    calls = []

    def wait(s):
        calls.append(s)
        t["now"] += s
        if len(calls) == 3:
            panel.set_hold("run")
    assert panel.gate("add_box", wait=wait, clock=lambda: t["now"]) is None
    assert len(calls) == 3


def test_pause_gives_up_after_ten_minutes(box):
    panel.set_hold("pause")
    t = {"now": 0.0}

    def wait(s):
        t["now"] += 60
    out = panel.gate("add_box", wait=wait, clock=lambda: t["now"])
    assert out["paused"] and "10 minutes" in out["error"]


def _answer_soon(box, answer, pick=None):
    def go():
        for _ in range(200):
            items = list((box / "out").glob("*.json")) if (box / "out").exists() else []
            if items:
                item = json.loads(items[0].read_text())
                data = {"id": item["id"], "answer": answer, "t": time.time()}
                if pick:
                    data["pick"] = pick
                (box / "in").mkdir(exist_ok=True)
                (box / "in" / f"{item['id']}.json").write_text(json.dumps(data))
                return
            time.sleep(0.02)
    th = threading.Thread(target=go)
    th.start()
    return th


def test_a_question_gets_the_panel_answer_and_the_pick(box):
    _present(box)
    th = _answer_soon(box, "Engine side", {"type": "face", "spec": {"face_at": [0, 0, 5]}})
    out = panel.ask("Which face gets the groove?", ["Engine side", "Throttle side"], "face", timeout_s=5)
    th.join()
    assert out["answered"] and out["answer"] == "Engine side"
    assert out["picked"]["spec"] == {"face_at": [0, 0, 5]}
    assert not list((box / "out").glob("*.json"))  # the question is withdrawn once answered


def test_destructive_tools_need_the_ok_and_a_no_refuses(box):
    _present(box)
    th = _answer_soon(box, "deny")
    out = panel.approve("delete_feature", {"name": "Boss"}, timeout_s=5)
    th.join()
    assert out["declined"] and "declined" in out["error"]
    th = _answer_soon(box, "allow")
    assert panel.approve("delete_feature", {"name": "Boss"}, timeout_s=5) is None
    th.join()
    assert panel.approve("add_box", {}) is None  # not destructive: never asks


def test_step_sentences():
    assert telemetry.say("add_box", {"width_mm": 40, "height_mm": 20, "depth_mm": 10}) == "Made a block 40 × 20 × 10 mm"
    assert telemetry.say("rename_feature", {"name": "A", "new_name": "B"}) == "Renamed A to B"
    assert telemetry.say("set_material", {}, ok=False) == "Set the material to (failed)"
    assert telemetry.say("some_new_tool") == "Some new tool"


def test_step_changes_match_features_by_id():
    s = session_mod.SolidWorksSession.__new__(session_mod.SolidWorksSession)
    before = {"doc": "P", "feats": [(1, "Sketch1", "ProfileFeature"), (2, "Boss-Extrude1", "Extrusion")], "eqs": []}
    after = {"doc": "P", "feats": [(1, "SK_Flange", "ProfileFeature"), (2, "Boss-Extrude1", "Extrusion"),
                                   (3, "Fillet1", "Fillet")], "eqs": ['"T" = 5']}
    s._step_snapshot = lambda: after
    ch = s._step_changes(before)
    assert ch["added"] == [{"id": 3, "name": "Fillet1", "type": "Fillet"}]
    assert ch["renamed"] == [{"id": 1, "from": "Sketch1", "to": "SK_Flange"}]
    assert ch["equations_before"] == [] and ch["equations_after"] == ['"T" = 5']
    s._step_snapshot = lambda: dict(before)
    assert s._step_changes(before) is None


def test_a_call_the_person_asked_for_is_not_held(box, monkeypatch):
    _present(box)
    panel.set_hold("stop")
    monkeypatch.setattr(panel, "BY_PERSON", True)
    assert panel.gate("undo_steps") is None
    assert panel.approve("undo_steps", {"count": 1}) is None
    assert not os.listdir(os.path.join(str(box), "out")) if os.path.isdir(os.path.join(str(box), "out")) else True


def test_undo_only_sees_this_solidworks_process(monkeypatch):
    from types import SimpleNamespace
    from solidworks_mcp import ext_people
    p = ext_people.People.__new__(ext_people.People)
    p.s = SimpleNamespace(_ensure=lambda: SimpleNamespace(GetProcessID=lambda: 200))
    lines = [
        {"call_id": "old", "tool": "add_box", "ok": True, "changes": {"doc": "Part1", "pid": 100, "added": [{"id": 3}]}},
        {"call_id": "a", "tool": "add_box", "ok": True, "changes": {"doc": "Part1", "pid": 200, "added": [{"id": 3}]}},
        {"call_id": "b", "tool": "add_hole", "ok": True, "changes": {"doc": "Part1", "pid": 200, "added": [{"id": 5}]}},
        {"call_id": "d", "tool": "delete_feature", "ok": True,
         "changes": {"doc": "Part1", "pid": 200, "removed": [{"id": 3}]}},
        {"call_id": "u", "tool": "undo_steps", "ok": True, "undid": ["b"],
         "changes": {"doc": "Part1", "pid": 200, "removed": [{"id": 5}]}},
    ]
    monkeypatch.setattr(ext_people.telemetry, "_read", lambda path, n: lines)
    assert [e["call_id"] for e in p._steps("Part1")] == ["a"]


def test_progress_is_written_only_with_a_panel_open_and_cleared_after(box, monkeypatch):
    monkeypatch.setattr(panel, "_progress", {"last": 0.0, "wrote": False})
    panel.progress("check_part", 0, 8, "Rebuilding")
    assert not (box / "progress.json").exists()
    _present(box)
    panel.progress("check_part", 0, 8, "Rebuilding")
    data = json.loads((box / "progress.json").read_text())
    assert (data["tool"], data["done"], data["total"], data["say"]) == ("check_part", 0, 8, "Rebuilding")
    panel.progress("check_part", 1, 8, "Sketches")  # within 0.2 s: skipped
    assert json.loads((box / "progress.json").read_text())["done"] == 0
    panel.progress("check_part", 8, 8, "Done")  # the last one always lands
    assert json.loads((box / "progress.json").read_text())["done"] == 8
    panel.clear_progress()
    assert not (box / "progress.json").exists()
    panel.clear_progress()  # nothing written since: nothing to do


def test_a_call_clears_its_progress_when_it_ends_also_when_it_fails(monkeypatch):
    import asyncio
    from solidworks_mcp import server
    cleared = []
    monkeypatch.setattr(panel, "clear_progress", lambda: cleared.append(True))

    async def fails(name, arguments, *a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(server, "_call_tool", fails)
    with pytest.raises(RuntimeError):
        asyncio.run(server._call_tool_noting_arguments("check_part", {}))
    assert cleared == [True]


# --- 0.24.0: full auto, the run a call belongs to, Save As, steps kept in the part -----------

def _present_auto(box):
    (box / "presence.json").write_text(json.dumps({"panel": "test", "t": time.time(), "auto": True}))


def test_full_auto_answers_at_once_and_asks_for_no_ok(box):
    _present_auto(box)
    assert panel.auto()
    out = panel.ask("Which face gets the groove?", ["Engine side", "Throttle side"], timeout_s=5)
    assert out["answered"] is False and out["auto"] is True and "Full auto" in out["note"]
    assert panel.approve("delete_feature", {"name": "Boss"}, timeout_s=5) is None
    assert not (box / "out").exists() or not list((box / "out").glob("*.json"))  # nothing posted
    panel.set_hold("stop")
    assert panel.gate("add_box")["stopped"]  # Stop still stops


def test_each_call_is_filed_under_its_run(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.jsonl"
    monkeypatch.setattr(telemetry, "telemetry_path", lambda: str(path))
    monkeypatch.setenv("TECHNE_RUN", "r-20261202-1450-ab12")
    telemetry.log_call("add_box", {"ok": True}, 5.0, "c-1", {})
    monkeypatch.setenv("TECHNE_RUN", "bad id; rm")
    telemetry.log_call("add_box", {"ok": True}, 5.0, "c-2", {})
    monkeypatch.delenv("TECHNE_RUN")
    telemetry.log_call("add_box", {"ok": True}, 5.0, "c-3", {})
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    assert [x.get("run") for x in lines] == ["r-20261202-1450-ab12", None, None]


def test_a_save_as_is_recorded_with_both_titles():
    from types import SimpleNamespace
    s = session_mod.SolidWorksSession.__new__(session_mod.SolidWorksSession)
    s._sw = SimpleNamespace(GetProcessID=lambda: 200)
    doc = SimpleNamespace(title="Part2")
    doc.GetTitle = lambda: doc.title
    assert s._retitled(doc, "Part2") is None
    doc.title = "shishi_odoshi.SLDPRT"
    assert s._retitled(doc, "Part2") == {"from": "Part2", "to": "shishi_odoshi.SLDPRT", "pid": 200}
    assert s._retitled(None, "Part2") is None


def _people(pid=200):
    from types import SimpleNamespace
    from solidworks_mcp import ext_people
    p = ext_people.People.__new__(ext_people.People)
    p.s = SimpleNamespace(_ensure=lambda: SimpleNamespace(GetProcessID=lambda: pid))
    return p, ext_people


def test_undo_follows_the_part_through_a_save_as(monkeypatch):
    p, ext_people = _people()
    lines = [
        {"t": "2026-12-02T14:51:19", "call_id": "a", "tool": "add_box", "ok": True,
         "changes": {"doc": "Part2", "pid": 200, "added": [{"id": 3, "type": "Extrusion"}]}},
        {"t": "2026-12-02T14:52:31", "call_id": "s", "tool": "save_part", "ok": True, "doc": "shishi.SLDPRT",
         "retitled": {"from": "Part2", "to": "shishi.SLDPRT", "pid": 200}},
        {"t": "2026-12-02T14:53:00", "call_id": "b", "tool": "add_fillet", "ok": True,
         "changes": {"doc": "shishi.SLDPRT", "pid": 200, "added": [{"id": 9, "type": "Fillet"}]}},
        {"t": "2026-12-02T14:54:00", "call_id": "x", "tool": "add_box", "ok": True,  # another Part2, before a restart
         "changes": {"doc": "Part2", "pid": 100, "added": [{"id": 3, "type": "Extrusion"}]}},
    ]
    monkeypatch.setattr(ext_people.telemetry, "_read", lambda path, n: lines)
    assert [e["call_id"] for e in p._steps("shishi.SLDPRT")] == ["b", "a"]


def test_steps_kept_in_the_part_count_once_and_in_time_order(monkeypatch):
    p, ext_people = _people()
    lines = [
        {"t": "2026-12-02T15:00:00", "call_id": "now", "tool": "add_hole", "ok": True,
         "changes": {"doc": "plate.SLDPRT", "pid": 200, "added": [{"id": 20, "type": "Cut"}]}},
    ]
    saved = [
        {"t": "2026-11-30T10:00:00", "call_id": "old1", "tool": "add_box", "ok": True,
         "changes": {"doc": "Part1", "pid": 7, "added": [{"id": 3, "type": "Extrusion"}]}},
        {"t": "2026-11-30T10:05:00", "call_id": "old2", "tool": "add_fillet", "ok": True,
         "changes": {"doc": "plate.SLDPRT", "pid": 7, "added": [{"id": 8, "type": "Fillet"}]}},
        {"t": "2026-11-30T10:06:00", "call_id": "old3", "tool": "add_chamfer", "ok": True,
         "changes": {"doc": "plate.SLDPRT", "pid": 7, "added": [{"id": 9, "type": "Chamfer"}]}},
        {"t": "2026-11-30T10:07:00", "call_id": "u", "tool": "undo_steps", "ok": True, "undid": ["old3"]},
        {"t": "2026-12-02T15:00:00", "call_id": "now", "tool": "add_hole", "ok": True,  # saved again: once
         "changes": {"doc": "plate.SLDPRT", "pid": 200, "added": [{"id": 20, "type": "Cut"}]}},
        "not a record",
    ]
    monkeypatch.setattr(ext_people.telemetry, "_read", lambda path, n: lines)
    assert [e["call_id"] for e in p._steps("plate.SLDPRT", saved)] == ["now", "old2", "old1"]


def test_an_id_that_now_names_another_kind_of_feature_is_left_alone():
    from types import SimpleNamespace
    p, ext_people = _people()
    deleted, feats = [], []

    def feat(fid, name, kind):
        f = SimpleNamespace(Name=name)
        f.GetID = lambda: fid
        f.GetTypeName2 = lambda: kind
        f.Select2 = lambda append, mark: (deleted.append(name) or True)
        return f
    feats += [feat(3, "Boss", "Extrusion"), feat(8, "Sketch7", "ProfileFeature")]
    p.s._history = lambda: feats
    p.core = SimpleNamespace(mod=SimpleNamespace(IModelDocExtension=lambda o: o))
    model = SimpleNamespace(Extension=SimpleNamespace(DeleteSelection2=lambda o: True),
                            ClearSelection2=lambda a: None, ForceRebuild3=lambda a: None)
    steps = [{"call_id": "old2", "say": "Rounded the edges",
              "changes": {"added": [{"id": 8, "name": "Fillet1", "type": "Fillet"}]}},
             {"call_id": "old1", "say": "Made a block", "changes": {"added": [{"id": 3, "name": "Boss", "type": "Extrusion"}]}}]
    out = p._reverse(model, steps)
    assert deleted == ["Boss"]
    assert any("Sketch7" in n for n in out["notes"])
    assert out["undid"] == ["old2", "old1"]
