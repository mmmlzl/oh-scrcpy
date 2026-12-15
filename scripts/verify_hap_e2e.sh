#!/usr/bin/env bash
# OHScrcpy HAP 真机端到端验收（一条命令跑完 README 验收清单）。
#
#   1) 构建 HAP（缺省自动；OHSCRCPY_SKIP_BUILD=1 跳过）
#   2) 安装 + 拉起 + 进程校验（deploy_hap.sh）
#   3) 建立/复用 fport（本地 1234 -> 设备 1080）
#   4) 协议冒烟：连接、心跳回显、等待 0x02 视频配置（宽高 + SPS/PPS 长度）
#
# 注意：客户端首次连接时手机会弹"录屏/屏幕共享授权"，请在设备上点“允许”，
# 否则只能通过心跳/冒烟而收不到 0x02。授权被拒后可在 App 页点“启动服务”
# 重新触发，然后重跑本脚本。
#
# Environment:
#   OHSCRCPY_SKIP_BUILD=1   跳过构建（已有 build/OHScrcpyServer.hap 时）
#   OHSCRCPY_HAP             HAP 路径（默认 build/OHScrcpyServer.hap）
#   OHSCRCPY_HDC / OHSCRCPY_SERIAL / OHSCRCPY_BUNDLE / OHSCRCPY_ABILITY 同其他脚本
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
if [ -z "${OHSCRCPY_HDC:-}" ]; then
    for c in \
        "C:/Program Files/Huawei/DevEco Studio/sdk/default/openharmony/toolchains/hdc.exe" \
        "D:/Huawei/DevEco Studio/sdk/default/openharmony/toolchains/hdc.exe" \
        "D:/deveco/DevEco Studio/sdk/default/openharmony/toolchains/hdc.exe" \
        "$ROOT/output/ohos-sdk/sdk/toolchains/hdc.exe"; do
        [ -f "$c" ] && HDC="$c" && break
    done
fi
HDC="${HDC:-${OHSCRCPY_HDC:-hdc}}"
SERIAL="${1:-${OHSCRCPY_SERIAL:-}}"
HAP="${OHSCRCPY_HAP:-$ROOT/build/OHScrcpyServer.hap}"
LOCAL_PORT="${OHSCRCPY_LOCAL_PORT:-1234}"
REMOTE_PORT="${OHSCRCPY_REMOTE_PORT:-1080}"

say()  { echo "[e2e] $*"; }
fail() { echo "[e2e][ERROR] $*" >&2; exit 1; }

hdc() {
    if [ -n "$SERIAL" ]; then "$HDC" -t "$SERIAL" "$@"; else "$HDC" "$@"; fi
}

command -v "$HDC" >/dev/null 2>&1 || fail "未找到 hdc（可用 OHSCRCPY_HDC 指定）"

if [ "${OHSCRCPY_E2E_ONLY_PY:-0}" != "1" ]; then

say "== 1/4 构建 =="
if [ "${OHSCRCPY_SKIP_BUILD:-0}" = "1" ]; then
    say "跳过构建（OHSCRCPY_SKIP_BUILD=1）"
    [ -f "$HAP" ] || fail "HAP 不存在: $HAP"
else
    bash "$ROOT/scripts/build_hap.sh" || fail "构建失败（见上方输出；首次需 DevEco 自动签名）"
fi

say "== 2/4 安装并拉起 =="
bash "$ROOT/scripts/deploy_hap.sh" "$SERIAL" || fail "部署失败（见上方输出）"

say "== 3/4 端口转发 tcp:$LOCAL_PORT -> tcp:$REMOTE_PORT =="
if hdc fport ls 2>/dev/null | grep -q "tcp:$LOCAL_PORT"; then
    say "转发已存在，复用"
else
    out="$(hdc fport "tcp:$LOCAL_PORT" "tcp:$REMOTE_PORT" 2>&1)" \
        || fail "hdc fport 失败: $out"
    say "fport 已建立: $out"
fi

fi  # OHSCRCPY_E2E_ONLY_PY

say "== 4/4 协议冒烟（心跳回显 + 等待 0x02）=="
say "提示：若手机弹出录屏授权，请点“允许”。"
PYTHONPATH="$ROOT/client" OHSCRCPY_LOCAL_PORT="$LOCAL_PORT" python - <<'PY'
import os
import socket
import sys
import time

import protocol  # 来自 PYTHONPATH=client

port = int(os.environ.get("OHSCRCPY_LOCAL_PORT", "1234"))

sock = None
deadline = time.monotonic() + 15.0
last_err = None
while time.monotonic() < deadline:
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        break
    except OSError as exc:
        last_err = exc
        time.sleep(0.5)
if sock is None:
    print("[e2e][FAIL] 连接 127.0.0.1:%d 失败: %s（服务是否已监听？fport 是否建立？）"
          % (port, last_err))
    sys.exit(1)
print("[e2e] TCP 已连接 127.0.0.1:%d" % port)

sock.settimeout(1.0)
acc = b""
got_echo = False
got_cfg = None
next_hb = time.monotonic()
end = time.monotonic() + 30.0
while time.monotonic() < end:
    if time.monotonic() >= next_hb:
        sock.sendall(protocol.Protocol.heartbeat())
        next_hb = time.monotonic() + 2.0
    try:
        data = sock.recv(65536)
    except socket.timeout:
        continue
    except OSError as exc:
        print("[e2e][FAIL] 连接中断: %s" % exc)
        sys.exit(1)
    if not data:
        print("[e2e][FAIL] 设备端关闭了连接")
        sys.exit(1)
    acc += data
    pkts, acc = protocol.Protocol.unpack(acc)
    for pkt in pkts:
        if pkt.type == protocol.PKT_HEARTBEAT:
            got_echo = True
        elif pkt.type == protocol.PKT_VIDEO_CONFIG and got_cfg is None:
            got_cfg = protocol.Protocol.parse_video_config(pkt.payload)
            w, h, sps, pps = got_cfg
            print("[e2e] 收到 0x02: %dx%d (SPS %d B, PPS %d B)" % (w, h, len(sps), len(pps)))
    if got_echo and got_cfg is not None:
        break

if not got_echo:
    print("[e2e][FAIL] 未收到心跳回显（设备端会话未工作，查 hdc shell hilog | grep OHScrcpy）")
    sys.exit(1)
print("[e2e] 心跳回显 OK")
if got_cfg is None:
    print("[e2e][FAIL] 30 秒内未收到 0x02 视频配置：多为录屏授权未确认或采集被拒；")
    print("[e2e][FAIL] 请在手机上点“允许”后重跑本脚本（或到 App 页点“启动服务”）")
    sys.exit(1)
print("[e2e] PASS：HAP 服务视频链路已通")
sock.close()
PY
rc=$?
[ "$rc" -eq 0 ] || exit "$rc"

say "------------------------------------------"
say "端到端冒烟通过。下一步："
say "  GUI : 部署方式选「HAP（零售机）」，或直接「连接」"
say "  CLI : python client/main.py --input-backend hdc"
say "日志: hdc shell hilog | grep OHScrcpy"
exit 0
