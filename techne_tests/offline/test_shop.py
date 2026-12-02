"""Pure parts of the shop-floor tools (0.24.0) and the panel worker."""

import json
import os
import threading
import time

from solidworks_mcp import ext_shop


def test_the_fewest_setups_cover_every_face_largest_first():
    reach = {1: {"+z"}, 2: {"+z", "-z"}, 3: {"-z"}, 4: {"+z"}, 5: set()}
    assert ext_shop.fewest_setups(reach, ["+z", "-z", "+x"]) == ["+z", "-z"]
    assert ext_shop.fewest_setups({1: {"+x"}}, ["+z", "+x"]) == ["+x"]
    assert ext_shop.fewest_setups({}, ["+z"]) == []


def test_a_hole_is_checked_against_the_nearest_standard_drill():
    assert ext_shop.nearest_drill(6.6) == (6.6, 0.0)
    best, off = ext_shop.nearest_drill(6.62)
    assert best == 6.6 and abs(off - 0.02) < 1e-9
    assert ext_shop.nearest_drill(4.0)[1] == 0.0


def test_an_inside_corner_turns_toward_the_other_faces_air():
    # an L's inner corner: face A (x = 0) runs up +y, face B's normal is +y
    assert ext_shop.inside_corner([0, 1, 0], [0, 1, 0])
    # a box's corner: face A runs down -y
    assert not ext_shop.inside_corner([0, -1, 0], [0, 1, 0])


def test_five_axis_reaches_twenty_six_directions_all_unit_length():
    sides = ext_shop.five_axis_sides()
    assert len(sides) == 26
    assert all(abs(sum(c * c for c in v) - 1) < 1e-9 for v in sides.values())


def test_ease_starts_and_stops_gently():
    assert ext_shop.ease(0) == 0 and ext_shop.ease(1) == 1 and ext_shop.ease(0.5) == 0.5
    assert ext_shop.ease(0.1) < 0.1 and ext_shop.ease(-1) == 0 and ext_shop.ease(2) == 1


def test_the_worker_runs_dropped_calls_and_stops_when_idle(tmp_path, monkeypatch):
    from solidworks_mcp import server

    async def echo(name, arguments, *a, **k):
        return {"ok": True, "tool": name, "args": arguments}
    monkeypatch.setattr(server, "_worker", None)
    monkeypatch.setattr(server.mcp._tool_manager, "call_tool", echo)
    (tmp_path / "a1.call.json").write_text(json.dumps({"tool": "get_status", "args": {"x": 1}}), encoding="utf-8")
    done = []
    t = threading.Thread(target=lambda: done.append(server._serve_calls(str(tmp_path), idle_s=1.0)))
    t.start()
    for _ in range(100):
        if (tmp_path / "a1.out.json").exists():
            break
        time.sleep(0.05)
    out = json.loads((tmp_path / "a1.out.json").read_text(encoding="utf-8"))
    assert out == {"ok": True, "tool": "get_status", "args": {"x": 1}}
    assert (tmp_path / "worker.json").exists()
    assert not (tmp_path / "a1.call.json").exists()
    t.join(5)
    assert done == [0] and not os.path.exists(tmp_path / "worker.json")
