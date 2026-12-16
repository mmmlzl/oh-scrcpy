"""Shared TCP session runner for the CLI (main.py) and the GUI (gui.py).

Owns everything between "device target" and "application behaviour":
wireless-first target resolution (device_link), hdc fport maintenance,
the connect / reconnect backoff loop, the receiver and heartbeat
threads, and protocol dispatch.  Decoding, display, audio playback and
input stay in the applications and are wired in through SessionHooks.

Reconnect behaviour matches the original ClientApp: 1/2/4/5 s capped
backoff, fport re-checked every cycle, the process never crashes on
ordinary network errors.
"""

import logging
import socket
import struct
import threading
import time

import device_link
import protocol

log = logging.getLogger("ohscrcpy.session")


class RemoteSession(object):
    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.connected = True
        self.stop = threading.Event()
        self.last_rx = time.monotonic()
        self.opened_mono = time.monotonic()
        self.rx_bytes = 0
        self.video_frames = 0

    def send(self, data):
        with self.lock:
            if not self.connected:
                return False
            try:
                self.sock.sendall(data)
                return True
            except OSError as exc:
                log.warning("发送失败（判定断开）: %s", exc)
                self.connected = False
                return False

    def close(self):
        self.connected = False
        self.stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class SessionHooks(object):
    """Subclass or duck-type to receive session events."""

    def on_connected(self, kind):
        """kind is "wireless" or "usb" (the link that resolved)."""

    def on_disconnected(self):
        pass

    def on_connect_failed(self, exc):
        """Final connect attempt to the device port failed (must return fast)."""

    def on_video_config(self, width, height, sps, pps):
        pass

    def on_video_frame(self, flags, pts_ms, data):
        pass

    def on_audio_config(self, sample_rate, channels, fmt):
        pass

    def on_audio_frame(self, flags, pts_ms, data):
        pass

    def on_display_info(self, width, height, rotation):
        """显示逻辑尺寸与旋转角（0x06）。"""
        pass


class SessionRunner(object):
    def __init__(self, stop_event, hooks, hdc=None, serial=None,
                 wireless_addr=None, local_port=1234, remote_port=1080,
                 no_forward=False):
        self.stop = stop_event
        self.hooks = hooks
        self.hdc = hdc
        self.serial = serial
        self.wireless_addr = wireless_addr
        self.local_port = local_port
        self.remote_port = remote_port
        self.no_forward = no_forward
        self._session = None
        # 心跳 RTT 观测与设备时钟校准（心跳 payload 前 8B 为设备单调毫秒）
        self._hb_sent = 0.0
        self._rtt = []
        self.dev_offset = None
        # 上一次会话的存活信息：(时长s, 收到字节数, 视频帧数)；
        # GUI 用它区分「正常断开」与「连上即断的僵尸会话」。
        self.last_session = None

    # -- public API -----------------------------------------------------

    def send(self, data):
        session = self._session
        return bool(session and session.send(data))

    def run(self):
        backoff = [1.0]
        while not self.stop.is_set():
            try:
                target, kind = device_link.resolve_target(
                    hdc=self.hdc,
                    wireless_addr=self.wireless_addr,
                    serial=self.serial,
                )
            except RuntimeError as exc:
                log.error("设备解析失败: %s", exc)
                self._sleep_backoff(backoff)
                continue
            if not self._prepare_forward(target, backoff):
                continue
            try:
                sock = socket.create_connection(
                    ("127.0.0.1", self.local_port), timeout=5.0
                )
            except OSError as exc:
                log.warning(
                    "连接 localhost:%d 失败: %s（设备端服务是否已启动？"
                    "二进制: hdc shell /data/local/tmp/ohscrcpy_server；"
                    "HAP: 查看 App 页状态并确认录屏授权）",
                    self.local_port, exc,
                )
                try:
                    self.hooks.on_connect_failed(exc)
                except Exception:  # noqa: BLE001 - hooks must not kill the loop
                    log.exception("on_connect_failed 钩子异常")
                self._sleep_backoff(backoff)
                continue
            sock.settimeout(1.0)
            try:
                # 控制包与心跳都是小包，关掉 Nagle 避免 40ms 级延迟抖动
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            session = RemoteSession(sock)
            self._session = session
            log.info("已连接 localhost:%d（%s）", self.local_port, kind)
            backoff[0] = 1.0
            try:
                try:
                    self.hooks.on_connected(kind)
                except Exception:  # noqa: BLE001 - hooks must not kill the loop
                    log.exception("on_connected 钩子异常")
                self._run_session(session)
            finally:
                self.last_session = (
                    time.monotonic() - session.opened_mono,
                    session.rx_bytes,
                    session.video_frames,
                )
                session.close()
                self._session = None
                try:
                    self.hooks.on_disconnected()
                except Exception:  # noqa: BLE001 - hooks must not kill the loop
                    log.exception("on_disconnected 钩子异常")
            if self.stop.is_set():
                break
            log.warning("连接已断开，将自动重连…")
            self._sleep_backoff(backoff)

    # -- internals ------------------------------------------------------

    def _prepare_forward(self, target, backoff):
        if self.no_forward:
            return True
        import setup_port_forward

        ok = setup_port_forward.ensure_forward(
            hdc=self.hdc,
            serial=target,
            local_port=self.local_port,
            remote_port=self.remote_port,
        )
        if not ok:
            log.error(
                "端口转发不可用，%.0f 秒后重试（也可手动执行: "
                "hdc fport tcp:%d tcp:%d）",
                backoff[0], self.local_port, self.remote_port,
            )
            self._sleep_backoff(backoff)
            return False
        return True

    def _sleep_backoff(self, backoff):
        delay = backoff[0]
        deadline = time.monotonic() + delay
        while time.monotonic() < deadline and not self.stop.is_set():
            time.sleep(0.1)
        backoff[0] = min(backoff[0] * 2.0, 5.0)

    def _run_session(self, session):
        receiver = threading.Thread(
            target=self._receiver_loop, args=(session,),
            name="receiver", daemon=True,
        )
        heartbeat = threading.Thread(
            target=self._heartbeat_loop, args=(session,),
            name="heartbeat", daemon=True,
        )
        receiver.start()
        heartbeat.start()
        while not self.stop.is_set() and session.connected:
            time.sleep(0.05)
        session.close()
        receiver.join(timeout=2.0)
        heartbeat.join(timeout=2.0)

    def _receiver_loop(self, session):
        buf = b""
        while not session.stop.is_set() and not self.stop.is_set():
            try:
                chunk = session.sock.recv(65536)
            except socket.timeout:
                continue
            except OSError as exc:
                if not session.stop.is_set():
                    log.warning("接收失败: %s", exc)
                break
            if not chunk:
                log.warning("设备端关闭了连接")
                break
            session.last_rx = time.monotonic()
            session.rx_bytes += len(chunk)
            buf += chunk
            try:
                packets, buf = protocol.Protocol.unpack(buf)
            except protocol.ProtocolError as exc:
                log.error("协议解析失败（流已失步，断开重连）: %s", exc)
                break
            for pkt in packets:
                if pkt.type == protocol.PKT_VIDEO_FRAME:
                    session.video_frames += 1
                try:
                    self._dispatch(pkt)
                except protocol.ProtocolError as exc:
                    log.error("控制/视频包处理失败: %s", exc)
                except Exception:  # noqa: BLE001 - hooks must not kill rx
                    log.exception("包处理钩子异常（已忽略）")
        session.connected = False

    def _dispatch(self, pkt):
        if pkt.type == protocol.PKT_HEARTBEAT:
            self._on_heartbeat(pkt.payload)
            return
        if pkt.type == protocol.PKT_VIDEO_CONFIG:
            width, height, sps, pps = protocol.Protocol.parse_video_config(
                pkt.payload
            )
            log.info(
                "收到视频配置包: %dx%d (SPS %d B, PPS %d B)",
                width, height, len(sps), len(pps),
            )
            self.hooks.on_video_config(width, height, sps, pps)
            return
        if pkt.type == protocol.PKT_VIDEO_FRAME:
            flags, pts_ms, data = protocol.Protocol.parse_video_frame(
                pkt.payload
            )
            self.hooks.on_video_frame(flags, pts_ms, data)
            return
        if pkt.type == protocol.PKT_AUDIO_CONFIG:
            rate, channels, fmt = protocol.Protocol.parse_audio_config(
                pkt.payload
            )
            log.info("收到音频配置包: %d Hz x%d fmt=%d", rate, channels, fmt)
            self.hooks.on_audio_config(rate, channels, fmt)
            return
        if pkt.type == protocol.PKT_AUDIO_FRAME:
            flags, pts_ms, data = protocol.Protocol.parse_audio_frame(
                pkt.payload
            )
            self.hooks.on_audio_frame(flags, pts_ms, data)
            return
        if pkt.type == protocol.PKT_DISPLAY_INFO:
            width, height, rotation = protocol.Protocol.parse_display_info(
                pkt.payload
            )
            log.info("收到显示信息: %dx%d rot=%d", width, height, rotation)
            self.hooks.on_display_info(width, height, rotation)
            return
        log.warning("未知包类型 0x%02x（payload %d B），已忽略",
                    pkt.type, len(pkt.payload))

    def _on_heartbeat(self, payload):
        now = time.monotonic()
        sent = self._hb_sent
        if sent > 0.0:
            self._hb_sent = 0.0
            self._rtt.append((now - sent) * 1000.0)
            if len(self._rtt) >= 10:
                med = sorted(self._rtt)[len(self._rtt) // 2]
                log.info("链路心跳 RTT 中位 %.0f ms（近 %d 次）",
                         med, len(self._rtt))
                self._rtt = []
        if len(payload) >= 8:
            dev_ms = struct.unpack_from(">Q", payload, 0)[0]
            offset = now - dev_ms / 1000.0
            if self.dev_offset is None or offset < self.dev_offset:
                self.dev_offset = offset

    def _heartbeat_loop(self, session):
        while not session.stop.is_set() and not self.stop.is_set():
            if session.connected:
                if session.send(protocol.Protocol.heartbeat()):
                    self._hb_sent = time.monotonic()
                idle = time.monotonic() - session.last_rx
                if idle > 5.0:
                    log.warning(
                        "%.1f 秒未收到设备端任何数据包（心跳无回复），判定连接断开",
                        idle,
                    )
                    session.close()
                    break
            for _ in range(20):
                if session.stop.is_set() or self.stop.is_set():
                    return
                time.sleep(0.1)
