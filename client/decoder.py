"""H.264 decoding on the desktop side.

Primary backend: PyAV, in-process direct packet decoding. Every 0x03 frame
maps to exactly one ``CodecContext.decode(packet)`` call, so frames come out
synchronously with zero pipeline backlog (measured ~90 ms capture-to-decoded
end to end vs ~1500 ms for the ffmpeg pipe, which buffers ~28 frames in its
internal demux/decode/mux queues).

Fallback backend: an ffmpeg child process. H.264 Annex-B bytes go into
stdin, raw bgr24 frames come out of stdout. The device sends SPS/PPS in a
separate 0x02 config packet, so every key frame is fed as SPS + PPS + frame
to make the decoder resilient to restarts.
"""

import collections
import fractions
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

import numpy as np
import cv2

from protocol import nal_is_idr

log = logging.getLogger("ohscrcpy.decoder")


class DecodeError(Exception):
    pass


def _with_start_code(nal):
    """0x02 配置包里的 SPS/PPS 是裸 NAL（无起始码），ffmpeg 无法识别，
    拼接前统一补 Annex-B 起始码；已带起始码的原样返回。"""
    if nal.startswith(b"\x00\x00\x00\x01"):
        return nal
    if nal.startswith(b"\x00\x00\x01"):
        return b"\x00" + nal
    return b"\x00\x00\x00\x01" + nal


def _bundled_ffmpeg_candidates():
    """ffmpeg 就近查找位置：exe 同级（打包分发）/ 源码目录 / 内置工具目录。"""
    if getattr(sys, "frozen", False):
        # PyInstaller onefile 冻结后 __file__ 指向 _MEI 临时目录，改用 exe 目录
        root = os.path.dirname(os.path.abspath(sys.executable))
        here = root
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(here)
    dirs = [root]
    if here != root:
        dirs.append(here)
    binaries = os.path.join(
        root, "output", "ffmpeg-tools", "imageio_ffmpeg", "binaries"
    )
    candidates = []
    for directory in dirs:
        for name in ("ffmpeg.exe", "ffmpeg"):
            candidates.append(os.path.join(directory, name))
    # imageio-ffmpeg 的版本化文件名：ffmpeg-win-x86_64-vX.Y.Z.exe
    try:
        for entry in sorted(os.listdir(binaries)):
            lower = entry.lower()
            if lower.startswith("ffmpeg") and lower.endswith(".exe"):
                candidates.append(os.path.join(binaries, entry))
    except OSError:
        pass
    return candidates


def find_ffmpeg(explicit=None):
    if explicit:
        return explicit
    path = os.environ.get("FFMPEG") or shutil.which("ffmpeg")
    if path:
        return path
    for candidate in _bundled_ffmpeg_candidates():
        if os.path.isfile(candidate):
            return candidate
    raise DecodeError(
        "未找到 ffmpeg：请安装 ffmpeg 并加入 PATH，或用 --ffmpeg 指定完整路径，"
        "或把 ffmpeg.exe 放到程序同目录"
    )


def _compute_view(fw, fh, disp):
    """按显示信息 (disp_w, disp_h, rot) 从编码帧中取出可见内容区域。

    正方形画布模式下编码帧恒为 max(w,h)²：画布中央是采集带，带的方向由
    会话起始（采集创建时）的显示方向决定——起始竖屏为中间竖带，起始横屏
    为中间横带；当前显示内容在带内按相对会话起始的旋转角摆放。
    rot 取 0..3（0/90/180/270°；会话层已相对会话起始归一，起始竖屏时即
    设备的绝对显示旋转角）。
    返回 (x, y, w, h, k)：裁剪矩形与转正所需的旋转（k 同 np.rot90：
    1=逆时针 90°，2=180°，3=顺时针 90°）；帧已是显示尺寸且 rot=0 时
    返回 None。disp 为空/非法时也返回 None（旧行为：不裁剪不旋转）。
    """
    if not disp:
        return None
    dw, dh, rot = disp
    if dw <= 0 or dh <= 0:
        return None
    rot &= 3
    if rot in (0, 2):
        if rot == 0 and (fw, fh) == (dw, dh):
            return None
        x = max(0, (fw - dw) // 2)
        y = max(0, (fh - dh) // 2)
        return (x, y, min(dw, fw), min(dh, fh), rot)
    # rot=1/3（90°/270°）：带内内容按相对起始的旋转角摆成转置方向
    # （实测起始竖屏 0→3：竖带内内容顺时针 90°，即旋转方向与 display
    # rotation 相反），顺时针转回 rot*90° 恢复正立；起始横屏时带为横带，
    # 裁 (dh, dw) 居中矩形 + 同一 k 公式同样成立。
    x = max(0, (fw - dh) // 2)
    y = max(0, (fh - dw) // 2)
    w = min(dh, fw)
    h = min(dw, fh)
    return (x, y, w, h, (4 - rot) & 3)


def _rot_bgr(bgr, k):
    if k == 1:
        return cv2.rotate(bgr, cv2.ROTATE_90_COUNTERCLOCKWISE)
    if k == 2:
        return cv2.rotate(bgr, cv2.ROTATE_180)
    if k == 3:
        return cv2.rotate(bgr, cv2.ROTATE_90_CLOCKWISE)
    return bgr


class H264Decoder(object):
    """ffmpeg subprocess backend."""

    def __init__(self, ffmpeg_path=None, max_stderr_lines=40):
        self._ffmpeg = find_ffmpeg(ffmpeg_path)
        self._proc = None
        self._reader = None
        self._stderr_thread = None
        self._proc_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._stop = threading.Event()
        self._w = 0
        self._h = 0
        self._sps = b""
        self._pps = b""
        self._latest = None
        self.latest_mono = 0.0
        self.latest_pts = None
        self.frames_decoded = 0
        self._stderr_tail = collections.deque(maxlen=max_stderr_lines)
        self._display = None

    # -- public API ---------------------------------------------------

    def set_display_info(self, width, height, rotation):
        """0x06 显示信息：显示逻辑宽高 + 旋转角（0/None 清空）。"""
        if width and height and int(width) > 0 and int(height) > 0:
            self._display = (int(width), int(height), int(rotation) & 3)
        else:
            self._display = None

    def set_target_size(self, width, height):
        """ffmpeg 后端不做解码端缩放（无 GUI 时保持全分辨率）。"""

    def snapshot(self):
        """全分辨率快照（ffmpeg 后端本就不缩放）。"""
        with self._frame_lock:
            return self._latest

    def configure(self, width, height, sps, pps):
        width = int(width)
        height = int(height)
        if width <= 0 or height <= 0:
            raise DecodeError("非法视频尺寸 %dx%d" % (width, height))
        with self._proc_lock:
            self._sps = bytes(sps)
            self._pps = bytes(pps)
            if self._proc is not None and self._w == width and self._h == height:
                return
            self._stop_and_join_locked()
            self._w = width
            self._h = height
            with self._frame_lock:
                self._latest = None
                self.latest_pts = None
            self._spawn_locked()

    def feed(self, data, keyframe, pts_ms):
        if not data:
            return
        with self._proc_lock:
            if self._proc is None or self._proc.stdin is None:
                return
            self.latest_pts = int(pts_ms)
            payload = data
            if (keyframe or nal_is_idr(data)) and self._sps and self._pps:
                payload = (_with_start_code(self._sps)
                           + _with_start_code(self._pps) + data)
            try:
                self._proc.stdin.write(payload)
            except (BrokenPipeError, OSError, ValueError) as exc:
                log.error("写入 ffmpeg 失败（解码器可能已退出）: %s；自动重启后端", exc)
                self._stop_and_join_locked()
                if self._w > 0:
                    self._spawn_locked()

    def get_frame(self):
        with self._frame_lock:
            return self._latest

    def reset(self):
        """丢弃解码器内部残留状态并重启后端（跳帧后重新对齐用）。"""
        with self._proc_lock:
            if self._proc is None:
                return
            self._stop_and_join_locked()
            with self._frame_lock:
                self._latest = None
                self.latest_pts = None
            if self._w > 0 and self._h > 0:
                self._spawn_locked()

    def close(self):
        with self._proc_lock:
            self._stop_and_join_locked()

    # -- internals ------------------------------------------------------

    def _spawn_locked(self):
        # NOTE: do NOT add `-fflags nobuffer` here. On a non-seekable stdin
        # pipe ffmpeg discards the packets read during probing and outputs
        # zero frames (reproduced with ffmpeg 9.x). A tiny probesize with
        # analyzeduration=0 keeps first-frame latency low instead.
        # 帧级多线程会在解码器内部缓冲多帧（实测固定多 ~140ms 延迟），
        # 默认单线程；低端机吞吐不足时用环境变量调大。
        threads = (os.environ.get("OHSCRCPY_DECODE_THREADS") or "1").strip()
        cmd = [
            self._ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-flags", "low_delay",
            "-analyzeduration", "0",
            "-probesize", "32",
        ]
        if threads.isdigit() and int(threads) > 0:
            cmd += ["-threads", threads]
        cmd += [
            "-f", "h264",
            "-i", "pipe:0",
            "-f", "rawvideo",
            "-fps_mode", "passthrough",
            "-pix_fmt", "bgr24",
            "pipe:1",
        ]
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._stop.clear()
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                creationflags=creationflags,
            )
        except OSError as exc:
            self._proc = None
            raise DecodeError("启动 ffmpeg 失败: %s (命令: %s)" % (exc, " ".join(cmd)))
        proc = self._proc
        self._reader = threading.Thread(
            target=self._read_loop,
            args=(proc, self._w, self._h),
            name="decoder-reader",
            daemon=True,
        )
        self._reader.start()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr,
            args=(proc,),
            name="decoder-stderr",
            daemon=True,
        )
        self._stderr_thread.start()
        log.info("ffmpeg 解码器已启动: %dx%d (%s)", self._w, self._h, self._ffmpeg)

    def _stop_and_join_locked(self):
        proc = self._proc
        self._proc = None
        self._stop.set()
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.terminate()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
        for thread in (self._reader, self._stderr_thread):
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2)
        self._reader = None
        self._stderr_thread = None
        if self._stderr_tail:
            log.debug("ffmpeg stderr 尾部: %s", " | ".join(self._stderr_tail))

    def _read_loop(self, proc, width, height):
        frame_size = width * height * 3
        buf = bytearray()
        stdout = proc.stdout
        while not self._stop.is_set():
            try:
                chunk = stdout.read(65536)
            except (ValueError, OSError):
                break
            if not chunk:
                break
            buf.extend(chunk)
            while len(buf) >= frame_size:
                # bytearray 切片本身就是一次独立拷贝，np 包装不再复制
                raw = bytearray(buf[:frame_size])
                del buf[:frame_size]
                frame = np.frombuffer(raw, dtype=np.uint8).reshape(
                    (height, width, 3))
                view = _compute_view(width, height, self._display)
                if view is not None:
                    x, y, w, h, k = view
                    frame = _rot_bgr(
                        np.ascontiguousarray(frame[y:y + h, x:x + w]), k)
                with self._frame_lock:
                    self._latest = frame
                    self.frames_decoded += 1
                    self.latest_mono = time.monotonic()

    def _drain_stderr(self, proc):
        stream = proc.stderr
        if stream is None:
            return
        while True:
            try:
                raw = stream.readline()
            except (ValueError, OSError):
                return
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._stderr_tail.append(line)
                log.debug("ffmpeg: %s", line)


class PyAvDecoder(object):
    """PyAV backend (optional). Same interface as H264Decoder."""

    def __init__(self, ffmpeg_path=None):
        try:
            import av  # noqa: F401
        except ImportError:
            raise DecodeError(
                "PyAV 未安装：请执行 pip install av，或改用 --decoder ffmpeg"
            )
        self._av = av
        self._ctx = None
        self._lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._target_lock = threading.Lock()
        self._target_size = None
        self._latest = None
        self._last_frame_ref = None
        self.latest_mono = 0.0
        self.latest_pts = None
        self.frames_decoded = 0
        self._sps = b""
        self._pps = b""
        self._w = 0
        self._h = 0
        self._err_reported = False
        self._display = None

    def set_display_info(self, width, height, rotation):
        """0x06 显示信息：显示逻辑宽高 + 旋转角（0/None 清空）。"""
        if width and height and int(width) > 0 and int(height) > 0:
            self._display = (int(width), int(height), int(rotation) & 3)
        else:
            self._display = None

    def set_target_size(self, width, height):
        """GUI 显示尺寸；None/0 表示保持全分辨率。"""
        target = None
        if width and height and int(width) > 1 and int(height) > 1:
            target = (int(width), int(height))
        with self._target_lock:
            self._target_size = target

    def snapshot(self):
        """全分辨率快照：对最近一帧 AVFrame 现场转 bgr24（F12 截图用）。"""
        with self._frame_lock:
            ref = self._last_frame_ref
            disp = self._display
        if ref is None:
            return None
        try:
            bgr = ref.to_ndarray(format="bgr24")
        except Exception as exc:  # noqa: BLE001 - snapshot must not crash GUI
            log.warning("截图快照失败: %s", exc)
            return None
        view = _compute_view(ref.width, ref.height, disp)
        if view is not None:
            x, y, w, h, k = view
            bgr = _rot_bgr(np.ascontiguousarray(bgr[y:y + h, x:x + w]), k)
        return bgr

    def configure(self, width, height, sps, pps):
        with self._lock:
            self._sps = bytes(sps)
            self._pps = bytes(pps)
            self._w = int(width)
            self._h = int(height)
            self._ctx = self._new_context()
            with self._frame_lock:
                self._latest = None
                self._last_frame_ref = None
                self.latest_pts = None

    def _new_context(self):
        ctx = self._av.CodecContext.create("h264", "r")
        try:
            ctx.thread_count = 1
        except (AttributeError, ValueError):
            pass
        return ctx

    def reset(self):
        """重新创建解码上下文并丢弃残留帧（跳帧后重新对齐用）。"""
        with self._lock:
            if self._ctx is None:
                return
            self._ctx = self._new_context()
            self._err_reported = False
            with self._frame_lock:
                self._latest = None
                self._last_frame_ref = None
                self.latest_pts = None

    def feed(self, data, keyframe, pts_ms):
        if not data:
            return
        with self._lock:
            if self._ctx is None:
                return
            payload = data
            if (keyframe or nal_is_idr(data)) and self._sps and self._pps:
                payload = (_with_start_code(self._sps)
                           + _with_start_code(self._pps) + data)
            pkt = self._av.Packet(bytes(payload))
            pkt.pts = int(pts_ms)
            pkt.time_base = fractions.Fraction(1, 1000)
            try:
                frames = self._ctx.decode(pkt)
            except Exception as exc:  # av.error.* vary by version
                if not self._err_reported:
                    log.error("PyAV 解码失败（后续同类错误不再打印）: %s", exc)
                    self._err_reported = True
                return
            for frame in frames:
                try:
                    with self._target_lock:
                        target = self._target_size
                        disp = self._display
                    # 保持最近一帧 AVFrame 引用：引用计数独立于 CodecContext，
                    # close() 后仍有效，F12 截图时再转全分辨率。
                    image = self._to_bgr(frame, target, disp)
                except Exception as exc:  # noqa: BLE001 - keep decoding
                    if not self._err_reported:
                        log.error("PyAV 帧转换失败（后续同类错误不再打印）: %s", exc)
                        self._err_reported = True
                    continue
                with self._frame_lock:
                    self._latest = image
                    self._last_frame_ref = frame
                    self.latest_pts = int(pts_ms)
                    self.frames_decoded += 1
                    self.latest_mono = time.monotonic()

    def _to_bgr(self, frame, target, disp):
        view = _compute_view(frame.width, frame.height, disp)
        if view is None:
            if target is not None and (frame.width, frame.height) != target:
                down = (target[0] < frame.width or target[1] < frame.height)
                return frame.reformat(
                    width=target[0], height=target[1], format="bgr24",
                    interpolation="AREA" if down else "BILINEAR",
                ).to_ndarray()
            return frame.to_ndarray(format="bgr24")
        x, y, w, h, k = view
        if frame.format.name == "yuv420p":
            fast = self._fast_scale_band(frame, (x, y, w, h, k), target)
            if fast is not None:
                return fast
            cropped = self._yuv_crop_rotate(frame, x, y, w, h, k)
            if target is not None and (cropped.width, cropped.height) != target:
                # 实测 1260x2720→340x734：LANCZOS 38ms/帧（26fps）低于设备
                # 产出会积压出秒级延迟；AREA 7ms/帧且清晰度接近 LANCZOS。
                down = (target[0] < cropped.width
                        or target[1] < cropped.height)
                return cropped.reformat(
                    width=target[0], height=target[1], format="bgr24",
                    interpolation="AREA" if down else "BILINEAR",
                ).to_ndarray()
            return cropped.to_ndarray(format="bgr24")
        # 非 yuv420p 回退：整帧转 bgr 后裁剪旋转缩放
        bgr = frame.to_ndarray(format="bgr24")
        bgr = _rot_bgr(np.ascontiguousarray(bgr[y:y + h, x:x + w]), k)
        if target is not None and (bgr.shape[1], bgr.shape[0]) != target:
            down = (target[0] < bgr.shape[1] or target[1] < bgr.shape[0])
            bgr = cv2.resize(
                bgr, (target[0], target[1]),
                interpolation=cv2.INTER_AREA if down else cv2.INTER_LINEAR)
        return bgr

    def _yuv_crop_rotate(self, frame, x, y, w, h, k):
        """在 yuv420p 平面层裁出内容区域并转正（对齐到偶数像素）。"""
        x &= ~1
        y &= ~1
        w &= ~1
        h &= ~1

        def plane_view(plane):
            return np.frombuffer(
                memoryview(plane), dtype=np.uint8
            ).reshape(plane.height, plane.line_size)[:, :plane.width]

        def cut(plane, sx, sy, sw, sh):
            sub = np.ascontiguousarray(plane_view(plane)[sy:sy + sh, sx:sx + sw])
            return _rot_bgr(sub, k)

        y2 = cut(frame.planes[0], x, y, w, h)
        u2 = cut(frame.planes[1], x // 2, y // 2, w // 2, h // 2)
        v2 = cut(frame.planes[2], x // 2, y // 2, w // 2, h // 2)
        oh, ow = y2.shape
        arr = np.empty((oh * 3 // 2, ow), dtype=np.uint8)
        arr[:oh] = y2
        arr[oh:oh + oh // 4] = u2.reshape(-1, ow)
        arr[oh + oh // 4:] = v2.reshape(-1, ow)
        return self._av.VideoFrame.from_ndarray(arr, format="yuv420p")

    def _fast_scale_band(self, frame, view, target):
        """整幅 AREA 缩到显示尺度后再取显示带并旋转。

        全分辨率 YUV 裁剪/旋转要多份整帧拷贝（横屏 rot3 2720² 实测 ~19ms/帧），
        直播 57~60fps 时接收线程吞吐掉到 ~40fps 导致积压跳帧；改成先缩放后，
        只在 ≤1MB 的小 BGR 上取带/旋转（实测 ~2.5ms）。仅在缩小且整幅缩放
        结果不超过源像素一半时启用，放大或接近原尺寸仍走原路径。
        """
        if target is None:
            return None
        tw, th = int(target[0]), int(target[1])
        x, y, w, h, k = view
        fw, fh = frame.width, frame.height
        s = max(tw, th) / float(max(w, h))
        if s >= 1.0:
            return None
        out_w = max(2, int(round(fw * s))) & ~1
        out_h = max(2, int(round(fh * s))) & ~1
        if out_w * out_h * 2 > fw * fh:
            return None
        small = frame.reformat(
            width=out_w, height=out_h, format="bgr24",
            interpolation="AREA",
        ).to_ndarray()
        sx = int(round(x * out_w / float(fw)))
        sy = int(round(y * out_h / float(fh)))
        sw = max(1, int(round(w * out_w / float(fw))))
        sh = max(1, int(round(h * out_h / float(fh))))
        band = np.ascontiguousarray(small[sy:sy + sh, sx:sx + sw])
        if k:
            band = _rot_bgr(band, k)
        if (band.shape[1], band.shape[0]) != (tw, th):
            down = tw < band.shape[1] or th < band.shape[0]
            band = cv2.resize(
                band, (tw, th),
                interpolation=cv2.INTER_AREA if down else cv2.INTER_LINEAR)
        return band

    def get_frame(self):
        with self._frame_lock:
            return self._latest

    def close(self):
        with self._lock:
            self._ctx = None


def create_decoder(kind="auto", ffmpeg_path=None):
    if kind in (None, "", "auto"):
        try:
            log.info("使用 PyAV 解码后端（in-process 直解）")
            return PyAvDecoder(ffmpeg_path)
        except DecodeError as exc:
            log.warning("PyAV 不可用，回退 ffmpeg 子进程解码: %s", exc)
            kind = "ffmpeg"
    if kind == "pyav":
        log.info("使用 PyAV 解码后端")
        return PyAvDecoder(ffmpeg_path)
    log.info("使用 ffmpeg 子进程解码后端")
    return H264Decoder(ffmpeg_path)
