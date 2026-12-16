"""HAP-mode input injection: uitest daemon RPC first, one-shot hdc fallback.

In HAP mode the device-side server ignores 0x10 control packets
(ignore_control), so these frames are turned into uitest gestures on the PC.
A single worker owns gesture folding, text batching and the bounded queue so
each gesture is dispatched through exactly one transport:

* RPC over the uitest daemon's 8012 socket (input_rpc.RpcService), or
* one-shot ``hdc shell uitest uiInput ...`` when RPC is not ready or failed
  before the action was sent.

``Driver.inputText`` was verified on the target, but it costs per character
(3 chars ~0.8s, 6 chars ~0.98s) versus one-shot ``text`` (~0.61s / ~0.78s),
so text batches stay on one-shot. Swipe speeds are clamped from the actual
press duration and passed to both transports.

Mouse-wheel scrolling (``send_scroll``) is buffered/coalesced and dispatched
through the same swipe transports with a fixed speed.
"""

import logging
import math
import queue
import struct
import threading
import time

import check_device
import protocol
from input_rpc import RpcService, RpcStatus

try:
    from input_capture import _CHAR_TO_EVDEV
except Exception:  # noqa: BLE001 - pynput-less environments
    _CHAR_TO_EVDEV = {}

log = logging.getLogger("ohscrcpy.input_hdc")

_TOUCH = struct.Struct(">Bff")
_KEY = struct.Struct(">BI")

# 逻辑键 -> (one-shot keyEvent 参数, RPC OH KeyCode；None 表示只走 one-shot)
# Power 会锁屏，默认不通过 RPC 触发。
_LOGICAL_KEYS = {
    protocol.KEY_BACK: ("Back", 2),
    protocol.KEY_HOME: ("Home", 1),
    protocol.KEY_POWER: ("Power", None),
    protocol.KEY_VOLUME_UP: ("16", 16),
    protocol.KEY_VOLUME_DOWN: ("17", 17),
}

_EVDEV_SHIFT_L = 42
_EVDEV_SHIFT_R = 54

# evdev 特殊键 -> (one-shot 参数, RPC OH KeyCode)
# 数值对照 @ohos.multimodalInput.keyCode；DEL=2055 是退格，FORWARD_DEL=2071 是删除。
_EVDEV_SPECIAL = {
    28: ("2054", 2054),   # ENTER
    14: ("2055", 2055),   # DEL（退格）
    111: ("2071", 2071),  # FORWARD_DEL（删除）
    15: ("2049", 2049),   # TAB
    1: ("2070", 2070),    # ESC
    103: ("2012", 2012),  # DPAD_UP
    108: ("2013", 2013),  # DPAD_DOWN
    105: ("2014", 2014),  # DPAD_LEFT
    106: ("2015", 2015),  # DPAD_RIGHT
}

_EVDEV_TO_CHAR = {code: ch for ch, code in _CHAR_TO_EVDEV.items()}
_EVDEV_TO_CHAR.setdefault(57, " ")  # space（input_capture 里在命名键表）

_SWIPE_SPEED_MIN = 600
_SWIPE_SPEED_MAX = 20000

_SCROLL_SPEED = 800         # 滚轮手势速度 px/s（uitest 合法 200~40000）
_SCROLL_CHUNK_FRAC = 0.12   # 累计约 2 格立即发一次手势
_SCROLL_IDLE_FLUSH = 0.04   # 停止滚动 40ms 后发
_SCROLL_MAX_FRAC = 0.35     # 单次手势位移上限（屏幕对应方向占比）
_SCROLL_MARGIN_FRAC = 0.01  # 起终点离屏幕边缘的最小留白
_WHEEL_PAGE_BIAS_FRAC = 0.012  # 竖向滚轮附带横移（屏幕短边占比，约 15px@1260）


def scroll_segment(center, travel):
    """滚轮手势的滑动段：以 center 为中心、位移 travel（归一化，正 = 向 + 轴）。

    返回 (start, end)；整段限制在屏幕 [1%, 99%] 内（靠边时整体平移，不截断）。
    """
    length = min(abs(float(travel)), _SCROLL_MAX_FRAC)
    pad = _SCROLL_MARGIN_FRAC
    if travel >= 0.0:
        start = center - length / 2.0
        end = center + length / 2.0
        if start < pad:
            start, end = pad, pad + length
        if end > 1.0 - pad:
            start, end = 1.0 - pad - length, 1.0 - pad
    else:
        start = center + length / 2.0
        end = center - length / 2.0
        if start > 1.0 - pad:
            start, end = 1.0 - pad, 1.0 - pad - length
        if end < pad:
            start, end = pad + length, pad
    return start, end


def wheel_page_bias(tx, ty, width=0, height=0):
    """竖向滚轮附带少量同向横移：上滚(+ty)→指尖略向右，下滚→略向左。

    阅读类 App（Legado 等）左右翻页只按 X 位移判方向（右移=上一页，
    否则下一页）；纯竖向 dx=0 会上下滚都判下一页。横移远小于触控阈值，
    普通列表仍按竖向滚动。横屏按短边折算，保持约 15px。
    """
    if ty == 0.0:
        return tx, ty
    bias = _WHEEL_PAGE_BIAS_FRAC
    if width > 0 and height > 0 and width > height:
        bias *= float(height) / float(width)
    return tx + (bias if ty > 0.0 else -bias), ty


def _swipe_speed(distance, duration):
    raw = distance / max(duration, 0.01)
    return int(max(_SWIPE_SPEED_MIN, min(raw, _SWIPE_SPEED_MAX)))


class HdcInput(object):
    """Drop-in sink for 0x10 control packets (RPC-first, one-shot fallback)."""

    def __init__(self, hdc=None, serial=None, queue_size=32):
        self._hdc = hdc
        self._serial = serial
        self._w = 0
        self._h = 0
        self._q = queue.Queue(maxsize=queue_size)
        self._closed = False
        self._cancel = threading.Event()
        self._warned = set()

        self._down_t = 0.0
        self._p0 = (0, 0)
        self._p_last = (0, 0)
        self._moved = False

        self._shift_down = 0
        self._text_buf = []
        self._text_last_t = 0.0
        self._scroll_lock = threading.Lock()
        self._scroll_buf = None  # [指针 x, y(px), 累计 tx, 累计 ty, 时间戳]

        self._rpc = RpcService(self._hdc, self._serial)
        self._worker = threading.Thread(
            target=self._worker_loop, name="hdc-input", daemon=True)
        self._worker.start()
        self._flusher = threading.Thread(
            target=self._flush_loop, name="hdc-input-flush", daemon=True)
        self._flusher.start()
        self._rpc.start()

    # -- public API ------------------------------------------------------

    @property
    def backend_name(self):
        return "uitest-rpc" if self._rpc.ready else "hdc/uitest"

    def set_screen(self, width, height):
        try:
            self._w = int(width)
            self._h = int(height)
        except (TypeError, ValueError):
            pass

    @property
    def serial(self):
        return self._serial

    def send_frame(self, data):
        """Accept one wire packet (as produced by protocol.Protocol.*)."""
        try:
            packets, _rest = protocol.Protocol.unpack(bytes(data))
        except protocol.ProtocolError:
            return False
        for pkt in packets:
            if pkt.type == protocol.PKT_CONTROL:
                self._handle(pkt.payload)
        return True

    def send_scroll(self, nx, ny, tx, ty):
        """投屏窗滚轮 → 归一化手指位移（GUI 线程调用）；缓冲合并后由 flush 线程派发。"""
        if self._closed or (tx == 0.0 and ty == 0.0):
            return
        px = self._to_px(nx, ny)
        if px is None:
            return
        with self._scroll_lock:
            if self._closed:
                return
            buf = self._scroll_buf
            if buf is None:
                buf = [px[0], px[1], 0.0, 0.0, 0.0]
                self._scroll_buf = buf
            buf[0], buf[1] = px
            buf[2] += float(tx)
            buf[3] += float(ty)
            buf[4] = time.monotonic()

    def close(self):
        # 停止/退出时丢弃待发输入，并取消在途 one-shot，避免关停后仍落地手势
        self._closed = True
        self._cancel.set()
        self._text_buf = []
        with self._scroll_lock:
            self._scroll_buf = None
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        try:
            self._q.put_nowait(None)
        except queue.Full:
            pass
        self._worker.join(timeout=1.2)
        self._rpc.close()
        if self._worker.is_alive():
            self._worker.join(timeout=12.0)
        if self._worker.is_alive():
            log.warning("输入 worker 未在关闭时结束，仍有一次 one-shot 在途")

    # -- packet handling (caller thread) ---------------------------------

    def _handle(self, payload):
        if not payload:
            return
        cmd = payload[0]
        if cmd in (protocol.CMD_TOUCH_DOWN, protocol.CMD_TOUCH_MOVE,
                   protocol.CMD_TOUCH_UP):
            if len(payload) < _TOUCH.size:
                return
            _c, nx, ny = _TOUCH.unpack(payload[:_TOUCH.size])
            self._on_touch(cmd, nx, ny)
        elif cmd in (protocol.CMD_KEY_DOWN, protocol.CMD_KEY_UP):
            if len(payload) < _KEY.size:
                return
            _c, code = _KEY.unpack(payload[:_KEY.size])
            self._on_key(cmd == protocol.CMD_KEY_DOWN, code)

    def _to_px(self, nx, ny):
        if self._w <= 0 or self._h <= 0:
            self._warn_once("screen",
                            "屏幕尺寸未知（未收到 0x02），触摸事件暂不注入")
            return None
        x = int(round(min(max(nx, 0.0), 1.0) * (self._w - 1)))
        y = int(round(min(max(ny, 0.0), 1.0) * (self._h - 1)))
        return x, y

    def _on_touch(self, cmd, nx, ny):
        px = self._to_px(nx, ny)
        now = time.monotonic()
        if px is None:
            self._down_t = 0.0
            return
        if cmd == protocol.CMD_TOUCH_DOWN:
            self._flush_scroll(force=True)  # 先滚后点保持顺序
            self._down_t = now
            self._p0 = px
            self._p_last = px
            self._moved = False
            return
        if cmd == protocol.CMD_TOUCH_MOVE:
            self._p_last = px
            tol = max(8, int(0.02 * max(self._w, self._h)))
            if (abs(px[0] - self._p0[0]) > tol or
                    abs(px[1] - self._p0[1]) > tol):
                self._moved = True
            return
        # TOUCH_UP
        if self._down_t <= 0.0:
            return
        self._p_last = px
        self._flush_text()
        dt = max(now - self._down_t, 0.0)
        self._down_t = 0.0
        fx, fy = self._p0
        tx, ty = px
        tol = max(8, int(0.02 * max(self._w, self._h)))
        moved = (self._moved or abs(tx - fx) > tol or abs(ty - fy) > tol)
        if not moved:
            if dt < 0.3:
                self._enqueue(("tap", tx, ty))
            else:
                self._enqueue(("long", tx, ty))
            return
        if fx == tx and fy == ty:
            return
        distance = math.hypot(tx - fx, ty - fy)
        speed = _swipe_speed(distance, dt)
        self._enqueue(("swipe", fx, fy, tx, ty, speed, dt >= 0.6))

    def _on_key(self, down, code):
        if code in _LOGICAL_KEYS:
            if down:
                self._flush_text()
                arg, rpc_code = _LOGICAL_KEYS[code]
                self._enqueue(("key", arg, rpc_code))
            return
        if code < protocol.KEY_PASSTHROUGH_BASE:
            self._warn_once("key:%d" % code, "未知逻辑键 %d，已忽略" % code)
            return
        ev = code - protocol.KEY_PASSTHROUGH_BASE
        if ev in (_EVDEV_SHIFT_L, _EVDEV_SHIFT_R):
            if down:
                self._shift_down += 1
            else:
                self._shift_down = max(0, self._shift_down - 1)
            return
        if ev in _EVDEV_SPECIAL:
            if down:
                self._flush_text()
                arg, rpc_code = _EVDEV_SPECIAL[ev]
                self._enqueue(("key", arg, rpc_code))
            return
        ch = _EVDEV_TO_CHAR.get(ev)
        if ch is None:
            self._warn_once("evdev:%d" % ev, "未映射的按键 evdev=%d，已忽略" % ev)
            return
        if not down:
            return
        if self._shift_down > 0 and ch.isalpha():
            ch = ch.upper()
        self._text_buf.append(ch)
        self._text_last_t = time.monotonic()

    # -- command queue ----------------------------------------------------

    def _flush_text(self):
        if not self._text_buf:
            return
        text = "".join(self._text_buf)
        self._text_buf = []
        if text:
            self._enqueue(("text", text))

    def _enqueue(self, item):
        if self._closed:
            return
        try:
            self._q.put_nowait(item)
        except queue.Full:
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            try:
                self._q.put_nowait(item)
            except queue.Full:
                pass

    def _worker_loop(self):
        while True:
            item = self._q.get()
            if item is None:
                return
            if self._closed:
                continue
            try:
                self._execute(item)
            except Exception as exc:  # noqa: BLE001 - never kill the input thread
                self._warn_once("exc:" + item[0],
                                "uitest 注入异常（已隔离）: %s" % exc)

    # -- transport dispatch -----------------------------------------------

    @staticmethod
    def _rpc_command(item):
        kind = item[0]
        if kind == "tap":
            return "Driver.click", [item[1], item[2]], 3.0
        if kind == "long":
            return "Driver.longClick", [item[1], item[2]], 4.0
        if kind == "swipe":
            _k, fx, fy, tx, ty, speed, _slow = item
            distance = math.hypot(tx - fx, ty - fy)
            timeout = max(4.0, distance / max(speed, 1) + 3.0)
            return "Driver.swipe", [fx, fy, tx, ty, speed], timeout
        if kind == "key" and item[2] is not None:
            return "Driver.triggerKey", [item[2]], 3.0
        return None

    @staticmethod
    def _oneshot_args(item):
        kind = item[0]
        if kind == "tap":
            return ["click", str(item[1]), str(item[2])]
        if kind == "long":
            return ["longClick", str(item[1]), str(item[2])]
        if kind == "swipe":
            _k, fx, fy, tx, ty, speed, slow = item
            sub = "drag" if slow else "swipe"
            return [sub, str(fx), str(fy), str(tx), str(ty), str(speed)]
        if kind == "key":
            return ["keyEvent", item[1]]
        if kind == "text":
            return ["text", item[1]]
        return None

    def _execute(self, item):
        with self._rpc.guard():
            rpc_cmd = self._rpc_command(item)
            if rpc_cmd is not None:
                api, args, timeout = rpc_cmd
                reply = self._rpc.execute(api, args, timeout=timeout)
                if reply.status == RpcStatus.OK:
                    return
                if reply.status == RpcStatus.UNKNOWN:
                    # 动作已写入 RPC 连接后才断，可能已经生效，绝不重放。
                    return
                if reply.status == RpcStatus.REJECTED:
                    self._warn_once("rpc:" + api,
                                    "uitest RPC %s 被拒绝，本次动作丢弃: %s"
                                    % (api, reply.error))
                    return
                if self._closed:
                    return
                # NOT_READY / UNAVAILABLE：动作尚未经 RPC 发送，本次走 one-shot。
            args = self._oneshot_args(item)
            if args is None:
                return
            self._run_oneshot(args)

    def _run_oneshot(self, args):
        sub = args[0]
        timeout = 8.0
        if sub == "drag":
            timeout = 10.0
        rc, out = check_device.run(
            ["shell", "uitest", "uiInput"] + args,
            hdc=self._hdc, serial=self._serial, timeout=timeout,
            cancel=self._cancel,
        )
        if rc != 0 and not self._closed:
            self._warn_once("cmd:" + sub,
                            "uitest %s 失败 rc=%s: %s"
                            % (sub, rc, (out or "").strip()[:200]))

    def _flush_loop(self):
        while not self._closed:
            time.sleep(0.05)
            if (self._text_buf and
                    time.monotonic() - self._text_last_t > 0.15):
                self._flush_text()
            self._flush_scroll()

    def _flush_scroll(self, force=False):
        """把缓冲的滚轮位移合并成一次 swipe（速度固定，复用现有派发）。"""
        now = time.monotonic()
        with self._scroll_lock:
            buf = self._scroll_buf
            if buf is None:
                return
            due = (force
                   or max(abs(buf[2]), abs(buf[3])) >= _SCROLL_CHUNK_FRAC
                   or now - buf[4] >= _SCROLL_IDLE_FLUSH)
            if not due:
                return
            self._scroll_buf = None
        w, h = self._w, self._h
        if w <= 1 or h <= 1:
            return
        tx_travel, ty_travel = wheel_page_bias(buf[2], buf[3], w, h)
        sx1, sx2 = scroll_segment(buf[0] / float(w - 1), tx_travel)
        sy1, sy2 = scroll_segment(buf[1] / float(h - 1), ty_travel)
        if abs(sx2 - sx1) < 1e-4 and abs(sy2 - sy1) < 1e-4:
            return
        fx = int(round(sx1 * (w - 1)))
        fy = int(round(sy1 * (h - 1)))
        tx = int(round(sx2 * (w - 1)))
        ty = int(round(sy2 * (h - 1)))
        if fx == tx and fy == ty:
            return
        if fy == ty:
            direction = "向右" if tx > fx else "向左"
        else:
            direction = "向下" if ty > fy else "向上"
        log.info("滚轮手势: 手指%s (%d,%d)->(%d,%d) speed=%d",
                 direction, fx, fy, tx, ty, _SCROLL_SPEED)
        self._enqueue(("swipe", fx, fy, tx, ty, _SCROLL_SPEED, False))

    def _warn_once(self, tag, message):
        if tag in self._warned:
            return
        self._warned.add(tag)
        log.warning(message)
