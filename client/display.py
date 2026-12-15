"""OpenCV highgui display window.

Window geometry is queried with cv2.getWindowImageRect() so mouse events
captured by pynput can be translated from screen coordinates into
normalized window coordinates. On backends where that call returns an
empty rect, mouse forwarding is disabled with a warning (keyboard keeps
working).
"""

import logging

import cv2

log = logging.getLogger("ohscrcpy.display")


class Display(object):
    def __init__(self, winname="OHScrcpy", max_width=1280, max_height=800):
        self.winname = winname
        self.max_width = max_width
        self.max_height = max_height
        self._win_created = False
        self._frame_size = (0, 0)
        self._rect = None

    def _ensure_window(self, width, height):
        if not self._win_created:
            cv2.namedWindow(self.winname, cv2.WINDOW_NORMAL)
            self._win_created = True
        display_w, display_h = self._display_size(width, height)
        cv2.resizeWindow(self.winname, display_w, display_h)
        self._frame_size = (width, height)
        log.info("显示窗口已创建: 源 %dx%d -> 窗口 %dx%d", width, height,
                 display_w, display_h)

    def _display_size(self, width, height):
        scale = min(
            self.max_width / float(width),
            self.max_height / float(height),
            2.0,
        )
        scale = max(scale, 0.1)
        return max(1, int(width * scale)), max(1, int(height * scale))

    def show(self, frame, status_lines=None):
        height, width = frame.shape[0], frame.shape[1]
        if not self._win_created or (width, height) != self._frame_size:
            self._ensure_window(width, height)
        display_w, display_h = self._display_size(width, height)
        if (display_w, display_h) != (width, height):
            interp = cv2.INTER_AREA if display_w < width else cv2.INTER_LINEAR
            image = cv2.resize(frame, (display_w, display_h), interpolation=interp)
        else:
            image = frame
        if status_lines:
            for i, line in enumerate(status_lines):
                cv2.putText(
                    image, line, (8, 20 + i * 18),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 0), 1, cv2.LINE_AA,
                )
        cv2.imshow(self.winname, image)
        self._update_rect()

    def _update_rect(self):
        try:
            rect = cv2.getWindowImageRect(self.winname)
            if rect and rect[2] > 0 and rect[3] > 0:
                self._rect = tuple(int(v) for v in rect)
        except Exception:  # noqa: BLE001 - backend differences, best effort
            pass

    @property
    def has_window(self):
        return self._win_created

    def get_window_rect(self):
        """(x, y, w, h) of the rendered image in screen coordinates, or None."""
        return self._rect

    def wait_key(self, delay_ms=1):
        try:
            return cv2.waitKey(delay_ms) & 0xFF
        except Exception:  # noqa: BLE001 - headless backends
            return 0xFF

    def is_visible(self):
        if not self._win_created:
            return False
        try:
            return cv2.getWindowProperty(self.winname, cv2.WND_PROP_VISIBLE) >= 1
        except Exception:  # noqa: BLE001
            return False

    def close(self):
        if self._win_created:
            try:
                cv2.destroyWindow(self.winname)
            except Exception:  # noqa: BLE001
                pass
            self._win_created = False
            self._frame_size = (0, 0)
            self._rect = None
