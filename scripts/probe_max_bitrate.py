#!/usr/bin/env python3
"""真机探针：逐档下发 0x11 VIDEO_PARAM，实测编码器接受上限与可持续码率。

用法：
  python scripts/probe_max_bitrate.py
  python scripts/probe_max_bitrate.py --steps 2,4,8,12,16,20,24,32,40,48,64,80,100,128,160,200
  python scripts/probe_max_bitrate.py --no-motion     # 不自动刷屏，由人工操作手机

前置：
  - 手机端 App 已安装并运行（重装后首次连接需在手机上点“允许录屏”）
  - 手机亮屏解锁；关闭 GUI 投屏（设备端单客户端）
  - 默认目标取 output/gui_settings.json 的 wireless，也可用 --serial/--wireless 指定

输出：终端表格 + output/probe_max_bitrate_<时间>.log
"""
import argparse
import json
import os
import re
import socket
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "client"))

import check_device  # noqa: E402
import device_link  # noqa: E402
import protocol  # noqa: E402
import setup_port_forward  # noqa: E402

SETTINGS_PATH = os.path.join(ROOT, "output", "gui_settings.json")
OUT_DIR = os.path.join(ROOT, "output")
DEFAULT_STEPS = "2,4,8,12,16,20,24,32,40,48,64,80,100,128,160,200"
RESTORE_BPS = 8000000

_RE_BITRATE_REQ = re.compile(
    r"码率更新请求:\s*(\d+)\s*bps\s*->\s*(OK|FAILED)\s*\(rc=(-?\d+)\)")


def default_wireless():
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
            return str(json.load(f).get("wireless", "") or "")
    except (OSError, ValueError):
        return ""


def resolve_target(hdc, args):
    wireless = args.wireless if args.wireless is not None else default_wireless()
    if args.serial:
        targets, _raw, _rc = check_device.list_targets(hdc)
        if args.serial in targets:
            return args.serial, ("wireless" if ":" in args.serial else "usb")
        raise RuntimeError("指定目标不在 hdc list targets 中: %s（当前: %s）"
                           % (args.serial, ", ".join(targets) or "无"))
    if wireless:
        target, kind = device_link.resolve_target(
            hdc=hdc, wireless_addr=wireless)
        return target, kind
    targets, _raw, _rc = check_device.list_targets(hdc)
    if len(targets) == 1:
        target = targets[0]
        return target, ("wireless" if ":" in target else "usb")
    raise RuntimeError("未指定目标且无法自动确定（hdc list targets: %s）"
                       % (", ".join(targets) or "无"))


def fetch_bitrate_events(hdc, serial):
    """Return [(logged_bps, status, rc), ...] from device hilog."""
    rc, out = check_device.run(
        ["shell", "hilog", "-x"], hdc=hdc, serial=serial, timeout=20.0)
    if rc != 0:
        return None
    events = []
    for line in (out or "").splitlines():
        m = _RE_BITRATE_REQ.search(line)
        if m:
            events.append((int(m.group(1)), m.group(2), int(m.group(3))))
    return events


def screen_keep_on(hdc, serial):
    """亮屏并把熄屏时间临时拉长到 10 分钟（结束时 restore）。"""
    check_device.run(["shell", "power-shell", "wakeup"],
                     hdc=hdc, serial=serial, timeout=10.0)
    check_device.run(["shell", "power-shell", "timeout", "-o", "600000"],
                     hdc=hdc, serial=serial, timeout=10.0)


def screen_restore(hdc, serial):
    check_device.run(["shell", "power-shell", "timeout", "-r"],
                     hdc=hdc, serial=serial, timeout=10.0)


def latest_event(events, bps):
    if not events:
        return None
    for event in reversed(events):
        if event[0] == bps:
            return event
    return None


class Motion:
    """切到桌面并左右翻页制造动态画面（否则静止画面码率测不准）。"""

    def __init__(self, hdc, serial):
        self.hdc = hdc
        self.serial = serial
        self.size = None
        self._stop = False
        self._thread = threading.Thread(
            target=self._loop, name="probe-motion", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True

    def _loop(self):
        flip = False
        while not self._stop:
            size = self.size
            if size:
                w, h = size
                y = str(int(h * 0.5))
                if flip:
                    x0, x1 = str(int(w * 0.22)), str(int(w * 0.78))
                else:
                    x0, x1 = str(int(w * 0.78)), str(int(w * 0.22))
                flip = not flip
                check_device.run(
                    ["shell", "uitest", "uiInput", "swipe", x0, y, x1, y,
                     "12000"],
                    hdc=self.hdc, serial=self.serial, timeout=8.0)
            for _ in range(10):
                if self._stop:
                    return
                time.sleep(0.02)


def go_home(hdc, serial):
    check_device.run(
        ["shell", "uitest", "uiInput", "keyEvent", "Home"],
        hdc=hdc, serial=serial, timeout=8.0)


class ProbeSession(object):
    def __init__(self, host, port, auth_wait=30.0):
        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(0.2)
        self.buf = b""
        self.w = 0
        self.h = 0
        self.alive = True
        self._stop = False
        self._hb = threading.Thread(
            target=self._heartbeat_loop, name="probe-hb", daemon=True)
        self._hb.start()
        print("[probe] TCP 已连接，等待手机画面（若手机弹“允许录屏”请点允许）…",
              flush=True)
        self._wait_config(auth_wait)

    def _heartbeat_loop(self):
        while not self._stop:
            try:
                self.sock.sendall(protocol.Protocol.heartbeat())
            except OSError:
                return
            time.sleep(2.0)

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass

    def send_bitrate(self, bps):
        self.sock.sendall(protocol.Protocol.set_bitrate(bps))

    def drain(self, seconds):
        """接收 seconds 秒，返回 (video_payload_bytes, video_frames, other_pkts)."""
        video_bytes = 0
        video_frames = 0
        other = 0
        deadline = time.monotonic() + seconds
        while True:
            remain = deadline - time.monotonic()
            if remain <= 0:
                break
            self.sock.settimeout(min(0.2, max(0.01, remain)))
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                self.alive = False
                break
            if not chunk:
                self.alive = False
                break
            self.buf += chunk
            try:
                packets, self.buf = protocol.Protocol.unpack(self.buf)
            except protocol.ProtocolError:
                self.alive = False
                break
            for pkt in packets:
                if pkt.type == protocol.PKT_VIDEO_CONFIG:
                    try:
                        w, h, _sps, _pps = (
                            protocol.Protocol.parse_video_config(pkt.payload))
                        self.w, self.h = int(w), int(h)
                    except protocol.ProtocolError:
                        pass
                elif pkt.type == protocol.PKT_VIDEO_FRAME:
                    video_bytes += len(pkt.payload)
                    video_frames += 1
                else:
                    other += 1
        return video_bytes, video_frames, other

    def _wait_config(self, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.drain(0.2)
            if self.w > 0 and self.h > 0:
                return
            if not self.alive:
                return
            time.sleep(0.01)


def main(argv=None):
    parser = argparse.ArgumentParser(description="最大码率探针（0x11 逐档实测）")
    parser.add_argument("--hdc", default=None, help="hdc 完整路径（默认自动查找）")
    parser.add_argument("--serial", default=None, help="指定目标序列号/无线地址")
    parser.add_argument("--wireless", default=None,
                        help="无线调试地址（默认读 output/gui_settings.json）")
    parser.add_argument("--local-port", type=int, default=1234)
    parser.add_argument("--remote-port", type=int, default=1080)
    parser.add_argument("--steps", default=DEFAULT_STEPS,
                        help="码率阶梯（Mbps，逗号分隔）")
    parser.add_argument("--settle", type=float, default=1.0,
                        help="每档下发后稳定等待（秒）")
    parser.add_argument("--hold", type=float, default=3.0,
                        help="每档测量窗口（秒）")
    parser.add_argument("--auth-wait", type=float, default=30.0,
                        help="等待首帧/录屏授权的最长时间（秒）")
    parser.add_argument("--no-motion", action="store_true",
                        help="不自动 uitest 滑动，改由人工操作手机制造动态画面")
    parser.add_argument("--no-keep-screen", action="store_true",
                        help="不临时拉长熄屏时间（改由人工保持亮屏）")
    args = parser.parse_args(argv)

    steps_mbps = [float(x) for x in args.steps.split(",") if x.strip()]
    lines = []

    def record(text):
        print(text, flush=True)
        lines.append(text)

    try:
        hdc = args.hdc or check_device.find_hdc()
        target, kind = resolve_target(hdc, args)
    except Exception as exc:  # noqa: BLE001
        print("[probe] 设备解析失败: %s" % exc)
        return 2

    record("[probe] 目标: %s (%s), hdc=%s" % (target, kind, hdc))
    if not setup_port_forward.ensure_forward(
            hdc=hdc, serial=target, local_port=args.local_port,
            remote_port=args.remote_port):
        record("[probe] fport 建立失败，退出")
        return 2
    keep_screen = not args.no_keep_screen
    if keep_screen:
        screen_keep_on(hdc, target)

    try:
        session = ProbeSession("127.0.0.1", args.local_port,
                               auth_wait=args.auth_wait)
    except OSError as exc:
        record("[probe] 连接 127.0.0.1:%d 失败: %s（设备端服务是否在运行？"
               "GUI 投屏是否已停止？）" % (args.local_port, exc))
        if keep_screen:
            screen_restore(hdc, target)
        return 2
    if session.w <= 0 or session.h <= 0:
        record("[probe] 等待 %ds 未收到视频配置：请保持手机亮屏解锁，并在手机上"
               "点“允许录屏”（重装 HAP 后首次连接会弹窗）" % int(args.auth_wait))
        session.close()
        if keep_screen:
            screen_restore(hdc, target)
        return 2
    record("[probe] 已连接，分辨率 %dx%d；画面动态：%s"
           % (session.w, session.h,
              "人工操作手机" if args.no_motion else "自动 uitest 滑动"))

    motion = None
    if not args.no_motion:
        go_home(hdc, target)
        motion = Motion(hdc, target)
        motion.size = (session.w, session.h)
        motion.start()

    rows = []
    try:
        record("%-8s %-10s %-8s %-6s %-8s %s"
               % ("目标Mbps", "rc", "实际Mbps", "fps", "帧数", "hilog"))
        for mbps in steps_mbps:
            if not session.alive:
                record("[probe] 连接已断开，提前结束")
                break
            bps = int(mbps * 1000000)
            try:
                session.send_bitrate(bps)
            except OSError as exc:
                record("[probe] 发送 0x11 失败: %s" % exc)
                break
            session.drain(args.settle)
            if not session.alive:
                record("[probe] 下发 %.0f Mbps 后连接断开" % mbps)
                break
            t0 = time.monotonic()
            vbytes, vframes, _other = session.drain(args.hold)
            elapsed = max(time.monotonic() - t0, 0.001)
            actual = vbytes * 8.0 / elapsed / 1e6
            fps = vframes / elapsed
            events = fetch_bitrate_events(hdc, target)
            event = latest_event(events, bps)
            if event is None:
                rc_text, hilog_text = "?", "无匹配日志（被钳位或日志已被冲掉?）"
            else:
                logged_bps, status, rc = event
                rc_text = status
                hilog_text = "log=%d bps rc=%d" % (logged_bps, rc)
                if logged_bps != bps:
                    hilog_text += "（被钳位）"
            row = {
                "target_mbps": mbps, "rc": rc_text, "actual_mbps": actual,
                "fps": fps, "frames": vframes, "hilog": hilog_text,
                "alive": session.alive,
            }
            rows.append(row)
            record("%-8.0f %-10s %-8.2f %-6.1f %-8d %s"
                   % (mbps, rc_text, actual, fps, vframes, hilog_text))
            if rc_text == "FAILED":
                record("[probe] %.0f Mbps 被编码器拒绝，停止升档" % mbps)
                break
    finally:
        if motion is not None:
            motion.stop()
        if session.alive:
            try:
                session.send_bitrate(RESTORE_BPS)
                session.drain(0.2)
            except OSError:
                pass
        session.close()
        if keep_screen:
            screen_restore(hdc, target)

    ok_rows = [r for r in rows if r["rc"] == "OK"]
    accepted_max = max([r["target_mbps"] for r in ok_rows], default=0.0)
    good_rows = [r for r in ok_rows
                 if r["actual_mbps"] >= 0.8 * r["target_mbps"]
                 and r["frames"] > 0]
    sustained_max = max([r["target_mbps"] for r in good_rows], default=0.0)
    if sustained_max > 0:
        rec_kbps = int(sustained_max * 1000 * 0.8 // 1000) * 1000
        if accepted_max > 0:
            rec_kbps = min(rec_kbps, int(accepted_max * 1000 * 0.8))
        rec_kbps = max(4000, rec_kbps)
    else:
        rec_kbps = 0

    record("")
    record("编码器接受上限: %s Mbps（hilog rc=OK 最高档）"
           % ("%.0f" % accepted_max if accepted_max else "未知/无"))
    record("链路实测可持续上限: %s Mbps（实际吞吐 ≥ 80%% 目标且 fps 稳定）"
           % ("%.0f" % sustained_max if sustained_max else "未达标"))
    record("建议码率: %s Kbps"
           % (rec_kbps if rec_kbps else "无法给出（检查画面是否静止/链路是否过差）"))
    record("（结束已恢复 0x11 码率到 %d Mbps）" % (RESTORE_BPS // 1000000))

    os.makedirs(OUT_DIR, exist_ok=True)
    name = "probe_max_bitrate_%s.log" % time.strftime("%Y%m%d_%H%M%S")
    path = os.path.join(OUT_DIR, name)
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write("args: %s\n" % vars(args))
            f.write("\n".join(lines) + "\n")
        print("[probe] 日志已写入: %s" % path)
    except OSError as exc:
        print("[probe] 写日志失败: %s" % exc)
    return 0 if ok_rows else 1


if __name__ == "__main__":
    sys.exit(main())
