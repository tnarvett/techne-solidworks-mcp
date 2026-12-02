"""0.23.0: the tidy-up tools' pure parts (names, numbers, shortcuts files)."""
import json, os, sys  # noqa: E401

sys.path.insert(0, os.path.dirname(__file__))
import test_research  # noqa: E402,F401  - Windows stand-ins

import pytest  # noqa: E402
from solidworks_mcp import ext_tidy, telemetry  # noqa: E402
from solidworks_mcp.errors import SolidWorksError  # noqa: E402


def test_only_numbered_solidworks_names_count_as_default():
    assert ext_tidy.is_default_name("Boss-Extrude1")
    assert ext_tidy.is_default_name("Sketch12")
    assert ext_tidy.is_default_name("Plane3")
    assert not ext_tidy.is_default_name("BlockExtrude")
    assert not ext_tidy.is_default_name("Bore")
    assert not ext_tidy.is_default_name("Flange2")  # someone chose 'Flange'
    assert not ext_tidy.is_default_name("Sketch")


def test_numbers_and_names():
    assert ext_tidy.num(12.0) == "12" and ext_tidy.num(2.5) == "2.5" and ext_tidy.num(0.333333) == "0.33"
    assert ext_tidy.ident("Hole_D10 D1") == "Hole_D10_D1"
    assert ext_tidy.ident("12 mm") == "V_12_mm"
    taken = {"Fillet_R3"}
    assert ext_tidy.unique("Fillet_R3", taken) == "Fillet_R3_2"
    assert ext_tidy.unique("Fillet_R3", taken) == "Fillet_R3_3"


def test_shortcuts_are_saved_as_drafts_and_listed(tmp_path, monkeypatch):
    monkeypatch.setenv("TECHNE_SHORTCUTS_DIR", str(tmp_path))
    out = ext_tidy.Tidy.save_shortcut("Round the outside", [{"tool": "add_fillet", "args": {"radius_mm": 2}}],
                                      "R2 on the outline", known_tools={"add_fillet"})
    assert out["ok"] and out["draft"].endswith(os.path.join("drafts", "round-the-outside.json"))
    saved = json.load(open(out["draft"], encoding="utf-8"))
    assert saved["steps"] == [{"tool": "add_fillet", "args": {"radius_mm": 2}, "say": "add fillet"}]
    listed = ext_tidy.Tidy.list_shortcuts()
    assert listed["drafts"][0]["file"] == "drafts/round-the-outside.json" and listed["shortcuts"] == []
    with pytest.raises(SolidWorksError, match="no tool 'add_magic'"):
        ext_tidy.Tidy.save_shortcut("x", [{"tool": "add_magic"}], known_tools={"add_fillet"})


def test_a_preview_says_it_changed_nothing():
    assert telemetry.say("finish_sketches", {"preview": True}).startswith("Looked at what this would do")
    assert telemetry.say("finish_sketches", {"preview": False}) == "Finished the sketches"
