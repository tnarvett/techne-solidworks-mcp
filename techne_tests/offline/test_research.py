"""0.21.4: call ids, the research log, escape-hatch logging, timeout diagnosis, argument shapes.

Runs without Windows or SolidWorks: the Windows modules are stand-ins and the session is a fake.
"""
import asyncio, json, os, sys, time, types  # noqa: E401

import mcp.server.fastmcp  # noqa: F401 - fully imported before sys.platform is faked
import pytest


def _stub():
    for name in ("pythoncom", "pywintypes", "win32com", "win32com.client", "win32com.client.gencache",
                 "win32com.client.dynamic", "win32gui", "win32con", "win32api", "win32process"):
        sys.modules.setdefault(name, types.ModuleType(name))
    w = sys.modules["win32com.client"]
    sys.modules["win32com"].client = w
    w.gencache = sys.modules["win32com.client.gencache"]
    w.dynamic = sys.modules["win32com.client.dynamic"]
    for attr in ("VARIANT", "Dispatch", "GetActiveObject", "GetObject", "CastTo"):
        if not hasattr(w, attr):
            setattr(w, attr, lambda *a, **k: None)
    pc = sys.modules["pythoncom"]
    for a in ("VT_ARRAY", "VT_R8", "VT_DISPATCH", "VT_VARIANT", "VT_I4", "VT_BSTR", "VT_BOOL", "VT_BYREF", "VT_I2",
              "VT_UNKNOWN", "VT_EMPTY", "COINIT_APARTMENTTHREADED"):
        if not hasattr(pc, a):
            setattr(pc, a, 0)
    if not hasattr(pc, "com_error"):
        pc.com_error = Exception
    for f in ("PumpWaitingMessages", "CoInitializeEx", "CoInitialize", "CoUninitialize"):
        if not hasattr(pc, f):
            setattr(pc, f, lambda *a: None)
    if not hasattr(sys.modules["pywintypes"], "com_error"):
        sys.modules["pywintypes"].com_error = Exception


_stub()
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "src"))

from solidworks_mcp import telemetry, win_diag  # noqa: E402
from solidworks_mcp.com_worker import ComWorker  # noqa: E402
from solidworks_mcp.errors import SolidWorksError  # noqa: E402
from solidworks_mcp.ext_sketch import normalize_sketch_items  # noqa: E402


@pytest.fixture
def logs(tmp_path, monkeypatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "appdata"))
    monkeypatch.setenv("TECHNE_RESEARCH_DIR", str(tmp_path / "research"))
    return tmp_path


def _lines(path):
    return [json.loads(x) for x in open(path, encoding="utf-8")] if os.path.exists(path) else []


# --- telemetry -------------------------------------------------------------------

def test_a_call_line_carries_its_id_arguments_and_error_class(logs):
    telemetry.log_call("revolve", {"ok": False, "error": "Could not select Line1."}, 12.3, "c-1",
                       {"sketch": "Sketch2"})
    telemetry.log_call("run_api_script", {"ok": True}, 5.0, "c-2")
    a, b = _lines(telemetry.telemetry_path())
    assert a["call_id"] == "c-1" and a["args"] == {"sketch": "Sketch2"} and a["error_class"] == "SELECTION_FAILED"
    assert a["session"] == telemetry.SESSION and a["v"] == 2
    assert b["escape"] is True and "error" not in b


@pytest.mark.parametrize("text,cls", [
    ("SolidWorks did not respond within 120s. No dialog is open", "TIMEOUT"),
    ("SolidWorks COM error: The object invoked has disconnected from its clients.", "COM_DISCONNECTED"),
    ("SolidWorks COM error: The interface is unknown.", "INTERFACE_UNKNOWN"),
    ("AttributeError: 'str' object has no attribute 'get'", "ARG_SHAPE"),
    ("FeatureRevolve2 failed (None). Is the profile closed and valid?", "FEATURE_NULL"),
    ("No active document. Call 'new_part' or 'new_assembly' first.", "NO_DOCUMENT"),
    ("something else entirely", "OTHER"),
])
def test_errors_are_classed(text, cls):
    assert telemetry.classify_error(text) == cls


def test_long_arguments_are_shortened_and_named():
    def tool(code, points, name=None):
        pass
    args = telemetry.brief_args(tool, ("x" * 500, list(range(50))), {})
    assert len(args["code"]) < 260 and args["points"][-1] == "...<50 items>" and "name" not in args


def test_the_same_problem_gets_one_fingerprint():
    a = telemetry.fingerprint("revolve", "FAIL", "Could not select Line1.")
    assert a == telemetry.fingerprint("revolve", "FAIL", "Could not select Line7.")
    assert a != telemetry.fingerprint("revolve", "FAIL", "FeatureRevolve2 failed (None).")
    assert a != telemetry.fingerprint("sweep", "FAIL", "Could not select Line1.")


def test_an_observation_is_joined_to_its_call_and_counted(logs):
    telemetry.log_call("set_material", {"ok": True}, 40.0, "c-9", {"name": "PAHT-CF"})
    first = telemetry.record_observation("silent", "Returned ok; density still 1140 kg/m^3.", "S2",
                                         call_ref="c-9", part="oil pump cover", capability="feature",
                                         fault="tool", confidence="high",
                                         details={"expected": "1180", "actual": "1140",
                                                  "workaround": {"extra_calls": 5, "minutes": 10}})
    assert first["ok"] and first["seen"] == 1 and first["matched_call"]["tool"] == "set_material"
    assert "warnings" not in first
    again = telemetry.record_observation("SILENT", "Returned ok; density still 1140 kg/m^3.", "S2", call_ref="c-9")
    assert again["seen"] == 2 and again["fingerprint"] == first["fingerprint"]
    rows = _lines(telemetry.observations_path())
    assert rows[0]["category"] == "SILENT" and rows[0]["tool"] == "set_material" and rows[0]["export_ok"] is True
    top = telemetry.observations_summary()["top"][0]
    assert top["count"] == 2 and top["severity"] == "S2" and top["score"] > 2 * 4


def test_a_bad_category_is_refused_with_the_list(logs):
    out = telemetry.record_observation("BROKEN", "x")
    assert not out["ok"] and "FAIL" in out["error"] and "SILENT" in out["error"]
    assert not telemetry.record_observation("FAIL", "  ")["ok"]
    assert _lines(telemetry.observations_path()) == []


def test_a_record_without_evidence_is_kept_but_flagged(logs):
    out = telemetry.record_observation("FAIL", "sketching was awkward")
    assert out["ok"] and any("evidence" in w for w in out["warnings"])
    out = telemetry.record_observation("NO-API", "needed a script", script="result = 1\n")
    assert any("wished_signature" in w for w in out["warnings"])
    row = _lines(telemetry.observations_path())[-1]
    assert open(row["script_file"], encoding="utf-8").read() == "result = 1\n"


def test_session_and_episode_lines(logs):
    out = telemetry.record_observation(kind="episode", part="cover", details={"calls": 12, "failed": 1})
    assert out["ok"] and out["type"] == "episode"
    assert _lines(telemetry.observations_path())[0]["calls"] == 12
    assert telemetry.observations_summary()["observations"] == 0  # not counted as an observation


def test_summary_reports_the_new_figures_and_flags_old_lines(logs):
    with open(telemetry.telemetry_path(), "a", encoding="utf-8") as fh:  # a line from before 0.21.4
        fh.write(json.dumps({"t": "2026-11-24T10:00:00", "tool": "api_lookup", "ok": True, "ms": 5.0}) + "\n")
    telemetry.log_call("open_assembly", {"ok": False, "error": "SolidWorks did not respond within 120s."},
                       120000.0, "c-1")
    telemetry.log_call("call_api", {"ok": True}, 10.0, "c-2")
    telemetry.set_tool_names({"open_assembly", "call_api", "add_helix"})
    s = telemetry.summary()
    assert s["calls"] == 3 and s["failed"] == 1 and s["seconds_lost_to_timeouts"] == 120.0
    assert s["error_classes"] == {"TIMEOUT": 1} and s["escape_hatch_calls"] == 1
    assert "add_helix" in s["never_used"]["tools"] and "twice" in s["note"]
    assert s["tools"][0]["tool"] == "open_assembly" and s["tools"][0]["error_classes"] == {"TIMEOUT": 1}


def test_telemetry_never_raises(monkeypatch):
    monkeypatch.setattr(telemetry, "telemetry_path", lambda: "/nonexistent-dir/x/y.jsonl")
    telemetry.log_call("t", {"ok": True}, 1.0)  # must not raise


# --- sketch items -----------------------------------------------------------------

def test_bare_segment_names_are_accepted():
    assert normalize_sketch_items(["Line1", {"origin": True}]) == [{"segment": "Line1"}, {"origin": True}]
    assert normalize_sketch_items("Line1") == [{"segment": "Line1"}]
    assert normalize_sketch_items({"segment": "Arc2"}) == [{"segment": "Arc2"}]


def test_other_item_shapes_say_what_an_item_is():
    with pytest.raises(SolidWorksError, match="segment"):
        normalize_sketch_items([5])
    with pytest.raises(SolidWorksError, match="empty"):
        normalize_sketch_items([])


# --- COM worker --------------------------------------------------------------------

def test_win_diag_is_silent_off_windows(monkeypatch):
    assert win_diag.snapshot() == {} and win_diag.describe() == ""
    monkeypatch.setattr(sys, "platform", "win32")  # ctypes.windll is missing here: still no exception
    assert win_diag.snapshot() == {}


def test_win_diag_tells_a_dialog_from_a_busy_solidworks():
    assert "dialog is open" in win_diag.describe({"instances": 1, "pids": [1], "dialogs": ["Rebuild errors"]})
    busy = win_diag.describe({"instances": 1, "pids": [1], "dialogs": [], "main_title": "SW", "main_hung": True})
    assert "No dialog is open" in busy and "still working" in busy
    two = win_diag.describe({"instances": 2, "pids": [1, 2], "dialogs": [], "main_title": "SW", "main_hung": False})
    assert "2 SolidWorks processes" in two
    assert "No SolidWorks process" in win_diag.describe({"instances": 0, "pids": [], "dialogs": []})


def test_a_timeout_does_not_claim_a_dialog_and_later_calls_fail_fast():
    worker = ComWorker(call_timeout_s=0.3)
    release = []

    async def scenario():
        with pytest.raises(SolidWorksError) as slow:
            await worker.call(lambda: [time.sleep(0.05) for _ in iter(lambda: bool(release), True)], "open_assembly")
        assert "did not respond within" in str(slow.value) and "is probably open" not in str(slow.value)
        assert "not cancelled" in str(slow.value)
        assert worker.busy()["with"] == "open_assembly"
        await asyncio.sleep(0.2)
        started = time.perf_counter()
        with pytest.raises(SolidWorksError) as fast:
            await worker.call(lambda: 1, "list_documents")
        assert time.perf_counter() - started < 0.2, "the second call waited a full timeout again"
        assert "still busy with open_assembly" in str(fast.value) and "was not sent" in str(fast.value)
        release.append(True)
        await asyncio.sleep(0.3)
        assert worker.busy() is None
        assert await worker.call(lambda: 7, "get_status") == 7

    try:
        asyncio.run(scenario())
    finally:
        release.append(True)
        worker.shutdown()


# --- server wiring ------------------------------------------------------------------

class FakeSession:
    _quiet_depth = 0

    def run_guarded(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def run_automated(self, fn, *args, **kwargs):
        return fn(*args, **kwargs)

    def get_status(self):
        return {"ok": True, "connected": True, "revision": "34.5.2"}

    def get_mass_properties(self):
        return {"ok": True, "mass_properties": {}}


@pytest.fixture
def server(logs, monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    for k in [k for k in sys.modules if k == "solidworks_mcp.server"]:
        del sys.modules[k]
    import solidworks_mcp.server as srv
    monkeypatch.setattr(srv, "_session", FakeSession())
    monkeypatch.setattr(srv, "_COM_ERROR", type("com_error", (Exception,), {}))  # the stand-in is Exception itself
    yield srv
    srv._worker.shutdown()
    del sys.modules["solidworks_mcp.server"]


def _tool(srv, name):
    return srv.mcp._tool_manager.get_tool(name).fn


def test_every_result_has_a_call_id_and_one_log_line(server):
    def add_box(width_mm, height_mm, depth_mm, name="Block"):
        return {"ok": True, "feature": name}

    result = asyncio.run(server._call(add_box, 10, 20, 30))
    line, = _lines(telemetry.telemetry_path())
    assert result["call_id"] == line["call_id"] and line["tool"] == "add_box"
    assert line["args"] == {"width_mm": 10, "height_mm": 20, "depth_mm": 30}


def test_a_techne_tool_is_logged_once_under_its_own_name(server):
    asyncio.run(_tool(server, "api_lookup")("FeatureExtrusion3"))  # fails on the fake: still one line
    lines = _lines(telemetry.telemetry_path())
    assert [l["tool"] for l in lines] == ["api_lookup"], "a Techne tool was logged twice before 0.21.4"
    assert lines[0]["args"]["query"] == "FeatureExtrusion3"


def test_a_wrong_argument_shape_says_so(server):
    def sketch_dimension(sketch, items, value):
        return [it.get("segment") for it in items]

    result = asyncio.run(server._call(sketch_dimension, "Sketch1", ["Line1"], 5.0))
    assert not result["ok"] and "wrong shape" in result["error"] and "(sketch, items, value)" in result["error"]
    assert _lines(telemetry.telemetry_path())[0]["error_class"] == "ARG_SHAPE"


def test_run_api_script_is_logged_and_its_script_kept(server, monkeypatch):
    monkeypatch.setattr(server, "_api_script", types.SimpleNamespace(
        run=lambda session, code: {"ok": True, "result": 42, "stdout": ""}))
    result = asyncio.run(server.run_api_script("result = 42\n"))
    line, = _lines(telemetry.telemetry_path())
    assert line["tool"] == "run_api_script" and line["escape"] is True and line["call_id"] == result["call_id"]
    assert line["script_sha"] == result["script_sha"]
    saved = os.path.join(telemetry.research_dir("scripts"), result["script_sha"] + ".py")
    assert open(saved, encoding="utf-8").read() == "result = 42\n"


def test_get_status_answers_while_solidworks_is_busy(server):
    release = []

    async def scenario():
        fut = server._worker.submit(lambda: [time.sleep(0.05) for _ in iter(lambda: bool(release), True)],
                                    "open_assembly")
        await asyncio.sleep(0.2)
        server._worker._current = ("open_assembly", time.time() - 60)  # as if it had run for a minute
        status = await server.get_status()
        assert status["ok"] and status["busy"] and status["busy_with"] == "open_assembly"
        assert status["busy_for_s"] >= 60 and status["call_id"]
        release.append(True)
        await asyncio.wrap_future(fut)
        idle = await server.get_status()
        assert idle["revision"] == "34.5.2" and "busy" not in idle and idle["call_id"]

    try:
        asyncio.run(scenario())
    finally:
        release.append(True)
    assert telemetry._env["sw_revision"] == "34.5.2"


def test_record_observation_and_summary_are_tools_that_need_no_solidworks(server):
    out = asyncio.run(_tool(server, "record_observation")(
        "WISH", "get_status does not say which install it is attached to", "S4", tool="get_status",
        details={"wished_signature": {"name": "get_status", "returns": "revision, pid, exe"}}))
    assert out["ok"] and "warnings" not in out
    summary = asyncio.run(_tool(server, "telemetry_summary")())
    assert summary["research"]["by_category"] == {"WISH": 1}
    names = {t.name for t in asyncio.run(server.mcp.list_tools())}
    assert {"record_observation", "telemetry_summary", "audit_assembly"} <= names


def test_a_recipe_with_an_unknown_tool_fails_instead_of_reporting_ok(server):
    out = asyncio.run(_tool(server, "run_recipe")([{"tool": "no_such_tool", "args": {}}]))
    assert not out["ok"] and "no_such_tool" in out["error"] and out["call_id"]


# --- session: what a failed feature call reports --------------------------------------

class _Contour:
    def __init__(self, closed):
        self._closed = closed

    def IsClosed(self):
        return self._closed


class _SketchFeature:
    Name = "Sketch3"

    def GetTypeName2(self):
        return "ProfileFeature"

    def GetSpecificFeature2(self):
        return types.SimpleNamespace(GetSketchContours=lambda: [_Contour(True), _Contour(False)],
                                     GetConstrainedStatus=lambda: 2)


@pytest.fixture
def session(monkeypatch):
    from solidworks_mcp import session as session_module
    monkeypatch.setattr(session_module.binding, "wrap", lambda obj, iface: obj)
    s = session_module.SolidWorksSession()
    s._mod = types.SimpleNamespace(ISelectionMgr=None, ISketch=None, ISketchContour=None, IModelDoc2=None)
    s._model = types.SimpleNamespace(SelectionManager=types.SimpleNamespace(GetSelectedObjectCount2=lambda mark: 0))
    return s


def test_a_feature_that_came_back_empty_says_what_it_was_given(session, monkeypatch):
    monkeypatch.setattr(session, "_history", lambda: [_SketchFeature()])
    text = session._failure_context()
    assert text == ("At the failure: 0 entities selected; the newest sketch 'Sketch3' has 1 closed and 1 open "
                    "contours and is under defined.")


def test_the_failure_context_never_raises(session, monkeypatch):
    def boom():
        raise RuntimeError("not a part")
    monkeypatch.setattr(session, "_history", boom)
    session._model = None
    assert session._failure_context() == ""


def test_a_none_failure_gets_the_context_before_the_roll_back(session, monkeypatch):
    order = []
    monkeypatch.setattr(session, "_reattach_if_gone", lambda: None)
    monkeypatch.setattr(session, "_history_snapshot", lambda: None)
    monkeypatch.setattr(session, "_command_in_progress", lambda flag: False)
    monkeypatch.setattr(session, "_failure_context", lambda: order.append("context") or "At the failure: x.")
    monkeypatch.setattr(session, "_roll_back", lambda snap: order.append("roll back") or [])

    def tool():
        raise SolidWorksError("FeatureRevolve2 failed (None). Is the profile closed?")

    def other():
        raise SolidWorksError("No edges found for selector 'top'.")

    with pytest.raises(SolidWorksError, match=r"closed\? At the failure: x\.$"):
        session._run_guarded(tool)
    assert order == ["context", "roll back"]
    with pytest.raises(SolidWorksError, match=r"^No edges found for selector 'top'\.$"):
        session._run_guarded(other)
    assert order == ["context", "roll back", "roll back"]


def test_a_feature_built_with_an_error_reports_it(session, monkeypatch):
    monkeypatch.setattr(session, "get_mass_properties", lambda: {"mass_properties": {}})
    session._model = types.SimpleNamespace(ForceRebuild3=lambda top: True)
    bad = types.SimpleNamespace(Name="Fillet1", GetErrorCode2=lambda: (33, False))
    good = types.SimpleNamespace(Name="Boss1", GetErrorCode2=lambda: (0, False))
    assert session._finish_feature(bad, "Fillet1")["feature_error"]["code"] == 33
    assert "feature_error" not in session._finish_feature(good, "Boss1")
    assert "feature_error" not in session._finish_feature(types.SimpleNamespace(Name="X"), "X")


def test_get_status_names_the_install_it_is_attached_to(session, monkeypatch):
    sw = types.SimpleNamespace(ActiveDoc=None, RevisionNumber="34.5.2", GetProcessID=lambda: 20868,
                               GetExecutablePath=lambda: r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS (2)")
    session._sw, session._model = sw, None
    monkeypatch.setattr(session, "_ensure", lambda: sw)
    from solidworks_mcp import session as session_module
    monkeypatch.setattr(session_module.win_diag, "snapshot",
                        lambda: {"instances": 2, "pids": [111, 20868], "dialogs": []})
    status = session.get_status()
    assert status["process_id"] == 20868 and status["executable"].endswith("SOLIDWORKS (2)")
    assert status["solidworks_running"] == 2 and "pid 20868" in status["warning"]


def test_a_step_keeps_the_arguments_the_client_sent_to_replay_it(server):
    def add_box(width_mm, height_mm, depth_mm, name="Block"):
        return {"ok": True, "feature": name}

    async def through_the_client():
        token = server._CURRENT_CALL.set(("add_box", {"width_mm": 10, "height_mm": 20, "depth_mm": 30}))
        try:
            return await server._call(add_box, 10, 20, 30)
        finally:
            server._CURRENT_CALL.reset(token)

    asyncio.run(through_the_client())
    line, = _lines(telemetry.telemetry_path())
    assert line["replay"] == {"tool": "add_box", "args": {"width_mm": 10, "height_mm": 20, "depth_mm": 30}}
    assert "by_person" not in line


def test_the_tools_command_lists_every_tool_with_its_inputs(server, capsys):
    assert server._list_tools() == 0
    tools = json.loads(capsys.readouterr().out)
    box = next(t for t in tools if t["name"] == "add_box")
    assert set(box["input_schema"]["required"]) == {"width_mm", "height_mm", "depth_mm"}
