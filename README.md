<p align="center"><img src="docs/logo.png" width="120" alt="Lumine 2 标志"></p>

<h1 align="center">Lumine2 Desktop</h1>

<p align="center">Lumine2 原神一键包 · Windows 本地 GPU 推理桌面端</p>

<p align="center">
  <a href="https://github.com/zaodonganqi/Lumine2-desktop/releases/download/v1.0.5/Lumine2-Desktop-1.0.5-windows-x64.exe"><strong>下载 v1.0.5 · Windows x64 · 24.6 MB</strong></a>
  · <a href="https://github.com/zaodonganqi/Lumine2-desktop/releases/tag/v1.0.5">发布说明</a>
  · <a href="docs/build-windows.md">构建指南</a>
</p>

<p align="center"><img src="docs/windows-desktop.png" width="900" alt="Lumine2 Desktop 预览版的环境与模型页面，显示环境检测、模型导入和一键启动"></p>

这是基于 LumineResearch/Lumine2 制作的社区桌面移植。用 Pudding UI 管理运行环境、模型下载和游戏控制。服务端和客户端在 Windows 本机运行，使用 NVIDIA CUDA 推理。

## 开始使用

1. 下载 EXE，放到自己可写入的文件夹并双击。程序会在旁边创建 `Lumine2` 文件夹。
2. 在「环境与模型」完成检测。已经下载权重的用户可用「导入模型」选择原目录。
3. 点击「一键启动」。首次会准备约 **2.1 GB** 的推理依赖，未导入的模型另需约 **19.3 GB**。面板显示下载进度和速度。
4. 等模型服务就绪后，在「游戏控制」选择已打开的游戏，输入任务并切回游戏。切出会暂停键鼠输入，切回后按新画面继续。可在面板停止任务，或按 **Ctrl+F12**。

更新时先关闭旧窗口，再把新版 EXE 放在原安装旁边双击。升级会保留模型和设置。

## 电脑配置

| 项目 | 要求 |
| --- | --- |
| Windows | Windows 10 2004 或更新版本，或 Windows 11，均需 x64 |
| 显卡与驱动 | 支持 FP8 的 NVIDIA 显卡，例如 RTX 40 / 50 系列，驱动 R580 或更新 |
| 内存与磁盘 | 建议 32 GB 内存、12 GB 显存和 30 GB 可用磁盘空间 |
| 首次启动 | 需要联网。CUDA 运行库随推理依赖准备，系统缺少 Microsoft WebView2 时会提示安装 |

## 验证范围

v1.0.5 是 **公开预览版**。在 RTX 4070 SUPER 12 GB 上已验证桌面端、CUDA 推理、实机截图重放和隔离键鼠捕获。同开游戏的 26 轮样本中，模型请求耗时中位数为 **2.30 秒**。该场景的组合指令未完成。实际控制速度和动作效果取决于硬件、游戏场景及模型输出。EXE 当前未做代码签名，SHA-256 见发布说明。

## 源码与许可

- `launcher/` 包含 Windows 宿主、引导器和首启依赖准备。 `panel/` 包含桌面面板与本地进程管理。
- `client/` 负责画面采集和键鼠控制。 `server/` 提供本地推理服务。 `tools/` 包含打包脚本和依赖锁。
- Lumine2 上游代码使用 [Apache-2.0](LICENSE)。带 GPL 声明的面板前端及其构建脚本使用 [GPL-3.0-only](panel/LICENSE)。EXE 内含 Pudding UI 对应源码和第三方许可。

[Lumine2 上游](https://github.com/LumineResearch/Lumine2) · [模型权重](https://huggingface.co/LumineResearch/Lumine2) · [Pudding UI](https://github.com/Pudding-Player/Pudding-UI)
