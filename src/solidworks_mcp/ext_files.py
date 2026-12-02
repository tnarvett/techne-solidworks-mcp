"""A file's shape without opening it in a window (0.24.0): mesh_of_file.

For previews (a panel's 3D view of a part on disk) and for comparing a file against a mesh: the
file is opened unseen and read only when it isn't open already, its faces' triangles are taken
from SolidWorks' own tessellation, and it is closed again. SolidWorks' STL export can't do this:
it writes nothing for a document that isn't the one in front.
"""

import os
import struct
import tempfile
import uuid

from . import binding
from .errors import SolidWorksError

_PART, _ASSEMBLY = 1, 2
_OPEN_SILENT_READONLY = 1 | 2


def place(points: list, xf) -> list:
    """Move flat [x, y, z, x, y, z, ...] points (metres) by a component's transform, SolidWorks'
    16 numbers: the rotation a column at a time (0-8), the translation (9-11), the scale (12)."""
    if not xf or len(xf) < 12:
        return list(points)
    k = xf[12] if len(xf) > 12 and xf[12] else 1.0
    out = []
    for i in range(0, len(points) - len(points) % 3, 3):
        x, y, z = points[i], points[i + 1], points[i + 2]
        out += [(x * xf[0] + y * xf[3] + z * xf[6]) * k + xf[9],
                (x * xf[1] + y * xf[4] + z * xf[7]) * k + xf[10],
                (x * xf[2] + y * xf[5] + z * xf[8]) * k + xf[11]]
    return out


def write_stl(path: str, points_mm: list) -> int:
    """A binary STL of triangles given as flat x, y, z numbers, nine a triangle. Returns how many."""
    n = len(points_mm) // 9
    tmp = path + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(b"\0" * 80)
        fh.write(struct.pack("<I", n))
        for t in range(n):
            a = points_mm[t * 9: t * 9 + 9]
            u = [a[3] - a[0], a[4] - a[1], a[5] - a[2]]
            v = [a[6] - a[0], a[7] - a[1], a[8] - a[2]]
            nx, ny, nz = u[1] * v[2] - u[2] * v[1], u[2] * v[0] - u[0] * v[2], u[0] * v[1] - u[1] * v[0]
            length = (nx * nx + ny * ny + nz * nz) ** 0.5 or 1.0
            fh.write(struct.pack("<12fH", nx / length, ny / length, nz / length, *a, 0))
    os.replace(tmp, path)
    return n


class Files:
    def __init__(self, core):
        self.core = core

    def _open_unseen(self, sw, path, kind):
        sw.DocumentVisible(False, kind)
        try:
            got = sw.OpenDoc6(path, kind, _OPEN_SILENT_READONLY, "", 0, 0)
        finally:
            sw.DocumentVisible(True, kind)
        doc = got[0] if isinstance(got, tuple) else got
        return binding.wrap(doc, self.core.mod.IModelDoc2)

    def _part_points(self, model) -> list:
        return list(binding.wrap(model, self.core.mod.IPartDoc).GetTessTriangles(True) or ())

    def _points(self, doc, kind) -> tuple:
        mod = self.core.mod
        if kind == _PART:
            return self._part_points(doc), 0
        points, skipped = [], 0
        for comp in binding.wrap(doc, mod.IAssemblyDoc).GetComponents(False) or ():
            comp = binding.wrap(comp, mod.IComponent2)
            if comp.IsSuppressed() or not comp.Visible:
                continue
            model = comp.GetModelDoc2()
            if model is None:
                skipped += 1  # lightweight, or its file is missing
                continue
            if int(binding.wrap(model, mod.IModelDoc2).GetType()) != _PART:
                continue  # a sub-assembly: its parts come as components of their own
            xf = None
            for get in (lambda: comp.GetTotalTransform(True), lambda: comp.Transform2):
                try:
                    t = get()
                    if t is not None:
                        xf = list(binding.wrap(t, mod.IMathTransform).ArrayData)
                        break
                except Exception:  # noqa: BLE001 - older SolidWorks: Transform2
                    continue
            points += place(self._part_points(model), xf)
        return points, skipped

    def mesh_of_file(self, path: str, out_path: str | None = None) -> dict:
        sw = self.core.sw()
        mod = self.core.mod
        full = os.path.abspath(os.path.expandvars(os.path.expanduser(path)))
        ext = os.path.splitext(full)[1].lower()
        if ext not in (".sldprt", ".sldasm"):
            raise SolidWorksError("mesh_of_file reads a part (.sldprt) or an assembly (.sldasm).")
        if not os.path.isfile(full):
            raise SolidWorksError(f"No file at {full}.")
        kind = _ASSEMBLY if ext == ".sldasm" else _PART
        doc = binding.wrap(sw.GetOpenDocumentByName(full), mod.IModelDoc2)
        opened = doc is None
        if opened:
            doc = self._open_unseen(sw, full, kind)
            if doc is None:
                raise SolidWorksError(f"SolidWorks couldn't open {os.path.basename(full)}.")
        try:
            try:
                points, skipped = self._points(doc, kind)
            except Exception:  # noqa: BLE001
                # the first tessellation of a document opened unseen can fail once (seen on 2026
                # SP5.2 right after SolidWorks started): opened again, it reads
                if not opened:
                    raise
                sw.CloseDoc(doc.GetTitle())
                doc = self._open_unseen(sw, full, kind)
                points, skipped = self._points(doc, kind)
        finally:
            if opened and doc is not None:
                sw.CloseDoc(doc.GetTitle())
        if not points:
            raise SolidWorksError("No solid to mesh" + (": its parts are lightweight or missing." if skipped else "."))
        mm = [p * 1000.0 for p in points]
        out = os.path.abspath(os.path.expandvars(os.path.expanduser(out_path))) if out_path else \
            os.path.join(tempfile.gettempdir(), f"{os.path.splitext(os.path.basename(full))[0]}-{uuid.uuid4().hex[:8]}.stl")
        os.makedirs(os.path.dirname(out), exist_ok=True)
        count = write_stl(out, mm)
        low = [min(mm[i::3]) for i in range(3)]
        high = [max(mm[i::3]) for i in range(3)]
        result = {"ok": True, "path": out, "triangles": count,
                  "bounding_box_mm": {"min_mm": [round(v, 3) for v in low], "max_mm": [round(v, 3) for v in high],
                                      "size_mm": [round(h - l, 3) for h, l in zip(high, low)]}}
        if skipped:
            result["skipped_components"] = skipped
        return result
