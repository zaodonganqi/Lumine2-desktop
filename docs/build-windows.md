# Windows EXE 构建

发行版由 [tools/build_package.py](../tools/build_package.py) 在 Windows x64 上生成。下载成品的用户可以直接运行 EXE。

## 构建机准备

| 组件 | 版本和位置 |
| --- | --- |
| 打包 Python | CPython 3.13 x64。脚本读 `server/.install-cache/python/cpython-3.13-windows-x86_64-none`。v1.0.5 使用 3.13.18。 |
| 启动依赖 | 上述 Python 安装 `pip==26.3`，`client/.venv` 安装 `psutil==7.2.2`。版本由 [依赖锁](../tools/online_runtime_lock.json) 中的 `bootstrap` 指定。 |
| Windows 编译工具 | 桌面程序 `Lumine2.exe` 和单文件安装包都由 Rust 构建（`desktop` 目录，rustup 的 MSVC 工具链，链接器来自 Visual Studio 的 C++ 生成工具，Tauri 2），不再需要 WebView2 SDK，也不需要 .NET Framework 的 C# 编译器。 |
| Pudding UI | v1.0.5 使用 Pudding UI 提交 [c47b297](https://github.com/Pudding-Player/Pudding-UI/commit/c47b29716525f94ccec317e431a070107e782b51)。将已构建的 UI 源码目录设到 `PUDDING_UI_ROOT`。该目录需要 `src` 和 `dist/fonts`。 |
| JS 构建依赖 | Node.js、pnpm 11.22.0。 `PUDDING_BUILD_TOOLS` 指向含 `package.json` 和依赖的目录。v1.0.5 使用 esbuild 0.28.1、React 和 React DOM 19.2.8。 |

## 生成与检查

在仓库根目录运行下列 PowerShell 命令。

```powershell
python -B tools/build_package.py --online --exe
Get-FileHash -Algorithm SHA256 -LiteralPath "dist/Lumine 2 一键包.exe"
```

版本来自 [launcher/version.txt](../launcher/version.txt)。脚本输出 `dist/Lumine 2 一键包.exe` 及校验值。Python 和桌面程序由 EXE 内置，推理依赖和模型通过各自的版本或校验清单在首次运行时准备。

Windows 入口和推理内核同步自 [Lumine 2 官方提交 84abbb7](https://github.com/LumineResearch/Lumine2/commit/84abbb7b863ce5218368e3ce61937a4c229b5ed8)。源码部署使用 [server/install.ps1](../server/install.ps1) 和 [server/start.ps1](../server/start.ps1)。EXE 使用便携 Python 和锁定的 wheel，环境准备运行同一套 `sash.check_install --smoke` 检查。

发布时确认 EXE 的产品版本、内置面板和对应源码，并用现有安装检查覆盖升级。GitHub Release 附件可使用带平台和版本的文件名。
