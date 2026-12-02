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
from common import DATA, HOME, RUNTIME_PY, fmt_bytes, model_dir, run_capture

OK, INFO, WARN, FAIL = "ok", "info", "warn", "fail"

LINKS = {
    "nvidia_driver": ("NVIDIA 官方驱动下载", "https://www.nvidia.cn/drivers/lookup/"),
    "nvidia_gpu": ("NVIDIA GeForce 显卡介绍", "https://www.nvidia.cn/geforce/graphics-cards/"),
    "vc_redist": ("微软 Visual C++ 运行库（官方）", "https://aka.ms/vs/17/release/vc_redist.x64.exe"),
    "torch": ("PyTorch 官网", "https://pytorch.org/"),
    "triton": ("Triton 官网", "https://github.com/triton-lang/triton"),
    "python": ("Python 官网", "https://www.python.org/downloads/release/python-3130/"),
    "hf_model": ("模型主页（Hugging Face 官方）", "https://huggingface.co/LumineResearch/Lumine2"),
    "project": ("Lumine2 项目主页（GitHub）", "https://github.com/LumineResearch/Lumine2"),
    "genshin": ("原神官网", "https://ys.mihoyo.com/main/"),
    "pagefile": ("微软：自动管理页面文件", "https://support.microsoft.com/zh-cn/windows/5767ef23-4859-4e31-9f6d-9b2f9a1b1e26"),
    "windows_update": ("微软：更新 Windows", "https://support.microsoft.com/zh-cn/windows/643e972c-4a6c-9b0e-4b3a-9b3f9a1c0e3d"),
}

# Learned from the HF API at package build time (launcher/model_manifest.json): sizes
# for every file and SHA-256 for the LFS ones, so no network is needed to check.
MIN_VRAM_MB = 6000
MIN_RAM_GB = 16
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
    title: str
    detail: str = ""
    fix: str = ""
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
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms))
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
                    "vram_mb": int(parts[3]), "cap": cap})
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
        return Check("os", FAIL, f"Windows 版本过低（{v.major}.{v.build}）",
                     "需要 Windows 10 2004（内部版本 19041）或 Windows 11。",
                     "请先升级 Windows；本工具依赖的 PyTorch/Triton 只支持较新的 Windows 10/11。", ("windows_update",))
    return Check("os", OK, f"Windows {v.major}（内部版本 {v.build}）", "64 位" if sys.maxsize > 2**32 else "")


def check_gpu() -> Check:
    gpus = read_gpus()
    if not gpus:
        others = other_vendors()
        return Check("gpu", FAIL, "没有检测到可用的 NVIDIA 显卡",
                     ("检测到的显卡：" + "、".join(others)) if others else "没有检测到独立显卡。",
                     "本工具需要 RTX 40 / 50 系列（或更新的 NVIDIA 显卡）：模型用 FP8 计算，GTX、RTX 20/30 系列和"
                     " AMD/Intel 显卡不支持。若是笔记本双显卡，请确认独显已启用并且安装了 NVIDIA 驱动。",
                     ("nvidia_gpu", "nvidia_driver"))
    g = gpus[0]
    cap = g["cap"]
    if cap is None:      # older drivers cannot report compute capability: infer from the name
        m = re.search(r"RTX\s*(\d{2})\d{2}", g["name"], re.I)
        cap = {"40": (8, 9), "50": (12, 0)}.get(m.group(1), (0, 0)) if m else (0, 0)
    gb = round(g["vram_mb"] / 1024)          # 12282 MiB is a "12 GB" card
    problems = []
    if cap < (8, 9):
        return Check("gpu", FAIL, f"显卡 {g['name']} 不受支持",
                     f"计算能力 SM{cap[0]}{cap[1]}，低于要求的 SM89。",
                     "需要 RTX 40 / 50 系列或更新的 NVIDIA 显卡（FP8 计算）。", ("nvidia_gpu",))
    try:
        driver_major = int(g["driver"].split(".")[0])
    except ValueError:
        driver_major = 0
    if driver_major and driver_major < 580:
        problems.append(f"驱动 {g['driver']} 过旧，CUDA 13 需要 580 及以上")
    if g["vram_mb"] < MIN_VRAM_MB:
        return Check("gpu", FAIL, f"显存只有 {gb} GB，无法运行",
                     "模型至少需要 6 GB 显存，游戏同屏时建议 12 GB 及以上。", "请换用显存更大的显卡。", ("nvidia_gpu",))
    if problems:
        return Check("gpu", FAIL, f"{g['name']}，{gb} GB 显存", "；".join(problems) + "。",
                     "请到 NVIDIA 官网更新显卡驱动（选择「GeForce 驱动程序」），安装后重启电脑。", ("nvidia_driver",))
    note = "显存与游戏共享。" if gb >= 12 else "显存偏小，模型会更多依赖内存搬运。该配置尚未验证。"
    return Check("gpu", OK, f"{g['name']}，{gb} GB 显存", f"驱动 {g['driver']}，SM{cap[0]}{cap[1]}。{note}")


def check_memory() -> Check:
    ms = _memory()
    total_gb = ms.ullTotalPhys / 2**30
    avail_gb = ms.ullAvailPhys / 2**30
    pagefile_gb = (ms.ullTotalPageFile - ms.ullTotalPhys) / 2**30
    if total_gb < MIN_RAM_GB - 1:
        return Check("ram", FAIL, f"内存只有 {total_gb:.0f} GB", "加载模型需要至少 16 GB 内存。",
                     "请升级内存到 16 GB 以上（推荐 32 GB）。")
    title = f"内存 {total_gb:.0f} GB，当前可用 {avail_gb:.0f} GB"
    if pagefile_gb < 8:
        return Check("ram", WARN, title, f"虚拟内存（页面文件）只有 {pagefile_gb:.0f} GB，偏小。",
                     "加载模型时会占用十几 GB 内存。请把虚拟内存设为「自动管理」，或手动设为 16 GB 以上："
                     "设置 → 系统 → 系统信息 → 高级系统设置 → 性能「设置」→ 高级 → 虚拟内存「更改」。", ("pagefile",))
    if avail_gb < 12:
        return Check("ram", WARN, title, "可用内存不足 12 GB。", "请先关闭浏览器、游戏等占内存的程序，再启动。")
    return Check("ram", OK, title, f"虚拟内存 {pagefile_gb:.0f} GB。")


def check_disk(status: dict) -> Check:
    free = shutil.disk_usage(HOME).free
    remaining = max(0, status["total"] - status["done"] - status.get("partial_bytes", 0))
    need = remaining + MODEL_HEADROOM
    title = f"安装盘剩余空间 {fmt_bytes(free)}"
    if free < need:
        return Check("disk", FAIL, title, f"此步骤需要至少 {fmt_bytes(need)} 可用空间。",
                     "请清理磁盘，"
                     "或把整个文件夹移动到空间充足的磁盘后再运行。")
    return Check("disk", OK, title, "模型已在本地。" if not remaining else f"模型还需下载约 {fmt_bytes(remaining)}。")


def check_path() -> Check:
    text = str(HOME)
    non_ascii = sorted({c for c in text if ord(c) > 127})
    if non_ascii:
        return Check("path", WARN, "安装路径含有中文或特殊字符",
                     text,
                     "编译工具对非英文路径的支持不稳定。建议把整个文件夹移动到纯英文路径，例如 D:\\Lumine2\\。")
    if len(text) > 100:
        return Check("path", WARN, "安装路径过长", text, "建议移动到较短的路径，例如 D:\\Lumine2\\。")
    return Check("path", OK, "安装路径正常", text)


def check_runtime() -> Check:
    if not RUNTIME_PY.exists():
        return Check("runtime", FAIL, "找不到内置的 Python 运行环境", str(RUNTIME_PY),
                     "压缩包可能没有完整解压。请重新解压，或关闭杀毒软件的「自动隔离」后再试。")
    runtime = runtime_setup.status()
    if runtime["state"] == "needed":
        if runtime["detail"]:
            return Check("runtime", FAIL, "联网运行环境清单不可用", runtime["detail"])
        required = runtime["required_bytes"]
        if shutil.disk_usage(DATA if DATA.is_dir() else HOME).free < required:
            return Check("runtime", FAIL, "运行环境安装空间不足", f"至少需要 {fmt_bytes(required)} 可用空间。",
                         "请释放磁盘空间后重新检测。", ("torch",))
        size = runtime["download_bytes"]
        detail = f"预计下载 {fmt_bytes(size)}。" if size else "将从 PyTorch 和 PyPI 官方源下载依赖。"
        return Check("runtime", INFO, "推理环境待下载", detail,
                     "点击「安装推理环境」，等待安装与显卡验证完成。", ("torch",))
    code, out, err = run_capture([str(RUNTIME_PY), "-c", _RUNTIME_PROBE], timeout=120)
    lines = out.splitlines()
    detail = " | ".join((err or out).strip().splitlines()[-3:])[:300]
    if "LUMINE_IMPORTS_OK" not in lines:
        return Check("runtime", FAIL, "内置运行环境无法使用", detail,
                     "通常是缺少微软 Visual C++ 运行库，或杀毒软件删掉了文件。请先安装官方 VC++ 运行库并重启；"
                     "仍不行则重新解压本包。", ("vc_redist", "torch", "python"))
    result = next((line.split(maxsplit=2) for line in reversed(lines) if line.startswith("LUMINE_CUDA_OK ")), [])
    if code or len(result) != 3:
        return Check("runtime", FAIL, "PyTorch 无法使用显卡", detail,
                     "请更新 NVIDIA 显卡驱动到 580 及以上并重启电脑；笔记本请确认使用独显。",
                     ("nvidia_driver", "torch"))
    _, torch_version, device = result
    return Check("runtime", OK, "内置运行环境正常", f"PyTorch {torch_version}，CUDA 可用：{device}")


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
        return {"state": "unknown", "done": 0, "total": 0, "detail": "包里缺少 model_manifest.json，无法核对模型文件"}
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
        return Check("model", OK, "模型文件齐全：Lumine2", f"{total}，位于 {path}", links=("hf_model",)), st
    if st["state"] == "unknown":
        return Check("model", FAIL, "无法核对模型文件", st["detail"]), st
    if st["state"] == "broken":
        return Check("model", WARN, "模型文件不完整（大小不对）", "、".join(st["broken"][:3]),
                     "请在「模型」页重新下载，会自动续传并校验。", ("hf_model",)), st
    title = "模型尚未下载：Lumine2" if st["state"] == "missing" else "模型下载了一部分"
    return Check("model", WARN, title, f"需要从 Hugging Face 下载 {total}（可断点续传）。",
                 "点击「下载模型」，或从模型主页下载后导入。", ("hf_model",)), st


def check_display() -> Check:
    user32 = ctypes.windll.user32
    try:
        dpi = user32.GetDpiForSystem()
    except AttributeError:
        dpi = 96
    w, h = user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)
    warns = []
    if dpi != 96:
        warns.append(f"Windows 显示缩放是 {round(dpi / 96 * 100)}%，建议改为 100%")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Mouse") as key:
            speed, _ = winreg.QueryValueEx(key, "MouseSpeed")
        if str(speed) != "0":
            warns.append("「提高指针精确度」已开启，建议关闭")
    except OSError:
        pass
    notes = []
    if (w, h) != (1920, 1080):
        notes.append(f"游戏建议设为 1920×1080 全屏")
    if user32.GetSystemMetrics(0x1000):          # SM_REMOTESESSION
        notes.append("当前是远程桌面会话：截屏和键鼠控制都针对这个会话的显示器")
    good = "缩放 100%，指针设置符合推荐"
    if warns:
        return Check("display", WARN, f"屏幕 {w}×{h}", "；".join(warns + notes) + "。", "模型按 100% 缩放、默认指针灵敏度校准。")
    return Check("display", OK, f"屏幕 {w}×{h}", "；".join(notes + [good]) + "。")


def check_game() -> Check:
    code, out, _ = run_capture(["tasklist", "/FI", "IMAGENAME eq YuanShen.exe", "/NH"], timeout=15)
    if "yuanshen.exe" in out.casefold() or "genshinimpact.exe" in run_capture(
            ["tasklist", "/FI", "IMAGENAME eq GenshinImpact.exe", "/NH"], timeout=15)[1].casefold():
        return Check("game", OK, "原神正在运行", "可以在控制面板里点「开始」。")
    return Check("game", INFO, "原神没有运行", "启动原神并进入可操作的界面后，再在控制面板里点「开始」。", links=("genshin",))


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
    for port, name in ((server_port, "模型服务"), (panel_port, "控制面板")):
        listeners = re.findall(rf":{port}\s+\S+\s+LISTENING\s+(\d+)", out)
        if any(int(pid) not in owned for pid in listeners):
            busy.append(f"{name}端口 {port} 已被占用")
    if busy:
        return Check("ports", WARN, "端口被占用", "；".join(busy) + "。", "如果之前的模型服务或控制面板还在运行，可以直接使用；否则请关闭占用端口的程序。")
    return Check("ports", OK, "本地端口可用", "")


def run_all(*, runtime_verified=False) -> tuple[list[Check], dict]:
    model_check, status = check_model()
    system, gpu = check_os(), check_gpu()
    if system.blocking or gpu.blocking:
        runtime = Check("runtime", INFO, "等待系统和显卡检查通过后验证 CUDA")
    elif runtime_verified:
        runtime = Check("runtime", OK, "内置运行环境正常", "依赖版本和 CUDA 运算已验证。")
    else:
        runtime = check_runtime()
    checks = [system, gpu, check_memory(), check_disk(status), check_path(), runtime,
              model_check, check_display(), check_game(), check_ports()]
    return checks, status
