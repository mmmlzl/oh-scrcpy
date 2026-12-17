#!/usr/bin/env python3
"""OHScrcpy 桌面 GUI（PySide6）。

双窗口操作台：
  - 主窗口（控制面板）：设备无线地址 + USB 目标、投屏一键启停（部署/
    拉起手机端服务并连接，停止时一并结束会话与控制）、投屏窗设置、
    音频控制、运行日志、状态灯；深色主题 + 自定义标题栏，
    「–」收进系统托盘；鼠标侧键全局切换隐藏/恢复（按隐藏前原样恢复两窗），
    两窗都没开时只切换托盘图标
  - 投屏窗口（独立浮动小窗）：无边框、常置顶、透明度可调；画面触摸/
    键盘直通（F1~F5 特殊键）、Alt 拖动、边缘缩放、F11 全屏、F12 截图
  - 设置记忆：output/gui_settings.json（含两窗口几何/透明度/置顶）

网络会话全部在 worker 线程（session.SessionRunner），UI 只经 Bridge
信号交互；帧通过 QTimer 轮询 decoder.get_frame() 推给投屏窗口。
"""

import argparse
import json
import logging
import os
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

try:
    from PySide6.QtCore import (
        QByteArray,
        QEvent,
        QObject,
        QRect,
        Qt,
        QTimer,
        Signal,
    )
    from PySide6.QtGui import (
        QAction,
        QColor,
        QIcon,
        QImage,
        QKeySequence,
        QPainter,
        QPalette,
        QPixmap,
        QShortcut,
    )
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFormLayout,
        QFrame,
        QGroupBox,
        QHBoxLayout,
        QLabel,
        QLineEdit,
        QMainWindow,
        QMenu,
        QMessageBox,
        QPlainTextEdit,
        QPushButton,
        QSizePolicy,
        QSlider,
        QSpinBox,
        QStyle,
        QSystemTrayIcon,
        QVBoxLayout,
        QWidget,
    )
except ImportError as _exc:  # pragma: no cover - import-time guard
    sys.stderr.write(
        "GUI 依赖缺失: %s\n请执行: pip install -r client/requirements-gui.txt\n"
        % _exc
    )
    raise SystemExit(2)

import cv2
import numpy as np

import check_device
import device_link
import log_collector
import protocol
import server_ctl
from audio_player import AudioPlayer
from decoder import DecodeError, create_decoder
from input_capture import _CHAR_TO_EVDEV
from mouse_hook import MouseSideButtonWatcher, get_window_rect
from session import SessionHooks, SessionRunner

log = logging.getLogger("ohscrcpy.gui")

APP_DIR = os.path.dirname(os.path.abspath(__file__))
if getattr(sys, "frozen", False):
    # PyInstaller 冻结后以 exe 所在目录为根（output/、server/ 与 exe 同级布局）
    ROOT_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    ROOT_DIR = os.path.dirname(APP_DIR)
SETTINGS_PATH = os.path.join(ROOT_DIR, "output", "gui_settings.json")
SCREENSHOT_DIR = os.path.join(ROOT_DIR, "output", "screenshots")
DEFAULT_BINARY = os.path.join(ROOT_DIR, "server", "build", "ohscrcpy_server")
DEFAULT_HAP = os.path.join(ROOT_DIR, "build", "OHScrcpyServer.hap")
# 实测结果（scripts/probe_max_bitrate.py，ALN-AL00 无线调试，1260x2720@30fps）：
# 编码器 0x11 接受至 100 Mbps（128 Mbps rc=3 被拒）；无线链路持续约 13~17 Mbps，
# 留余量建议 10000 Kbps（开启音频再占约 1.5 Mbps）。
RECOMMENDED_BITRATE_KBPS = 10000
BITRATE_MAX_KBPS = 100000
BITRATE_HINT_TIP = (
    "真机实测：编码器接受上限 100 Mbps（128 Mbps 被拒）；"
    "无线链路实测持续约 13~17 Mbps，建议 10000 Kbps。"
    "连接后按端到端延迟自动调整实际码率，此处为目标上限")

# 码率自适应：设备编码器是 CBR，目标的 20 Mbps 远超无线链路 13~17 Mbps，
# 一连接就会顶满链路积压。按端到端 p50 下调（乘性）、健康时慢速试探上调。
# 下调记住上限（不再爬回出问题的档位）；降档后 p50 无明显改善则判定
# 瓶颈不在带宽，冻结自动调整（保持当前码率）。
AUTO_BITRATE_WIRELESS_START_KBPS = 6000  # 无线连接初始值，留链路余量
AUTO_BITRATE_MIN_KBPS = 1500             # 下限（floor = min(本值, 目标)）
AUTO_BITRATE_HIGH_MS = 200.0             # 端到端 p50 ≥ 此值 → 下调
AUTO_BITRATE_PANIC_MS = 400.0            # 更高 → 更狠下调
AUTO_BITRATE_LOW_MS = 120.0              # ≤ 此值视为健康，允许试探上调
AUTO_BITRATE_DEC_RATIO = 0.6
AUTO_BITRATE_PANIC_RATIO = 0.5
AUTO_BITRATE_UP_RATIO = 1.25
AUTO_BITRATE_HOLD_S = 5.0                # 变更后冷却，等积压排空
AUTO_BITRATE_UP_AFTER_S = 4.0            # 连续健康满此秒数才上调一档
AUTO_BITRATE_MIN_SAMPLES = 3             # 本秒样本不足不决策（静止画面约 7fps）
AUTO_BITRATE_MAX_SANE_MS = 60000.0       # 校准可信后按真实帧龄统计，仅防明显异常
AUTO_BITRATE_CEIL_RATIO = 0.85           # 下调后学到上限 = 旧值×此比例
AUTO_BITRATE_NO_EFFECT_RATIO = 0.75      # 降档后 p50 改善不足此比例 → 冻结

QT_KEY_TO_EVDEV = {
    Qt.Key_Escape: 1, Qt.Key_Tab: 15, Qt.Key_Space: 57,
    Qt.Key_Return: 28, Qt.Key_Enter: 28,
    Qt.Key_Backspace: 14, Qt.Key_Delete: 111, Qt.Key_Insert: 110,
    Qt.Key_Home: 102, Qt.Key_End: 107,
    Qt.Key_PageUp: 104, Qt.Key_PageDown: 109,
    Qt.Key_CapsLock: 58,
    Qt.Key_Up: 103, Qt.Key_Down: 108, Qt.Key_Left: 105, Qt.Key_Right: 106,
    Qt.Key_Shift: 42, Qt.Key_Control: 29, Qt.Key_Alt: 56, Qt.Key_Meta: 125,
    Qt.Key_F6: 64, Qt.Key_F7: 65, Qt.Key_F8: 66, Qt.Key_F9: 67,
    Qt.Key_F10: 68, Qt.Key_F11: 87, Qt.Key_F12: 88,
}

QT_KEY_TO_LOGICAL = {
    Qt.Key_F1: protocol.KEY_BACK,
    Qt.Key_F2: protocol.KEY_HOME,
    Qt.Key_F3: protocol.KEY_POWER,
    Qt.Key_F4: protocol.KEY_VOLUME_UP,
    Qt.Key_F5: protocol.KEY_VOLUME_DOWN,
}

# ---------------------------------------------------------------------------
# 深色主题：Fusion + QPalette 修复内置箭头/勾选绘制，QSS 负责配色/圆角/间距。
# QSS 不支持 data: URI，ComboBox 箭头与 CheckBox 勾选需依赖 Fusion 自绘，
# 因此不要在 QSS 里覆盖这些子控件。
# ---------------------------------------------------------------------------
COLORS = {
    "bg": "#111318",
    "panel": "#171a21",
    "field": "#15171c",
    "border": "#2b303a",
    "text": "#e6e9ef",
    "muted": "#98a2b3",
    "accent": "#3b82f6",
    "ok": "#22c55e",
    "warn": "#f59e0b",
    "err": "#ef4444",
}

THEME_QSS = """
QWidget { background: #111318; color: #e6e9ef; font-size: 13px; }
QFrame#page { background: #111318; }
QLabel { background: transparent; }
QWidget#titlebar {
    background: #171a21; border-bottom: 1px solid #2b303a;
}
QGroupBox {
    background: #171a21; border: 1px solid #2b303a; border-radius: 8px;
    margin-top: 14px; padding: 14px 10px 10px 10px; font-weight: 600;
}
QGroupBox::title {
    subcontrol-origin: margin; left: 12px; padding: 0 4px; color: #98a2b3;
}
QPushButton {
    background: #1f232b; border: 1px solid #2b303a; border-radius: 6px;
    padding: 6px 14px; color: #e6e9ef;
}
QPushButton:hover { background: #262c36; border-color: #3a4150; }
QPushButton:pressed { background: #1a1e25; }
QPushButton:disabled {
    color: #5b6472; background: #171a21; border-color: #232833;
}
QPushButton#primary { background: #3b82f6; border: 1px solid #3b82f6; color: #ffffff; }
QPushButton#primary:hover { background: #5a9cff; border-color: #5a9cff; }
QPushButton#primary:pressed { background: #2a6cd8; }
QPushButton#primary:disabled { background: #2b3748; border-color: #2b3748; color: #6d7a8c; }
QPushButton#danger { color: #ef4444; border-color: #4a2a2e; }
QPushButton#danger:hover { background: #2a1a1e; border-color: #ef4444; }
QPushButton#winBtn, QPushButton#winClose {
    background: transparent; border: none; border-radius: 4px; font-size: 13px;
    padding: 0; color: #e6e9ef;
}
QPushButton#winBtn:hover, QPushButton#winClose:hover {
    background: rgba(255, 255, 255, 0.10);
}
QPushButton#winClose:hover { background: #e81123; color: #ffffff; }
QLineEdit, QSpinBox, QComboBox {
    background: #15171c; border: 1px solid #2b303a; border-radius: 6px;
    padding: 5px 8px; color: #e6e9ef; selection-background-color: #2a6cd8;
}
QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border-color: #3b82f6; }
QLineEdit:disabled, QSpinBox:disabled, QComboBox:disabled { color: #5b6472; }
QComboBox QAbstractItemView {
    background: #1f232b; border: 1px solid #2b303a;
    selection-background-color: #2a6cd8; outline: none;
}
QCheckBox { spacing: 8px; background: transparent; }
QSlider::groove:horizontal {
    height: 4px; background: #2b303a; border-radius: 2px;
}
QSlider::sub-page:horizontal { background: #3b82f6; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -5px 0; border-radius: 7px;
    background: #e6e9ef;
}
QSlider::handle:horizontal:hover { background: #ffffff; }
QPlainTextEdit {
    background: #0d0f13; border: 1px solid #2b303a; border-radius: 8px;
    color: #c9d1dc; font-family: Consolas, "Courier New", monospace;
    font-size: 12px; selection-background-color: #2a6cd8;
}
QStatusBar { background: #171a21; border-top: 1px solid #2b303a; }
QStatusBar::item { border: none; }
QStatusBar QLabel { color: #98a2b3; padding: 0 6px; }
QScrollBar:vertical { background: transparent; width: 10px; margin: 2px; }
QScrollBar::handle:vertical {
    background: #3a3f4a; border-radius: 4px; min-height: 24px;
}
QScrollBar::handle:vertical:hover { background: #4a5060; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
QScrollBar:horizontal { background: transparent; height: 10px; margin: 2px; }
QScrollBar::handle:horizontal {
    background: #3a3f4a; border-radius: 4px; min-width: 24px;
}
QScrollBar::handle:horizontal:hover { background: #4a5060; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal { background: transparent; }
QToolTip {
    background: #1f232b; color: #e6e9ef; border: 1px solid #2b303a;
    padding: 4px 8px;
}
QMenu { background: #1f232b; border: 1px solid #2b303a; }
QMenu::item { padding: 5px 24px 5px 12px; }
QMenu::item:selected { background: #2a6cd8; }
QMessageBox { background: #171a21; }
"""


def apply_dark_theme(app):
    app.setStyle("Fusion")
    palette = QPalette()
    palette.setColor(QPalette.Window, QColor(17, 19, 24))
    palette.setColor(QPalette.WindowText, QColor(230, 233, 239))
    palette.setColor(QPalette.Base, QColor(13, 15, 19))
    palette.setColor(QPalette.AlternateBase, QColor(23, 26, 33))
    palette.setColor(QPalette.ToolTipBase, QColor(31, 35, 43))
    palette.setColor(QPalette.ToolTipText, QColor(230, 233, 239))
    palette.setColor(QPalette.Text, QColor(230, 233, 239))
    palette.setColor(QPalette.Button, QColor(31, 35, 43))
    palette.setColor(QPalette.ButtonText, QColor(230, 233, 239))
    palette.setColor(QPalette.BrightText, QColor(239, 68, 68))
    palette.setColor(QPalette.Link, QColor(59, 130, 246))
    palette.setColor(QPalette.Highlight, QColor(42, 108, 216))
    palette.setColor(QPalette.HighlightedText, QColor(255, 255, 255))
    palette.setColor(QPalette.PlaceholderText, QColor(120, 128, 142))
    palette.setColor(QPalette.Disabled, QPalette.Text, QColor(91, 100, 114))
    palette.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(91, 100, 114))
    palette.setColor(QPalette.Disabled, QPalette.WindowText, QColor(91, 100, 114))
    app.setPalette(palette)
    app.setStyleSheet(THEME_QSS)


class Bridge(QObject):
    """Worker -> UI 单行道。所有 emit 都可在任意线程调用（队列连接）。"""

    log = Signal(str)
    state = Signal(str)
    snack = Signal(str)
    targets = Signal(list)
    select_target = Signal(str)
    busy = Signal(bool)
    server_started = Signal(bool, str)
    stopped = Signal(bool, str)
    hap_installed = Signal(str)
    connected = Signal(str)
    disconnected = Signal(object)
    connect_failed = Signal(str)
    sidebtn_toggle = Signal()
    wheel_input = Signal(int, int, int, int)  # hook 线程 → GUI：x,y,横向,delta
    frame_ready = Signal()
    tray_msg = Signal(str, str)


class _QtLogHandler(logging.Handler):
    def __init__(self, bridge):
        super().__init__()
        self._bridge = bridge

    def emit(self, record):
        try:
            self._bridge.log.emit(self.format(record))
        except Exception:  # noqa: BLE001 - logging must never raise
            pass


# 投屏窗滚轮：1 格（120 角度单位）折合手指滑动屏幕对应方向 6%，
# 单次事件上限 35%；触摸板 pixelDelta 按 60px/格折算。
WHEEL_STEP_FRAC = 0.06
WHEEL_MAX_FRAC = 0.35
WHEEL_PIXELS_PER_NOTCH = 60.0


class VideoWidget(QWidget):
    def __init__(self, send_fn, wheel_fn=None, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setMinimumSize(200, 150)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # paintEvent 每次都整窗重绘，声明不透明可省一次背景合成
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self._send = send_fn
        self._wheel = wheel_fn
        self._pixmap = None
        self._src_size = (0, 0)
        self._placeholder = ""
        self._pressed = False
        self._last_norm = (0.5, 0.5)
        self._down_keys = set()

    # -- frame rendering -------------------------------------------------

    def content_size(self):
        """画面将要绘制的像素尺寸（0 表示还没有源尺寸）。"""
        pw, ph = self._src_size
        if pw <= 0 or ph <= 0:
            return None
        rect = self._content_rect()
        return (max(1, rect.width()), max(1, rect.height()))

    def set_source_size(self, width, height):
        """源视频尺寸（0x02 配置/旋转重发）：决定 letterbox 与解码缩放目标。"""
        if width <= 0 or height <= 0:
            return
        self._src_size = (int(width), int(height))
        self.update()

    def set_frame(self, bgr):
        height, width = bgr.shape[0], bgr.shape[1]
        if self._src_size == (0, 0):
            # 未收到 0x02（如 --fake-video）时以首帧尺寸为准
            self._src_size = (width, height)
        rect = self._content_rect()
        tw, th = max(1, rect.width()), max(1, rect.height())
        if (tw, th) != (width, height):
            # 解码端一般已按显示尺寸缩放；这里只兜底（ffmpeg 后端/窗口刚变化）
            bgr = cv2.resize(bgr, (tw, th), interpolation=cv2.INTER_AREA)
        if not bgr.flags["C_CONTIGUOUS"]:
            bgr = np.ascontiguousarray(bgr)
        # 必须显式传 bytesPerLine=stride：QImage 4 参数重载对 24bpp 按 4 字节
        # 对齐算行宽，与紧密缓冲区错位 → 画面斜切/串色。
        image = QImage(
            bgr.data, tw, th, int(bgr.strides[0]), QImage.Format_BGR888)
        # fromImage 立即拷贝；QImage 不持有 ndarray 缓冲的引用
        self._pixmap = QPixmap.fromImage(image)
        self.update()

    def set_placeholder(self, text):
        self._placeholder = text or ""
        if self._placeholder:
            # 占位字要能盖掉上一会话的冻结帧
            self._pixmap = None
            self._src_size = (0, 0)
        self.update()

    def _content_rect(self):
        pw, ph = self._src_size
        if pw <= 0 or ph <= 0:
            return QRect()
        scale = min(self.width() / float(pw), self.height() / float(ph))
        w = max(1, int(pw * scale))
        h = max(1, int(ph * scale))
        return QRect((self.width() - w) // 2, (self.height() - h) // 2, w, h)

    def paintEvent(self, event):  # noqa: ARG002
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(22, 22, 22))
        if self._pixmap is not None and not self._pixmap.isNull():
            rect = self._content_rect()
            if rect.size() != self._pixmap.size():
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
            painter.drawPixmap(rect, self._pixmap)
        elif self._placeholder:
            painter.setPen(QColor(120, 128, 142))
            font = painter.font()
            font.setPointSize(12)
            painter.setFont(font)
            painter.drawText(self.rect(), Qt.AlignCenter, self._placeholder)

    # -- touch input -------------------------------------------------------

    def _norm(self, pos):
        rect = self._content_rect()
        if rect.isNull() or not rect.contains(pos):
            return None
        nx = (pos.x() - rect.x()) / float(rect.width())
        ny = (pos.y() - rect.y()) / float(rect.height())
        return (min(max(nx, 0.0), 1.0), min(max(ny, 0.0), 1.0))

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        # Alt+左键移动无边框窗口；普通左键仍是触摸注入
        if event.modifiers() & Qt.AltModifier:
            handle = self.window().windowHandle()
            if handle is not None:
                handle.startSystemMove()
            return
        # 窗口边缘不拦截：全部留给触摸（设备侧边返回手势）
        self.setFocus(Qt.MouseFocusReason)
        norm = self._norm(event.position().toPoint())
        if norm is None:
            return
        self._pressed = True
        self._last_norm = norm
        self._send(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_DOWN, *norm)
        )

    def mouseMoveEvent(self, event):
        if not self._pressed:
            return
        norm = self._norm(event.position().toPoint())
        if norm is None:
            return
        self._last_norm = norm
        self._send(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_MOVE, *norm)
        )

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or not self._pressed:
            return
        self._pressed = False
        norm = self._norm(event.position().toPoint()) or self._last_norm
        self._send(
            protocol.Protocol.control_touch(protocol.CMD_TOUCH_UP, *norm)
        )

    def wheelEvent(self, event):
        if self._wheel is None or self._pressed:
            event.ignore()
            return
        if self._pixmap is None or self._pixmap.isNull():
            event.ignore()
            return
        norm = self._norm(event.position().toPoint())
        if norm is None:
            event.ignore()
            return
        pixel = event.pixelDelta()
        if not pixel.isNull():
            dx = pixel.x() / WHEEL_PIXELS_PER_NOTCH
            dy = pixel.y() / WHEEL_PIXELS_PER_NOTCH
        else:
            ang = event.angleDelta()
            dx = ang.x() / 120.0
            dy = ang.y() / 120.0
        if dx == 0.0 and dy == 0.0:
            event.accept()
            return
        # 滚轮向上 → 手指向下滑；滚轮向右 → 手指向左滑
        ty = max(-WHEEL_MAX_FRAC, min(WHEEL_MAX_FRAC, dy * WHEEL_STEP_FRAC))
        tx = max(-WHEEL_MAX_FRAC, min(WHEEL_MAX_FRAC, -dx * WHEEL_STEP_FRAC))
        self._wheel(norm[0], norm[1], tx, ty)
        event.accept()

    # -- keyboard ------------------------------------------------------------

    def _translate(self, event):
        key = event.key()
        logical = QT_KEY_TO_LOGICAL.get(key)
        if logical is not None:
            return logical
        base = QT_KEY_TO_EVDEV.get(key)
        if base is None:
            text = event.text()
            if text:
                base = _CHAR_TO_EVDEV.get(text.lower())
        if base is None:
            return None
        return protocol.KEY_PASSTHROUGH_BASE + base

    def keyPressEvent(self, event):
        if event.isAutoRepeat():
            return
        code = self._translate(event)
        if code is None:
            event.ignore()
            return
        if code in self._down_keys:
            return
        self._down_keys.add(code)
        self._send(protocol.Protocol.control_key(protocol.CMD_KEY_DOWN, code))
        event.accept()

    def keyReleaseEvent(self, event):
        if event.isAutoRepeat():
            return
        code = self._translate(event)
        if code is None:
            event.ignore()
            return
        if code not in self._down_keys:
            return
        self._down_keys.discard(code)
        self._send(protocol.Protocol.control_key(protocol.CMD_KEY_UP, code))
        event.accept()

    def focusOutEvent(self, event):
        # 焦点丢失时释放按键/触摸，避免设备端卡住。
        for code in list(self._down_keys):
            self._send(
                protocol.Protocol.control_key(protocol.CMD_KEY_UP, code)
            )
        self._down_keys.clear()
        if self._pressed:
            self._send(
                protocol.Protocol.control_touch(
                    protocol.CMD_TOUCH_UP, *self._last_norm
                )
            )
            self._pressed = False
        super().focusOutEvent(event)


class _Hooks(SessionHooks):
    def __init__(self, window):
        self.win = window

    def on_connected(self, kind):
        self.win.bridge.connected.emit(kind)

    def on_disconnected(self):
        runner = self.win.runner
        info = getattr(runner, "last_session", None)
        self.win.bridge.disconnected.emit(info)

    def on_connect_failed(self, exc):
        self.win.bridge.connect_failed.emit(str(exc))

    def on_video_config(self, width, height, sps, pps):
        self.win.configure_decoder(width, height, sps, pps)

    def on_video_frame(self, flags, pts_ms, data):
        self.win.on_video_frame(flags, pts_ms, data)

    def on_video_reset(self):
        if self.win.decoder is not None:
            self.win.decoder.reset()

    def on_audio_config(self, rate, channels, fmt):
        self.win.on_audio_config(rate, channels, fmt)

    def on_audio_frame(self, flags, pts_ms, data):
        self.win.on_audio_frame(flags, pts_ms, data)

    def on_display_info(self, width, height, rotation):
        self.win.on_display_info(width, height, rotation)


class TitleBar(QWidget):
    """主窗口自定义标题栏：拖动、双击最大化、连接状态灯。"""

    _LED_COLORS = {
        "idle": "#6b7280",
        "connecting": "#f59e0b",
        "warn": "#f59e0b",
        "connected": "#22c55e",
        "error": "#ef4444",
    }

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("titlebar")
        self.setFixedHeight(40)
        row = QHBoxLayout(self)
        row.setContentsMargins(12, 0, 6, 0)
        row.setSpacing(8)

        dot = QLabel()
        dot.setFixedSize(10, 10)
        dot.setStyleSheet("background:#3b82f6;border-radius:5px;")
        title = QLabel("OHScrcpy")
        title.setStyleSheet("font-size:14px;font-weight:600;")
        row.addWidget(dot)
        row.addWidget(title)
        row.addStretch(1)

        self._led = QLabel()
        self._led.setFixedSize(10, 10)
        self._state = QLabel("未连接")
        self._state.setStyleSheet("color:#98a2b3;")
        row.addWidget(self._led)
        row.addWidget(self._state)
        row.addSpacing(10)

        for text, name, slot in (
            ("–", "winBtn", self._on_min),
            ("□", "winBtn", self._on_max),
            ("✕", "winClose", self._on_close),
        ):
            btn = QPushButton(text)
            btn.setObjectName(name)
            btn.setFixedSize(38, 30)
            btn.setFocusPolicy(Qt.NoFocus)
            btn.clicked.connect(slot)
            row.addWidget(btn)

        self.set_link_state("idle", "未连接")

    def set_link_state(self, level, text):
        color = self._LED_COLORS.get(level, "#6b7280")
        self._led.setStyleSheet("background:%s;border-radius:5px;" % color)
        self._state.setText(text)

    def _on_min(self):
        win = self.window()
        if hasattr(win, "hide_to_tray"):
            win.hide_to_tray()
        else:
            win.showMinimized()

    def _on_max(self):
        win = self.window()
        if win.isMaximized():
            win.showNormal()
        else:
            win.showMaximized()

    def _on_close(self):
        self.window().close()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            handle = self.window().windowHandle()
            if handle is not None:
                handle.startSystemMove()
                return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._on_max()
            return
        super().mouseDoubleClickEvent(event)


class VideoWindow(QWidget):
    """无边框浮动投屏窗：画面 + Alt 拖动 / 边缘缩放 + 可调透明度。

    常置顶（控制台可关）；Alt+F4 只隐藏不断会话；显隐由控制台按钮、
    托盘菜单与鼠标侧键统一控制。帧泵在主窗口里，隐藏时跳过像素转换。
    （侧键：按隐藏前各窗口是否可见原样恢复；两窗都没开时只切换托盘图标）
    """

    shot_requested = Signal()
    visibility_changed = Signal(bool)
    scroll_requested = Signal(float, float, float, float)

    def __init__(self, send_fn, parent=None):
        super().__init__(parent)
        self.setWindowTitle("OHScrcpy 投屏")
        # Qt.Tool → Windows 下加 WS_EX_TOOLWINDOW：任务栏与 Alt+Tab 都不出现
        self.setWindowFlags(
            Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint)
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.resize(320, 690)
        self._last_bgr = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.video = VideoWidget(send_fn, self.scroll_requested.emit)
        self.video.set_placeholder("未连接")
        layout.addWidget(self.video, 1)

        self._shortcut_f11 = QShortcut(QKeySequence("F11"), self)
        self._shortcut_f11.activated.connect(self.toggle_fullscreen)
        self._shortcut_esc = QShortcut(QKeySequence("Esc"), self)
        self._shortcut_esc.setEnabled(False)  # 非全屏时把 Esc 留给设备键直通
        self._shortcut_esc.activated.connect(self.exit_fullscreen)
        self._shortcut_f12 = QShortcut(QKeySequence("F12"), self)
        self._shortcut_f12.activated.connect(self.shot_requested.emit)
        self._shortcut_f6 = QShortcut(QKeySequence("F6"), self)
        self._shortcut_f6.activated.connect(lambda: self._scale_window(1 / 1.1))
        self._shortcut_f7 = QShortcut(QKeySequence("F7"), self)
        self._shortcut_f7.activated.connect(lambda: self._scale_window(1.1))

    def _scale_window(self, factor):
        if self.isFullScreen() or self.isMaximized():
            return
        if self._last_bgr is not None:
            fh, fw = self._last_bgr.shape[0], self._last_bgr.shape[1]
            aspect = fw / float(max(1, fh))
        else:
            aspect = self.width() / float(max(1, self.height()))
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        w = max(200, int(round(self.width() * factor)))
        h = int(round(w / aspect))
        if h < 150:
            h = 150
            w = max(200, int(round(h * aspect)))
        max_h = int(avail.height() * 0.85)
        if h > max_h:
            h = max(150, max_h)
            w = max(200, int(round(h * aspect)))
        max_w = avail.width() - 32
        if w > max_w:
            w = max(200, max_w)
            h = max(150, int(round(w / aspect)))
        center = self.frameGeometry().center()
        x = min(max(center.x() - w // 2, avail.left() + 8),
                max(avail.left() + 8, avail.right() - w - 8))
        y = min(max(center.y() - h // 2, avail.top() + 8),
                max(avail.top() + 8, avail.bottom() - h - 8))
        self.setGeometry(x, y, w, h)

    def set_frame(self, bgr):
        self._last_bgr = bgr
        self.video.set_frame(bgr)

    def content_size(self):
        return self.video.content_size()

    def set_placeholder(self, text):
        if text:
            self._last_bgr = None
        self.video.set_placeholder(text)

    def toggle_fullscreen(self):
        if self.isFullScreen():
            self.exit_fullscreen()
        else:
            self.showFullScreen()
            self._shortcut_esc.setEnabled(True)

    def exit_fullscreen(self):
        if self.isFullScreen():
            self.showNormal()
            self._shortcut_esc.setEnabled(False)

    def showEvent(self, event):
        super().showEvent(event)
        self.video.setFocus()
        if self._last_bgr is not None:
            self.video.set_frame(self._last_bgr)
        self.visibility_changed.emit(True)

    def hideEvent(self, event):
        super().hideEvent(event)
        self.visibility_changed.emit(False)

    def closeEvent(self, event):
        event.ignore()
        if self.isFullScreen():
            self.exit_fullscreen()
        self.hide()


class MainWindow(QMainWindow):
    _RESIZE_MARGIN = 6

    def __init__(self):
        super().__init__()
        self.setWindowTitle("OHScrcpy 控制台")
        self.setWindowFlags(Qt.FramelessWindowHint)
        self.resize(980, 760)
        self.bridge = Bridge()

        self.video_window = None
        self.runner = None
        self.runner_thread = None
        self.stop_event = None
        self.decoder = None
        self.audio = None
        self._last_frame = None
        self._last_frame_shown = None
        self._busy = False
        self._want_session = False
        self._session_connected = False
        self._stopping = False
        # HAP 部署模式：0x10 控制包改由 hdc shell uitest 注入
        self.hdc_input = None
        self._hap_mode = False
        self._deployed_mode = None  # None=未知；"binary"/"hap" 由本进程部署得知
        self._deployed_target = None
        self._hap_installed_sig = ""

        self._stats_lock = threading.Lock()
        self._recv_count = 0
        self._last_recv_count = 0
        self._last_dec_count = 0
        self._first_pts = None
        self._first_recv_mono = None
        self._lat_sum = 0.0
        self._lat_n = 0
        self._show_delays = []
        self._last_stats_t = time.monotonic()
        self._frame_w = 0
        self._frame_h = 0
        self._warned_no_config = False
        self._video_auto_size_pending = False
        self._pending_source_size = None
        # 0x02 去重：同编码参数（SPS/PPS 未变）不重建解码器上下文
        self._last_sps = b""
        self._last_pps = b""
        # 0x06 显示信息（逻辑宽高 + 旋转角）：None = 旧设备，不裁剪不旋转
        self._display_info = None
        self._video_was_visible = False
        self._connect_fail_count = 0
        self._last_autostart = 0.0
        self._last_tray_msg = 0.0
        self._autostart_lock = threading.Lock()
        # 按端到端延迟自适应码率：spinbox 值只作目标上限，不回写
        self._auto_bitrate_kind = None
        self._auto_bitrate_target = 0
        self._auto_bitrate_eff = 0      # 当前下发值，0 = 未启用
        self._auto_bitrate_hold_until = 0.0
        self._auto_bitrate_good_since = 0.0
        self._auto_bitrate_ceiling = 0  # 下调学到的安全上限（不爬回出问题的档位）
        self._auto_bitrate_frozen = False
        self._auto_bitrate_pending_down = None  # (降档前 eff, 降档前 p50)
        self.tray = None
        self._closing = False
        # 侧键/「–」隐藏后等待原样恢复：记录隐藏前主控、投屏窗（_video_was_visible）
        # 是否可见；两窗都没开时只切换托盘图标
        self._hidden_pending = False
        self._main_was_visible = False
        self._mouse_watcher = None
        # 未聚焦滚轮：钩子线程只读这个不可变元组 (hwnd, x0, y0, x1, y1)
        self._wheel_hook_state = None
        self._wheel_hook_key = None
        self._last_wheel_pos = (0.5, 0.5)
        self._last_video_rect = None
        # 投屏窗移动/缩放后防抖落盘，中途崩溃或被杀也不丢尺寸
        self._geom_save_timer = QTimer(self)
        self._geom_save_timer.setSingleShot(True)
        self._geom_save_timer.setInterval(800)
        self._geom_save_timer.timeout.connect(self._save_settings)

        self._build_ui()
        self._wire_signals()
        self._load_settings()
        self._apply_settings()
        for button in self.findChildren(QPushButton):
            button.setFocusPolicy(Qt.NoFocus)
        self._init_tray()
        self._sync_tray_menu()
        self._mouse_watcher = MouseSideButtonWatcher(
            lambda _btn: self.bridge.sidebtn_toggle.emit(),
            wheel_filter=self._wheel_hook_filter,
            wheel_callback=self._emit_hook_wheel)
        if not self._mouse_watcher.start():
            self._mouse_watcher = None
            self.wheel_unfocus_check.setEnabled(False)
            self.wheel_unfocus_check.setToolTip(
                "当前平台不支持全局鼠标钩子，滚轮同步可控不可用")
        self._update_wheel_hook_state()

        handler = _QtLogHandler(self.bridge)
        handler.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
        logging.getLogger().addHandler(handler)

        log_collector.configure(os.path.join(ROOT_DIR, "output", "logs"))
        self.log_collector = log_collector.DeviceLogCollector()
        self._sync_log_collector()
        self.log_collector.start()

        QTimer.singleShot(50, self._probe_hdc)

        self.frame_timer = QTimer(self)
        self.frame_timer.timeout.connect(self._pump_frames)
        # 帧到达时由 frame_ready 信号即时驱动；定时器只做兜底刷新
        self.frame_timer.start(100)
        self.stats_timer = QTimer(self)
        self.stats_timer.timeout.connect(self._update_stats)
        self.stats_timer.start(1000)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------
    def _build_ui(self):
        central = QWidget(self)
        self.setCentralWidget(central)
        shell = QVBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)

        self.titlebar = TitleBar()
        shell.addWidget(self.titlebar)

        page = QFrame()
        page.setObjectName("page")
        shell.addWidget(page, 1)
        root = QHBoxLayout(page)
        root.setContentsMargins(14, 12, 14, 10)
        root.setSpacing(12)

        # left column: control groups
        side_panel = QWidget()
        side_panel.setFixedWidth(380)
        side = QVBoxLayout(side_panel)
        side.setContentsMargins(0, 0, 0, 0)
        side.setSpacing(10)
        root.addWidget(side_panel)

        # device group
        device = QGroupBox("设备")
        device_form = QFormLayout(device)
        self.wireless_edit = QLineEdit()
        self.wireless_edit.setPlaceholderText("192.168.x.x:端口（无线调试）")
        self.btn_wireless = QPushButton("无线连接")
        wrow = QHBoxLayout()
        wrow.addWidget(self.wireless_edit, 1)
        wrow.addWidget(self.btn_wireless)
        device_form.addRow("无线地址", wrow)
        self.hdc_edit = QLineEdit()
        self.hdc_edit.setPlaceholderText("自动检测（可留空或填 hdc 完整路径）")
        device_form.addRow("hdc", self.hdc_edit)
        self.target_combo = QComboBox()
        self.btn_refresh = QPushButton("刷新")
        self.btn_refresh.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_BrowserReload))
        trow = QHBoxLayout()
        trow.addWidget(self.target_combo, 1)
        trow.addWidget(self.btn_refresh)
        device_form.addRow("USB 目标", trow)
        side.addWidget(device)

        # one-click mirror group: device service + session + ports
        server = QGroupBox("投屏（一键启动）")
        server_form = QFormLayout(server)
        self.bin_edit = QLineEdit(DEFAULT_BINARY)
        self.btn_browse = QPushButton("…")
        self.btn_browse.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_DialogOpenButton))
        brow = QHBoxLayout()
        brow.addWidget(self.bin_edit, 1)
        brow.addWidget(self.btn_browse)
        server_form.addRow("产物路径", brow)
        self.fps_spin = QSpinBox()
        self.fps_spin.setRange(1, 120)
        self.fps_spin.setValue(30)
        server_form.addRow("fps", self.fps_spin)
        self.bitrate_spin = QSpinBox()
        self.bitrate_spin.setRange(500, BITRATE_MAX_KBPS)
        self.bitrate_spin.setSingleStep(500)
        self.bitrate_spin.setValue(RECOMMENDED_BITRATE_KBPS)
        self.bitrate_spin.setSuffix(" Kbps")
        self.bitrate_spin.setKeyboardTracking(False)
        self.bitrate_hint = QLabel("建议 %d" % RECOMMENDED_BITRATE_KBPS)
        self.bitrate_hint.setStyleSheet("color:#98a2b3;")
        self.bitrate_hint.setToolTip(BITRATE_HINT_TIP)
        bitrow = QHBoxLayout()
        bitrow.addWidget(self.bitrate_spin, 1)
        bitrow.addWidget(self.bitrate_hint)
        server_form.addRow("码率", bitrow)
        self.w_spin = QSpinBox()
        self.w_spin.setRange(0, 4096)
        self.w_spin.setSpecialValueText("自动")
        self.h_spin = QSpinBox()
        self.h_spin.setRange(0, 4096)
        self.h_spin.setSpecialValueText("自动")
        whrow = QHBoxLayout()
        whrow.addWidget(self.w_spin, 1)
        whrow.addWidget(QLabel("x"))
        whrow.addWidget(self.h_spin, 1)
        server_form.addRow("宽/高", whrow)
        self.audio_combo = QComboBox()
        self.audio_combo.addItem("内录（系统声音）")
        self.audio_combo.addItem("麦克风")
        self.audio_combo.addItem("关闭")
        server_form.addRow("音频源", self.audio_combo)
        self.deploy_combo = QComboBox()
        self.deploy_combo.addItem("自动（二进制失败转 HAP）")
        self.deploy_combo.addItem("二进制（root/工程机）")
        self.deploy_combo.addItem("HAP（零售机）")
        server_form.addRow("部署方式", self.deploy_combo)
        self.hap_edit = QLineEdit(DEFAULT_HAP)
        self.btn_browse_hap = QPushButton("…")
        self.btn_browse_hap.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_DialogOpenButton))
        hbrow = QHBoxLayout()
        hbrow.addWidget(self.hap_edit, 1)
        hbrow.addWidget(self.btn_browse_hap)
        server_form.addRow("HAP 路径", hbrow)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(1234)
        self.remote_spin = QSpinBox()
        self.remote_spin.setRange(1, 65535)
        self.remote_spin.setValue(1080)
        prow = QHBoxLayout()
        prow.addWidget(QLabel("本机"))
        prow.addWidget(self.port_spin, 1)
        prow.addWidget(QLabel("设备"))
        prow.addWidget(self.remote_spin, 1)
        server_form.addRow("端口", prow)
        self.btn_start = QPushButton("启动投屏")
        self.btn_start.setObjectName("primary")
        self.btn_start.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_MediaPlay))
        self.btn_start.setToolTip("部署/拉起手机端服务并连接，显示投屏窗")
        self.btn_stop = QPushButton("停止投屏")
        self.btn_stop.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_MediaStop))
        self.btn_stop.setToolTip("断开投屏并关闭手机端 App")
        srow = QHBoxLayout()
        srow.addWidget(self.btn_start)
        srow.addWidget(self.btn_stop)
        server_form.addRow(srow)
        side.addWidget(server)

        # projection window settings
        win_box = QGroupBox("投屏窗")
        win_form = QFormLayout(win_box)
        self.btn_show_video = QPushButton("显示投屏窗")
        win_form.addRow(self.btn_show_video)
        self.opacity_slider = QSlider(Qt.Horizontal)
        self.opacity_slider.setRange(30, 100)
        self.opacity_slider.setValue(100)
        self.opacity_spin = QSpinBox()
        self.opacity_spin.setRange(30, 100)
        self.opacity_spin.setValue(100)
        self.opacity_spin.setSuffix("%")
        self.opacity_spin.setKeyboardTracking(False)
        orow = QHBoxLayout()
        orow.addWidget(self.opacity_slider, 1)
        orow.addWidget(self.opacity_spin)
        win_form.addRow("透明度", orow)
        self.on_top_check = QCheckBox("投屏窗置顶")
        self.on_top_check.setChecked(True)
        win_form.addRow(self.on_top_check)
        self.wheel_unfocus_check = QCheckBox("投屏时滚轮同步可控（设备+当前窗口）")
        self.wheel_unfocus_check.setChecked(True)
        self.wheel_unfocus_check.setToolTip(
            "开启且投屏连接中：光标在画面上滚轮只滚设备；在其它窗口滚轮时"
            "设备与当前窗口一起滚（光标不在画面上时设备按最后停留位置滚）；"
            "关闭开关或断开连接即恢复常态。点击/拖动行为不变")
        win_form.addRow(self.wheel_unfocus_check)
        side.addWidget(win_box)

        # audio group
        audio_box = QGroupBox("音频播放")
        audio_layout = QVBoxLayout(audio_box)
        self.mute_check = QCheckBox("静音")
        audio_layout.addWidget(self.mute_check)
        arow = QHBoxLayout()
        arow.addWidget(QLabel("音量"))
        self.volume_slider = QSlider(Qt.Horizontal)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(100)
        arow.addWidget(self.volume_slider, 1)
        self.volume_spin = QSpinBox()
        self.volume_spin.setRange(0, 100)
        self.volume_spin.setValue(100)
        self.volume_spin.setKeyboardTracking(False)
        arow.addWidget(self.volume_spin)
        audio_layout.addLayout(arow)
        self.audio_label = QLabel("未连接")
        self.audio_label.setWordWrap(True)
        audio_layout.addWidget(self.audio_label)
        side.addWidget(audio_box)
        side.addStretch(1)

        # right column: log panel
        log_box = QGroupBox("运行日志")
        log_layout = QVBoxLayout(log_box)
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(500)
        log_layout.addWidget(self.log_view, 1)
        log_row = QHBoxLayout()
        log_row.addStretch(1)
        self.btn_clear_log = QPushButton("清空")
        log_row.addWidget(self.btn_clear_log)
        log_layout.addLayout(log_row)
        root.addWidget(log_box, 1)

        # status bar
        self.state_label = QLabel("未连接")
        self.stats_label = QLabel("")
        self.statusBar().addPermanentWidget(self.state_label)
        self.statusBar().addPermanentWidget(self.stats_label)
        self.statusBar().showMessage("就绪")

        # standalone floating screen window (visibility via console/tray/side keys)
        self.video_window = VideoWindow(self._send_control)
        self.video_window.shot_requested.connect(self._screenshot)
        self.video_window.scroll_requested.connect(self._on_native_video_wheel)
        self.video_window.visibility_changed.connect(self._on_video_visibility)
        self.video_window.installEventFilter(self)

    def _wire_signals(self):
        self.bridge.log.connect(self._append_log)
        self.bridge.state.connect(self.state_label.setText)
        self.bridge.snack.connect(
            lambda msg: self.statusBar().showMessage(msg, 6000)
        )
        self.bridge.targets.connect(self._on_targets)
        self.bridge.select_target.connect(self._select_target)
        self.bridge.busy.connect(self._on_busy)
        self.bridge.server_started.connect(self._on_server_started)
        self.bridge.stopped.connect(self._on_stopped)
        self.bridge.hap_installed.connect(self._on_hap_installed)
        self.bridge.connected.connect(self._on_connected)
        self.bridge.disconnected.connect(self._on_disconnected)
        self.bridge.connect_failed.connect(self._on_connect_failed)
        self.bridge.sidebtn_toggle.connect(self._toggle_windows_visibility)
        self.bridge.wheel_input.connect(self._on_hook_wheel)
        self.bridge.frame_ready.connect(
            self._pump_frames, Qt.ConnectionType.QueuedConnection)
        self.bridge.tray_msg.connect(self._on_tray_msg)

        self.btn_browse.clicked.connect(self._browse_binary)
        self.btn_refresh.clicked.connect(self._refresh_targets)
        self.btn_wireless.clicked.connect(self._wireless_connect)
        self.btn_start.clicked.connect(self._start)
        self.btn_browse_hap.clicked.connect(self._browse_hap)
        self.btn_stop.clicked.connect(self._stop)
        self.btn_show_video.clicked.connect(self._toggle_video_window)
        self.btn_clear_log.clicked.connect(self.log_view.clear)
        self.bitrate_spin.valueChanged.connect(self._on_bitrate_changed)
        self.mute_check.toggled.connect(self._on_mute_toggled)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        self.volume_spin.valueChanged.connect(self._on_volume_changed)
        self.opacity_slider.valueChanged.connect(self._on_opacity_changed)
        self.opacity_spin.valueChanged.connect(self._on_opacity_changed)
        self.wheel_unfocus_check.toggled.connect(self._on_wheel_unfocus_toggled)
        self.on_top_check.toggled.connect(self._on_on_top_toggled)

    # ------------------------------------------------------------------
    # settings
    # ------------------------------------------------------------------
    def _load_settings(self):
        self._settings = {}
        try:
            with open(SETTINGS_PATH, "r", encoding="utf-8") as f:
                self._settings = json.load(f)
        except (OSError, ValueError):
            pass

    def _apply_settings(self):
        s = self._settings or {}
        if s.get("wireless"):
            self.wireless_edit.setText(str(s["wireless"]))
        if s.get("hdc"):
            self.hdc_edit.setText(str(s["hdc"]))
        if s.get("binary"):
            self.bin_edit.setText(str(s["binary"]))
        if s.get("hap"):
            self.hap_edit.setText(str(s["hap"]))
        idx = int(s.get("deploy_mode", 0))
        if 0 <= idx < self.deploy_combo.count():
            self.deploy_combo.setCurrentIndex(idx)
        if s.get("fps"):
            self.fps_spin.setValue(int(s["fps"]))
        if s.get("bitrate_kbps"):
            self.bitrate_spin.setValue(int(s["bitrate_kbps"]))
        self.w_spin.setValue(int(s.get("width", 0)))
        self.h_spin.setValue(int(s.get("height", 0)))
        idx = int(s.get("audio_source", 0))
        if 0 <= idx < self.audio_combo.count():
            self.audio_combo.setCurrentIndex(idx)
        if s.get("local_port"):
            self.port_spin.setValue(int(s["local_port"]))
        if s.get("remote_port"):
            self.remote_spin.setValue(int(s["remote_port"]))
        self._hap_installed_sig = str(s.get("hap_installed_sig", "") or "")
        self.mute_check.setChecked(bool(s.get("muted", False)))
        self.volume_slider.setValue(int(s.get("volume", 100)))
        self._restore_geometry(self, s.get("main_geometry"))
        self.opacity_slider.setValue(max(30, min(100, int(
            s.get("video_opacity", 100)))))
        self.on_top_check.setChecked(bool(s.get("video_on_top", True)))
        self.wheel_unfocus_check.setChecked(
            bool(s.get("wheel_unfocused", True)))
        if self.video_window is not None:
            self._last_video_rect = s.get("video_rect")
            restored = self._restore_video_rect(self._last_video_rect)
            if not restored and s.get("video_layout_v2"):
                restored = self._restore_geometry(
                    self.video_window, s.get("video_geometry"))
            # 小窗改造前的 900x700 几何不再沿用，等首个 0x02 自动定尺寸
            self._video_auto_size_pending = not restored

    def _restore_video_rect(self, rect):
        if not rect:
            return False
        try:
            x, y, w, h = (int(v) for v in rect)
        except (TypeError, ValueError):
            return False
        if w < 200 or h < 150:
            return False
        target = QRect(x, y, w, h)
        for screen in QApplication.screens():
            if screen.availableGeometry().intersects(target):
                self.video_window.setGeometry(target)
                return True
        return False

    def _restore_geometry(self, widget, encoded):
        if not encoded:
            return False
        try:
            ok = widget.restoreGeometry(
                QByteArray.fromBase64(encoded.encode("ascii"))
            )
        except (ValueError, TypeError):
            return False
        if not ok:
            return False
        rect = widget.frameGeometry()
        for screen in QApplication.screens():
            if screen.availableGeometry().intersects(rect):
                return True
        widget.move(40, 40)
        return False

    def _save_settings(self):
        video_rect = self._last_video_rect
        if (self.video_window is not None
                and not self.video_window.isFullScreen()):
            g = self.video_window.geometry()
            video_rect = [g.x(), g.y(), g.width(), g.height()]
            self._last_video_rect = video_rect
        data = {
            "wireless": self.wireless_edit.text().strip(),
            "hdc": self.hdc_edit.text().strip(),
            "binary": self.bin_edit.text().strip(),
            "hap": self.hap_edit.text().strip(),
            "deploy_mode": self.deploy_combo.currentIndex(),
            "fps": self.fps_spin.value(),
            "bitrate_kbps": self.bitrate_spin.value(),
            "width": self.w_spin.value(),
            "height": self.h_spin.value(),
            "audio_source": self.audio_combo.currentIndex(),
            "local_port": self.port_spin.value(),
            "remote_port": self.remote_spin.value(),
            "hap_installed_sig": self._hap_installed_sig,
            "muted": self.mute_check.isChecked(),
            "volume": self.volume_slider.value(),
            "video_opacity": self.opacity_slider.value(),
            "video_on_top": self.on_top_check.isChecked(),
            "wheel_unfocused": self.wheel_unfocus_check.isChecked(),
            "video_layout_v2": True,
            "video_rect": video_rect,
            "main_geometry": bytes(self.saveGeometry().toBase64()).decode("ascii"),
            "video_geometry": bytes(
                self.video_window.saveGeometry().toBase64()
            ).decode("ascii") if self.video_window is not None else "",
        }
        try:
            os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as exc:
            log.warning("保存 GUI 设置失败: %s", exc)

    # ------------------------------------------------------------------
    # small helpers
    # ------------------------------------------------------------------
    def _append_log(self, text):
        self.log_view.appendPlainText("[%s] %s" % (time.strftime("%H:%M:%S"), text))
        # 落盘侧自带完整日期时间前缀，这里传原文避免双重时间戳
        log_collector.append_client_log(text)

    def _sync_log_collector(self):
        collector = getattr(self, "log_collector", None)
        if collector is None:
            return
        serial = (self._deployed_target or self._selected_target()
                  or self._selected_usb_serial())
        collector.update_config(
            hdc=self._hdc(), wireless=self._wireless_addr(), serial=serial)

    def _set_busy(self, busy):
        self._busy = busy
        for widget in (self.btn_wireless, self.btn_refresh):
            widget.setEnabled(not busy)
        self._sync_buttons()

    def _sync_buttons(self):
        self.btn_start.setEnabled(not self._busy and not self._want_session)
        self.btn_stop.setEnabled(not self._busy)

    def _on_busy(self, busy):
        self._set_busy(busy)

    def _hdc(self):
        return self.hdc_edit.text().strip() or None

    def _wireless_addr(self):
        return self.wireless_edit.text().strip() or None

    def _selected_target(self):
        text = self.target_combo.currentText()
        if not text or text.startswith("("):
            return None
        return text

    def _selected_usb_serial(self):
        target = self._selected_target()
        if target and ":" in target:
            return None
        return target

    def _ensure_audio(self):
        if self.audio is None:
            self.audio = AudioPlayer(
                muted=self.mute_check.isChecked(),
                volume=self.volume_slider.value() / 100.0,
            )
        return self.audio

    def _is_binary_backend(self):
        """二进制部署时设备端自己注入 0x10；其余情况一律由 PC 侧 uitest 注入。"""
        return (self._deploy_mode() == "binary"
                or self._deployed_mode == "binary")

    def _ensure_input_backend(self):
        """确保非 binary 部署下输入走 uitest 注入；幂等、绝不抛异常。

        HAP 模式设备端忽略 0x10，控制由 hdc/uitest 后端负责（内部优先
        uitest daemon RPC，不可用时自动逐事件回退 one-shot）；该后端必须
        在连接时（而不只是部署成功回调里）就绪，否则控制会被静默丢弃。
        """
        if self._is_binary_backend():
            if self.hdc_input is not None:
                self.hdc_input.close()
                self.hdc_input = None
            self._hap_mode = False
            return
        target = (self._deployed_target or self._selected_usb_serial()
                  or self._selected_target() or self._wireless_addr())
        try:
            if self.hdc_input is not None and self.hdc_input.serial != target:
                self.hdc_input.close()
                self.hdc_input = None
            if self.hdc_input is None:
                from input_hdc import HdcInput

                self.hdc_input = HdcInput(self._hdc(), target)
                if self._frame_w > 0 and self._frame_h > 0:
                    self.hdc_input.set_screen(self._frame_w, self._frame_h)
                msg = "输入注入: hdc/uitest（uitest RPC 自动，失败回退 one-shot；目标 %s）" % (
                    target or "默认设备")
                log.info(msg)
                self.bridge.log.emit("[server] " + msg)
            self._hap_mode = True
        except Exception as exc:  # noqa: BLE001 - 注入后端失败只回退 0x10
            log.warning("uitest 输入后端不可用（回退 0x10）: %s", exc)
            self.hdc_input = None
            self._hap_mode = False

    def _send_control(self, data):
        # 未真正连上（含自动重连窗口、已停止）一律不注入，也不惰性重建后端
        if not self._session_connected or self._closing:
            return False
        if self.hdc_input is None and not self._is_binary_backend():
            self._ensure_input_backend()
        if self._hap_mode and self.hdc_input is not None:
            return bool(self.hdc_input.send_frame(data))
        return bool(self.runner and self.runner.send(data))

    def _on_native_video_wheel(self, nx, ny, tx, ty):
        # 钩子激活时滚轮已由钩子路径注入（画面外放行会再落到聚焦的投屏窗），
        # 原生 wheelEvent 一律忽略防双注入；钩子未激活才走原生转发
        if self._wheel_hook_state is not None:
            return
        self._on_video_wheel(nx, ny, tx, ty)

    def _on_video_wheel(self, nx, ny, tx, ty):
        """投屏窗滚轮 → 设备滚动：HAP 走 uitest swipe；二进制合成为触摸滑动。

        竖向滚轮附带少量同向横移（见 input_hdc.wheel_page_bias），让只按 X
        位移判方向的左右翻页阅读 App 正确区分上一页/下一页。
        """
        if not self._session_connected or self._closing:
            return
        if self.hdc_input is None and not self._is_binary_backend():
            self._ensure_input_backend()
        if self._hap_mode and self.hdc_input is not None:
            # 横移在 HdcInput._flush_scroll 按每笔 swipe 统一加一次
            self.hdc_input.send_scroll(nx, ny, tx, ty)
            return
        if tx == 0.0 and ty == 0.0:
            return
        from input_hdc import scroll_segment, wheel_page_bias

        tx, ty = wheel_page_bias(tx, ty)
        x1, x2 = scroll_segment(nx, tx)
        y1, y2 = scroll_segment(ny, ty)
        for cmd, x, y in (
                (protocol.CMD_TOUCH_DOWN, x1, y1),
                (protocol.CMD_TOUCH_MOVE, x2, y2),
                (protocol.CMD_TOUCH_UP, x2, y2)):
            self._send_control(protocol.Protocol.control_touch(cmd, x, y))

    # -- 未聚焦滚轮（低层鼠标钩子） --------------------------------------

    def _on_wheel_unfocus_toggled(self, _checked):
        self._update_wheel_hook_state()

    def _wheel_hook_filter(self, x, y):
        """钩子线程调用：返回 (hwnd, swallow)；0=完全放行。

        画面内吞掉滚轮只滚设备；画面外注入设备但放行，同步滚当前窗口。
        """
        state = self._wheel_hook_state
        if state is None:
            return 0
        hwnd, x0, y0, x1, y1 = state
        inside = x0 <= x <= x1 and y0 <= y <= y1
        return (hwnd, inside)

    def _emit_hook_wheel(self, x, y, horizontal, delta):
        self.bridge.wheel_input.emit(int(x), int(y), int(horizontal), int(delta))

    def _update_wheel_hook_state(self):
        """缓存投屏画面内容区（物理像素）供钩子线程命中；不可用时置 None。"""
        state = None
        if (self._mouse_watcher is not None
                and self.wheel_unfocus_check.isChecked()
                and self._session_connected
                and self.video_window is not None
                and self.video_window.isVisible()
                and not self._closing):
            video = self.video_window.video
            pw, ph = video._src_size
            if pw > 0 and ph > 0:
                hwnd = int(self.video_window.winId())
                rect = get_window_rect(hwnd)
                if rect is not None:
                    left, top, right, bottom = rect
                    ww, wh = right - left, bottom - top
                    if ww > 1 and wh > 1:
                        scale = min(ww / float(pw), wh / float(ph))
                        cw = max(1, int(pw * scale))
                        ch = max(1, int(ph * scale))
                        x0 = left + (ww - cw) // 2
                        y0 = top + (wh - ch) // 2
                        state = (hwnd, x0, y0, x0 + cw, y0 + ch)
        self._wheel_hook_state = state

    def _on_hook_wheel(self, x, y, horizontal, delta):
        """GUI 线程处理钩子吞掉的滚轮：折算为手势，与原生滚轮一致。

        光标在画面内按指针处滚动并记录位置；在画面外沿用最后停留位置
        （无记录则画面中心），事件放行给当前窗口实现同步滚。
        """
        state = self._wheel_hook_state
        if state is None or self.video_window is None:
            return
        _hwnd, x0, y0, x1, y1 = state
        if self.video_window.video._pressed:
            return
        if x0 <= x <= x1 and y0 <= y <= y1:
            nx = min(max((x - x0) / float(max(1, x1 - x0)), 0.0), 1.0)
            ny = min(max((y - y0) / float(max(1, y1 - y0)), 0.0), 1.0)
            self._last_wheel_pos = (nx, ny)
        else:
            nx, ny = self._last_wheel_pos
        if horizontal:
            # WM_MOUSEHWHEEL 正值=向右；Qt angleDelta.x 取反，与其保持一致
            dx = -(delta / 120.0)
            dy = 0.0
        else:
            dx = 0.0
            dy = delta / 120.0
        ty = max(-WHEEL_MAX_FRAC, min(WHEEL_MAX_FRAC, dy * WHEEL_STEP_FRAC))
        tx = max(-WHEEL_MAX_FRAC, min(WHEEL_MAX_FRAC, -dx * WHEEL_STEP_FRAC))
        if tx == 0.0 and ty == 0.0:
            return
        self._on_video_wheel(nx, ny, tx, ty)

    def eventFilter(self, obj, event):
        if (obj is self.video_window
                and event.type() in (QEvent.Type.Move, QEvent.Type.Resize,
                                     QEvent.Type.Show, QEvent.Type.Hide)):
            self._update_wheel_hook_state()
            if (event.type() in (QEvent.Type.Move, QEvent.Type.Resize)
                    and not self.video_window.isFullScreen()):
                self._geom_save_timer.start()
        return super().eventFilter(obj, event)

    def _bg(self, target, *args):
        thread = threading.Thread(target=target, args=args, daemon=True)
        thread.start()

    # ------------------------------------------------------------------
    # window state / standalone screen window
    # ------------------------------------------------------------------
    def _probe_hdc(self):
        try:
            path = check_device.find_hdc()
        except RuntimeError:
            log.info(
                "未自动定位 hdc：请填写完整路径，或把 hdc.exe 放到 SDK "
                "toolchains / 程序同目录"
            )
            return
        log.info("自动定位 hdc: %s", path)
        if not self.hdc_edit.text().strip():
            self.hdc_edit.setText(path)

    def _set_link_state(self, level, text):
        self.titlebar.set_link_state(level, text)
        self.state_label.setText(text)

    def _show_video(self):
        if self.video_window is None:
            return
        self._hidden_pending = False
        self.video_window.show()
        self.video_window.raise_()
        self.video_window.activateWindow()

    def _toggle_video_window(self):
        if self.video_window is None:
            return
        if self.video_window.isVisible():
            self.video_window.hide()
        else:
            self._show_video()

    def _hide_video_window(self):
        if self.video_window is None:
            return
        if self.video_window.isFullScreen():
            self.video_window.exit_fullscreen()
        self.video_window.hide()

    def _on_video_visibility(self, visible):
        self.btn_show_video.setText("隐藏投屏窗" if visible else "显示投屏窗")
        self._sync_tray_menu()
        self._update_wheel_hook_state()

    def _on_opacity_changed(self, value):
        value = max(30, min(100, int(value)))
        if self.opacity_spin.value() != value:
            self.opacity_spin.blockSignals(True)
            self.opacity_spin.setValue(value)
            self.opacity_spin.blockSignals(False)
        if self.opacity_slider.value() != value:
            self.opacity_slider.blockSignals(True)
            self.opacity_slider.setValue(value)
            self.opacity_slider.blockSignals(False)
        if self.video_window is not None:
            self.video_window.setWindowOpacity(value / 100.0)

    def _on_on_top_toggled(self, checked):
        if self.video_window is None:
            return
        was_visible = self.video_window.isVisible()
        self.video_window.setWindowFlag(
            Qt.WindowStaysOnTopHint, bool(checked))
        if was_visible:
            self.video_window.show()

    def _on_connected(self, kind):
        if not self._want_session or self._stopping or self._closing:
            # 停止/退出已发起：迟到的 connected 不再恢复画面与控制
            return
        self._session_connected = True
        label = "已连接（%s）" % ("无线" if kind == "wireless" else "USB")
        self._set_link_state("connected", label)
        # 失败计数不在这里清零：会话是否健康在断开时评估。
        # 否则「连上后立刻 EOF」的僵尸会话永远清计数，自动拉起不会触发。
        self.video_window.set_placeholder("")
        # 待恢复（侧键/「–」隐藏中）不弹窗：连接照常，侧键恢复时再显示
        if not self._hidden_pending:
            self._show_video()
        self._update_wheel_hook_state()
        self._adapt_reset(kind)
        self._sync_buttons()

    def _on_bitrate_changed(self, value):
        self._auto_bitrate_target = int(value)
        # 手动改目标即尊重用户意图：重置学到的上限与冻结状态
        self._auto_bitrate_ceiling = self._auto_bitrate_target
        self._auto_bitrate_frozen = False
        self._auto_bitrate_pending_down = None
        if not self._session_connected or self._auto_bitrate_eff <= 0:
            return
        if self._auto_bitrate_target < self._auto_bitrate_eff:
            self._adapt_apply(self._auto_bitrate_target, "目标下调")
        # 目标调高时不立即下发（避免重新顶满链路），由 _adapt_step 试探上调

    def _send_bitrate(self, kbps, note=""):
        """把码率值作为 0x11 VIDEO_PARAM 发给设备端编码器。

        HAP 部署下这是码率唯一的下发途径（service.ets 默认值仅作初始值）；
        走 TCP 直连（runner.send），不能走 _send_control（HAP 下进 hdc_input）。
        """
        runner = self.runner
        if runner is None or getattr(runner, "_session", None) is None:
            return False
        kbps = int(kbps)
        if runner.send(protocol.Protocol.set_bitrate(kbps * 1000)):
            msg = "已下发码率 %d Kbps" % kbps
            if note:
                msg += "（%s，目标 %d）" % (note, self._auto_bitrate_target)
            log.info(msg)
            self.bridge.log.emit("[视频] " + msg)
            return True
        return False

    def _adapt_reset(self, kind):
        """连接建立：无线从保守值起步，USB 直接用目标值。"""
        target = max(1, int(self.bitrate_spin.value()))
        self._auto_bitrate_kind = kind if kind in ("wireless", "usb") else "wireless"
        self._auto_bitrate_target = target
        if self._auto_bitrate_kind == "wireless":
            eff = min(target, AUTO_BITRATE_WIRELESS_START_KBPS)
        else:
            eff = target
        self._auto_bitrate_eff = eff
        self._auto_bitrate_ceiling = target
        self._auto_bitrate_frozen = False
        self._auto_bitrate_pending_down = None
        self._auto_bitrate_hold_until = time.monotonic() + 3.0
        self._auto_bitrate_good_since = 0.0
        self._adapt_apply(eff, "连接初始")

    def _adapt_clear(self):
        self._auto_bitrate_kind = None
        self._auto_bitrate_target = 0
        self._auto_bitrate_eff = 0
        self._auto_bitrate_ceiling = 0
        self._auto_bitrate_frozen = False
        self._auto_bitrate_pending_down = None
        self._auto_bitrate_hold_until = 0.0
        self._auto_bitrate_good_since = 0.0

    def _adapt_apply(self, kbps, reason):
        kbps = int(kbps)
        if kbps <= 0:
            return
        old = self._auto_bitrate_eff
        if kbps == old and reason != "连接初始":
            return
        self._auto_bitrate_eff = kbps
        note = reason if reason == "连接初始" else "%s %d→%d" % (reason, old, kbps)
        if not self._send_bitrate(kbps, note):
            # 会话已不在：保留状态，等断开回调清掉
            return
        if reason != "连接初始":
            self._auto_bitrate_hold_until = (
                time.monotonic() + AUTO_BITRATE_HOLD_S)
        self._auto_bitrate_good_since = 0.0

    def _adapt_step(self, p50_ms, samples, skipping=False):
        """按端到端延迟调整有效码率；由 _update_stats 每秒（GUI 线程）调用。"""
        if (not self._session_connected or self._closing
                or self._auto_bitrate_eff <= 0 or self._auto_bitrate_target <= 0
                or self._auto_bitrate_frozen):
            return
        if (p50_ms is None or samples < AUTO_BITRATE_MIN_SAMPLES
                or p50_ms > AUTO_BITRATE_MAX_SANE_MS):
            self._auto_bitrate_good_since = 0.0
            return
        now = time.monotonic()
        if now < self._auto_bitrate_hold_until:
            return
        eff = self._auto_bitrate_eff
        target = self._auto_bitrate_target
        floor = min(AUTO_BITRATE_MIN_KBPS, target)
        if skipping:
            # 追帧中积压仍在排空（刚降档也未必见效）：不评估降档效果、
            # 不冻结，按高延迟继续降档。
            self._auto_bitrate_pending_down = None
            self._auto_bitrate_good_since = 0.0
            if p50_ms < AUTO_BITRATE_HIGH_MS:
                return
        elif self._auto_bitrate_pending_down is not None:
            before_eff, before_p50 = self._auto_bitrate_pending_down
            self._auto_bitrate_pending_down = None
            if (p50_ms >= AUTO_BITRATE_HIGH_MS
                    and p50_ms > before_p50 * AUTO_BITRATE_NO_EFFECT_RATIO):
                # 降了码率延迟还没改善：瓶颈不在带宽（如解码/链路外因素），
                # 继续下调只会牺牲画质；冻结自动调整，保持当前码率。
                self._auto_bitrate_frozen = True
                self._auto_bitrate_ceiling = eff
                msg = ("降码率未改善延迟（p50 %.0f→%.0f ms，%d→%d Kbps），"
                       "判定瓶颈不在带宽，保持 %d Kbps 不再自动调整"
                       % (before_p50, p50_ms, before_eff, eff, eff))
                log.info(msg)
                self.bridge.log.emit("[视频] " + msg)
                return
        if p50_ms >= AUTO_BITRATE_HIGH_MS:
            ratio = (AUTO_BITRATE_PANIC_RATIO if p50_ms >= AUTO_BITRATE_PANIC_MS
                     else AUTO_BITRATE_DEC_RATIO)
            new = max(floor, int(eff * ratio))
            if new < eff:
                if not skipping:
                    self._auto_bitrate_pending_down = (eff, p50_ms)
                self._auto_bitrate_ceiling = max(1, min(
                    self._auto_bitrate_ceiling,
                    int(eff * AUTO_BITRATE_CEIL_RATIO)))
                self._adapt_apply(
                    new, ("追帧 p50 %.0f ms 偏高" if skipping
                          else "p50 %.0f ms 偏高") % p50_ms)
        elif (p50_ms <= AUTO_BITRATE_LOW_MS
              and eff < min(target, self._auto_bitrate_ceiling)):
            if self._auto_bitrate_good_since <= 0.0:
                self._auto_bitrate_good_since = now
            elif now - self._auto_bitrate_good_since >= AUTO_BITRATE_UP_AFTER_S:
                new = min(target, self._auto_bitrate_ceiling,
                          int(eff * AUTO_BITRATE_UP_RATIO))
                if new > eff:
                    self._adapt_apply(
                        new, "p50 %.0f ms 健康试探上调" % p50_ms)
        else:
            self._auto_bitrate_good_since = 0.0

    def _on_disconnected(self, info):
        self._session_connected = False
        # 新会话重建解码器上下文并重新等待 0x06 显示信息
        self._last_sps = b""
        self._last_pps = b""
        self._display_info = None
        if self.decoder is not None:
            try:
                self.decoder.set_display_info(0, 0, 0)
            except Exception:  # noqa: BLE001 - 清显示信息失败不影响重连
                pass
        self._adapt_clear()
        self._update_wheel_hook_state()
        retrying = self._want_session
        if info:
            duration, rx_bytes, video_frames = info
            healthy = duration >= 10.0 and rx_bytes > 0
            log.info(
                "会话结束：存活 %.1f s，收 %d B / %d 视频帧%s",
                duration, rx_bytes, video_frames,
                "（健康）" if healthy else "（异常短命）")
            if retrying:
                # 只有重连循环中的断线才计入拉起判断；手动停止的短会话不累计
                self._connect_fail_count = 0 if healthy else self._connect_fail_count + 1
        if self._stopping:
            return
        if retrying:
            self._set_link_state("warn", "已断开，正在重连…")
            self.video_window.set_placeholder("已断开，正在自动重连…")
            if self._connect_fail_count >= 2:
                self._maybe_autostart()
                self.video_window.set_placeholder(
                    "已断开，正在尝试拉起手机端 App…")
        else:
            self._want_session = False
            self._set_link_state("idle", "已断开")
            self.video_window.set_placeholder("已断开")
            self._hide_video_window()
            self._sync_buttons()

    def _tray_popup_visible(self):
        # 两窗隐藏（含待恢复、仅托盘图标状态）时不弹气泡，静默重连
        return bool(self.isVisible() or (
            self.video_window is not None and self.video_window.isVisible()))

    def _on_tray_msg(self, title, msg):
        now = time.monotonic()
        if now - self._last_tray_msg < 30.0:
            return
        if self.tray is None or not self._tray_popup_visible():
            return
        self._last_tray_msg = now
        if (self._want_session and not self._session_connected
                and not self._stopping):
            title = title + "（点击取消重连）"
        self.tray.showMessage(
            title, str(msg)[:180], QSystemTrayIcon.Information, 5000)

    def _on_tray_message_clicked(self):
        # 气泡点击只在断线重连中有意义：停止重连/自动拉起，不关闭手机端 App
        if (not self._want_session or self._session_connected
                or self._stopping or self._closing):
            return
        self._cancel_reconnect()

    # ------------------------------------------------------------------
    # system tray / global side buttons
    # ------------------------------------------------------------------
    @staticmethod
    def _make_tray_icon():
        pix = QPixmap(32, 32)
        pix.fill(Qt.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#3b82f6"))
        painter.drawRoundedRect(3, 2, 26, 28, 6, 6)
        painter.setBrush(QColor("#0d0f13"))
        painter.drawRoundedRect(7, 6, 18, 16, 3, 3)
        painter.end()
        return QIcon(pix)

    def _init_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            log.warning("系统托盘不可用，最小化将回退到任务栏")
            return
        self.tray = QSystemTrayIcon(self._make_tray_icon(), self)
        self.tray.setToolTip("OHScrcpy")
        menu = QMenu()
        self.tray_action_main = QAction("主控界面", menu)
        self.tray_action_main.setCheckable(True)
        self.tray_action_main.setChecked(True)
        self.tray_action_main.triggered.connect(self._on_tray_main_toggled)
        menu.addAction(self.tray_action_main)
        self.tray_action_video = QAction("投屏窗", menu)
        self.tray_action_video.setCheckable(True)
        self.tray_action_video.triggered.connect(self._on_tray_video_toggled)
        menu.addAction(self.tray_action_video)
        menu.addSeparator()
        quit_action = QAction("退出", menu)
        quit_action.triggered.connect(self.close)
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.messageClicked.connect(self._on_tray_message_clicked)
        self.tray.show()

    def _sync_tray_menu(self):
        if self.tray is None:
            return
        self.tray_action_main.setChecked(self.isVisible())
        self.tray_action_video.setChecked(
            self.video_window is not None and self.video_window.isVisible())
        # 延迟一帧：托盘菜单触发的隐藏要在菜单收尾后再移除图标
        QTimer.singleShot(0, self._apply_tray_visibility)

    def _apply_tray_visibility(self):
        if self.tray is None or self._closing:
            return
        # 仅「隐藏待恢复」时随窗隐藏；其余时候保持可见（任一窗口可见，
        # 或两窗都没开时的常驻入口）
        want = not self._hidden_pending
        if self.tray.isVisible() != want:
            self.tray.setVisible(want)

    def showEvent(self, event):  # noqa: N802 - Qt override
        super().showEvent(event)
        self._sync_tray_menu()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_main_window()

    def _on_tray_main_toggled(self, checked):
        if checked:
            self._show_main_window()
        else:
            self.hide()
            self._sync_tray_menu()

    def _on_tray_video_toggled(self, checked):
        if self.video_window is None:
            return
        if checked:
            self._show_video()
        else:
            self.video_window.hide()
        self._sync_tray_menu()

    def _show_main_window(self, foreground=True):
        self._hidden_pending = False
        if self.isMinimized() or not self.isVisible():
            # 侧键唤回时不抢前台：普通层出现，投屏窗保持置顶
            self.setAttribute(Qt.WA_ShowWithoutActivating, not foreground)
            if self.isMinimized():
                self.showNormal()
            else:
                self.show()
            self.setAttribute(Qt.WA_ShowWithoutActivating, False)
            if not foreground:
                # 唤回时可见但不抢焦点；不能 lower()，否则会被前台最大化窗口盖住
                self.raise_()
        if foreground:
            self.raise_()
            self.activateWindow()
        self._sync_tray_menu()

    def hide_to_tray(self):
        if self.tray is None:
            self.showMinimized()
            return
        video_visible = (
            self.video_window is not None and self.video_window.isVisible())
        if video_visible:
            # 投屏窗还开着：只收主控，投屏窗与托盘照旧（不进待恢复）
            self.hide()
            log.info("主控已隐藏（投屏窗仍显示，托盘图标保留）")
        else:
            # 两窗全隐：进入待恢复，托盘随之隐藏，侧键可原样唤回主控
            self._hidden_pending = True
            self._main_was_visible = self.isVisible()
            self._video_was_visible = False
            self.hide()
            log.info("主控已隐藏（两窗全不可见，托盘图标同步隐藏）；"
                     "鼠标侧键可原样唤回")
        self._sync_tray_menu()

    def _toggle_windows_visibility(self):
        main_visible = self.isVisible()
        video_visible = (
            self.video_window is not None and self.video_window.isVisible())
        tray_visible = self.tray is not None and self.tray.isVisible()
        if main_visible or video_visible or tray_visible:
            log.info("侧键切换：隐藏（主控%s，投屏窗%s，托盘%s）",
                     "可见" if main_visible else "已隐藏",
                     "可见" if video_visible else "已隐藏",
                     "可见" if tray_visible else "已隐藏")
            self._hidden_pending = True
            self._main_was_visible = main_visible
            self._video_was_visible = video_visible
            if video_visible:
                if self.video_window.isFullScreen():
                    self.video_window.exit_fullscreen()
                self.video_window.hide()
            if main_visible:
                self.hide()
        elif self._hidden_pending:
            main_was = self._main_was_visible
            video_was = self._video_was_visible
            self._hidden_pending = False
            self._main_was_visible = False
            self._video_was_visible = False
            log.info("侧键切换：恢复（主控%s，投屏窗%s）",
                     "恢复" if main_was else "保持隐藏",
                     "恢复" if video_was else "保持隐藏")
            if main_was:
                self._show_main_window(foreground=False)
            if video_was and self.video_window is not None:
                self._show_video()
        else:
            log.info("侧键切换：无可见窗口与托盘，忽略")
        self._sync_tray_menu()

    def mousePressEvent(self, event):
        # 无边框窗口的边缘拖拽缩放（Qt6 原生 startSystemResize）
        if (
            event.button() == Qt.LeftButton
            and not self.isMaximized()
            and not self.isFullScreen()
        ):
            pos = event.position().toPoint()
            edges = Qt.Edges()
            if pos.x() <= self._RESIZE_MARGIN:
                edges |= Qt.LeftEdge
            if pos.x() >= self.width() - self._RESIZE_MARGIN:
                edges |= Qt.RightEdge
            if pos.y() <= self._RESIZE_MARGIN:
                edges |= Qt.TopEdge
            if pos.y() >= self.height() - self._RESIZE_MARGIN:
                edges |= Qt.BottomEdge
            if edges:
                handle = self.windowHandle()
                if handle is not None:
                    handle.startSystemResize(edges)
        super().mousePressEvent(event)

    # ------------------------------------------------------------------
    # device / server actions (worker threads)
    # ------------------------------------------------------------------
    def _browse_binary(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择设备端二进制", os.path.dirname(self.bin_edit.text() or ROOT_DIR)
        )
        if path:
            self.bin_edit.setText(path)

    def _browse_hap(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 HAP", os.path.dirname(self.hap_edit.text() or ROOT_DIR),
            "HAP 文件 (*.hap);;所有文件 (*)",
        )
        if path:
            self.hap_edit.setText(path)

    def _deploy_mode(self):
        idx = self.deploy_combo.currentIndex()
        return ("auto", "binary", "hap")[idx] if 0 <= idx <= 2 else "auto"

    def _refresh_targets(self):
        if self._busy:
            return
        self._set_busy(True)
        hdc = self._hdc()

        def work():
            targets = []
            try:
                targets, raw, rc = check_device.list_targets(hdc)
                if rc != 0:
                    self.bridge.snack.emit("hdc list targets 失败: %s"
                                           % (raw or "").strip())
            except Exception as exc:  # noqa: BLE001
                self.bridge.snack.emit("刷新失败: %s" % exc)
            self.bridge.targets.emit(targets)
            self.bridge.busy.emit(False)

        self._bg(work)

    def _wireless_connect(self):
        if self._busy:
            return
        addr = self._wireless_addr()
        if not addr:
            self.bridge.snack.emit("请先填写无线调试地址（设备上的 IP:端口）")
            return
        self._set_busy(True)
        hdc = self._hdc()

        def work():
            targets = []
            target = None
            try:
                target = device_link.wireless_connect(hdc, addr)
                targets, _, _ = check_device.list_targets(hdc)
            except Exception as exc:  # noqa: BLE001
                self.bridge.log.emit("[gui][ERROR] 无线连接异常: %s" % exc)
            self.bridge.targets.emit(targets)
            if target:
                self.bridge.select_target.emit(target)
                self.bridge.snack.emit("无线连接成功: %s" % target)
            else:
                self.bridge.snack.emit("无线连接失败（详见日志），将自动回退 USB")
            self.bridge.busy.emit(False)

        self._bg(work)

    def _on_targets(self, targets):
        current = self.target_combo.currentText()
        self.target_combo.clear()
        self.target_combo.addItem("(自动选择)")
        for target in targets:
            self.target_combo.addItem(target)
        idx = self.target_combo.findText(current)
        if idx > 0:
            self.target_combo.setCurrentIndex(idx)

    def _select_target(self, target):
        idx = self.target_combo.findText(target)
        if idx >= 0:
            self.target_combo.setCurrentIndex(idx)

    def _build_server_args(self):
        args = ["--fps %d" % self.fps_spin.value(),
                "--bitrate %d" % (self.bitrate_spin.value() * 1000)]
        width = self.w_spin.value()
        height = self.h_spin.value()
        if width > 0 and height > 0:
            args += ["--width %d" % width, "--height %d" % height]
        source = self.audio_combo.currentIndex()
        if source == 2:
            args.append("--audio off")
        elif source == 1:
            args.append("--audio-source mic")
        return " ".join(args)

    def _start(self):
        if self._busy:
            return
        if self.runner_thread is not None and self.runner_thread.is_alive():
            self.bridge.snack.emit("投屏会话仍在结束，请稍候再试")
            return
        mode = self._deploy_mode()
        binary = self.bin_edit.text().strip()
        hap = self.hap_edit.text().strip()
        if mode in ("binary", "auto") and (not binary or not os.path.isfile(binary)):
            if mode == "binary":
                self.bridge.snack.emit("二进制不存在: %s（先构建设备端）" % binary)
                return
            self.bridge.log.emit("[server] 二进制不存在，自动模式将直接尝试 HAP")
        self._set_busy(True)
        hdc = self._hdc()
        wireless = self._wireless_addr()
        serial = self._selected_usb_serial()
        port = self.remote_spin.value()
        self._sync_log_collector()
        server_args = self._build_server_args()
        hap_sig = self._hap_installed_sig

        def work():
            try:
                target, kind = device_link.resolve_target(
                    hdc=hdc, wireless_addr=wireless, serial=serial
                )
            except Exception as exc:  # noqa: BLE001 - hdc/subprocess surprises
                self.bridge.server_started.emit(False, "设备解析失败: %s" % exc)
                return
            prefix = "[%s] " % ("无线" if kind == "wireless" else "USB")
            ok, msg = False, ""
            used = "none"
            if mode in ("binary", "auto") and binary and os.path.isfile(binary):
                try:
                    ok, msg = server_ctl.push_and_start(
                        binary, hdc=hdc, serial=target, port=port,
                        server_args=server_args,
                    )
                except Exception as exc:  # noqa: BLE001
                    ok, msg = False, "推送/启动异常: %s" % exc
                if ok:
                    used = "binary"
                elif mode == "auto":
                    self.bridge.log.emit(
                        "[server] 二进制方案失败，自动回退 HAP 方案…")
            if mode == "hap" or (mode == "auto" and used == "none"):
                try:
                    ok2, msg2, sig = server_ctl.ensure_hap(
                        hap, hdc=hdc, serial=target, installed_sig=hap_sig)
                except Exception as exc:  # noqa: BLE001
                    ok2, msg2, sig = False, "HAP 部署异常: %s" % exc, ""
                if sig and sig != hap_sig:
                    self.bridge.hap_installed.emit(sig)
                if ok2:
                    ok, msg = True, msg2
                    used = "hap"
                elif mode == "hap" or used == "none":
                    ok, msg = ok2, msg2
            self._deployed_mode = used
            self._deployed_target = target
            tag = "[HAP] " if used == "hap" else (
                "[二进制] " if used == "binary" else "")
            self.bridge.server_started.emit(ok, prefix + tag + msg)

        self._bg(work)

    def _on_hap_installed(self, sig):
        if sig and sig != self._hap_installed_sig:
            self._hap_installed_sig = sig
            self._save_settings()

    def _on_server_started(self, ok, message):
        self._set_busy(False)
        self.bridge.log.emit(("[server] " if ok else "[server][ERROR] ") + message)
        self.bridge.snack.emit(message if len(message) <= 120 else message[:120] + "…")
        if not ok:
            hdc_input = self.hdc_input
            self.hdc_input = None
            self._hap_mode = False
            if hdc_input is not None:
                self._bg(hdc_input.close)
            return
        self._connect()

    def _stop(self):
        if self._busy:
            return
        # 点击瞬间即门控：不再注入、不再重连/自动拉起、投屏窗立即关闭
        self._want_session = False
        self._session_connected = False
        self._adapt_clear()
        self._stopping = True
        if self.stop_event is not None:
            self.stop_event.set()
        self._video_was_visible = False
        self._hide_video_window()
        self._update_wheel_hook_state()
        self.video_window.set_placeholder("已停止")
        hap_mode = (self._hap_mode or self._deployed_mode == "hap"
                    or self._deploy_mode() == "hap")
        deployed = self._deployed_mode is not None
        target = (self._deployed_target or self._selected_target()
                  or self._wireless_addr())
        hdc = self._hdc()
        hdc_input = self.hdc_input
        self.hdc_input = None
        self._hap_mode = False
        runner_thread = self.runner_thread
        self._set_link_state("idle", "正在停止…")
        self._set_busy(True)

        def work():
            if hdc_input is not None:
                try:
                    hdc_input.close()
                except Exception as exc:  # noqa: BLE001
                    log.warning("关闭输入后端异常: %s", exc)
            ok, msg = False, ""
            try:
                if hap_mode or not deployed:
                    ok, msg = server_ctl.stop_hap(hdc=hdc, serial=target)
                    if not ok and not deployed:
                        ok, msg = server_ctl.stop_server(hdc=hdc, serial=target)
                else:
                    ok, msg = server_ctl.stop_server(hdc=hdc, serial=target)
            except Exception as exc:  # noqa: BLE001
                ok, msg = False, "停止手机端服务失败: %s" % exc
            if runner_thread is not None and runner_thread.is_alive():
                runner_thread.join(timeout=3.0)
            self.bridge.stopped.emit(ok, msg)

        self._bg(work)

    def _cancel_reconnect(self):
        """托盘气泡点击：停止重连与自动 aa start，不关闭手机端 App。"""
        if (self._busy or self._stopping or not self._want_session
                or self._session_connected):
            return
        log.info("已取消重连（保持手机端 App 运行，点「启动投屏」可重新连接）")
        self._want_session = False
        self._session_connected = False
        self._adapt_clear()
        self._stopping = True
        if self.stop_event is not None:
            self.stop_event.set()
        self._video_was_visible = False
        self._hide_video_window()
        self._update_wheel_hook_state()
        self.video_window.set_placeholder("已取消重连")
        self._set_link_state("idle", "已取消重连")
        self._set_busy(True)
        runner_thread = self.runner_thread

        def work():
            if runner_thread is not None and runner_thread.is_alive():
                runner_thread.join(timeout=5.0)
            self.bridge.stopped.emit(True, "已取消重连")

        self._bg(work)

    def _on_stopped(self, ok, message):
        self._set_busy(False)
        self.bridge.log.emit(("[server] " if ok else "[server][ERROR] ") + message)
        self.bridge.snack.emit(message if len(message) <= 120 else message[:120] + "…")
        self._stopping = False
        self._deployed_mode = None
        self._deployed_target = None
        if self.runner_thread is None or not self.runner_thread.is_alive():
            self.runner = None
            self.stop_event = None
            self.runner_thread = None
        self._set_link_state(
            "idle" if ok else "error",
            "已取消重连" if (ok and message == "已取消重连")
            else ("已停止" if ok else "停止失败"))
        self._sync_buttons()

    # ------------------------------------------------------------------
    # session actions
    # ------------------------------------------------------------------
    def _reset_stats(self):
        with self._stats_lock:
            self._recv_count = 0
            self._last_recv_count = 0
            self._last_dec_count = (
                self.decoder.frames_decoded if self.decoder is not None else 0
            )
            self._first_pts = None
            self._first_recv_mono = None
            self._lat_sum = 0.0
            self._lat_n = 0
            self._last_stats_t = time.monotonic()
            self._frame_w = 0
            self._frame_h = 0
        self._warned_no_config = False

    def _connect(self):
        if self.runner_thread is not None and self.runner_thread.is_alive():
            self.bridge.snack.emit("已有会话在运行或正在断开，请稍候")
            return
        if self.decoder is None:
            try:
                self.decoder = create_decoder("auto", None)
            except DecodeError as exc:
                QMessageBox.critical(self, "解码器不可用", str(exc))
                return
        self._ensure_audio()
        self._want_session = True
        self._stopping = False
        self._session_connected = False
        self._connect_fail_count = 0
        self._update_wheel_hook_state()
        self._sync_log_collector()
        # 在 _reset_stats 清空尺寸缓存前确保注入后端就绪（可复用上次 0x02 尺寸）
        self._ensure_input_backend()
        self._reset_stats()
        self.stop_event = threading.Event()
        self.runner = SessionRunner(
            self.stop_event,
            _Hooks(self),
            hdc=self._hdc(),
            serial=self._selected_usb_serial(),
            wireless_addr=self._wireless_addr(),
            local_port=self.port_spin.value(),
            remote_port=self.remote_spin.value(),
        )
        self.runner_thread = threading.Thread(
            target=self.runner.run, name="gui-session", daemon=True
        )
        self.runner_thread.start()
        self._set_link_state("connecting", "连接中…")
        self.video_window.set_placeholder("连接中，等待画面…")
        self._sync_buttons()

    def _on_connect_failed(self, exc):
        del exc
        if not self._want_session or self._stopping:
            return
        self._connect_fail_count += 1
        self._maybe_autostart()

    def _maybe_autostart(self):
        """连续连接失败/短命会话时自动 aa start 拉起手机端 App（最后兜底）。

        触发来源有两处：create_connection 抛错（on_connect_failed），以及
        「连上即断」的短命会话（on_disconnected）。两处共用 15s 节流与锁。
        """
        if not self._want_session or self._stopping:
            return
        if self._is_binary_backend() or self._connect_fail_count < 2:
            return
        now = time.monotonic()
        if now - self._last_autostart < 15.0:
            return
        if not self._autostart_lock.acquire(blocking=False):
            return
        self._last_autostart = now
        msg = "连不上设备端服务，正在自动拉起手机端 App…"
        self.bridge.snack.emit(msg)
        self.bridge.tray_msg.emit("OHScrcpy 连接中断", msg)
        hdc = self._hdc()
        serial = (self._deployed_target or self._selected_usb_serial()
                  or self._selected_target() or self._wireless_addr())
        self._bg(self._autostart_worker, hdc, serial)

    def _autostart_worker(self, hdc, serial):
        try:
            alive = False
            try:
                alive = server_ctl.is_hap_running(hdc, serial)
            except Exception:  # noqa: BLE001
                pass
            ok, msg = server_ctl.start_hap(hdc=hdc, serial=serial)
            if not ok and serial:
                ok, msg = server_ctl.start_hap(hdc=hdc, serial=None)
            if ok and alive:
                msg = "手机端 App 原存活但服务未监听，已拉前台——请检查录屏授权"
            elif ok:
                msg = "已自动拉起手机端 App，等待重连；若手机弹出录屏授权请点“允许”"
            self.bridge.log.emit(("[gui] " if ok else "[gui][ERROR] ") + msg)
            self.bridge.snack.emit(msg)
            self.bridge.tray_msg.emit(
                "OHScrcpy 已拉起手机端 App" if ok else "OHScrcpy 自动拉起失败",
                msg)
        except Exception as exc:  # noqa: BLE001 - never break the reconnect loop
            log.error("自动拉起手机端 App 异常: %s", exc)
        finally:
            self._autostart_lock.release()

    # ------------------------------------------------------------------
    # data hooks (receiver thread)
    # ------------------------------------------------------------------
    def configure_decoder(self, width, height, sps, pps):
        if self.decoder is None:
            try:
                self.decoder = create_decoder("auto", None)
            except DecodeError as exc:
                log.error("解码器不可用: %s", exc)
                return
        sps = bytes(sps)
        pps = bytes(pps)
        if sps != self._last_sps or pps != self._last_pps:
            try:
                self.decoder.configure(width, height, sps, pps)
            except DecodeError as exc:
                log.error("解码器配置失败: %s", exc)
                return
            self._last_sps, self._last_pps = sps, pps
        with self._stats_lock:
            self._frame_w, self._frame_h = width, height
        if self.hdc_input is not None:
            disp = self._display_info
            if disp is not None:
                self.hdc_input.set_screen(disp[0], disp[1])
            else:
                self.hdc_input.set_screen(width, height)
        # 交给 GUI 线程同步源尺寸/窗口朝向；0x06 到达时以显示逻辑尺寸为准
        self._pending_source_size = (width, height)

    def on_display_info(self, width, height, rotation):
        """0x06 显示信息（接收线程）：显示逻辑尺寸 + 相对会话起始的旋转角。"""
        if width <= 0 or height <= 0:
            return
        self._display_info = (width, height, rotation)
        if self.decoder is not None:
            self.decoder.set_display_info(width, height, rotation)
        if self.hdc_input is not None:
            self.hdc_input.set_screen(width, height)
        self._pending_source_size = (width, height)

    def on_video_frame(self, flags, pts_ms, data):
        if self.decoder is None:
            if not self._warned_no_config:
                log.warning("先收到视频帧后收到配置包，帧被丢弃（解码器未就绪）")
                self._warned_no_config = True
            return
        self._note_frame(pts_ms)
        self.decoder.feed(data, bool(flags & protocol.FLAG_KEYFRAME), pts_ms)
        self.bridge.frame_ready.emit()

    def on_audio_config(self, rate, channels, fmt):
        player = self._ensure_audio()
        ok = player.configure(rate, channels, fmt)
        self.bridge.snack.emit(
            ("音频已启用: %d Hz x%d" % (rate, channels)) if ok
            else "音频不可用（视频不受影响）"
        )

    def on_audio_frame(self, flags, pts_ms, data):
        del flags
        if self.audio is not None:
            self.audio.feed(data, pts_ms)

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

    # ------------------------------------------------------------------
    # UI timers
    # ------------------------------------------------------------------
    def _pump_frames(self):
        if self.video_window is not None and self.video_window.isVisible():
            video = self.video_window.video
            key = (video._src_size, self.video_window.width(),
                   self.video_window.height())
            if key != self._wheel_hook_key:
                self._wheel_hook_key = key
                self._update_wheel_hook_state()
        pending = self._pending_source_size
        if pending is not None:
            self._pending_source_size = None
            if pending[0] == pending[1] and self._display_info is None:
                # 方形画布 0x02（follow_display）：显示逻辑尺寸紧随 0x06 到达，
                # 不拿方形编码尺寸去旋窗口/定尺寸
                pass
            else:
                self._sync_source_size(pending[0], pending[1])
        if self._video_auto_size_pending:
            with self._stats_lock:
                fw, fh = self._frame_w, self._frame_h
            disp = self._display_info
            if disp is not None:
                fw, fh = disp[0], disp[1]
            elif fw == fh:
                fw = 0  # 方形画布等 0x06 显示尺寸再定窗
            if fw > 0 and fh > 0:
                self._video_auto_size_pending = False
                self._auto_size_video_window(fw, fh)
        if self.decoder is None:
            return
        if self.video_window is not None and self.video_window.isVisible():
            size = self.video_window.content_size()
            if size is not None:
                # 解码线程直接缩到显示尺寸：省 GUI 线程的 resize/tobytes
                self.decoder.set_target_size(size[0], size[1])
        frame = self.decoder.get_frame()
        if frame is None or frame is self._last_frame_shown:
            return
        now = time.monotonic()
        show_delay_ms = (
            now - getattr(self.decoder, "latest_mono", now)) * 1000.0
        self._last_frame_shown = frame
        self._last_frame = frame
        if self.video_window is not None and self.video_window.isVisible():
            self.video_window.set_frame(frame)
            with self._stats_lock:
                self._show_delays.append(show_delay_ms)

    def _auto_size_video_window(self, fw, fh):
        if self.video_window is None:
            return
        screen = self.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        w = min(max(280, int(avail.width() * 0.2)), 340)
        h = int(w * fh / float(fw))
        max_h = int(avail.height() * 0.85)
        if h > max_h:
            h = max_h
            w = max(200, int(h * fw / float(fh)))
        self.video_window.resize(w, h)
        self.video_window.move(
            avail.right() - w - 16, avail.bottom() - h - 16)

    def _sync_source_size(self, fw, fh):
        """0x02 配置到达：同步源尺寸；画面与窗口方向不一致时旋转窗口。"""
        if self.video_window is None or fw <= 0 or fh <= 0:
            return
        vw = self.video_window
        vw.video.set_source_size(fw, fh)
        if vw.isFullScreen() or vw.isMaximized():
            return
        g = vw.geometry()
        if (g.width() >= g.height()) == (fw >= fh):
            return
        # 保持长边不变、按新画面比例换算短边，再夹到屏幕可用范围内
        long_edge = max(g.width(), g.height())
        if fw >= fh:
            nw = long_edge
            nh = int(round(long_edge * fh / float(fw)))
        else:
            nh = long_edge
            nw = int(round(long_edge * fw / float(fh)))
        screen = self.screen() or QApplication.primaryScreen()
        avail = screen.availableGeometry() if screen is not None else None
        if avail is not None:
            max_w = max(200, avail.width() - 32)
            max_h = max(150, int(avail.height() * 0.85))
            if nw > max_w:
                nh = max(150, int(round(nh * max_w / float(nw))))
                nw = max_w
            if nh > max_h:
                nw = max(200, int(round(nw * max_h / float(nh))))
                nh = max_h
        nw = max(200, nw)
        nh = max(150, nh)
        x = g.center().x() - nw // 2
        y = g.center().y() - nh // 2
        if avail is not None:
            x = min(max(x, avail.left() + 8),
                    max(avail.left() + 8, avail.right() - nw - 8))
            y = min(max(y, avail.top() + 8),
                    max(avail.top() + 8, avail.bottom() - nh - 8))
        vw.setGeometry(x, y, nw, nh)
        log.info("投屏窗口随画面旋转: %dx%d -> %dx%d", g.width(), g.height(),
                 nw, nh)

    def _update_stats(self):
        now = time.monotonic()
        with self._stats_lock:
            elapsed = now - self._last_stats_t
            if elapsed < 0.5:
                return
            recv_fps = (self._recv_count - self._last_recv_count) / elapsed
            dec_total = (
                self.decoder.frames_decoded if self.decoder is not None else 0
            )
            dec_fps = (dec_total - self._last_dec_count) / elapsed
            delays = sorted(self._show_delays)
            self._show_delays = []
            self._last_stats_t = now
            self._last_recv_count = self._recv_count
            self._last_dec_count = dec_total
            self._lat_sum = 0.0
            self._lat_n = 0
            # 端到端帧龄取会话层全部收帧（含追帧丢弃的帧），不再只取已显示帧
            runner = self.runner
            ages = sorted(runner.take_video_ages()) if runner is not None else []
            skipping = bool(runner is not None and runner.video_skipping)
            abs_n = len(ages)
            abs_p50 = ages[abs_n // 2] if abs_n else None
            e2e = ("端到端 p50 %.0f ms" % abs_p50
                   if abs_p50 is not None else "端到端 --")
            label = ("收包 %.0f fps | 解码 %.0f fps | %s | %dx%d"
                     % (recv_fps, dec_fps, e2e, self._frame_w, self._frame_h))
            if self._auto_bitrate_eff > 0:
                label += " | 码率 %dK" % self._auto_bitrate_eff
            self.stats_label.setText(label)
        if delays:
            p50 = delays[len(delays) // 2]
            p95 = delays[min(len(delays) - 1, int(len(delays) * 0.95))]
            e2e_log = ""
            if abs_p50 is not None:
                e2e_log = "；端到端 p50 %.0f ms" % abs_p50
            if self._auto_bitrate_eff > 0:
                e2e_log += "；码率 %d/%d Kbps" % (
                    self._auto_bitrate_eff, self._auto_bitrate_target)
            log.info(
                "显示滞后（解码完成→画面更新）p50 %.0f ms / p95 %.0f ms，"
                "本秒 %d 帧%s", p50, p95, len(delays), e2e_log)
        self._adapt_step(abs_p50, abs_n, skipping)
        if self.audio is not None and self.audio.active:
            self.audio_label.setText(
                "%d Hz x%d | 丢块 %d | 欠载 %d"
                % (self.audio.sample_rate, self.audio.channels,
                   self.audio.dropped_chunks, self.audio.underruns)
            )
        elif self.audio is not None and self.runner_thread is not None \
                and self.runner_thread.is_alive():
            self.audio_label.setText("等待音频数据（设备端未发送）")
        else:
            self.audio_label.setText("未连接")

    # ------------------------------------------------------------------
    # audio / screenshot / fullscreen
    # ------------------------------------------------------------------
    def _on_mute_toggled(self, muted):
        if self.audio is not None:
            self.audio.set_muted(muted)

    def _on_volume_changed(self, value):
        value = max(0, min(100, int(value)))
        if self.volume_spin.value() != value:
            self.volume_spin.blockSignals(True)
            self.volume_spin.setValue(value)
            self.volume_spin.blockSignals(False)
        if self.volume_slider.value() != value:
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(value)
            self.volume_slider.blockSignals(False)
        if self.audio is not None:
            self.audio.set_volume(value / 100.0)

    def _screenshot(self):
        frame = None
        if self.decoder is not None:
            frame = self.decoder.snapshot()  # 全分辨率，不受显示缩放影响
        if frame is None:
            frame = self._last_frame
        if frame is None:
            self.bridge.snack.emit("还没有画面可截图")
            return
        try:
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            name = "ohscrcpy-%s.png" % time.strftime("%Y%m%d-%H%M%S")
            path = os.path.join(SCREENSHOT_DIR, name)
            if not cv2.imwrite(path, frame):
                raise OSError("cv2.imwrite 返回失败")
        except OSError as exc:
            self.bridge.snack.emit("截图保存失败: %s" % exc)
            return
        self.bridge.log.emit("[gui] 截图已保存: %s" % path)

    def start_fake_video(self):
        """开发验证：合成动态画面代替真机，走帧泵→投屏窗完整链路。"""
        self._show_video()
        self.video_window.set_placeholder("")
        self._set_link_state("connected", "模拟画面")
        state = {"n": 0}

        def tick():
            state["n"] += 1
            n = state["n"]
            frame = np.zeros((360, 640, 3), dtype=np.uint8)
            frame[:] = (40, 30 + (n // 8) % 120, 90)
            x = (n * 8) % 560
            frame[150:210, x:x + 80] = (230, 230, 230)
            cv2.putText(frame, "FAKE VIDEO %d" % n, (20, 44),
                        cv2.FONT_HERSHEY_SIMPLEX, 1.1, (90, 220, 130), 2)
            self._last_frame = frame
            self.video_window.set_frame(frame)

        self._fake_timer = QTimer(self)
        self._fake_timer.timeout.connect(tick)
        self._fake_timer.start(33)
        log.info("模拟画面已启动（--fake-video）")

    # ------------------------------------------------------------------
    # shutdown
    # ------------------------------------------------------------------
    def closeEvent(self, event):  # noqa: N802 - Qt override
        self._closing = True
        self._want_session = False
        self._session_connected = False
        self._adapt_clear()
        self._update_wheel_hook_state()
        if getattr(self, "log_collector", None) is not None:
            self.log_collector.stop()
            self.log_collector = None
        if self.stop_event is not None:
            self.stop_event.set()
        if self._mouse_watcher is not None:
            self._mouse_watcher.stop()
            self._mouse_watcher = None
        if self.hdc_input is not None:
            self.hdc_input.close()
            self.hdc_input = None
        self._geom_save_timer.stop()
        self._save_settings()
        if self.audio is not None:
            self.audio.close()
        if self.decoder is not None:
            self.decoder.close()
        if self.video_window is not None:
            self.video_window.hide()
        if self.tray is not None:
            self.tray.hide()
        super().closeEvent(event)


def main(argv=None):
    parser = argparse.ArgumentParser(description="OHScrcpy 桌面 GUI")
    parser.add_argument("--verbose", action="store_true", help="输出调试日志")
    parser.add_argument(
        "--fake-video", action="store_true",
        help="开发用：合成模拟画面（无需真机）验证投屏窗口",
    )
    args = parser.parse_args(argv)

    logging.addLevelName(logging.WARNING, "WARN")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if args.verbose else logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(
        logging.Formatter("[%(levelname)s] %(name)s: %(message)s")
    )
    root.addHandler(console)

    app = QApplication(sys.argv[:1])
    apply_dark_theme(app)
    window = MainWindow()
    window.show()
    if args.fake_video:
        window.start_fake_video()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
