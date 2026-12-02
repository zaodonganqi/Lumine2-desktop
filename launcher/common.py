"""Shared paths, settings and small helpers for the Lumine2 launcher."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import webbrowser
from functools import lru_cache
from importlib import metadata
from pathlib import Path

LAUNCHER_DIR = Path(__file__).resolve().parent
HOME = Path(os.environ.get("LUMINE_HOME") or LAUNCHER_DIR.parent).resolve()
SERVER_DIR, CLIENT_DIR, PANEL_DIR = HOME / "server", HOME / "client", HOME / "panel"
RUNTIME_DIR = HOME / "runtime"
RUNTIME_PY = RUNTIME_DIR / "python" / "python.exe"
RUNTIME_PYW = RUNTIME_DIR / "python" / "pythonw.exe"
DATA = Path(os.environ.get("LUMINE_DATA") or HOME / "data")
MODELS, LOGS = HOME / "models", DATA / "logs"
SETTINGS = DATA / "launcher-settings.json"
LAUNCHER_LOG = LOGS / "launcher.log"
RUNTIME_MANIFEST = LAUNCHER_DIR / "runtime_manifest.json"
RUNTIME_DEPS = DATA / "python-deps"
RUNTIME_READY = RUNTIME_DEPS / "runtime-ready.json"

DEFAULT_SETTINGS = {"download_source": "official"}
SOURCES = {
    "official": "Hugging Face 官方（huggingface.co）",
}
ENDPOINTS = {"official": "https://huggingface.co"}

try:
    VERSION = (LAUNCHER_DIR / "version.txt").read_text(encoding="ascii").strip()
except FileNotFoundError:
    VERSION = "1.0.0"


def load_settings() -> dict:
    settings = dict(DEFAULT_SETTINGS)
    try:
        settings.update(json.loads(SETTINGS.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        pass
    if settings["download_source"] not in SOURCES:
        settings["download_source"] = "official"
    return settings


def save_settings(**changes) -> dict:
    settings = dict(load_settings(), **changes)
    SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    pending = SETTINGS.with_suffix(".json.pending")
    pending.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    pending.replace(SETTINGS)
    return settings


def model_dir() -> Path:
    return Path(load_settings().get("model_dir") or MODELS / "Lumine2")


def _downloaded_runtime_ready() -> bool:
    try:
        raw = RUNTIME_MANIFEST.read_bytes()
        marker = json.loads(RUNTIME_READY.read_text(encoding="utf-8"))
        installed_digest = marker.get("manifest_sha256")
        if not installed_digest:
            return False
        if installed_digest != hashlib.sha256(raw).hexdigest():
            manifest = json.loads(raw)
            compatible = manifest.get("compatible_install") or {}
            if compatible.get("manifest_sha256") != installed_digest:
                return False
            pins = sorted([*manifest["torch_deps"], *manifest["pypi_deps"]])
            identity = "\n".join((manifest["torch_index"], *pins)) + "\n"
            if compatible.get("pins_sha256") != hashlib.sha256(identity.encode()).hexdigest():
                return False
        return ((RUNTIME_DEPS / "torch" / "__init__.py").is_file()
                and (RUNTIME_DEPS / "triton" / "__init__.py").is_file())
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return False


@lru_cache(maxsize=1)
def _bundled_runtime_matches(site_packages: Path, pins: tuple[str, ...]) -> bool:
    def key(name):
        return re.sub(r"[-_.]+", "-", name).lower()

    try:
        installed = {
            key(dist.metadata["Name"]): dist.version
            for dist in metadata.distributions(path=[str(site_packages)])
            if dist.metadata.get("Name")
        }
        return bool(pins) and all(installed.get(key(name)) == version for name, version in
                                  (pin.split("==", 1) for pin in pins))
    except (OSError, ValueError, TypeError):
        return False


def runtime_ready() -> bool:
    if not RUNTIME_MANIFEST.is_file() or _downloaded_runtime_ready():
        return True
    # Full ZIP releases installed their inference wheels into the embedded Python.
    # Reuse that environment only when it matches every pin from the current build.
    site_packages = RUNTIME_PY.parent / "Lib" / "site-packages"
    if not all((site_packages / name / "__init__.py").is_file() for name in ("torch", "triton")):
        return False
    try:
        manifest = json.loads(RUNTIME_MANIFEST.read_bytes())
        pins = tuple(manifest["torch_deps"] + manifest["pypi_deps"])
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return _bundled_runtime_matches(site_packages, pins)


def fmt_bytes(n: float | None) -> str:
    if n is None:
        return "未知"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1000
    return f"{n:.2f} TB"


def open_url(url: str) -> None:
    webbrowser.open(url)


def open_folder(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.startfile(str(path))     # noqa: S606 (user-facing convenience)


def write_log(line: str) -> None:
    """Append to the launcher log; the very first errors are readable even without a window."""
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LAUNCHER_LOG, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}\n")
    except OSError:
        pass


def run_capture(cmd: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """Run a command hidden; returns (code, stdout, stderr) decoded leniently."""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, creationflags=flags, env=child_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", f"{type(exc).__name__}: {exc}"
    decode = lambda b: b.decode("utf-8", "replace") if b"\x00" not in b[:200] else b.decode("utf-16", "replace")   # noqa: E731
    return p.returncode, decode(p.stdout), decode(p.stderr)


def child_env(extra: dict | None = None) -> dict:
    """Environment for the panel/server/client processes, pointing at this package."""
    scratch = DATA / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, LUMINE_HOME=str(HOME), LUMINE_DATA=str(DATA), LUMINE_PYTHON=str(RUNTIME_PY),
               PYTHONUTF8="1", PYTHONUNBUFFERED="1", PYTHONDONTWRITEBYTECODE="1",
               TEMP=str(scratch), TMP=str(scratch))
    env.pop("SASH_GPU_BUDGET_GB", None)
    env.pop("LUMINE_RUNTIME_DEPS", None)
    if RUNTIME_MANIFEST.is_file():
        for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE"):
            env.pop(key, None)
        env["PYTHONNOUSERSITE"] = "1"
        if _downloaded_runtime_ready():
            env["LUMINE_RUNTIME_DEPS"] = str(RUNTIME_DEPS)
    env.update(extra or {})
    return env


def is_windows_64() -> bool:
    return sys.platform == "win32" and (os.environ.get("PROCESSOR_ARCHITEW6432") or os.environ.get("PROCESSOR_ARCHITECTURE")) in ("AMD64", "ARM64")
