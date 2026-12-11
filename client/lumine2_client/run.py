"""Real-time evaluation: send a fresh frame once the reply and action are complete."""

from collections import deque
from dataclasses import dataclass
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import time

from lumine2_client.step_log import StepLogger
from lumine2_client.cli import run_evaluation


RETRY_BACKOFF_SECONDS = 0.25
MAX_RETRY_BACKOFF_SECONDS = 2.0
INVALID_ACTION_RESET_THRESHOLD = 5
MAX_INPUT_HANDOFF_SECONDS = 0.500
MIN_HANDOFF_HOLD_SLICES = 3


@dataclass(frozen=True)
class ObservationWindow:
    captured_at: float
    expires_at: float
    focus_generation: int

    def discard_reason(self, game):
        focused, generation, _ = game.focus_state()
        if not focused or generation != self.focus_generation:
            return "game_focus_changed"
        if time.monotonic() >= self.expires_at:
            return "observation_expired"
        return None


@dataclass
class RetryBackoff:
    delay: float = 0.0
    deadline: float = 0.0

    def defer(self):
        self.delay = min(max(RETRY_BACKOFF_SECONDS, self.delay * 2), MAX_RETRY_BACKOFF_SECONDS)
        self.deadline = time.perf_counter() + self.delay
        return self.delay

    def reset(self):
        self.delay = self.deadline = 0.0

    def remaining(self):
        return max(0.0, self.deadline - time.perf_counter())


def _execute_batch(game, action, timing, window, release_keys, hold_keys, successor=None):
    def successor_ready():
        timing["action_slices_finished_monotonic"] = time.perf_counter()
        if successor is None:
            return False
        next_response, next_window = successor
        if not next_response.done():
            # A late batch can extend a deliberate hold, but cannot repeat a
            # click, wheel event, mouse delta, or an unapproved key.
            continuing = game.active_keys & (hold_keys - release_keys)
            if len(action) < MIN_HANDOFF_HOLD_SLICES:
                continuing.clear()
            for _, keys in action[-MIN_HANDOFF_HOLD_SLICES:]:
                continuing.intersection_update(keys)
            game._release_keys(game.active_keys - continuing)
            if not continuing:
                return False
            started = time.monotonic()
            deadline = min(started + MAX_INPUT_HANDOFF_SECONDS, next_window.expires_at)
            try:
                while True:
                    game._check_realtime_input()
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    if next_response.done():
                        break
                    wait((next_response,), timeout=min(0.005, remaining))
            finally:
                timing["action_input_grace_ms"] = (time.monotonic() - started) * 1000
        if next_response.cancelled() or next_response.exception() is not None:
            return False
        _, next_action, record = next_response.result()
        if (not next_action or "error" in record or record.get("action_refresh_required")
                or next_window.discard_reason(game)):
            return False
        game._release_keys(game.active_keys.difference(next_action[0][1]))
        return bool(game.active_keys)

    reason = window.discard_reason(game)
    if reason:
        game._execute_no_op_action()
        timing["discard_reason"] = reason
        return False
    timing.update(action_started_at_unix=time.time(), action_started_monotonic=time.perf_counter(),
                  action_frame_age_ms=(time.monotonic() - window.captured_at) * 1000)
    try:
        game.step(action, keep_inputs=successor_ready, focus_generation=window.focus_generation)
    finally:
        timing.update(action_finished_at_unix=time.time(), action_finished_monotonic=time.perf_counter())
        timing["action_target_duration_ms"] = len(action) * game.action_duration * 1000
        slices_finished = timing.get("action_slices_finished_monotonic", timing["action_finished_monotonic"])
        timing["action_overrun_ms"] = max(0, (
            slices_finished - timing["action_started_monotonic"]
        ) * 1000 - timing["action_target_duration_ms"])
    return True


def run_loop(game, model_client, args, fout, *, system_prompt, overlay_log=None):
    """Run inference and actions on the game capture prepared by the CLI."""
    from lumine2_client.env.game_env import GameFocusLost
    from lumine2_client.model.action_protocol import parse_output
    from lumine2_client.model.inference import infer_action, error_details, process_frame, cancelled_record

    instruction = args.instruction

    inference_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="general-game-inference")
    action_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="general-game-action")
    logger = StepLogger(fout)
    pending = pending_window = executing = queued = None
    active_record = None
    active_timing = {}
    records = deque()
    observations = {}
    requests = 0
    fresh_from = 0
    after_frame_id = None
    action_interrupted = False
    refresh_pending = False
    invalid_actions = 0
    recovery_record = None
    retry = RetryBackoff()
    started = time.perf_counter()

    def flush_records():
        # Preserve observation order for history/video readers, including an
        # inference error received before the preceding action finishes.
        while records and records[0]["action_status"] not in {"queued", "executing"}:
            if records[0].get("context_recovery_status") in {"pending", "retrying"}:
                break
            record = records[0]
            action_index = (record["observation_index"]
                            if "action_started_elapsed_ms" in record else None)
            step = record["observation_index"] + 1
            logger.submit(record, step, action_index)
            if overlay_log is not None:
                overlay_log.add_step(step, record)
            records.popleft()

    def submit_observation():
        nonlocal requests, fresh_from, after_frame_id, action_interrupted, refresh_pending
        game._check_stop()
        obs, metadata = game.observe(after_frame_id=after_frame_id)
        captured = metadata["observation_captured_monotonic"]
        window = ObservationWindow(captured, captured + game.max_frame_age_seconds,
                                   metadata["observation_focus_generation"])
        if metadata.get("focus_resumed"):
            fresh_from = requests
        observations[requests] = dict(metadata, request_queued_at_unix=time.time(), instruction=instruction,
                                      previous_action_interrupted=action_interrupted)
        options = {"previous_action_interrupted": action_interrupted}
        if refresh_pending:
            options["refresh_action"] = True
        future = inference_executor.submit(
            infer_action, model_client, obs,
            instruction, {"role": "system", "content": system_prompt},
            requests, process_frame, parse_output,
            **options,
        )
        after_frame_id = None
        action_interrupted = False
        refresh_pending = False
        requests += 1
        return future, window

    def mark_interrupted(record):
        nonlocal after_frame_id, action_interrupted
        frame_id = record["observation_frame_id"]
        after_frame_id = frame_id if after_frame_id is None else max(after_frame_id, frame_id)
        action_interrupted = True

    def discard_action(record, reason):
        nonlocal refresh_pending
        record.update(action_status="discarded", discard_reason=reason)
        mark_interrupted(record)
        refresh_pending |= bool(record.get("action_refresh_required") or record.get("refresh_action"))

    def discard_reason(record, window):
        return window.discard_reason(game) or (
            "action_sequence_interrupted" if record["observation_index"] < fresh_from else None)

    def collect_action():
        try:
            if not executing.result():
                discard_action(active_record, active_timing["discard_reason"])
                return False
        except GameFocusLost as exc:
            active_record.update(action_status="interrupted", action_error=str(exc))
            mark_interrupted(active_record)
            return False
        except BaseException as exc:
            active_record.update(action_status="interrupted",
                                 action_error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            active_record.update(active_timing)
            if "action_started_monotonic" in active_timing:
                active_record["action_started_elapsed_ms"] = (active_timing["action_started_monotonic"] - started) * 1000
            if "action_finished_monotonic" in active_timing:
                active_record["action_finished_elapsed_ms"] = (active_timing["action_finished_monotonic"] - started) * 1000
        active_record.update(action_status="executed",
                             action_completed_at_unix=active_timing["action_finished_at_unix"],
                             action_completed_elapsed_ms=active_record["action_finished_elapsed_ms"])
        return True

    def collect_response(future):
        thought, action, record = future.result()
        received_at = record.get("response_received_monotonic")
        if received_at is None:
            received_at = record["inference_finished_monotonic"]
        record.update(observations.pop(record["observation_index"], {}))
        record.update(
            response_elapsed_ms=(received_at - started) * 1000,
            action_status="inference_error" if "error" in record else "empty_action",
            has_input=any(any(delta) or keys for delta, keys in action),
        )
        records.append(record)
        if overlay_log is not None:
            overlay_log.add_thought(record["observation_index"] + 1, thought)
        return thought, action, record

    try:
        pending, pending_window = submit_observation()
        while True:
            # Pump foreground transitions even when no batch currently owns the input.
            game.focus_state()
            logger.check()
            if executing is not None and executing.done():
                if not collect_action():
                    fresh_from = requests
                executing = None
                active_record = None

            if pending is not None and pending.done():
                _, action, record = collect_response(pending)
                pending = None
                # A failed request must not insert a timed six-frame empty action.
                if "error" not in record and action:
                    invalid_actions = 0
                    retry.reset()
                    reason = ("refresh_after_reasoning" if record.get("action_refresh_required")
                              else discard_reason(record, pending_window))
                    if reason:
                        discard_action(record, reason)
                        if executing is None:
                            game._execute_no_op_action()
                    else:
                        record["action_status"] = "queued"
                        queued = (action, record, pending_window)
                else:
                    action_interrupted |= record["previous_action_interrupted"]
                    refresh_pending |= bool(record.get("refresh_action"))
                    invalid_output = ("error" not in record or
                                      (record.get("error_phase") == "parse"
                                       and record.get("retryable", False)))
                    # Retry recoverable failures until stopped or the request
                    # limit is reached; permanent errors still fail fast.
                    if not record.get("retryable", True):
                        raise RuntimeError(f"Inference stopped for a non-retryable error: "
                                           f"{record.get('error', 'Model returned no action frames')}")
                    if invalid_output:
                        invalid_actions += 1
                        record["consecutive_invalid_actions"] = invalid_actions
                        if invalid_actions >= INVALID_ACTION_RESET_THRESHOLD:
                            recovery_record = record
                            record.update(context_recovery_status="pending",
                                          context_recovery_attempts=[])
                    record["retry_delay_seconds"] = retry.defer()
                    failure_kind = "invalid model action" if invalid_output else "inference request failed"
                    print(f"Observation {record['observation_index']}: {failure_kind}; "
                          f"discarding and retrying in {retry.delay:g}s: "
                          f"{record.get('error', 'Model returned no action frames')}", flush=True)
                pending_window = None

            if pending is None and executing is None:
                if queued is not None:
                    _, record, window = queued
                    reason = discard_reason(record, window)
                    if reason:
                        discard_action(record, reason)
                        game._execute_no_op_action()
                        queued = None
                # An early reply waits for the current batch to finish. A late
                # reply ends the idle wait immediately. In both cases sample
                # NOW, before dispatching the returned action, not at reply
                # arrival or batch completion if the other is still pending.
                if (args.max_steps == 0 or requests < args.max_steps) and retry.remaining() == 0:
                    if recovery_record is not None:
                        # Both workers are idle; no request or action can race
                        # the server reset. Capture a new frame only afterwards.
                        game._execute_no_op_action()
                        attempt = {"started_at_unix": time.time()}
                        recovery_record["context_recovery_attempts"].append(attempt)
                        print("Repeated invalid actions; clearing model history and KV cache.", flush=True)
                        try:
                            model_client.reset_context()
                        except Exception as exc:
                            details = error_details(exc, "request")
                            attempt.update(error=str(exc), **details)
                            recovery_record["context_recovery_status"] = (
                                "retrying" if details["retryable"] else "failed")
                            if not details["retryable"]:
                                raise
                            retry.defer()
                            print(f"Model context reset failed; retrying in {retry.delay:g}s: {exc}", flush=True)
                        else:
                            recovery_record["context_recovery_status"] = "completed"
                            recovery_record = None
                            invalid_actions = 0
                            instruction = args.instruction
                            retry.reset()
                            print("Model context reset; capturing a new frame and continuing.", flush=True)
                        finally:
                            attempt["finished_at_unix"] = time.time()
                    if recovery_record is None:
                        pending, pending_window = submit_observation()

            if executing is None and queued is not None:
                action, record, window = queued
                queued = None
                game._check_stop()
                active_record = record
                active_timing = {}
                executing = action_executor.submit(
                    _execute_batch, game, action, active_timing, window,
                    args.handoff_release_keys, args.handoff_hold_keys,
                    (pending, pending_window) if pending is not None else None)
                active_record["action_status"] = "executing"

            flush_records()
            futures = [future for future in (pending, executing) if future is not None]
            if futures:
                # Future completion wakes this immediately; the timeout only
                # bounds stop checks while both workers are still busy.
                wait(futures, timeout=0.02, return_when=FIRST_COMPLETED)
            elif args.max_steps and requests >= args.max_steps:
                break
            else:
                # Only consecutive inference failures take this backoff path.
                # A normal late response still hands off immediately.
                game._wait(min(0.02, retry.remaining()))
    finally:
        if recovery_record is not None and recovery_record.get("context_recovery_status") in {"pending", "retrying"}:
            recovery_record["context_recovery_status"] = "cancelled"
        # Both workers share this event. Never release keys on the coordinator
        # while the action worker can still press them.
        game.stop_event.set()
        if pending is not None:
            pending.cancel()
        action_executor.shutdown(wait=True, cancel_futures=True)
        if active_record is not None and active_record["action_status"] == "executing":
            # Stop can race with a successfully completed batch. Read its real
            # outcome after the input worker has drained instead of guessing.
            try:
                collect_action()
            except BaseException:
                pass  # Status/error are logged; preserve the original exit.
        try:
            try:
                game._execute_no_op_action()
            finally:
                inference_executor.shutdown(wait=True, cancel_futures=True)
                if pending is not None and not pending.cancelled() and pending.exception() is None:
                    # Retain an already-completed late reply without executing it.
                    _, action, record = collect_response(pending)
                    if action and "error" not in record:
                        record["action_status"] = "discarded"
                elif pending is not None:
                    # An interrupted HTTP wait is still a requested step. Keep
                    # its identity and known times without inventing a reply.
                    index = requests - 1
                    record = cancelled_record(
                        model_client, index, observations.pop(index, {}),
                        cancelled=pending.cancelled())
                    records.append(record)
                for record in records:
                    if record["action_status"] == "queued":
                        record["action_status"] = "discarded"
                flush_records()
        finally:
            logger.close()


def main(argv=None):
    run_evaluation(run_loop, argv)


if __name__ == "__main__":
    main()
