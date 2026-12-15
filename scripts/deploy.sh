#!/usr/bin/env bash
# Deployment driver: try the binary path first, fall back to the HAP
# path automatically, then print the final adopted mode.
#
#   bash scripts/deploy.sh [设备序列号]
#
# Environment:
#   OHSCRCPY_MODE=auto|binary|hap   强制指定模式（默认 auto）
#   OHSCRCPY_HDC=/path/to/hdc       hdc 路径
#   OHSCRCPY_HAP=/path/to/x.hap     HAP 路径（hap 回退时使用）
#   OHSCRCPY_BUILD_HAP=1            HAP 缺失时先自动构建（scripts/build_hap.sh）
#   OHSCRCPY_SERVER_ARGS="..."      传给设备端服务的额外参数（如 --fake）
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="${1:-}"
MODE="${OHSCRCPY_MODE:-auto}"

ensure_hap() {
    local hap="${OHSCRCPY_HAP:-$ROOT/build/OHScrcpyServer.hap}"
    if [ ! -f "$hap" ] && [ "${OHSCRCPY_BUILD_HAP:-0}" = "1" ]; then
        echo "[deploy] HAP 未构建，先执行 scripts/build_hap.sh …"
        bash "$ROOT/scripts/build_hap.sh" || return 1
    fi
    return 0
}

echo "=================================================="
echo " OHScrcpy 部署（模式: $MODE${TARGET:+, 目标: $TARGET}）"
echo "=================================================="

FINAL="none"
case "$MODE" in
    hap)
        echo "[deploy] 使用 HAP 方案（强制）…"
        ensure_hap || true
        if bash "$ROOT/scripts/deploy_hap.sh" "$TARGET"; then FINAL=hap; fi
        ;;
    binary)
        echo "[deploy] 使用二进制方案（强制，不自动回退）…"
        if bash "$ROOT/scripts/deploy_binary.sh" "$TARGET"; then FINAL=binary; fi
        ;;
    auto|*)
        echo "[deploy] 第 1 步：二进制方案…"
        if bash "$ROOT/scripts/deploy_binary.sh" "$TARGET"; then
            FINAL=binary
        else
            echo "[deploy][WARN] 二进制方案失败，自动回退 HAP 方案…"
            ensure_hap || true
            if bash "$ROOT/scripts/deploy_hap.sh" "$TARGET"; then FINAL=hap; fi
        fi
        ;;
esac

echo "--------------------------------------------------"
echo "FINAL DEPLOY MODE: $FINAL"
echo "--------------------------------------------------"

if [ "$FINAL" = "none" ]; then
    echo "[deploy][ERROR] 两种方案均失败。排查：" >&2
    echo "  - hdc list targets 是否能看到设备" >&2
    echo "  - 设备是否 root/工程机（二进制方案前提）" >&2
    echo "  - HAP 是否已构建（scripts/build_hap.sh；首次需在 DevEco 完成华为账号自动签名）" >&2
    exit 1
fi

if [ "$FINAL" = "binary" ]; then
    echo "[deploy] 就绪。下一步：python client/main.py（自动建立端口转发）"
    echo "[deploy] 无画面时先看设备日志：hdc shell cat /data/local/tmp/ohscrcpy.log"
else
    echo "[deploy] HAP 已安装/启动。注意系统签名与权限白名单要求，见 README。"
    echo "[deploy] 下一步：python client/main.py"
fi
exit 0
