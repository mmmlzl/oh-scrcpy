#!/usr/bin/env bash
# Deploy the C binary to /data/local/tmp and start it in the background.
#
# Every hdc invocation captures stdout+stderr. Any non-zero exit code or
# any of the strings "Permission denied" / "not executable" /
# "Operation not permitted" fails the script with a non-zero status so
# deploy.sh can fall back to the HAP path.
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
HDC="${OHSCRCPY_HDC:-hdc}"
SERIAL="${1:-${OHSCRCPY_SERIAL:-}}"
BIN="${OHSCRCPY_BIN:-$ROOT/server/build/ohscrcpy_server}"
REMOTE="/data/local/tmp/ohscrcpy_server"
REMOTE_LOG="/data/local/tmp/ohscrcpy.log"
EXTRA_ARGS="${OHSCRCPY_SERVER_ARGS:-}"

say()  { echo "[deploy_binary] $*"; }
fail() { echo "[deploy_binary][ERROR] $*" >&2; exit 1; }

hdc() {
    if [ -n "$SERIAL" ]; then
        "$HDC" -t "$SERIAL" "$@"
    else
        "$HDC" "$@"
    fi
}

check_perm_error() {
    local out="$1" stage="$2" rc="$3"
    if [ "$rc" -ne 0 ]; then
        fail "$stage 失败 (exit=$rc): $out"
    fi
    if echo "$out" | grep -Eiq "permission denied|not executable|operation not permitted"; then
        fail "$stage 出现权限错误: $out"
    fi
}

command -v "$HDC" >/dev/null 2>&1 || fail "未找到 hdc（可用 OHSCRCPY_HDC 指定完整路径）"
[ -f "$BIN" ] || fail "二进制不存在: $BIN（先运行 scripts/build_server.sh）"

say "目标设备: ${SERIAL:-默认设备}"
say "推送: $BIN -> $REMOTE"
out="$(hdc file send "$BIN" "$REMOTE" 2>&1)"; rc=$?
check_perm_error "$out" "hdc file send" "$rc"
say "推送完成"

out="$(hdc shell "chmod +x $REMOTE" 2>&1)"; rc=$?
check_perm_error "$out" "chmod +x" "$rc"

# 结束旧进程（可能不存在，失败忽略）
hdc shell "kill \$(pidof ohscrcpy_server) 2>/dev/null" >/dev/null 2>&1 || true
sleep 1

say "后台启动: nohup $REMOTE --port 1080 $EXTRA_ARGS"
out="$(hdc shell "nohup $REMOTE --port 1080 $EXTRA_ARGS > $REMOTE_LOG 2>&1 &" 2>&1)"; rc=$?
check_perm_error "$out" "启动服务" "$rc"

sleep 2
PID_OUT="$(hdc shell "pidof ohscrcpy_server 2>/dev/null" 2>&1 || true)"
if ! echo "$PID_OUT" | grep -Eq '[0-9]'; then
    # 部分 OH 版本 toolbox 无 pidof，退化为 ps（需验证）
    PID_OUT="$(hdc shell "ps -ef | grep ohscrcpy_server | grep -v grep" 2>&1 || true)"
    if ! echo "$PID_OUT" | grep -Eq '[0-9]'; then
        LOG_OUT="$(hdc shell "cat $REMOTE_LOG 2>/dev/null" 2>&1 || true)"
        fail "服务进程未存活。设备日志：
$LOG_OUT

常见原因：
  1) SELinux / 文件系统权限限制（root 板可尝试更换部署目录）；
  2) 架构不匹配（确认构建目标与设备一致，当前: ${OHOS_ARCH:-arm64-v8a}）；
  3) 采集授权失败（可先手动前台运行看报错，或用 --fake 验证协议层）：
     hdc shell $REMOTE --fake"
    fi
fi

say "服务已启动: $PID_OUT"
say "设备日志: hdc shell cat $REMOTE_LOG"
say "前台调试: hdc shell $REMOTE  (Ctrl+C 结束)"
say "端口转发: 客户端启动时会自动执行 hdc fport tcp:1234 tcp:1080"
exit 0
