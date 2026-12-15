#!/usr/bin/env bash
# Build the OHScrcpy HAP (ArkTS shell + native .so from server/).
#
#   完整构建（产出签名 HAP）需要 DevEco Studio：
#     - DevEco 内登录华为账号，并为 app/ 打开一次
#       File > Project Structure > Signing Configs > Automatically generate signature
#       （会回写 app/build-profile.json5 并在 ~/.ohos/config 生成签名材料）
#   之后本脚本即可全 CLI 构建。
#
#   --native-only  仅用 output/ohos-sdk 编译 .so（无需 DevEco，验证 C/NAPI 代码）
#
# Environment:
#   DEVECO_HOME        DevEco Studio 安装目录（缺省自动探测常见路径）
#   DEVECO_SDK_HOME    DevEco 内置 HarmonyOS SDK（缺省 <DEVECO_HOME>/sdk）
#   OHOS_SDK           --native-only 用的 OHOS SDK 根（缺省 output/ohos-sdk/sdk）
#   OHSCRCPY_HAP_OUT   产物 HAP 路径（缺省 build/OHScrcpyServer.hap）
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP_DIR="$ROOT/app"
OUT_HAP="${OHSCRCPY_HAP_OUT:-$ROOT/build/OHScrcpyServer.hap}"
SDK_DIR="${OHOS_SDK:-$ROOT/output/ohos-sdk/sdk}"

say()  { echo "[build_hap] $*"; }
fail() { echo "[build_hap][ERROR] $*" >&2; exit 1; }

find_deveco() {
    local candidates=()
    [ -n "${DEVECO_HOME:-}" ] && candidates+=("$DEVECO_HOME")
    candidates+=(
        "C:/Program Files/Huawei/DevEco Studio"
        "D:/Huawei/DevEco Studio"
        "C:/Program Files/Huawei/DevEco-Studio"
        "D:/deveco/DevEco Studio"
        "D:/DevEco Studio"
    )
    local c
    for c in "${candidates[@]}"; do
        if [ -d "$c" ]; then echo "$c"; return 0; fi
    done
    return 1
}

native_only() {
    say "--native-only: 编译 .so（无需 DevEco）"
    local tc="$SDK_DIR/native/build/cmake/ohos.toolchain.cmake"
    [ -f "$tc" ] || fail "未找到工具链: $tc（用 OHOS_SDK 指向 SDK 根目录）"
    local bdir="$ROOT/output/hap-native-build"
    local gen=()
    if command -v ninja >/dev/null 2>&1; then gen=(-G Ninja); fi
    cmake -S "$APP_DIR/entry/src/main/cpp" -B "$bdir" "${gen[@]}" \
        -DCMAKE_TOOLCHAIN_FILE="$tc" \
        -DOHOS_ARCH=arm64-v8a -DOHOS_PLATFORM=OHOS \
        -DCMAKE_BUILD_TYPE=Release
    cmake --build "$bdir" -j
    [ -f "$bdir/libohscrcpy.so" ] || fail "构建产物不存在: $bdir/libohscrcpy.so"
    say "编译通过: $bdir/libohscrcpy.so"

    say "ArkTS 类型检查（若 ets SDK 可用）…"
    if bash "$ROOT/scripts/check_ets.sh"; then
        :
    else
        rc=$?
        [ "$rc" -eq 2 ] || exit "$rc"   # 2 = 工具链缺失，跳过
    fi
    exit 0
}

[ "${1:-}" = "--native-only" ] && native_only

DEVECO="$(find_deveco || true)"
HVIGOR=""
if [ -n "$DEVECO" ] && [ -f "$DEVECO/tools/hvigor/bin/hvigorw.bat" ]; then
    HVIGOR="$DEVECO/tools/hvigor/bin/hvigorw.bat"
elif command -v hvigorw >/dev/null 2>&1; then
    HVIGOR="$(command -v hvigorw)"
elif command -v hvigorw.bat >/dev/null 2>&1; then
    HVIGOR="$(command -v hvigorw.bat)"
fi
[ -n "$HVIGOR" ] || fail "未找到 hvigorw。请安装 DevEco Studio（或设置 DEVECO_HOME），
  或把 DevEco 命令行工具里的 hvigorw 加入 PATH。
  纯 C 代码验证可用: bash scripts/build_hap.sh --native-only"

if [ -n "${DEVECO_SDK_HOME:-}" ]; then
    :
elif [ -n "$DEVECO" ] && [ -d "$DEVECO/sdk" ]; then
    export DEVECO_SDK_HOME="$DEVECO/sdk"
else
    say "WARN: 未设置 DEVECO_SDK_HOME 且未探测到 DevEco 内置 SDK；hvigor 可能报 SDK 缺失"
fi
say "DevEco : ${DEVECO:-<未探测到，使用 PATH 中的 hvigorw>}"
say "hvigor : $HVIGOR"
say "SDK    : ${DEVECO_SDK_HOME:-<未设置>}"

if [ "${OHSCRCPY_SKIP_SIGN_CHECK:-0}" = "1" ]; then
    say "WARN: 已跳过签名自检（仅用于编译验证；未签名产物无法安装到零售机）"
elif ! grep -q '"certpath"' "$APP_DIR/build-profile.json5" 2>/dev/null \
     && ! grep -q '"certpath"' "$APP_DIR/.sign/sign-config.json5" 2>/dev/null; then
    say "未检测到签名配置。请先完成一次性手动步骤："
    say "  1) DevEco Studio 打开 app/ 并按提示 Sync"
    say "  2) 登录华为账号"
    say "  3) File > Project Structure > Signing Configs"
    say "     勾选 Automatically generate signature 并 Apply"
    say "  （自动签名需要设备已连接；会回写 app/build-profile.json5）"
    exit 2
fi

say "hvigorw assembleHap…"
HVIGOR_ARGS=(--mode module -p product=default -p buildMode=debug assembleHap --no-daemon)
HVIGOR_JS="$(dirname "$HVIGOR")/hvigorw.js"
NODE_BIN=""
if [ -n "$DEVECO" ] && [ -f "$DEVECO/tools/node/node.exe" ]; then
    NODE_BIN="$DEVECO/tools/node/node.exe"
elif command -v node >/dev/null 2>&1 && [ -f "$HVIGOR_JS" ]; then
    NODE_BIN="$(command -v node)"
fi
(
    cd "$APP_DIR"
    if [ -n "${DEVECO:-}" ] && [ -d "$DEVECO/jbr" ]; then
        if [ -z "${JAVA_HOME:-}" ] || ! "$JAVA_HOME/bin/java.exe" -version >/dev/null 2>&1; then
            export JAVA_HOME="$(cygpath -w "$DEVECO/jbr" 2>/dev/null || echo "$DEVECO/jbr")"
        fi
    fi
    if [ -n "$NODE_BIN" ] && [ -f "$HVIGOR_JS" ]; then
        # 直接 node+hvigorw.js：Git Bash 下 cmd 调 bat 的引号/路径转换不可靠（/c 会失效）
        "$NODE_BIN" "$HVIGOR_JS" "${HVIGOR_ARGS[@]}"
    else
        case "$HVIGOR" in
            *.bat|*.BAT)
                HVIGOR_WIN="$(cygpath -w "$HVIGOR" 2>/dev/null || echo "$HVIGOR")"
                MSYS_NO_PATHCONV=1 cmd //c "$HVIGOR_WIN" "${HVIGOR_ARGS[@]}"
                ;;
            *)
                "$HVIGOR" "${HVIGOR_ARGS[@]}"
                ;;
        esac
    fi
)

HAP_FILE="$(ls -t "$APP_DIR"/entry/build/default/outputs/default/*-signed.hap 2>/dev/null | head -n1 || true)"
if [ -z "$HAP_FILE" ]; then
    HAP_FILE="$(ls -t "$APP_DIR"/entry/build/default/outputs/default/*.hap 2>/dev/null | head -n1 || true)"
    [ -n "$HAP_FILE" ] && say "WARN: 仅找到未签名 HAP（产物不可安装，仅编译验证用）"
    case "$HAP_FILE" in
        *-unsigned.hap) OUT_HAP="${OUT_HAP%.hap}-unsigned.hap" ;;
    esac
fi
[ -n "$HAP_FILE" ] || fail "未找到 HAP 产物（$APP_DIR/entry/build/default/outputs/default/）。
  若 device 提示签名步骤未完成，先按上面 1~3 操作。"

mkdir -p "$(dirname "$OUT_HAP")"
cp "$HAP_FILE" "$OUT_HAP"
say "完成: $OUT_HAP"
say "下一步: bash scripts/deploy_hap.sh"
