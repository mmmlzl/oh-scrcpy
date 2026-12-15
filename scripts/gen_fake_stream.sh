#!/usr/bin/env bash
# Regenerate the fake H.264 stream used by:
#   - tests/assets/fake.h264        (client decode test asset)
#   - tests/assets/fake.meta        (width/height/fps for the test)
#   - server/fake_stream_data.h     (embedded array for --fake mode)
#
# Requires ffmpeg with libx264 (the desktop client needs ffmpeg anyway).
# Override the binary with FFMPEG=/path/to/ffmpeg.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
FFMPEG="${FFMPEG:-ffmpeg}"
WIDTH="${FAKE_WIDTH:-320}"
HEIGHT="${FAKE_HEIGHT:-240}"
FPS="${FAKE_FPS:-30}"
DURATION="${FAKE_SECONDS:-2}"

if ! command -v "$FFMPEG" >/dev/null 2>&1 && [ ! -x "$FFMPEG" ]; then
    echo "[gen_fake_stream][ERROR] 未找到 ffmpeg（可用 FFMPEG=/path/to/ffmpeg 指定）" >&2
    exit 1
fi

mkdir -p "$ROOT/tests/assets"

"$FFMPEG" -y -hide_banner -loglevel error \
    -f lavfi -i "testsrc2=size=${WIDTH}x${HEIGHT}:rate=${FPS},format=yuv420p" \
    -t "$DURATION" \
    -c:v libx264 -profile:v baseline -preset ultrafast -tune zerolatency \
    -x264-params "keyint=${FPS}:min-keyint=${FPS}:scenecut=0:bframes=0" \
    -f h264 "$ROOT/tests/assets/fake.h264"

cat > "$ROOT/tests/assets/fake.meta" <<EOF
{"width": $WIDTH, "height": $HEIGHT, "fps": $FPS}
EOF

{
    echo "/* 自动生成，请勿手改：scripts/gen_fake_stream.sh */"
    echo "#ifndef OHSCRCPY_FAKE_STREAM_DATA_H"
    echo "#define OHSCRCPY_FAKE_STREAM_DATA_H"
    echo ""
    echo "#define FAKE_STREAM_WIDTH $WIDTH"
    echo "#define FAKE_STREAM_HEIGHT $HEIGHT"
    echo "#define FAKE_STREAM_FPS $FPS"
    echo ""
    xxd -i "$ROOT/tests/assets/fake.h264" | awk '
        /^unsigned char .*\[\] = \{/ {
            sub(/^unsigned char [A-Za-z0-9_]+\[\] = \{/, "static const unsigned char kFakeStreamData[] = {");
            print; next
        }
        /^unsigned int .*_len = / {
            sub(/^unsigned int [A-Za-z0-9_]+ = /, "#define FAKE_STREAM_DATA_LEN ");
            sub(/;$/, "");
            print; next
        }
        { print }'
    echo ""
    echo "#endif /* OHSCRCPY_FAKE_STREAM_DATA_H */"
} > "$ROOT/server/fake_stream_data.h"

echo "[gen_fake_stream] OK: $ROOT/tests/assets/fake.h264 ($(wc -c < "$ROOT/tests/assets/fake.h264") bytes)"
echo "[gen_fake_stream] OK: $ROOT/server/fake_stream_data.h"
