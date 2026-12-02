"""Prepare the bundled Python's Windows CUDA dependencies for the online edition."""
from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.client import HTTPException
from threading import Event, Lock
from time import monotonic
from urllib.parse import unquote, urlsplit

import downloader
from common import DATA, LOGS, RUNTIME_DEPS, RUNTIME_MANIFEST, RUNTIME_PY, RUNTIME_READY
from common import child_env, fmt_bytes, runtime_ready
from downloader import Stopped

TORCH_INDEX = "https://download.pytorch.org/whl/cu130"
TORCH_HOSTS = {"download.pytorch.org", "download-r2.pytorch.org"}
DEFAULT_DISK_BYTES = 10_000_000_000
RUNTIME_LOG = LOGS / "runtime.log"
WHEELS = DATA / "wheels"
WHEEL_WORKERS = 4
TORCH_CONNECTIONS = 4
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)==([A-Za-z0-9][A-Za-z0-9_.+-]*)")
WHEEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]*\.whl")
SHA256 = re.compile(r"[0-9a-f]{64}")

VERIFY_CODE = """
import cv2, fastapi, fla, gymnasium, orjson, safetensors, torch, torchvision
import transformers, triton, uvicorn, win32api, win32gui, windows_capture
assert torch.version.cuda == '13.0', '未加载 CUDA 13.0 版 PyTorch'
x = torch.full((32, 32), 2.0, device='cuda')
assert float(x.sum()) == 2.0 * 32 * 32
triton.runtime.driver.active.utils.get_device_properties(torch.cuda.current_device())
print('TRITON_OK')
print('CUDA_OK', torch.cuda.get_device_name(0))
"""


def _package_key(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def _validate_wheels(data):
    pins = [*data["torch_deps"], *data["pypi_deps"]]
    remaining = set(pins)
    if len(remaining) != len(pins):
        raise ValueError
    filenames = set()
    wheel_total = 0
    for file in data["wheels"]:
        pin, filename, url, size, digest = (file[key] for key in ("pin", "path", "url", "size", "sha256"))
        if pin not in remaining or not WHEEL_NAME.fullmatch(filename) or filename.lower() in filenames:
            raise ValueError
        project, version = pin.split("==")
        wheel_project, wheel_version, *_ = filename.split("-")
        if _package_key(wheel_project) != _package_key(project) or wheel_version != version:
            raise ValueError
        parts = urlsplit(url)
        hosts = TORCH_HOSTS if pin in data["torch_deps"] else {"files.pythonhosted.org"}
        if (parts.scheme != "https" or parts.netloc not in hosts or parts.query or parts.fragment
                or unquote(parts.path.rsplit("/", 1)[-1]) != filename
                or type(size) is not int or size <= 0 or not SHA256.fullmatch(digest)):
            raise ValueError
        remaining.remove(pin)
        filenames.add(filename.lower())
        wheel_total += size
    if remaining or data["download_bytes"] != wheel_total:
        raise ValueError


def _manifest() -> tuple[bytes, dict]:
    try:
        raw = RUNTIME_MANIFEST.read_bytes()
        data = json.loads(raw)
        if data["wheel_lock"] is not True or data["torch_index"] != TORCH_INDEX:
            raise ValueError
        if not all(isinstance(pins, list) and pins and all(
            isinstance(pin, str) and PIN.fullmatch(pin) for pin in pins
        ) for pins in (data["torch_deps"], data["pypi_deps"])):
            raise ValueError
        if not isinstance(data["wheels"], list):
            raise ValueError
        _validate_wheels(data)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise OSError("联网运行环境清单缺失或损坏。请重新解压一键包。") from exc
    return raw, data


class _RuntimeProgress:
    def __init__(self, wheels):
        self.lock = Lock()
        self.stage = "downloading"
        self.total = sum(file["size"] for file in wheels)
        self.files = {
            file["path"]: {"name": file["path"], "done": downloader.partial_bytes(WHEELS / file["path"], file),
                           "total": file["size"], "stage": "pending", "rate": 0, "updated_at": 0}
            for file in wheels
        }

    def file(self, name, **changes):
        with self.lock:
            self.files[name].update(**changes, updated_at=monotonic())

    def set_stage(self, stage):
        with self.lock:
            self.stage = stage

    def snapshot(self):
        now = monotonic()
        with self.lock:
            active = [item for item in self.files.values() if item["stage"] in {"downloading", "verifying"}]
            files = [{"name": item["name"], "done": item["done"], "total": item["total"], "stage": item["stage"]}
                     for item in active]
            rate = sum(item["rate"] for item in active
                       if item["stage"] == "downloading" and now - item["updated_at"] < 3)
            stage = self.stage
            if stage == "downloading" and active and all(item["stage"] == "verifying" for item in active):
                stage = "verifying"
            return {"stage": stage, "unit": "bytes", "done": sum(item["done"] for item in self.files.values()),
                    "total": self.total, "rate": rate, "files": files}


_active_progress = None


def _byte_count(manifest: dict, key: str, default: int) -> int:
    value = manifest.get(key)
    return value if type(value) is int and value > 0 else default


def _last_log_line() -> str:
    try:
        with RUNTIME_LOG.open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 2048))
            lines = log.read().decode("utf-8", "replace").splitlines()
            return next((line.strip()[:240] for line in reversed(lines) if line.strip()), "")
    except OSError:
        return ""


def status(*, preparing=False) -> dict:
    online = RUNTIME_MANIFEST.is_file()
    ready = runtime_ready()
    result = {"online": online, "state": "ready" if ready else "needed",
              "required_bytes": 0, "download_bytes": 0, "detail": ""}
    if not online:
        return result
    try:
        _, manifest = _manifest()
    except OSError as exc:
        result.update(detail=str(exc))
        return result
    result.update(required_bytes=_byte_count(manifest, "required_bytes", DEFAULT_DISK_BYTES),
                  download_bytes=_byte_count(manifest, "download_bytes", 0))
    if preparing:
        result["detail"] = _last_log_line()
        progress = _active_progress
        if progress is not None:
            result["progress"] = progress.snapshot()
    return result


def _run(args, env, stop, *, failure):
    with RUNTIME_LOG.open("a", encoding="utf-8", buffering=1) as log:
        process = subprocess.Popen([str(RUNTIME_PY), "-I", *args], env=env, cwd=DATA,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            while process.poll() is None:
                if stop.wait(0.2):
                    raise Stopped
            if stop.is_set():
                raise Stopped
            if process.returncode:
                raise OSError(f"{failure} 可查看 data\\logs\\runtime.log。")
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def _version_check(pins):
    installed = {_package_key(d.metadata["Name"]): d.version for d in
                 importlib.metadata.distributions(path=[str(RUNTIME_DEPS)]) if d.metadata.get("Name")}
    for pin in pins:
        name, version = pin.split("==", 1)
        if installed.get(_package_key(name)) != version:
            raise OSError(f"未检测到已校验版本 {pin}。请重试运行环境安装。")


def _pip_cache(wheels, should_stop):
    sizes = {file["size"] for file in wheels}
    candidates = defaultdict(list)
    for path in (DATA / "pip" / "http-v2").rglob("*.body"):
        if should_stop():
            raise Stopped
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size in sizes:
            candidates[size].append(path)
    return candidates


def _reuse_cached_wheel(candidates, file, dest, should_stop):
    for candidate in candidates:
        try:
            if not downloader.matches(candidate, file, should_stop):
                continue
        except OSError:
            continue
        staged = dest.with_suffix(".cache-seed")
        try:
            # Remove a stale staging name instead of ever truncating a hard link.
            staged.unlink(missing_ok=True)
            try:
                os.link(candidate, staged)
            except OSError:
                # An existing pip cache may be on a different drive.
                with candidate.open("rb") as source, staged.open("xb") as output:
                    while chunk := source.read(1 << 20):
                        if should_stop():
                            raise Stopped
                        output.write(chunk)
                if not downloader.matches(staged, file, should_stop):
                    continue
            if should_stop():
                raise Stopped
            staged.replace(dest)
            return True
        finally:
            staged.unlink(missing_ok=True)
    return False


def _fetch_wheels(wheels, progress, stop):
    abort = Event()

    def should_stop():
        return stop.is_set() or abort.is_set()

    cached = _pip_cache(wheels, should_stop)

    def fetch(file):
        if should_stop():
            raise Stopped
        name, size = file["path"], file["size"]
        dest = WHEELS / name
        candidates = cached.get(size, ())
        if dest.is_file() or candidates:
            progress.file(name, stage="verifying", rate=0)
            if downloader.matches(dest, file, should_stop) or _reuse_cached_wheel(candidates, file, dest, should_stop):
                progress.file(name, stage="ready", done=size, rate=0)
                return name

        def downloaded(done, total, rate):
            progress.file(name, done=min(done, size), rate=rate)

        def phase(stage):
            done = size if stage == "verifying" else downloader.partial_bytes(dest, file)
            progress.file(name, stage=stage, done=done, rate=0)

        progress.file(name, stage="downloading", done=downloader.partial_bytes(dest, file), rate=0)
        try:
            connections = TORCH_CONNECTIONS if file["pin"].startswith("torch==") else 1
            downloader.download(file["url"], dest, size, file["sha256"], downloaded, should_stop,
                                connections=connections, on_phase=phase)
        except Stopped:
            raise
        except (OSError, ValueError, HTTPException, downloader.Unreachable) as exc:
            raise OSError(f"{name} 下载未完成。请检查网络或磁盘空间后重试。{exc}") from exc
        progress.file(name, stage="ready", done=size, rate=0)
        return name

    with ThreadPoolExecutor(max_workers=WHEEL_WORKERS) as executor:
        futures = [executor.submit(fetch, file) for file in wheels]
        try:
            with RUNTIME_LOG.open("a", encoding="utf-8", buffering=1) as log:
                for future in as_completed(futures):
                    log.write(f"已备好 {future.result()}\n")
        except BaseException:
            abort.set()
            for future in futures:
                future.cancel()
            raise


def prepare(stop) -> None:
    """Only mark the runtime usable once the locked wheels and a CUDA operation pass."""
    global _active_progress
    if runtime_ready():
        return
    raw, manifest = _manifest()
    required = _byte_count(manifest, "required_bytes", DEFAULT_DISK_BYTES)
    DATA.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(DATA).free < required:
        raise OSError(f"运行环境安装需要至少 {fmt_bytes(required)} 可用磁盘空间。")
    RUNTIME_DEPS.mkdir(parents=True, exist_ok=True)
    LOGS.mkdir(parents=True, exist_ok=True)
    WHEELS.mkdir(parents=True, exist_ok=True)
    env = {key: value for key, value in child_env().items() if not key.upper().lstrip("_").startswith("PIP_")}
    env["PIP_CONFIG_FILE"] = os.devnull
    install_args = ["-m", "pip", "--disable-pip-version-check", "install", "--no-input", "--no-index", "--no-deps",
                    "--only-binary", ":all:", "--no-compile", "--upgrade", "--progress-bar", "off",
                    "--target", str(RUNTIME_DEPS)]
    wheels = manifest["wheels"]
    progress = _RuntimeProgress(wheels)
    _active_progress = progress
    try:
        RUNTIME_LOG.write_text("正在下载推理依赖并检查已有缓存…\n", encoding="utf-8")
        _fetch_wheels(wheels, progress, stop)
        if stop.is_set():
            raise Stopped
        progress.set_stage("installing")
        with RUNTIME_LOG.open("a", encoding="utf-8") as log:
            log.write("正在从已校验文件安装推理依赖…\n")
        _run([*install_args, *(str(WHEELS / file["path"]) for file in wheels)], env, stop,
             failure="推理依赖安装失败。请检查磁盘空间或目录权限后重试。")
        progress.set_stage("verifying")
        with RUNTIME_LOG.open("a", encoding="utf-8") as log:
            log.write("正在验证依赖和显卡运行环境…\n")
        _version_check(file["pin"] for file in wheels)
        verify_env = dict(env, LUMINE_RUNTIME_DEPS=str(RUNTIME_DEPS), TRITON_CACHE_DIR=str(DATA / "triton"))
        _run(["-c", VERIFY_CODE], verify_env, stop,
             failure="运行环境验证失败。请检查 NVIDIA 显卡驱动与 VC++ 运行库，然后重试。")
        pending = RUNTIME_READY.with_suffix(".json.pending")
        pending.write_text(json.dumps({"manifest_sha256": hashlib.sha256(raw).hexdigest()}), encoding="utf-8")
        pending.replace(RUNTIME_READY)
    finally:
        _active_progress = None
