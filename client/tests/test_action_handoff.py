"""Regressions for action timing and focus without injecting real Windows input."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import numpy as np

if sys.platform != "win32":
    raise unittest.SkipTest("Windows action environment")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lumine2_client import run
from lumine2_client.env import game_env, log_overlay
from lumine2_client.model import inference


def batch(*keys):
    return [((0, 0, 0), frozenset(keys))] * 6


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    perf_counter = time = monotonic

    def wait(self, _futures, timeout):
        self.now += timeout


class RecordedGame(game_env.GeneralGameEnv):
    def __init__(self, clock=time):
        super().__init__()
        self.clock = clock
        self.focused = True
        self.generation = 1
        self.events = []

    def focus_state(self):
        self._check_stop()
        return self.focused, self.generation, 0.0

    def _set_key(self, key, pressed):
        self.events.append((round(self.clock.monotonic() * 1000), key, pressed))
        return True


class ActionHandoffTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.game = RecordedGame(self.clock)
        self.game._wait = lambda duration: self.clock.wait((), max(0, duration))
        for obj, attribute, value in (
            (run, "time", self.clock), (game_env, "time", self.clock), (run, "wait", self.clock.wait)
        ):
            patcher = patch.object(obj, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def execute(self, action, *, arrival=None, next_action=None, error=False, window=None):
        successor = None
        if arrival is not None:
            response = SimpleNamespace(
                done=lambda: self.clock.now >= arrival,
                cancelled=lambda: False,
                exception=lambda: None,
                result=lambda: ("", next_action, {"error": "timeout"} if error else {}),
            )
            successor = (response, run.ObservationWindow(0, 2, 1))
        timing = {}
        ran = run._execute_batch(
            self.game, action, timing, window or run.ObservationWindow(0, 2, 1),
            frozenset({"w"}), frozenset({"LMB", "RMB", "alt", "w"}), successor)
        return ran, timing

    def key_events(self, name):
        return [(when, pressed) for when, key, pressed in self.game.events if key == name]

    def test_slow_successor_keeps_deliberate_holds_but_releases_walk_and_click(self):
        action = batch("w", "alt", "LMB")
        action[-1] = ((0, 0, 0), frozenset({"w", "alt", "LMB", "RMB"}))
        following = batch("w", "alt", "LMB")

        _, timing = self.execute(action, arrival=0.450, next_action=following)
        self.execute(following)

        self.assertEqual(self.key_events("LMB"), [(0, True), (650, False)])
        self.assertEqual(self.key_events("alt"), [(0, True), (650, False)])
        self.assertEqual(self.key_events("w"), [(0, True), (200, False), (450, True), (650, False)])
        self.assertEqual(self.key_events("RMB"), [(167, True), (200, False)])
        self.assertAlmostEqual(timing["action_input_grace_ms"], 250, delta=5)
        self.assertAlmostEqual(timing["action_overrun_ms"], 0)

    def test_late_failure_and_stalled_successor_release_holds(self):
        for arrival, error, released_at in ((0.450, True, 450), (3.000, False, 700)):
            with self.subTest(arrival=arrival):
                self.game.events.clear()
                self.clock.now = 0.0
                self.execute(batch("LMB"), arrival=arrival, next_action=batch("LMB"), error=error)
                self.assertEqual(self.key_events("LMB"), [(0, True), (released_at, False)])
                self.assertFalse(self.game.active_keys)

    def test_focus_transition_aborts_a_hold_even_after_focus_returns(self):
        def wait_during_switch(futures, timeout):
            self.clock.wait(futures, timeout)
            if self.clock.now >= 0.245:
                self.game.generation = 3

        with patch.object(run, "wait", wait_during_switch), self.assertRaises(game_env.GameFocusLost):
            self.execute(batch("LMB"), arrival=0.450, next_action=batch("LMB"))

        self.assertEqual(self.key_events("LMB"), [(0, True), (245, False)])
        self.assertFalse(self.game.active_keys)

    def test_stop_during_handoff_releases_inputs(self):
        def wait_until_stop(futures, timeout):
            self.clock.wait(futures, timeout)
            self.game.stop_event.set()

        with patch.object(run, "wait", wait_until_stop), self.assertRaises(KeyboardInterrupt):
            self.execute(batch("LMB"), arrival=0.450, next_action=batch("LMB"))

        self.assertEqual(self.key_events("LMB"), [(0, True), (205, False)])
        self.assertFalse(self.game.active_keys)

    def test_worker_drops_expired_batches_and_batches_from_old_focus(self):
        self.clock.now = 2.1
        ran, timing = self.execute(batch("LMB"))
        self.assertFalse(ran)
        self.assertEqual(timing["discard_reason"], "observation_expired")
        self.game.generation = 3
        ran, timing = self.execute(batch("LMB"), window=run.ObservationWindow(2.1, 4.1, 1))
        self.assertFalse(ran)
        self.assertEqual(timing["discard_reason"], "game_focus_changed")
        self.assertEqual(self.game.events, [])

    def test_modifier_is_pressed_before_and_released_after_its_key(self):
        self.execute(batch("1", "alt"))
        self.assertEqual(self.game.events, [
            (0, "alt", True), (0, "1", True), (200, "1", False), (200, "alt", False),
        ])

    def test_foreground_hook_tracks_transitions_between_two_polls(self):
        import win32gui

        user32 = SimpleNamespace(SetWinEventHook=Mock(return_value=1), UnhookWinEvent=Mock(return_value=1))
        with (patch.object(game_env.ctypes, "WinDLL", return_value=user32),
              patch.object(win32gui, "GetForegroundWindow", return_value=10),
              patch.object(win32gui, "PumpWaitingMessages") as pump):
            tracked = game_env.ForegroundWindow(10)
            try:
                before = tracked.state()

                def dispatch_queued_transitions():
                    tracked._callback(1, 3, 20, 0, 0, 0, 0)
                    tracked._callback(1, 3, 10, 0, 0, 0, 0)

                pump.side_effect = dispatch_queued_transitions
                after = tracked.state()
            finally:
                tracked.close()

        self.assertTrue(before[0] and after[0])
        self.assertEqual(after[1], before[1] + 2)
        user32.UnhookWinEvent.assert_called_once_with(1)


class EvaluationLoopTests(unittest.TestCase):
    def test_capture_waits_through_twenty_seconds_without_reusing_a_frame(self):
        for first_frame in (True, False):
            with self.subTest(first_frame=first_frame):
                clock = Clock()
                game = RecordedGame(clock)
                self.addCleanup(game.close)
                fresh = np.full((2, 3, 4), 42, dtype=np.uint8)
                if not first_frame:
                    game._store_frame(np.zeros_like(fresh))
                    game.active_keys.add("w")

                def wait_for_capture(_timeout):
                    clock.now += 1
                    self.assertLessEqual(clock.now, 20)
                    if clock.now == 20:
                        game._store_frame(fresh)

                output = io.StringIO()
                with (patch.object(game_env, "time", clock),
                      patch.object(game.frame_updated, "wait", side_effect=wait_for_capture),
                      redirect_stdout(output)):
                    if first_frame:
                        frame = game._get_obs()
                    else:
                        frame, metadata = game.observe(after_frame_id=1)
                        self.assertEqual(metadata["observation_frame_id"], 2)
                        self.assertEqual(metadata["observation_age_ms"], 0)
                        self.assertEqual(game.events, [(0, "w", False)])

                np.testing.assert_array_equal(frame, fresh[..., :3])
                self.assertEqual(clock.now, 20)
                self.assertEqual(output.getvalue().count("Waiting for a fresh game frame."), 1)
                self.assertIn("Game capture resumed.", output.getvalue())

    def test_waiting_for_capture_still_honors_stop_and_capture_closure(self):
        for event, error in (("stop_event", KeyboardInterrupt), ("capture_closed", RuntimeError)):
            with self.subTest(event=event):
                clock = Clock()
                game = RecordedGame(clock)
                self.addCleanup(game.close)
                game._store_frame(np.zeros((2, 3, 4), dtype=np.uint8))

                def end_wait(_timeout):
                    clock.now += 3
                    self.assertLessEqual(clock.now, 12)
                    if clock.now >= 12:
                        getattr(game, event).set()

                output = io.StringIO()
                with (patch.object(game_env, "time", clock),
                      patch.object(game.frame_updated, "wait", side_effect=end_wait),
                      redirect_stdout(output), self.assertRaises(error) as raised):
                    game.observe(after_frame_id=1)
                self.assertIn("Waiting for a fresh game frame.", output.getvalue())
                if event == "capture_closed":
                    self.assertEqual(str(raised.exception), "Screen capture closed")

    def test_capture_start_retries_without_interval_and_clears_failed_attempt(self):
        game = RecordedGame()
        game.game_hwnd = 123
        frame = np.zeros((2, 3, 4), dtype=np.uint8)
        control = Mock()
        calls = []

        class Capture:
            def __init__(self, **options):
                calls.append(options)
                self.options = options
                self.callbacks = {}

            def event(self, callback):
                self.callbacks[callback.__name__] = callback

            def start_free_threaded(self):
                self.callbacks["on_frame_arrived"](SimpleNamespace(frame_buffer=frame), None)
                if "minimum_update_interval" in self.options:
                    self.callbacks["on_closed"]()
                    raise Exception("Setting a minimum update interval is not supported by the Graphics Capture API")
                return control

        driver = SimpleNamespace(WindowsCapture=Capture, Frame=object, InternalCaptureControl=object,
                                 NativeMappedFrame=object)
        with patch.dict(sys.modules, windows_capture=driver):
            game._init_capture()
        self.assertIn("minimum_update_interval", calls[0])
        self.assertEqual(calls[1], {"cursor_capture": True, "window_hwnd": 123})
        self.assertFalse(game.capture_closed.is_set())
        self.assertTrue(np.shares_memory(game.observe()[0], frame))
        game.close()
        control.stop.assert_called_once()

    def test_latest_owned_frame_survives_callback_and_avoids_pixel_copy(self):
        game = RecordedGame()
        first = np.zeros((2, 3, 4), dtype=np.uint8)
        second = np.full_like(first, 42)
        game._store_frame(first, owned=True)
        observation, _ = game.observe()
        game._store_frame(second, owned=True)
        current, _ = game.observe()
        self.assertTrue(np.shares_memory(first, observation))
        self.assertTrue(np.shares_memory(second, current))
        self.assertEqual(observation.shape, (2, 3, 3))
        self.assertFalse(current.flags.writeable)
        self.assertFalse(observation.any())

    def test_thought_action_is_replaced_with_action_from_a_new_frame(self):
        game = RecordedGame()
        game.action_duration = 0
        calls = []
        args = SimpleNamespace(instruction="task", max_steps=2,
                               handoff_release_keys=frozenset(), handoff_hold_keys=frozenset())

        def observe(*, after_frame_id):
            return None, {"observation_captured_monotonic": time.monotonic(),
                          "observation_frame_id": len(calls)+1, "observation_focus_generation": 1,
                          "after": after_frame_id}

        def infer(_client, _obs, _instruction, _system, index, _process, _parse, **options):
            calls.append(options)
            return "", batch("LMB" if index == 0 else "w"), {
                "observation_index": index, "inference_finished_monotonic": time.perf_counter(),
                "inference_finished_at_unix": time.time(), "inference_status": "completed",
                "action_refresh_required": index == 0,
            }

        output = io.StringIO()
        game.observe = observe
        with patch.object(inference, "infer_action", infer):
            run.run_loop(game, object(), args, output, system_prompt="system")
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(rows[0]["discard_reason"], "refresh_after_reasoning")
        self.assertEqual(rows[1]["after"], 1)
        self.assertEqual(calls[1], {"previous_action_interrupted": True, "refresh_action": True})
        self.assertEqual([(key, down) for _, key, down in game.events], [("w", True), ("w", False)])

    def test_expired_reply_is_discarded_and_the_next_frame_executes(self):
        game = RecordedGame()
        game.action_duration = 0
        observe_after = []
        feedback = []
        args = SimpleNamespace(instruction="task", max_steps=2,
                               handoff_release_keys=frozenset(),
                               handoff_hold_keys=frozenset())

        def observe(*, after_frame_id):
            observe_after.append(after_frame_id)
            frame_id = len(observe_after)
            age = 3.7 if frame_id == 1 else 0
            return None, {"observation_captured_monotonic": time.monotonic() - age,
                          "observation_frame_id": frame_id, "observation_focus_generation": 1}

        def infer(_client, _obs, _instruction, _system, index, _process, _parse,
                  *, previous_action_interrupted):
            feedback.append(previous_action_interrupted)
            actions = [(mouse, list(keys)) for mouse, keys in batch("LMB" if index == 0 else "w")]
            return "", actions, {
                "observation_index": index, "inference_finished_monotonic": time.perf_counter(),
                "inference_finished_at_unix": time.time(), "inference_status": "completed",
                "action_string": actions, "inference_latency_ms": 400,
            }

        game.observe = observe
        output = io.StringIO()
        overlay = log_overlay._OverlayFeed()
        with patch.object(inference, "infer_action", infer):
            run.run_loop(game, object(), args, output, system_prompt="system", overlay_log=overlay)

        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(observe_after, [None, 1])
        self.assertEqual(feedback, [False, True])
        self.assertEqual([row["action_status"] for row in records], ["discarded", "executed"])
        self.assertEqual(records[0]["discard_reason"], "observation_expired")
        self.assertEqual([(key, down) for _, key, down in game.events], [("w", True), ("w", False)])
        executed, discarded = overlay.snapshot()["steps"]
        self.assertEqual((executed["step"], executed["status"], executed["latency_ms"]), (2, "executed", 400))
        self.assertEqual(executed["actions"][0], ((0, 0, 0), ["w"]))
        self.assertEqual((discarded["status"], discarded["discard_reason"]), ("discarded", "observation_expired"))
        self.assertEqual(discarded["actions"], ())
        self.assertEqual(records[0]["action_string"][0][1], ["LMB"])
