"""Environment checks and model storage used by the local Windows interface."""
import json
import os
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path, PureWindowsPath

import checks
import downloader
import runtime_setup
from common import DATA, ENDPOINTS, MODELS, model_dir, save_settings, write_log
from localization import DEFAULT_LOCALE, error_message, join_messages, message, render

_MODEL_DOWNLOAD_WORKERS = 4


def _view_check(row):
    return dict(key=row.key, level=row.level, title=row.title, detail=row.detail,
                fix=row.fix, links=[checks.LINKS[key] for key in row.links])


class ModelSetup:
    MODEL_ACTIONS = {"downloading", "verifying", "importing"}
    ACTIVE = MODEL_ACTIONS | {"checking", "preparing_runtime"}
    CANCELLABLE = ACTIVE - {"checking"}

    def __init__(self):
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.worker = None
        self.closing = False
        self.manifest = checks.load_manifest().get("Lumine2", {})
        self.state = {"phase": "idle", "error": "", "note": "", "checks": [], "model": {}, "progress": None}

    def update(self, **changes):
        with self.lock:
            self.state.update(changes)

    def snapshot(self, *, client_only=False):
        with self.lock:
            return dict(self.state, official=checks.LINKS["hf_model"][1], bytes=self.manifest.get("bytes", 0),
                        model_path=str(model_dir()),
                        runtime=runtime_setup.status(preparing=self.state["phase"] == "preparing_runtime",
                                                     client_only=client_only))

    def start(self, action, path=None, *, client_only=False):
        with self.lock:
            if self.closing:
                raise ValueError(message("setup.result.exiting"))
            if self.state["phase"] in self.ACTIVE:
                raise ValueError(message("setup.result.workerBusy"))
            self.stop.clear()
            self.state.update(phase=action, error="", note="", progress=None)
            self.worker = threading.Thread(target=self._work, args=(action, path, client_only), daemon=True)
            self.worker.start()

    def pause(self):
        with self.lock:
            if self.state["phase"] in self.CANCELLABLE:
                self.stop.set()

    def close(self):
        with self.lock:
            self.closing = True
            self.stop.set()
            phase = self.state["phase"]
            worker = self.worker if phase in {"downloading", "preparing_runtime"} else None
        # Wait for active download writers and pip before releasing the panel.
        if worker:
            worker.join(timeout=8)
            if worker.is_alive():
                key = "setup.result.stoppingDownload" if phase == "downloading" else "setup.result.stoppingRuntime"
                raise OSError(message(key))

    def _check(self, *, runtime_verified=False):
        rows, model = checks.run_all(runtime_verified=runtime_verified)
        self.update(checks=[_view_check(row) for row in rows], model=model, phase="idle", progress=None)

    def _refresh_model_checks(self, **changes):
        model_check, model = checks.check_model()
        updates = {row.key: _view_check(row) for row in (model_check, checks.check_disk(model))}
        with self.lock:
            rows = [updates.get(row["key"], row) for row in self.state["checks"]]
            self.state.update(checks=rows, model=model, **changes)

    def _finish_interrupted(self, action, **changes):
        if action in self.MODEL_ACTIONS:
            try:
                self._refresh_model_checks(**changes)
            except Exception as error:
                write_log(f"refresh after {action}: {error}")
            else:
                return
        self.update(**changes)

    def _work(self, action, path, client_only):
        try:
            if action == "downloading":
                self._download()
            elif action in {"verifying", "importing"}:
                self._verify(Path(path).resolve() if path else model_dir(), action == "importing")
            elif action == "preparing_runtime":
                self._prepare_runtime(client_only=client_only)
                if client_only:
                    self.update(phase="idle", progress=None, note=message("setup.result.clientReady"))
                    return
            elif action != "checking":
                raise ValueError(message("setup.result.unknownAction"))
            with self.lock:
                has_checks = bool(self.state["checks"])
            if action in self.MODEL_ACTIONS and has_checks:
                self._refresh_model_checks(phase="idle", progress=None)
            else:
                self._check(runtime_verified=action == "preparing_runtime")
        except downloader.Stopped:
            notes = {"preparing_runtime": "setup.result.pausedRuntime", "downloading": "setup.result.pausedModel"}
            self._finish_interrupted(action, phase="paused", progress=None,
                                     note=message(notes.get(action, "setup.result.cancelled")))
        except Exception as error:
            write_log(f"{action}: {type(error).__name__}: {error}")
            self._finish_interrupted(action, phase="error", error=error_message(error), progress=None)

    def _prepare_runtime(self, *, client_only=False):
        with self.lock:
            blocking = next((check for check in self.state["checks"]
                             if check["key"] in {"os", "gpu"} and check["level"] == checks.FAIL), None)
        if blocking and not client_only:
            raise OSError(message("setup.result.blocked", blocking["title"], blocking["fix"]))
        runtime_setup.prepare(self.stop, client_only=client_only)
        self.update(phase="checking", note=message("setup.result.runtimeReady"))

    def _files(self):
        files = self.manifest.get("files")
        if not files or not self.manifest.get("revision"):
            raise OSError(message("setup.result.noManifest"))
        names = set()
        for file in files:
            path = PureWindowsPath(file["path"])
            key = path.as_posix().casefold()
            if (not path.parts or path.drive or path.root or ".." in path.parts or key in names
                    or any(":" in part or part.endswith((" ", ".")) for part in path.parts)):
                raise OSError(message("setup.result.badManifest"))
            names.add(key)
        return files

    def _verify(self, path, importing):
        if not path.is_dir():
            raise ValueError(message("setup.result.pathMissing"))
        invalid = []
        files = self._files()
        for index, file in enumerate(files):
            if self.stop.is_set():
                raise downloader.Stopped
            self.update(progress=dict(stage="verifying", unit="files", done=index, total=len(files), rate=0,
                                      files=[dict(name=file["path"], done=0, total=file["size"], stage="verifying")]))
            if not downloader.matches(path / file["path"], file, self.stop.is_set):
                invalid.append(file["path"])
        if invalid:
            raise ValueError(message("setup.result.invalidFiles", join_messages(invalid, "common.list")))
        with self.lock:
            if self.stop.is_set():
                raise downloader.Stopped
            if importing:
                save_settings(model_dir=str(path))
            self.state["note"] = message("setup.result.imported" if importing else "setup.result.verified")

    def _download(self):
        files = self._files()
        dest = MODELS / "Lumine2"
        disk = checks.check_disk(checks.model_status(dest))
        if disk.blocking:
            raise OSError(join_messages((disk.detail, disk.fix)))
        total = self.manifest["bytes"]
        revision = self.manifest['revision']
        upstream = f"{ENDPOINTS['official']}/{self.manifest['repo']}/resolve/{revision}"
        cancel = threading.Event()
        progress_lock = threading.Lock()
        entries = {}
        for file in files:
            name, size = file["path"], file["size"]
            path = dest / name
            existing = path.is_file() and path.stat().st_size == size
            done = size if existing else downloader.partial_bytes(path, file)
            entries[name] = dict(name=name, done=done, total=size, stage="queued", rate=0, existing=existing)

        def publish(name=None, **changes):
            with progress_lock:
                if name is not None:
                    entries[name].update(changes)
                done = sum(item["done"] for item in entries.values())
                active = [item for item in entries.values() if item["stage"] in {"downloading", "verifying"}]
                downloading = any(item["stage"] == "downloading" for item in active)
                stage = "downloading" if downloading or (not active and done < total) else "verifying"
                rate = sum(item["rate"] for item in active if item["stage"] == "downloading")
                rows = [{key: item[key] for key in ("name", "done", "total", "stage")} for item in active]
                self.update(progress=dict(stage=stage, unit="bytes", done=done, total=total, rate=rate, files=rows))

        def stopped():
            return self.stop.is_set() or cancel.is_set()

        def fetch(file):
            if stopped():
                raise downloader.Stopped
            name, size = file["path"], file["size"]
            path = dest / name
            if entries[name]["existing"]:
                publish(name, stage="verifying")
                if downloader.matches(path, file, stopped):
                    publish(name, stage="done")
                    return
            publish(name, stage="downloading", done=downloader.partial_bytes(path, file))

            def report(done, _total, rate):
                publish(name, done=min(done, size), rate=rate)

            def report_phase(stage):
                publish(name, stage=stage, rate=0)

            downloader.download(f"{upstream}/{urllib.parse.quote(name)}", path, size, file.get("sha256"),
                                report, stopped, git_sha1=file.get("git_sha1"), connections=1, on_phase=report_phase)
            publish(name, stage="done", done=size, rate=0)

        def fetch_or_cancel(file):
            try:
                fetch(file)
            except downloader.Stopped:
                raise
            except Exception:
                cancel.set()
                raise

        publish()
        pool = ThreadPoolExecutor(max_workers=min(_MODEL_DOWNLOAD_WORKERS, len(files)),
                                  thread_name_prefix="model-download")
        try:
            for future in as_completed([pool.submit(fetch_or_cancel, file) for file in files]):
                try:
                    future.result()
                except downloader.Stopped:
                    if self.stop.is_set() or not cancel.is_set():
                        raise
                    # Another worker aborted this one. Read that worker's original error.
        finally:
            cancel.set()
            pool.shutdown(wait=True, cancel_futures=True)
        with self.lock:
            if self.stop.is_set():
                raise downloader.Stopped
            save_settings(model_dir=None)
            self.state["note"] = message("setup.result.downloaded")

    def browse(self, locale=DEFAULT_LOCALE):
        # The native folder picker opens only when the operator requests it from the page.
        from tkinter import Tk, filedialog

        window = Tk()
        window.withdraw()
        window.attributes("-topmost", True)
        try:
            return filedialog.askdirectory(title=render(message("setup.folderPicker"), locale), parent=window)
        finally:
            window.destroy()

    def open_logs(self):
        directory = DATA / "logs"
        directory.mkdir(parents=True, exist_ok=True)
        os.startfile(str(directory))
