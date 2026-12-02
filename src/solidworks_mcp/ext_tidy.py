"""Tidy-up tools (0.23.0): the jobs done by hand at the end of a part, one call each.

finish_sketches  fully defines the sketches that can still move (and can round odd values)
name_and_sort    names the default-named features, sketches, planes and key dimensions
fill_properties  fills the file properties a drawing and a BOM read
make_parametric  turns the part's driving sizes into global variables, then checks a change rebuilds
check_part       rebuild errors, loose sketches, material, geometry, equations, a change test
list_shortcuts / save_shortcut   saved sequences of tool calls (Documents\\Techne\\shortcuts)

Every tool that changes the part takes preview=True first: the result's `plan` says what would
change and nothing is touched. Results: preview {ok, preview, plan: [{say}], notes};
run {ok, done: [{say, ok, detail?}], summary, notes}; check {ok, checks: [{name, ok, detail}], summary}.
They work on SolidWorks' active document, as a person sees it.
"""

import datetime
import json
import math
import os
import re

import pythoncom
import win32com.client
import win32com.client.dynamic

from . import binding, panel
from .constants import SW_ANGULAR_DIMENSION as _SW_ANGULAR
from .constants import SW_DIMENSION_DRIVING as _SW_DIMENSION_DRIVING
from .constants import SW_FULLY_CONSTRAINED as _SW_FULLY_CONSTRAINED
from .constants import SW_SKETCH_ARC as _SW_SKETCH_ARC
from .errors import SolidWorksError
from .units import m_to_mm

_SW_DOC_PART = 1
_SW_RADIAL = 5    # swDimensionType_e
_SW_DIAMETER = 6

# SolidWorks' own names for new features (English UI), before the number: a name like this was
# never chosen by anyone, so renaming it loses nothing.
_DEFAULT_BASES = {
    "Boss-Extrude", "Cut-Extrude", "Extrude-Thin", "Cut-Extrude-Thin", "Boss-Extrude-Thin", "Fillet",
    "Variable Fillet", "Face Fillet", "Chamfer", "Revolve", "Cut-Revolve", "Boss-Revolve", "Revolve-Thin",
    "Shell", "Rib", "Draft", "Mirror", "LPattern", "CirPattern", "Sweep", "Cut-Sweep", "Boss-Sweep", "Loft",
    "Cut-Loft", "Boss-Loft", "Sketch", "3DSketch", "Plane", "Axis", "Point", "Coordinate System",
    "Split Line", "Combine", "Thread", "Dome", "Wrap", "Fill Pattern", "Curve Driven Pattern",
    "Sketch Driven Pattern", "Table Driven Pattern", "Helix/Spiral", "Composite Curve",
}
_DEFAULT_NAME = re.compile(r"^(?P<base>.+?)(?P<n>\d+)$")
_DEFAULT_DIM = re.compile(r"^D\d+$")


def is_default_name(name: str) -> bool:
    m = _DEFAULT_NAME.match(name or "")
    return bool(m and m.group("base") in _DEFAULT_BASES)


def num(v: float) -> str:
    """12.0 -> '12', 2.5 -> '2.5', 0.333333 -> '0.33'."""
    return f"{round(float(v), 2):g}"


def ident(text: str) -> str:
    """A global-variable name from free text: letters, digits and _ only."""
    out = re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_")
    return out if out and not out[0].isdigit() else "V_" + out


def unique(name: str, taken: set) -> str:
    if name not in taken:
        taken.add(name)
        return name
    i = 2
    while f"{name}_{i}" in taken:
        i += 1
    taken.add(f"{name}_{i}")
    return f"{name}_{i}"


def shortcuts_dir(*parts) -> str:
    base = os.environ.get("TECHNE_SHORTCUTS_DIR") or os.path.join(os.path.expanduser("~"), "Documents", "Techne",
                                                                  "shortcuts")
    path = os.path.join(base, *parts)
    os.makedirs(path, exist_ok=True)
    return path


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "shortcut"


class Tidy:
    def __init__(self, core, sketch_tools):
        self.core = core
        self.s = core.s
        self.sk = sketch_tools

    # --- the part as the person sees it -----------------------------------------------

    def _part(self):
        sw = self.core.sw()
        active = binding.wrap(sw.ActiveDoc, self.core.mod.IModelDoc2)
        if active is None:
            raise SolidWorksError("No document is open in SolidWorks.")
        self.s._model = active
        if int(active.GetType()) != _SW_DOC_PART:
            raise SolidWorksError(f"'{active.GetTitle()}' is not a part. These tidy-up tools work on parts.")
        return active

    def _features(self) -> list:
        """Every feature after the origin once, sub-features (absorbed sketches) included."""
        out, seen = [], set()
        for feat in self.s._history():
            for f in [feat, *self.s._sub_features(feat)]:
                key = (int(f.GetID()), f.Name)
                if key not in seen:
                    seen.add(key)
                    out.append(f)
        return out

    def _ref_geometry(self) -> list:
        """Planes and axes made by someone (before or after the origin)."""
        return [f for f in self.core.all_features(self.s._model) if f.GetTypeName2() in ("RefPlane", "RefAxis")
                and is_default_name(f.Name)]

    def _children(self, feat) -> list:
        try:
            return [binding.wrap(c, self.core.mod.IFeature) for c in (feat.GetChildren() or ())]
        except Exception:  # noqa: BLE001
            return []

    def _dims(self, feat) -> list:
        """(IDimension, IDisplayDimension) of this feature itself. A feature's display dimensions
        include those of the sketch it absorbed ('D1@Sketch1' under Boss-Extrude1): those are
        the sketch's, so they are left out here."""
        out = []
        own = feat.Name
        display = feat.GetFirstDisplayDimension()
        while display is not None:
            shown = binding.wrap(display, self.core.mod.IDisplayDimension)
            dim = binding.wrap(shown.GetDimension2(0), self.core.mod.IDimension)
            if dim.GetNameForSelection().split("@", 1)[-1] == own:
                out.append((dim, shown))
            display = feat.GetNextDisplayDimension(display)
        return out

    @staticmethod
    def _kind(shown) -> int:
        """swDimensionType_e of a display dimension. GetType is the old list, where a diameter
        says radial (5) on 2026 SP5.2; Type2 is the current one."""
        t = getattr(shown, "Type2", None)
        t = t() if callable(t) else t
        return int(t) if t is not None else int(shown.GetType())

    def _value(self, dim, shown) -> float:
        v = dim.SystemValue
        return math.degrees(v) if self._kind(shown) == _SW_ANGULAR else m_to_mm(v)

    def _sketch_circles(self, sketch_feat) -> list:
        sketch = binding.wrap(sketch_feat.GetSpecificFeature2(), self.core.mod.ISketch)
        out = []
        for raw in sketch.GetSketchSegments() or ():
            seg = binding.wrap(raw, self.core.mod.ISketchSegment)
            if seg.ConstructionGeometry:
                continue
            if seg.GetType() != _SW_SKETCH_ARC:
                return []
            arc = binding.wrap(raw, self.core.mod.ISketchArc)
            if not arc.IsCircle():
                return []
            out.append(m_to_mm(arc.GetRadius()) * 2)
        return out

    def _sketch_of(self, feat):
        for sub in self.s._sub_features(feat):
            if sub.GetTypeName2() == "ProfileFeature":
                return sub
        return None

    # --- finish_sketches ----------------------------------------------------------------

    def _sketches(self, only_selected: bool) -> list:
        sketches = [f for f in self._features() if f.GetTypeName2() in ("ProfileFeature", "3DProfileFeature")]
        if not only_selected:
            return sketches
        model = self.s._model
        sm = self.core.selmgr(model)
        picked = set()
        for i in range(1, int(sm.GetSelectedObjectCount2(-1)) + 1):
            obj = sm.GetSelectedObject6(i, -1)
            for iface, get in ((self.core.mod.IFeature, lambda o: o), (self.core.mod.ISketchSegment, lambda o: o.GetSketch()),
                               (self.core.mod.IFace2, lambda o: o.GetFeature())):
                try:
                    thing = binding.wrap(get(binding.wrap(obj, iface)), self.core.mod.IFeature)
                    if thing is not None:
                        picked.add(thing.Name)
                        sub = self._sketch_of(thing)
                        if sub is not None:
                            picked.add(sub.Name)
                        break
                except Exception:  # noqa: BLE001
                    continue
        chosen = [f for f in sketches if f.Name in picked]
        if not chosen:
            raise SolidWorksError("Nothing selected is a sketch or made from one. Select a sketch, a feature or a face.")
        return chosen

    def _odd(self, sketch_feat) -> list:
        """Driving dimensions a hair off a whole number (24.97 -> 25): (dim, shown, value, rounded)."""
        out = []
        for dim, shown in self._dims(sketch_feat):
            if dim.DrivenState != _SW_DIMENSION_DRIVING:
                continue
            v = self._value(dim, shown)
            r = round(v)
            if 1e-4 < abs(v - r) <= 0.05 and r != 0:
                out.append((dim, shown, v, r))
        return out

    # The datum a machinist reads, in the plan's order: the feature the part locates on (the
    # biggest circle: a bore), else the corner where the two longest edges meet; dimensions run
    # from it (baseline), and the datum itself is located from the origin once.
    def _datum(self, active):
        """(kind, ISketchPoint, (u, v) mm) or None: the point to dimension the sketch from."""
        circles, horizontal, vertical = [], [], []
        for raw in active.GetSketchSegments() or ():
            seg = binding.wrap(raw, self.core.mod.ISketchSegment)
            if seg.ConstructionGeometry:
                continue
            kind = seg.GetType()
            if kind == _SW_SKETCH_ARC:
                arc = binding.wrap(raw, self.core.mod.ISketchArc)
                if arc.IsCircle():
                    circles.append((arc.GetRadius(), binding.wrap(arc.GetCenterPoint2(), self.core.mod.ISketchPoint)))
            elif kind == 0:  # line
                line = binding.wrap(raw, self.core.mod.ISketchLine)
                a = binding.wrap(line.GetStartPoint2(), self.core.mod.ISketchPoint)
                b = binding.wrap(line.GetEndPoint2(), self.core.mod.ISketchPoint)
                dx, dy = b.X - a.X, b.Y - a.Y
                length = math.hypot(dx, dy)
                if length < 1e-9:
                    continue
                if abs(dy) / length < 1e-6:
                    horizontal.append((length, a, b))
                elif abs(dx) / length < 1e-6:
                    vertical.append((length, a, b))
        uv = lambda p: (round(m_to_mm(p.X), 4), round(m_to_mm(p.Y), 4))  # noqa: E731
        if circles:
            radius, centre = max(circles, key=lambda c: c[0])
            return "the centre of the biggest hole (Ø" + num(m_to_mm(radius) * 2) + ")", centre, uv(centre)
        if horizontal and vertical:
            h = max(horizontal, key=lambda t: t[0])
            v = max(vertical, key=lambda t: t[0])
            for p in (h[1], h[2]):
                for q in (v[1], v[2]):
                    if math.hypot(p.X - q.X, p.Y - q.Y) < 1e-7:
                        return "the corner of the two longest edges", p, uv(p)
        return None

    def _define_from_datum(self, name: str) -> dict:
        """Relations first, then baseline dimensions from the datum (_datum), then the datum located
        from the origin. Returns {ok, datum, status}."""
        sk, active, _ = self.sk._open(sketch=name)
        model = self.s._model
        datum = None
        try:
            picked = self._datum(active)
            sm = self.core.selmgr(model)
            model.ClearSelection2(True)
            data = binding.wrap(sm.CreateSelectData(), self.core.mod.ISelectData)
            data.Mark = 6  # swAutodimMarkHorizontalDatum | swAutodimMarkVerticalDatum
            if picked is not None and picked[1].Select4(False, data):
                datum = picked
            else:  # no bore and no corner: the origin
                self.core.ext(model).SelectByID2("Point1@Origin", "EXTSKETCHPOINT", 0, 0, 0, False, 6, None, 0)
            late = win32com.client.dynamic.Dispatch(model.SketchManager._oleobj_)
            nothing = win32com.client.VARIANT(pythoncom.VT_DISPATCH, None)
            late.FullyDefineSketch(1, True, 1023, True, 1, nothing, 1, nothing, 1, 1)
            if datum is not None and active.GetConstrainedStatus() != _SW_FULLY_CONSTRAINED:
                # the datum still floats: one horizontal and one vertical dimension from the origin
                u, v = datum[2]
                for add, at in ((model.AddHorizontalDimension2, (u / 2000.0, v / 1000.0 - 0.005)),
                                (model.AddVerticalDimension2, (u / 1000.0 - 0.005, v / 2000.0))):
                    model.ClearSelection2(True)
                    self.core.ext(model).SelectByID2("Point1@Origin", "EXTSKETCHPOINT", 0, 0, 0, False, 0, None, 0)
                    datum[1].Select4(True, None)
                    add(at[0], at[1], 0)
            status = active.GetConstrainedStatus()
        finally:
            model.ClearSelection2(True)
            self.sk._close(sk)
        return {"ok": status == _SW_FULLY_CONSTRAINED, "status": status,
                "datum": datum[0] if datum else "the origin"}

    def finish_sketches(self, preview: bool = True, only_selected: bool = False, round_odd: bool = False) -> dict:
        model = self._part()
        plan, done, notes = [], [], []
        sketches = self._sketches(only_selected)
        for i, feat in enumerate(sketches):
            panel.progress("finish_sketches", i, len(sketches), feat.Name)
            sketch = binding.wrap(feat.GetSpecificFeature2(), self.core.mod.ISketch)
            loose = sketch.GetConstrainedStatus() != _SW_FULLY_CONSTRAINED
            odd = self._odd(feat) if round_odd else []
            for dim, shown, v, r in odd:
                say = f"Round {dim.GetNameForSelection()} from {num(v)} to {r}"
                if preview:
                    plan.append({"say": say})
                    continue
                angular = self._kind(shown) == _SW_ANGULAR
                dim.SetSystemValue3(math.radians(r) if angular else r / 1000.0, 2, None)  # in all configurations
                done.append({"say": say, "ok": True})
            if not loose:
                continue
            if preview:
                picked = self._datum(sketch)
                plan.append({"say": f"Fully define {feat.Name} from {picked[0] if picked else 'the origin'}"})
                continue
            try:
                out = self._define_from_datum(feat.Name)
                say = f"Fully defined {feat.Name} from {out['datum']}"
                done.append({"say": say, "ok": out["ok"], **({} if out["ok"] else {"detail": "still under defined"})})
            except SolidWorksError as exc:
                done.append({"say": f"Fully define {feat.Name}", "ok": False, "detail": str(exc)})
        if preview:
            if not plan:
                notes.append("Every sketch is already fully defined.")
            notes.append("Relations first (horizontal, vertical, equal, …), then baseline dimensions from the "
                         "datum: the biggest hole's centre, else the corner of the two longest edges; the "
                         "datum is located from the origin once. Diameters for circles.")
            return {"ok": True, "preview": True, "plan": plan, "notes": notes}
        panel.progress("finish_sketches", len(sketches), len(sketches), "Rebuilding")
        rebuilt = bool(model.ForceRebuild3(False))
        if not rebuilt:
            notes.append("The part did not rebuild cleanly afterwards: check_part names the feature.")
        notes.append("Ctrl+Z in SolidWorks takes back what this did inside the sketches.")
        good = sum(1 for d in done if d["ok"])
        return {"ok": True, "done": done, "summary": f"{good} of {len(done)} done" if done else "Nothing to do.",
                "rebuild_ok": rebuilt, "notes": notes}

    # --- name_and_sort ------------------------------------------------------------------

    def _feature_name(self, feat, style: str):
        """A name for what the feature is, or None to leave it."""
        kind = feat.GetTypeName2()
        dims = {}
        for dim, shown in self._dims(feat):
            dims.setdefault(dim.Name, self._value(dim, shown))
        first = next(iter(dims.values()), None)
        sep = " " if style == "descriptive" else "_"
        if kind == "Extrusion":
            return f"Boss{sep}{num(first)}" + (" mm" if style == "descriptive" else "") if first else "Boss"
        if kind == "ICE":
            sketch = self._sketch_of(feat)
            circles = self._sketch_circles(sketch) if sketch is not None else []
            if circles and len({round(c, 3) for c in circles}) == 1:
                d = num(circles[0])
                many = len(circles) > 1
                return (f"{len(circles)} holes Ø{d}" if many else f"Hole Ø{d}") if style == "descriptive" \
                    else (f"Holes_D{d}" if many else f"Hole_D{d}")
            return "Cut" if style != "descriptive" else "Cut"
        if kind in ("Fillet", "VarFillet", "FaceFillet"):
            return f"Fillet{sep}R{num(first)}" if first else "Fillet"
        if kind == "Chamfer":
            return f"Chamfer{sep}{num(first)}" if first else "Chamfer"
        if kind == "Revolution":
            return "Revolve"
        if kind == "RevCut":
            return "Groove"
        if kind == "Shell":
            return f"Shell{sep}{num(first)}" if first else "Shell"
        if kind in ("LPattern", "CirPattern"):
            return "Pattern"
        if kind == "MirrorPattern":
            return "Mirror"
        if kind in ("Sweep", "SweepCut"):
            return "Sweep" if kind == "Sweep" else "Sweep cut" if style == "descriptive" else "SweepCut"
        if kind in ("Blend", "BlendCut"):
            return "Loft" if kind == "Blend" else "Loft cut" if style == "descriptive" else "LoftCut"
        if kind == "Rib":
            return "Rib"
        if kind == "Draft":
            return "Draft"
        return None

    def name_and_sort(self, preview: bool = True, planes: bool = True, features: bool = True,
                      dimensions: bool = True, folders: bool = False, properties: bool = False,
                      components: bool = True, style: str = "short") -> dict:
        model = self._part()
        share = 100 if preview else 50  # looking takes the whole bar in a preview, half before renaming

        def looked(k: int, say: str):
            panel.progress("name_and_sort", share * k // 4, 100, say)
        looked(0, "Features")
        style = "descriptive" if str(style).lower().startswith("desc") else "short"
        taken = {f.Name for f in self.core.all_features(model)}
        renames = []  # (feature, new name)
        notes = []
        feats = self._features()
        new_name = {}
        if features:
            for feat in feats:
                kind = feat.GetTypeName2()
                if kind in ("ProfileFeature", "3DProfileFeature") or not is_default_name(feat.Name):
                    continue
                name = self._feature_name(feat, style)
                if name:
                    taken.discard(feat.Name)
                    new_name[feat.Name] = unique(name, taken)
                    renames.append((feat, new_name[feat.Name]))
            # sketches take the name of the feature they make
            looked(1, "Sketches")
            for feat in feats:
                if feat.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature") or not is_default_name(feat.Name):
                    continue
                users = [c for c in self._children(feat) if c.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature")]
                if not users:
                    continue
                owner = new_name.get(users[0].Name, users[0].Name)
                name = f"{owner} sketch" if style == "descriptive" else f"SK_{owner}"
                taken.discard(feat.Name)
                renames.append((feat, unique(name, taken)))
        if planes:
            looked(2, "Planes and axes")
            for feat in self._ref_geometry():
                users = self._children(feat)
                if not users:
                    continue
                user = users[0]
                if user.GetTypeName2() in ("ProfileFeature", "3DProfileFeature"):
                    made = [c for c in self._children(user) if c.GetTypeName2() not in ("ProfileFeature",)]
                    user = made[0] if made else user
                owner = new_name.get(user.Name, user.Name)
                tag = "PL" if feat.GetTypeName2() == "RefPlane" else "AX"
                name = (f"{'Plane' if tag == 'PL' else 'Axis'} for {owner}" if style == "descriptive" else f"{tag}_{owner}")
                taken.discard(feat.Name)
                renames.append((feat, unique(name, taken)))
        dim_renames = []  # (dimension, full old name, new short name)
        if dimensions:
            looked(3, "Dimensions")
            for feat in feats:
                kind = feat.GetTypeName2()
                used = {dim.Name for dim, _ in self._dims(feat)}
                for dim, shown in self._dims(feat):
                    if not _DEFAULT_DIM.match(dim.Name or ""):
                        continue
                    name = self._role(kind, dim, shown)
                    if not name:
                        continue
                    used.discard(dim.Name)
                    name = unique(name, used)
                    dim_renames.append((dim, dim.GetNameForSelection(), name))
        if folders:
            notes.append("Folders in the tree are not made yet in this version.")
        if components and int(model.GetType()) == _SW_DOC_PART:
            notes.append("Components and mates are named in assemblies only.")
        prop_plan = self._property_plan(model, "") if properties else []

        plan = [{"say": f"{f.Name} → {n}"} for f, n in renames] + \
               [{"say": f"{old} → {n}@{old.split('@', 1)[1]}"} for _, old, n in dim_renames] + \
               [{"say": say} for say, _, _ in prop_plan]
        if preview:
            if not plan:
                notes.append("Everything already has a name someone chose.")
            return {"ok": True, "preview": True, "plan": plan, "notes": notes}
        done = []
        count = max(1, len(renames) + len(dim_renames))
        for feat, name in renames:
            panel.progress("name_and_sort", 50 + 50 * len(done) // count, 100, f"Renaming {feat.Name}")
            old = feat.Name
            feat.Name = name
            done.append({"say": f"{old} → {feat.Name}", "ok": feat.Name == name})
        for dim, old, name in dim_renames:
            panel.progress("name_and_sort", 50 + 50 * len(done) // count, 100, f"Renaming {old}")
            dim.Name = name
            done.append({"say": f"{old} → {dim.GetNameForSelection()}", "ok": dim.Name == name})
        done.extend(self._apply_properties(model, prop_plan))
        model.ForceRebuild3(False)
        good = sum(1 for d in done if d["ok"])
        return {"ok": True, "done": done, "summary": f"Renamed {good} of {len(done)}" if done else "Nothing to rename.",
                "notes": notes}

    # --- fill_properties ----------------------------------------------------------------

    def _property_plan(self, model, drawn_by: str) -> list:
        """(say, key, value) for each file property that is empty now."""
        cpm = binding.wrap(self.core.ext(model).CustomPropertyManager(""), self.core.mod.ICustomPropertyManager)
        have = {k.lower(): cpm.Get6(k, False)[1] for k in (cpm.GetNames() or ())}
        title = model.GetTitle()
        stem = re.sub(r"\.(sldprt|sldasm)$", "", title, flags=re.IGNORECASE)
        words = re.sub(r"[_\-]+", " ", stem).strip()
        file_ref = title if title.lower().endswith((".sldprt", ".sldasm")) else title + ".SLDPRT"
        wanted = [
            ("PartNo", stem),
            ("Description", words[:1].upper() + words[1:]),
            ("Material", f'"SW-Material@{file_ref}"'),
            ("Weight", f'"SW-Mass@{file_ref}"'),
            ("DrawnBy", drawn_by or os.environ.get("USERNAME") or ""),
            ("DrawnDate", datetime.date.today().isoformat()),
        ]
        return [(f"Set {key} to {value}", key, value) for key, value in wanted
                if value and not str(have.get(key.lower(), "")).strip()]

    def _apply_properties(self, model, plan) -> list:
        if not plan:
            return []
        self.core.custom_properties(set={key: value for _, key, value in plan})
        cpm = binding.wrap(self.core.ext(model).CustomPropertyManager(""), self.core.mod.ICustomPropertyManager)
        names = {k.lower() for k in (cpm.GetNames() or ())}
        return [{"say": say, "ok": key.lower() in names} for say, key, _ in plan]

    def fill_properties(self, preview: bool = True, what: str = "properties", drawn_by: str = "") -> dict:
        model = self._part()
        what = (what or "properties").lower()
        if what == "variables":
            return self.make_parametric(preview)
        if what in ("design_table", "bom", "title_block"):
            label = {"design_table": "A design table (it needs Excel)", "bom": "A BOM",
                     "title_block": "A title block"}[what]
            return {"ok": True, "preview": preview, "plan": [], "done": [], "summary": "Not done.",
                    "notes": [f"{label} is not filled by this version yet. File properties are: what='properties'."]}
        plan = self._property_plan(model, drawn_by)
        if preview:
            return {"ok": True, "preview": True, "plan": [{"say": say} for say, _, _ in plan],
                    "notes": [] if plan else ["Every property is filled already."]}
        done = self._apply_properties(model, plan)
        return {"ok": True, "done": done, "summary": f"Filled {len(done)} properties" if done else "Nothing to fill.",
                "notes": ["Material and Weight are linked: they follow the part."]}

    # --- make_parametric ----------------------------------------------------------------

    def _driven_names(self) -> set:
        """Dimensions an equation already sets (lower case)."""
        out = set()
        for e in self.s._equation_entries():
            if e["name"] and "@" in e["name"]:
                out.add(e["name"].lower())
        return out

    def _globals(self) -> list:
        return [e for e in self.s._equation_entries() if e["global"] and e["name"]]

    def _candidates(self, limit: int = 40):
        """(full dimension name, variable name, value) for driving sizes no equation sets yet."""
        driven = self._driven_names()
        taken = {e["name"].lower() for e in self._globals()}
        out = []
        for feat in self._features():
            kind = feat.GetTypeName2()
            owner = feat
            if kind in ("ProfileFeature", "3DProfileFeature"):
                users = [c for c in self._children(feat) if c.GetTypeName2() not in ("ProfileFeature", "3DProfileFeature")]
                owner = users[0] if users else feat
            word = self._word(owner)
            for dim, shown in self._dims(feat):
                full = dim.GetNameForSelection()
                if dim.DrivenState != _SW_DIMENSION_DRIVING or full.lower() in driven:
                    continue
                value = self._value(dim, shown)
                if abs(value) < 1e-9:
                    continue
                role = dim.Name
                if _DEFAULT_DIM.match(role or "") and owner is feat:
                    role = self._role(kind, dim, shown) or role
                var = ident(f"{word}_{role}")
                lower = var.lower()
                i = 2
                while lower in taken:
                    var, i = ident(f"{word}_{role}_{i}"), i + 1
                    lower = var.lower()
                taken.add(lower)
                out.append((full, var, round(value, 6)))
        return out[:limit], len(out) > limit

    _WORDS = {"Extrusion": "Boss", "ICE": "Cut", "Fillet": "Fillet", "VarFillet": "Fillet", "Chamfer": "Chamfer",
              "Revolution": "Revolve", "RevCut": "Groove", "Shell": "Shell", "LPattern": "Pattern",
              "CirPattern": "Pattern", "MirrorPattern": "Mirror", "RefPlane": "Plane", "HoleWzd": "Hole",
              "ProfileFeature": "Sketch"}
    _GENERATED = re.compile(r"^(Boss|Hole|Holes|Fillet|Chamfer|Shell|SK|PL|AX)_[\dRD]")

    def _word(self, feat) -> str:
        """What a variable is named after: the feature's own name when someone chose it, else its kind
        (a name with its size in it, like Boss_12, would be wrong as soon as the size changes)."""
        name = feat.Name
        if is_default_name(name) or self._GENERATED.match(name):
            kind = feat.GetTypeName2()
            if kind == "ICE":
                sketch = self._sketch_of(feat)
                return "Hole" if sketch is not None and self._sketch_circles(sketch) else "Cut"
            return self._WORDS.get(kind, ident(kind))
        return ident(name)

    def _role(self, kind: str, dim, shown) -> str | None:
        t = self._kind(shown)
        if t == _SW_DIAMETER:
            return "Dia"
        if t == _SW_RADIAL:
            return "Radius"
        if dim.Name == "D1":
            return {"Extrusion": "Depth", "ICE": "Depth", "Fillet": "Radius", "VarFillet": "Radius",
                    "Shell": "Thickness", "Chamfer": "Distance", "Revolution": "Angle", "RevCut": "Angle"}.get(kind)
        return None

    def make_parametric(self, preview: bool = True) -> dict:
        model = self._part()
        parts = 1 if preview else 3
        panel.progress("make_parametric", 0, parts, "Finding the driving sizes")
        chosen, more = self._candidates()
        notes = []
        if more:
            notes.append("Only the first 40 sizes: run it again for the rest.")
        if preview:
            if not chosen:
                notes.append("Every driving size is already set by an equation.")
            return {"ok": True, "preview": True,
                    "plan": [{"say": f'"{var}" = {num(v)} drives {full}'} for full, var, v in chosen], "notes": notes}
        if not chosen:
            return {"ok": True, "done": [], "summary": "Nothing to do.", "notes": ["Every driving size is already set by an equation."]}
        equations = [f'"{var}" = {v}' for _, var, v in chosen] + [f'"{full}" = "{var}"' for full, var, _ in chosen]
        panel.progress("make_parametric", 1, parts, f"Writing {len(chosen)} variables")
        out = self.s.set_equations(equations)
        done = [{"say": f'"{var}" = {num(v)} drives {full}', "ok": True} for full, var, v in chosen]
        panel.progress("make_parametric", 2, parts, "Change test")
        test = self._change_test([var for _, var, _ in chosen])
        done.append({"say": "Change test: every new variable 2 % bigger, rebuilt, put back", "ok": test["ok"],
                     **({"detail": test["detail"]} if test.get("detail") else {})})
        return {"ok": True, "done": done, "summary": f"{len(chosen)} sizes are global variables now",
                "rebuild_ok": out.get("rebuild_ok"), "notes": notes}

    def _change_test(self, variables: list | None = None) -> dict:
        """Make the global variables 2 % bigger, rebuild, look for errors, put them back."""
        model = self.s._model
        eqmgr = self.s._equation_mgr()
        entries = [e for e in self._globals() if variables is None or e["name"] in variables]
        if not entries:
            return {"ok": None, "detail": "no global variables to change"}
        before = {e["index"]: eqmgr.Equation(e["index"]) for e in entries}
        try:
            for e in entries:
                eqmgr.SetEquation(e["index"], f'"{e["name"]}" = {e["value"] * 1.02}')
            eqmgr.EvaluateAll()
            ok = bool(model.ForceRebuild3(False))
            errors = [x["feature"] for x in self.core.feature_errors(model) if not x["warning"]]
        finally:
            for index, text in before.items():
                eqmgr.SetEquation(index, text)
            eqmgr.EvaluateAll()
            model.ForceRebuild3(False)
        if ok and not errors:
            return {"ok": True}
        return {"ok": False, "detail": "fails to rebuild: " + (", ".join(errors) or "the part")}

    # --- check_part ---------------------------------------------------------------------

    def check_part(self) -> dict:
        model = self._part()
        checks = []

        def checking(say: str):
            panel.progress("check_part", len(checks), 8, say)
        checking("Rebuilding")
        rebuilt = bool(model.ForceRebuild3(False))
        errors = [e for e in self.core.feature_errors(model) if not e["warning"]]
        warnings = [e for e in self.core.feature_errors(model) if e["warning"]]
        checks.append({"name": "Rebuilds without errors", "ok": rebuilt and not errors,
                       "detail": ", ".join(f"{e['feature']} ({e['error']})" for e in errors)
                       or (f"{len(warnings)} warnings" if warnings else "")})
        checking("Sketches")
        loose = self.s._under_defined_sketches()
        checks.append({"name": "Sketches fully defined", "ok": not loose, "detail": ", ".join(loose[:8])})
        checking("Material")
        try:
            material = binding.wrap(model, self.core.mod.IPartDoc).GetMaterialPropertyName2("", "")[1]
        except Exception:  # noqa: BLE001
            material = ""
        checks.append({"name": "Material set", "ok": bool(material), "detail": material or "none"})
        checking("Geometry check")
        try:
            from .ext_eval import Evaluate
            geo = Evaluate(self.core).check_geometry()
            faults = sum(b["faults"] for b in geo["bodies"])
            checks.append({"name": "Geometry check", "ok": geo["clean"], "detail": f"{faults} faults" if faults else ""})
        except Exception as exc:  # noqa: BLE001
            checks.append({"name": "Geometry check", "ok": None, "detail": str(exc)[:120]})
        checking("Equations")
        entries = self.s._equation_entries()
        broken = [e["equation"] for e in entries if e["broken"]]
        checks.append({"name": "Equations resolve", "ok": not broken, "detail": "; ".join(broken[:4])})
        checking("Key sizes")
        loose_sizes, _ = self._candidates(limit=1000)
        checks.append({"name": "Key sizes in global variables", "ok": not loose_sizes,
                       "detail": f"{len(loose_sizes)} driving sizes have no variable" if loose_sizes else ""})
        checking("Change test")
        test = self._change_test()
        checks.append({"name": "Change test", "ok": test["ok"], "detail": test.get("detail", "")})
        checking("Saved")
        path = model.GetPathName()
        checks.append({"name": "Saved", "ok": bool(path) and not model.GetSaveFlag(),
                       "detail": "never saved" if not path else ("unsaved changes" if model.GetSaveFlag() else "")})
        counted = [c for c in checks if c["ok"] is not None]
        good = sum(1 for c in counted if c["ok"])
        return {"ok": True, "checks": checks, "summary": f"{good} of {len(counted)} checks pass"}

    # --- shortcuts ----------------------------------------------------------------------

    @staticmethod
    def list_shortcuts() -> dict:
        def read(folder, draft):
            out = []
            for name in sorted(os.listdir(folder)):
                if not name.endswith(".json"):
                    continue
                try:
                    with open(os.path.join(folder, name), encoding="utf-8") as fh:
                        data = json.load(fh)
                except (OSError, ValueError):
                    continue
                out.append({"file": ("drafts/" if draft else "") + name, "name": data.get("name", name[:-5]),
                            "description": data.get("description", ""), "steps": len(data.get("steps", []))})
            return out
        return {"ok": True, "folder": shortcuts_dir(), "shortcuts": read(shortcuts_dir(), False),
                "drafts": read(shortcuts_dir("drafts"), True)}

    @staticmethod
    def save_shortcut(name: str, steps: list, description: str = "", known_tools=None) -> dict:
        if not name or not isinstance(steps, list) or not steps:
            raise SolidWorksError("A shortcut has a name and a list of steps: [{tool, args, say}].")
        clean = []
        for i, step in enumerate(steps, 1):
            if not isinstance(step, dict) or not step.get("tool"):
                raise SolidWorksError(f"Step {i} has no tool.")
            if known_tools is not None and step["tool"] not in known_tools:
                raise SolidWorksError(f"Step {i}: there is no tool '{step['tool']}'.")
            clean.append({"tool": step["tool"], "args": step.get("args") or {},
                          "say": step.get("say") or step["tool"].replace("_", " ")})
        path = os.path.join(shortcuts_dir("drafts"), slug(name) + ".json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"name": name, "description": description, "steps": clean,
                       "made": datetime.datetime.now().isoformat(timespec="seconds")}, fh, indent=2)
        return {"ok": True, "draft": path, "steps": len(clean),
                "note": "Saved as a draft: it shows in the panel's Shortcuts to add or drop."}
