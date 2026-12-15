#!/usr/bin/env bash
# ArkTS 类型检查（无需 DevEco）。
#
# 用 OpenHarmony ets SDK 自带的 ohos-typescript 分支（ets-loader/node_modules）
# 对 app/entry/src/main/ets 下全部 .ets 做 --noEmit 类型检查，声明来自：
#   - <ets>/component/**/*.d.ts   （ArkUI 组件/装饰器全局声明）
#   - <ets>/api/**/*.d.ts         （@ohos.* 模块，经 tsconfig paths 解析）
#   - app/entry/src/main/cpp/types/libohscrcpy/index.d.ts（NAPI 类型）
#
# 返回：0 = 通过（或仅 NAPI 未验证类 warning）；1 = 存在类型错误；2 = 工具链缺失（跳过）
#
# ets SDK 位置：$OHOS_SDK/ets（或 output/ohos-sdk/sdk/ets），
# 兼容解包多一层目录（sdk/ets/ets）的情况。
set -uo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# 优先 DevEco 内置 API26 SDK（新接口如 continuousTaskCancel 只在其 d.ts 里），
# 其次旧 OpenHarmony SDK 解包目录。$OHOS_SDK 显式指定时只用它。
if [ -n "${OHOS_SDK:-}" ]; then
    SDK_CANDIDATES=("$OHOS_SDK")
else
    SDK_CANDIDATES=(
        "/d/deveco/DevEco Studio/sdk/default/openharmony"
        "/c/Program Files/Huawei/DevEco Studio/sdk/default/openharmony"
        "$ROOT/output/ohos-sdk/sdk"
    )
fi

say()  { echo "[check_ets] $*"; }
fail() { echo "[check_ets][ERROR] $*" >&2; exit 1; }

ETS=""
for SDK in "${SDK_CANDIDATES[@]}"; do
    if [ -f "$SDK/ets/ets/oh-uni-package.json" ]; then
        ETS="$SDK/ets/ets"; break
    elif [ -f "$SDK/ets/oh-uni-package.json" ]; then
        ETS="$SDK/ets"; break
    fi
done
TSC=""
if [ -n "$ETS" ]; then
    for cand in \
        "$ETS/build-tools/ets-loader/node_modules/typescript/bin/tsc" \
        "$ETS/build-tools/ets-loader/node_modules/typescript/bin/tsc.js"; do
        if [ -f "$cand" ]; then TSC="$cand"; break; fi
    done
fi
if [ -z "$TSC" ]; then
    say "未找到 ets SDK / ohos-typescript（$SDK/ets 或 build-tools/ets-loader），跳过 ArkTS 检查"
    exit 2
fi

WORK="$ROOT/output/ets-check"
mkdir -p "$WORK"

cat > "$WORK/global-shim.d.ts" <<'EOF'
// 与 SDK api/@internal/full/global.d.ts 形状一致的全局定时器垫片。
declare function setInterval(handler: Function | string, delay: number, ...args: any[]): number;
declare function clearInterval(intervalID?: number): void;
declare function setTimeout(handler: Function | string, delay?: number, ...args: any[]): number;
declare function clearTimeout(timeoutID?: number): void;
EOF

cat > "$WORK/tsconfig.json" <<EOF
{
  "extends": "$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/build-tools/ets-loader/tsconfig.json",
  "compilerOptions": {
    "noEmit": true,
    "baseUrl": ".",
    "paths": {
      "@ohos/*": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.*"],
      "@ohos.display": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.display.d.ts"],
      "@ohos.hilog": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.hilog.d.ts"],
      "@ohos.abilityAccessCtrl": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.abilityAccessCtrl.d.ts"],
      "@ohos.window": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.window.d.ts"],
      "@ohos.app.ability.UIAbility": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.app.ability.UIAbility.d.ts"],
      "@ohos.app.ability.Want": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.app.ability.Want.d.ts"],
      "@ohos.base": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.base.d.ts"],
      "@ohos.app.ability.common": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.app.ability.common.d.ts"],
      "@ohos.app.ability.wantAgent": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.app.ability.wantAgent.d.ts"],
      "@ohos.resourceschedule.backgroundTaskManager": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.resourceschedule.backgroundTaskManager.d.ts"],
      "@ohos.application.AccessibilityExtensionAbility": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.application.AccessibilityExtensionAbility.d.ts"],
      "@ohos.accessibility.GesturePath": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.accessibility.GesturePath.d.ts"],
      "@ohos.accessibility.GesturePoint": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.accessibility.GesturePoint.d.ts"],
      "@ohos.net.socket": ["$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@ohos.net.socket.d.ts"],
      "libohscrcpy.so": ["$(cygpath -m "$ROOT" 2>/dev/null || echo "$ROOT")/app/entry/src/main/cpp/types/libohscrcpy/index.d.ts"]
    }
  },
  "include": [
    "$(cygpath -m "$ROOT" 2>/dev/null || echo "$ROOT")/app/entry/src/main/ets/**/*.ets",
    "$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/component/**/*.d.ts",
    "$(cygpath -m "$ETS" 2>/dev/null || echo "$ETS")/api/@internal/full/global.d.ts",
    "./global-shim.d.ts"
  ]
}
EOF

say "tsc: $TSC"
LOG="$WORK/tsc.log"
node "$TSC" -p "$WORK/tsconfig.json" --noEmit > "$LOG" 2>&1
rc=$?
errs=$(grep -c "error TS" "$LOG" || true)
warns=$(grep -c "warning TS" "$LOG" || true)
# ohos-typescript 在"仅 warning"时也可能返回非 0（实测 rc=2），判定以日志为准：
# 有 "error TS" 或任何非 TS 报错行才算失败。
other_err=$(grep -viE "warning TS|error TS" "$LOG" | grep -ciE "error" || true)
if [ "$errs" -gt 0 ] || [ "$other_err" -gt 0 ]; then
    say "类型检查失败：$errs 个 error（rc=$rc，完整输出 $LOG）"
    grep -iE "error" "$LOG" | head -n 40
    exit 1
fi
say "ArkTS 类型检查通过（0 error，$warns warning，tsc rc=$rc；日志 $LOG）"
grep "warning TS" "$LOG" | head -n 5 || true
exit 0
