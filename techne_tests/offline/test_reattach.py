"""0.21.5: every way into SolidWorks reattaches after SolidWorks was restarted.

Seen on SOLIDWORKS 2026 SP5.2: after a restart the old link answered "The interface is unknown"
(0x800706B5), which was not on the list, and get_status and run_api_script never tried to reattach,
so only restarting Claude desktop brought the tools back.
"""
import os, sys, types  # noqa: E401

sys.path.insert(0, os.path.dirname(__file__))
import test_research  # noqa: E402,F401  - installs the Windows stand-ins

import pythoncom  # noqa: E402
from solidworks_mcp import session as session_mod  # noqa: E402


class _Gone(Exception):
    def __init__(self, hresult):
        super().__init__("gone")
        self.hresult = hresult


class _DeadLink:
    @property
    def CommandInProgress(self):
        raise _Gone(-2147023179)  # "The interface is unknown"


def _fake_session(monkeypatch):
    monkeypatch.setattr(pythoncom, "com_error", _Gone, raising=False)
    s = session_mod.SolidWorksSession.__new__(session_mod.SolidWorksSession)
    s._sw = _DeadLink()
    s._model = "old part"
    s._guard_depth = 0
    s._dim_restore = False
    calls = []

    def connect():
        calls.append("connect")
        s._sw = types.SimpleNamespace(GetUserPreferenceToggle=lambda *a: False, SetUserPreferenceToggle=lambda *a: None)
        return {}
    s.connect = connect
    return s, calls


def test_interface_unknown_counts_as_a_restarted_solidworks(monkeypatch):
    s, calls = _fake_session(monkeypatch)
    s._reattach_if_gone()
    assert calls == ["connect"] and s._model is None


def test_run_api_script_path_reattaches_first(monkeypatch):
    s, calls = _fake_session(monkeypatch)
    out = s.run_automated(lambda: "ran")
    assert out == "ran" and calls == ["connect"]


class _ClosedDoc:
    def GetType(self):
        raise _Gone(-2147417848)  # "The object invoked has disconnected from its clients"


def test_a_document_closed_in_solidworks_is_let_go_and_said_once(monkeypatch):
    s, calls = _fake_session(monkeypatch)
    s._sw = types.SimpleNamespace(CommandInProgress=False)  # SolidWorks itself is fine
    s._model = _ClosedDoc()
    s._reattach_if_gone()
    assert calls == [] and s._model is None
    assert "was closed in SolidWorks" in s._no_document()
    assert s._no_document().startswith("No active document")
