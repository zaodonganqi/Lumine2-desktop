"""Send reasoning, finalized inputs and capture status to the game overlay."""

from collections import deque
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

from lumine2_client.model.action_protocol import game_input_keys


_CAPTURE_ACTIVITY = (
    ("Game input paused.", "waiting_focus"),
    ("Game focus restored.", None),
    ("Waiting for a fresh game frame.", "waiting_frame"),
    ("Game capture resumed.", None),
)


class _OverlayFeed:
    def __init__(self):
        self.lock = threading.Lock()
        self.thoughts = deque(maxlen=2)
        self.steps = deque(maxlen=6)
        self.activity = None

    def read_activity(self, text):
        for prefix, activity in _CAPTURE_ACTIVITY:
            if text.startswith(prefix):
                with self.lock:
                    self.activity = activity
                return

    def add_thought(self, step, text):
        if text := text.strip():
            with self.lock:
                self.thoughts.appendleft(f"#{step}  {text[:4096]}")

    def add_step(self, step, record):
        status = record["action_status"]
        actions = ()
        if status == "executed":
            actions = tuple((mouse, sorted(game_input_keys(keys), key=str.casefold))
                            for mouse, keys in record.get("action_string", ()))
        with self.lock:
            self.steps.appendleft({
                "step": step,
                "status": status,
                "discard_reason": record.get("discard_reason"),
                "latency_ms": record.get("inference_latency_ms"),
                "actions": actions,
            })

    def snapshot(self):
        with self.lock:
            return {"thoughts": tuple(self.thoughts), "steps": tuple(self.steps), "activity": self.activity}


class _Tee:
    def __init__(self, original, feed):
        self.original = original
        self.feed = feed

    def write(self, text):
        written = self.original.write(text)
        self.feed.read_activity(text)
        return written

    def __getattr__(self, name):
        return getattr(self.original, name)


@contextmanager
def game_log_overlay(game):
    """Publish the task history and capture status until the client exits."""
    if game.monitor_index is not None:
        raise ValueError("The log overlay requires game window capture")
    feed, stop = _OverlayFeed(), threading.Event()
    stderr = sys.stderr

    def show():
        try:
            _show_overlay(game, feed, stop)
        except Exception as exc:
            print(f"Game log overlay unavailable: {exc}", file=stderr, flush=True)

    worker = threading.Thread(target=show, name="game-log-overlay", daemon=True)
    worker.start()
    try:
        with redirect_stdout(_Tee(sys.stdout, feed)), redirect_stderr(_Tee(stderr, feed)):
            yield feed
    finally:
        stop.set()
        worker.join(timeout=3.5)


def _show_overlay(game, feed, stop):
    hwnd = game.game_hwnd
    if not hwnd:
        raise RuntimeError("game window is not attached")
    root = Path(os.environ.get("LUMINE_HOME") or Path(__file__).resolve().parents[3])
    desktop = root / "Lumine2.exe"
    if not desktop.is_file():
        raise FileNotFoundError("the packaged Lumine2 desktop host is required for the game overlay")
    process = subprocess.Popen(
        [str(desktop), "--game-overlay", str(hwnd)],
        cwd=root,
        stdin=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        previous = None
        while not stop.is_set() and process.poll() is None:
            latest = feed.snapshot()
            if latest != previous:
                try:
                    process.stdin.write(json.dumps(latest, ensure_ascii=False) + "\n")
                    process.stdin.flush()
                except BrokenPipeError:
                    break
                previous = latest
            stop.wait(0.075)
    finally:
        try:
            process.stdin.close()
        except BrokenPipeError:
            pass
        process.stdin = None
        try:
            _, stderr = process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            process.terminate()
            _, stderr = process.communicate(timeout=1)
    if not stop.is_set():
        detail = stderr.strip() or f"exit code {process.returncode}"
        raise RuntimeError(detail)
