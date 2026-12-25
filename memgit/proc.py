"""Is a process still running? Asked without touching it, on every system."""
from __future__ import annotations

import os


def pid_alive(pid: int) -> bool:
    """On Windows os.kill(pid, 0) is not a test: 0 is CTRL_C_EVENT there, so it interrupts
    the processes sharing the console (found by the first Windows test run, 2026-12-25)."""
    if pid <= 0:
        return False
    if os.name == 'nt':
        return _alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True          # it exists and belongs to someone else
    return True


def _alive_windows(pid: int) -> bool:
    import ctypes
    from ctypes import wintypes
    k = ctypes.WinDLL('kernel32', use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = k.OpenProcess(0x00100000, False, pid)              # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87                    # ERROR_INVALID_PARAMETER: no such pid
    try:
        return k.WaitForSingleObject(handle, 0) == 0x102        # WAIT_TIMEOUT: still running
    finally:
        k.CloseHandle(handle)
