# Lumine 2 一键包

在 Windows 上用 AI 玩游戏。选择游戏并输入任务，Lumine 2 会根据游戏画面生成键鼠操作。支持 NVIDIA CUDA 本机推理，也可把模型服务和游戏客户端分开运行。

**[下载 Windows x64 EXE](https://github.com/zaodonganqi/Lumine2-desktop/releases)** · [构建指南](docs/build-windows.md)

![Lumine 2 一键包的环境与模型面板](docs/windows-desktop.png)

## 开始使用

在「设置 → 语言」中可切换简体中文或 English，选择会保存在本机。

1. 从发布页下载 Windows x64 EXE，放到可写入的目录后双击，按 Windows 提示确认管理员权限。已有权重可在「环境与模型」中导入原目录。
2. 点击「一键启动」。首次联网准备约 **2.1 GB** 的推理依赖，未导入的模型另需约 **19.3 GB**。
3. 打开游戏并进入可操作画面。模型就绪后，在「游戏控制」选择游戏、输入任务，点击「开始」后切回游戏。切出时会暂停，可按 **Ctrl+F12** 停止。

内置《原神》《赛博朋克 2077》和《漫威蜘蛛侠 2》的游戏提示模板。玩其它游戏时，在「游戏」选择「其它」，再从「游戏窗口」选择已经打开的窗口。可以在任务指令里补充该游戏的键位。

**连续画面与前置帧。** 模型使用连续实机画面积累上下文。开局可能先返回几轮空动作，保持游戏在前台，让模型继续观察。出键所需的前置帧随场景和任务而变。

**模型设置。** 在「设置 → 模型设置 → 编辑」查看 40 系和 50 系预设。显存余量、上下文及其他改动按显卡系列保存，下一次启动模型时自动应用。检测到 50 系显卡时，首次准备环境还需约 161 MB 的官方 CuTeDSL 加速依赖。

两台电脑接入同一局域网时，GPU 电脑选择「服务端」，游戏电脑选择「客户端」。「服务端配置」可设设备名称、监听地址、服务端口和 P2P 端口。客户端首次使用局域网发现时扫描一次，设备变化后可在「客户端配置」里点「刷新」。发现单台服务端时自动选择，多台时可从列表选择，也可手动填写服务端 IPv4 地址和端口。画面按服务端的要求压缩，连接优先使用 libp2p QUIC，其次尝试经过身份校验的 TCP 直连，可回退到所选设备的局域网 HTTP。

**游戏日志浮窗。** 开始前勾选「在游戏画面上显示客户端日志」。左下角浮窗的上栏显示模型推理，下栏显示近期键鼠操作和推理耗时。完整记录可在「客户端日志」弹窗查看。浮窗可穿透鼠标，Lumine 2 的游戏窗口截图不会包含它。

## 更新

在「设置」里点击「检查更新」。新版下载并通过校验后，点击「安装并重启」。

手动更新时，把新版 EXE 放到原安装旁边双击。一键包会请求同一安装的旧窗口退出，等后台结束后更新并打开新版，保留已有模型和设置。

## 配置

- Windows 10 2004 或更新版本，或 Windows 11，均需 x64。
- 支持 FP8 的 NVIDIA 显卡，例如 RTX 40／50 系列，驱动 R580 或更新。CUDA 运行库随推理依赖准备。
- 推理后端和 GPU 自检来自 [Lumine 2 官方 Windows 实现](https://github.com/LumineResearch/Lumine2/blob/main/server/docs/INSTALL.zh-CN.md)。桌面端会随可用显存调整模型驻留。
- 建议 32 GB 内存、12 GB 显存和 30 GB 可用磁盘空间。

## 源码与许可

Lumine 2 上游代码使用 [Apache-2.0](LICENSE)。带 GPL 声明的面板与构建脚本使用 [GPL-3.0-only](panel/LICENSE)。EXE 内含 Pudding UI 对应源码和第三方许可。

[Lumine 2 上游](https://github.com/LumineResearch/Lumine2) · [模型权重](https://huggingface.co/LumineResearch/Lumine2) · [Pudding UI](https://github.com/Pudding-Player/Pudding-UI)

## 致谢

- 游戏日志浮窗的面板样式沿用了绝区零一条龙的游戏内日志 HUD。[绝区零一条龙源码](https://github.com/OneDragon-Anything/ZenlessZoneZero-OneDragon)
