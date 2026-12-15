"""Device link resolution: wireless debugging first, USB fallback.

OpenHarmony hdc supports wireless targets via ``hdc tconn <ip>:<port>``.
The connected target then shows up in ``hdc list targets`` under its
``ip:port`` id and accepts the same ``-t`` serial for fport / file send /
shell. When the wireless link is unavailable the resolver falls back to
the USB target list, matching the project requirement "无线优先，USB 兜底".

Notes:
  - ``hdc tconn`` syntax differs between hdc / hdc_std versions; raw
    output is surfaced in warnings so mismatches are easy to diagnose.
  - A TCP target id contains ':' -- USB serials do not, which is how the
    two kinds are told apart.
"""

import logging
import time

from check_device import find_hdc, list_targets, run

log = logging.getLogger("ohscrcpy.link")


def _is_network_target(target):
    return ":" in target


def _find_target(addr, targets):
    """Tolerant match: exact id first, then host:port comparison."""
    if addr in targets:
        return addr
    host = addr.rsplit(":", 1)[0]
    for target in targets:
        if _is_network_target(target):
            t_host, _, t_port = target.rpartition(":")
            if t_host == host and t_port == addr.rsplit(":", 1)[1]:
                return target
    return None


def wireless_connect(hdc=None, addr=None, timeout=6.0):
    """Connect to ``addr`` (ip:port). Returns the target id or None."""
    if not addr:
        return None
    if ":" not in addr:
        log.warning("无线地址缺少端口: %r（应形如 192.168.1.20:8710）", addr)
        return None
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        log.warning("无线连接跳过：%s", exc)
        return None

    targets, _, _ = list_targets(hdc)
    matched = _find_target(addr, targets)
    if matched:
        log.info("无线目标已在线: %s", matched)
        return matched

    rc, out = run(["tconn", addr], hdc=hdc, timeout=12.0)
    deadline = time.monotonic() + timeout
    while True:
        targets, _, _ = list_targets(hdc)
        matched = _find_target(addr, targets)
        if matched:
            log.info("无线连接成功: %s", matched)
            return matched
        if time.monotonic() >= deadline:
            break
        time.sleep(0.3)

    detail = (out or "").strip().splitlines()
    detail = detail[-1] if detail else "rc=%d" % rc
    log.warning("无线连接失败（hdc tconn %s）: %s", addr, detail)
    return None


def wireless_disconnect(hdc=None, addr=None):
    if not addr:
        return
    try:
        hdc = hdc or find_hdc()
    except RuntimeError:
        return
    run(["tconn", addr, "-remove"], hdc=hdc, timeout=8.0)


def resolve_target(hdc=None, wireless_addr=None, serial=None):
    """Resolve the device target to use for this run.

    Order: wireless addr (tconn) -> explicit USB serial -> single USB
    target. Returns ``(target, kind)`` with kind "wireless" or "usb";
    raises RuntimeError with a user-facing message when nothing works.
    """
    try:
        hdc = hdc or find_hdc()
    except RuntimeError as exc:
        raise RuntimeError(str(exc))

    if wireless_addr:
        target = wireless_connect(hdc, wireless_addr)
        if target:
            return target, "wireless"
        log.warning("无线调试不可用，回退 USB 调试")

    targets, raw, rc = list_targets(hdc)
    if rc != 0:
        raise RuntimeError("hdc list targets 执行失败: %s" % raw.strip())
    if serial:
        if serial in targets:
            return serial, ("wireless" if _is_network_target(serial) else "usb")
        raise RuntimeError(
            "指定的设备不在 hdc list targets 中: %s（当前: %s）"
            % (serial, ", ".join(targets) or "无")
        )
    usb = [t for t in targets if not _is_network_target(t)]
    if not usb:
        raise RuntimeError(
            "未发现可用设备：无线连接失败且没有 USB 目标。排查: USB 连接 / "
            "开发者模式与调试授权 / 无线调试的 IP:端口是否正确"
        )
    if len(usb) > 1:
        raise RuntimeError(
            "发现多台 USB 设备，请指定一台: %s" % ", ".join(usb)
        )
    return usb[0], "usb"
