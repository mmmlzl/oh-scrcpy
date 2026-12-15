#!/usr/bin/env bash
# Build the OHScrcpy device-side binary against the OpenHarmony native SDK.
# Requires: cmake >= 3.10 and the OHOS native SDK (toolchain file below).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SERVER_DIR="$ROOT/server"
BUILD_DIR="${OHSCRCPY_BUILD_DIR:-$SERVER_DIR/build}"
ARCH="${OHOS_ARCH:-arm64-v8a}"

find_sdk() {
    local candidates=()
    [ -n "${OHOS_SDK:-}" ] && candidates+=("$OHOS_SDK")
    [ -n "${OHOS_SDK_HOME:-}" ] && candidates+=("$OHOS_SDK_HOME")
    candidates+=(
        "$HOME/ohos-sdk"
        "/opt/ohos-sdk"
        "/opt/huawei/ohos-sdk"
        "C:/Program Files/Huawei/DevEco Studio/sdk/default/openharmony"
        "D:/Huawei/DevEco Studio/sdk/default/openharmony"
    )
    # 需验证: DevEco 安装位置因版本而异，最稳妥是显式设置 OHOS_SDK
    local c
    for c in "${candidates[@]}"; do
        if [ -f "$c/native/build/cmake/ohos.toolchain.cmake" ]; then
            echo "$c"
            return 0
        fi
    done
    return 1
}

SDK="$(find_sdk || true)"
if [ -z "$SDK" ]; then
    echo "[build_server][ERROR] 未找到 OpenHarmony Native SDK。" >&2
    echo "  请设置 OHOS_SDK 环境变量指向 SDK 根目录（其下应有" >&2
    echo "  native/build/cmake/ohos.toolchain.cmake）。" >&2
    exit 1
fi

TOOLCHAIN="$SDK/native/build/cmake/ohos.toolchain.cmake"
echo "[build_server] SDK  : $SDK"
echo "[build_server] arch : $ARCH"
echo "[build_server] cmake 配置…"
CMAKE_GEN=()
if command -v ninja >/dev/null 2>&1; then
    CMAKE_GEN=(-G Ninja)
    echo "[build_server] 生成器: Ninja"
fi
cmake -S "$SERVER_DIR" -B "$BUILD_DIR" \
    "${CMAKE_GEN[@]}" \
    -DCMAKE_TOOLCHAIN_FILE="$TOOLCHAIN" \
    -DOHOS_ARCH="$ARCH" \
    -DOHOS_PLATFORM=OHOS \
    -DCMAKE_BUILD_TYPE=Release

cmake --build "$BUILD_DIR" -j

BIN="$BUILD_DIR/ohscrcpy_server"
if [ ! -f "$BIN" ]; then
    echo "[build_server][ERROR] 构建产物不存在: $BIN" >&2
    exit 1
fi

# llvm-strip 位置因 SDK 版本而异（需验证）；找不到时保留未 strip 产物
for strip in "$SDK/native/llvm/bin/llvm-strip" "$SDK/native/llvm/bin/llvm-strip.exe"; do
    if [ -x "$strip" ]; then
        "$strip" "$BIN" || true
        break
    fi
done

SIZE="$(wc -c < "$BIN" | tr -d ' ')"
echo "[build_server] 完成: $BIN (${SIZE} bytes)"
echo "[build_server] 下一步: bash scripts/deploy.sh"
