"""What Windows shows of SolidWorks, read without COM (0.21.4).

When a COM call hangs, the COM thread cannot be asked why. The window list can:
it tells a real dialog from a SolidWorks that is merely busy (loading a big
assembly, rebuilding), and it shows a second SLDWORKS.exe. Used for the timeout
message and by get_status. Everything here is best-effort: off Windows, or on
any failure, it returns {} and the callers fall back to a plain message.
"""

import os
import sys


def snapshot() -> dict:
    """{'instances', 'pids', 'dialogs': [titles], 'main_title', 'main_hung', 'main_enabled'} or {}."""
    if sys.platform != "win32":
        return {}
    try:
        return _snapshot()
    except Exception:  # noqa: BLE001 - diagnostics must never add a failure of their own
        return {}


def _snapshot() -> dict:
    import ctypes
    from ctypes import wintypes

    user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    for fn in (user32.IsWindowVisible, user32.IsWindowEnabled, user32.IsHungAppWindow):
        fn.argtypes = [wintypes.HWND]
        fn.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                    ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    exe_of = {}

    def exe(pid: int) -> str:
        if pid not in exe_of:
            name = ""
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if handle:
                try:
                    buf = ctypes.create_unicode_buffer(1024)
                    size = wintypes.DWORD(1024)
                    if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                        name = buf.value
                finally:
                    kernel32.CloseHandle(handle)
            exe_of[pid] = name
        return exe_of[pid]

    def text(getter, hwnd) -> str:
        buf = ctypes.create_unicode_buffer(256)
        getter(hwnd, buf, 256)
        return buf.value

    windows = []

    def visit(hwnd, _lparam):
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if os.path.basename(exe(pid.value)).lower() == "sldworks.exe":
            windows.append({"pid": pid.value, "visible": bool(user32.IsWindowVisible(hwnd)),
                            "enabled": bool(user32.IsWindowEnabled(hwnd)),
                            "hung": bool(user32.IsHungAppWindow(hwnd)),
                            "owned": bool(user32.GetWindow(hwnd, 4)),  # GW_OWNER
                            "cls": text(user32.GetClassNameW, hwnd), "title": text(user32.GetWindowTextW, hwnd)})
        return True

    callback = enum_proc(visit)  # keep a reference for the duration of the call
    user32.EnumWindows(callback, 0)

    pids = sorted({w["pid"] for w in windows})
    seen = [w for w in windows if w["visible"]]
    mains = [w for w in seen if not w["owned"] and "solidworks" in w["title"].lower() and w["cls"] != "#32770"]
    main = mains[0] if mains else None
    dialogs = [w["title"][:80] or "(untitled)" for w in seen if w["cls"] == "#32770"]
    out = {"instances": len(pids), "pids": pids, "dialogs": dialogs,
           "executables": sorted({exe_of[p] for p in pids if exe_of.get(p)})}
    if main:
        out.update({"main_title": main["title"][:120], "main_hung": main["hung"], "main_enabled": main["enabled"]})
    return out


def describe(snap: dict | None = None) -> str:
    """One or two sentences on why SolidWorks may not be answering; '' when nothing is known."""
    snap = snapshot() if snap is None else snap
    if not snap:
        return ""
    if not snap.get("instances"):
        return "No SolidWorks process is running: start SolidWorks, then call get_status."
    parts = []
    if snap.get("dialogs"):
        titles = ", ".join(f"'{t}'" for t in snap["dialogs"][:3])
        parts.append(f"A dialog is open in SolidWorks ({titles}): answer or close it, then retry.")
    elif snap.get("main_hung"):
        parts.append("No dialog is open: SolidWorks' window is not responding, so it is still working "
                     "(loading, rebuilding or saving). Wait, then check get_status.")
    elif "main_title" in snap:
        parts.append("No dialog is open and SolidWorks' window is responding: the call itself was slow or "
                     "is stuck. Check get_status before retrying.")
    else:
        parts.append("SolidWorks has no visible window (still starting, or running in the background).")
    if snap["instances"] > 1:
        parts.append(f"{snap['instances']} SolidWorks processes are running (pids "
                     f"{', '.join(map(str, snap['pids']))}): a second, windowless one can lock files.")
    return " ".join(parts)
