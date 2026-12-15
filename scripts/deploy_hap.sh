#!/usr/bin/env bash
# HAP deployment: install the prebuilt HAP, start it, verify the process.
#
# The HAP project lives in app/ (native server core compiled as .so and
# loaded via NAPI). Build it with scripts/build_hap.sh after completing
# the one-time DevEco auto-signing setup (see README).
#
# Environment:
#   OHSCRCPY_HAP        HAP 路径（默认 build/OHScrcpyServer.hap）
#   OHSCRCPY_BUNDLE     bundle 名（默认 com.ohscrcpy.server）
#   OHSCRCPY_ABILITY    ability 名（默认 EntryAbility）
#   OHSCRCPY_HAP_STOP=1 停止服务（aa force-stop）后退出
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
BUNDLE="${OHSCRCPY_BUNDLE:-com.ohscrcpy.server}"
ABILITY="${OHSCRCPY_ABILITY:-EntryAbility}"

say()  { echo "[deploy_hap] $*"; }
fail() { echo "[deploy_hap][ERROR] $*" >&2; exit 1; }

hdc() {
    if [ -n "$SERIAL" ]; then
        "$HDC" -t "$SERIAL" "$@"
    else
        "$HDC" "$@"
    fi
}

command -v "$HDC" >/dev/null 2>&1 || fail "未找到 hdc（可用 OHSCRCPY_HDC 指定完整路径）"

is_app_running() {
    hdc shell "ps -ef" 2>/dev/null | grep -v grep | grep -q "$BUNDLE"
}

if [ "${OHSCRCPY_HAP_STOP:-0}" = "1" ]; then
    say "停止应用: aa force-stop $BUNDLE"
    hdc shell "aa force-stop $BUNDLE" || true
    exit 0
fi

[ -f "$HAP" ] || fail "未找到 HAP: $HAP
请先构建: bash scripts/build_hap.sh
（首次构建前需在 DevEco 中完成华为账号自动签名，见 README「HAP 方案」）"

say "目标设备: ${SERIAL:-默认设备}"
say "hdc: $HDC"
say "安装: $HAP"
# hdc 对正斜杠绝对路径会错误拼接当前目录，转成反斜杠 Windows 路径
HAP_WIN="$(cygpath -w "$HAP" 2>/dev/null || echo "$HAP")"
out="$(hdc install -r "$HAP_WIN" 2>&1)"; rc=$?
if [ "$rc" -ne 0 ] || echo "$out" | grep -Eiq "(^|[^a-z])error|install failed|failed to"; then
    fail "hdc install -r 失败 (exit=$rc): $out
常见原因：HAP 未签名/签名不受设备信任（需华为账号自动签名）、
设备 API 低于 compatibleSdkVersion、签名材料与设备 UDID 不匹配
（换设备后需在 DevEco 重新自动签名并重建）。"
fi
say "安装成功"

say "拉起应用: aa start -a $ABILITY -b $BUNDLE"
out="$(hdc shell "aa start -a $ABILITY -b $BUNDLE" 2>&1)"; rc=$?
if [ "$rc" -ne 0 ]; then
    say "WARN: aa start 失败 (exit=$rc): $out"
    say "WARN: 请确认 bundle/ability 名称（OHSCRCPY_BUNDLE / OHSCRCPY_ABILITY），"
    say "WARN: 或在设备桌面手动打开 OHScrcpy Server 应用以启动服务。"
    exit 1
fi

for _ in 1 2 3 4 5; do
    if is_app_running; then
        say "应用进程存活，服务监听 0.0.0.0:1080"
        say "提示: PC 客户端首次连接后手机将弹出录屏授权，点“允许”；"
        say "      若被拒绝，回到 App 页点“启动服务”重新触发。"
        say "下一步: python client/setup_port_forward.py && python client/main.py"
        exit 0
    fi
    sleep 1
done

say "WARN: 未在进程列表看到 $BUNDLE（可能被杀/未启动）"
say "WARN: 查看日志: hdc shell hilog | grep OHScrcpy"
exit 1
