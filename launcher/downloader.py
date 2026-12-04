"""Resumable downloads with size and SHA-256 checks, for model files on Hugging Face."""
from __future__ import annotations

import hashlib
import http.client
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from localization import message

USER_AGENT = "Lumine2Launcher/1.0"
CHUNK = 1 << 20
MIN_RANGE_BYTES = 64_000_000


class Stopped(Exception):
    """The user cancelled the download; the .part file is kept for resuming."""


class Unreachable(Exception):
    """The endpoint could not be reached at all (network, DNS, timeout), not an HTTP error."""


class _RangeUnavailable(Exception):
    """The endpoint did not honor a requested HTTP byte range."""


def matches(path: Path, file: dict, should_stop=None) -> bool:
    size = file["size"]
    if not path.is_file() or path.stat().st_size != size:
        return False
    expected = file.get("sha256") or file.get("git_sha1")
    if not expected:
        return True
    if file.get("sha256"):
        digest = hashlib.sha256()
    else:
        digest = hashlib.sha1(f"blob {size}\0".encode(), usedforsecurity=False)
    with open(path, "rb") as f:
        while True:
            if should_stop and should_stop():
                raise Stopped
            block = f.read(1 << 24)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest() == expected


def _retry_wait(seconds, should_stop):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if should_stop and should_stop():
            raise Stopped
        time.sleep(0.2)


def _network_error(exc: BaseException) -> bool:
    if isinstance(exc, urllib.error.HTTPError):
        return False                      # reached the server: 404/401/403 are not "unreachable"
    if isinstance(exc, urllib.error.URLError):
        return True
    return isinstance(exc, (TimeoutError, ConnectionError))


def _range_files(dest):
    return (dest.with_name(dest.name + ".ranges.part"),
            dest.with_name(dest.name + ".ranges.json"))


def _segments(size, count):
    return [(size * index // count, size * (index + 1) // count) for index in range(count)]


def _load_ranges(dest, file):
    body, ledger = _range_files(dest)
    try:
        state = json.loads(ledger.read_text(encoding="utf-8"))
        size = file["size"]
        digest = file.get("sha256") or file.get("git_sha1")
        if state["size"] != size or state["digest"] != digest or body.stat().st_size != size:
            return None
        counts = state["counts"]
        if not isinstance(counts, list) or not 2 <= len(counts) <= 8:
            return None
        if any(type(count) is not int or not 0 <= count <= end - start
               for count, (start, end) in zip(counts, _segments(size, len(counts)))):
            return None
        return counts
    except (OSError, KeyError, TypeError, ValueError):
        return None


def partial_bytes(path: Path, file: dict) -> int:
    ranges = _load_ranges(path, file)
    if ranges is not None:
        return sum(ranges)
    try:
        size = path.with_name(path.name + ".part").stat().st_size
        return size if size <= file["size"] else 0
    except OSError:
        return 0


def _open_range(url, start, end, size):
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Accept-Encoding": "identity", "Range": f"bytes={start}-{end - 1}",
    })
    try:
        response = urllib.request.urlopen(request, timeout=8)
    except urllib.error.HTTPError as error:
        if error.code in (400, 416):
            error.close()
            raise _RangeUnavailable from error
        raise
    expected = f"bytes {start}-{end - 1}/{size}"
    if response.status != 206 or response.headers.get("Content-Range", "").lower() != expected:
        response.close()
        raise _RangeUnavailable
    return response


def _download_ranges(url, dest, file, connections, progress, should_stop, attempts, on_phase):
    size = file["size"]
    counts = _load_ranges(dest, file)
    body, ledger = _range_files(dest)
    if on_phase:
        on_phase("downloading")
    if counts is None:
        for attempt in range(1, attempts + 1):
            if should_stop and should_stop():
                raise Stopped
            try:
                with _open_range(url, 0, 1, size):
                    break
            except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                if attempt == attempts or (isinstance(error, urllib.error.HTTPError)
                                           and error.code in (401, 403, 404)):
                    raise
                _retry_wait(2 ** attempt, should_stop)
        counts = [0] * min(connections, 8)
        with body.open("wb") as stream:
            # Reserve one working file shared by the ranges. Joining separate
            # chunks would require a second copy of the entire wheel or shard.
            stream.truncate(size)

    pending = ledger.with_suffix(".json.pending")
    progress_lock = threading.Lock()
    abort = threading.Event()
    last = time.monotonic()
    last_bytes = sum(counts)

    def stopped():
        return abort.is_set() or bool(should_stop and should_stop())

    def save_ledger():
        pending.write_text(json.dumps({"size": size, "digest": file.get("sha256") or file.get("git_sha1"),
                                      "counts": counts}), encoding="utf-8")
        pending.replace(ledger)

    def received(index, amount):
        nonlocal last, last_bytes
        with progress_lock:
            counts[index] += amount
            now = time.monotonic()
            if now - last >= .5:
                total = sum(counts)
                save_ledger()
                if progress:
                    progress(total, size, (total - last_bytes) / (now - last))
                last, last_bytes = now, total

    def fetch(index, start, end):
        for attempt in range(1, attempts + 1):
            if stopped():
                raise Stopped
            position = start + counts[index]
            if position == end:
                return
            try:
                with _open_range(url, position, end, size) as response, body.open("r+b", buffering=0) as stream:
                    stream.seek(position)
                    while position < end:
                        if stopped():
                            raise Stopped
                        data = response.read1(min(CHUNK, end - position))
                        if not data:
                            raise OSError(message("download.earlyClose"))
                        amount = stream.write(data)
                        if not amount:
                            raise OSError(message("download.segmentWrite"))
                        received(index, amount)
                        position += amount
                        if amount != len(data):
                            raise OSError(message("download.shortWrite"))
                return
            except (urllib.error.URLError, OSError, http.client.HTTPException) as error:
                if attempt == attempts or (isinstance(error, urllib.error.HTTPError)
                                           and error.code in (401, 403, 404)):
                    raise
                _retry_wait(2 ** attempt, stopped)

    if progress:
        progress(last_bytes, size, 0.0)
    try:
        with ThreadPoolExecutor(max_workers=len(counts)) as workers:
            futures = [workers.submit(fetch, i, start, end)
                       for i, (start, end) in enumerate(_segments(size, len(counts))) if counts[i] < end - start]
            try:
                for future in as_completed(futures):
                    future.result()
            except BaseException:
                abort.set()
                raise
    finally:
        save_ledger()

    if stopped():
        raise Stopped
    if progress:
        progress(size, size, 0.0)
    if on_phase:
        on_phase("verifying")
    if not matches(body, file, should_stop):
        body.unlink()
        ledger.unlink(missing_ok=True)
        raise OSError(message("download.parallelHash"))
    body.replace(dest)
    ledger.unlink(missing_ok=True)


def download(url: str, dest: Path, size: int | None = None, sha256: str | None = None,
             progress=None, should_stop=None, attempts: int = 4, *, git_sha1=None,
             connections: int = 1, on_phase=None) -> None:
    """Fetch ``url`` to ``dest``, resuming a leftover ``dest.part``; verify before renaming.

    ``progress(done, total, bytes_per_second)`` is called about four times a second.
    Raises ``Unreachable`` when no attempt could reach the host at all.
    """
    dest, part = Path(dest), Path(str(dest) + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if connections > 1 and size and size >= MIN_RANGE_BYTES and (sha256 or git_sha1) and not part.exists():
        file = {"size": size, "sha256": sha256, "git_sha1": git_sha1}
        try:
            _download_ranges(url, dest, file, connections, progress, should_stop, attempts, on_phase)
            return
        except _RangeUnavailable:
            for generated in _range_files(dest):
                generated.unlink(missing_ok=True)
    reached = False
    for attempt in range(1, attempts + 1):
        if should_stop and should_stop():
            raise Stopped
        if on_phase:
            on_phase("downloading")
        try:
            done = part.stat().st_size if part.exists() else 0
            if size is not None and done > size:
                part.write_bytes(b"")
                done = 0
            if size is None or done < size:
                headers = {"User-Agent": USER_AGENT}
                if done:
                    headers["Range"] = f"bytes={done}-"
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as resp:
                    reached = True
                    resume = bool(done) and resp.status == 206
                    if resume and not resp.headers.get("Content-Range", "").startswith(f"bytes {done}-"):
                        raise OSError(message("download.resumeOffset"))
                    if not resume:
                        done = 0
                    total = size or done + int(resp.headers.get("Content-Length") or 0)
                    if progress:
                        progress(done, total, 0.0)
                    last = window_t0 = time.perf_counter()
                    window = done
                    with open(part, "ab" if resume else "wb") as f:
                        while True:
                            if should_stop and should_stop():
                                raise Stopped
                            chunk = resp.read(CHUNK)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            now = time.perf_counter()
                            if progress and now - last >= 0.25:
                                progress(done, total, (done - window) / max(now - window_t0, 1e-6))
                                last, window, window_t0 = now, done, now
            actual = part.stat().st_size
            if size is not None and actual != size:
                raise OSError(message("download.fileSize", actual, size))
            if progress:
                progress(actual, actual, 0.0)
            if on_phase:
                on_phase("verifying")
            if not matches(part, {"size": actual, "sha256": sha256, "git_sha1": git_sha1}, should_stop):
                part.write_bytes(b"")
                raise OSError(message("download.hash"))
            part.replace(dest)
            if progress:
                progress(actual, actual, 0.0)
            return
        except Stopped:
            raise
        except (urllib.error.URLError, OSError, http.client.HTTPException, ValueError) as exc:
            if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403, 404):
                raise
            if attempt == attempts:
                if not reached and _network_error(exc):
                    raise Unreachable(str(exc)) from exc
                raise
            _retry_wait(2 ** attempt, should_stop)
    raise Unreachable(message("download.failed"))
