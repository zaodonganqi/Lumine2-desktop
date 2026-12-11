"""Assemble the Lumine2 one-click package from this checkout.

Usage: python tools\\build_package.py [--skip-runtime] [--out DIR] [--archive]
       python tools\\build_package.py --online --exe

Everything but the model weights goes into the package: the ported server, the client,
the panel, the launcher, a portable Python with every dependency installed, and a
prebuilt Triton kernel cache. The weights are a "plugin" the launcher downloads from
Hugging Face (sizes and SHA-256 recorded in launcher/model_manifest.json at build time).

The online EXE embeds a desktop payload assembled from the canonical portable Python
and a lock of the tested dependency versions. Inference libraries are installed on
first use.
Both packages are relocatable. The release version comes from launcher/version.txt.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import struct
import subprocess
import time
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SERVER, CLIENT = ROOT / "server", ROOT / "client"
DEV_PY = (SERVER / ".install-cache" / "python").resolve() / "cpython-3.13-windows-x86_64-none"
DEV_PY = Path(os.path.realpath(DEV_PY))              # uv installs it through a junction
PIP_CACHE = SERVER / ".install-cache" / "pip"
TRITON_CACHE = SERVER / ".install-cache" / "triton"
PACKAGE_NAME = "Lumine2-1.0-windows-x64"
PRODUCT_NAME = "Lumine 2 一键包"
VERSION_FILE = ROOT / "launcher" / "version.txt"
ONLINE_PACKAGE_NAME = f"{PACKAGE_NAME}-online"
ONLINE_STAGE = SERVER / ".install-cache" / "exe-package"
ONLINE_LOCK = ROOT / "tools" / "online_runtime_lock.json"
LAN_PEER_LOCK = ROOT / "tools" / "lan_peer_lock.txt"
MODEL_REPO = "LumineResearch/Lumine2"
PUDDING_UI = Path(os.environ.get("PUDDING_UI_ROOT") or ROOT.parent / "Sleepy-Doll" / "packages" / "ui").resolve()
WEBVIEW_INSTALLER = "MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
WEBVIEW_INSTALLER_SHA256 = "45769d66809a9652050f8a91ab5329881b65cc4123fe7c733841deefbef91bf6"
WEBVIEW_INSTALLER_URL = (
    "https://msedge.sf.dl.delivery.mp.microsoft.com/filestreamingservice/files/"
    "58f85fae-b5f5-4443-9b8d-6d4cf627d6f6/" + WEBVIEW_INSTALLER
)
# The WebView2 SDK's licence texts, kept here since the host stopped needing the SDK itself.
WEBVIEW_NOTICES = ROOT / "desktop" / "third-party" / "webview2"

TORCH_DEPS = ["torch==2.12.0", "torchvision==0.27.0"]
TORCH_INDEX = "https://download.pytorch.org/whl/cu130"
PYPI_DEPS = [
    "triton-windows==3.7.0.post26", "transformers==5.14.1", "tokenizers==0.22.2",
    "flash-linear-attention==0.5.0", "fla-core==0.5.0", "packaging==26.2", "safetensors==0.8.0",
    "Pillow==12.2.0", "numpy==2.4.6", "fastapi==0.136.3", "uvicorn==0.49.0", "huggingface-hub==1.24.0",
    "einops==0.8.2", "orjson==3.11.9",                                # inference server
    "gymnasium>=1.0", "opencv-python>=4.8", "requests>=2.31", "psutil>=5.9", "pywin32>=306",
    "windows-capture>=2.0,<3",                                        # game client
]
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info", ".git*", "tests", "docs")
RELEASE_ENTRY_FILES = ("Lumine2.exe", "启动器.cmd", "启动器-调试.cmd", "使用说明.txt", "LICENSE", "BUILD_INFO.json")


def log(msg: str) -> None:
    print(f"[build {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def release_version() -> str:
    version = VERSION_FILE.read_text(encoding="ascii").strip()
    if (not re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version)
            or any(int(part) > 65534 for part in version.split("."))):
        raise ValueError("launcher/version.txt must contain a three-part Windows version, such as 1.0.1")
    return version


def version_resource(version: str, file_name: str) -> bytes:
    """The executable's version resource, laid out exactly as the C# compiler wrote it for the
    old host, so the file's properties and anything reading them see what they always saw."""
    major, minor, build = (int(part) for part in version.split("."))
    numbers = struct.pack("<HH", 0, 1200)

    def node(key: str, value: bytes = b"", kind: int = 1, children: tuple[bytes, ...] = ()) -> bytes:
        head = struct.pack("<HHH", 0, len(value) // 2 if kind == 1 else len(value), kind) + key.encode("utf-16-le") + b"\0\0"
        head += b"\0" * (-len(head) % 4)
        body = b"".join(children)
        length = (len(head) + len(value) + len(body) + 3) & ~3
        return struct.pack("<H", length) + head[2:] + value + body + b"\0" * (length - len(head) - len(value) - len(body))

    def text(value: str) -> bytes:
        return value.encode("utf-16-le") + b"\0\0"

    strings = (
        ("Comments", PRODUCT_NAME), ("FileDescription", PRODUCT_NAME), ("FileVersion", f"{version}.0"),
        ("InternalName", file_name), ("LegalCopyright", " "), ("OriginalFilename", file_name),
        ("ProductName", PRODUCT_NAME), ("ProductVersion", version), ("Assembly Version", f"{version}.0"),
    )
    fixed = struct.pack("<13I", 0xFEEF04BD, 0x10000, major << 16 | minor, build << 16, major << 16 | minor, build << 16,
                        0x3F, 0, 0x4, 0x1, 0, 0, 0)
    return node("VS_VERSION_INFO", fixed, 0, (
        node("VarFileInfo", children=(node("Translation", numbers, 0),)),
        node("StringFileInfo", children=(node("000004b0", children=tuple(node(key, text(value)) for key, value in strings)),)),
    ))


VERSION_RESOURCE, NEUTRAL = 16, 0  # the version resource's type, and the language the C# compiler kept it in


def version_languages(executable: Path) -> list[int]:
    """The languages the executable keeps a version resource in."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LoadLibraryExW.restype, kernel32.LoadLibraryExW.argtypes = wintypes.HMODULE, [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    kernel32.FreeLibrary.argtypes = [wintypes.HMODULE]
    found: list[int] = []

    def remember(module, kind, name, language, extra) -> bool:
        found.append(language)
        return True

    found_by = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, wintypes.WORD, ctypes.c_ssize_t)
    kernel32.EnumResourceLanguagesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, ctypes.c_void_p, found_by, ctypes.c_ssize_t]
    module = kernel32.LoadLibraryExW(str(executable), None, 0x2)  # as a data file: its resources only
    if not module:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        kernel32.EnumResourceLanguagesW(module, VERSION_RESOURCE, 1, found_by(remember), 0)
    finally:
        kernel32.FreeLibrary(module)
    return found


def write_version_resource(executable: Path, version: str) -> None:
    """Replaces the version resource the build tools added with the one above. Theirs is kept in
    another language, so it is taken out: the executable keeps one, as the C# compiler left it."""
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.BeginUpdateResourceW.argtypes, kernel32.BeginUpdateResourceW.restype = [ctypes.c_wchar_p, ctypes.c_bool], ctypes.c_void_p
    kernel32.UpdateResourceW.argtypes, kernel32.UpdateResourceW.restype = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                                                          ctypes.c_ushort, ctypes.c_void_p, ctypes.c_uint], ctypes.c_bool
    kernel32.EndUpdateResourceW.argtypes, kernel32.EndUpdateResourceW.restype = [ctypes.c_void_p, ctypes.c_bool], ctypes.c_bool
    data = version_resource(version, executable.name)
    others = [language for language in version_languages(executable) if language != NEUTRAL]
    # Exactly these bytes: the buffer's own terminator is not part of the resource.
    block = ctypes.create_string_buffer(data, len(data))
    update = kernel32.BeginUpdateResourceW(str(executable), False)
    if not update:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not kernel32.UpdateResourceW(update, ctypes.c_void_p(VERSION_RESOURCE), ctypes.c_void_p(1), NEUTRAL, block, len(block)):
            raise ctypes.WinError(ctypes.get_last_error())
        for language in others:
            if not kernel32.UpdateResourceW(update, ctypes.c_void_p(VERSION_RESOURCE), ctypes.c_void_p(1), language, None, 0):
                raise ctypes.WinError(ctypes.get_last_error())
    except BaseException:
        kernel32.EndUpdateResourceW(update, True)
        raise
    if not kernel32.EndUpdateResourceW(update, False):
        raise ctypes.WinError(ctypes.get_last_error())


def build_programs() -> Path:
    """Builds `desktop` (Rust and Tauri), which holds the desktop host and the installer, and says
    where cargo put them. They need nothing beside them: neither the C# compiler nor the WebView2
    SDK's DLLs any more."""
    cargo = shutil.which("cargo") or Path.home() / ".cargo" / "bin" / "cargo.exe"
    if not Path(cargo).is_file():
        raise RuntimeError("cargo not found: install Rust's MSVC toolchain (rustup) first")
    scratch = SERVER / ".install-cache" / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    subprocess.run([str(cargo), "build", "--release"], cwd=ROOT / "desktop", check=True,
                   env=dict(os.environ, TEMP=str(scratch), TMP=str(scratch)))
    return ROOT / "desktop" / "target" / "release"


def build_entry(out: Path, version: str) -> None:
    """The desktop host, with the version resource written as the C# compiler wrote it. It comes
    with the WebView2 texts the package has always carried: the loader inside the executable is
    Microsoft's as before."""
    executable = out / "Lumine2.exe"
    shutil.copy2(build_programs() / "Lumine2.exe", executable)
    write_version_resource(executable, version)
    copy_files([WEBVIEW_NOTICES / name for name in ("LICENSE.txt", "NOTICE.txt")], out / "runtime" / "webview2")


def build_setup(out: Path, version: str) -> Path:
    """The installer before its package is put behind it. Cargo's target names take no dot; the
    package puts it out as `Lumine2.Setup.exe`."""
    installer = out / "Lumine2.Setup.exe"
    shutil.copy2(build_programs() / "Lumine2-Setup.exe", installer)
    write_version_resource(installer, version)
    return installer


def append_payload(installer: Path, payload: Path) -> None:
    """Puts the package behind the installer: the zip, then its length and a mark. That is how the
    installer tells its own bytes from the package's when it starts."""
    data = payload.read_bytes()
    with installer.open("ab") as stream:
        stream.write(data)
        stream.write(struct.pack("<Q", len(data)))
        stream.write(b"L2PYLD01")


def copy_tree(src: Path, dst: Path) -> None:
    shutil.copytree(src, dst, ignore=IGNORE, dirs_exist_ok=True)


def copy_files(files: list[Path], dst: Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for f in files:
        shutil.copy2(f, dst / f.name)


def model_manifest() -> dict:
    """Sizes and SHA-256 of every file of the model repo, from the official HF API."""
    files = []

    def read(url):
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Lumine2Build"}), timeout=60) as r:
            return json.load(r)

    api = f"https://huggingface.co/api/models/{MODEL_REPO}"
    revision = read(api)["sha"]
    for entry in read(f"{api}/tree/{revision}"):
        path = entry["path"]
        if entry["type"] != "file" or Path(path).suffix not in {".safetensors", ".json", ".jinja"}:
            continue
        file = {"path": path, "size": entry["size"]}
        if entry.get("lfs"):
            file["sha256"] = entry["lfs"]["oid"]
        else:
            file["git_sha1"] = entry["oid"]
        files.append(file)
    if not any(file["path"].endswith(".safetensors") for file in files):
        raise RuntimeError("Missing Hugging Face weights")
    big = sum(f["size"] for f in files)
    return {"Lumine2": {"repo": MODEL_REPO, "url": f"https://huggingface.co/{MODEL_REPO}",
                        "revision": revision, "files": files, "bytes": big}}


def build_panel(out: Path) -> None:
    pnpm = shutil.which("pnpm.cmd")
    if not pnpm or not (PUDDING_UI / "src" / "Button.tsx").is_file():
        raise RuntimeError("pnpm and a built Pudding UI checkout are required (PUDDING_UI_ROOT)")
    scratch = SERVER / ".install-cache" / "tmp"
    subprocess.run([pnpm, "exec", "node", str(ROOT / "tools" / "build_panel.mjs"), str(ROOT),
                    str(PUDDING_UI), str(out / "panel")], check=True, cwd=PUDDING_UI,
                   env=dict(os.environ, TEMP=str(scratch), TMP=str(scratch)))


def copy_code(out: Path, version: str) -> None:
    """The parts that change between builds: launcher, panel, server, client, docs."""
    launcher = out / "launcher"
    log("copying launcher, panel, server, client")
    copy_tree(ROOT / "launcher", launcher)
    (launcher / VERSION_FILE.name).write_text(version + "\n", encoding="ascii")
    copy_tree(ROOT / "panel", out / "panel")
    copy_tree(SERVER / "sash", out / "server" / "sash")
    shutil.copy2(SERVER / "run_windows.cmd", out / "server" / "run_windows.cmd")
    shutil.copy2(SERVER / "LICENSE", out / "server" / "LICENSE")
    copy_tree(CLIENT / "lumine2_client", out / "client" / "lumine2_client")
    copy_tree(CLIENT / "prompts", out / "client" / "prompts")
    for name in ("config.json", "run.py", "LICENSE"):
        shutil.copy2(CLIENT / name, out / "client" / name)
    copy_files([launcher / n for n in ("启动器.cmd", "启动器-调试.cmd", "使用说明.txt")], out)
    shutil.copy2(ROOT / "LICENSE", out / "LICENSE")
    build_entry(out, version)
    build_panel(out)
    info_path = out / "BUILD_INFO.json"
    info = json.loads(info_path.read_text(encoding="utf-8")) if info_path.exists() else {}
    manifest = json.loads((launcher / "model_manifest.json").read_text(encoding="utf-8"))["Lumine2"]
    info.update(package=PACKAGE_NAME, version=version, model=MODEL_REPO, model_bytes=manifest["bytes"],
                model_revision=manifest["revision"],
                upstream="https://github.com/LumineResearch/Lumine2 (commit %s)" % git_commit(),
                files_refreshed=time.strftime("%Y-%m-%d %H:%M:%S"))
    info_path.write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")


VC_RUNTIME_DLLS = ("vcruntime140.dll", "vcruntime140_1.dll", "msvcp140.dll", "msvcp140_atomic_wait.dll",
                   "msvcp140_1.dll", "msvcp140_2.dll", "concrt140.dll", "vcomp140.dll")


def bundle_vc_runtime(python_dir: Path) -> list[str]:
    """App-local copies of the Visual C++ runtime next to python.exe.

    PyTorch's DLLs import msvcp140.dll, which ships with the Visual C++ Redistributable
    and not with Windows; without it a clean machine fails at ``import torch``. The
    application directory is searched first, so these copies satisfy every extension.
    Microsoft permits distributing these files together with an application.
    """
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    copied = []
    for name in VC_RUNTIME_DLLS:
        src = system32 / name
        if src.exists():
            shutil.copy2(src, python_dir / name)
            copied.append(name)
    log("bundled VC++ runtime: " + (", ".join(copied) if copied else "none found in System32"))
    return copied


def build(out: Path, skip_runtime: bool, files_only: bool = False) -> None:
    version = release_version()
    out = out.resolve()
    if ROOT not in out.parents or out.name != PACKAGE_NAME:
        raise SystemExit(f"refusing to write outside {ROOT / 'dist' / PACKAGE_NAME}: {out}")
    if files_only:
        if not (out / "runtime" / "python" / "python.exe").exists():
            raise SystemExit(f"no package to refresh at {out}")
        copy_code(out, version)
        log(f"refreshed the code and model manifest of {out} (runtime and model files preserved)")
        return
    out.mkdir(parents=True, exist_ok=True)

    log("recording model manifest from Hugging Face")
    manifest = model_manifest()
    (ROOT / "launcher" / "model_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    log(f"  {len(manifest['Lumine2']['files'])} files, {manifest['Lumine2']['bytes'] / 1e9:.2f} GB")
    copy_code(out, version)
    shutil.copy2(ROOT / "launcher" / "model_manifest.json", out / "launcher" / "model_manifest.json")

    runtime = out / "runtime"
    if skip_runtime:
        log("--skip-runtime: not building runtime\\python (package will not run until it is added)")
    else:
        if not (DEV_PY / "python.exe").exists():
            raise SystemExit(f"portable Python not found at {DEV_PY}; run server\\install steps first")
        log(f"copying portable Python from {DEV_PY}")
        shutil.copytree(DEV_PY, runtime / "python", dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "EXTERNALLY-MANAGED"))
        py = runtime / "python" / "python.exe"
        # uv-managed interpreters carry a PEP 668 marker that makes pip refuse to install.
        # This copy belongs to the package and is meant to be modified.
        scratch = SERVER / ".install-cache" / "tmp"
        env = dict(os.environ, TEMP=str(scratch), TMP=str(scratch), PYTHONDONTWRITEBYTECODE="1",
                   PIP_CACHE_DIR=str(PIP_CACHE), PIP_INDEX_URL="https://pypi.org/simple",
                   PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_PROGRESS_BAR="off", PYTHONNOUSERSITE="1", PYTHONUTF8="1")
        # The builder's global pip.ini (for example a mirror that rejects pip) must not
        # leak into the package.
        env["PIP_CONFIG_FILE"] = os.devnull
        log("installing PyTorch (CUDA 13.0 build for Windows)")
        subprocess.check_call([str(py), "-m", "pip", "install", *TORCH_DEPS, "--index-url", TORCH_INDEX], env=env)
        log("installing remaining dependencies")
        subprocess.check_call([str(py), "-m", "pip", "install", *PYPI_DEPS], env=env)
        # The game client is imported from its own folder (PYTHONPATH); nothing to install.
        log("verifying the runtime imports")
        code = ("import torch, torchvision, triton, transformers, safetensors, fastapi, uvicorn, tkinter, PIL, cv2, gymnasium, psutil, win32api, "
                "windows_capture, fla; assert torch.cuda.is_available(); x=torch.full((64,64),2.0,device='cuda'); "
                "assert float(x.sum())==2*64*64; print('RUNTIME_OK', torch.__version__, triton.__version__, transformers.__version__)")
        subprocess.check_call([str(py), "-c", code], env=dict(env, PYTHONPATH=str(out / "client")))
        if TRITON_CACHE.exists():
            log("bundling the prebuilt Triton kernel cache")
            shutil.copytree(TRITON_CACHE, runtime / "triton-cache", dirs_exist_ok=True)
        bundle_vc_runtime(runtime / "python")

    info = {
        "package": PACKAGE_NAME, "version": version, "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "upstream": "https://github.com/LumineResearch/Lumine2 (commit %s)" % git_commit(),
        "model": MODEL_REPO, "model_bytes": manifest["Lumine2"]["bytes"],
        "torch_deps": TORCH_DEPS, "torch_index": TORCH_INDEX, "pypi_deps": PYPI_DEPS,
    }
    (out / "BUILD_INFO.json").write_text(json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "models").mkdir(exist_ok=True)
    log(f"done: {out}")


def add_pudding_source(package: zipfile.ZipFile, ui: dict) -> None:
    for file in [*ui["files"], "LICENSE", "package.json", "pnpm-lock.yaml", "tsconfig.build.json"]:
        contents = subprocess.check_output(["git", "-C", str(PUDDING_UI), "show", f"{ui['revision']}:{file}"])
        package.writestr(f"panel/source/pudding-ui/{file}", contents)
    package.write(ROOT / "tools" / "build_panel.mjs", "tools/build_panel.mjs")
    package.write(PUDDING_UI / "dist" / "fonts.css", "panel/source/pudding-ui/dist/fonts.css")
    for name in ("noto-sans-sc.woff2", "OFL.txt"):
        package.write(PUDDING_UI / "dist" / "fonts" / name, f"panel/source/pudding-ui/dist/fonts/{name}")


def digest_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_checksum(target: Path, digest: str) -> None:
    target.with_suffix(target.suffix + ".sha256").write_text(f"{digest}  {target.name}\n", encoding="utf-8")


def archive(out: Path) -> None:
    """Archive the distributable files, excluding developer and user runtime data."""
    if not (out / "runtime" / "python" / "pythonw.exe").is_file():
        raise RuntimeError("Build the portable runtime before archiving")
    installer = out / "runtime" / "webview2" / WEBVIEW_INSTALLER
    if not installer.is_file():
        log("downloading the Microsoft WebView2 offline installer")
        partial = installer.with_suffix(".exe.part")
        with urllib.request.urlopen(WEBVIEW_INSTALLER_URL, timeout=30) as source, partial.open("wb") as destination:
            shutil.copyfileobj(source, destination, length=2**20)
        if digest_file(partial) != WEBVIEW_INSTALLER_SHA256:
            raise RuntimeError(f"WebView2 installer SHA-256 mismatch: {partial}")
        partial.replace(installer)
    if digest_file(installer) != WEBVIEW_INSTALLER_SHA256:
        raise RuntimeError(f"WebView2 installer SHA-256 mismatch: {installer}")
    target = out.parent / f"{out.name}.zip"
    release_dirs = ("runtime", "server", "client", "panel", "launcher")
    excluded = {"__pycache__", "execution_data", "logs", "settings.json"}
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as package:
        for name in RELEASE_ENTRY_FILES:
            package.write(out / name, name)
        for name in release_dirs:
            log(f"archiving {name}")
            for path in sorted((out / name).rglob("*")):
                relative = path.relative_to(out)
                if (path.is_file() and not (excluded & set(relative.parts))
                        and path.suffix not in {".pyc", ".log", ".part", ".safetensors"}):
                    package.write(path, relative.as_posix())
        ui = json.loads((out / "panel" / "pudding-ui-source.json").read_text(encoding="utf-8"))
        add_pudding_source(package, ui)
    write_checksum(target, digest_file(target))
    log(f"archive ready: {target} ({target.stat().st_size / 10**9:.2f} GB)")


def write_online_tree(package: zipfile.ZipFile, source: Path, destination: str, *, omit=()) -> None:
    def keep(name: str) -> bool:
        return (name not in {"data", "execution_data", "logs", "settings.json", "runtime_manifest.json",
                             "EXTERNALLY-MANAGED", *omit}
                and not IGNORE("", [name]) and Path(name).suffix not in {".log", ".part", ".safetensors"})

    for base, dirs, files in os.walk(source):
        folder = Path(base)
        dirs[:] = sorted(name for name in dirs if keep(name))
        for name in sorted(files):
            if keep(name):
                file = folder / name
                package.write(file, f"{destination}/{file.relative_to(source).as_posix()}")


def write_bootstrap_python(package: zipfile.ZipFile, pins: dict[str, str]) -> None:
    root = "runtime/python"
    for folder in ("DLLs", "include", "libs", "tcl"):
        source = DEV_PY / folder
        if not source.is_dir():
            raise RuntimeError(f"missing portable Python component: {source}")
        write_online_tree(package, source, f"{root}/{folder}")
    for name in ("python.exe", "pythonw.exe", "python3.dll", "python313.dll", "LICENSE.txt"):
        package.write(DEV_PY / name, f"{root}/{name}")
    system32 = Path(os.environ["SystemRoot"]) / "System32"
    for name in VC_RUNTIME_DLLS:
        package.write(system32 / name, f"{root}/{name}")
    write_online_tree(package, DEV_PY / "Lib", f"{root}/Lib", omit=("site-packages",))

    site = f"{root}/Lib/site-packages"
    sources = {"pip": DEV_PY, "psutil": CLIENT / ".venv"}
    for name, source in sources.items():
        source_site = source / "Lib" / "site-packages"
        metadata = source_site / f"{name}-{pins[name]}.dist-info"
        module = source_site / name
        if not module.is_dir() or importlib.metadata.PathDistribution(metadata).version != pins[name]:
            raise RuntimeError(f"install {name}=={pins[name]} in the existing environment: {source}")
        for folder in (module, metadata):
            write_online_tree(package, folder, f"{site}/{folder.name}")
    # The online package keeps its downloaded wheels in a separate directory.
    # SASH configures the Windows compiler and CUDA paths from that wheel.
    package.writestr(
        f"{site}/lumine-runtime.pth",
        "import os, site; deps = os.environ.get('LUMINE_RUNTIME_DEPS'); "
        "site.addsitedir(deps) if deps else None\n",
    )


def prepare_lan_peer_runtime(stage: Path) -> Path:
    """Bundle Windows peer dependencies separately from the installed model runtime."""
    deps = stage / "lan-peer-deps"
    marker = deps / ".requirements-sha256"
    digest = digest_file(LAN_PEER_LOCK)
    if deps.exists():
        if marker.is_file() and marker.read_text(encoding="ascii").strip() == digest:
            return deps
        raise RuntimeError(f"Peer build dependencies do not match their lock: {deps}")
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("PIP_")}
    for key in ("PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE", "LUMINE_RUNTIME_DEPS"):
        env.pop(key, None)
    env.update(TEMP=str(stage), TMP=str(stage), PYTHONNOUSERSITE="1", PIP_CONFIG_FILE=os.devnull)
    subprocess.run(
        [str(DEV_PY / "python.exe"), "-B", "-m", "pip", "--disable-pip-version-check", "install",
         "--ignore-installed", "--no-input", "--no-deps", "--require-hashes", "--no-compile",
         "--cache-dir", str(PIP_CACHE), "--target", str(deps), "-r", str(LAN_PEER_LOCK)],
        check=True, env=env,
    )
    marker.write_text(digest + "\n", encoding="ascii")
    return deps


def build_online_exe(target: Path | None = None) -> None:
    """Build the single-file distribution without using a previous release as input."""
    lock = json.loads(ONLINE_LOCK.read_text(encoding="utf-8"))
    runtime = lock["runtime"]
    stage = ONLINE_STAGE.resolve()
    if stage != ONLINE_STAGE:
        raise RuntimeError(f"refusing redirected EXE staging directory: {ONLINE_STAGE}")
    stage.mkdir(parents=True, exist_ok=True)
    version = release_version()
    build_entry(stage, version)
    build_panel(stage)
    peer_runtime = prepare_lan_peer_runtime(stage)
    ui_source = stage / "panel" / "pudding-ui-source.json"
    ui = json.loads(ui_source.read_text(encoding="utf-8"))
    model = json.loads((ROOT / "launcher" / "model_manifest.json").read_text(encoding="utf-8"))["Lumine2"]
    info = {"package": ONLINE_PACKAGE_NAME, "display_name": PRODUCT_NAME, "version": version,
            "variant": "online", "model": MODEL_REPO,
            "model_bytes": model["bytes"], "model_revision": model["revision"],
            "source_commit": git_commit(), "upstream": "https://github.com/LumineResearch/Lumine2"}

    payload = stage / "payload.zip"
    log(f"packing the desktop program and {len(runtime['pypi_deps']) + len(runtime['torch_deps'])} runtime wheel pins")
    with zipfile.ZipFile(payload, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as package:
        for name in ("Lumine2.exe",):
            package.write(stage / name, name)
        launchers = ("启动器.cmd", "启动器-调试.cmd")
        for name in launchers:
            package.write(ROOT / "launcher" / name, name)
        package.write(ROOT / "tools" / "online_package_readme.txt", "使用说明.txt")
        package.write(ROOT / "LICENSE", "LICENSE")
        package.writestr("BUILD_INFO.json", json.dumps(info, ensure_ascii=False, indent=2) + "\n")
        package.writestr("launcher/runtime_manifest.json", json.dumps(runtime, ensure_ascii=False, indent=2) + "\n")
        package.writestr(f"launcher/{VERSION_FILE.name}", version + "\n")
        write_online_tree(package, ROOT / "launcher", "launcher", omit=("使用说明.txt", VERSION_FILE.name))
        write_online_tree(package, ROOT / "panel", "panel", omit=("assets", "pudding-ui-source.json"))
        write_online_tree(package, SERVER / "sash", "server/sash")
        for name in ("run_windows.cmd", "LICENSE"):
            package.write(SERVER / name, f"server/{name}")
        for folder in ("lumine2_client", "prompts"):
            write_online_tree(package, CLIENT / folder, f"client/{folder}")
        for name in ("config.json", "run.py", "LICENSE"):
            package.write(CLIENT / name, f"client/{name}")
        for file in ui["assets"]:
            package.write(stage / "panel" / file, f"panel/{file}")
        package.write(ui_source, "panel/pudding-ui-source.json")
        add_pudding_source(package, ui)
        for name in ("LICENSE.txt", "NOTICE.txt"):
            path = f"runtime/webview2/{name}"
            package.write(stage / path, path)
        write_online_tree(package, peer_runtime, "runtime/lan-peer-deps", omit=("Scripts", "bin"))
        write_bootstrap_python(package, lock["bootstrap"])

    installer = build_setup(stage, version)
    append_payload(installer, payload)
    target = target or ROOT / "dist" / f"{PRODUCT_NAME}.exe"
    target.parent.mkdir(parents=True, exist_ok=True)
    installer.replace(target)
    digest = digest_file(target)
    write_checksum(target, digest)
    log(f"executable v{version} ready: {target} ({target.stat().st_size / 10**6:.2f} MB)")
    log(f"SHA-256: {digest}")


def git_commit() -> str:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path)
    ap.add_argument("--skip-runtime", action="store_true")
    ap.add_argument("--files-only", action="store_true", help="re-copy launcher/panel/server/client into an existing package")
    ap.add_argument("--archive", action="store_true", help="create a model-free distributable ZIP and SHA-256")
    ap.add_argument("--online", action="store_true", help="build one Windows EXE with first-run dependency downloads")
    ap.add_argument("--exe", action="store_true", help="select the single-EXE output for --online")
    a = ap.parse_args()
    if a.online:
        if a.archive or a.out or a.skip_runtime or a.files_only:
            ap.error("--online creates one executable at the standard release path")
        build_online_exe()
    else:
        if a.exe:
            ap.error("--exe requires --online")
        out = a.out or ROOT / "dist" / PACKAGE_NAME
        build(out, a.skip_runtime, a.files_only)
        if a.archive:
            archive(out.resolve())
