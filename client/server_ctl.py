"""Push and manage ohscrcpy_server on the device via hdc.

Python equivalent of scripts/deploy_binary.sh for the GUI: file send ->
chmod -> kill old -> nohup start -> pidof verify, with the device log
attached on failure. All serial values must already be resolved targets
(USB serial or ip:port for wireless, see device_link.resolve_target).
"""

import logging
import os
import re
import time

from check_device import find_hdc, run

log = logging.getLogger("ohscrcpy.serverctl")

REMOTE_BIN = "/data/local/tmp/ohscrcpy_server"
REMOTE_LOG = "/data/local/tmp/ohscrcpy.log"

_PERM_RE = re.compile(
    r"permission denied|not executable|operation not permitted", re.IGNORECASE
)
_PS_PID_RE = re.compile(r"^\S+\s+(\d+)")
_PIDOF_RE = re.compile(r"\b(\d+)\b")


class ServerCtlError(Exception):
    pass


def _perm_error(out):
    return bool(_PERM_RE.search(out or ""))


def read_log(hdc=None, serial=None, lines=40):
    hdc = hdc or find_hdc()
    rc, out = run(["shell", "cat %s" % REMOTE_LOG], hdc=hdc, serial=serial,
                  timeout=10.0)
    if rc != 0:
        return ""
    tail = out.splitlines()[-lines:]
    return "\n".join(tail)


def is_running(hdc=None, serial=None):
    """Return the device-side pid string, or None."""
    hdc = hdc or find_hdc()
    rc, out = run(["shell", "pidof ohscrcpy_server"], hdc=hdc, serial=serial,
                  timeout=10.0)
    if rc == 0:
        match = _PIDOF_RE.search(out)
        if match:
            return match.group(1)
    # Some OH toolbox builds lack pidof; fall back to ps -ef.
    rc, out = run(["shell", "ps -ef"], hdc=hdc, serial=serial, timeout=10.0)
    if rc == 0:
        for line in out.splitlines():
            if "ohscrcpy_server" in line and "grep" not in line:
                match = _PS_PID_RE.search(line.strip())
                if match:
                    return match.group(1)
    return None


def stop_server(hdc=None, serial=None):
    hdc = hdc or find_hdc()
    run(["shell", "kill $(pidof ohscrcpy_server) 2>/dev/null"],
        hdc=hdc, serial=serial, timeout=10.0)
    time.sleep(0.5)
    if is_running(hdc, serial):
        run(["shell", "kill -9 $(pidof ohscrcpy_server) 2>/dev/null"],
            hdc=hdc, serial=serial, timeout=10.0)
        time.sleep(0.3)
    running = is_running(hdc, serial)
    return (running is None,
            "服务已停止" if running is None else "服务仍在运行 (pid=%s)" % running)


def push_and_start(binary, hdc=None, serial=None, port=1080, server_args=""):
    """Push the binary and start it in the background.

    Returns ``(ok, message)``; on failure the message includes the
    device-side log tail where available.
    """
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        return False, str(exc)
    if not binary or not os.path.isfile(binary):
        return False, "二进制不存在: %s（先执行 scripts/build_server.sh 构建）" % binary

    log.info("推送: %s -> %s", binary, REMOTE_BIN)
    rc, out = run(["file", "send", binary, REMOTE_BIN], hdc=hdc,
                  serial=serial, timeout=120.0)
    if rc != 0 or _perm_error(out):
        return False, "推送失败 (exit=%d): %s" % (rc, (out or "").strip())

    rc, out = run(["shell", "chmod +x %s" % REMOTE_BIN], hdc=hdc,
                  serial=serial, timeout=10.0)
    if rc != 0 or _perm_error(out):
        return False, "chmod +x 失败 (exit=%d): %s" % (rc, (out or "").strip())

    run(["shell", "kill $(pidof ohscrcpy_server) 2>/dev/null"],
        hdc=hdc, serial=serial, timeout=10.0)
    time.sleep(1.0)

    args = (server_args or "").strip()
    cmd = "nohup %s --port %d %s > %s 2>&1 &" % (
        REMOTE_BIN, int(port), args, REMOTE_LOG)
    log.info("后台启动: %s", cmd)
    rc, out = run(["shell", cmd], hdc=hdc, serial=serial, timeout=15.0)
    if rc != 0 or _perm_error(out):
        return False, "启动失败 (exit=%d): %s" % (rc, (out or "").strip())

    deadline = time.monotonic() + 4.0
    pid = None
    while time.monotonic() < deadline:
        pid = is_running(hdc, serial)
        if pid:
            break
        time.sleep(0.5)
    if not pid:
        tail = read_log(hdc, serial)
        message = (
            "服务进程未存活。常见原因：SELinux/文件系统权限、架构不匹配、"
            "采集授权失败（可先手动 --fake 验证）。设备日志：\n%s"
            % (tail or "（无法读取日志）")
        )
        if "permission denied" in (tail or "").lower() and "nohup" in (tail or "").lower():
            message += (
                "\n[诊断] 设备系统策略禁止执行 /data/local/tmp 二进制"
                "（零售机 HMMAC 限制），本机二进制方案不可用，需改用 HAP 方案（见 README）。"
            )
        return False, message
    return True, "服务已启动 (pid=%s)，日志: %s" % (pid, REMOTE_LOG)


# ----------------------------------------------------------------------
# HAP path (app/ 工程：原生 .so + NAPI 壳；安装/拉起/停止)
# ----------------------------------------------------------------------

HAP_BUNDLE = "com.ohscrcpy.server"
HAP_ABILITY = "EntryAbility"


def is_hap_running(hdc=None, serial=None):
    """Return True when the HAP app process is alive on the device."""
    try:
        hdc = hdc or find_hdc()
    except RuntimeError:
        return False
    rc, out = run(["shell", "ps -ef"], hdc=hdc, serial=serial, timeout=10.0)
    if rc != 0:
        return False
    for line in (out or "").splitlines():
        if HAP_BUNDLE in line and "grep" not in line:
            return True
    return False


def start_hap(hdc=None, serial=None, bundle=HAP_BUNDLE, ability=HAP_ABILITY,
              verify_timeout=6.0):
    """Start the installed HAP app and verify its process is alive.

    Returns ``(ok, message)``.
    """
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        return False, str(exc)
    cmd = "aa start -a %s -b %s" % (ability, bundle)
    log.info("拉起应用: %s", cmd)
    rc, out = run(["shell", cmd], hdc=hdc, serial=serial, timeout=20.0)
    if rc != 0:
        tail = (out or "").strip()
        if "10106102" in tail:
            return False, ("aa start 失败：设备锁屏，解锁后将自动重试 (%s)"
                           % tail)
        return False, "aa start 失败 (exit=%d): %s" % (rc, tail)

    deadline = time.monotonic() + verify_timeout
    while time.monotonic() < deadline:
        if is_hap_running(hdc, serial):
            return True, (
                "已拉起手机端 App（bundle=%s）。PC 连接后手机将弹出录屏授权，"
                "请点“允许”；若被拒绝，在 App 页点“启动服务”重新触发。"
                % bundle)
        time.sleep(0.8)
    return False, (
        "HAP 拉起后进程未存活（可能被杀或签名/权限问题）。\n"
        "排查: hdc shell hilog | grep OHScrcpy")


def hap_signature(hap_path):
    """Identity of the local HAP file for skip-reinstall decisions."""
    try:
        path = os.path.abspath(hap_path)
        st = os.stat(path)
        return "%s|%d|%d" % (path, st.st_size, st.st_mtime_ns)
    except (OSError, TypeError, ValueError):
        return ""


def _install_hap_package(hap_path, hdc=None, serial=None):
    """Install (or update) the HAP file only; returns ``(ok, message)``."""
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        return False, str(exc)
    if not hap_path or not os.path.isfile(hap_path):
        return False, ("HAP 不存在: %s（先执行 scripts/build_hap.sh；"
                       "首次构建前需在 DevEco 完成华为账号自动签名）" % hap_path)

    log.info("安装 HAP: %s", hap_path)
    # hdc 对正斜杠绝对路径会错误拼接当前目录，必须用反斜杠 Windows 路径
    hap_win = os.path.abspath(hap_path)
    rc, out = run(["install", "-r", hap_win], hdc=hdc, serial=serial,
                  timeout=180.0)
    low = (out or "").lower()
    if rc != 0 or "error" in low or "install failed" in low:
        return False, (
            "HAP 安装失败 (exit=%d): %s\n（签名不受设备信任？需 DevEco 华为账号"
            "自动签名；换设备后需重新签名并重建）" % (rc, (out or "").strip()))
    return True, "HAP 已安装"


def install_hap(hap_path, hdc=None, serial=None, bundle=HAP_BUNDLE,
                ability=HAP_ABILITY, verify_timeout=6.0):
    """Install, start and verify the HAP server app.

    Returns ``(ok, message)``.
    """
    ok, msg = _install_hap_package(hap_path, hdc=hdc, serial=serial)
    if not ok:
        return False, msg
    return start_hap(hdc=hdc, serial=serial, bundle=bundle, ability=ability,
                     verify_timeout=verify_timeout)


def ensure_hap(hap_path, hdc=None, serial=None, installed_sig=None,
               bundle=HAP_BUNDLE, ability=HAP_ABILITY, verify_timeout=6.0):
    """Start an unchanged installed HAP; install only when needed.

    Returns ``(ok, message, sig)``.  ``sig`` is the current file signature
    whenever the install command itself succeeded (even if the following
    start failed, e.g. lock screen) so callers can persist it and avoid
    reinstalling (which resets the screen-recording authorization) again.
    """
    sig = hap_signature(hap_path)
    if installed_sig and sig and sig == installed_sig:
        if is_hap_running(hdc, serial):
            return True, "手机端 App 已在运行（免重装），跳过安装与拉起", sig
        ok, msg = start_hap(hdc=hdc, serial=serial, bundle=bundle,
                            ability=ability, verify_timeout=verify_timeout)
        if ok:
            return True, msg, sig
        if "锁屏" in (msg or ""):
            return False, msg, sig
        log.warning("HAP 签名未变但拉起失败，回落重装: %s", msg)
    ok, msg = _install_hap_package(hap_path, hdc=hdc, serial=serial)
    if not ok:
        return False, msg, ""
    ok2, msg2 = start_hap(hdc=hdc, serial=serial, bundle=bundle,
                          ability=ability, verify_timeout=verify_timeout)
    return ok2, msg2, sig


def stop_hap(hdc=None, serial=None, bundle=HAP_BUNDLE):
    """Force-stop the HAP app; returns ``(ok, message)``."""
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        return False, str(exc)
    rc, out = run(["shell", "aa force-stop %s" % bundle], hdc=hdc,
                  serial=serial, timeout=20.0)
    if rc != 0:
        return False, "aa force-stop 失败 (exit=%d): %s" % (rc, (out or "").strip())
    time.sleep(0.5)
    if is_hap_running(hdc, serial):
        return False, "HAP 进程仍在运行（bundle=%s）" % bundle
    return True, "HAP 服务已停止（bundle=%s）" % bundle
