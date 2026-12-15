"""AEA(无障碍扩展)注入探针：里程碑 0 gate。

前置条件：
  1. 新 HAP 已安装并在运行（EntryAbility 自启 native 服务）。
  2. 手机「设置→辅助功能」已开启「OHScrcpy 远程操作」扩展服务
     （部分系统版本还需单独授予“手势注入”权限）。
  3. PC 侧已建 fport（脚本默认自动执行 `hdc fport tcp:1234 tcp:1080`）。
  4. 关闭 OHScrcpy.exe，避免它与探针同时占用 fport 本地端口。

用法：
  python scripts/probe_aea.py            # 自动 fport + 手势序列 + 拉取 hilog
  python scripts/probe_aea.py --port 1235 --wait 300

判读：
  - 收到 0x20 CONTROL_CAPS 且 caps=1 → 扩展已连上回环桥。
  - 手势发出后观察手机屏幕；日志里 [aea] ACK ... rtt=XXms 即端到端
    （近回环）注入耗时；rtt p95 < 100ms 视为通过。
"""
import argparse
import os
import socket
import struct
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from client import check_device  # noqa: E402

HEADER = struct.Struct(">II")
PKT_HEARTBEAT = 0x01
PKT_CONTROL = 0x10
PKT_CONTROL_CAPS = 0x20
PKT_AEA_ARM = 0x2F
AEA_MAGIC = 0x41454131

CMD_TOUCH_DOWN = 1
CMD_TOUCH_MOVE = 2
CMD_TOUCH_UP = 3

_TOUCH = struct.Struct(">Bff")


def pack(pkt_type, payload=b""):
    return HEADER.pack(pkt_type, len(payload)) + payload


class Probe(object):
    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=3.0)
        self.sock.settimeout(0.5)
        self.buf = b""
        self.caps = 0
        self.reason = -1
        self.stop = False

    def heartbeat_loop(self):
        while not self.stop:
            try:
                self.sock.sendall(pack(PKT_HEARTBEAT))
            except OSError:
                return
            time.sleep(2.0)

    def touch(self, cmd, x, y):
        self.sock.sendall(pack(PKT_CONTROL, _TOUCH.pack(cmd, x, y)))

    def poll(self, seconds):
        """Read packets for up to `seconds`, updating caps state."""
        deadline = time.time() + seconds
        while time.time() < deadline:
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return False
            if not chunk:
                return False
            self.buf += chunk
            while len(self.buf) >= 8:
                pkt_type, length = HEADER.unpack_from(self.buf, 0)
                if len(self.buf) < 8 + length:
                    break
                payload = self.buf[8:8 + length]
                self.buf = self.buf[8 + length:]
                if pkt_type == PKT_CONTROL_CAPS and length >= 12:
                    ver, caps, reason, rsv, w, h = struct.unpack(
                        ">BBBBI", payload[:12])
                    if caps != self.caps or reason != self.reason:
                        print("[probe] 0x20 caps=%d reason=%d screen=%dx%d"
                              % (caps, reason, w, h))
                    self.caps = caps
                    self.reason = reason
        return True

    def wait_caps(self, seconds):
        deadline = time.time() + seconds
        while time.time() < deadline and not self.stop:
            if self.caps & 1:
                return True
            if not self.poll(0.5):
                return False
        return bool(self.caps & 1)

    def tap(self, x, y, hold_ms=60):
        self.touch(CMD_TOUCH_DOWN, x, y)
        time.sleep(hold_ms / 1000.0)
        self.touch(CMD_TOUCH_UP, x, y)

    def long_press(self, x, y, hold_ms=800):
        self.touch(CMD_TOUCH_DOWN, x, y)
        time.sleep(hold_ms / 1000.0)
        self.touch(CMD_TOUCH_UP, x, y)

    def swipe(self, x1, y1, x2, y2, steps=12, dur_ms=250):
        self.touch(CMD_TOUCH_DOWN, x1, y1)
        for i in range(1, steps + 1):
            t = i / float(steps)
            self.touch(CMD_TOUCH_MOVE, x1 + (x2 - x1) * t, y1 + (y2 - y1) * t)
            time.sleep(dur_ms / 1000.0 / steps)
        self.touch(CMD_TOUCH_UP, x2, y2)


def dump_hilog(hdc, serial):
    print("[probe] 拉取设备 hilog 中的 [aea] 记录 ...")
    rc, out = check_device.run(["shell", "hilog", "-x"], hdc=hdc,
                               serial=serial, timeout=20.0)
    if rc != 0:
        print("[probe] hilog 读取失败 rc=%s" % rc)
        return
    lines = [ln for ln in out.splitlines()
             if "[aea]" in ln or "OHScrcpyAea" in ln]
    for ln in lines[-60:]:
        print("  " + ln.strip())
    if not lines:
        print("  （未找到 [aea] 日志：确认扩展已启用且 HAP 服务在运行）")


def main():
    ap = argparse.ArgumentParser(description="AEA 注入探针（里程碑 0）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1234,
                    help="fport 本地端口（默认 1234 → 设备 tcp:1080）")
    ap.add_argument("--hdc", default=None)
    ap.add_argument("--serial", default=None)
    ap.add_argument("--no-fport", action="store_true",
                    help="跳过自动 hdc fport")
    ap.add_argument("--wait", type=int, default=180,
                    help="等待扩展连接的最长秒数（默认 180）")
    ap.add_argument("--skip-hilog", action="store_true")
    args = ap.parse_args()

    hdc = None
    serial = args.serial
    if not args.no_fport:
        hdc = check_device.find_hdc(args.hdc)
        if not serial:
            targets, out, rc = check_device.list_targets(hdc)
            if not targets:
                print("[probe][ERROR] 无 hdc 设备目标：请开无线调试或插 USB\n" + out)
                return 2
            serial = targets[0]
        print("[probe] fport tcp:%d -> tcp:1080 (%s)"
              % (args.port, serial))
        rc, out = check_device.run(
            ["fport", "tcp:%d" % args.port, "tcp:1080"],
            hdc=hdc, serial=serial, timeout=15.0)
        if rc != 0:
            print("[probe][WARN] fport 返回 %s：%s" % (rc, out.strip()))

    try:
        probe = Probe(args.host, args.port)
    except OSError as exc:
        print("[probe][ERROR] 连接 %s:%d 失败: %s（fport 未建或服务未运行？）"
              % (args.host, args.port, exc))
        return 2

    hb = threading.Thread(target=probe.heartbeat_loop, daemon=True)
    hb.start()
    probe.sock.sendall(pack(PKT_AEA_ARM, struct.pack(">I", AEA_MAGIC)))
    print("[probe] 已发送 0x2F AEA_ARM，等待 0x20 caps ...（最长 %ds）"
          % args.wait)

    ok = probe.wait_caps(args.wait)
    if not ok:
        print("""
[probe][FAIL] 未等到 caps=1。请依次检查：
  1) 手机「设置→辅助功能」里「OHScrcpy 远程操作」是否已开启
     （部分机型路径：「设置→辅助功能→已下载的服务」）；
  2) 是否被要求单独授予“手势注入”权限；
  3) 用 hilog 确认扩展日志（OHScrcpyAea）与 native 桥日志（[aea]）：
       hdc shell hilog | grep -E "OHScrcpyAea|\\[aea\\]"
""")
        probe.stop = True
        return 2

    print("[probe] caps 就绪，按序列注入：tap / tap / long / swipe，请看手机屏幕")
    time.sleep(0.3)
    probe.poll(0.1)
    probe.tap(0.5, 0.30)
    time.sleep(0.4)
    probe.tap(0.5, 0.50)
    time.sleep(0.4)
    probe.long_press(0.5, 0.60)
    time.sleep(0.4)
    probe.swipe(0.5, 0.78, 0.5, 0.32)
    time.sleep(1.0)
    probe.poll(0.5)
    probe.stop = True

    if not args.skip_hilog:
        if hdc is None:
            try:
                hdc = check_device.find_hdc(args.hdc)
            except RuntimeError:
                hdc = None
        if hdc:
            dump_hilog(hdc, serial)

    print("[probe] 完成。若屏幕上出现 2 次点击、1 次长按菜单、1 次上滑，"
          "且 hilog 中 ACK 的 rtt 大多 <100ms，则里程碑 0 通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
