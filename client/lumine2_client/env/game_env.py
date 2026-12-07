"""Gymnasium environment for controlling an already-running Windows game.

The operator opens the game and selects a window or a game process.
"""

import ctypes
from ctypes import wintypes
import math
import sys
import warnings
from numbers import Integral
import threading
import time

import gymnasium as gym
from gymnasium import spaces
import numpy as np

from lumine2_client.env import windows_input as inputs


MOUSE_BUTTON_MAPPING = {"LMB": "left", "MMB": "middle", "RMB": "right"}
MODIFIER_KEYS = frozenset({
    "alt", "altleft", "altright", "ctrl", "ctrlleft", "ctrlright",
    "shift", "shiftleft", "shiftright",
})
MAX_FRAME_AGE_SECONDS = 2


class GameFocusLost(RuntimeError):
    """A batch may not continue after its game window loses the foreground."""


class ForegroundWindow:
    """Track focus transitions on the coordinator, including a quick switch away and back."""

    def __init__(self, hwnd):
        import win32gui

        self.hwnd = hwnd
        self._coordinator = threading.get_ident()
        self._get_foreground = win32gui.GetForegroundWindow
        self._pump_messages = win32gui.PumpWaitingMessages
        self._state = (False, 0, time.monotonic())
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
            wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
        self._callback = callback_type(self._on_foreground)
        register = self._user32.SetWinEventHook
        register.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                             callback_type, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        register.restype = wintypes.HANDLE
        self._user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        self._user32.UnhookWinEvent.restype = wintypes.BOOL
        # EVENT_SYSTEM_FOREGROUND, WINEVENT_OUTOFCONTEXT. The coordinator pumps the callbacks.
        self._hook = register(3, 3, None, self._callback, 0, 0, 0)
        if not self._hook:
            warnings.warn("Foreground event tracking unavailable; using foreground polling", RuntimeWarning)
        self._record(self._get_foreground())

    def _record(self, hwnd):
        focused, generation, _ = self._state
        if focused != (hwnd == self.hwnd):
            self._state = (not focused, generation + 1, time.monotonic())

    def _on_foreground(self, _hook, _event, hwnd, *_):
        self._record(hwnd)

    def state(self):
        if threading.get_ident() == self._coordinator:
            if self._hook:
                self._pump_messages()
            self._record(self._get_foreground())
        focused, generation, changed_at = self._state
        # The worker also checks the real foreground before each injection.
        return focused and self._get_foreground() == self.hwnd, generation, changed_at

    def close(self):
        if self._hook:
            if not self._user32.UnhookWinEvent(self._hook):
                raise ctypes.WinError(ctypes.get_last_error())
            self._hook = None


def _open_timer():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateWaitableTimerExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR,
                                             wintypes.DWORD, wintypes.DWORD]
    kernel.CreateWaitableTimerExW.restype = wintypes.HANDLE
    kernel.SetWaitableTimer.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_longlong),
                                       wintypes.LONG, ctypes.c_void_p, ctypes.c_void_p,
                                       wintypes.BOOL]
    kernel.SetWaitableTimer.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION; SYNCHRONIZE | TIMER_MODIFY_STATE.
    handle = kernel.CreateWaitableTimerExW(None, None, 0x2, 0x100002)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return kernel, handle


class ActionTimer:
    """Event.wait-compatible, single-waiter timer owned by the environment.

    Native timed waits release the GIL. A 10ms timeout bounds checks of the
    existing Python stop Event; the timer itself wakes the thread at expiry.
    Timeout wakeups never re-arm the timer or extend its original deadline.
    close() serializes with a wait to avoid closing an in-use Windows handle.
    """

    def __init__(self):
        self._kernel = self._handle = None
        self._closed = False
        self._lock = threading.Lock()
        if sys.platform == "win32":
            try:
                self._kernel, self._handle = _open_timer()
            except OSError as exc:
                warnings.warn(f"High-resolution action timer unavailable; using Event.wait: {exc}",
                              RuntimeWarning, stacklevel=2)

    def wait(self, seconds, stop_event):
        if not math.isfinite(seconds):
            raise ValueError("Action wait must be finite")
        with self._lock:
            if self._closed:
                raise RuntimeError("Action timer is closed")
            if stop_event.is_set() or seconds <= 0:
                return stop_event.is_set()
            if self._handle is None:
                return stop_event.wait(seconds)
            # Negative relative due time, in 100ns units; one-shot timer.
            due = ctypes.c_longlong(-max(1, math.ceil(seconds * 10_000_000)))
            if not self._kernel.SetWaitableTimer(self._handle, ctypes.byref(due), 0,
                                                None, None, False):
                raise ctypes.WinError(ctypes.get_last_error())
            while not stop_event.is_set():
                result = self._kernel.WaitForSingleObject(self._handle, 10)
                if result == 0:  # WAIT_OBJECT_0
                    return stop_event.is_set()
                if result != 258:  # WAIT_TIMEOUT
                    raise ctypes.WinError(ctypes.get_last_error())
            return True

    def close(self):
        with self._lock:
            if self._handle is not None:
                if not self._kernel.CloseHandle(self._handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                self._handle = None
            self._closed = True


class GeneralGameEnv(gym.Env):
    def __init__(self, obs_fps=5, action_fps=30, monitor_index=None,
                 *, stop_event=None, process_name=None, window_target=None):
        super().__init__()
        if obs_fps <= 0 or action_fps < obs_fps:
            raise ValueError("Expected action_fps >= obs_fps > 0")
        self.obs_fps = obs_fps
        self.action_fps = action_fps
        self.action_duration = 1 / action_fps
        self.max_frame_age_seconds = MAX_FRAME_AGE_SECONDS
        self._executing_realtime = False
        self._action_focus_generation = None
        self._action_timer = None
        self.monitor_index = monitor_index
        self.observation_space = spaces.Box(low=0, high=255, shape=(1080, 1920, 3), dtype=np.uint8)
        self.active_keys = set()
        self.frame_buffer = None
        self.frame_num = 0
        self.frame_captured_monotonic = None
        self.frame_captured_at_unix = None
        self.frame_lock = threading.Lock()
        self.frame_updated = threading.Event()
        self.running = True
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.capture_closed = threading.Event()
        self.capture_error = None
        self.capture_control = None
        self.game_hwnd = None
        self.game_pid = None
        self.process_name = process_name
        self.window_target = window_target
        self._foreground = None
        self._observed_focus_generation = None

    def _check_stop(self):
        if self.stop_event.is_set():
            raise KeyboardInterrupt
        if not self.running:
            raise RuntimeError("Environment is closed")

    def _wait(self, seconds):
        if self._executing_realtime and seconds > 0 and not self.stop_event.is_set():
            if self._action_timer is None:
                self._action_timer = ActionTimer()
            stopped = self._action_timer.wait(seconds, self.stop_event)
        else:
            stopped = self.stop_event.wait(max(0, seconds))
        if stopped:
            raise KeyboardInterrupt

    def _init_capture(self):
        import windows_capture
        from windows_capture import WindowsCapture, Frame, InternalCaptureControl

        owned_frames = hasattr(windows_capture, "NativeMappedFrame")
        if self.monitor_index is None:
            if not self.game_hwnd:
                raise RuntimeError("No game window selected for capture")
            target = {"window_hwnd": self.game_hwnd}
            description = "game window"
        else:
            target = {"monitor_index": self.monitor_index}
            description = f"monitor {self.monitor_index}"

        def on_frame_arrived(frame: Frame, capture_control: InternalCaptureControl):
            try:
                self._store_frame(frame.frame_buffer, owned=owned_frames)
            except Exception as exc:
                self._capture_failed(exc)

        def on_closed():
            self.capture_closed.set()
            self.frame_updated.set()

        def start(**options):
            capture = WindowsCapture(cursor_capture=True, **target, **options)
            capture.event(on_frame_arrived)
            capture.event(on_closed)
            return capture.start_free_threaded()

        try:
            if owned_frames:
                try:
                    # Bound native staging work by the input cadence even on
                    # fast displays. Older WGC implementations keep their default.
                    self.capture_control = start(minimum_update_interval=max(1, int(1000 / self.action_fps)))
                except Exception as exc:
                    # The Windows Capture extension reports this optional API
                    # failure as a plain Exception on some Windows versions.
                    if (not isinstance(exc, (TypeError, RuntimeError, OSError))
                            and "minimum update interval" not in str(exc).casefold()):
                        raise
                    self.capture_error = None
                    self.capture_closed.clear()
                    with self.frame_lock:
                        self.frame_buffer = None
                        self.frame_updated.clear()
                    self.capture_control = start()
            else:
                self.capture_control = start()
        except Exception as exc:
            raise RuntimeError(f"Could not start capture of {description}: {exc}") from exc

    def _stop_capture(self):
        if self.capture_control is not None:
            self.capture_control.stop()
            self.capture_control = None

    def _store_frame(self, frame, *, owned=False):
        captured_monotonic, captured_at_unix = time.monotonic(), time.time()
        # The bundled capture wheel maps an owned native frame. Its NumPy view
        # holds the owner alive even after the capture callback returns.
        snapshot = frame.view() if owned else frame.copy()
        snapshot.flags.writeable = False
        with self.frame_lock:
            self.frame_buffer = snapshot
            self.frame_num += 1
            self.frame_captured_monotonic = captured_monotonic
            self.frame_captured_at_unix = captured_at_unix
            self.frame_updated.set()

    def _capture_failed(self, error):
        self.capture_error = error
        self.capture_closed.set()
        self.frame_updated.set()


    def _get_obs(self):
        return self._read_observation()[0].copy()

    def _read_observation(self, *, check_age=True, after_frame_id=None,
                          captured_after=None, focus_generation=None, on_wait=None):
        self._check_stop()
        timeout = 10 if after_frame_id is None else self.max_frame_age_seconds
        deadline = time.monotonic() + timeout
        waited = False
        stale_reported = False
        while True:
            self._check_stop()
            if focus_generation is not None and self.focus_state()[:2] != (True, focus_generation):
                raise GameFocusLost("Game focus changed while capturing")
            if self.capture_error is not None:
                raise RuntimeError(f"Screen capture failed: {self.capture_error}") from self.capture_error
            if self.capture_closed.is_set():
                raise RuntimeError("Screen capture closed")
            stale_age = None
            with self.frame_lock:
                if (self.frame_buffer is not None and
                        (after_frame_id is None or self.frame_num > after_frame_id) and
                        (captured_after is None or
                         (self.frame_captured_monotonic is not None and
                          self.frame_captured_monotonic >= captured_after))):
                    captured = self.frame_captured_monotonic
                    if captured is None or self.frame_captured_at_unix is None:
                        raise RuntimeError("Screen capture frame has no capture timestamp")
                    age = max(0, time.monotonic() - captured)
                    if check_age and age > self.max_frame_age_seconds:
                        stale_age = age
                    else:
                        return self.frame_buffer[..., :3], {
                            "observation_captured_at_unix": self.frame_captured_at_unix,
                            "observation_captured_monotonic": captured,
                            "observation_frame_id": self.frame_num,
                            "observation_age_ms": age * 1000,
                        }
                self.frame_updated.clear()
            if stale_age is not None and not stale_reported:
                stale_reported = True
                print(f"Screen capture frame is stale ({stale_age:.3f}s old); "
                      f"waiting up to {timeout:g}s for a fresh frame", flush=True)
            if not waited and on_wait is not None:
                on_wait()
                waited = True
            if time.monotonic() >= deadline:
                raise RuntimeError(f"No fresh screenshot received within {timeout:g} seconds")
            self.frame_updated.wait(0.01)

    def observe(self, *, after_frame_id=None):
        """Return the newest healthy game frame and its capture timestamps."""
        while True:
            self._pause_until_game_focused()
            focused, generation, captured_after = self.focus_state()
            if not focused:
                continue
            try:
                frame, metadata = self._read_observation(
                    after_frame_id=after_frame_id, captured_after=captured_after,
                    focus_generation=generation, on_wait=self._execute_no_op_action)
            except GameFocusLost:
                self._execute_no_op_action()
                continue
            if self.focus_state()[:2] == (True, generation):
                previous = self._observed_focus_generation
                self._observed_focus_generation = generation
                return frame, dict(metadata, observation_focus_generation=generation,
                                   focus_resumed=previous is not None and previous != generation)

    def reset(self, seed=None, options=None):
        super().reset(seed=seed)
        self._check_stop()
        self._execute_no_op_action()
        self._stop_capture()
        if self._foreground is not None:
            self._foreground.close()
        self._foreground = None
        self._observed_focus_generation = None
        self.capture_closed.clear()
        self.capture_error = None
        with self.frame_lock:
            self.frame_buffer = None
        if self.window_target is not None or self.process_name:
            self._attach_game()
            self.refocus_game_window()
        else:
            import win32gui
            import win32process

            self.game_hwnd = win32gui.GetForegroundWindow()
            if not self.game_hwnd:
                raise RuntimeError("No foreground game window; switch to the game before capture starts")
            _, self.game_pid = win32process.GetWindowThreadProcessId(self.game_hwnd)
        self._foreground = ForegroundWindow(self.game_hwnd)
        if ctypes.windll.user32.GetKeyState(0x14) & 1:
            self.active_keys.add("capslock")
            try:
                self._set_key("capslock", True)
            finally:
                self._release_keys({"capslock"})
        self._set_key('shift', False)
        self._set_key('alt', False)
        self._init_capture()
        return self._get_obs()


    def _attach_game(self):
        if self.window_target is not None:
            if not self.window_target.is_current():
                raise RuntimeError("The selected game window has closed or changed. Select it again.")
            self.game_hwnd, self.game_pid = self.window_target.hwnd, self.window_target.pid
            print(f"Attached to selected game window (HWND {self.game_hwnd}, PID {self.game_pid})", flush=True)
            return

        import psutil
        import win32gui
        import win32process

        processes = {}
        for process in psutil.process_iter(['name']):
            try:
                if (process.info['name'] or '').casefold() == self.process_name.casefold():
                    processes[process.pid] = process
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        windows = []

        def collect(hwnd, _):
            if win32gui.IsWindowVisible(hwnd):
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid in processes:
                    windows.append((pid, hwnd))
            return True

        win32gui.EnumWindows(collect, None)
        if not windows:
            raise RuntimeError(f"No visible window for running game process {self.process_name!r}")
        if len({pid for pid, _ in windows}) > 1:
            raise RuntimeError(f"Multiple games match {self.process_name!r}; keep only one instance open")
        self.game_pid, self.game_hwnd = windows[0]
        print(f"Attached to {self.process_name} (PID {self.game_pid})", flush=True)

    def refocus_game_window(self):
        """Try activating the game once at startup, then wait for the operator."""
        if self._game_has_focus():
            return False
        import pywintypes
        import win32con
        import win32gui

        if win32gui.IsIconic(self.game_hwnd):
            win32gui.ShowWindow(self.game_hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(self.game_hwnd)
        except pywintypes.error:
            # Windows may deny foreground activation even for a valid HWND.
            pass
        return self._wait_for_game_focus(2) or self._pause_until_game_focused()

    def focus_state(self):
        self._check_stop()
        if self.game_hwnd is None:
            return True, 0, 0.0
        import win32gui
        if self.window_target is not None:
            if not self.window_target.is_current():
                raise RuntimeError("The selected game window has closed or changed. Select it again.")
        elif not win32gui.IsWindow(self.game_hwnd):
            raise RuntimeError("The selected game window has closed")
        if self._foreground is not None:
            return self._foreground.state()
        return win32gui.GetForegroundWindow() == self.game_hwnd, 0, 0.0

    def _game_has_focus(self):
        return self.focus_state()[0]

    def _pause_until_game_focused(self):
        if self._game_has_focus():
            return False
        self._execute_no_op_action()
        print("Game input paused. Switch back to the game to resume, or press Ctrl+F12 to stop.", flush=True)
        self._wait_for_game_focus()
        print("Game focus restored. Capturing a fresh frame.", flush=True)
        return True

    def _wait_for_game_focus(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while not self._game_has_focus():
            if deadline is not None and time.monotonic() >= deadline:
                return False
            self._wait(0.05)
        return True

    def step(self, action, *, keep_inputs=None, focus_generation=None):
        """Execute every slice of one batch, optionally keeping inputs held.

        No observation is captured here; the coordinator in run.py takes its
        own frames. Only the action worker owns input state while a batch is
        executing. keep_inputs is called only after every slice succeeds; if
        it is absent or returns False, all inputs are released here.
        """
        retain_inputs = False
        try:
            self._executing_realtime = True
            self._action_focus_generation = focus_generation
            self._check_realtime_input()
            for slice_action in action:
                self._execute_one_step(slice_action)
            self._check_realtime_input()
            if keep_inputs is not None:
                retain_inputs = bool(keep_inputs())
        finally:
            self._executing_realtime = False
            self._action_focus_generation = None
            if not retain_inputs:
                self._execute_no_op_action()

    def _set_key(self, key, pressed):
        if key in MOUSE_BUTTON_MAPPING:
            result = inputs.set_mouse_button(MOUSE_BUTTON_MAPPING[key], pressed)
        else:
            result = inputs.set_key(key.lower(), pressed)
        if result is False or result is None:
            raise RuntimeError(f"Input {'press' if pressed else 'release'} failed for {key!r}")
        return result

    def _check_realtime_input(self):
        self._check_stop()
        if self._executing_realtime:
            focused, generation, _ = self.focus_state()
            expected = self._action_focus_generation
            if not focused or (expected is not None and generation != expected):
                raise GameFocusLost("Game focus changed during the action")

    def _execute_one_step(self, action):
        self._check_realtime_input()
        mouse, keys = action
        if (len(mouse) != 3 or any(isinstance(value, bool) or not isinstance(value, Integral)
                                   for value in mouse) or
                abs(mouse[0]) > 10_000 or abs(mouse[1]) > 10_000 or abs(mouse[2]) > 120):
            raise ValueError("Action mouse values must be bounded integers: dx/dy <= 10000, wheel <= 120")
        started = time.monotonic()
        desired = {key if key in MOUSE_BUTTON_MAPPING else key.lower() for key in keys}
        # Reserve the stop chord for the operator.
        if desired & {"ctrl", "ctrlleft", "ctrlright"}:
            desired.discard("f12")
        self._release_keys(self.active_keys - desired)
        # Real-time handoffs preserve held keys/buttons without sending a new
        # down event. Paused callers retain their existing repeat behavior.
        press_keys = desired - self.active_keys if self._executing_realtime else desired
        for key in sorted(press_keys, key=lambda key: (key not in MODIFIER_KEYS, key)):
            self._check_realtime_input()
            self.active_keys.add(key)
            self._set_key(key, True)
        x, y, wheel = mouse
        self._check_realtime_input()
        if x or y:
            result = inputs.move_mouse(x, y)
            if result is False or result is None:
                raise RuntimeError("Input mouse movement failed")
        if wheel:
            self._check_realtime_input()
            result = inputs.scroll(clicks=int(wheel))
            if result is False or result is None:
                raise RuntimeError("Input mouse wheel failed")
        # Each slice gets its own duration. Scheduler lateness must not abort
        # the batch or squeeze its remaining slices into an expired deadline.
        deadline = started + self.action_duration
        self._wait(deadline - time.monotonic())

    def _release_keys(self, keys):
        failures = {}
        for key in sorted(keys, key=lambda key: (key in MODIFIER_KEYS, key)):
            for _ in range(3):
                try:
                    if self._set_key(key, False) is False:
                        raise RuntimeError(f"Input release failed for {key!r}")
                except Exception as exc:
                    failures[key] = exc
                else:
                    self.active_keys.discard(key)
                    failures.pop(key, None)
                    break
        if failures:
            raise RuntimeError(f"Failed to release inputs: {', '.join(sorted(failures))}") from next(iter(failures.values()))

    def _execute_no_op_action(self):
        self._release_keys(self.active_keys)


    def close(self):
        self.running = False
        self.frame_updated.set()
        try:
            try:
                self._execute_no_op_action()
            finally:
                if self._action_timer is not None:
                    self._action_timer.close()
                    self._action_timer = None
        finally:
            try:
                self._stop_capture()
            finally:
                with self.frame_lock:
                    self.frame_buffer = None
                if self._foreground is not None:
                    self._foreground.close()
                    self._foreground = None
