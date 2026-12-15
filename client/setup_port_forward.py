#!/usr/bin/env python3
"""Ensure `hdc fport tcp:<local> tcp:<remote>` is installed.

The desktop connects to localhost:<local>; hdc forwards to the device's
<remote> port where ohscrcpy_server listens.  Idempotent: an existing
correct mapping is accepted, a conflicting mapping on the same local
port is removed first.
"""

import argparse
import logging
import re
import sys
import time

from check_device import find_hdc, run

log = logging.getLogger("ohscrcpy.fport")

_MAPPING_RE = re.compile(r"tcp:(\d+)\s+tcp:(\d+)")


def fport_ls(hdc=None, serial=None):
    rc, out = run(["fport", "ls"], hdc=hdc, serial=serial)
    return rc, out


def _mappings_from(out):
    mappings = []
    for line in out.splitlines():
        match = _MAPPING_RE.search(line)
        if match:
            mappings.append((int(match.group(1)), int(match.group(2))))
    return mappings


def ensure_forward(hdc=None, serial=None, local_port=1234, remote_port=1080,
                   retries=3):
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        log.error("%s", exc)
        return False

    for attempt in range(1, retries + 1):
        rc, out = fport_ls(hdc, serial)
        mappings = _mappings_from(out) if rc == 0 else []
        if (local_port, remote_port) in mappings:
            log.info("端口转发已存在: tcp:%d -> tcp:%d", local_port, remote_port)
            return True

        stale = [(l, r) for (l, r) in mappings if l == local_port and r != remote_port]
        for l, r in stale:
            log.warning("发现冲突映射 tcp:%d -> tcp:%d，先移除", l, r)
            rc2, out2 = run(
                ["fport", "rm", "tcp:%d" % l, "tcp:%d" % r],
                hdc=hdc, serial=serial,
            )
            if rc2 != 0:
                log.warning("移除冲突映射失败: %s", out2.strip())

        rc, out = run(
            ["fport", "tcp:%d" % local_port, "tcp:%d" % remote_port],
            hdc=hdc, serial=serial,
        )
        if rc == 0 and "fail" not in out.lower():
            rc2, out2 = fport_ls(hdc, serial)
            if rc2 == 0 and (local_port, remote_port) in _mappings_from(out2):
                log.info("端口转发建立成功: tcp:%d -> tcp:%d",
                         local_port, remote_port)
                return True
            log.warning("fport 返回成功，但 fport ls 未找到映射: %s", out.strip())
        else:
            log.warning("第 %d/%d 次 fport 失败: %s",
                        attempt, retries, (out or "").strip())
            lowered = (out or "").lower()
            if "no device" in lowered or "empty" in lowered:
                log.error("未发现设备：请确认 USB 连接、开发者模式与调试授权")
        if attempt < retries:
            time.sleep(min(0.5 * attempt, 2.0))

    log.error(
        "端口转发建立失败。排查顺序：1) hdc list targets 是否有设备；"
        "2) 设备是否允许 fport（开发者模式/工程机）；3) hdc 版本差异"
        "（老设备可能是 hdc_std，用 --hdc 指定）；4) 手动执行 "
        "hdc fport tcp:%d tcp:%d 查看原始输出",
        local_port, remote_port,
    )
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="OHScrcpy 端口转发检查")
    parser.add_argument("--hdc", default=None, help="hdc 可执行文件路径")
    parser.add_argument("--serial", default=None, help="多设备时指定序列号")
    parser.add_argument("--port", type=int, default=1234, help="本地端口（默认 1234）")
    parser.add_argument("--remote-port", type=int, default=1080, help="设备端口（默认 1080）")
    parser.add_argument("--retries", type=int, default=3, help="重试次数（默认 3）")
    args = parser.parse_args(argv)

    logging.addLevelName(logging.WARNING, "WARN")
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    ok = ensure_forward(
        hdc=args.hdc, serial=args.serial,
        local_port=args.port, remote_port=args.remote_port,
        retries=args.retries,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
