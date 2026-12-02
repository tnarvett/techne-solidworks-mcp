"""Techne audit tools: sort an assembly's parts by how they were made.

audit_assembly answers "what in this assembly still needs modelling?" in one call:
each unique part is native (modelled here), partly native, a clean import (an
imported B-rep with few faces: usable as is), mesh-converted (a mesh turned into
a B-rep: thousands of planar facets, needs a rebuild), surface-only, or missing
(SolidWorks could not find or load it, with the path it looked for).

Built for the CBR600RR rebuild (2026-11-24): the same answer took an ad-hoc
run_api_script, and open_assembly did not report the four missing references.
Face counts come from IBody2.GetFaceCount (one call per body); faces are never
walked one by one, which timed out on 10k-face mesh bodies.
"""

import os

from . import binding

# Feature types that hold imported geometry (no modelling history behind them).
IMPORT_TYPES = frozenset({"BaseBody", "RefSurface", "ImportFeature", "MeshBody", "MeshBrep", "GraphicsBody"})

# Tree items that are not modelling: folders, reference geometry, sketches.
NON_MODELLING = frozenset({
    "OriginProfileFeature", "RefPlane", "RefAxis", "RefPoint", "CoordSys", "ProfileFeature",
    "3DProfileFeature", "DetailCabinet", "Attribute", "Reference", "MateGroup",
})

CATEGORIES = ("missing", "not_loaded", "mesh_converted", "surface_only", "clean_import",
              "partly_native", "native", "empty")

_SW_DOC_PART, _SW_DOC_ASSEMBLY = 1, 2
_SW_OPEN_SILENT, _SW_OPEN_READONLY = 1, 2


def is_modelling(type_name: str) -> bool:
    return not (type_name in NON_MODELLING or type_name.endswith("Folder"))


def classify(types: dict, solids: int, sheets: int, max_faces: int, threshold: int) -> str:
    """Pure: the category of one loaded part from its feature types and bodies."""
    imported = sum(n for t, n in types.items() if t in IMPORT_TYPES)
    modelled = sum(n for t, n in types.items() if t not in IMPORT_TYPES and is_modelling(t))
    if solids == 0 and sheets == 0:
        return "empty"
    if not imported:
        return "native"
    if solids == 0:
        return "surface_only"
    if modelled:
        return "partly_native"
    return "mesh_converted" if max_faces >= threshold else "clean_import"


def summarize(parts: list) -> dict:
    """Pure: counts per category and the names in each, in CATEGORIES order."""
    out = {}
    for cat in CATEGORIES:
        names = sorted(p["name"] for p in parts if p["category"] == cat)
        if names:
            out[cat] = {"count": len(names), "parts": names}
    return out


def part_facts(model, mod, wrap=binding.wrap) -> dict:
    """Feature-type counts, bodies, faces and bounding box of a loaded part (COM)."""
    types = {}
    feat = wrap(model.FirstFeature(), mod.IFeature)
    while feat is not None:
        t = feat.GetTypeName2()
        if is_modelling(t):
            types[t] = types.get(t, 0) + 1
        feat = wrap(feat.GetNextFeature(), mod.IFeature)
    part = wrap(model, mod.IPartDoc)
    solids = sheets = faces = max_faces = 0
    box = None
    for kind in (0, 1):
        for body in part.GetBodies2(kind, False) or ():
            body = wrap(body, mod.IBody2)
            n = int(body.GetFaceCount())
            faces += n
            max_faces = max(max_faces, n)
            if kind == 0:
                solids += 1
            else:
                sheets += 1
            b = body.GetBodyBox()
            if b:
                b = [v * 1000.0 for v in b]
                box = b if box is None else [min(box[0], b[0]), min(box[1], b[1]), min(box[2], b[2]),
                                             max(box[3], b[3]), max(box[4], b[4]), max(box[5], b[5])]
    return {"types": types, "solids": solids, "sheets": sheets, "faces": faces, "max_body_faces": max_faces,
            "bbox_mm": [round(v, 2) for v in box] if box else None}


def audit_assembly(sw, mod, asm_model, threshold: int = 500, open_parts: bool = False,
                   wrap=binding.wrap) -> dict:
    """Audit the open assembly asm_model (IModelDoc2). open_parts: open parts that
    are not loaded (lightweight or suppressed) silently, read-only, to classify them."""
    asm = wrap(asm_model, mod.IAssemblyDoc)
    seen = {}
    instances = {}
    for comp in asm.GetComponents(False) or ():
        comp = wrap(comp, mod.IComponent2)
        path = comp.GetPathName() or ""
        if not path.lower().endswith(".sldprt"):
            continue
        instances[path] = instances.get(path, 0) + 1
        if path in seen and seen[path]["category"] not in ("missing", "not_loaded"):
            continue
        entry = {"name": os.path.basename(path), "path": path,
                 "file_mb": round(os.path.getsize(path) / 1e6, 1) if os.path.isfile(path) else None}
        model = comp.GetModelDoc2()
        opened = False
        if model is None and entry["file_mb"] is not None and open_parts:
            ret = sw.OpenDoc6(path, _SW_DOC_PART, _SW_OPEN_SILENT | _SW_OPEN_READONLY, "", 0, 0)
            model = ret[0] if isinstance(ret, tuple) else ret
            opened = model is not None
        if model is None:
            entry["category"] = "missing" if entry["file_mb"] is None else "not_loaded"
            if entry["category"] == "missing":
                entry["note"] = "file not found where the assembly expects it"
            seen[path] = entry
            continue
        model = wrap(model, mod.IModelDoc2)
        facts = part_facts(model, mod, wrap)
        entry.update(facts)
        entry["category"] = classify(facts["types"], facts["solids"], facts["sheets"],
                                     facts["max_body_faces"], threshold)
        if opened:
            sw.CloseDoc(model.GetTitle())
        seen[path] = entry
    parts = list(seen.values())
    for p in parts:
        p["instances"] = instances.get(p["path"], 1)
    order = {c: i for i, c in enumerate(CATEGORIES)}
    parts.sort(key=lambda p: (order[p["category"]], -(p.get("max_body_faces") or 0)))
    return {"ok": True, "assembly": asm_model.GetTitle(), "unique_parts": len(parts),
            "threshold_faces": threshold, "summary": summarize(parts), "parts": parts}
