#!/usr/bin/env python3
"""Probe connected OpenHarmony devices through hdc and suggest a deploy mode.

Every shell probe is best-effort: hdc/toolbox versions differ between
OpenHarmony builds, so missing commands simply yield "unknown" instead
of failing the whole report. 需验证: `param get` key names and the
presence of `id`/`whoami` in the device toolbox; the fallbacks below
cover the common cases.
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
import time

log = logging.getLogger("ohscrcpy.check")


def _app_root():
    """项目根目录。

    PyInstaller onefile 冻结后 ``__file__`` 指向 _MEI 临时解包目录，
    必须改用 exe 所在目录，否则 output/ 下的工具路径全部偏移。
    """
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.dirname(here)


def _walk_toolchains(base, max_depth=5, max_dirs=3000):
    """在 base 下广度优先找名为 toolchains 的目录（限深限量防全盘卡顿）。"""
    found = []
    if not os.path.isdir(base):
        return found
    queue = [(base, 0)]
    visited = 0
    while queue:
        directory, depth = queue.pop(0)
        try:
            entries = list(os.scandir(directory))
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            visited += 1
            if visited > max_dirs:
                return found
            if entry.name.lower() == "toolchains":
                found.append(entry.path)
            elif depth < max_depth:
                queue.append((entry.path, depth + 1))
    return found


def _sdk_roots():
    """常见 OpenHarmony/DevEco SDK 安装位置（存在才返回）。"""
    roots = []
    for var in ("HOS_SDK_HOME", "DEVECO_SDK_HOME", "OHOS_SDK_HOME"):
        value = os.environ.get(var)
        if value:
            roots.append(value)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        roots.append(os.path.join(local, "Huawei", "Sdk"))
        roots.append(os.path.join(local, "OpenHarmony", "Sdk"))
    program_files = os.environ.get("ProgramFiles")
    if program_files:
        roots.append(
            os.path.join(program_files, "Huawei", "DevEco Studio", "sdk")
        )
    return [root for root in roots if os.path.isdir(root)]


def _nearby_dirs():
    """hdc 查找目录：exe/项目根、项目内 SDK、常见 SDK 安装位置的 toolchains。"""
    root = _app_root()
    dirs = [root, os.path.join(root, "output", "ohos-sdk", "sdk", "toolchains")]
    dirs.extend(_walk_toolchains(os.path.join(root, "output", "ohos-sdk"), 4))
    for sdk_root in _sdk_roots():
        dirs.extend(_walk_toolchains(sdk_root))
    seen = set()
    unique = []
    for directory in dirs:
        if directory not in seen:
            seen.add(directory)
            unique.append(directory)
    return unique


_cached_hdc = None

_DEVECO_ROOTS = [
    os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                 "Huawei", "DevEco Studio"),
    r"D:\Huawei\DevEco Studio",
    r"D:\deveco\DevEco Studio",
    r"C:\Huawei\DevEco Studio",
]


def _deveco_hdc():
    """DevEco 自带的 hdc 与当前设备/守护进程版本匹配，优先于任意 PATH hdc。

    旧版 SDK hdc 对较新设备执行 install 会直接崩溃（exit 139）。
    """
    env = os.environ.get("DEVECO_HOME")
    roots = ([env] if env else []) + _DEVECO_ROOTS
    for root in roots:
        for rel in (("sdk", "default", "openharmony", "toolchains"),
                    ("sdk", "toolchains")):
            candidate = os.path.join(root, *rel, "hdc.exe")
            if os.path.isfile(candidate):
                return candidate
    return None


def find_hdc(explicit=None):
    global _cached_hdc
    if explicit:
        return explicit
    env = os.environ.get("OHSCRCPY_HDC")
    if env:
        return env
    deveco = _deveco_hdc()
    if deveco:
        return deveco
    for name in ("hdc", "hdc_std"):
        path = shutil.which(name)
        if path:
            return path
    if _cached_hdc and os.path.isfile(_cached_hdc):
        return _cached_hdc
    dirs = _nearby_dirs()
    for directory in dirs:
        for name in ("hdc.exe", "hdc_std.exe", "hdc", "hdc_std"):
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                _cached_hdc = candidate
                return candidate
    raise RuntimeError(
        "未找到 hdc 工具：请把 SDK 里的 hdc(或 hdc_std) 加入 PATH，"
        "或设置环境变量 OHSCRCPY_HDC / 使用 --hdc 参数指定完整路径，"
        "或把 hdc.exe 放到程序同目录。已搜索: %s" % "; ".join(dirs)
    )


def run(args, hdc=None, serial=None, timeout=15.0, cancel=None):
    cmd = [hdc or find_hdc()]
    if serial:
        cmd += ["-t", serial]
    cmd += args
    creationflags = 0
    if sys.platform == "win32":
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if cancel is None:
        try:
            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                creationflags=creationflags,
            )
            return proc.returncode, proc.stdout.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return -1, "TIMEOUT: %s" % " ".join(cmd)
        except OSError as exc:
            return -2, "OSError: %s" % exc
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        )
    except OSError as exc:
        return -2, "OSError: %s" % exc
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, _ = proc.communicate(timeout=0.1)
            return proc.returncode, out.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            cancelled = cancel.is_set()
            if cancelled or time.monotonic() >= deadline:
                proc.kill()
                try:
                    proc.communicate(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
                if cancelled:
                    return -3, "CANCELLED: %s" % " ".join(cmd)
                return -1, "TIMEOUT: %s" % " ".join(cmd)


def list_targets(hdc=None):
    """Return (targets, raw_output, returncode)."""
    rc, out = run(["list", "targets"], hdc=hdc)
    targets = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("[") or line.lower() == "empty":
            continue
        targets.append(line)
    return targets, out, rc


def shell_get(hdc, serial, cmd_args, default="unknown"):
    rc, out = run(["shell"] + cmd_args, hdc=hdc, serial=serial, timeout=10.0)
    if rc != 0:
        return default
    for line in out.splitlines():
        line = line.strip()
        if line:
            return line
    return default


def probe(serial, hdc=None):
    param = lambda key: shell_get(hdc, serial, ["param", "get", key])

    info = {"serial": serial}
    info["model"] = param("const.product.model")
    info["api_version"] = param("const.ohos.apiversion")
    info["software"] = param("const.product.software.version")
    info["arch"] = shell_get(hdc, serial, ["uname", "-m"])
    uid = shell_get(hdc, serial, ["id", "-u"], default="")
    who = shell_get(hdc, serial, ["whoami"], default="")
    info["uid"] = uid or "unknown"
    info["whoami"] = who or "unknown"

    is_root = uid.strip() == "0" or who.strip() == "root"
    info["is_root"] = is_root
    if is_root:
        info["strategy"] = "binary"
        info["reason"] = (
            "探测到 root（id -u=0 或 whoami=root），可执行 "
            "/data/local/tmp 下的二进制（仍需屏幕采集授权，见 README）"
        )
    else:
        info["strategy"] = "hap"
        info["reason"] = (
            "未探测到 root（id -u=%r, whoami=%r）；零售机通常不允许执行"
            "自部署二进制，部署脚本会回退 HAP 方案" % (uid, who)
        )
    return info


def main(argv=None):
    parser = argparse.ArgumentParser(description="OHScrcpy 设备能力探测")
    parser.add_argument("--hdc", default=None, help="hdc 可执行文件路径")
    parser.add_argument("--serial", default=None, help="多设备时指定设备序列号")
    args = parser.parse_args(argv)

    logging.addLevelName(logging.WARNING, "WARN")
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")

    try:
        hdc = find_hdc(args.hdc)
    except RuntimeError as exc:
        log.error("%s", exc)
        return 2

    targets, raw, rc = list_targets(hdc)
    if rc != 0:
        log.error("hdc list targets 执行失败: %s", raw.strip())
        return 2
    if not targets:
        log.error(
            "未发现设备。排查：USB 连接 / 开发者模式与 USB 调试是否开启 / "
            "设备上的调试授权弹窗是否已同意"
        )
        return 2
    if len(targets) > 1 and not args.serial:
        log.warning("发现多台设备：%s", ", ".join(targets))
        log.warning("将探测第一台：%s（可用 --serial 指定）", targets[0])
    serial = args.serial or targets[0]

    info = probe(serial, hdc=hdc)
    print("=" * 64)
    print("设备探测报告 (hdc: %s)" % hdc)
    print("=" * 64)
    for key in ("serial", "model", "api_version", "software", "arch",
                "uid", "whoami", "is_root", "strategy"):
        print("  %-12s: %s" % (key, info[key]))
    print("  说明        : %s" % info["reason"])
    print("=" * 64)
    print("部署建议: bash scripts/deploy.sh %s" % serial)
    return 0


if __name__ == "__main__":
    sys.exit(main())
