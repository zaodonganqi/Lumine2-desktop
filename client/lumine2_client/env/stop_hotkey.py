"""Ctrl+F12 stop hotkey and the stop event shared by every worker."""

import ctypes
import os
import queue
import threading

# Named Windows event that another process (the local panel) can signal to stop the run
# through the same path as the hotkey: keys are released by the normal shutdown code.
STOP_EVENT_ENV = "LUMINE_STOP_EVENT"
_SYNCHRONIZE = 0x00100000


def _open_external_stop_event():
    name = os.environ.get(STOP_EVENT_ENV, "").strip()
    if not name:
        return None, None
    kernel32 = ctypes.windll.kernel32
    kernel32.OpenEventW.restype = ctypes.c_void_p
    kernel32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    handle = kernel32.OpenEventW(_SYNCHRONIZE, 0, name)
    return (handle, kernel32) if handle else (None, None)


class StopController:
    def __init__(self):
        self.event = threading.Event()
        self.closed = threading.Event()
        self.thread = None

    def __enter__(self):
        get_key_state = ctypes.windll.user32.GetAsyncKeyState
        external, kernel32 = _open_external_stop_event()
        self._external = (external, kernel32) if external is not None else None

        def watch():
            while not self.closed.wait(0.01):
                if external is not None and kernel32.WaitForSingleObject(ctypes.c_void_p(external), 0) == 0:
                    self.event.set()
                    return
                if get_key_state(0x11) & 0x8000 and get_key_state(0x7B) & 0x8000:
                    self.event.set()
                    return

        self.thread = threading.Thread(target=watch, name="general-game-stop", daemon=True)
        self.thread.start()
        return self

    def check(self):
        if self.event.is_set():
            raise KeyboardInterrupt

    def wait(self, seconds):
        if self.event.wait(max(0, seconds)):
            raise KeyboardInterrupt

    def call(self, function, *args, **kwargs):
        """Abandon a pending HTTP call on stop; its result cannot execute actions."""
        self.check()
        result = queue.Queue(maxsize=1)

        def request():
            try:
                result.put((True, function(*args, **kwargs)))
            except BaseException as exc:
                result.put((False, exc))

        threading.Thread(target=request, name="general-game-model", daemon=True).start()
        while True:
            self.check()
            try:
                success, value = result.get(timeout=0.02)
            except queue.Empty:
                continue
            self.check()
            if not success:
                raise value
            return value

    def __exit__(self, *_):
        self.closed.set()
        if self.thread:
            self.thread.join(timeout=1)
        external = getattr(self, "_external", None)
        if external is not None:
            external[1].CloseHandle(ctypes.c_void_p(external[0]))
            self._external = None
