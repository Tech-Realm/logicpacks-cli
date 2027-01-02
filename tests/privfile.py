"""Is a file private to this user? POSIX: no group/other mode bits. Windows (no POSIX modes; os.stat says 0o666 for any
writable file): its DACL, read through the OS (GetFileSecurityW -> SDDL), may allow only this user, SYSTEM and the
Administrators group, and must not inherit entries from its folder.

    problem(path) -> None when private, else a sentence saying who else can read it
"""
import os
import re
import stat
import sys

IS_WIN = sys.platform.startswith("win")


def _win_sddl(path):
    import ctypes
    from ctypes import wintypes
    a32 = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    a32.GetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                     ctypes.POINTER(wintypes.DWORD)]
    a32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.ULONG)]
    info = 0x00000004 | 0x00000001                    # DACL + OWNER
    n = wintypes.DWORD()
    a32.GetFileSecurityW(path, info, None, 0, ctypes.byref(n))
    buf = ctypes.create_string_buffer(n.value or 1024)
    if not a32.GetFileSecurityW(path, info, buf, len(buf), ctypes.byref(n)):
        raise OSError(ctypes.get_last_error(), "GetFileSecurityW failed", path)
    out = wintypes.LPWSTR()
    if not a32.ConvertSecurityDescriptorToStringSecurityDescriptorW(buf, 1, info, ctypes.byref(out), None):
        raise OSError(ctypes.get_last_error(), "ConvertSecurityDescriptorToStringSecurityDescriptorW failed", path)
    try:
        return out.value
    finally:
        k32.LocalFree(out)


def _sid(s):
    """An SDDL trustee as a plain SID string: SDDL writes well-known ones as two letters (SY, BA; LA when this user is
    the built-in Administrator, as on the CI runners)."""
    if s.startswith("S-"):
        return s
    import ctypes
    from ctypes import wintypes
    a32 = ctypes.WinDLL("advapi32", use_last_error=True)
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.LocalFree.argtypes = [wintypes.HLOCAL]
    a32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    a32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    p = ctypes.c_void_p()
    if not a32.ConvertStringSidToSidW(s, ctypes.byref(p)):
        return s
    try:
        out = wintypes.LPWSTR()
        if not a32.ConvertSidToStringSidW(p, ctypes.byref(out)):
            return s
        try:
            return out.value
        finally:
            k32.LocalFree(out)
    finally:
        k32.LocalFree(p)


def problem(path):
    if not IS_WIN:
        m = stat.S_IMODE(os.stat(path).st_mode)
        return None if m & 0o077 == 0 else "mode %o: readable by group/others" % m
    from lp import util
    me = util._win_user_sid()
    sddl = _win_sddl(path)
    dacl = sddl.split("D:", 1)[1] if "D:" in sddl else ""
    flags = dacl.split("(", 1)[0]
    if "P" not in flags:
        return "DACL inherits from its folder (%s)" % sddl
    allowed = {me, "S-1-5-18", "S-1-5-32-544"}         # this user, SYSTEM, Administrators
    others = []
    for ace in re.findall(r"\(([^)]*)\)", dacl):
        parts = ace.split(";")
        if len(parts) >= 6 and parts[0] in ("A", "OA") and parts[5] != "OW" and _sid(parts[5]) not in allowed:
            others.append(parts[5])
    return "DACL lets others in: %s (%s)" % (", ".join(others), sddl) if others else None
