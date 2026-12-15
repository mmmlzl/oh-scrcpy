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

## 目录结构

```
oh-scrcpy/
├── README.md
├── .gitignore
├── client/                     Python 客户端
│   ├── requirements.txt        基础依赖（含 sounddevice，缺失自动降级）
│   ├── requirements-gui.txt    GUI 依赖（-r requirements.txt + PySide6）
│   ├── protocol.py             协议打包/解包（粘包、半包处理）
│   ├── decoder.py              ffmpeg 子进程解码封装 + PyAV 备选
│   ├── display.py              OpenCV 显示窗口（宽高比自适应、统计叠加）
│   ├── audio_player.py         PCM S16LE 播放（sounddevice，丢旧保低延迟）
│   ├── input_capture.py        pynput 键鼠捕获 → 0x10 控制包
│   ├── session.py              会话运行器（目标解析/重连/收发/分发，CLI+GUI 共用）
│   ├── device_link.py          无线调试优先、USB 兜底的目标解析（hdc tconn）
│   ├── server_ctl.py           设备端服务推送/启停（Python 版 deploy_binary）
│   ├── check_device.py         设备能力探测与部署策略建议
│   ├── setup_port_forward.py   hdc fport 检查/建立/重试
│   ├── gui.py                  PySide6 图形界面入口
│   └── main.py                 命令行入口（心跳、看门狗、自动重连、统计）
├── server/                     设备端 C 程序
│   ├── main.c                  入口：--fake/--audio 参数、会话循环、音频发送线程
│   ├── protocol.c / protocol.h 协议序列化/反序列化（大端、uint64、0x04/0x05）
│   ├── screen_capture.c/.h     AVScreenCapture + AVCodec Surface 编码链路（含音频回调）
│   ├── audio_queue.c/.h        有界音频块队列（32 块/256KB，满丢最旧）
│   ├── input_inject.c/.h       输入注入多后端（uinput/event/uitest/fake）
│   ├── fake_stream.c/.h        --fake 模式：内嵌真实 H.264 码流循环播放
│   ├── fake_stream_data.h      内嵌码流数组（scripts/gen_fake_stream.sh 生成）
│   ├── log.h                   hilog + stderr 双写日志
│   └── CMakeLists.txt          OHOS 原生工具链构建
├── scripts/
│   ├── build_server.sh         构建设备端二进制
│   ├── deploy_binary.sh        推送 /data/local/tmp + 后台启动（失败返回非 0）
│   ├── deploy_hap.sh           HAP 安装与拉起（回退方案）
│   ├── deploy.sh               先 binary，失败自动 hap，打印 FINAL DEPLOY MODE
│   └── gen_fake_stream.sh      生成假码流素材与内嵌 C 数组
├── tests/
│   ├── test_protocol.py        协议打包/解包/粘包/半包/边界
│   ├── test_client_decode.py   本地模拟设备端 → 解码链路（无需真机）
│   └── assets/fake.h264        短裸流素材（gen 脚本生成）
└── doc/
    ├── 修改记录.md
    └── 功能列表.md
```

---

## 依赖

**桌面端（PC）**
- Python 3.7+（开发环境为 3.10）
- `pip install -r client/requirements.txt` → numpy、opencv-python、pynput、sounddevice（音频播放；缺失自动禁用音频，不影响视频）；PyAV 可选
- GUI 模式另需：`pip install -r client/requirements-gui.txt`（追加 PySide6）
- ffmpeg（H.264 解码；生成假码流素材还需要带 libx264 的 ffmpeg）
- hdc 工具（来自 OpenHarmony SDK / DevEco，加入 PATH 或设 `OHSCRCPY_HDC`）
- 可选：`pip install av` 后可用 `--decoder pyav` 纯进程内解码

**设备端**
- OpenHarmony 5.0+（API 12+），H.264 硬件编码器可用
- 二进制方案：root 或工程机（能执行 `/data/local/tmp` 下二进制、能写 `/dev/uinput` 或 `/dev/input/event*`）
- HAP 方案：仓库内 `app/` 工程（原生 `.so` + NAPI 壳）；安装需普通 HAP + **华为账号自动签名**（零售机唯一可行路径）
- 构建：OpenHarmony Native SDK + cmake ≥ 3.10；HAP 完整构建需 DevEco Studio

---

## 二进制 TCP 协议

包头统一为 **4 字节类型 + 4 字节长度（均大端） + payload**。payload 上限 16MB，超限视为流失步，断开重连。

| 类型 | 名称 | 方向 | payload 布局 |
|---|---|---|---|
| `0x01` | 心跳 | 双向 | 空。客户端每 2s 发一次，设备端原样回显 |
| `0x02` | 视频配置 | 设备→客户端 | `u32 width, u32 height, u32 sps_len, u32 pps_len, sps, pps` |
| `0x03` | 视频帧 | 设备→客户端 | `u32 flags(bit0=关键帧), u64 pts_ms, Annex-B 数据` |
| `0x04` | 音频配置 | 设备→客户端 | `u32 sample_rate, u32 channels, u32 format(1=S16LE)`；设备端首块音频到达时才发送 |
| `0x05` | 音频帧 | 设备→客户端 | `u32 flags(bit0=麦克风源), u64 pts_ms, PCM S16LE` |
| `0x10` | 控制指令 | 客户端→设备 | `u8 cmd` + 参数，见下 |
| `0x11` | 视频参数 | 客户端→设备 | `u32 bitrate_bps`（大端）；请求编码器运行时改码率（设备钳 500000~200000000，旧设备忽略） |

`0x10` 控制指令：

| cmd | 含义 | 参数 |
|---|---|---|
| 1 | TOUCH_DOWN | `f32 x, f32 y`（归一化 0~1，大端 IEEE754） |
| 2 | TOUCH_MOVE | `f32 x, f32 y` |
| 3 | TOUCH_UP | `f32 x, f32 y` |
| 4 | KEY_DOWN | `u32 code` |
| 5 | KEY_UP | `u32 code` |

键码空间：`1=BACK, 2=HOME, 3=POWER, 4=VOLUME_UP, 5=VOLUME_DOWN`；**≥0x100 表示 Linux evdev 键码 + 0x100 偏移**（`KEY_A=30` 发送为 `0x11E`）。偏移是为了避免与逻辑键 1~5 冲突（evdev `KEY_ESC` 恰为 1）。

- 粘包/半包：Python 端 `Protocol.unpack(buf)` 返回 `(packets, remainder)`，残余字节回灌下次；C 端累积缓冲循环解析，不足返回 `NEED_MORE`。
- 设备端首帧前必发 `0x02`；客户端对每个关键帧拼接缓存的 SPS/PPS 再送解码器，保证解码器重启后也能恢复。
- 服务端语义：收到 `0x01` 立即回 `0x01`；**10 秒**未收到客户端任何包则关闭会话；客户端 **5 秒**未收到任何包则判定断开并重连。

---

## 构建设备端

```bash
export OHOS_SDK=/path/to/openharmony-sdk   # 其下应有 native/build/cmake/ohos.toolchain.cmake
bash scripts/build_server.sh
# 产物: server/build/ohscrcpy_server，默认 OHOS_ARCH=arm64-v8a
```

已用 **OpenHarmony 5.0.0 Release SDK（5.0.0.71 / API 12）** 实测交叉编译通过（Linux/Windows 均可；Windows 下脚本自动使用 Ninja，缺少时 `pip install cmake ninja`）。本仓库开发机上 SDK 位于 `output/ohos-sdk/sdk`（不入库）。

**无需 DevEco 的本地验证**：
- `bash scripts/build_hap.sh --native-only` —— 编译 `libohscrcpy.so`（含 NAPI）并自动跑 ArkTS 类型检查；
- `bash scripts/check_ets.sh` —— 用 ets SDK 自带的 ohos-typescript 分支对 `app/**/*.ets` 做 `--noEmit` 类型检查（声明来自真实 SDK：`component/**.d.ts`、`api/@ohos.*`）。注意本版 SDK 对 `.so` 导入只给 TS28014 警告、不校验 NAPI 表面（与 DevEco 同款行为），native 接口形状以 `app/entry/src/main/cpp/types/libohscrcpy/index.d.ts` 为准。

等价的手动命令：

```bash
cmake -S server -B server/build \
  -DCMAKE_TOOLCHAIN_FILE=$OHOS_SDK/native/build/cmake/ohos.toolchain.cmake \
  -DOHOS_ARCH=arm64-v8a -DOHOS_PLATFORM=OHOS -DCMAKE_BUILD_TYPE=Release
cmake --build server/build -j
```

**需验证**：`CMakeLists.txt` 中的链接库名（`native_avscreen_capture`、`native_media_venc`、`native_media_codecbase`、`native_media_core`、`native_window`、`hilog_ndk.z`）。不同 SDK 版本命名可能不同，若链接失败请对照本地 SDK 的 `native/sysroot/usr/lib/<arch>/` 实际 `.so` 文件名修改。

---

## 部署

### 自动（推荐）

```bash
bash scripts/deploy.sh [设备序列号]
```

行为：
1. 先走 **二进制方案**：`hdc file send` → `chmod +x` → `nohup` 后台启动 → `pidof` 校验；任何一步 stderr 出现 `Permission denied` / `not executable` / `Operation not permitted` 或退出码非 0，脚本以非 0 退出。
2. 二进制失败自动回退 **HAP 方案**：`hdc install -r` → `hdc shell aa start` → 进程存活校验。
3. 最终打印 `FINAL DEPLOY MODE: binary|hap`。

相关环境变量：

| 变量 | 作用 |
|---|---|
| `OHSCRCPY_HDC` | hdc 完整路径（默认 `hdc`，多版本叠加时可能是 `hdc_std`） |
| `OHSCRCPY_MODE` | `auto`（默认）/ `binary`（不自动回退）/ `hap` |
| `OHSCRCPY_BIN` | 指定要部署的二进制路径 |
| `OHSCRCPY_SERVER_ARGS` | 追加给设备端服务的参数，如 `--fake` |
| `OHSCRCPY_HAP` / `OHSCRCPY_BUNDLE` / `OHSCRCPY_ABILITY` | HAP 路径（默认 `build/OHScrcpyServer.hap`）/ bundle / ability |
| `OHSCRCPY_BUILD_HAP` | `1` = HAP 缺失时先自动执行 `scripts/build_hap.sh` |
| `OHSCRCPY_HAP_STOP` | `1` = 仅执行 `aa force-stop` 停止 HAP 服务 |

### 手动二进制（等价于脚本三步）

```bash
hdc file send server/build/ohscrcpy_server /data/local/tmp/ohscrcpy_server
hdc shell chmod +x /data/local/tmp/ohscrcpy_server
hdc shell /data/local/tmp/ohscrcpy_server                 # 前台（能看到实时日志）
# 或后台: hdc shell "nohup /data/local/tmp/ohscrcpy_server --port 1080 > /data/local/tmp/ohscrcpy.log 2>&1 &"
# 日志:   hdc shell cat /data/local/tmp/ohscrcpy.log
```

### 端口转发

客户端 `main.py` 启动时自动执行 `hdc fport tcp:1234 tcp:1080` 并校验（已存在则复用，冲突则先移除）。手动：

```bash
hdc fport tcp:1234 tcp:1080
hdc fport ls        # 应能看到 'tcp:1234 tcp:1080' [Forward]
```

### 二进制 vs HAP

| | 二进制方案 | HAP 方案（零售机） |
|---|---|---|
| 前提 | root / 工程机，可执行自部署二进制 | 普通 HAP + 华为账号自动签名（DevEco 一次性配置） |
| 屏幕采集 | native AVScreenCapture（Surface RGBA） | 同一份原生代码编成 `.so`，NAPI 加载后进程内采集（首次连接弹系统录屏授权） |
| 输入注入 | `/dev/uinput` 或 `/dev/input/event*`（root）/ uitest | **PC 侧** `hdc shell uitest uiInput`（设备端忽略 0x10） |
| 部署 | `hdc file send` | `hdc install -r` + `aa start` |
| 本仓库 | 完整实现 | 完整实现（`app/` 工程 + `scripts/build_hap.sh`） |
| 零售机 | 不可用（HMMAC 禁执行 `/data/local/tmp`） | 可用（需授权弹窗 + 前台保持） |

---

## 运行顺序（端到端）

**设备连接方式：优先无线调试，无线不可用时自动回退 USB。**
- 无线：设备开发者选项打开"无线调试"，记下 IP 与端口；桌面执行 `hdc tconn ip:port` 后 `hdc list targets` 能看到该目标。
- USB：设备连接电脑并允许调试授权，`hdc list targets` 显示序列号。

```bash
# 0) 可选：设备探测
python client/check_device.py            # 展示型号/API/架构/root 与部署建议

# 1) 构建设备端（二选一）
bash scripts/build_server.sh             # root/工程机：二进制
bash scripts/build_hap.sh                # 零售机：HAP（首次需 DevEco 自动签名，见「HAP 方案」）

# 2) 图形界面（推荐）：一键推送启动服务 + 连接 + 画面/触摸/音频
pip install -r client/requirements-gui.txt
python client/gui.py

# 或 命令行：
bash scripts/deploy.sh                   # 部署设备端（手动方式；二进制失败自动回退 HAP）
bash scripts/verify_hap_e2e.sh           # 零售机一键验收（构建→部署→fport→协议冒烟）
python client/main.py --tcp 192.168.1.20:8710   # 无线优先；去掉 --tcp 则走 USB/自动
python client/main.py --input-backend hdc       # HAP 模式（控制优先 uitest RPC，失败自动回退 one-shot）
```

GUI 使用要点（双窗口：主窗口 = 控制面板，投屏画面 = 独立窗口）：
- "设备"分组：填无线地址后点"无线连接"（失败会自动回退 USB 目标列表）；"刷新"列出当前 hdc 目标；hdc 留空会自动探测（项目内 SDK 与常见安装位置）。
- "投屏（一键启动）"分组：选产物路径（默认 `server/build/ohscrcpy_server`）与 fps/码率/分辨率/音频源/部署方式/HAP 路径，以及本地/设备端口；点"启动投屏"=部署/拉起手机端服务并自动连接，成功后自动弹出投屏窗（HAP 已安装且文件未变时跳过重装：App 存活直接连，未运行则 `aa start`；HAP 文件变了/首次/未装才 `install -r`）；点"停止投屏"=立即停止输入注入、隐藏投屏窗、结束会话并关闭手机端 App（HAP `aa force-stop` / 二进制 `stop_server`），下次启动重新弹录屏授权。
- 码率实测（`scripts/probe_max_bitrate.py`，逐档 0x11 + 实际吞吐 + hilog rc）：编码器接受到 100 Mbps（128 Mbps rc=3 被拒）；当前无线链路持续约 13~17 Mbps → 码率框上限 100000 Kbps、默认与旁边提示"建议 10000"（留余量，含音频约 1.5 Mbps）。
- "投屏窗"分组：显示/隐藏投屏窗（Alt+F4 关闭只隐藏，不断会话）、透明度、投屏窗置顶。
- 投屏窗口：连接成功后自动弹出（默认右下角、按手机比例）；画面内鼠标点击=触摸、按住拖动=滑动、**滚轮=在指针位置上下滑动**（横向滚轮/触摸板横向=左右滑动；一格约滑 6% 屏高，滚动中合并成一条 swipe 手势注入），窗口边缘不缩放、专供触摸（设备侧边返回手势可直接用）；Alt+左键拖动移动；焦点在投屏窗时 F6 缩小 / F7 放大（等比，该两键不再直通设备）、F11 全屏（Esc 退出全屏）、F12 截图（`output/screenshots/`，始终全分辨率）；透明度与音量都可用滑条或数值框直接输入；置顶在控制台调节。
- 音频：静音/音量即时生效；设备端音频源在"投屏（一键启动）"分组选择（内录/麦克风/关闭）。
- 设置自动记忆在 `output/gui_settings.json`（无线地址、路径、参数、两窗口位置尺寸）。
- 开发调试：`python client/gui.py --fake-video` 合成模拟画面验证 UI（无需真机）。

常用参数（`python client/main.py -h` 查看全部）：

| 参数 | 说明 |
|---|---|
| `--port 1234` / `--remote-port 1080` | 本地 / 设备端口 |
| `--tcp ip:port` | 无线调试地址：优先 `hdc tconn`，失败自动回退 USB |
| `-t/--serial` | 多设备时指定 USB 序列号（无线目标以目标 ID 呈现） |
| `--no-forward` | 跳过自动 fport（已手动建立时） |
| `--no-input` | 只投屏，不捕获键鼠 |
| `--no-audio` | 不播放设备音频（默认播放；无 sounddevice 时自动静默） |
| `--decoder ffmpeg\|pyav` | 解码后端（默认 ffmpeg 子进程） |
| `--ffmpeg /path/to/ffmpeg` | 指定 ffmpeg |
| `--max-width/--max-height` | 显示窗口上限（默认 1280×800，内部保持宽高比） |
| `--click-test` | 收到首个 0x02 后回环发送点击 (0.5, 0.5) |
| `--serial/-t`、`--hdc` | 多设备 / 自定义 hdc |
| `--exit-on-disconnect` | 掉线即退出（默认自动重连） |
| `--verbose` | 调试日志（含 ffmpeg stderr 尾部） |

设备端音频参数（`ohscrcpy_server`）：

| 参数 | 说明 |
|---|---|
| `--audio on\|off` | 音频转发开关（默认 on；采集失败自动降级，不影响视频） |
| `--audio-source playback\|mic` | 音频源：内录（设备媒体声音，默认）/ 麦克风；内录初始化失败会自动回退麦克风 |

### 打包桌面端为 exe（Windows 双击运行）

```bash
pip install -r client/requirements-gui.txt
bash scripts/build_gui_exe.sh
# 产物: 项目主目录 OHScrcpy.exe（单文件，双击即用）
```

- 默认输出到**项目主目录**（`OHScrcpy.exe`），运行时自动就近查找：ffmpeg（`output/ffmpeg-tools/imageio_ffmpeg/binaries/ffmpeg*.exe`）、hdc（SDK `toolchains/hdc.exe` 或 PATH/界面填写）、设备端二进制（`server/build/ohscrcpy_server`），无需复制到主目录。
- 首次运行会在主目录生成 `output/gui_settings.json`（设置记忆）与 `output/screenshots/`（截图）。
- 若把 exe 拷到其他机器单独使用，则需自备 ffmpeg.exe/hdc.exe 放在 exe 同目录（或加 PATH），设备端二进制通过界面"推送并启动"时选择。
- 打包版不依赖本机 Python 环境。

客户端行为：每秒打印 `收包 fps | 解码 fps | 端到端 p50（心跳时钟校准）| 分辨率`（音频激活时附音频统计）；掉线后 1→2→4→5 秒退避重连并重新校验 fport，不崩溃。

### 快捷键与鼠标

- 鼠标（CLI）：左键按下/抬起 = 触摸按下/抬起，按住移动 = 触摸滑动；坐标以 **OpenCV 窗口矩形** 归一化为 0~1；窗口外事件忽略。
- 键盘（CLI）：物理键按 evdev 直通（含 Shift/Ctrl 等修饰键，打字语义完整）；**F1=BACK，F2=HOME，F3=POWER，F4=VOL+，F5=VOL-**；键盘媒体的音量键也映射到音量。
- 窗口内按 `q` 或 Esc 退出；关闭窗口即退出。
- GUI：不使用全局键盘钩子——鼠标/键盘只在投屏窗口内映射到设备（点击画面获取焦点）；鼠标滚轮在投屏窗内映射为在指针处上/下滑动（横向滚轮为左右滑动；经 uitest swipe 注入，`client/gui.py` 的 `WHEEL_STEP_FRAC` 与 `client/input_hdc.py` 的 `_SCROLL_SPEED` 可调手感）；**F6=缩小、F7=放大**（此两键被窗口快捷键占用，不再直通设备）、F11 全屏、全屏下 Esc 退出、F12 截图存 `output/screenshots/`；标题栏「–」与鼠标侧键都会隐藏两窗，两窗全不可见时托盘图标一并隐藏，唤回用鼠标侧键（恢复时主控不置顶不抢前台，投屏窗保持置顶）；托盘双击/菜单勾选可主动把主控拉到前台。

---

## 测试与验证

### 1) 单元测试（无需设备）

```bash
pip install -r client/requirements.txt
python -m unittest discover -s tests -v
```

- `test_protocol.py`：0x01/0x02/0x03/0x10 往返、按 1/3/7/13 字节分片喂流的粘包重组、半包拼接、超长长度保护、float 精度。**无需任何依赖，必过**。
- `test_client_decode.py`：本地 TCP 线程模拟设备端（发送 `tests/assets/fake.h264` 的 NAL），客户端 `H264Decoder` 需解出 ≥5 帧且尺寸正确。缺 numpy / ffmpeg / 素材时自动 skip（有明确提示）。
- 协议跨语言互通（开发者本地，可选）：`python output/hostbuild/gen_vectors.py` 由 Python 协议生成字节向量，再用任意 C 编译器编译 `output/hostbuild/proto_host_test.c` + `server/protocol.c` 与向量做字节级比对（`output/` 不入库）。

素材再生成（需要带 libx264 的 ffmpeg；若本机没有，可 `python -m pip download imageio-ffmpeg -d output/wheels` 解包获取内置 ffmpeg.exe 后 `FFMPEG=/path/to/ffmpeg.exe bash scripts/gen_fake_stream.sh`）：

```bash
bash scripts/gen_fake_stream.sh
```

### 2) `--fake` 模式（设备端无采集权限时验证协议层与客户端链路）

```bash
hdc shell "/data/local/tmp/ohscrcpy_server --fake"
python client/main.py        # 自动 fport；应看到 160x120 测试图案（内置码流），心跳/统计正常
```

`--fake` 使用**内嵌的真实 H.264 码流**（scripts/gen_fake_stream.sh 生成并 xxd 进 `server/fake_stream_data.h`），走与真实采集完全相同的队列/协议/发送路径；输入后端默认强制 `fake`（注入只打日志）。若内嵌码流为空（生成失败），服务会 WARN 并退化为"仅协议/心跳/控制"模式。

### 3) 回环测试（真实设备）

```bash
python client/main.py --click-test
```

收到首个 0x02 后客户端发送点击 (0.5, 0.5) 的 0x10 包；设备端日志打印：

```
控制: TOUCH_DOWN norm=(0.500, 0.500) -> OK
控制: TOUCH_UP   norm=(0.500, 0.500) -> OK
```

查看设备日志：`hdc shell cat /data/local/tmp/ohscrcpy.log`。若 `-> FAILED`，日志里带错误码：
- 业务错误码 **201** = 权限不足（uitest/HAP 注入无 CONTROL_DEVICE 或 ACL）；
- 业务错误码 **401** = 参数错误（uitest 命令/keyCode 数值不匹配，见"需验证"清单）；
- 负数 = Linux errno 取负（如 `-13` EACCES 无写权限、`-1` EPERM），检查是否 root、`/dev/uinput` 是否存在。

### 4) 端到端验收清单

1. **设备探测**：`python client/check_device.py` 看到序列号/型号/API；
2. **部署**：`bash scripts/deploy.sh` 打印 `FINAL DEPLOY MODE: binary`（或 `hap`）；
3. **端口转发**：客户端日志出现 `端口转发已存在/建立成功: tcp:1234 -> tcp:1080`；
4. **收到视频配置包**：客户端日志 `收到视频配置包: WxH (SPS n B, PPS n B)`；
5. **显示画面**：窗口出画面，每秒统计在滚动；
6. **点击回环**：`--click-test` 后设备日志 `控制: TOUCH_DOWN ... -> OK`，且屏幕上生效。

---

## 权限与前提（务必先读）

| 权限/前提 | 用途 | 说明 |
|---|---|---|
| root / 工程机 | 二进制方案 | 执行 `/data/local/tmp` 二进制、写 `/dev/uinput` 或 `/dev/input/event*`；零售机不可用 |
| 屏幕采集授权 | AVScreenCapture | 首次采集通常有系统授权/隐私弹窗（`AVScreenCapture` 路径）。**raw 二进制无 HAP/Ability token 时该弹窗链路可能不可达**，`OH_AVScreenCapture_Init` 或 `StartScreenCaptureWithSurface` 会返回 `2 (OPERATE_NOT_PERMIT)` — 这是"权限/授权"问题，不是协议 bug；先用 `--fake` 验证链路，再按设备情况处理授权 |
| `ohos.permission.CAPTURE_SCREEN` | 系统采集权限（本方案**不声明**） | 普通签名 HAP 声明受限权限会导致签名/安装失败；采集改走系统授权弹窗（首次连接弹"允许录屏"）。系统签名/ACL 场景可另行收紧 |
| `EXEMPT_CAPTURE_SCREEN_AUTHORIZE` | 跳过采集授权弹窗 | 常见于开发板镜像的构建/持久化参数，**具体键名与生效条件需验证**；不是公开权限 |
| `ohos.permission.CONTROL_DEVICE` | inputEventClient 注入（本方案**不需要**） | HAP 路径的控制由 PC 侧 `hdc shell uitest uiInput` 完成，无需设备端注入权限 |
| `ohos.permission.INTERNET` | HAP 内监听/联网 | 已写入 `app/entry/src/main/module.json5`（system_grant，安装即得） |

失败点对照：

| 步骤 | 典型失败 | 含义 |
|---|---|---|
| `chmod +x` / 直接执行 | `Permission denied`、`not executable` | 无执行权限或分区挂载 `noexec` → 换目录或走 HAP |
| 采集初始化 | `Init` 返回 2 | 授权弹窗未在设备上点"允许"（HAP 方案），或无采集权限（二进制/shell 进程） |
| 采集启动 | `StartScreenCaptureWithSurface` 返回 2 或 5400xxx | 同上，或 SysCap 缺失 |
| 输入注入 | 201 / 401 / 负 errno | 权限不足 / 参数错误 / 设备节点不可写 |

### 关于输入注入方案（重要）

`@ohos.multimodalInput.inputEventClient` 是 **ArkTS 系统 API**（普通应用不可用，需 `CONTROL_DEVICE` + 系统签名/ACL），纯 C 进程也无法直接调用。本仓库的两种落地方式都绕开了它：

- **二进制方案**：注入后端顺序为 `uinput`（创建虚拟触摸+按键设备）→ `event`（直接写已存在的触摸屏）→ `uitest`（CLI 兜底）。用 `--input-backend` 可强制指定，`fake` 只打日志。
- **HAP 方案（零售机，已内置）**：设备端 .so 忽略 0x10；PC 端 `client/input_hdc.py` 负责注入。默认优先走 `client/input_rpc.py` 的 uitest daemon RPC：自动备份并替换 `/data/local/tmp/agent.so` 为内嵌的 hmdriver2 agent（原文件留存 `/data/local/tmp/agent.so.ohsc_bak`），启动 daemon 后经 8012 + `hdc fport` 长连接注入 click/longClick/swipe/triggerKey；不可用时逐事件回退 `hdc shell uitest uiInput`（文本合批固定走 one-shot）。关闭时会移除自己的 fport 并停掉自己启动的 daemon，但保留 agent 与备份；需要恢复原 agent 时先停 daemon，再 `rm -f /data/local/tmp/agent.so && cp /data/local/tmp/agent.so.ohsc_bak /data/local/tmp/agent.so && chmod 644 /data/local/tmp/agent.so`。该 RPC 协议非华为官方开放协议，daemon 运行期间监听 `0.0.0.0:8012` 且无鉴权。

### HID DDK 概要（不适用于手机，仅记录）

OpenHarmony 提供 HID DDK：`hid/hid_ddk_api.h`、`libhid.z.so`（API 11）：`OH_Hid_Init` → `OH_Hid_CreateDevice(Hid_Device*, Hid_EventProperties*)` → `OH_Hid_EmitEvent(deviceId, items[], len)` → `OH_Hid_DestroyDevice`。但官方限制：**仅支持 PC/2in1，且必须在 DriverExtensionAbility 生命周期内使用**，ACL 权限 `ohos.permission.ACCESS_DDK_HID`。手机上不可用，故未作为本仓库主路径。

---

## 已知限制

1. **端到端延迟实测**：活跃画面下 pts 端到端 p50 约 50~90ms（含 AVScreenCapture 编码管线、无线链路、PyAV 解码与渲染）；设备端发送队列已降到 2 帧，无线抖动时宁可丢帧不积压。静止时系统编码器只给少量重复帧，属正常。
2. **零售机（非 root）不能执行自部署二进制**：`chmod/exec` 会失败，只能走 HAP（普通签名 + 华为账号自动签名即可，见 HAP 章节）。
3. **HAP 方案的限制**：采集依赖系统授权弹窗（每次 PC 建立新会话开始采集时手机都会弹"允许录屏"，进程重启/重装同样需重新允许）；控制注入优先走 uitest daemon RPC（click/key 约 0.13~0.16s、swipe 约 0.06~0.22s、长按约 1.6s），不可用时回退 one-shot（约 0.6s，drag 仍 ≥2s）；拖拽/滑动被折算为直线 swipe；RPC 依赖非官方 hmdriver2 agent，切换 agent/daemon 会打断同一手机上其他 uitest 会话，daemon 运行期间 8012 对局域网暴露；HAP 默认码率 8 Mbps，PC 连接后 GUI 码率框经 `0x11` 动态改编码器码率（500~100000 Kbps；实测编码器接受至 100 Mbps，无线链路持续约 13~17 Mbps，建议 10000 Kbps），改码率无需重装/重授权（重装会重置录屏授权）；**后台已支持：长时任务 `audioRecording+dataTransfer` 真机生效，切后台会话不中断**；熄屏仍停帧（需保持屏幕常亮）；换设备后需在 DevEco 重新自动签名并重建 HAP。
4. **未启用 B 帧/低延迟编码键**：`OH_MD_KEY_MAX_B_FRAMES` 与低延迟键在 5.0 文档中**未证实**，代码只设置 CBR 之外的通用键（码率/帧率/I 帧间隔）；若编码器默认含 B 帧，延迟会更高，可在本地 SDK 核对后自行加键。
5. **`uitest` 后端**：拖拽会降级为 `swipe` 手势；只支持 BACK/HOME/POWER/VOL± 特殊键，普通字母键不支持。语法与 keyCode 数值**需验证**。
6. **鼠标坐标依赖 `cv2.getWindowImageRect`**：Windows 上可靠；部分 Linux OpenCV 后端返回 0，此时鼠标事件不转发（键盘不受影响）。
7. 单客户端；无剪贴板同步、无文件传输。音频为 PCM S16LE 直传（1.5Mbps@48k 双声道），链路带宽不足时可改用 `--audio off` 或后续接 AAC/Opus。
8. 心跳语义是"任何包"活性检测：视频持续在流时，心跳超时基本不会触发；设备静默 >5s 时客户端按断开处理。
9. PTS 单位按微秒换算毫秒（`attr.pts/1000`），个别 SDK 若以毫秒返回，统计延迟会失真（不影响出画面）。
10. 内录音频依赖 `CAPTURE_AUDIO_OUTPUT` 级权限，shell 进程下可能被拒（表现为"3 秒内未收到音频数据"警告）；此时改用 `--audio-source mic`（麦克风）或接受无音频。无线调试录像/投屏的带宽与时延取决于 Wi-Fi 质量。

---

## 故障排查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| `hdc list targets` 为空 | USB/调试未开/未授权 | 开开发者模式与 USB 调试，确认设备弹窗 |
| 无线连接失败 | `hdc tconn` 语法/端口错误、设备授权弹窗未确认 | GUI 会自动回退 USB；手动 `hdc tconn ip:port` + `hdc list targets` 查看原始输出 |
| 没有声音 | 内录音频权限被拒 / sounddevice 未安装 / 设备端 `--audio off` | 看客户端日志（音频禁用原因）与设备端 `3 秒内未收到音频数据` 警告；改用 `--audio-source mic`；`pip install sounddevice` |
| fport 失败 | 设备不允许 fport / hdc 版本差异 | 手动 `hdc fport ...` 看原始输出；老设备试 `hdc_std`（`OHSCRCPY_HDC`） |
| `FINAL DEPLOY MODE: none` | 二进制与 HAP 都失败 | 看两个脚本的 ERROR 输出；检查 root/签名 |
| 部署成功但客户端 `连接 localhost:1234 失败` | 设备端服务未存活 / 端口不同 / fport 未建立 | `hdc shell pidof ohscrcpy_server`；`hdc shell cat /data/local/tmp/ohscrcpy.log`；`hdc fport ls` |
| 服务进程消失 | SELinux/权限/架构不符/采集初始化崩溃 | 前台运行 `hdc shell /data/local/tmp/ohscrcpy_server` 看报错；确认 `--width/--height` 与架构 |
| 日志 `Init 失败: 2 [OPERATE_NOT_PERMIT]` | 采集授权/签名/白名单 | 见"权限与前提"；开发板可查 `EXEMPT_CAPTURE_SCREEN_AUTHORIZE`；先 `--fake` 验证链路 |
| 客户端无窗口、只有统计"收包 0" | 没收到 0x02/0x03 | 看设备日志是否 `已发送 0x02`；检查是否 CSD 缺失（编码器可能未输出 SPS/PPS） |
| 有窗口但黑屏 | 关键帧未解出 / ffmpeg 异常 | `--verbose` 看 ffmpeg stderr 尾部；确认系统 ffmpeg 支持 H.264 |
| 自己调解码参数后 0 帧且 ffmpeg 无报错 | 输入侧加了 `-fflags nobuffer` | 该参数在不可 seek 的 stdin 管道上会丢弃探测期数据（ffmpeg 9 实测 0 帧）；不要添加，客户端默认用 `-probesize 32 -analyzeduration 0 -flags low_delay` |
| 5 秒超时反复断开 | 设备端崩溃/被冻结/网络未通 | 看服务日志与 `hilog \| grep OHScrcpy` |
| 点击 `FAILED` + 201 | 权限不足 | uitest/HAP 无 CONTROL_DEVICE；改用 root `/dev` 注入 |
| 点击 `FAILED` + 401 | 参数错误 | uitest keyCode/命令不匹配（需验证项）；坐标越界被钳制不应报 401 |
| 键盘部分字符无反应 | 物理布局差异/未映射 | 目前按 US 布局映射；见 `input_capture.py` 的字符表 |
| 画面比例不对 | `--width/--height` 与真实屏幕不符 | 用触摸 ABS 探测值或实际分辨率；客户端窗口始终按 0x02 尺寸等比缩放 |

---

## "需验证"清单（设备差异点集中区）

代码与脚本中所有"需验证"标记的聚合，首次上真机时逐项核对：

1. AVScreenCapture：回调 setter 命名（`SetErrorCallback/SetStateCallback`）、`OH_AVScreenCaptureStateCode` 类型名、`AV_SCREEN_CAPTURE_ERR_*` 枚举全量成员；
2. 编码器：Surface 输入的 pixel format（NV12 vs 专用 SURFACE_FORMAT=4 的重试路径）、`OH_AVCodecCallback` 成员名（`onNeedInputData` vs `onNeedInputBuffer`）、`attr.pts` 单位（微秒假设）；
3. 低延迟/B 帧相关 `OH_MD_KEY_*` 是否存在于本地 SDK；
4. `OH_MD_KEY_FRAME_RATE`(double)/`OH_MD_KEY_BITRATE`(int64) 设置 API 与类型；
5. 链接库名（见"构建设备端"）；
6. `uitest uiInput click/swipe/keyEvent` 语法与 OH KeyCode 数值（HOME=1/BACK=2/POWER=18/VOL±=16/17 为候选）；
7. `hdc shell aa start -a -b` 参数、HAP 的 bundle/ability 名称；
8. `ohos.permission.CAPTURE_SCREEN` 的等级（system_basic/system_core 资料冲突）、`EXEMPT_CAPTURE_SCREEN_AUTHORIZE` 的键与生效条件、`CONTROL_DEVICE` 等级；
9. `inputEventClient.injectTouchEvent/injectKeyEvent` 的入参形状（`windowId` 是否必需）、业务错误码 201/401 的触发条件；
10. `pidof`/`ps -ef` 在设备 toolbox 的存在性（部署脚本已做双重探测）；
11. HID DDK 的 ACL 权限名 `ohos.permission.ACCESS_DDK_HID` 与 DriverExtensionAbility 限制（已按官方文档记录）；
12. 音频采集：`OH_AVScreenCapture_SetDataCallback` 回调形态（API10/11 三参数）、`OH_AudioBuffer` 字段与时间戳单位、`innerCapInfo.audioSource = OH_SOURCE_DEFAULT` 的内录语义、`CAPTURE_AUDIO_OUTPUT` 在 shell 进程下的放行情况；
13. `hdc tconn ip:port` 的语法与 `-remove`、无线目标在 `list targets` 的呈现格式（不同 hdc 版本差异）。

---

## HAP 方案（零售机 / 仓库内置工程）

零售机（实测 ALN-AL00 / HarmonyOS 7.0.0.111 / API 26）受 HMMAC 限制禁止执行 `/data/local/tmp` 二进制（`nohup: exec ... Permission denied`，exit 126），HAP 是唯一路径。仓库内 `app/` 工程把 `server/` 原生代码编成 `libohscrcpy.so`，由 NAPI 壳加载运行（**HAP 是壳，.so 是本体**），TCP 1080 与 0x02/0x03/0x04/0x05 协议与二进制方案完全一致；0x10 控制包由客户端拦截改走 PC 侧 `hdc shell uitest`，设备端记录一条日志后忽略。

### 一次性签名配置（需人工一次）

1. 安装 DevEco Studio（developer.huawei.com，需登录账号下载），在 DevEco 中打开 `app/`；若提示 hvigor 版本不匹配，按提示 Sync/迁移即可。（本机已实测 DevEco Studio 26.0.1.450，安装于 `D:/deveco/DevEco Studio`，内置 SDK 仅 API 26 —— 与本机设备一致；`build_hap.sh` 会自动探测该路径，也可用 `DEVECO_HOME` 指定。）
2. DevEco 内登录华为账号；设备开启开发者模式且 `hdc list targets` 可见。
3. File > Project Structure > Signing Configs 勾选 **Automatically generate signature** → Apply（自动回写 `app/build-profile.json5` 并在 `~/.ohos/config` 生成签名材料）。

之后全程 CLI：

```bash
bash scripts/build_hap.sh          # hvigorw assembleHap → build/OHScrcpyServer.hap（签名版）
bash scripts/deploy_hap.sh         # install -r → aa start → 进程存活校验
bash scripts/verify_hap_e2e.sh     # 一键验收：构建(可跳过)+部署+fport+协议冒烟(心跳/0x02)
# 控制/流走既有链路：
python client/main.py --input-backend hdc   # 或 GUI「部署方式」选 "HAP（零售机）"
```

仅验证 C/NAPI/ArkTS（无需 DevEco）：`bash scripts/build_hap.sh --native-only`（编 .so + ArkTS 类型检查）。

签名前做全量编译验证：`OHSCRCPY_SKIP_SIGN_CHECK=1 bash scripts/build_hap.sh` —— 跳过签名前置检查，产物另存为 `build/OHScrcpyServer-unsigned.hap`（**不可安装**，仅供编译验证）。已实测 DevEco 26/API26 下 BUILD SUCCESSFUL 22s（CMake+Ninja 原生 .so + CompileArkTS + PackageHap）。API 26 起版本字段用语义化字符串：`compatibleSdkVersion/targetSdkVersion` 为 `"26.0.0"`（`26.0.1` 是 SDK 增量版，设备 7.0.0.111 会以 "older sdk version" 拒绝安装；`5.0.0(12)` 旧格式在 API 26 的 hvigor 下无法使用新长时任务接口）。注意脚本直接用 DevEco 内置 `node` 执行 `hvigorw.js`（Git Bash 下 `cmd //c` 调 `.bat` 会失效）。

### 运行时行为

- App 打开即自动启动 TCP 1080 服务；**每次 PC 建立新会话开始采集时手机弹系统录屏授权**（实测同一进程内重新连接也会弹），点"允许"（拒绝后在 App 页点"启动服务"重新触发；`aa force-stop` 重装/重启后授权同样重置，需重新允许）。
- **后台运行（真机实测）**：长时任务以 `["audioRecording","dataTransfer"]` 申请成功（系统通知栏常驻），切到桌面后采集与连接持续（11 分钟探针验证无断线）；系统取消/挂起有监听，取消后按原因自动重试（用户划掉通知 60s、系统取消 10s）。`onForeground`/页面加载都会补申请，进程重建由 `EntryAbility.onCreate` 自启服务兜底；PC 端连续短会话失败仍会 `aa start` 自动拉起（≥15s 节流，锁屏时托盘提示）。
- **屏幕必须保持亮着**（可调最低亮度）：熄屏/锁屏时合成器停止出帧，远程画面会冻结；建议开发者选项开"充电时保持唤醒"或显示设置"休眠 > 永不"。
- 设备端日志出现"HAP 模式忽略 0x10"；控制由 PC 侧 `hdc shell uitest uiInput` 注入（click/longClick/swipe/drag/keyEvent/text，见 `client/input_hdc.py`）。
- 音频沿用 AVScreenCapture 回调，被拒自动降级（App 页显示音频源）。
- 码率：HAP 服务默认 8 Mbps 启动；PC 连接建立后 GUI 按码率框值发 `0x11 VIDEO_PARAM`，设备端 `OH_VideoEncoder_SetParameter` 动态生效；已连接时改码率框即时下发，未连接时下次连接自动下发（重连也会重发）。`scripts/probe_max_bitrate.py` 逐档实测（0x11 + 视频吞吐 + hilog rc）：编码器接受到 100 Mbps（128 Mbps rc=3 UNKNOWN 被拒），1260x2720@30fps 无线调试链路持续约 13~17 Mbps → GUI 上限 100000 Kbps、建议 10000 Kbps。
- GUI 端到端：部署方式选 "HAP（零售机）" → 点"启动投屏"= install（HAP 未变且已安装则跳过）+ 拉起并自动连接 + 显示投屏窗；点"停止投屏"立即门控输入、隐藏投屏窗、结束会话并 `aa force-stop` 手机端 App（下次启动手机需重新点"允许录屏"）。

### 需验证（首次真机跑通时核对）

1. debug 签名 HAP 内 AVScreenCapture 是否弹授权、`Init/Start` 返回码（预期走弹窗授权路径，无需 CAPTURE_SCREEN）；
2. uitest `keyEvent` 数值键码已对照 API 12 `@ohos.multimodalInput.keyCode.d.ts`（音量 16/17、Enter 2054、退格 2055、删除 2071 等，见 `client/input_hdc.py` 常量表），仍需真机确认 `uitest` 对数值键码的接受度与 `text` 的焦点行为；
3. `compatibleSdkVersion`/hvigor 版本须与所装 DevEco 匹配；**换设备后需重新自动签名并重建**（签名材料绑定设备 UDID）。若 DevEco 对 `deviceTypes` 报枚举错误（OpenHarmony 用 `default`、HarmonyOS 文档常见 `phone`），按编辑器提示把 `default` 换成 `phone` 即可。

---

## 修改记录与功能列表

- [doc/修改记录.md](doc/修改记录.md)
- [doc/功能列表.md](doc/功能列表.md)

## 开源许可

本项目采用 [MIT License](LICENSE) 开源（Copyright (c) 2026 devilCat）。

内置第三方资产 `client/assets/hmdriver2_uitest_agent_v1.1.0.so` 来自 [hmdriver2](https://github.com/codematrixer/hmdriver2)（MIT），许可全文见 `client/assets/LICENSE-hmdriver2.txt`。
