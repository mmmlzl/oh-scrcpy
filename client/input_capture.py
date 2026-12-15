"""Keyboard/mouse capture via pynput, forwarded as 0x10 control packets.

Mouse: left button down/up = touch down/up, motion while pressed =
touch move. Coordinates are normalized against the OpenCV window rect
(0..1); events outside the window are ignored.

Keyboard: physical keys map to Linux evdev codes sent as
0x100 + evdev_code. F1..F5 are reserved for device special keys
(BACK/HOME/POWER/VOLUME_UP/VOLUME_DOWN), media volume keys are mapped
to the same logical keys. Key auto-repeat is suppressed.
"""

import logging
import threading

import protocol

try:
    from pynput import keyboard, mouse
except Exception as _exc:  # noqa: BLE001 - headless import must not crash
    keyboard = None
    mouse = None
    _PYNPUT_ERROR = _exc
else:
    _PYNPUT_ERROR = None

log = logging.getLogger("ohscrcpy.input")

_CHAR_TO_EVDEV = {
    "a": 30, "b": 48, "c": 46, "d": 32, "e": 18, "f": 33, "g": 34,
    "h": 35, "i": 23, "j": 36, "k": 37, "l": 38, "m": 50, "n": 49,
    "o": 24, "p": 25, "q": 16, "r": 19, "s": 31, "t": 20, "u": 22,
    "v": 47, "w": 17, "x": 45, "y": 21, "z": 44,
    "1": 2, "2": 3, "3": 4, "4": 5, "5": 6,
    "6": 7, "7": 8, "8": 9, "9": 10, "0": 11,
    "-": 12, "=": 13, "[": 26, "]": 27, "\\": 43, ";": 39,
    "'": 40, "`": 41, ",": 51, ".": 52, "/": 53,
}

_NAMED_TO_EVDEV = {
    "esc": 1, "tab": 15, "space": 57, "enter": 28, "backspace": 14,
    "delete": 111, "insert": 110, "home": 102, "end": 107,
    "page_up": 104, "page_down": 109, "caps_lock": 58,
    "up": 103, "down": 108, "left": 105, "right": 106,
    "shift": 42, "shift_l": 42, "shift_r": 54,
    "ctrl": 29, "ctrl_l": 29, "ctrl_r": 97,
    "alt": 56, "alt_l": 56, "alt_r": 100,
    "cmd": 125, "cmd_l": 125, "cmd_r": 126,
    "f6": 64, "f7": 65, "f8": 66, "f9": 67, "f10": 68,
    "f11": 87, "f12": 88,
}

_NAMED_TO_LOGICAL = {
    "f1": protocol.KEY_BACK,
    "f2": protocol.KEY_HOME,
    "f3": protocol.KEY_POWER,
    "f4": protocol.KEY_VOLUME_UP,
    "f5": protocol.KEY_VOLUME_DOWN,
    "media_volume_up": protocol.KEY_VOLUME_UP,
    "media_volume_down": protocol.KEY_VOLUME_DOWN,
}


class InputCapture(object):
    def __init__(self, send_control, rect_provider, enabled=True):
        self._send = send_control          # callable(bytes) -> bool
        self._rect_provider = rect_provider  # callable() -> (x,y,w,h) or None
        self.enabled = enabled
        self._started = False
        self._pressed = False
        self._last_norm = (0.5, 0.5)
        self._down_keys = set()
        self._mouse_listener = None
        self._kb_listener = None
        self._warned = set()

    # -- lifecycle -----------------------------------------------------

    def start(self):
        if not self.enabled or self._started:
            return
        if keyboard is None or mouse is None:
            log.error("pynput 不可用，键鼠捕获已禁用: %s", _PYNPUT_ERROR)
            return
        try:
            self._mouse_listener = mouse.Listener(
                on_move=self._on_move,
                on_click=self._on_click,
                on_scroll=self._on_scroll,
            )
            self._mouse_listener.start()
            self._kb_listener = keyboard.Listener(
                on_press=self._on_press,
                on_release=self._on_release,
            )
            self._kb_listener.start()
            self._started = True
            log.info(
                "键鼠捕获已启动（F1=BACK F2=HOME F3=POWER F4=VOL+ F5=VOL-）"
            )
        except Exception as exc:  # noqa: BLE001 - OS hooks can fail
            log.error("启动键鼠捕获失败（可能需要系统辅助功能权限）: %s", exc)

    def stop(self):
        if not self._started:
            return
        # Release anything still held so the device does not get stuck keys.
        try:
            if self._pressed:
                self._send(
                    protocol.Protocol.control_touch(
                        protocol.CMD_TOUCH_UP, *self._last_norm
                    )
                )
                self._pressed = False
            for code in list(self._down_keys):
                self._send(
                    protocol.Protocol.control_key(protocol.CMD_KEY_UP, code)
                )
            self._down_keys.clear()
        except Exception:  # noqa: BLE001
            pass
        for listener in (self._mouse_listener, self._kb_listener):
            try:
                if listener is not None:
                    listener.stop()
            except Exception:  # noqa: BLE001
                pass
        self._mouse_listener = None
        self._kb_listener = None
        self._started = False

    # -- geometry --------------------------------------------------------

    def _norm(self, x, y):
        if self._rect_provider is None:
            return None
        rect = self._rect_provider()
        if not rect:
            # Window not created yet; normal at startup / before first frame.
            return None
        rx, ry, rw, rh = rect
        if rw <= 0 or rh <= 0:
            self._warn_once(
                "window_rect",
                "显示窗口坐标为无效值（cv2.getWindowImageRect 返回 0），"
                "鼠标事件将不会被转发；键盘不受影响",
            )
            return None
        nx = (x - rx) / float(rw)
        ny = (y - ry) / float(rh)
        if nx < 0.0 or nx > 1.0 or ny < 0.0 or ny > 1.0:
            return None
        return nx, ny

    # -- mouse -------------------------------------------------------------

    def _on_move(self, x, y):
        if not self._pressed:
            return
        norm = self._norm(x, y)
        if norm is None:
            return
        self._last_norm = norm
        self._send(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_MOVE, *norm)
        )

    def _on_click(self, x, y, button, pressed):
        if button != mouse.Button.left:
            return
        if pressed:
            norm = self._norm(x, y)
            if norm is None:
                return
            self._pressed = True
            self._last_norm = norm
            self._send(
                protocol.Protocol.control_touch(protocol.CMD_TOUCH_DOWN, *norm)
            )
        else:
            if not self._pressed:
                return
            self._pressed = False
            norm = self._norm(x, y) or self._last_norm
            self._send(
                protocol.Protocol.control_touch(protocol.CMD_TOUCH_UP, *norm)
            )

    def _on_scroll(self, x, y, dx, dy):
        self._warn_once("scroll", "滚轮事件未映射为控制指令，已忽略")

    # -- keyboard -----------------------------------------------------------

    def _translate(self, key):
        if isinstance(key, keyboard.KeyCode):
            char = key.char
            if not char:
                return None
            code = _CHAR_TO_EVDEV.get(char.lower())
            if code is None:
                self._warn_once(
                    "char:%r" % char, "未映射的字符键: %r，已忽略" % char
                )
                return None
            return protocol.KEY_PASSTHROUGH_BASE + code
        name = getattr(key, "name", None)
        if name is None:
            return None
        if name in _NAMED_TO_LOGICAL:
            return _NAMED_TO_LOGICAL[name]
        code = _NAMED_TO_EVDEV.get(name)
        if code is None:
            self._warn_once("key:%s" % name, "未映射的按键: %s，已忽略" % name)
            return None
        return protocol.KEY_PASSTHROUGH_BASE + code

    def _on_press(self, key):
        code = self._translate(key)
        if code is None:
            return
        if code in self._down_keys:
            return  # suppress OS auto-repeat; device side would repeat anyway
        self._down_keys.add(code)
        self._send(protocol.Protocol.control_key(protocol.CMD_KEY_DOWN, code))

    def _on_release(self, key):
        code = self._translate(key)
        if code is None:
            return
        if code not in self._down_keys:
            return
        self._down_keys.discard(code)
        self._send(protocol.Protocol.control_key(protocol.CMD_KEY_UP, code))

    def _warn_once(self, tag, message):
        if tag in self._warned:
            return
        self._warned.add(tag)
        log.warning(message)
