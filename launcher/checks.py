"""Environment checks: plain-language results, a fix for each problem, official links.

Every check returns a ``Check`` with a level: ``ok`` needs nothing, ``info`` is worth
knowing, ``warn`` will probably hurt and ``fail`` stops the one-click start.
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import shutil
import sys
import winreg
from dataclasses import dataclass
from pathlib import Path

import downloader
import runtime_setup
from common import CLIENT_DIR, DATA, HOME, RUNTIME_PY, fmt_bytes, model_dir, run_capture, running_images
from localization import Message, join_messages, message

OK, INFO, WARN, FAIL = "ok", "info", "warn", "fail"

LINKS = {
    "nvidia_driver": (message("checks.link.nvidia_driver"), "https://www.nvidia.cn/drivers/lookup/"),
    "nvidia_gpu": (message("checks.link.nvidia_gpu"), "https://www.nvidia.cn/geforce/graphics-cards/"),
    "vc_redist": (message("checks.link.vc_redist"), "https://aka.ms/vs/17/release/vc_redist.x64.exe"),
    "torch": (message("checks.link.torch"), "https://pytorch.org/"),
    "triton": (message("checks.link.triton"), "https://github.com/triton-lang/triton"),
    "python": (message("checks.link.python"), "https://www.python.org/downloads/release/python-3130/"),
    "hf_model": (message("checks.link.hf_model"), "https://huggingface.co/LumineResearch/Lumine2"),
    "project": (message("checks.link.project"), "https://github.com/LumineResearch/Lumine2"),
    "windows_update": (message("checks.link.windows_update"), "https://support.microsoft.com/zh-cn/windows/643e972c-4a6c-9b0e-4b3a-9b3f9a1c0e3d"),
}

# Learned from the HF API at package build time (launcher/model_manifest.json): sizes
# for every file and SHA-256 for the LFS ones, so no network is needed to check.
MIN_VRAM_BYTES = 6000 << 20
MODEL_HEADROOM = 3_000_000_000

_RUNTIME_PROBE = """
import torch, torchvision, triton, transformers, safetensors, fastapi, tkinter

print('LUMINE_IMPORTS_OK', flush=True)
if not torch.cuda.is_available():
    raise RuntimeError('torch.cuda.is_available() returned False')
x = torch.full((1024, 1024), 2.0, device='cuda')
if float(x.sum()) != 2.0 * 1024 * 1024:
    raise RuntimeError('CUDA calculation returned the wrong result')
print('LUMINE_CUDA_OK', torch.__version__, torch.cuda.get_device_name(0), flush=True)
"""


@dataclass
class Check:
    key: str
    level: str
    title: str | Message
    detail: str | Message = ""
    fix: str | Message = ""
    links: tuple = ()          # keys into LINKS

    @property
    def blocking(self) -> bool:
        return self.level == FAIL


class _MemoryStatusEx(ctypes.Structure):
    _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


def _memory() -> _MemoryStatusEx:
    ms = _MemoryStatusEx()
    ms.dwLength = ctypes.sizeof(ms)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        raise ctypes.WinError()
    return ms


def read_gpus() -> list[dict]:
    out = []
    code, stdout, _ = run_capture(["nvidia-smi", "--query-gpu=index,name,driver_version,memory.total,compute_cap",
                                   "--format=csv,noheader,nounits"], timeout=20)
    if code or not stdout.strip():
        return out
    for line in stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 4:
            continue
        cap = None
        if len(parts) >= 5 and re.fullmatch(r"\d+\.\d+", parts[4]):
            cap = tuple(int(x) for x in parts[4].split("."))
        out.append({"index": int(parts[0]), "name": parts[1], "driver": parts[2],
                    "vram_bytes": int(parts[3]) << 20, "cap": cap})
    return out


def other_vendors() -> list[str]:
    """Names of non-NVIDIA display adapters, to explain 'no supported GPU found'."""
    names = []
    try:
        code, out, _ = run_capture(["powershell", "-NoProfile", "-Command",
                                    "(Get-CimInstance Win32_VideoController).Name"], timeout=60)
        text = out
        names = [n.strip() for n in text.splitlines() if n.strip() and "nvidia" not in n.lower()
                 and "virtual" not in n.lower() and "oray" not in n.lower() and "microsoft" not in n.lower()]
    except (OSError, ValueError):
        pass
    return names


def check_os() -> Check:
    v = sys.getwindowsversion()
    if not (sys.platform == "win32" and (v.major, v.build) >= (10, 19041) and sys.maxsize > 2**32):
        return Check("os", FAIL, message("checks.os.old", v.major, v.build),
                     message("checks.os.requirement"), message("checks.os.update"), ("windows_update",))
    return Check("os", OK, message("checks.os.version", v.major, v.build),
                 message("checks.os.x64") if sys.maxsize > 2**32 else "")


def check_gpu() -> Check:
    gpus = read_gpus()
    if not gpus:
        others = other_vendors()
        detail = (message("checks.gpu.detected", join_messages(others, "common.list"))
                  if others else message("checks.gpu.noDiscrete"))
        return Check("gpu", FAIL, message("checks.gpu.missing"), detail, message("checks.gpu.requirement"),
                     ("nvidia_gpu", "nvidia_driver"))
    g = gpus[0]
    cap = g["cap"]
    if cap is None:      # older drivers cannot report compute capability: infer from the name
        m = re.search(r"RTX\s*(\d{2})\d{2}", g["name"], re.I)
        cap = {"40": (8, 9), "50": (12, 0)}.get(m.group(1), (0, 0)) if m else (0, 0)
    capacity = fmt_bytes(g["vram_bytes"])
    sm = f"{cap[0]}{cap[1]}"
    if cap < (8, 9):
        return Check("gpu", FAIL, message("checks.gpu.unsupported", g["name"]),
                     message("checks.gpu.compute", sm), message("checks.gpu.fp8"), ("nvidia_gpu",))
    try:
        driver_major = int(g["driver"].split(".")[0])
    except ValueError:
        driver_major = 0
    if g["vram_bytes"] < MIN_VRAM_BYTES:
        return Check("gpu", FAIL, message("checks.gpu.lowVram", capacity),
                     message("checks.gpu.minimumVram", fmt_bytes(MIN_VRAM_BYTES)),
                     message("checks.gpu.moreVram"), ("nvidia_gpu",))
    title = message("checks.gpu.capacity", g["name"], capacity)
    if driver_major and driver_major < 580:
        return Check("gpu", FAIL, title, message("checks.gpu.oldDriver", g["driver"]),
                     message("checks.gpu.updateDriver"), ("nvidia_driver",))
    note = message("checks.gpu.shared" if g["vram_bytes"] >= 12_000_000_000 else "checks.gpu.offload")
    return Check("gpu", OK, title, message("checks.gpu.driver", g["driver"], sm, note))


def check_memory() -> Check:
    try:
        ms = _memory()
    except OSError:
        return Check("ram", INFO, message("checks.memory.unavailable"))
    # The pinned host footprint depends on which weights fit on the GPU.
    title = message("checks.memory.capacity", fmt_bytes(ms.ullTotalPhys), fmt_bytes(ms.ullAvailPhys))
    return Check("ram", INFO, title, message("checks.memory.commit", fmt_bytes(ms.ullAvailPageFile)))


def check_disk(status: dict) -> Check:
    free = shutil.disk_usage(HOME).free
    remaining = max(0, status["total"] - status["done"] - status.get("partial_bytes", 0))
    need = remaining + MODEL_HEADROOM
    title = message("checks.disk.free", fmt_bytes(free))
    if free < need:
        return Check("disk", FAIL, title, message("checks.disk.requirement", fmt_bytes(need)), message("checks.disk.fix"))
    detail = message("checks.disk.remaining", fmt_bytes(remaining)) if remaining else message("checks.disk.local")
    return Check("disk", OK, title, detail)


def check_path() -> Check:
    text = str(HOME)
    non_ascii = sorted({c for c in text if ord(c) > 127})
    if non_ascii:
        return Check("path", WARN, message("checks.path.special"), text, message("checks.path.specialFix"))
    if len(text) > 100:
        return Check("path", WARN, message("checks.path.long"), text, message("checks.path.longFix"))
    return Check("path", OK, message("checks.path.ok"), text)


def check_runtime() -> Check:
    if not RUNTIME_PY.exists():
        return Check("runtime", FAIL, message("checks.runtime.noPython"), str(RUNTIME_PY), message("checks.runtime.noPythonFix"))
    runtime = runtime_setup.status()
    if runtime["state"] == "needed":
        if runtime["detail"]:
            return Check("runtime", FAIL, message("checks.runtime.badManifest"), runtime["detail"])
        required = runtime["required_bytes"]
        if shutil.disk_usage(DATA if DATA.is_dir() else HOME).free < required:
            return Check("runtime", FAIL, message("checks.runtime.lowDisk"),
                         message("checks.disk.requirement", fmt_bytes(required)), message("checks.runtime.diskFix"), ("torch",))
        size = runtime["download_bytes"]
        detail = message("checks.runtime.estimate", fmt_bytes(size)) if size else message("checks.runtime.sources")
        return Check("runtime", INFO, message("checks.runtime.download"), detail, message("checks.runtime.setup"), ("torch",))
    code, out, err = run_capture([str(RUNTIME_PY), "-c", _RUNTIME_PROBE], timeout=120)
    lines = out.splitlines()
    detail = " | ".join((err or out).strip().splitlines()[-3:])[:300]
    if "LUMINE_IMPORTS_OK" not in lines:
        return Check("runtime", FAIL, message("checks.runtime.broken"), detail,
                     message("checks.runtime.brokenFix"), ("vc_redist", "torch", "python"))
    result = next((line.split(maxsplit=2) for line in reversed(lines) if line.startswith("LUMINE_CUDA_OK ")), [])
    if code or len(result) != 3:
        return Check("runtime", FAIL, message("checks.runtime.noCuda"), detail,
                     message("checks.runtime.cudaFix"), ("nvidia_driver", "torch"))
    _, torch_version, device = result
    return Check("runtime", OK, message("checks.runtime.ok"), message("checks.runtime.cudaReady", torch_version, device))


def load_manifest() -> dict:
    path = Path(__file__).resolve().parent / "model_manifest.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def model_status(model_dir: Path, manifest_key: str = "Lumine2") -> dict:
    """Compare local files with the manifest sizes: 'ok', 'missing', 'partial' or 'broken'."""
    files = load_manifest().get(manifest_key, {}).get("files", [])
    if not files:
        return {"state": "unknown", "done": 0, "total": 0, "detail": message("checks.model.noManifest")}
    done = total = partial_bytes = parts = 0
    missing, broken = [], []
    for f in files:
        size = f.get("size", 0)
        total += size
        p = model_dir / f["path"]
        complete = p.is_file() and p.stat().st_size == size
        if complete:
            done += size
        elif p.exists():
            broken.append(f["path"])
        else:
            missing.append(f["path"])
        if not complete:
            retained = downloader.partial_bytes(p, f)
            if retained or p.with_name(p.name + ".part").is_file():
                parts += 1
                partial_bytes += retained
    state = "ok" if not missing and not broken else ("partial" if (done or parts) else "missing")
    if broken:
        state = "broken"
    return {"state": state, "done": done, "total": total, "missing": missing, "broken": broken,
            "part_files": parts, "partial_bytes": partial_bytes}


def check_model() -> tuple[Check, dict]:
    path = model_dir()
    st = model_status(path)
    total = fmt_bytes(st["total"])
    if st["state"] == "ok":
        return Check("model", OK, message("checks.model.complete"), message("checks.model.folder", total, path),
                     links=("hf_model",)), st
    if st["state"] == "unknown":
        return Check("model", FAIL, message("checks.model.checkFailed"), st["detail"]), st
    if st["state"] == "broken":
        return Check("model", WARN, message("checks.model.incomplete"), join_messages(st["broken"][:3], "common.list"),
                     message("checks.model.downloadFix"), ("hf_model",)), st
    title = message("checks.model.missing" if st["state"] == "missing" else "checks.model.partial")
    return Check("model", WARN, title, message("checks.model.downloadSize", total),
                 message("checks.model.downloadOrImport"), ("hf_model",)), st


def check_display() -> Check:
    user32 = ctypes.windll.user32
    try:
        dpi = user32.GetDpiForSystem()
    except AttributeError:
        dpi = 96
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    warns = []
    if dpi != 96:
        warns.append(message("checks.display.scaling", round(dpi / 96 * 100)))
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Mouse") as key:
            speed, _ = winreg.QueryValueEx(key, "MouseSpeed")
        if str(speed) != "0":
            warns.append(message("checks.display.pointer"))
    except OSError:
        pass
    notes = []
    if (w, h) != (1920, 1080):
        notes.append(message("checks.display.resolution"))
    if user32.GetSystemMetrics(0x1000):          # SM_REMOTESESSION
        notes.append(message("checks.display.remote"))
    title = message("checks.display.size", w, h)
    if warns:
        return Check("display", WARN, title, join_messages(warns + notes), message("checks.display.calibration"))
    notes.append(message("checks.display.recommended"))
    return Check("display", OK, title, join_messages(notes))


def check_game() -> Check:
    try:
        config = json.loads((CLIENT_DIR / "config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Check("game", INFO, message("checks.game.badConfig"), message("checks.game.reinstall"))
    configured = {
        game["process_name"].casefold()
        for game in config.get("games", {}).values()
        if game.get("process_name")
    }
    if configured & running_images():
        return Check("game", OK, message("checks.game.running"), message("checks.game.choose"))
    return Check("game", INFO, message("checks.game.inactive"), message("checks.game.start"))


def configured_port(name: str, default: int) -> int:
    try:
        port = int(os.environ.get(name, default))
    except ValueError:
        return default
    return port if 1024 <= port <= 65535 else default


def check_ports(*, panel_port: int | None = None, server_port: int | None = None) -> Check:
    if panel_port is None:
        panel_port = configured_port("LUMINE_PANEL_PORT", 8765)
    if server_port is None:
        server_port = configured_port("LUMINE_SERVER_PORT", 8000)
    owned = {os.getpid()}
    try:
        import psutil
        owned.update(proc.pid for proc in psutil.Process().children())
    except (ImportError, OSError):
        pass
    _, out, _ = run_capture(["netstat", "-ano", "-p", "tcp"], timeout=20)
    busy = []
    for port, key in ((server_port, "nav.server"), (panel_port, "logs.section.panel")):
        listeners = re.findall(rf":{port}\s+\S+\s+LISTENING\s+(\d+)", out)
        if any(int(pid) not in owned for pid in listeners):
            busy.append(message("checks.ports.inUse", message(key), port))
    if busy:
        return Check("ports", WARN, message("checks.ports.busy"), join_messages(busy), message("checks.ports.fix"))
    return Check("ports", OK, message("checks.ports.ok"))


def run_all(*, runtime_verified=False) -> tuple[list[Check], dict]:
    model_check, status = check_model()
    system, gpu = check_os(), check_gpu()
    if system.blocking or gpu.blocking:
        runtime = Check("runtime", INFO, message("checks.runtime.awaitingChecks"))
    elif runtime_verified:
        runtime = Check("runtime", OK, message("checks.runtime.ok"), message("checks.runtime.verified"))
    else:
        runtime = check_runtime()
    checks = [system, gpu, check_memory(), check_disk(status), check_path(), runtime,
              model_check, check_display(), check_game(), check_ports()]
    return checks, status
