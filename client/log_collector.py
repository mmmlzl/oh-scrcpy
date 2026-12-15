"""Persistent size-capped logs for diagnosing background-session drops.

Two sinks under <ROOT>/output/logs (ROOT = exe dir when frozen, project
root in dev):

  client.log  every line shown in the GUI run-log box, stamped locally
  device.log  OHScrcpy-related hilog lines pulled from the device by a
              background loop that runs independently of the projection
              session, plus periodic collector markers (app alive / hdc
              failures).  hilog's ring buffer only keeps ~2-3 minutes of
              logs, so the loop polls every few seconds and appends.

Both files rotate by size: LOG_MAX_BYTES per file with LOG_BACKUP_COUNT
backups (at most 6 MB each by default).  Dedicated non-propagating
loggers are used so records never re-enter the root logger (whose Qt
handler feeds the GUI log box -> _append_log -> append_client_log).
"""
import logging
import logging.handlers
import os
import re
import sys
import threading
import time

import check_device

log = logging.getLogger("ohscrcpy.logcollector")

LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 2

# App tag/bundle (OHScrcpy / com.ohscrcpy.server) + system-side background
# lifecycle logs: continuous task, background task, audio freeze manager.
# Measured on device: only a handful of lines per hilog ring.
HILOG_FILTER_REGEX = (
    "ohscrcpy|OHScrcpy|ContinuousTask|continuousTask|"
    "BackgroundTask|backgroundTask|AudioBackgroundManager")
HILOG_CMD = "hilog -x -e '%s'" % HILOG_FILTER_REGEX
HAP_BUNDLE = "com.ohscrcpy.server"

_TS_RE = re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\s")
_LINE_PID_RE = re.compile(r"^\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\s+(\d+)\s")
_PS_PID_RE = re.compile(r"^\S+\s+(\d+)")

_lock = threading.Lock()
_client_logger = None
_device_logger = None
_configured_dir = None


def default_log_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    if getattr(sys, "frozen", False):
        root = os.path.dirname(os.path.abspath(sys.executable))
    else:
        root = os.path.dirname(here)
    return os.path.join(root, "output", "logs")


def _init_locked(log_dir):
    global _client_logger, _device_logger, _configured_dir
    _configured_dir = log_dir
    os.makedirs(log_dir, exist_ok=True)
    for attr, name, fname in (
            ("_client_logger", "ohscrcpy.file.client", "client.log"),
            ("_device_logger", "ohscrcpy.file.device", "device.log")):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            handler.close()
        handler = logging.handlers.RotatingFileHandler(
            os.path.join(log_dir, fname), maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUP_COUNT, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        if attr == "_client_logger":
            _client_logger = logger
        else:
            _device_logger = logger


def configure(log_dir=None):
    """(Re)create the rotating file handlers; idempotent per directory."""
    log_dir = log_dir or default_log_dir()
    with _lock:
        if log_dir == _configured_dir and _client_logger is not None:
            return
        _init_locked(log_dir)


def _loggers():
    with _lock:
        if _client_logger is None:
            _init_locked(default_log_dir())
        return _client_logger, _device_logger


def append_client_log(text):
    """Append one GUI run-log line to client.log (never raises)."""
    try:
        client_logger, _ = _loggers()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        for line in str(text).splitlines() or [""]:
            client_logger.info("%s %s", stamp, line)
    except Exception:  # noqa: BLE001 - logging must never raise
        pass


def _last_line(text, limit=160):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    if not lines:
        return ""
    return lines[-1][:limit]


def _parse_app_pid(ps_out):
    """PID of the HAP app from ``ps -ef`` output, or None."""
    for line in (ps_out or "").splitlines():
        if HAP_BUNDLE not in line or "grep" in line:
            continue
        if HAP_BUNDLE in line.split():
            match = _PS_PID_RE.match(line.strip())
            if match:
                return match.group(1)
    return None


class DeviceLogCollector(object):
    """Background loop: poll device hilog into a size-capped device.log."""

    def __init__(self, log_dir=None, interval=3.0, state_interval=10.0,
                 recent_lines=40):
        if log_dir:
            configure(log_dir)
        self._interval = float(interval)
        self._state_interval = float(state_interval)
        self._recent_lines = int(recent_lines)
        self._cfg_lock = threading.Lock()
        self._hdc = None
        self._wireless = None
        self._serial = None
        self._stop = threading.Event()
        self._thread = None
        # loop state, touched only by the collector thread
        self._cursor = None
        self._last_state = None
        self._last_state_probe = 0.0
        self._app_pid = None

    # -- config pushed from the GUI thread ------------------------------
    def update_config(self, hdc=None, wireless=None, serial=None):
        with self._cfg_lock:
            self._hdc = hdc or None
            self._wireless = wireless or None
            self._serial = serial or None

    def _snapshot(self):
        with self._cfg_lock:
            return self._hdc, self._wireless, self._serial

    # -- lifecycle ------------------------------------------------------
    def start(self):
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="device-log", daemon=True)
        self._thread.start()

    def stop(self, timeout=2.0):
        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None

    # -- loop -----------------------------------------------------------
    def _write_device(self, text):
        try:
            _, device_logger = _loggers()
            device_logger.info("%s", text)
        except Exception:  # noqa: BLE001 - logging must never raise
            pass

    def _mark(self, text):
        self._write_device("[collector %s] %s"
                           % (time.strftime("%H:%M:%S"), text))

    def _set_state(self, key, text, to_device=False):
        if key == self._last_state:
            return
        self._last_state = key
        if key in ("hdc-failed", "no-target", "error"):
            log.warning("设备日志采集: %s", text)
        else:
            log.info("设备日志采集: %s", text)
        if to_device:
            self._mark(text)

    def _run(self):
        self._write_device("=== device log collector started %s ==="
                           % time.strftime("%Y-%m-%d %H:%M:%S"))
        log.info("设备日志采集已启动（%s，每 %.0fs 拉取设备 hilog）",
                 os.path.join(_configured_dir or default_log_dir(),
                              "device.log"),
                 self._interval)
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception as exc:  # noqa: BLE001 - collector must not die
                self._set_state("error", "collector tick failed: %r" % (exc,),
                                to_device=True)
            if self._stop.wait(self._interval):
                break
        self._write_device("=== device log collector stopped %s ==="
                           % time.strftime("%Y-%m-%d %H:%M:%S"))

    def _tick(self):
        hdc_cfg, wireless, serial = self._snapshot()
        try:
            hdc = hdc_cfg or check_device.find_hdc()
        except RuntimeError as exc:
            self._set_state("no-target", "target unavailable: %s" % exc,
                            to_device=True)
            return
        try:
            target = self._resolve_target(hdc, wireless, serial)
        except RuntimeError as exc:
            self._set_state("no-target", "target unavailable: %s" % exc,
                            to_device=True)
            return
        rc, out = check_device.run(["shell", HILOG_CMD], hdc=hdc,
                                   serial=target, timeout=6.0)
        if rc != 0:
            self._set_state(
                "hdc-failed",
                "hdc failed (rc=%d target=%s): %s"
                % (rc, target, _last_line(out)),
                to_device=True)
            return
        if self._last_state in ("hdc-failed", "no-target", "error"):
            self._set_state("recovered", "hilog 采集恢复 (target=%s)" % target)
        lines = [ln for ln in (out or "").splitlines() if _TS_RE.match(ln)]
        self._append_new(lines)
        now = time.monotonic()
        if now - self._last_state_probe >= self._state_interval:
            self._last_state_probe = now
            self._probe_app(hdc, target)

    @staticmethod
    def _resolve_target(hdc, wireless, serial):
        targets, raw, rc = check_device.list_targets(hdc)
        if rc != 0:
            raise RuntimeError("hdc list targets 失败: %s" % _last_line(raw))
        if serial and serial in targets:
            return serial
        if wireless:
            if wireless in targets:
                return wireless
            host = wireless.rsplit(":", 1)[0]
            for target in targets:
                if ":" in target and target.rsplit(":", 1)[0] == host:
                    return target
        usb = [t for t in targets if ":" not in t]
        if len(usb) == 1:
            return usb[0]
        if serial:
            raise RuntimeError("目标不在 hdc list targets 中: %s" % serial)
        if len(usb) > 1:
            raise RuntimeError("多台 USB 设备且未指定目标: %s"
                               % ", ".join(usb))
        raise RuntimeError("未发现可用设备")

    def _probe_app(self, hdc, target):
        rc, out = check_device.run(["shell", "ps -ef"], hdc=hdc,
                                   serial=target, timeout=6.0)
        if rc != 0:
            self._mark("ps failed (rc=%d): %s" % (rc, _last_line(out)))
            return
        pid = _parse_app_pid(out)
        self._app_pid = pid
        if pid:
            self._mark("app=alive pid=%s" % pid)
            self._set_state("alive", "app=alive pid=%s（目标 %s）"
                            % (pid, target))
        else:
            self._mark("app=down")
            self._set_state("down", "app=down（目标 %s）" % target)

    def _relevant(self, line):
        """Keep our app's lines only (drops other apps' continuous-task noise)."""
        if "ohscrcpy" in line.lower():
            return True
        pid = self._app_pid
        if not pid:
            return False
        match = _LINE_PID_RE.match(line)
        if match and match.group(1) == pid:
            return True
        return ("pid: %s" % pid) in line or ("pid=%s" % pid) in line \
            or ("pid %s" % pid) in line

    def _append_new(self, lines):
        lines = [ln for ln in lines if self._relevant(ln)]
        if self._cursor is None:
            if not lines:
                return
            for line in lines[-self._recent_lines:]:
                self._write_device(line)
            self._cursor = lines[-1]
            return
        idx = -1
        for i in range(len(lines) - 1, -1, -1):
            if lines[i] == self._cursor:
                idx = i
                break
        if idx >= 0:
            new = lines[idx + 1:]
        else:
            # cursor no longer in the ring (wrapped while we were away)
            new = lines
            if lines:
                self._mark("cursor lost, appended %d line(s)" % len(lines))
        for line in new:
            self._write_device(line)
        if lines:
            self._cursor = lines[-1]
