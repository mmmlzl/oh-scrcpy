# HAP 方案（零售机 / 仓库内置工程）

> 返回 [项目首页](../README.md)

零售机（实测 ALN-AL00 / HarmonyOS 7.0.0.111 / API 26）受 HMMAC 限制禁止执行 `/data/local/tmp` 二进制（`nohup: exec ... Permission denied`，exit 126），HAP 是唯一路径。仓库内 `app/` 工程把 `server/` 原生代码编成 `libohscrcpy.so`，由 NAPI 壳加载运行（**HAP 是壳，.so 是本体**），TCP 1080 与 0x02/0x03/0x04/0x05 协议与二进制方案完全一致；0x10 控制包由客户端拦截改走 PC 侧 `hdc shell uitest`，设备端记录一条日志后忽略。

## 一次性签名配置（需人工一次）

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

## 运行时行为

- App 打开即自动启动 TCP 1080 服务；**每次 PC 建立新会话开始采集时手机弹系统录屏授权**（实测同一进程内重新连接也会弹），点"允许"（拒绝后在 App 页点"启动服务"重新触发；`aa force-stop` 重装/重启后授权同样重置，需重新允许）。
- **后台运行（真机实测）**：长时任务以 `["audioRecording","dataTransfer"]` 申请成功（系统通知栏常驻），切到桌面后采集与连接持续（11 分钟探针验证无断线）；系统取消/挂起有监听，取消后按原因自动重试（用户划掉通知 60s、系统取消 10s）。`onForeground`/页面加载都会补申请，进程重建由 `EntryAbility.onCreate` 自启服务兜底；PC 端连续短会话失败仍会 `aa start` 自动拉起（≥15s 节流，锁屏时托盘提示）。
- **屏幕必须保持亮着**（可调最低亮度）：熄屏/锁屏时合成器停止出帧，远程画面会冻结；建议开发者选项开"充电时保持唤醒"或显示设置"休眠 > 永不"。
- 设备端日志出现"HAP 模式忽略 0x10"；控制由 PC 侧 `hdc shell uitest uiInput` 注入（click/longClick/swipe/drag/keyEvent/text，见 `client/input_hdc.py`）。
- 音频沿用 AVScreenCapture 回调，被拒自动降级（App 页显示音频源）。
- 码率：HAP 服务默认 8 Mbps 启动；PC 连接建立后 GUI 按码率框值发 `0x11 VIDEO_PARAM`，设备端 `OH_VideoEncoder_SetParameter` 动态生效；已连接时改码率框即时下发，未连接时下次连接自动下发（重连也会重发）。`scripts/probe_max_bitrate.py` 逐档实测（0x11 + 视频吞吐 + hilog rc）：编码器接受到 100 Mbps（128 Mbps rc=3 UNKNOWN 被拒），1260x2720@30fps 无线调试链路持续约 13~17 Mbps → GUI 上限 100000 Kbps、建议 10000 Kbps。
- GUI 端到端：部署方式选 "HAP（零售机）" → 点"启动投屏"= install（HAP 未变且已安装则跳过）+ 拉起并自动连接 + 显示投屏窗；点"停止投屏"立即门控输入、隐藏投屏窗、结束会话并 `aa force-stop` 手机端 App（下次启动手机需重新点"允许录屏"）。

## 需验证（首次真机跑通时核对）

1. debug 签名 HAP 内 AVScreenCapture 是否弹授权、`Init/Start` 返回码（预期走弹窗授权路径，无需 CAPTURE_SCREEN）；
2. uitest `keyEvent` 数值键码已对照 API 12 `@ohos.multimodalInput.keyCode.d.ts`（音量 16/17、Enter 2054、退格 2055、删除 2071 等，见 `client/input_hdc.py` 常量表），仍需真机确认 `uitest` 对数值键码的接受度与 `text` 的焦点行为；
3. `compatibleSdkVersion`/hvigor 版本须与所装 DevEco 匹配；**换设备后需重新自动签名并重建**（签名材料绑定设备 UDID）。若 DevEco 对 `deviceTypes` 报枚举错误（OpenHarmony 用 `default`、HarmonyOS 文档常见 `phone`），按编辑器提示把 `default` 换成 `phone` 即可。
