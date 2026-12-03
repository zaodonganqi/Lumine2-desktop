# Lumine 2 一键包

在 Windows 上用 AI 玩游戏。选择游戏并输入任务，Lumine 2 会根据游戏画面生成键鼠操作。支持 NVIDIA CUDA 本机推理，也可把模型服务和游戏客户端分开运行。

**[下载 Windows x64 EXE](https://github.com/zaodonganqi/Lumine2-desktop/releases)** · [构建指南](docs/build-windows.md)

![Lumine 2 一键包的环境与模型面板](docs/windows-desktop.png)

## 开始使用

1. 从发布页下载 Windows x64 EXE，放到可写入的目录后双击，按 Windows 提示确认管理员权限。已有权重可在「环境与模型」中导入原目录。
2. 点击「一键启动」。首次联网准备约 **2.1 GB** 的推理依赖，未导入的模型另需约 **19.3 GB**。
3. 打开游戏并进入可操作画面。模型就绪后，在「游戏控制」选择游戏、输入任务，点击「开始」后切回游戏。切出时会暂停，可按 **Ctrl+F12** 停止。

内置《原神》《赛博朋克 2077》和《漫威蜘蛛侠 2》的游戏提示模板。

**连续画面与前置帧。** 模型使用连续实机画面积累上下文。开局可能先返回几轮空动作，保持游戏在前台，让模型继续观察。出键所需的前置帧随场景和任务而变。

两台电脑接入同一局域网时，打开「设置」里的「运行模式」。GPU 电脑选「仅服务端」并启动模型，游戏电脑选「仅客户端」。客户端环境就绪后会自动发现服务端。游戏任务优先使用 libp2p 的 QUIC 直连，QUIC 不可用时尝试经过身份校验的 TCP 直连，随后可回退到局域网 HTTP。客户端按服务端提供的分辨率和 JPEG 质量压缩画面，各条链路复用同一份 JPEG。请在信任的局域网内开启服务端模式。

**游戏日志浮窗。** 开始前勾选「在游戏画面上显示客户端日志」。左下角浮窗的上栏显示模型输出的推理文字，下栏显示完整客户端日志，包括动作。浮窗可穿透鼠标，Lumine 2 的游戏窗口截图不会包含它。

## 更新

在「设置」里点击「检查更新」。新版下载并通过校验后，点击「安装并重启」。

手动更新时，先关闭程序，再把新版 EXE 放到原安装旁边双击。覆盖升级会保留已有模型和设置。

## 配置

- Windows 10 2004 或更新版本，或 Windows 11，均需 x64。
- 支持 FP8 的 NVIDIA 显卡，例如 RTX 40／50 系列，驱动 R580 或更新。CUDA 运行库随推理依赖准备。
- 建议 32 GB 内存、12 GB 显存和 30 GB 可用磁盘空间。

## 源码与许可

Lumine 2 上游代码使用 [Apache-2.0](LICENSE)。带 GPL 声明的面板与构建脚本使用 [GPL-3.0-only](panel/LICENSE)。EXE 内含 Pudding UI 对应源码和第三方许可。

[Lumine 2 上游](https://github.com/LumineResearch/Lumine2) · [模型权重](https://huggingface.co/LumineResearch/Lumine2) · [Pudding UI](https://github.com/Pudding-Player/Pudding-UI)
