"""全局鼠标侧键监听（Windows low-level mouse hook）。

XBUTTON1/XBUTTON2 按下时回调 on_side_button(button)，不拦截事件
（其它应用照常收到侧键后退/前进）。
可选滚轮拦截：wheel_filter(x, y) 返回 (hwnd, swallow)——非 0 hwnd 即回调
wheel_callback(x, y, horizontal, delta) 把滚轮注入设备；swallow 为 True 时
吞掉这次 WM_MOUSEWHEEL/WM_MOUSEHWHEEL（其它窗口不滚），False 时放行
（设备与当前窗口同步滚）。返回 0 表示完全放行。供「投屏时滚轮同步可控」使用。
非 Windows 平台启动即失败返回 False。
"""

import ctypes
import ctypes.wintypes
import logging
import sys
import threading

log = logging.getLogger("ohscrcpy.mouse_hook")

WH_MOUSE_LL = 14
WM_QUIT = 0x0012
WM_XBUTTONDOWN = 0x020B
WM_MOUSEWHEEL = 0x020A
WM_MOUSEHWHEEL = 0x020E


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", _POINT),
        ("mouseData", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


_HOOKPROC = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, ctypes.c_int, ctypes.c_size_t, ctypes.c_size_t)


def get_window_rect(hwnd):
    """Win32 GetWindowRect（物理像素、虚拟桌面坐标）；失败返回 None。"""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_RECT)]
        user32.GetWindowRect.restype = ctypes.c_int
        rect = _RECT()
        if not user32.GetWindowRect(
                ctypes.c_void_p(int(hwnd)), ctypes.byref(rect)):
            return None
        return (rect.left, rect.top, rect.right, rect.bottom)
    except Exception:  # noqa: BLE001
        return None


def _signed_high_word(value):
    raw = (value >> 16) & 0xFFFF
    return raw - 0x10000 if raw >= 0x8000 else raw


class MouseSideButtonWatcher(object):
    def __init__(self, callback, wheel_filter=None, wheel_callback=None):
        self._callback = callback
        self._wheel_filter = wheel_filter
        self._wheel_callback = wheel_callback
        self._thread = None
        self._thread_id = None
        self._ready = threading.Event()
        self._hook_ok = False

    def start(self):
        if sys.platform != "win32":
            return False
        self._thread = threading.Thread(
            target=self._run, name="mouse-side-hook", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self._hook_ok

    def stop(self):
        if self._thread_id:
            try:
                ctypes.windll.user32.PostThreadMessageW(
                    self._thread_id, WM_QUIT, 0, 0)
            except OSError:
                pass

    def _run(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [
            ctypes.c_int, _HOOKPROC, ctypes.c_void_p, ctypes.c_uint32]
        user32.CallNextHookEx.restype = ctypes.c_ssize_t
        user32.CallNextHookEx.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_size_t, ctypes.c_size_t]
        user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
        self._thread_id = kernel32.GetCurrentThreadId()

        def proc(n_code, w_param, l_param):
            if n_code >= 0:
                if w_param == WM_XBUTTONDOWN:
                    try:
                        info = ctypes.cast(
                            l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                        button = (info.mouseData >> 16) & 0xFFFF
                        if button in (1, 2):
                            self._callback(button)
                    except Exception:  # noqa: BLE001 - hook must never raise
                        log.exception("侧键回调异常")
                elif (self._wheel_filter is not None
                      and w_param in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL)):
                    try:
                        info = ctypes.cast(
                            l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                        delta = _signed_high_word(info.mouseData)
                        if delta:
                            x, y = info.pt.x, info.pt.y
                            verdict = self._wheel_filter(x, y)
                            if verdict:
                                hwnd, swallow = verdict
                                if hwnd:
                                    self._wheel_callback(
                                        x, y,
                                        1 if w_param == WM_MOUSEHWHEEL else 0,
                                        int(delta))
                                    if swallow:
                                        return 1
                    except Exception:  # noqa: BLE001 - hook must never raise
                        log.exception("滚轮过滤回调异常")
            return user32.CallNextHookEx(None, n_code, w_param, l_param)

        hook_proc = _HOOKPROC(proc)
        hook = user32.SetWindowsHookExW(WH_MOUSE_LL, hook_proc, None, 0)
        if not hook:
            log.warning("SetWindowsHookEx(WH_MOUSE_LL) 失败")
            self._ready.set()
            return
        self._hook_ok = True
        self._ready.set()
        msg = ctypes.wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            user32.UnhookWindowsHookEx(hook)
