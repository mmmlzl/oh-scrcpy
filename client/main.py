#!/usr/bin/env python3
"""OHScrcpy desktop client entry point.

Thread map:
  session runner    - SessionRunner: wireless/USB target resolve, hdc
                      fport, connect + reconnect backoff, receiver and
                      heartbeat threads, protocol dispatch
  main thread       - owns the OpenCV window, waitKey, 'q' to quit
  pynput listeners  - capture keyboard/mouse and send 0x10 packets
  PortAudio thread  - inside AudioPlayer when sounddevice is present

Reconnects with capped backoff whenever the device side drops; the
process never crashes on ordinary network errors. Missing sounddevice
or a dead output device only disables audio, never video.
"""

import argparse
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import protocol
from audio_player import AudioPlayer
from decoder import DecodeError, create_decoder
from display import Display
from session import SessionHooks, SessionRunner

log = logging.getLogger("ohscrcpy.main")

STATUS_LINE = "q 退出 | 鼠标悬停窗口内 | F1=BACK F2=HOME F3=POWER F4=VOL+ F5=VOL-"


class ClientApp(SessionHooks):
    def __init__(self, args):
        self.args = args
        self.stop = threading.Event()
        self.runner = None
        self.decoder = None
        self.display = Display(max_width=args.max_width, max_height=args.max_height)
        self.audio = None if args.no_audio else AudioPlayer()
        self.input = None
        self.hdc_input = None
        self._audio_configured = False
        self._warned_audio_frame = False
        self._click_test_pending = bool(args.click_test)

        self._stats_lock = threading.Lock()
        self._recv_count = 0
        self._last_recv_count = 0
        self._last_dec_count = 0
        self._first_pts = None
        self._first_recv_mono = None
        self._lat_sum = 0.0
        self._lat_n = 0
        self._last_stats_t = time.monotonic()
        self._rate_line = "等待视频配置包…"
        self._frame_w = 0
        self._frame_h = 0
        self._warned_no_config = False

    # ------------------------------------------------------------------
    # SessionHooks (receiver thread)
    # ------------------------------------------------------------------
    def on_connected(self, kind):
        # SessionRunner already logs the link; nothing app-specific here.
        pass

    def on_disconnected(self):
        if self.args.exit_on_disconnect:
            self.stop.set()

    def on_video_config(self, width, height, sps, pps):
        self._ensure_decoder()
        try:
            self.decoder.configure(width, height, sps, pps)
        except DecodeError as exc:
            log.error("解码器配置失败: %s", exc)
            return
        self._frame_w, self._frame_h = width, height
        if self.hdc_input is not None:
            self.hdc_input.set_screen(width, height)
        if self._click_test_pending:
            self._click_test_pending = False
            timer = threading.Timer(0.5, self._do_click_test)
            timer.daemon = True
            timer.start()

    def on_video_frame(self, flags, pts_ms, data):
        if self.decoder is None:
            if not self._warned_no_config:
                log.warning("先收到视频帧后收到配置包，帧被丢弃（解码器未就绪）")
                self._warned_no_config = True
            return
        self._note_frame(pts_ms)
        self.decoder.feed(data, bool(flags & protocol.FLAG_KEYFRAME), pts_ms)

    def on_video_reset(self):
        if self.decoder is not None:
            self.decoder.reset()

    def on_audio_config(self, sample_rate, channels, fmt):
        if self.audio is None:
            return
        self._audio_configured = self.audio.configure(sample_rate, channels, fmt)

    def on_audio_frame(self, flags, pts_ms, data):
        del flags
        if self.audio is None:
            return
        if not self._audio_configured:
            if not self._warned_audio_frame:
                log.warning("先收到音频帧后收到配置包，音频帧被丢弃")
                self._warned_audio_frame = True
            return
        self.audio.feed(data, pts_ms)

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def run(self):
        try:
            self._ensure_decoder()
            self._ensure_input()
            if self.args.input_backend == "hdc":
                from input_hdc import HdcInput

                target = self.args.serial or self.args.tcp
                self.hdc_input = HdcInput(self.args.hdc, target)
                log.info("输入后端: hdc/uitest（uitest RPC 自动，失败回退 one-shot；HAP 模式）")
            self.runner = SessionRunner(
                self.stop,
                self,
                hdc=self.args.hdc,
                serial=self.args.serial,
                wireless_addr=self.args.tcp,
                local_port=self.args.port,
                remote_port=self.args.remote_port,
                no_forward=self.args.no_forward,
            )
            runner_thread = threading.Thread(
                target=self.runner.run, name="session-runner", daemon=True,
            )
            runner_thread.start()
            while not self.stop.is_set():
                frame = (
                    self.decoder.get_frame() if self.decoder is not None else None
                )
                if frame is not None:
                    self.display.show(frame, self._status_lines())
                if self.display.has_window:
                    key = self.display.wait_key(1)
                    if key in (ord("q"), 27):
                        log.info("用户退出（窗口按键）")
                        self.stop.set()
                        break
                    if not self.display.is_visible():
                        log.info("显示窗口已关闭，退出")
                        self.stop.set()
                        break
                self._maybe_log_stats()
                time.sleep(0.001)
            runner_thread.join(timeout=3.0)
        except KeyboardInterrupt:
            log.info("收到 Ctrl+C，正在退出")
        finally:
            self.stop.set()
            if self.input is not None:
                self.input.stop()
            if self.hdc_input is not None:
                self.hdc_input.close()
            if self.decoder is not None:
                self.decoder.close()
            if self.audio is not None:
                self.audio.close()
            self.display.close()

    def _ensure_decoder(self):
        if self.decoder is None:
            self.decoder = create_decoder(self.args.decoder, self.args.ffmpeg)

    def _ensure_input(self):
        if self.input is not None:
            return
        from input_capture import InputCapture

        self.input = InputCapture(
            self._send_bytes,
            self.display.get_window_rect,
            enabled=not self.args.no_input,
        )
        self.input.start()

    # ------------------------------------------------------------------
    # stats / helpers
    # ------------------------------------------------------------------
    def _do_click_test(self):
        if self.runner is None:
            log.warning("回环测试跳过：会话未启动")
            return
        log.info("回环测试：发送点击 (0.5, 0.5) 的 0x10 控制包")
        ok = self._send_bytes(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_DOWN, 0.5, 0.5)
        )
        time.sleep(0.08)
        ok = self._send_bytes(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_UP, 0.5, 0.5)
        ) and ok
        if ok:
            log.info("回环测试：点击包已发送，请查看设备端日志中的注入结果与错误码")
        else:
            log.error("回环测试：点击包发送失败（连接未就绪）")

    def _note_frame(self, pts_ms):
        now = time.monotonic()
        with self._stats_lock:
            self._recv_count += 1
            if self._first_pts is None:
                self._first_pts = pts_ms
                self._first_recv_mono = now
                return
            elapsed_ms = (now - self._first_recv_mono) * 1000.0
            latency = elapsed_ms - (pts_ms - self._first_pts)
            if latency >= 0.0:
                self._lat_sum += latency
                self._lat_n += 1

    def _maybe_log_stats(self):
        now = time.monotonic()
        with self._stats_lock:
            elapsed = now - self._last_stats_t
            if elapsed < 1.0:
                return
            recv_fps = (self._recv_count - self._last_recv_count) / elapsed
            dec_total = self.decoder.frames_decoded if self.decoder is not None else 0
            dec_fps = (dec_total - self._last_dec_count) / elapsed
            latency = self._lat_sum / self._lat_n if self._lat_n else 0.0
            self._last_stats_t = now
            self._last_recv_count = self._recv_count
            self._last_dec_count = dec_total
            self._lat_sum = 0.0
            self._lat_n = 0
            line = (
                "收包 %5.1f fps | 解码 %5.1f fps | 延迟 %4.0f ms | %dx%d"
                % (recv_fps, dec_fps, latency,
                   self._frame_w, self._frame_h)
            )
            if self.audio is not None and self.audio.active:
                line += " | 音频 %dHz x%d 丢%d" % (
                    self.audio.sample_rate, self.audio.channels,
                    self.audio.dropped_chunks,
                )
            self._rate_line = line
        log.info(self._rate_line)

    def _status_lines(self):
        lines = [self._rate_line]
        if self.audio is not None and self.audio.active:
            lines.append(
                "音频 %dHz x%d | 丢块 %d | 欠载 %d"
                % (self.audio.sample_rate, self.audio.channels,
                   self.audio.dropped_chunks, self.audio.underruns)
            )
        lines.append(STATUS_LINE)
        return lines

    def _send_bytes(self, data):
        if self.hdc_input is not None:
            return self.hdc_input.send_frame(data)
        return bool(self.runner and self.runner.send(data))


def build_arg_parser():
    parser = argparse.ArgumentParser(description="OHScrcpy 桌面客户端")
    parser.add_argument("--port", type=int, default=1234,
                        help="本地 TCP 端口（默认 1234）")
    parser.add_argument("--remote-port", type=int, default=1080,
                        help="设备端端口（默认 1080）")
    parser.add_argument("--hdc", default=None, help="hdc 可执行文件路径")
    parser.add_argument("-t", "--serial", default=None, help="多设备时指定序列号")
    parser.add_argument("--tcp", default=None, metavar="IP:PORT",
                        help="无线调试地址，优先 tconn 连接，失败自动回退 USB")
    parser.add_argument("--no-forward", action="store_true",
                        help="跳过 hdc fport（已手动建立转发时）")
    parser.add_argument("--no-input", action="store_true",
                        help="不捕获键鼠（只投屏）")
    parser.add_argument("--input-backend", choices=("binary", "hdc"),
                        default="binary",
                        help="输入注入后端：binary=设备端服务内注入（默认）；"
                             "hdc=PC 侧 hdc shell uitest（HAP 模式）")
    parser.add_argument("--no-audio", action="store_true",
                        help="不播放设备音频（默认播放）")
    parser.add_argument("--decoder", choices=("auto", "ffmpeg", "pyav"), default="auto",
                        help="解码后端（默认 ffmpeg 子进程）")
    parser.add_argument("--ffmpeg", default=None,
                        help="ffmpeg 可执行文件路径（默认从 PATH 查找）")
    parser.add_argument("--max-width", type=int, default=1280,
                        help="显示窗口最大宽度（默认 1280）")
    parser.add_argument("--max-height", type=int, default=800,
                        help="显示窗口最大高度（默认 800）")
    parser.add_argument("--click-test", action="store_true",
                        help="收到首个视频配置包后回环发送一次点击 (0.5,0.5)")
    parser.add_argument("--exit-on-disconnect", action="store_true",
                        help="掉线后直接退出而不是自动重连")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    return parser


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    logging.addLevelName(logging.WARNING, "WARN")
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="[%(levelname)s] %(message)s",
    )
    app = ClientApp(args)

    def _on_sigint(signum, frame):  # noqa: ARG001
        app.stop.set()

    try:
        signal.signal(signal.SIGINT, _on_sigint)
    except (ValueError, OSError):
        pass
    try:
        app.run()
    except DecodeError as exc:
        log.error("解码后端不可用: %s", exc)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
