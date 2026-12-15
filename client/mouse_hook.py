"""全局鼠标侧键监听（Windows low-level mouse hook）。

XBUTTON1/XBUTTON2 按下时回调 on_side_button(button)，不拦截事件
（其它应用照常收到侧键后退/前进）。非 Windows 平台启动即失败返回 False。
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


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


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


class MouseSideButtonWatcher(object):
    def __init__(self, callback):
        self._callback = callback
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
            if n_code >= 0 and w_param == WM_XBUTTONDOWN:
                try:
                    info = ctypes.cast(
                        l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                    button = (info.mouseData >> 16) & 0xFFFF
                    if button in (1, 2):
                        self._callback(button)
                except Exception:  # noqa: BLE001 - hook must never raise
                    log.exception("侧键回调异常")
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
