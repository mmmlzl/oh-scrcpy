#!/usr/bin/env bash
# 打包桌面 GUI 为单文件 exe：默认输出到项目主目录 OHScrcpy.exe。
# 运行时自动就近查找 ffmpeg（output/ffmpeg-tools）、hdc（SDK toolchains）
# 与设备端二进制（server/build/ohscrcpy_server），无需复制到主目录。
# 前置：pip install -r client/requirements-gui.txt
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

AGENT="$ROOT/client/assets/hmdriver2_uitest_agent_v1.1.0.so"
if [ ! -f "$AGENT" ]; then
  echo "[build_gui_exe][ERROR] 缺少 uitest agent 资产: $AGENT" >&2
  exit 1
fi

python -m PyInstaller \
  --noconfirm --clean --onefile --windowed \
  --name OHScrcpy \
  --distpath "$ROOT" \
  --workpath output/build \
  --specpath output \
  --paths client \
  --add-data "$(cygpath -m "$AGENT");." \
  --exclude-module pynput \
  --exclude-module PyQt5 \
  --exclude-module PyQt6 \
  --exclude-module tkinter \
  --collect-all sounddevice \
  --collect-all av \
  client/gui.py

echo "[build_gui_exe] 产物: $ROOT/OHScrcpy.exe"
echo "[build_gui_exe] 运行依赖（自动就近查找）："
echo "  ffmpeg : output/ffmpeg-tools/imageio_ffmpeg/binaries/ffmpeg*.exe"
echo "  hdc    : output/ohos-sdk/sdk/toolchains/hdc.exe（或 PATH / 界面填写）"
echo "  设备端 : server/build/ohscrcpy_server"
echo "  RPC    : 内嵌 $(basename "$AGENT")（MD5 $(md5sum "$AGENT" | cut -d' ' -f1)）"
if [ ! -f "$ROOT/server/build/ohscrcpy_server" ]; then
  echo "[build_gui_exe][WARN] 设备端二进制尚未构建：先执行 bash scripts/build_server.sh"
fi
