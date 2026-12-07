"""Enumerate Windows game targets and bind a selection to its owning process."""

import ctypes
import os
import re
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache


@dataclass(frozen=True)
class WindowTarget:
    hwnd: int
    pid: int

    @property
    def id(self):
        return f"{self.hwnd}:{self.pid}"

    @classmethod
    def parse(cls, value):
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,20}:[0-9]{1,10}", value):
            raise ValueError("Expected a window handle and process ID in HWND:PID format")
        hwnd, pid = map(int, value.split(":"))
        if not (0 < hwnd < 1 << (8 * ctypes.sizeof(wintypes.HWND)) and 0 < pid < 1 << 32):
            raise ValueError("Invalid window handle or process ID")
        return cls(hwnd, pid)

    def is_current(self):
        return self.pid > 0 and _owner_pid(self.hwnd) == self.pid


@lru_cache(maxsize=1)
def _user32():
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    api.GetWindowThreadProcessId.restype = wintypes.DWORD
    api.IsWindowVisible.argtypes = (wintypes.HWND,)
    api.IsWindowVisible.restype = wintypes.BOOL
    api.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
    api.MonitorFromWindow.restype = wintypes.HANDLE
    api.GetWindowLongW.argtypes = (wintypes.HWND, ctypes.c_int)
    api.GetWindowLongW.restype = wintypes.LONG
    api.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
    api.GetWindowTextW.restype = ctypes.c_int
    api.GetShellWindow.argtypes = ()
    api.GetShellWindow.restype = wintypes.HWND
    return api


def _owner_pid(hwnd):
    pid = wintypes.DWORD()
    _user32().GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def list_game_windows():
    import psutil

    api = _user32()
    shell = api.GetShellWindow()
    own_pids = {os.getpid(), os.getppid()}
    get_dwm_attribute = ctypes.WinDLL("dwmapi").DwmGetWindowAttribute
    get_dwm_attribute.argtypes = (wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD)
    get_dwm_attribute.restype = wintypes.LONG
    title = ctypes.create_unicode_buffer(512)
    windows = []
    callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    @callback
    def collect(hwnd, _):
        # MONITOR_DEFAULTTONULL leaves fully off-screen windows out of the list.
        if hwnd == shell or not api.IsWindowVisible(hwnd) or not api.MonitorFromWindow(hwnd, 0):
            return True
        # Skip tool windows and windows hidden by the desktop compositor.
        if api.GetWindowLongW(hwnd, -20) & 0x80:  # GWL_EXSTYLE, WS_EX_TOOLWINDOW
            return True
        cloaked = wintypes.DWORD()
        if get_dwm_attribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
            return True
        if not api.GetWindowTextW(hwnd, title, len(title)) or not title.value.strip():
            return True
        pid = _owner_pid(hwnd)
        if not pid or pid in own_pids:
            return True
        try:
            process = psutil.Process(pid).name()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            process = ""
        windows.append({"id": WindowTarget(hwnd, pid).id, "title": title.value.strip(), "process": process})
        return True

    api.EnumWindows.argtypes = (callback, wintypes.LPARAM)
    api.EnumWindows.restype = wintypes.BOOL
    if not api.EnumWindows(collect, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return sorted(windows, key=lambda window: window["title"].casefold())
