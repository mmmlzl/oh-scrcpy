# OHScrcpy

类 scrcpy 的 OpenHarmony 投屏与控制工具。桌面端（Python）负责 HDC 连接管理、TCP 协议解析、H.264 解码显示、音频播放与键鼠事件捕获；设备端（C/NDK 原生程序）负责 AVScreenCapture 屏幕与音频采集、AVCodec H.264 硬件编码（Surface 模式）与输入注入。提供 **PySide6 图形界面**（一键启停设备端服务、画面触摸控制、音频开关）与命令行两种使用方式；设备链路 **无线调试优先、USB 自动兜底**。

通信链路：`hdc fport tcp:1234 tcp:1080`（桌面 localhost:1234 → 设备 127.0.0.1:1080），无线（`hdc tconn ip:port`）与 USB 场景相同。

```
┌───────────────── PC (Python 3.7+) ─────────────────┐        ┌──────── OpenHarmony 5.0+ 设备 ────────────────┐
│ client/main.py                                     │        │ ohscrcpy_server (C / NDK, root 或工程机)       │
│   ├─ input_capture.py   pynput 键鼠捕获 ─┐          │        │   ├─ input_inject.c  uinput/event/uitest      │
│   ├─ protocol.py        二进制协议封装   │ TCP      │        │   ├─ screen_capture.c                         │
│   ├─ decoder.py         ffmpeg 子进程解码│◄─────────┼────────┼───┤   AVScreenCapture(Surface RGBA)              │
│   └─ display.py         OpenCV 显示窗口  │          │        │   │   → OH_VideoEncoder(Surface) → H.264 NAL   │
│        (cv2.imshow + 统计叠加)           │          │        │   └─ 协议收发 / 心跳回显 / 有界帧队列          │
└───────────────▲──────────────────────────┘        └───────────────▲──────────────────────────────────────────┘
                │ localhost:1234                                     │ 0.0.0.0:1080
                └─────────────── hdc fport tcp:1234 tcp:1080 ───────┘
```

---

## 快速开始

**环境要求**：PC 需 Python 3.7+、ffmpeg、hdc；设备需 OpenHarmony 5.0+（API 12+）。零售机（非 root）不能执行自部署二进制，走 HAP 方案，见 [doc/HAP方案.md](doc/HAP方案.md)。

```bash
pip install -r client/requirements-gui.txt        # GUI 依赖（追加 PySide6）
python client/check_device.py                    # 可选：设备探测（型号/API/root/部署建议）
python client/gui.py                             # 图形界面：选部署方式 → 点「启动投屏」
```

命令行方式（root / 工程机二进制方案）：

```bash
bash scripts/build_server.sh                     # 构建设备端二进制
bash scripts/deploy.sh                           # 部署设备端（二进制失败自动回退 HAP）
python client/main.py                            # 连接并投屏；无线用 --tcp ip:port（失败自动回退 USB）
python client/main.py --input-backend hdc        # HAP 模式（控制优先 uitest RPC，失败回退 one-shot）
```

设备连接：无线调试先在设备开启"无线调试"，桌面执行 `hdc tconn ip:port`；USB 直连并允许调试授权。`hdc list targets` 可见后，客户端会自动执行 `hdc fport tcp:1234 tcp:1080`。

## 基本操作

- **投屏窗口**（GUI 连接成功后自动弹出，大小/位置跨启动记忆）：鼠标点击=触摸、按住拖动=滑动、**滚轮=指针位置上下滑动**（横向滚轮左右滑动；竖向滚轮附带极小同向横移以兼容左右翻页阅读 App：下滑=下一页、上滑=上一页，普通列表滚动不变；「投屏时滚轮同步可控」默认开：连接中光标在画面上滚轮只滚设备，在其它窗口滚轮时设备与当前窗口一起滚，关开关或断开即恢复）；Alt+左键拖动移动窗口，窗口边缘留给触摸手势；F6 缩小 / F7 放大（此两键不再直通设备）、F11 全屏（Esc 退出）、F12 全分辨率截图（存 `output/screenshots/`）。
- **主控制台**：设备连接（无线优先，失败自动回退 USB）、「投屏（一键启动）」启停、码率/分辨率/音频源/部署方式、投屏窗显示/透明度/置顶、音频静音/音量、运行日志；设置记忆在 `output/gui_settings.json`。
- **命令行模式**：物理键按 evdev 直通；F1=BACK、F2=HOME、F3=POWER、F4=VOL+、F5=VOL-；窗口内 `q` / Esc 退出。

## 文档导航

| 文档 | 内容 |
|---|---|
| [doc/使用指南.md](doc/使用指南.md) | 依赖、端到端运行顺序、GUI 使用要点、CLI 全部参数、打包 exe、快捷键与鼠标 |
| [doc/HAP方案.md](doc/HAP方案.md) | 零售机 HAP 方案：一次性签名配置、构建/部署/验收命令、运行时行为 |
| [doc/开发文档.md](doc/开发文档.md) | 目录结构、二进制 TCP 协议、构建设备端、脚本部署、测试与验证、设备差异「需验证」清单 |
| [doc/常见问题.md](doc/常见问题.md) | 权限与前提、输入注入方案说明、已知限制、故障排查 |
| [doc/功能列表.md](doc/功能列表.md) | 全部功能清单与实现状态 |
| [doc/修改记录.md](doc/修改记录.md) | 按日期记录的变更历史 |

## 开源许可

本项目采用 [MIT License](LICENSE) 开源（Copyright (c) 2026 devilCat）。

内置第三方资产 `client/assets/hmdriver2_uitest_agent_v1.1.0.so` 来自 [hmdriver2](https://github.com/codematrixer/hmdriver2)（MIT），许可全文见 `client/assets/LICENSE-hmdriver2.txt`。
