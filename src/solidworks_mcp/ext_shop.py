"""Shop-floor tools (0.24.0): an exploded view, the part animated live in its window, and
whether a mill or a lathe can make it.

check_machinability reads the part the way a machinist plans it: from which sides the cutter
can reach each face (rays from the face toward each side), the inside corners a round cutter
cannot make sharp, how deep it has to reach, holes against drill sizes, thin walls, and, on a
lathe, what is not turned about the axis. The checks are judgement aids, not CAM: they say
where to look and why.
"""

import math
import os
import time

from . import binding, panel
from .errors import SolidWorksError
from .units import m_to_mm, mm_to_m

_PART, _ASSEMBLY = 1, 2
_SOLID = 0

# Metric twist drills a shop keeps (mm): 0.5 steps to 6, then the common sizes.
STANDARD_DRILLS_MM = sorted(set(
    [round(0.5 * k, 1) for k in range(2, 13)]
    + [2.5, 3.3, 4.2, 5.0, 6.8, 8.5, 10.2, 3.4, 4.5, 5.5, 6.6, 9.0, 11.0, 13.5, 17.5]
    + [6.5, 7.0, 7.5, 8.0, 9.5, 10.0, 10.5, 11.5, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0, 18.0, 19.0, 20.0]))

_SIDES = {"+x": (1.0, 0.0, 0.0), "-x": (-1.0, 0.0, 0.0), "+y": (0.0, 1.0, 0.0),
          "-y": (0.0, -1.0, 0.0), "+z": (0.0, 0.0, 1.0), "-z": (0.0, 0.0, -1.0)}


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def _unit(v):
    n = math.sqrt(_dot(v, v))
    return [x / n for x in v] if n else [0.0, 0.0, 0.0]


def five_axis_sides() -> dict:
    """Directions a 5-axis head reaches from above, as named sides: the six axes, the twelve
    between two of them and the eight between three. Pure."""
    out = dict(_SIDES)
    names = ["x", "y", "z"]
    for i in range(3):
        for j in range(i + 1, 3):
            for si in "+-":
                for sj in "+-":
                    v = [0.0, 0.0, 0.0]
                    v[i], v[j] = (1.0 if si == "+" else -1.0), (1.0 if sj == "+" else -1.0)
                    out[f"{si}{names[i]}{sj}{names[j]}"] = tuple(_unit(v))
    for sx in "+-":
        for sy in "+-":
            for sz in "+-":
                v = [1.0 if s == "+" else -1.0 for s in (sx, sy, sz)]
                out[f"{sx}x{sy}y{sz}z"] = tuple(_unit(v))
    return out


def fewest_setups(reach: dict, sides: list) -> list:
    """The fewest sides that between them reach every face: reach maps a face to the set of
    sides that reach it. Greedy (largest first), in `sides` order on ties. Pure."""
    left = {face for face, got in reach.items() if got}
    chosen = []
    while left:
        best = max(sides, key=lambda s: (sum(1 for f in left if s in reach[f]), -sides.index(s)))
        covered = {f for f in left if best in reach[f]}
        if not covered:
            break
        chosen.append(best)
        left -= covered
    return chosen


def nearest_drill(diameter_mm: float) -> tuple:
    """(the nearest standard drill, how far off) in mm. Pure."""
    best = min(STANDARD_DRILLS_MM, key=lambda d: abs(d - diameter_mm))
    return best, round(diameter_mm - best, 3)


def inside_corner(along_a, normal_b) -> bool:
    """Whether two faces meet in an inside (concave) corner: along_a points from the edge into
    face A, normal_b is face B's outward normal. Face A turning toward B's air side is an inside
    corner (an L's inner corner); away from it is an outside one (a box's corner). Pure."""
    return _dot(along_a, normal_b) > 0.05


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def merge_issues(issues: list) -> list:
    """One entry for each problem that is the same everywhere (an undercut on 15 faces is one entry
    with the 15 faces and count 15), problems first."""
    out, seen = [], {}
    for i in issues:
        key = (i["kind"], i["severity"], i["say"])
        if key in seen:
            m = seen[key]
            m["count"] += 1
            if "faces" in i:
                m["faces"] = sorted(set(m.get("faces", [])) | set(i["faces"]))
            continue
        m = dict(i)
        m["count"] = 1
        seen[key] = m
        out.append(m)
    out.sort(key=lambda m: 0 if m["severity"] == "error" else 1)
    return out


def ease(t: float) -> float:
    """Smooth start and stop for an animation, 0..1 -> 0..1. Pure."""
    t = min(1.0, max(0.0, t))
    return t * t * (3 - 2 * t)


def _fit(doc) -> None:
    """Zoom to the whole model and redraw."""
    try:
        doc.ViewZoomtofit2()
    except Exception:  # noqa: BLE001 - only the view
        pass
    doc.GraphicsRedraw2()


class Shop:
    def __init__(self, core):
        self.core = core
        self.s = core.s

    def _doc(self):
        sw = self.core.sw()
        doc = binding.wrap(sw.ActiveDoc, self.core.mod.IModelDoc2)
        if doc is None:
            raise SolidWorksError("No document is open in SolidWorks.")
        self.s._model = doc
        return doc

    # --- exploded view ------------------------------------------------------------------

    def explode_view(self, collapse: bool = False, spacing: float = 1.0) -> dict:
        doc = self._doc()
        kind = int(doc.GetType())
        mod = self.core.mod
        config = binding.wrap(doc.ConfigurationManager.ActiveConfiguration, mod.IConfiguration)
        name = config.Name
        if kind == _ASSEMBLY:
            asm = binding.wrap(doc, mod.IAssemblyDoc)
            views = list(asm.GetExplodedViewNames2(name) or ())
            if collapse:
                for view in views:
                    asm.ShowExploded2(False, view)
                _fit(doc)
                return {"ok": True, "collapsed": True, "views": views, "summary": "Put the assembly back together."}
            made = False
            if not views:
                if not asm.AutoExplode():
                    raise SolidWorksError("SolidWorks could not explode this assembly by itself. Its components may be "
                                          "fixed or fully mated in place; make one exploded view by hand first.")
                views = list(asm.GetExplodedViewNames2(name) or ())
                made = True
            steps = int(config.GetNumberOfExplodeSteps())
            if spacing and abs(spacing - 1.0) > 1e-6:
                for i in range(steps):
                    step = binding.wrap(config.GetExplodeStep(i), mod.IExplodeStep)
                    if step is not None:
                        step.ExplodeDistance = float(step.ExplodeDistance) * float(spacing)
            if views:
                asm.ShowExploded2(True, views[-1])
            _fit(doc)
            return {"ok": True, "view": views[-1] if views else None, "made": made, "steps": steps,
                    "summary": f"{'Made and showed' if made else 'Showed'} the exploded view ({plural(steps, 'step')})."}
        if kind == _PART:
            part = binding.wrap(doc, mod.IPartDoc)
            bodies = part.GetBodies2(_SOLID, True) or ()
            if not isinstance(bodies, (list, tuple)):
                bodies = [bodies]
            views = list(part.GetExplodedViewNames(name) or ())
            if collapse:
                for view in views:
                    part.ShowExploded(False, view)
                doc.GraphicsRedraw2()
                return {"ok": True, "collapsed": True, "views": views}
            if len(bodies) < 2:
                raise SolidWorksError("This part is one body, so there is nothing to pull apart. An exploded view "
                                      "needs an assembly, or a part with several bodies.")
            made = False
            if not views:
                part.CreateExplodedView()
                boxes = [b.GetBodyBox() for b in bodies]
                centre = [sum((bx[j] + bx[j + 3]) / 2 for bx in boxes) / len(boxes) for j in range(3)]
                size = max(max(bx[j + 3] for bx in boxes) - min(bx[j] for bx in boxes) for j in range(3))
                for body, bx in zip(bodies, boxes):
                    mid = [(bx[j] + bx[j + 3]) / 2 for j in range(3)]
                    away = [m - c for m, c in zip(mid, centre)]
                    axis = max(range(3), key=lambda j: abs(away[j]))
                    if abs(away[axis]) < 1e-6:
                        continue  # the middle body stays
                    doc.ClearSelection2(True)
                    binding.wrap(body, mod.IBody2).Select2(False, None)
                    config.AddPartExplodeStep("", size * 0.6 * spacing, axis, away[axis] < 0, False, 0)
                views = list(part.GetExplodedViewNames(name) or ())
                made = True
            if views:
                part.ShowExploded(True, views[-1])
            doc.ClearSelection2(True)
            _fit(doc)
            return {"ok": True, "view": views[-1] if views else None, "made": made,
                    "summary": f"{'Made and showed' if made else 'Showed'} the exploded view of {len(bodies)} bodies."}
        raise SolidWorksError("Open a part or an assembly: a drawing has no exploded view.")

    # --- animation ----------------------------------------------------------------------

    def animate(self, kind: str = "spin", seconds: float = 4.0, turns: float = 1.0,
                frames_folder: str | None = None, frames: int = 36) -> dict:
        doc = self._doc()
        seconds = min(30.0, max(1.0, float(seconds)))
        if kind == "spin":
            return self._spin(doc, seconds, turns, frames_folder, frames)
        if kind == "explode":
            return self._explode_motion(doc, seconds)
        raise SolidWorksError("kind is 'spin' (turn the part around) or 'explode' (pull it apart and back).")

    def _spin(self, doc, seconds, turns, frames_folder, frames):
        view = doc.ActiveView
        if view is None:
            raise SolidWorksError("SolidWorks has no view of this document open.")
        if frames_folder:
            frames_folder = os.path.expandvars(os.path.expanduser(frames_folder))
            os.makedirs(frames_folder, exist_ok=True)
            saved = []
            count = max(4, min(120, int(frames)))
            for k in range(count):
                angle = 2 * math.pi * turns * k / count
                path = os.path.join(frames_folder, f"frame_{k:03d}.png")
                self.s.screenshot(path, "iso", None, False, [math.sin(angle), 0.55, math.cos(angle)])
                saved.append(path)
                panel.progress("animate", k + 1, count, f"Frame {k + 1} of {count}")
            return {"ok": True, "kind": "spin", "frames": len(saved), "folder": frames_folder,
                    "summary": f"Saved {len(saved)} frames of the part turning."}
        # the whole model turns in sight, then the view goes back as it was: turned, panned, zoomed
        start = view.Orientation3
        try:
            pan, scale = view.Translation3, float(view.Scale2)
        except Exception:  # noqa: BLE001
            pan = scale = None
        _fit(doc)
        steps = int(seconds * 30)
        step = 2 * math.pi * turns / steps
        began = time.perf_counter()
        try:
            for k in range(steps):
                view.RotateAboutCenter(0.0, step)
                doc.GraphicsRedraw2()
                if k % 15 == 0:
                    panel.progress("animate", k, steps, "Turning")
                wait = began + (k + 1) * seconds / steps - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
        finally:
            try:
                view.Orientation3 = start
                if pan is not None:
                    view.Translation3 = pan
                    view.Scale2 = scale
                doc.GraphicsRedraw2()
            except Exception:  # noqa: BLE001 - the spin itself happened
                pass
        return {"ok": True, "kind": "spin", "seconds": round(time.perf_counter() - began, 2),
                "summary": "Turned the part around once in its window."}

    def _explode_motion(self, doc, seconds):
        mod = self.core.mod
        if int(doc.GetType()) != _ASSEMBLY:
            raise SolidWorksError("The explode animation works on an assembly with an exploded view.")
        asm = binding.wrap(doc, mod.IAssemblyDoc)
        config = binding.wrap(doc.ConfigurationManager.ActiveConfiguration, mod.IConfiguration)
        views = list(asm.GetExplodedViewNames2(config.Name) or ())
        if not views:
            raise SolidWorksError("This assembly has no exploded view yet: run explode_view first.")
        steps = [binding.wrap(config.GetExplodeStep(i), mod.IExplodeStep)
                 for i in range(int(config.GetNumberOfExplodeSteps()))]
        steps = [s for s in steps if s is not None]
        full = [float(s.ExplodeDistance) for s in steps]
        asm.ShowExploded2(True, views[-1])
        frames = max(10, int(seconds * 12))
        try:
            order = list(range(frames + 1)) + list(range(frames, -1, -1))
            for n, k in enumerate(order):
                if n % 6 == 0:
                    panel.progress("animate", n, len(order), "Apart" if n <= frames else "Together")
                f = ease(k / frames)
                for s, d in zip(steps, full):
                    s.ExplodeDistance = d * f
                doc.EditRebuild3()
                doc.GraphicsRedraw2()
        finally:
            for s, d in zip(steps, full):
                s.ExplodeDistance = d
            doc.EditRebuild3()
            doc.GraphicsRedraw2()
        return {"ok": True, "kind": "explode", "steps": len(steps),
                "summary": f"Pulled the assembly apart and back together ({plural(len(steps), 'explode step')})."}

    # --- machinability ------------------------------------------------------------------

    def check_machinability(self, machine: str = "mill", sides: list | None = None, tool_diameter_mm: float = 3.0,
                            max_depth_mm: float | None = None, min_wall_mm: float | None = None,
                            lathe_axis: str | None = None) -> dict:
        s = self.s
        machine = (machine or "mill").lower()
        if machine not in ("mill", "5-axis", "lathe", "mill-turn"):
            raise SolidWorksError("machine is 'mill' (3-axis), '5-axis', 'lathe' or 'mill-turn'.")
        doc = self._doc()
        if int(doc.GetType()) != _PART:
            raise SolidWorksError("Open a part: machinability is checked one part at a time.")
        body = s._solid_body()
        mod = self.core.mod
        faces = [binding.wrap(f, mod.IFace2) for f in s._body_faces(body)]
        panel.progress("check_machinability", 0, 6, "Reading the faces")
        tris = {i: s._face_triangles(f) for i, f in enumerate(faces)}
        points = [p for ts in tris.values() for t in ts for p in t[:3]]
        if not points:
            raise SolidWorksError("The part has no shaded faces to read.")
        low = [min(p[j] for p in points) for j in range(3)]
        high = [max(p[j] for p in points) for j in range(3)]
        size = max(h - l for h, l in zip(high, low))
        issues, notes = [], []
        tool_r = max(0.05, float(tool_diameter_mm) / 2)

        def issue(kind, severity, say, faces_=None, at=None, **more):
            entry = {"kind": kind, "severity": severity, "say": say}
            if faces_ is not None:
                entry["faces"] = sorted(set(faces_))
            if at is not None:
                entry["at_mm"] = [round(c, 2) for c in at]
            entry.update(more)
            issues.append(entry)

        result = {"ok": True, "machine": machine, "tool_diameter_mm": tool_diameter_mm,
                  "stock_mm": [round(h - l + 4.0, 1) for h, l in zip(high, low)]}
        if machine in ("lathe", "mill-turn"):
            self._turning(faces, tris, lathe_axis, issue, result, machine)
        if machine in ("mill", "5-axis", "mill-turn"):
            self._milling(body, faces, tris, sides, machine, tool_r, max_depth_mm, size, issue, result, notes)
        panel.progress("check_machinability", 5, 6, "Holes and walls")
        self._holes(faces, tris, result.get("setups") or list(_SIDES), machine, issue, notes)
        if min_wall_mm:
            triangles = [(i, *t) for i, ts in tris.items() for t in ts]
            walls = s._thin_walls(body, triangles, float(min_wall_mm))
            for w in walls.get("faces", []):
                issue("thin_wall", "warn", f"Wall {w['thinnest_mm']} mm thin, under the {min_wall_mm} mm you set: "
                      "it chatters or bends under the cutter.", [w["index"]], w["at_mm"])
        errors = [i for i in issues if i["severity"] == "error"]
        result["verdict"] = ("Can be machined as set up" if not issues else
                             "Can be machined with care" if not errors else "Needs changes or another setup")
        result["issues"] = merge_issues(issues)
        result["notes"] = notes
        result["summary"] = (f"{result['verdict']}." if not issues else
                             f"{result['verdict']}: {plural(len(errors), 'problem')}, "
                             f"{plural(len(issues) - len(errors), 'thing')} to watch.")
        return result

    def _milling(self, body, faces, tris, sides, machine, tool_r, max_depth_mm, size, issue, result, notes):
        s = self.s
        table = five_axis_sides() if machine == "5-axis" else _SIDES
        if machine == "5-axis" and not sides:
            names = list(table)
        else:
            names = [n for n in (sides or ["+z", "-z"]) if n in table]
            if not names:
                raise SolidWorksError("sides are the directions the cutter comes from, e.g. ['+z', '-z'].")
        # samples: about 60 across the part, at most ~2500 in all
        spacing = max(size / 60.0, 0.5)
        samples = []
        for index, ts in tris.items():
            got = []
            for a, b, c, n in ts:
                for p in s._triangle_samples(a, b, c, spacing):
                    got.append((index, p, n))
            samples.extend(got[:: max(1, len(got) // 80)] if len(got) > 80 else got)
        if len(samples) > 2500:
            samples = samples[:: math.ceil(len(samples) / 2500)]
        reach = {}  # sample -> sides that reach it
        for k, name in enumerate(names):
            panel.progress("check_machinability", 1 + 3 * k // max(1, len(names)), 6, f"Reaching from {name}")
            d = table[name]
            chosen = [(j, p, n) for j, (_, p, n) in enumerate(samples) if _dot(n, d) > -0.02]
            starts, dirs = [], []
            for _, p, n in chosen:
                off = tool_r if abs(_dot(n, d)) < 0.3 else 0.05  # a wall: where the cutter's side runs
                starts += [mm_to_m(pc + nc * off) for pc, nc in zip(p, n)]
                dirs += list(d)
            blocked = set()
            for start in range(0, len(chosen), 1500):
                part_starts = starts[3 * start:3 * (start + 1500)]
                part_dirs = dirs[3 * start:3 * (start + 1500)]
                for ray, dist, _ in s._ray_hits(body, part_starts, part_dirs):
                    if dist > 1e-3:
                        blocked.add(start + ray)
            for r, (j, _, _) in enumerate(chosen):
                if r not in blocked:
                    reach.setdefault(j, set()).add(name)
        by_face = {}
        for j, (index, p, _) in enumerate(samples):
            by_face.setdefault(index, []).append((p, reach.get(j, set())))
        face_reach = {}
        for index, got in by_face.items():
            counts = {n: sum(1 for _, r in got if n in r) for n in names}
            face_reach[index] = {n for n, c in counts.items() if c >= 0.9 * len(got)}
            missed = [p for p, r in got if not r]
            if len(missed) > 0.1 * len(got):
                mid = [sum(c) / len(missed) for c in zip(*missed)]
                issue("unreachable", "error",
                      f"Out of the cutter's reach from {', '.join(names)}: an undercut, or hidden behind other "
                      "material. Another setup, a 5-axis machine or a change to the shape.", [index], mid)
        setups = fewest_setups(face_reach, names)
        result["setups"] = setups
        result["sides_tried"] = names
        if setups:
            notes.append(f"Setups: {len(setups)} ({', '.join(setups)}).")
        # how deep the cutter has to go, from the top of each setup
        if max_depth_mm:
            for name in setups:
                d = table[name]
                top = max(_dot(p, d) for ts in tris.values() for t in ts for p in t[:3])
                for index, r in face_reach.items():
                    if name in r and len(r & set(setups)) == 1:
                        deepest = max(top - _dot(p, d) for p, _ in by_face.get(index, []))
                        if deepest > max_depth_mm + 1e-6:
                            issue("deep", "warn", f"{deepest:.1f} mm down from the top on {name}, past the "
                                  f"{max_depth_mm:g} mm your tools reach.", [index])
        # inside corners along a cutter's axis
        panel.progress("check_machinability", 4, 6, "Inside corners")
        self._corners(faces, tris, [table[n] for n in setups or names], tool_r, issue)

    def _corners(self, faces, tris, axes, tool_r, issue):
        mod = self.core.mod
        index_by_key = {}  # a face found again by its box (an edge's faces come back as new objects)
        for i, f in enumerate(faces):
            box = f.GetBox()
            index_by_key[tuple(round(v, 7) for v in box)] = i
        seen = set()
        for i, face in enumerate(faces):
            for edge_d in face.GetEdges() or ():
                edge = binding.wrap(edge_d, mod.IEdge)
                curve = binding.wrap(edge.GetCurve(), mod.ICurve)
                if curve is None or not curve.IsLine():
                    continue
                ends = edge.GetCurveParams2()  # start xyz, end xyz, ...
                a, b = [m_to_mm(v) for v in ends[0:3]], [m_to_mm(v) for v in ends[3:6]]
                key = tuple(round(v, 3) for v in a + b)
                if key in seen or tuple(round(v, 3) for v in b + a) in seen:
                    continue
                seen.add(key)
                along = _unit([q - p for p, q in zip(a, b)])
                if not any(abs(_dot(along, ax)) > 0.98 for ax in axes):
                    continue
                pair = edge.GetTwoAdjacentFaces2() or ()
                if len(pair) != 2:
                    continue
                fa, fb = (binding.wrap(f, mod.IFace2) for f in pair)
                ia = index_by_key.get(tuple(round(v, 7) for v in fa.GetBox()))
                ib = index_by_key.get(tuple(round(v, 7) for v in fb.GetBox()))
                if ia is None or ib is None:
                    continue
                na, nb = self._planar_normal(fa), self._planar_normal(fb)
                if na is None or nb is None:
                    continue
                mid = [(p + q) / 2 for p, q in zip(a, b)]
                into_a = self._into_face(tris.get(ia, ()), mid, along)
                if into_a is None or not inside_corner(into_a, nb):
                    continue
                length = math.dist(a, b)
                issue("sharp_inside_corner", "error",
                      f"Sharp inside corner, {length:.1f} mm long: a Ø{2 * tool_r:g} mm cutter leaves "
                      f"R{tool_r:g}. Round it to R{tool_r + 0.1:g} or more, or plan EDM.", [ia, ib], mid,
                      length_mm=round(length, 2))
        # rounded inside corners tighter than the cutter
        for i, face in enumerate(faces):
            surface = binding.wrap(face.GetSurface(), mod.ISurface)
            if surface is None or not surface.IsCylinder():
                continue
            params = surface.CylinderParams
            axis = _unit(params[3:6])
            radius = m_to_mm(params[6])
            if radius >= tool_r - 1e-6 or not any(abs(_dot(axis, ax)) > 0.98 for ax in axes):
                continue
            if not self._concave(tris.get(i, ()), [m_to_mm(c) for c in params[0:3]], axis):
                continue
            if self._full_round(tris.get(i, ())):
                continue  # a hole: drilled, not milled
            issue("tight_radius", "error", f"Inside radius R{radius:g} is tighter than the R{tool_r:g} cutter.",
                  [i], self._centre(tris.get(i, ())))

    def _holes(self, faces, tris, setups, machine, issue, notes):
        mod = self.core.mod
        table = five_axis_sides()
        axes = [table[n] for n in setups if n in table] or list(_SIDES.values())
        for i, face in enumerate(faces):
            surface = binding.wrap(face.GetSurface(), mod.ISurface)
            if surface is None or not surface.IsCylinder():
                continue
            params = surface.CylinderParams
            axis = _unit(params[3:6])
            origin = [m_to_mm(c) for c in params[0:3]]
            ts = tris.get(i, ())
            if not ts or not self._concave(ts, origin, axis) or not self._full_round(ts):
                continue
            diameter = round(2 * m_to_mm(params[6]), 3)
            if diameter > 25:
                continue  # bored or milled, not drilled
            heights = [_dot([p - o for p, o in zip(q, origin)], axis) for t in ts for q in t[:3]]
            depth = max(heights) - min(heights)
            centre = self._centre(ts)
            if machine in ("mill", "mill-turn") and not any(abs(_dot(axis, ax)) > 0.9994 for ax in axes):
                issue("angled_hole", "warn", f"Ø{diameter:g} hole at an angle to every setup: a 4th or 5th axis, "
                      "or a fixture that tilts the part.", [i], centre)
            if depth / diameter > 8:
                issue("deep_hole", "warn", f"Ø{diameter:g} hole {depth:.1f} mm deep (L/D {depth / diameter:.0f}): "
                      "peck drilling, or a gun drill past L/D 10.", [i], centre)
            best, off = nearest_drill(diameter)
            if abs(off) > 0.05:
                notes.append(f"Ø{diameter:g} hole is not a standard drill (nearest Ø{best:g}): reamed, bored or "
                             "interpolated.")

    def _turning(self, faces, tris, lathe_axis, issue, result, machine):
        mod = self.core.mod
        axis, point = None, [0.0, 0.0, 0.0]
        if lathe_axis:
            if lathe_axis.lower().lstrip("+-") not in ("x", "y", "z"):
                raise SolidWorksError("lathe_axis is 'x', 'y' or 'z'.")
            axis = list(_SIDES["+" + lathe_axis.lower().lstrip("+-")])
        else:  # the axis of the largest cylinder
            best = 0.0
            for i, face in enumerate(faces):
                surface = binding.wrap(face.GetSurface(), mod.ISurface)
                if surface is not None and surface.IsCylinder() and face.GetArea() > best:
                    best = face.GetArea()
                    params = surface.CylinderParams
                    axis, point = _unit(params[3:6]), [m_to_mm(c) for c in params[0:3]]
        if axis is None:
            issue("not_round", "error", "No round face to turn about: this is a milled part.")
            return
        result["lathe_axis"] = [round(a, 4) for a in axis]

        def off_axis(p):
            v = [q - c for q, c in zip(p, point)]
            along = _dot(v, axis)
            return math.dist(v, [along * a for a in axis])

        for i, face in enumerate(faces):
            surface = binding.wrap(face.GetSurface(), mod.ISurface)
            ok = False
            if surface is not None:
                if surface.IsPlane():
                    n = self._planar_normal(face)
                    ok = n is not None and abs(_dot(n, axis)) > 0.999
                elif surface.IsCylinder() or surface.IsCone():
                    params = surface.CylinderParams if surface.IsCylinder() else surface.ConeParams
                    other = _unit(params[3:6])
                    ok = abs(_dot(other, axis)) > 0.999 and off_axis([m_to_mm(c) for c in params[0:3]]) < 0.01
                elif surface.IsSphere():
                    ok = off_axis([m_to_mm(c) for c in surface.SphereParams[0:3]]) < 0.01
                elif surface.IsTorus():
                    params = surface.TorusParams
                    ok = (abs(_dot(_unit(params[3:6]), axis)) > 0.999
                          and off_axis([m_to_mm(c) for c in params[0:3]]) < 0.01)
            if not ok:
                if machine == "lathe":
                    issue("off_axis", "error", "Not round about the turning axis: needs milling (live tooling on a "
                          "mill-turn, or a second operation).", [i], self._centre(tris.get(i, ())))
                else:
                    result.setdefault("milled_faces", []).append(i)

    @staticmethod
    def _planar_normal(face):
        try:
            n = face.Normal
            if n and len(n) >= 3 and math.sqrt(_dot(n, n)) > 0.5:
                surface = face.GetSurface()
                if surface is not None and surface.IsPlane():
                    return _unit(list(n)[:3])
        except Exception:  # noqa: BLE001 - not planar
            pass
        return None

    @staticmethod
    def _into_face(triangles, mid, along):
        """The direction from an edge's midpoint into the face, square to the edge: from the
        nearest triangle's centre."""
        best, into = math.inf, None
        for a, b, c, _ in triangles:
            centre = [(x + y + z) / 3 for x, y, z in zip(a, b, c)]
            d = math.dist(centre, mid)
            if d < best:
                v = [p - m for p, m in zip(centre, mid)]
                v = [x - _dot(v, along) * e for x, e in zip(v, along)]
                if math.sqrt(_dot(v, v)) > 1e-6:
                    best, into = d, _unit(v)
        return into

    @staticmethod
    def _concave(triangles, origin, axis) -> bool:
        """A cylinder face curving round the air (a hole, an inside fillet): its normals point
        toward its axis."""
        votes = 0
        for a, b, c, n in triangles[:12]:
            p = [(x + y + z) / 3 for x, y, z in zip(a, b, c)]
            v = [q - o for q, o in zip(p, origin)]
            v = [x - _dot(v, axis) * e for x, e in zip(v, axis)]
            votes += 1 if _dot(n, v) < 0 else -1
        return votes > 0

    @staticmethod
    def _full_round(triangles) -> bool:
        """Whether a cylinder face goes all the way round (a hole) rather than a fillet's quarter:
        its normals point every way."""
        normals = [n for *_, n in triangles]
        if len(normals) < 6:
            return False
        mean = [sum(c) / len(normals) for c in zip(*normals)]
        return math.sqrt(_dot(mean, mean)) < 0.35

    @staticmethod
    def _centre(triangles):
        pts = [p for t in triangles for p in t[:3]]
        if not pts:
            return None
        return [sum(c) / len(pts) for c in zip(*pts)]
