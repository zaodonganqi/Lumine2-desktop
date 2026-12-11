"""Lumine2 local panel: start and stop the Windows-native inference server and the game
client from one page. Standard library only; run with the server's Python (pythonw.exe
keeps the console hidden). http://127.0.0.1:8765
"""
import ctypes
import html
import ipaddress
import json
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

# On Windows, Python reads MIME types from the registry. If .js is registered as text/plain
# the browser refuses to run the module script and the UI stays blank, so set them explicitly.
mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("text/css", ".css")

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "launcher"), str(ROOT / "server"), str(ROOT / "client")]
from common import VERSION, child_env, model_dir, runtime_ready
from common import running_images as _running_images
from checks import configured_port, read_gpus
from lan_discovery import LanSearch, discover_devices
from lan_firewall import configure_lan_firewall
from lan_transport import (DEVICE_ID_ENV, DEVICE_NAME_ENV, DISCOVERY_PORT, Endpoint,
                           device_name, local_address, local_interfaces, peer_port_for, valid_device_id)
from localization import DEFAULT_LOCALE, LOCALES, error_message, json_message, message, normalize_locale, render
from lumine2_client.env.game_windows import WindowTarget, list_game_windows
from model_setup import ModelSetup
from runtime_setup import blackwell_runtime_path, client_environment
from sash import config as server_config, desktop_settings
# Two layouts share this code: the development checkout (venvs and .install-cache beside
# the sources) and the one-click package (LUMINE_HOME: runtime\python, data\, models\).
HOME = Path(os.environ.get("LUMINE_HOME") or ROOT)
SERVER_DIR, CLIENT_DIR, WEB_DIR = ROOT / "server", ROOT / "client", Path(__file__).resolve().parent / "web"
RUNTIME_PY = HOME / "runtime" / "python" / "python.exe"
DATA = Path(os.environ.get("LUMINE_DATA") or (HOME / "data" if RUNTIME_PY.exists() else SERVER_DIR / ".install-cache"))
SERVER_PY = Path(os.environ.get("LUMINE_PYTHON") or next(
    (python for python in (RUNTIME_PY, SERVER_DIR / ".venv-windows" / "Scripts" / "python.exe") if python.is_file()),
    SERVER_DIR / ".venv" / "Scripts" / "python.exe",
))
CLIENT_PY = RUNTIME_PY if RUNTIME_PY.exists() else CLIENT_DIR / ".venv" / "Scripts" / "python.exe"
RUNTIME = DATA / "logs"                        # this panel's logs and settings
SETTINGS = RUNTIME / "settings.json"
SERVER_OUT = RUNTIME / "server.out.log"
CLIENT_OUT = RUNTIME / "client.out.log"
CLIENT_TRANSPORT = RUNTIME / "client.transport.json"
LOG_FILES = {
    "setup": ((message("logs.section.runtime"), RUNTIME / "runtime.log"),
              (message("logs.section.desktop"), RUNTIME / "desktop.log"),
              (message("logs.section.panel"), RUNTIME / "panel.log")),
    "client": (("", CLIENT_OUT),),
    "server": (("", SERVER_OUT),),
}
LOG_VIEW_BYTES, LOG_VIEW_LINES = 512 * 1024, 10_000
PANEL_HOST = "127.0.0.1"
PANEL_PORT = configured_port("LUMINE_PANEL_PORT", 8765)
SERVER_PORT = configured_port("LUMINE_SERVER_PORT", 8000)
CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW = 0x00000200, 0x08000000
DEFAULT_GAME = "genshin_impact_cn"
OTHER_GAME = "other"
MODES = {"local", "server", "client"}
DEFAULT_SETTINGS = {"margin_gb": server_config.get_float("SASH_FREE_MARGIN_GB", environ={}),
                    "memory_unit": "GB", "locale": DEFAULT_LOCALE,
                    "max_len": desktop_settings.DESKTOP_MAX_LEN, "start_delay": 5, "autostart_server": True,
                    "mode": "local", "server_host": "0.0.0.0", "server_port": SERVER_PORT, "server_peer_port": 0,
                    "server_name": "", "remote_source": "lan", "remote_device": "", "remote_host": "", "remote_port": 8000,
                    "log_overlay": False}
DIRECT_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))
PANEL_PROTOCOL = "lumine2-windows-panel/1"
PANEL_AUTHORITY = f"{PANEL_HOST}:{PANEL_PORT}"
PANEL_ORIGIN = f"http://{PANEL_AUTHORITY}"


def _tail(path, lines=120, max_chars=12000):
    try:
        with path.open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - max_chars))
            data = log.read()
    except OSError:
        return ""
    text = data.decode("utf-8", "replace").replace("\r\n", "\n")
    return "\n".join(text.split("\n")[-lines:])


def _log_file_state(path):
    try:
        stat = path.stat()
        return stat.st_ino, stat.st_size, stat.st_mtime_ns
    except OSError:
        return 0, 0, 0


def _log_view_rows(path, key, end):
    offset = max(0, end - LOG_VIEW_BYTES)
    try:
        with path.open("rb") as log:
            log.seek(max(0, offset - 1))
            at_line_start = not offset or log.read(1) == b"\n"
            data = log.read(end - offset)
    except OSError:
        return []
    if not data:
        return []
    if not at_line_start:
        newline = data.find(b"\n") + 1
        if newline and newline < len(data):
            offset += newline
            data = data[newline:]

    lines = data.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    discard = max(0, len(lines) - LOG_VIEW_LINES)
    offset += sum(len(line) + 1 for line in lines[:discard])
    rows = []
    for line in lines[discard:]:
        text = line.removesuffix(b"\r").decode("utf-8", "replace")
        # Split exceptional lines so the renderer never has to shape an entire huge line at once.
        for index in range(0, max(1, len(text)), 4096):
            rows.append([f"{key}:{offset}:{index}", text[index:index + 4096]])
        offset += len(line) + 1
    return rows


def _game_options():
    cfg = json.loads((CLIENT_DIR / "config.json").read_text(encoding="utf-8-sig"))
    games = cfg.get("games", {})
    names = sorted(p.stem for p in (CLIENT_DIR / "prompts" / "games").glob("*.txt"))
    options = []
    for name in names:
        if name in (OTHER_GAME, "other_en"):
            continue
        game = games.get(name, {})
        process = game.get("process_name")
        if process is not None:
            process = process.strip()
        options.append({"id": name, "instruction": game.get("instruction", cfg["default_instruction"]),
                        "process": process, "window_required": not process})
    if OTHER_GAME in names:
        options.append({"id": OTHER_GAME, "instruction": "", "process": None, "window_required": True})
    return options


def _run_hidden(cmd, timeout):
    """Console tools (tasklist, nvidia-smi, netstat) must not flash a window: pythonw has no console."""
    return subprocess.run(cmd, capture_output=True, timeout=timeout,
                          creationflags=CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)


def _model_port_busy(host, port):
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind((host, port))
            return False
    except OSError:
        return True


def _kill_pid_tree(pid: int) -> None:
    _run_hidden(["taskkill", "/PID", str(pid), "/T", "/F"], 20)


class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


_NVML_HANDLE = None
_NVML_FAILED = False
_GPU_MEM_CACHE = None
_GPU_MEM_LOCK = threading.Lock()


def _gpu_memory_nvml():
    global _NVML_HANDLE, _NVML_FAILED
    if _NVML_FAILED:
        return None
    try:
        if _NVML_HANDLE is None:
            dll = ctypes.WinDLL("nvml.dll") if sys.platform == "win32" else ctypes.CDLL("libnvidia-ml.so.1")
            dll.nvmlInit_v2.restype = ctypes.c_int
            handle = ctypes.c_void_p()
            get_handle = getattr(dll, "nvmlDeviceGetHandleByIndex_v2", None) or dll.nvmlDeviceGetHandleByIndex
            get_handle.argtypes = [ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p)]
            get_handle.restype = ctypes.c_int
            dll.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.POINTER(_NvmlMemory)]
            dll.nvmlDeviceGetMemoryInfo.restype = ctypes.c_int
            if dll.nvmlInit_v2() != 0 or get_handle(0, ctypes.byref(handle)) != 0:
                raise OSError("NVML init failed")
            _NVML_HANDLE = (dll, handle)
        dll, handle = _NVML_HANDLE
        mem = _NvmlMemory()
        if dll.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(mem)) != 0:
            raise OSError("NVML query failed")
        return int(mem.used), int(mem.total)
    except (OSError, AttributeError):
        _NVML_FAILED = True
        return None


def _gpu_memory(*, active_client=False):
    global _GPU_MEM_CACHE
    ttl = 5.0 if active_client else 2.0
    now = time.monotonic()
    cached = _GPU_MEM_CACHE
    if cached is not None and (now - cached[0]) < ttl:
        return cached[1]
    with _GPU_MEM_LOCK:
        cached = _GPU_MEM_CACHE
        if cached is not None and (time.monotonic() - cached[0]) < ttl:
            return cached[1]
        result = _gpu_memory_nvml()
        if result is None:
            try:
                out = _run_hidden(["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"], 5)
                first = out.stdout.decode("ascii", "replace").strip().splitlines()[0]
                used, total = (int(x.strip()) for x in first.split(","))
                result = (used << 20, total << 20)
            except (ValueError, IndexError, OSError, subprocess.TimeoutExpired):
                result = None
        _GPU_MEM_CACHE = (time.monotonic(), result)
        return result


def _bounded_value(value, name, minimum, maximum):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not minimum <= value <= maximum:
        raise ValueError(message("api.badNumber", name, f"{minimum:g}", f"{maximum:g}"))
    return value


def _migrate_memory_units(saved):
    if not isinstance(saved, dict):
        raise ValueError("Invalid panel settings")
    if saved.get("memory_unit") == "GB":
        return saved

    def convert(value):
        if type(value) in (int, float) and 0 <= value <= 2**31 - 1:
            return int(value * (1 << 30)) / server_config.BYTES_PER_GB
        return value

    migrated = {**saved, "memory_unit": "GB"}
    if "margin_gb" in saved:
        migrated["margin_gb"] = convert(saved["margin_gb"])
    profiles = saved.get("model_profiles")
    if isinstance(profiles, dict):
        migrated["model_profiles"] = {
            name: {key: convert(value) if key in desktop_settings.MEMORY_SETTINGS else value
                   for key, value in profile.items()}
            if isinstance(profile, dict) else profile
            for name, profile in profiles.items()
        }
    return migrated


def _port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(message("api.invalidPort"))
    return value


def _remote_endpoint(host, port):
    try:
        address = ipaddress.IPv4Address(host.strip()) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or address.is_unspecified or address.is_multicast or int(address) == 0xffffffff:
        raise ValueError(message("api.remoteIPv4"))
    return str(address), _port(port)


def _listen_address(host, *, assigned=False):
    try:
        address = ipaddress.IPv4Address(host.strip()) if isinstance(host, str) else None
    except ValueError:
        address = None
    if address is None or address.is_multicast or int(address) == 0xffffffff:
        raise ValueError(message("api.localIPv4"))
    if assigned and not (address.is_unspecified or address.is_loopback or any(address == nic.ip for nic in local_interfaces())):
        raise ValueError(message("api.listenAddress", address))
    return str(address)


def _direct_port(port, peer_port):
    if type(peer_port) is int and peer_port == 0:
        direct = peer_port_for(port)
        while direct in (PANEL_PORT, DISCOVERY_PORT):
            direct = peer_port_for(direct)
    else:
        direct = _port(peer_port)
    if direct in (port, PANEL_PORT, DISCOVERY_PORT):
        raise ValueError(message("api.peerPort", direct))
    return direct


def _select_device(devices, key):
    if key:
        return next((endpoint for endpoint in devices if endpoint.key == key), None)
    return devices[0] if len(devices) == 1 else None


def _device_view(endpoint):
    return {"id": endpoint.key, "name": endpoint.name or endpoint.host, "host": endpoint.host,
            "port": endpoint.port, "links": endpoint.peer_links}


def _model_health(base_url):
    try:
        with DIRECT_HTTP.open(base_url + "/health", timeout=3) as response:
            data = json.loads(response.read(256 * 1024))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, HTTPException):
        return None


class Panel:
    def __init__(self):
        self.lock = threading.RLock()
        self.server_proc = None
        self.server_started = 0.0
        self.server_stopped = False
        self.server_error = None
        self.client_proc = None
        self.client_started = 0.0
        self.client_game = DEFAULT_GAME
        self.stop_handle = None
        self.client_delay = 0
        self.lan_search = LanSearch(SERVER_PORT)
        self.client_lan_run = None
        self.client_target = None
        self.lan_firewall = False
        self.kernel32 = ctypes.windll.kernel32
        self.kernel32.CreateEventW.restype = ctypes.c_void_p
        self.kernel32.CreateEventW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p]
        RUNTIME.mkdir(parents=True, exist_ok=True)
        self.settings = dict(DEFAULT_SETTINGS)
        if SETTINGS.exists():
            try:
                self.settings.update(_migrate_memory_units(json.loads(SETTINGS.read_text(encoding="utf-8"))))
            except (OSError, ValueError, TypeError):
                pass
        self.settings["locale"] = normalize_locale(self.settings["locale"])
        if not isinstance(self.settings["mode"], str) or self.settings["mode"] not in MODES:
            self.settings["mode"] = DEFAULT_SETTINGS["mode"]
        if type(self.settings["log_overlay"]) is not bool:
            self.settings["log_overlay"] = DEFAULT_SETTINGS["log_overlay"]
        try:
            _port(self.settings["server_port"])
        except ValueError:
            self.settings["server_port"] = SERVER_PORT
        try:
            self.settings["server_host"] = _listen_address(self.settings["server_host"])
            _direct_port(self.settings["server_port"], self.settings["server_peer_port"])
        except ValueError:
            self.settings.update(server_host="0.0.0.0", server_peer_port=0)
        self.settings["server_name"] = device_name(self.settings["server_name"]) or device_name(socket.gethostname()) or "Lumine 2"
        if not valid_device_id(self.settings.get("lan_device_id")):
            self.settings["lan_device_id"] = uuid4().hex
        if not isinstance(self.settings["remote_device"], str) or len(self.settings["remote_device"]) > 64:
            self.settings["remote_device"] = ""
        try:
            self.settings["remote_host"], self.settings["remote_port"] = _remote_endpoint(
                self.settings["remote_host"], self.settings["remote_port"])
        except ValueError:
            self.settings.update(remote_host="", remote_port=8000, remote_source="lan")
        if self.settings["remote_source"] not in ("lan", "manual"):
            self.settings["remote_source"] = "lan"
        profiles = self.settings.get("model_profiles")
        if profiles is None:
            previous = {}
            context = self.settings["max_len"]
            if type(context) is int and desktop_settings.MINIMUMS["MAX_LEN"] <= context < DEFAULT_SETTINGS["max_len"]:
                previous["MAX_LEN"] = context
            margin = self.settings["margin_gb"]
            if (type(margin) in (int, float) and margin != DEFAULT_SETTINGS["margin_gb"]
                    and desktop_settings.MINIMUMS["SASH_FREE_MARGIN_GB"] <= margin
                    <= desktop_settings.MAXIMUMS["SASH_FREE_MARGIN_GB"]):
                previous["SASH_FREE_MARGIN_GB"] = margin
            profiles = {profile: previous.copy() for profile in desktop_settings.PROFILES}
        try:
            self.settings["model_profiles"] = desktop_settings.checked_profiles(profiles)
        except ValueError:
            self.settings["model_profiles"] = {profile: {} for profile in desktop_settings.PROFILES}

    def save_settings(self, **changes):
        with self.lock:
            settings = dict(self.settings, **changes)
            pending = SETTINGS.with_suffix(".json.pending")
            pending.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
            pending.replace(SETTINGS)
            self.settings = settings

    def set_locale(self, locale):
        if not isinstance(locale, str) or locale not in LOCALES:
            raise ValueError(message("api.invalidLocale"))
        self.save_settings(locale=locale)

    def save_server_connection(self, host, port, peer_port, name):
        address = _listen_address(host, assigned=True)
        port = _port(port)
        if port == PANEL_PORT:
            raise ValueError(message("api.panelPort", port))
        _direct_port(port, peer_port)
        if not isinstance(name, str) or len(name) > 64 or not device_name(name):
            raise ValueError(message("api.deviceName"))
        with self.lock:
            if self.server_proc is not None and self.server_proc.poll() is None:
                raise ValueError(message("api.stopModel"))
            self.save_settings(server_host=address, server_port=port, server_peer_port=peer_port, server_name=device_name(name))

    def save_client_connection(self, source, device, host, port):
        if source not in ("lan", "manual") or not isinstance(device, str) or len(device) > 64:
            raise ValueError(message("api.invalidDevice"))
        with self.lock:
            if self.client_proc is not None and self.client_proc.poll() is None:
                raise ValueError(message("api.stopGame"))
            changes = {"remote_source": source, "remote_device": device}
            if source == "manual":
                manual_host, manual_port = _remote_endpoint(host, port)
                changes.update(remote_host=manual_host, remote_port=manual_port)
            self.save_settings(**changes)

    def discover_servers(self, *, refresh=False):
        devices, searching = self.lan_search.refresh(initial_only=not refresh)
        return {"devices": [_device_view(endpoint) for endpoint in devices], "searching": searching}

    def model_settings(self, locale=DEFAULT_LOCALE):
        try:
            gpus = read_gpus()
        except (OSError, ValueError, subprocess.TimeoutExpired):
            gpus = []
        gpu = gpus[0] if len(gpus) == 1 and os.environ.get("CUDA_VISIBLE_DEVICES") != "-1" else None
        with self.lock:
            return {
                "profile": desktop_settings.profile_for(gpu["cap"]) if gpu else None,
                "gpu": gpu["name"] if gpu else None,
                "model_path": str(model_dir()),
                "groups": desktop_settings.groups(locale),
                "defaults": {p: desktop_settings.defaults(p) for p in desktop_settings.PROFILES},
                "profiles": self.settings["model_profiles"],
            }

    def set_mode(self, mode):
        if not isinstance(mode, str) or mode not in MODES:
            raise ValueError(message("api.invalidMode"))
        with self.lock:
            if mode == self.settings["mode"]:
                return
            if any(proc is not None and proc.poll() is None for proc in (self.server_proc, self.client_proc)):
                raise ValueError(message("api.stopForMode"))
            self._close_lan_firewall()
            self.save_settings(mode=mode)
            self.server_proc = self.client_proc = None
            self.server_error = None
            self.client_lan_run = None
            self.client_target = None
            self._release_stop_event()

    @staticmethod
    def local_url(port, host=PANEL_HOST):
        return f"http://{PANEL_HOST if host == '0.0.0.0' else host}:{port}"

    def start_server(self, margin_gb=None, max_len=None, *, port=None, restart=False):
        with self.lock:
            mode = self.settings["mode"]
            if mode == "client":
                raise ValueError(message("api.clientModeNoModel"))
            listen_host = _listen_address(self.settings["server_host"], assigned=True) if mode == "server" else PANEL_HOST
            port = _port(self.settings["server_port"] if port is None else port)
            if port == PANEL_PORT:
                raise ValueError(message("api.panelPort", port))
            direct = _direct_port(port, self.settings["server_peer_port"]) if mode == "server" else 0
            if not runtime_ready():
                raise ValueError(message("api.runtimeNeeded"))
            margin = self.settings["margin_gb"] if margin_gb is None else margin_gb
            margin = _bounded_value(margin, message("api.freeVramMargin"),
                                    desktop_settings.MINIMUMS["SASH_FREE_MARGIN_GB"],
                                    desktop_settings.MAXIMUMS["SASH_FREE_MARGIN_GB"])
            context = self.settings["max_len"] if max_len is None else max_len
            if type(context) is not int or not 1024 <= context <= desktop_settings.MAXIMUMS["MAX_LEN"]:
                raise ValueError(message("api.contextLength"))
            if self.server_proc is not None and self.server_proc.poll() is None:
                if not restart:
                    raise ValueError(message("api.modelRunning"))
                self.stop_server()
            try:
                if _model_port_busy(listen_host, port):
                    raise ValueError(message("api.modelPort", port))
                configured_model = os.environ.get("MODEL_PATH")
                if not configured_model and RUNTIME_PY.exists():
                    try:
                        configured_model = json.loads((DATA / "launcher-settings.json").read_text(encoding="utf-8")).get("model_dir")
                    except (OSError, ValueError, AttributeError):
                        pass
                models = HOME / "models" if RUNTIME_PY.exists() else DATA / "models"
                model_path = Path(configured_model or models / "Lumine2")
                if not (model_path / "config.json").is_file():
                    raise ValueError(message("api.modelMissing"))
                scratch = DATA / "tmp"
                scratch.mkdir(parents=True, exist_ok=True)
                bundled_cache = HOME / "runtime" / "triton-cache"
                triton_cache = DATA / "triton"
                if bundled_cache.is_dir() and not triton_cache.exists():
                    shutil.copytree(bundled_cache, triton_cache, dirs_exist_ok=True)
                explicit = [key for key, value in (("SASH_FREE_MARGIN_GB", margin_gb), ("MAX_LEN", max_len))
                            if value is not None]
                blackwell = blackwell_runtime_path()
                env = child_env({
                    "SASH_FREE_MARGIN_GB": str(margin), "MAX_LEN": str(int(context)),
                    desktop_settings.PROFILE_ENV: json.dumps({"profiles": self.settings["model_profiles"],
                                                              "explicit": explicit}),
                    desktop_settings.BLACKWELL_DEPS_ENV: str(blackwell) if blackwell is not None else "",
                    DEVICE_ID_ENV: self.settings["lan_device_id"], DEVICE_NAME_ENV: self.settings["server_name"],
                    "MODEL_PATH": str(model_path), "PYTHONPATH": os.pathsep.join((str(SERVER_DIR), str(ROOT / "launcher"))),
                    "TRITON_CACHE_DIR": str(triton_cache), "TORCH_EXTENSIONS_DIR": str(DATA / "torch-extensions"),
                    "XDG_CACHE_HOME": str(triton_cache),
                    "HF_HOME": str(DATA / "huggingface"), "TEMP": str(scratch), "TMP": str(scratch),
                })
                self.save_settings(margin_gb=margin, max_len=int(context), server_port=port)
                args = [str(SERVER_PY), "-m", "sash.server", "--host", listen_host, "--port", str(port),
                        "--idle-reset-secs", "3600", "--no-access-log", "--log-file", str(RUNTIME / "server.jsonl")]
                if mode == "server":
                    configure_lan_firewall(SERVER_PY, port, peer_port=direct)
                    self.lan_firewall = True
                    args.extend(("--lan-peer", "--lan-peer-port", str(direct)))
                with SERVER_OUT.open("wb") as log:
                    self.server_proc = subprocess.Popen(
                        args,
                        cwd=SERVER_DIR, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW)
            except (ValueError, OSError) as exc:
                self._close_lan_firewall()
                self.server_error = error_message(exc)
                raise
            self.server_started = time.time()
            self.server_stopped = False
            self.server_error = None

    def _kill_tree(self, proc):
        if proc is None or proc.poll() is not None:
            return
        _kill_pid_tree(proc.pid)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired as exc:
            raise OSError(message("api.stopProcess", proc.pid)) from exc

    def _close_lan_firewall(self):
        if self.lan_firewall:
            configure_lan_firewall(SERVER_PY)
            self.lan_firewall = False

    def stop_server(self):
        with self.lock:
            self.stop_client()
            self._kill_tree(self.server_proc)
            self._close_lan_firewall()
            self.server_stopped = True
            self.server_error = None

    # ── game client ───────────────────────────────────────────────────────────
    def check_remote(self, host, port, *, require_client=True):
        with self.lock:
            if require_client and self.settings["mode"] != "client":
                raise ValueError(message("api.switchToClient"))
            host, port = _remote_endpoint(host, port)
            base_url = f"http://{host}:{port}"
            health = _model_health(base_url)
            if health is None:
                raise ValueError(message("api.remoteUnavailable", host, port))
            required = {"force_thinking_steps", "action_window_frames", "max_len"}
            if health.get("reasoning") is True:
                required.add("reasoning_history_rounds")
            if type(health.get("reasoning")) is not bool or not required.issubset(health):
                raise ValueError(message("api.remoteIncompatible", host, port))
            return base_url, host, port

    def start_client(self, game=None, instruction=None, start_delay=None, *, host=None, port=None,
                     log_overlay=None, window_target=None):
        with self.lock:
            mode = self.settings["mode"]
            if mode == "server":
                raise ValueError(message("api.serverModeNoClient"))
            if self.client_proc is not None and self.client_proc.poll() is None:
                raise ValueError(message("api.clientRunning"))
            option = next((g for g in _game_options() if g["id"] == (game or DEFAULT_GAME)), None)
            if option is None:
                raise ValueError(message("api.chooseGame"))
            launch_game = option["id"]
            if option.get("window_required"):
                try:
                    target = WindowTarget.parse(window_target)
                except ValueError as exc:
                    raise ValueError(message("api.windowRequired")) from exc
                if not any(item["id"] == target.id for item in list_game_windows()):
                    raise ValueError(message("api.windowGone"))
                target_args = ["--window-target", target.id]
                if launch_game == OTHER_GAME and self.settings["locale"] == "en-US":
                    launch_game = "other_en"
            else:
                if option["process"].casefold() not in _running_images():
                    raise ValueError(message("api.gameMissing", option["process"]))
                target_args = ["--process-name", option["process"]]
            delay = _bounded_value(self.settings["start_delay"] if start_delay is None else start_delay,
                                   message("api.launchDelay"), 0, 60)
            log_overlay = self.settings["log_overlay"] if log_overlay is None else log_overlay
            if type(log_overlay) is not bool:
                raise ValueError(message("api.invalidOverlay"))
            if not isinstance(instruction, (str, type(None))) or len(instruction or "") > 8000:
                raise ValueError(message("api.longInstruction"))
            instruction = (instruction or "").strip() or option["instruction"]
            if not instruction:
                raise ValueError(message("api.instructionRequired"))
            if not CLIENT_PY.is_file():
                raise ValueError(message("api.clientPython"))
            changes = {}
            extra_env = {}
            endpoint = None
            if mode == "client":
                extra_env = client_environment()
                manual = host is not None or port is not None or self.settings["remote_source"] == "manual"
                if manual:
                    base_url, host, port = self.check_remote(
                        self.settings["remote_host"] if host is None else host,
                        self.settings["remote_port"] if port is None else port)
                    interfaces = local_interfaces()
                    offered = discover_devices(interfaces, destinations=[host]) if local_address(host, interfaces) else ()
                    endpoint = next((peer for peer in offered if (peer.host, peer.port) == (host, port)), Endpoint(host, port))
                    changes = {"remote_host": host, "remote_port": port, "remote_source": "manual"}
                else:
                    devices, _ = self.lan_search.snapshot()
                    key = self.settings["remote_device"]
                    endpoint = _select_device(devices, key)
                    if endpoint is None:
                        if key:
                            raise ValueError(message("api.previousServer"))
                        if len(devices) > 1:
                            raise ValueError(message("api.multipleServers"))
                        raise ValueError(message("api.discovering"))
                    base_url, host = endpoint.base_url, endpoint.host
            else:
                host = PANEL_HOST
                base_url = self.local_url(self.settings["server_port"])
                if self.server_proc is None or self.server_proc.poll() is not None or _model_health(base_url) is None:
                    raise ValueError(message("api.modelNotReady"))
            proxy_bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY")
            extra_env["NO_PROXY"] = extra_env["no_proxy"] = ",".join(filter(None, (proxy_bypass, host)))
            self.save_settings(start_delay=delay, last_instruction=instruction, last_game=option["id"],
                               log_overlay=log_overlay, **changes)
            self._release_stop_event()
            run_id = uuid4().hex[:10]
            extra_env.update({
                "LUMINE_LAN_STATUS": str(CLIENT_TRANSPORT) if mode == "client" else "",
                "LUMINE_LAN_RUN": run_id if mode == "client" else "",
                "LUMINE_LAN_PEER_PORT": str(endpoint.peer_port) if endpoint and endpoint.peer_port and endpoint.peer_id else "",
                "LUMINE_LAN_INSTANCE": endpoint.instance if endpoint else "",
                "LUMINE_LAN_PEER_ID": endpoint.peer_id if endpoint else "",
                "LUMINE_LAN_PEER_LINKS": ",".join(endpoint.peer_links) if endpoint else "",
            })
            event_name = f"Local\\Lumine2PanelStop-{run_id}"
            handle = self.kernel32.CreateEventW(None, 1, 0, event_name)
            if not handle:
                raise OSError(message("api.stopEvent"))
            run_log = DATA / "execution_data" / f"panel_{time.strftime('%Y%m%d_%H%M%S')}_{run_id}.jsonl"
            scratch = DATA / "tmp"
            env = child_env({"LUMINE_STOP_EVENT": event_name, "TEMP": str(scratch), "TMP": str(scratch),
                             "PYTHONPATH": os.pathsep.join((str(CLIENT_DIR), str(ROOT / "launcher"))),
                             "MODEL_API_URL": base_url + "/v1/chat/completions",
                             **extra_env})
            args = [str(CLIENT_PY), "run.py", "--game", launch_game, *target_args,
                    "--instruction", instruction, "--start-delay", str(delay), "--max-steps", "0",
                    "--execution-data-path", str(run_log)]
            if log_overlay:
                args.append("--log-overlay")
            try:
                with CLIENT_OUT.open("wb") as log:
                    self.client_proc = subprocess.Popen(
                        args,
                        cwd=CLIENT_DIR, env=env, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                        creationflags=CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW)
            except OSError:
                self.kernel32.CloseHandle(ctypes.c_void_p(handle))
                raise
            self.client_lan_run = run_id if mode == "client" else None
            self.client_target = endpoint
            self.client_started, self.client_game, self.client_delay = time.time(), option["id"], delay
            self.stop_handle = handle

    def stop_client(self):
        with self.lock:
            proc, handle = self.client_proc, self.stop_handle
            if proc is not None and proc.poll() is None:
                if not handle or not self.kernel32.SetEvent(ctypes.c_void_p(handle)):
                    raise OSError(message("api.stopSignal"))
                try:
                    proc.wait(timeout=12)
                except subprocess.TimeoutExpired as exc:
                    raise OSError(message("api.clientStopping")) from exc
            self._release_stop_event()

    def _release_stop_event(self):
        with self.lock:
            handle, self.stop_handle = self.stop_handle, None
        if handle:
            self.kernel32.CloseHandle(ctypes.c_void_p(handle))

    # ── snapshot for the page ──────────────────────────────────────────────────
    def snapshot(self):
        with self.lock:
            server_proc, client_proc = self.server_proc, self.client_proc
            server_started, client_started = self.server_started, self.client_started
            settings, game = dict(self.settings), self.client_game
            server_error, server_stopped = self.server_error, self.server_stopped
            server_exit = server_proc.poll() if server_proc is not None else None
            client_exit = client_proc.poll() if client_proc is not None else None
            client_delay = self.client_delay
            client_lan_run, client_target = self.client_lan_run, self.client_target
            if client_exit is not None:
                self._release_stop_event()
        listen_host = settings["server_host"] if settings["mode"] == "server" else PANEL_HOST
        health = (_model_health(self.local_url(settings["server_port"], listen_host))
                  if server_proc is not None and server_exit is None else None)
        if server_error:
            state, detail = "error", server_error
        elif health is not None:
            state, detail = "ready", message("server.ready")
        elif server_proc is not None and server_exit is None:
            state, detail = "loading", message("server.loading")
        elif server_proc is not None and server_exit is not None and not server_stopped:
            state, detail = "error", message("server.exit", server_exit)
        else:
            state, detail = "stopped", message("server.stopped")
        client_log = _tail(CLIENT_OUT)
        if client_proc is not None and client_exit is None:
            client_state = "countdown" if time.time() < client_started + client_delay else "running"
            if client_state == "running":
                activity = next((line for line in reversed(client_log.splitlines())
                                 if line.startswith(("Game input paused.", "Game focus restored.",
                                                     "Waiting for a fresh game frame.", "Game capture resumed."))), "")
                if activity.startswith("Game input paused."):
                    client_state = "waiting_focus"
                elif activity.startswith("Waiting for a fresh game frame."):
                    client_state = "waiting_frame"
        elif client_proc is not None and client_exit == 0:
            client_state = "stopped"
        elif client_proc is not None:
            client_state = "error"
        else:
            client_state = "idle"
        lan = None
        if settings["mode"] == "client":
            manual = settings["remote_source"] == "manual"
            active = client_proc is not None and client_exit is None
            devices, searching = (self.lan_search.snapshot() if active or manual
                                  else self.lan_search.refresh(initial_only=True))
            if active:
                endpoint = client_target
            elif manual:
                endpoint = Endpoint(settings["remote_host"], settings["remote_port"]) if settings["remote_host"] else None
            else:
                endpoint = _select_device(devices, settings["remote_device"])
            transport = peer_link = None
            if client_lan_run and active:
                try:
                    connection = json.loads(CLIENT_TRANSPORT.read_text(encoding="utf-8"))
                    if connection["run"] == client_lan_run and connection["transport"] in {"p2p", "http"}:
                        transport = connection["transport"]
                        if transport == "p2p" and connection.get("link") in ("quic", "tcp"):
                            peer_link = connection["link"]
                except (OSError, ValueError, KeyError, TypeError):
                    pass
            lan = {"found": endpoint is not None, "searching": searching, "transport": transport, "link": peer_link,
                   "source": settings["remote_source"], "count": len(devices), "saved_device": settings["remote_device"],
                   "target": _device_view(endpoint) if endpoint is not None else None}
        active_client = client_proc is not None and client_exit is None
        mem = _gpu_memory(active_client=active_client) if settings["mode"] != "client" else None
        games = _game_options()
        images = _running_images() if settings["mode"] != "server" else set()
        for option in games:
            option["running"] = bool(option["process"] and option["process"].casefold() in images)
        return {
            "version": VERSION,
            "server": {"state": state, "detail": detail,
                       "pid": server_proc.pid if server_proc is not None and server_exit is None else None,
                       "started": server_started, "health": health, "log": _tail(SERVER_OUT),
                       "listen_host": listen_host, "listen_port": settings["server_port"]},
            "client": {"state": client_state, "pid": client_proc.pid if client_proc is not None else None,
                       "started": client_started, "countdown_until": client_started + client_delay,
                       "game": game, "log": client_log,
                       "exit_code": client_exit},
            "gpu": {"memory_unit": "MB", "used_mb": mem[0] / server_config.BYTES_PER_MB,
                    "total_mb": mem[1] / server_config.BYTES_PER_MB} if mem else None,
            "settings": settings,
            "lan": lan,
            "games": games,
            "default_game": DEFAULT_GAME,
            "now": time.time(),
        }


PANEL = Panel()
SETUP = ModelSetup()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, body, content_type="application/json; charset=utf-8", *, etag=None):
        data = body if isinstance(body, bytes) else json.dumps(
            body, ensure_ascii=False, default=lambda value: json_message(value, self.locale)
        ).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if content_type.startswith(("application/json", "text/html")):
            self.send_header("Content-Language", self.locale)
        if etag:
            self.send_header("ETag", etag)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 <= length <= 65536:
            raise ValueError(message("api.requestLength"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(body, dict):
            raise ValueError(message("api.requestFormat"))
        return body

    def do_GET(self):
        self.locale = PANEL.settings["locale"]
        if self.headers.get("Host") != PANEL_AUTHORITY:
            return self._send(403, {"error": message("api.localAddress")})
        if self.path in ("/", "/index.html"):
            page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
            if self.locale != DEFAULT_LOCALE:
                page = page.replace(f'<html lang="{DEFAULT_LOCALE}">', f'<html lang="{self.locale}">', 1)
                for key in ("app.name", "app.noScript"):
                    value = message(key)
                    page = page.replace(str(value), html.escape(render(value, self.locale)), 1)
            return self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        if self.path.startswith("/assets/"):
            name = self.path.removeprefix("/assets/")
            if name and name.isascii() and all(ch.isalnum() or ch in "-_." for ch in name):
                path = WEB_DIR / "assets" / name
                if path.is_file():
                    return self._send(200, path.read_bytes(), mimetypes.guess_type(name)[0] or "application/octet-stream")
        if self.path == "/api/identity":
            return self._send(200, {"protocol": PANEL_PROTOCOL, "package": str(ROOT), "version": VERSION})
        if self.path == "/api/state":
            return self._send(200, PANEL.snapshot())
        if self.path == "/api/setup":
            return self._send(200, SETUP.snapshot(client_only=PANEL.settings["mode"] == "client"))
        if self.path == "/api/model-settings":
            return self._send(200, PANEL.model_settings(self.locale))
        if self.path == "/api/client/windows":
            if PANEL.settings["mode"] == "server":
                return self._send(409, {"error": message("api.serverModeNoClient")})
            try:
                return self._send(200, {"windows": list_game_windows()})
            except OSError:
                return self._send(500, {"error": message("play.windowFailed")})
        if self.path == "/api/lan/devices":
            return self._send(200, PANEL.discover_servers())
        if self.path.startswith("/api/logs/"):
            stream = self.path.removeprefix("/api/logs/")
            if stream in LOG_FILES:
                return self._send_log_view(stream)
        if self.path == "/api/setup/logs":
            parts = []
            for title, path in LOG_FILES["setup"]:
                text = _tail(path).rstrip()
                if text:
                    parts.append(f"[{render(title, self.locale)}]\n{text}")
            return self._send(200, {"text": "\n\n".join(parts)})
        self._send(404, {"error": message("api.notFound")})

    def _send_log_view(self, stream):
        files = LOG_FILES[stream]
        states = [_log_file_state(path) for _, path in files]
        generation = getattr(PANEL, stream + "_started", 0)
        signature = ":".join(str(value) for state in states for value in state)
        etag = f'"{stream}:{self.locale}:{generation}:{signature}"'
        if self.headers.get("If-None-Match") == etag:
            return self._send(304, b"", etag=etag)

        rows = []
        for (title, path), (file_id, end, _) in zip(files, states):
            if not end:
                continue
            key = f"{path.name}:{file_id}:{generation}"
            section = _log_view_rows(path, key, end)
            if section and title:
                if rows:
                    rows.append([key + ":spacer", ""])
                rows.append([key + ":title", f"[{render(title, self.locale)}]"])
            rows.extend(section)
        return self._send(200, {"rows": rows}, etag=etag)

    def do_POST(self):
        self.locale = PANEL.settings["locale"]
        if (self.headers.get("Host") != PANEL_AUTHORITY
                or self.headers.get("Origin", PANEL_ORIGIN) != PANEL_ORIGIN
                or self.headers.get("X-Lumine2-Panel") != PANEL_PROTOCOL
                or self.headers.get_content_type() != "application/json"):
            return self._send(403, {"ok": False, "error": message("api.localAction")})
        try:
            body = self._body()
            if self.path == "/api/locale":
                locale = body.get("locale")
                PANEL.set_locale(locale)
                self.locale = locale
            elif self.path == "/api/mode":
                with SETUP.lock:
                    previous = PANEL.settings["mode"]
                    mode = body.get("mode")
                    if previous != mode and SETUP.state["phase"] in SETUP.CANCELLABLE:
                        raise ValueError(message("api.waitForSetup"))
                    PANEL.set_mode(mode)
                    needs_check = (previous == "client" and mode != "client"
                                   and SETUP.state["phase"] not in SETUP.ACTIVE)
                if needs_check:
                    SETUP.start("checking")
            elif self.path == "/api/model-settings":
                PANEL.save_settings(model_profiles=desktop_settings.checked_profiles(body.get("profiles"), locale=self.locale))
            elif self.path == "/api/server/connection":
                PANEL.save_server_connection(body.get("host"), body.get("port"), body.get("peer_port"), body.get("name"))
            elif self.path == "/api/client/connection":
                PANEL.save_client_connection(body.get("source"), body.get("device", ""), body.get("host"), body.get("port"))
            elif self.path == "/api/lan/refresh":
                return self._send(200, {"ok": True, **PANEL.discover_servers(refresh=True)})
            elif self.path in ("/api/server/start", "/api/server/restart"):
                PANEL.start_server(body.get("margin_gb"), body.get("max_len"),
                                   port=body.get("port"), restart=self.path.endswith("/restart"))
            elif self.path == "/api/server/stop":
                PANEL.stop_server()
            elif self.path == "/api/client/start":
                PANEL.start_client(body.get("game"), body.get("instruction"), body.get("start_delay"),
                                   host=body.get("host"), port=body.get("port"), log_overlay=body.get("log_overlay"),
                                   window_target=body.get("window_target"))
            elif self.path == "/api/client/check":
                save = body.get("save", True)
                if type(save) is not bool:
                    raise ValueError(message("api.invalidTest"))
                with PANEL.lock:
                    _, host, port = PANEL.check_remote(body.get("host"), body.get("port"), require_client=save)
                    if save:
                        PANEL.save_client_connection("manual", PANEL.settings["remote_device"], host, port)
            elif self.path == "/api/client/stop":
                PANEL.stop_client()
            elif self.path == "/api/panel/shutdown":
                SETUP.close()
                PANEL.stop_server()
                self._send(200, {"ok": True})
                self.server.shutdown()
                return
            elif self.path == "/api/setup/check":
                SETUP.start("checking")
            elif self.path == "/api/setup/download":
                SETUP.start("downloading")
            elif self.path == "/api/setup/runtime":
                SETUP.start("preparing_runtime", client_only=PANEL.settings["mode"] == "client")
            elif self.path == "/api/setup/pause":
                SETUP.pause()
            elif self.path == "/api/setup/verify":
                SETUP.start("verifying")
            elif self.path == "/api/setup/import":
                path = body.get("path")
                if not isinstance(path, str) or not Path(path).is_absolute() or len(path) > 2048:
                    raise ValueError(message("api.absoluteModelPath"))
                SETUP.start("importing", path)
            elif self.path == "/api/setup/browse":
                return self._send(200, {"ok": True, "path": SETUP.browse(self.locale)})
            elif self.path == "/api/setup/logs":
                SETUP.open_logs()
            else:
                return self._send(404, {"error": message("api.notFound")})
            self._send(200, {"ok": True})
        except (ValueError, OSError) as exc:
            self._send(400, {"ok": False, "error": error_message(exc)})


class LocalPanelServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def _autostart():
    try:
        PANEL.start_server()
    except (ValueError, OSError) as exc:
        print(f"[panel] {exc}", flush=True)


def main():
    with (RUNTIME / "panel.log").open("a", encoding="utf-8", buffering=1) as log:
        sys.stdout = sys.stderr = log
        try:
            with LocalPanelServer((PANEL_HOST, PANEL_PORT), Handler) as httpd:
                print(f"[panel] serving {PANEL_ORIGIN}", flush=True)
                if PANEL.settings["mode"] != "client":
                    SETUP.start("checking")
                if (PANEL.settings["mode"] != "client" and PANEL.settings.get("autostart_server", True)
                        and "--manual-start" not in sys.argv):
                    _autostart()
                try:
                    httpd.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    try:
                        PANEL.lan_search.reset()
                        SETUP.close()
                    finally:
                        PANEL.stop_server()
        except OSError as exc:
            print(f"[panel] {exc}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
