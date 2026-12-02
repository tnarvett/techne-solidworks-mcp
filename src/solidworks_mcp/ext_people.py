"""Tools for a person and an AI working on one model together (0.22.0).

get_selection reads what the person has selected; point_at selects and zooms so the person sees
what the AI means; undo_steps / undo_to reverse the AI's last steps from their step records;
solidworks_session lists, closes and restarts SolidWorks and loads add-ins. ask_user and
show_user (in ext_server) go through panel.py and need no COM.
"""

import os
import subprocess
import sys
import time

from . import binding, telemetry
from .errors import SolidWorksError
from .ext_core import enum_name

_SW_DOC_PART = 1

# swSelectType_e names that matter to a person; others keep their enum name.
_PLAIN = {
    "swSelFACES": "face", "swSelEDGES": "edge", "swSelVERTICES": "vertex", "swSelDATUMPLANES": "plane",
    "swSelDATUMAXES": "axis", "swSelDATUMPOINTS": "point", "swSelSKETCHES": "sketch",
    "swSelSKETCHSEGS": "sketch segment", "swSelSKETCHPOINTS": "sketch point", "swSelBODYFEATURES": "feature",
    "swSelCOMPONENTS": "component", "swSelDIMENSIONS": "dimension", "swSelMATES": "mate",
    "swSelSOLIDBODIES": "body", "swSelEXTSKETCHPOINTS": "origin point",
}


def _mm(values):
    return [round(float(v) * 1000.0, 4) for v in values]


class People:
    def __init__(self, core):
        self.core = core
        self.s = core.s

    # --- the document the person is looking at -----------------------------------

    def _active(self):
        """SolidWorks' active document, made the current one (the person may have switched)."""
        sw = self.core.sw()
        active = binding.wrap(sw.ActiveDoc, self.core.mod.IModelDoc2)
        if active is None:
            raise SolidWorksError("No document is open in SolidWorks.")
        self.s._model = active
        return active

    # --- selection ---------------------------------------------------------------------

    def get_selection(self) -> dict:
        """What is selected in SolidWorks now, each item with an entity spec the other tools take."""
        with self.core.reading():
            model = self._active()
            sm = self.core.selmgr(model)
            count = int(sm.GetSelectedObjectCount2(-1))
            items = [self._describe(sm, i) for i in range(1, count + 1)]
        return {"ok": True, "document": model.GetTitle(), "count": count, "items": items}

    def _describe(self, sm, i: int) -> dict:
        code = int(sm.GetSelectedObjectType3(i, -1))
        enum = enum_name("swSelectType_e", code)
        kind = _PLAIN.get(enum, enum)
        item = {"index": i, "type": kind}
        try:
            point = sm.GetSelectionPoint2(i, -1)
            if point and any(abs(c) > 0 for c in point):
                item["point_mm"] = _mm(point[:3])
        except Exception:  # noqa: BLE001
            pass
        obj = sm.GetSelectedObject6(i, -1)
        mod = self.core.mod
        try:
            if kind == "face":
                face = binding.wrap(obj, mod.IFace2)
                feat = binding.wrap(face.GetFeature(), mod.IFeature)
                if feat is not None:
                    item["feature"] = feat.Name
                item["area_mm2"] = round(float(face.GetArea()) * 1e6, 3)
                surface = binding.wrap(face.GetSurface(), mod.ISurface)
                if surface is not None and surface.IsPlane():
                    params = surface.PlaneParams
                    item["surface"] = "plane"
                    item["normal"] = [round(float(v), 4) for v in params[:3]]
                elif surface is not None and surface.IsCylinder():
                    params = surface.CylinderParams
                    item["surface"] = "cylinder"
                    item["diameter_mm"] = round(float(params[6]) * 2000.0, 4)
                    item["axis"] = [round(float(v), 4) for v in params[3:6]]
                if "point_mm" in item:
                    item["spec"] = {"face_at": item["point_mm"]}
            elif kind == "edge":
                edge = binding.wrap(obj, mod.IEdge)
                if "point_mm" in item:
                    item["spec"] = {"edge_at": item["point_mm"]}
                curve = binding.wrap(edge.GetCurve(), mod.ICurve)
                if curve is not None and curve.IsCircle():
                    item["diameter_mm"] = round(float(curve.CircleParams[6]) * 2000.0, 4)
            elif kind == "vertex":
                vertex = binding.wrap(obj, mod.IVertex)
                item["point_mm"] = _mm(vertex.GetPoint()[:3])
                item["spec"] = {"vertex_at": item["point_mm"]}
            elif kind in ("feature", "plane", "axis", "sketch", "point"):
                feat = binding.wrap(obj, mod.IFeature)
                item["name"] = feat.Name
                item["feature_type"] = feat.GetTypeName2()
                item["spec"] = {"plane": feat.Name} if kind == "plane" else {"feature": feat.Name}
            elif kind == "sketch segment":
                seg = binding.wrap(obj, mod.ISketchSegment)
                sketch = binding.wrap(seg.GetSketch(), mod.ISketch)
                feat = binding.wrap(sketch, mod.IFeature) if sketch is not None else None
                item["name"] = seg.GetName()
                if feat is not None:
                    item["sketch"] = feat.Name
                    item["spec"] = {"segment": item["name"], "sketch": feat.Name}
            elif kind == "component":
                comp = binding.wrap(obj, mod.IComponent2)
                item["name"] = comp.Name2
            elif kind == "dimension":
                disp = binding.wrap(obj, mod.IDisplayDimension)
                dim = binding.wrap(disp.GetDimension2(0), mod.IDimension)
                item["name"] = dim.FullName
                item["value"] = round(float(dim.SystemValue) * 1000.0, 6)
        except Exception as exc:  # noqa: BLE001 - describe what can be read
            item["note"] = f"partly read: {exc}"
        return item

    def point_at(self, items: list, zoom: bool = True, note: str | None = None) -> dict:
        """Select `items` (entity specs) in SolidWorks and zoom to them so the person sees them."""
        model = self._active()
        done = self.core.select(items or [], False, model)
        if zoom and done:
            try:
                model.ViewZoomToSelection()
            except Exception:  # noqa: BLE001
                pass
        model.GraphicsRedraw2()
        return {"ok": True, "selected": done, "zoomed": bool(zoom and done), "note": note}

    # --- undo from step records ------------------------------------------------------------

    def _steps(self, doc: str, saved=None):
        """This document's undoable steps, newest first: telemetry lines with changes that were
        not undone yet (an undo writes the call ids it reversed). Only steps made in this
        SolidWorks process count: a new Part1 after a restart is another part with the same
        title, and feature ids start over in it. Steps made under an earlier title of the same
        part (Part2 before it was saved as shishi.SLDPRT) are its steps too (0.24.0).

        `saved` (0.24.0): step records a panel kept inside the part file, from earlier sessions.
        Feature ids are kept in the file, so these can be undone too; ids that now belong to a
        different kind of feature are left alone (see _reverse)."""
        lines = telemetry._read(telemetry.telemetry_path(), 5000)
        try:
            pid = int(self.s._ensure().GetProcessID())
        except Exception:  # noqa: BLE001
            pid = None
        names = self._titles(doc, lines, pid)
        extra = [e for e in (saved or []) if isinstance(e, dict)]
        undone = set()
        for e in lines + extra:
            undone.update(e.get("undid") or [])
        out, seen = [], set()
        for e in reversed(lines):
            ch = e.get("changes")
            if not ch or ch.get("doc") not in names or not e.get("ok", True) or e.get("call_id") in undone:
                continue
            if ch.get("pid") != pid:
                continue
            if self._undoable(e, ch):
                out.append(e)
                seen.add(e.get("call_id"))
        for e in extra:
            ch = e.get("changes")
            if not isinstance(ch, dict) or not e.get("call_id") or e.get("call_id") in seen:
                continue
            if not e.get("ok", True) or e.get("call_id") in undone:
                continue
            if self._undoable(e, ch):
                out.append(e)
                seen.add(e.get("call_id"))
        out.sort(key=lambda e: str(e.get("t") or ""), reverse=True)  # stable: same second keeps its order
        return out

    @staticmethod
    def _undoable(e: dict, ch: dict) -> bool:
        if not (ch.get("added") or ch.get("renamed") or "equations_before" in ch):
            return False  # it only deleted features: nothing here can bring them back
        return e.get("tool") not in ("undo_steps", "undo_to")

    @staticmethod
    def _titles(doc: str, lines: list, pid) -> set:
        """`doc` and the titles the same part had before in this SolidWorks process, from the
        "retitled" records a Save As leaves (0.24.0)."""
        names = {doc}
        grew = True
        while grew:
            grew = False
            for e in lines:
                r = e.get("retitled")
                if isinstance(r, dict) and r.get("pid") == pid and r.get("to") in names and r.get("from") \
                        and r["from"] not in names:
                    names.add(r["from"])
                    grew = True
        return names

    def undo_steps(self, count: int = 1, saved: list | None = None) -> dict:
        """Reverse the last `count` steps made in the active part (features added, renamed,
        equations changed), newest first."""
        model = self._active()
        if int(model.GetType()) != _SW_DOC_PART:
            raise SolidWorksError("Undo by steps works on parts. For an assembly, restore a checkpoint.")
        steps = self._steps(model.GetTitle(), saved)[:max(1, int(count))]
        return self._reverse(model, steps)

    def undo_to(self, call_id: str, saved: list | None = None) -> dict:
        """Reverse every step in the active part made after (and including) `call_id`."""
        model = self._active()
        steps = self._steps(model.GetTitle(), saved)
        ids = [e.get("call_id") for e in steps]
        if call_id not in ids:
            raise SolidWorksError(f"No undoable step {call_id} in '{model.GetTitle()}'. "
                                  f"The newest are: {', '.join(i for i in ids[:6] if i) or 'none'}.")
        return self._reverse(model, steps[:ids.index(call_id) + 1])

    def _feature_by_id(self, model, fid: int):
        for feat in self.s._history():
            if int(feat.GetID()) == fid:
                return feat
        return None

    def _reverse(self, model, steps: list) -> dict:
        if not steps:
            return {"ok": True, "undid": [], "note": "Nothing to undo in this part."}
        ext = binding.wrap(model.Extension, self.core.mod.IModelDocExtension)
        undid, notes = [], []
        for step in steps:
            ch = step["changes"]
            for added in reversed(ch.get("added", [])):
                feat = self._feature_by_id(model, int(added["id"]))
                if feat is None:
                    continue
                kind = added.get("type")
                if kind and feat.GetTypeName2() != kind:
                    # an id from another session that now names something else: never delete that
                    notes.append(f"Left '{feat.Name}': it is not the {kind} that step made.")
                    continue
                model.ClearSelection2(True)
                if feat.Select2(False, 0):
                    ext.DeleteSelection2(1)  # swDelete_Absorbed: the sketch under a feature goes with it
            for ren in ch.get("renamed", []):
                feat = self._feature_by_id(model, int(ren["id"]))
                if feat is not None:
                    feat.Name = ren["from"]
            if "equations_before" in ch:
                self._restore_equations(ch["equations_before"])
            for gone in ch.get("removed", []):
                notes.append(f"'{gone['name']}' was deleted by that step and can't be brought back here "
                             f"(restore a checkpoint).")
            undid.append(step["call_id"])
        model.ClearSelection2(True)
        model.ForceRebuild3(False)
        return {"ok": True, "undid": undid, "steps": [s.get("say") or s.get("tool") for s in steps],
                "notes": notes}

    def _restore_equations(self, texts: list) -> None:
        eqmgr = self.s._equation_mgr()
        for i in range(eqmgr.GetCount() - 1, -1, -1):
            eqmgr.Delete(i)
        for i, text in enumerate(texts):
            eqmgr.Add2(i, text, True)

    # --- SolidWorks itself ----------------------------------------------------------------

    def solidworks_session(self, action: str = "instances", addin: str | None = None) -> dict:
        """instances | load_addin | unload_addin | addin_loaded | close | restart."""
        action = (action or "instances").lower()
        if action == "instances":
            return {"ok": True, "instances": _instances(), "attached_pid": self._pid()}
        if action in ("load_addin", "unload_addin", "addin_loaded"):
            if not addin:
                raise SolidWorksError("Give addin: the add-in's DLL path (load/unload) or its CLSID {…} (addin_loaded).")
            sw = self.core.sw()
            if action == "addin_loaded":
                return {"ok": True, "loaded": sw.GetAddInObject(addin) is not None}
            if action == "load_addin":
                if not os.path.isfile(addin):
                    raise SolidWorksError(f"No add-in DLL at {addin}. load_addin takes the DLL path, not the CLSID.")
                code = int(sw.LoadAddIn(addin))
            else:
                code = int(sw.UnloadAddIn(addin))
            return {"ok": code in (0, 2), "code": code, "meaning": enum_name("swLoadAddinError_e", code),
                    "note": "A 0 from LoadAddIn does not prove the add-in started: check addin_loaded with its CLSID."}
        if action in ("close", "restart"):
            sw = self.core.sw()
            dirty = self._unsaved(sw)
            if dirty:
                raise SolidWorksError(f"Not closing SolidWorks: these have unsaved changes: {', '.join(dirty)}. "
                                      "Save or close them first.")
            exe = str(sw.GetExecutablePath())
            if action == "restart":
                _start_detached(os.path.join(exe, "SLDWORKS.exe"), delay_s=8)
            sw.ExitApp()
            self.s._sw = self.s._model = None
            return {"ok": True, "action": action,
                    "note": "SolidWorks is closing" + ("; it starts again in about 10 s (allow a minute to load)."
                                                       if action == "restart" else ".")}
        raise SolidWorksError("action is one of instances, load_addin, unload_addin, addin_loaded, close, restart.")

    def _pid(self):
        try:
            return int(self.core.sw().GetProcessID())
        except Exception:  # noqa: BLE001
            return None

    def _unsaved(self, sw) -> list:
        out = []
        doc = binding.wrap(sw.GetFirstDocument(), self.core.mod.IModelDoc2)
        while doc is not None:
            try:
                if doc.GetSaveFlag():
                    out.append(doc.GetTitle())
            except Exception:  # noqa: BLE001
                pass
            doc = binding.wrap(doc.GetNext(), self.core.mod.IModelDoc2)
        return out


def _instances() -> list:
    """Every SLDWORKS.exe with its pid, start time and window title. Windows only."""
    if sys.platform != "win32":
        return []
    script = ("Get-CimInstance Win32_Process -Filter \"Name='SLDWORKS.exe'\" | ForEach-Object { "
              "$p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue; "
              "[pscustomobject]@{pid=$_.ProcessId; started=$_.CreationDate.ToString('s'); "
              "window=$p.MainWindowTitle; memory_mb=[int]($p.WorkingSet64/1MB)} } | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=30,
                             creationflags=0x08000000).stdout.decode("utf-8", "replace").strip()
        import json
        data = json.loads(out) if out else []
        return data if isinstance(data, list) else [data]
    except Exception:  # noqa: BLE001
        return []


def _start_detached(exe: str, delay_s: int = 0) -> None:
    """Start a program outside this process tree (through WMI), so it outlives this server and
    is not inside Claude desktop's package (whose registry view other programs don't share)."""
    command = f'cmd /c timeout /t {int(delay_s)} /nobreak >nul & start "" "{exe}"'
    script = ("Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments "
              "@{CommandLine='" + command.replace("'", "''") + "'} | Out-Null")
    subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, timeout=30,
                   creationflags=0x08000000)
    time.sleep(0.5)
