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

import collections
import logging
import socket
import struct
import threading
import time

import device_link
import protocol

log = logging.getLogger("ohscrcpy.session")

# 追帧跳过（直接跳到直播画面）：帧到达时的年龄（设备采集时刻→到达客户端）
# 超过 ENTER 判定画面积压，只放行关键帧，直到关键帧年龄 ≤ RESUME 才恢复。
VIDEO_GATE_ENTER_MS = 500.0
VIDEO_GATE_RESUME_MS = 250.0
# 帧龄可信范围：超出多半是时间戳口径不一致（如 --fake 流 pts 从 0 起）
VIDEO_GATE_SANE_MIN_MS = -2000.0
VIDEO_GATE_SANE_MAX_MS = 60000.0


class VideoLagGate(object):
    """延迟积压时丢非关键帧直接跳到直播画面（接收线程独占）。

    H.264 的 P 帧依赖前面的参考帧，不能只丢中间帧直接解最新一帧，所以
    按 GOP 跳：丢弃非关键帧，关键帧照常解码（逐 GOP 向直播推进），关键帧
    年龄降到 RESUME 以下后恢复逐帧解码。进入跳过时要求调用方 reset 一次
    解码器，清掉解码管线里可能残留的旧帧。
    """

    LIVE = 0
    SKIPPING = 1

    def __init__(self):
        self.reset()

    def reset(self):
        self.mode = self.LIVE
        self.trusted = False
        self.last_pts = None
        self.skipped = 0
        self.max_age = 0.0
        self._episode_t0 = 0.0
        self._reset_pending = False

    def consume_reset(self):
        pending = self._reset_pending
        self._reset_pending = False
        return pending

    @staticmethod
    def _is_key(flags, data):
        return bool(flags & protocol.FLAG_KEYFRAME) or protocol.nal_is_idr(data)

    def offer(self, flags, pts_ms, data, age_ms):
        """返回 True 表示本帧交给解码器，False 表示丢弃。"""
        if age_ms is None:
            return True
        if self.last_pts is not None and pts_ms + 2000 < self.last_pts:
            # PTS 回退：按流/时间基重启处理，重新走校准信任
            self.trusted = False
            self.mode = self.LIVE
            self._reset_pending = False
        self.last_pts = pts_ms
        if not self.trusted:
            if not (VIDEO_GATE_SANE_MIN_MS <= age_ms <= VIDEO_GATE_SANE_MAX_MS):
                return True
            self.trusted = True
        age = max(0.0, min(age_ms, VIDEO_GATE_SANE_MAX_MS))
        if self.mode == self.LIVE:
            if age <= VIDEO_GATE_ENTER_MS:
                return True
            self.mode = self.SKIPPING
            self.skipped = 0
            self.max_age = age
            self._episode_t0 = time.monotonic()
            self._reset_pending = True
            log.info(
                "画面积压（帧龄 %.0f ms 超过 %.0f ms），丢弃到下一关键帧以跳到直播画面",
                age, VIDEO_GATE_ENTER_MS,
            )
        if age > self.max_age:
            self.max_age = age
        if not self._is_key(flags, data):
            self.skipped += 1
            return False
        if age <= VIDEO_GATE_RESUME_MS:
            log.info(
                "已跳到直播画面：跳过 %d 帧，最长帧龄 %.0f ms，用时 %.2f s",
                self.skipped, self.max_age, time.monotonic() - self._episode_t0,
            )
            self.mode = self.LIVE
        return True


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
        # 本会话首个 0x06 的绝对显示旋转角（0..3），作为画布起始方向基线；
        # 挂在会话对象上：旧接收线程超时 join 后迟到的 0x06 不会污染新会话。
        self.display_rot0 = None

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
        """显示逻辑尺寸与旋转角（0x06）。

        rotation 为**相对会话起始显示方向**的旋转（0..3，由 SessionRunner
        从设备绝对显示旋转角归一）：采集画布的“带”方向在会话起始时固定。
        """
        pass

    def on_video_reset(self):
        """跳帧追直播：本次放行的帧之前需重置解码器，清掉残留旧帧。"""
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
        self._offset_samples = collections.deque(maxlen=15)
        self.dev_offset = None
        # 追帧跳过与视频帧龄采样（GUI 用 take_video_ages 每秒取走）
        self._gate = VideoLagGate()
        self._ages = collections.deque(maxlen=600)
        self._ages_lock = threading.Lock()
        # 上一次会话的存活信息：(时长s, 收到字节数, 视频帧数)；
        # GUI 用它区分「正常断开」与「连上即断的僵尸会话」。
        self.last_session = None

    # -- public API -----------------------------------------------------

    def send(self, data):
        session = self._session
        return bool(session and session.send(data))

    def take_video_ages(self):
        """取走并清空已收到的视频帧年龄样本（毫秒，含被追帧跳过的帧）。"""
        with self._ages_lock:
            samples = list(self._ages)
            self._ages.clear()
        return samples

    @property
    def video_skipping(self):
        """当前是否在跳帧追直播（只放行关键帧）。"""
        return self._gate.mode == VideoLagGate.SKIPPING

    def _reset_session_state(self):
        # 校准/闸门/采样按会话隔离：重连后设备单调钟可能已停摆过一段，
        # 沿用旧会话的偏差会让帧龄与端到端延迟全部失真。
        self.dev_offset = None
        self._hb_sent = 0.0
        self._rtt = []
        self._offset_samples.clear()
        self._gate.reset()
        with self._ages_lock:
            self._ages.clear()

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
            self._reset_session_state()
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
                    self._dispatch(pkt, session)
                except protocol.ProtocolError as exc:
                    log.error("控制/视频包处理失败: %s", exc)
                except Exception:  # noqa: BLE001 - hooks must not kill rx
                    log.exception("包处理钩子异常（已忽略）")
        session.connected = False

    def _dispatch(self, pkt, session=None):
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
            self._dispatch_video_frame(flags, pts_ms, data)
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
            rotation &= 3
            if session is None:
                session = self._session
            rot0 = rotation
            rel = rotation
            if session is not None:
                if session.display_rot0 is None:
                    session.display_rot0 = rotation
                rot0 = session.display_rot0
                rel = (rotation - rot0) & 3
            log.info(
                "收到显示信息: %dx%d rot=%d（会话起始 rot=%d，相对 rot=%d）",
                width, height, rotation, rot0, rel,
            )
            self.hooks.on_display_info(width, height, rel)
            return
        log.warning("未知包类型 0x%02x（payload %d B），已忽略",
                    pkt.type, len(pkt.payload))

    def _dispatch_video_frame(self, flags, pts_ms, data):
        age_ms = None
        if self.dev_offset is not None:
            age_ms = (time.monotonic() - self.dev_offset) * 1000.0 - pts_ms
        deliver = self._gate.offer(flags, pts_ms, data, age_ms)
        if self._gate.consume_reset():
            self.hooks.on_video_reset()
        if self._gate.trusted and age_ms is not None and age_ms >= 0.0:
            with self._ages_lock:
                self._ages.append(age_ms)
        if deliver:
            self.hooks.on_video_frame(flags, pts_ms, data)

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
            # 滑动窗口取最小（15 个样本≈30s）：单次高延迟样本不抬高偏差，
            # 又能跟随设备/PC 时钟的晶振频差。
            self._offset_samples.append(now - dev_ms / 1000.0)
            self.dev_offset = min(self._offset_samples)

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
