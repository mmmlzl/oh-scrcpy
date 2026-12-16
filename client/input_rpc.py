"""uitest daemon RPC transport for HAP-mode input injection.

The daemon is a plain line-in / JSON-out socket reached through ``hdc fport``.
One background thread prepares the device (agent backup/switch, daemon,
forward, Driver.create) and reconnects with backoff. HdcInput owns the only
worker that executes gestures, so a gesture is sent through exactly one
transport: an action is only replayed via one-shot when the RPC probe failed
before the action was sent. Transport failures after sending are reported as
unknown and never replayed.
"""

import json
import logging
import os
import socket
import sys
import threading
import time
from dataclasses import dataclass
from enum import Enum

import check_device

log = logging.getLogger("ohscrcpy.input_rpc")

AGENT_FILENAME = "hmdriver2_uitest_agent_v1.1.0.so"
AGENT_MD5 = "24c91422ff166c44201295a7b42b97b2"
AGENT_REMOTE = "/data/local/tmp/agent.so"
BACKUP_REMOTE = "/data/local/tmp/agent.so.ohsc_bak"
TMP_REMOTE = "/data/local/tmp/agent.so.ohsc_tmp"
BACKUP_TMP_REMOTE = "/data/local/tmp/agent.so.ohsc_bak_tmp"
DAEMON_PORT_HEX = ":1F4C"
DAEMON_PORT = 8012


class RpcStatus(Enum):
    OK = "ok"
    NOT_READY = "not_ready"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"
    REJECTED = "rejected"


@dataclass(frozen=True)
class RpcResult:
    status: RpcStatus
    result: object = None
    error: str = ""


class RpcTransportError(Exception):
    pass


def _md5_file(path):
    import hashlib

    digest = hashlib.md5()
    with open(path, "rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_agent_asset():
    """Locate the bundled agent in frozen and source layouts."""
    candidates = []
    frozen = getattr(sys, "frozen", False)
    if frozen:
        bundle = getattr(sys, "_MEIPASS", None)
        if bundle:
            candidates += [
                os.path.join(bundle, AGENT_FILENAME),
                os.path.join(bundle, "assets", AGENT_FILENAME),
            ]
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates += [
            os.path.join(exe_dir, AGENT_FILENAME),
            os.path.join(exe_dir, "assets", AGENT_FILENAME),
        ]
    here = os.path.dirname(os.path.abspath(__file__))
    candidates += [
        os.path.join(here, "assets", AGENT_FILENAME),
        os.path.join(os.path.dirname(here), "assets", AGENT_FILENAME),
    ]
    seen = set()
    for path in candidates:
        path = os.path.normpath(path)
        if path in seen:
            continue
        seen.add(path)
        if os.path.isfile(path):
            return path
    return None


def _free_local_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


class RpcSession(object):
    """One fport + TCP connection + Driver instance."""

    def __init__(self, hdc, serial):
        self.hdc = hdc
        self.serial = serial
        self.sock = None
        self.local_port = 0
        self.driver = None
        self._has_forward = False
        self._forward_lock = threading.Lock()
        self._closed = False
        self._buf = b""
        self._decoder = json.JSONDecoder()
        self._seq = 0

    def open(self):
        last = ""
        for _ in range(3):
            port = _free_local_port()
            rc, out = check_device.run(
                ["fport", "tcp:%d" % port, "tcp:%d" % DAEMON_PORT],
                hdc=self.hdc, serial=self.serial, timeout=8.0)
            text = (out or "").strip()
            if rc == 0 and "fail" not in text.lower():
                self.local_port = port
                self._has_forward = True
                break
            last = "fport 失败: %s" % text[:120]
        else:
            raise RpcTransportError(last or "fport 失败")
        try:
            self.sock = socket.create_connection(
                ("127.0.0.1", self.local_port), timeout=5.0)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.settimeout(6.0)
            obj = self._request("Driver.create", None, [], 8.0)
            if obj.get("exception") is not None:
                raise RpcTransportError(
                    "Driver.create 异常: %s" % _short(obj.get("exception")))
            driver = obj.get("result")
            if isinstance(driver, list) and driver:
                driver = driver[0]
            if not isinstance(driver, str) or not driver:
                raise RpcTransportError("Driver.create 返回异常: %s" % _short(obj))
            self.driver = driver
        except Exception:
            self.close()
            raise

    def _request(self, api, this, args, timeout):
        sock = self.sock
        if self._closed or sock is None:
            raise RpcTransportError("连接已关闭")
        self._seq += 1
        msg = {
            "module": "com.ohos.devicetest.hypiumApiHelper",
            "method": "callHypiumApi",
            "params": {
                "api": api,
                "this": this,
                "args": list(args or []),
                "message_type": "hypium",
            },
            "request_id": "%s%06d" % (
                time.strftime("%Y%m%d%H%M%S"), self._seq % 1000000),
            "client": "127.0.0.1",
        }
        payload = (json.dumps(msg, ensure_ascii=False,
                              separators=(",", ":")) + "\n").encode("utf-8")
        deadline = time.monotonic() + timeout
        try:
            sock.settimeout(timeout)
            sock.sendall(payload)
            return self._read_json(sock, deadline)
        except (OSError, ValueError, RpcTransportError) as exc:
            if isinstance(exc, RpcTransportError):
                raise
            raise RpcTransportError("%s: %s" % (type(exc).__name__, exc))

    def _read_json(self, sock, deadline):
        # The daemon emits bare JSON objects (no trailing newline), so frame
        # by JSON object boundaries instead of by lines.
        while True:
            if self._buf:
                try:
                    text = self._buf.decode("utf-8").lstrip()
                except UnicodeDecodeError:
                    text = ""
                if text:
                    try:
                        obj, end = self._decoder.raw_decode(text)
                    except json.JSONDecodeError:
                        pass
                    else:
                        if isinstance(obj, dict):
                            self._buf = text[end:].encode("utf-8")
                            return obj
                        raise RpcTransportError("RPC 响应不是对象")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RpcTransportError("RPC 响应超时")
            sock.settimeout(max(0.01, remaining))
            chunk = sock.recv(65536)
            if not chunk:
                raise RpcTransportError("daemon 关闭了连接")
            self._buf += chunk

    def preflight(self):
        try:
            obj = self._request("Driver.getDisplaySize", self.driver, [], 2.0)
        except RpcTransportError:
            raise
        if obj.get("exception") is not None:
            raise RpcTransportError("探活异常: %s" % _short(obj.get("exception")))
        result = obj.get("result")
        if not isinstance(result, dict) or "x" not in result or "y" not in result:
            raise RpcTransportError("探活响应异常: %s" % _short(obj))

    def invoke(self, api, args, timeout):
        obj = self._request(api, self.driver, args, timeout)
        if obj.get("exception") is not None:
            return RpcResult(RpcStatus.REJECTED,
                             error=_short(obj.get("exception")))
        return RpcResult(RpcStatus.OK, result=obj.get("result"))

    def interrupt(self):
        """Close the socket to wake a blocked caller; forward cleanup follows."""
        self._closed = True
        sock, self.sock = self.sock, None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def close(self):
        self.interrupt()
        with self._forward_lock:
            if not self._has_forward:
                return
            self._has_forward = False
            port = self.local_port
        try:
            check_device.run(
                ["fport", "rm", "tcp:%d" % port, "tcp:%d" % DAEMON_PORT],
                hdc=self.hdc, serial=self.serial, timeout=4.0)
        except Exception as exc:  # noqa: BLE001 - cleanup is best effort
            log.debug("清理 fport tcp:%s 失败: %s", port, exc)


def _short(value, limit=160):
    text = value if isinstance(value, str) else json.dumps(
        value, ensure_ascii=False, separators=(",", ":"))
    return text[:limit]


def _parse_md5(text):
    text = (text or "").strip()
    if not text or "MISSING" in text or "No such" in text:
        return ""
    token = text.split()[0].lower()
    return token if len(token) == 32 else ""


class RpcService(object):
    """Owns device preparation, the RPC session and reconnect backoff."""

    _BACKOFF = (2.0, 5.0, 10.0, 20.0, 30.0)
    _DOWNTIME_RETRY = 0.8

    def __init__(self, hdc=None, serial=None):
        self._hdc = hdc
        self._serial = serial
        self._cond = threading.Condition()
        self._op_lock = threading.RLock()
        self._state = "init"
        self._session = None
        self._stop = threading.Event()
        self._thread = None
        self._fail_count = 0
        self._next_try = 0.0
        self._owned_pids = set()
        self._down_logged = False
        self._last_error = ""

    def guard(self):
        """Serializes agent/daemon switches with a single input dispatch."""
        return self._op_lock

    def start(self):
        with self._cond:
            if self._thread is not None or self._stop.is_set():
                return
            self._state = "fallback"
            self._thread = threading.Thread(
                target=self._loop, name="uitest-rpc", daemon=True)
            self._thread.start()

    @property
    def ready(self):
        with self._cond:
            return self._state == "ready" and not self._stop.is_set()

    def execute(self, api, args, timeout=4.0):
        with self._op_lock:
            if self._stop.is_set():
                return RpcResult(RpcStatus.NOT_READY, error="RPC 后端已关闭")
            with self._cond:
                session = self._session if self._state == "ready" else None
            if session is None:
                return RpcResult(RpcStatus.NOT_READY, error="RPC 尚未就绪")
            probe_started = time.monotonic()
            try:
                session.preflight()
            except RpcTransportError as exc:
                self._mark_down(session, "连接失效: %s" % exc, ambiguous=False)
                return RpcResult(RpcStatus.UNAVAILABLE, error=str(exc))
            remaining = max(0.5, timeout - (time.monotonic() - probe_started))
            started = time.monotonic()
            try:
                reply = session.invoke(api, args, timeout=remaining)
            except RpcTransportError as exc:
                self._mark_down(session, "动作发送后连接中断: %s" % exc,
                                ambiguous=True)
                return RpcResult(RpcStatus.UNKNOWN, error=str(exc))
            if reply.status == RpcStatus.REJECTED:
                log.warning("uitest RPC %s 被拒绝（连接保留）: %s",
                            api, reply.error)
            log.debug("uitest RPC %s args=%s status=%s %.0fms", api, args,
                      reply.status.value, (time.monotonic() - started) * 1000.0)
            return reply

    def _mark_down(self, session, reason, ambiguous):
        with self._op_lock:
            if self._session is session:
                self._session = None
            with self._cond:
                self._state = "fallback"
                self._fail_count = 0
                self._next_try = time.monotonic() + self._DOWNTIME_RETRY
                self._cond.notify_all()
                first = not self._down_logged
                self._down_logged = True
            if self._stop.is_set():
                pass
            elif ambiguous:
                log.warning("uitest RPC %s（结果未知，本次不重放）；"
                            "后续输入先走 one-shot 并尝试重建", reason)
            elif first:
                log.warning("uitest RPC %s（该动作未发送）；"
                            "本次改走 one-shot 并尝试重建", reason)
            session.close()

    def _loop(self):
        try:
            while not self._stop.is_set():
                with self._cond:
                    if self._state == "ready":
                        self._cond.wait_for(
                            lambda: self._stop.is_set() or self._state != "ready")
                        continue
                    wait = self._next_try - time.monotonic()
                    if wait > 0:
                        self._cond.wait(timeout=wait)
                        continue
                session = None
                reason = ""
                try:
                    with self._op_lock:
                        if self._stop.is_set():
                            break
                        self._last_error = ""
                        session = self._provision_once()
                        if session is None:
                            reason = self._last_error or "设备准备未完成"
                except Exception as exc:  # noqa: BLE001 - keep reconnect loop alive
                    reason = "%s: %s" % (type(exc).__name__, exc)
                    log.debug("uitest RPC 准备异常", exc_info=True)
                if session is not None:
                    with self._cond:
                        stop_now = self._stop.is_set()
                        if not stop_now:
                            self._session = session
                            self._state = "ready"
                            self._fail_count = 0
                            self._down_logged = False
                            self._cond.notify_all()
                    if stop_now:
                        session.close()
                        break
                    log.info("输入后端: uitest RPC 已就绪（%s，本地端口 %d）",
                             session.driver, session.local_port)
                    continue
                if self._stop.is_set():
                    break
                with self._cond:
                    self._fail_count += 1
                    delay = self._BACKOFF[min(self._fail_count - 1,
                                              len(self._BACKOFF) - 1)]
                    self._next_try = time.monotonic() + delay
                    self._state = "fallback"
                    self._last_error = reason
                    self._cond.notify_all()
                    first = not self._down_logged
                    self._down_logged = True
                if first:
                    log.warning("uitest RPC 暂不可用（%s），输入使用 one-shot，"
                                "%.0fs 后重试", reason, delay)
                else:
                    log.debug("uitest RPC 仍不可用（%s），%.0fs 后重试",
                              reason, delay)
        finally:
            self._cleanup()

    # -- device preparation ---------------------------------------------

    def _sh(self, cmd, timeout=10.0, cancel=None):
        return check_device.run(["shell", cmd], hdc=self._hdc,
                                serial=self._serial, timeout=timeout,
                                cancel=cancel)

    def _remote_md5(self, path):
        _rc, out = self._sh(
            "if [ -f {0} ]; then md5sum {0}; else echo MISSING; fi".format(path))
        return _parse_md5(out)

    def _daemon_pids(self):
        _rc, out = self._sh(
            "ps -ef | grep '[s]tart-daemon' | grep -v grep")
        pids = []
        for line in (out or "").splitlines():
            toks = line.split()
            if len(toks) >= 2 and "uitest" in line and "start-daemon" in line:
                pids.append(toks[1])
        return pids

    def _port_listening(self):
        _rc, out = self._sh(
            "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null")
        for line in (out or "").splitlines()[1:]:
            toks = line.split()
            if (len(toks) > 3 and toks[3] == "0A" and
                    toks[1].upper().endswith(DAEMON_PORT_HEX)):
                return True
        return False

    def _wait_port(self, timeout=6.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            if self._port_listening():
                return True
            time.sleep(0.25)
        return False

    def _stop_pids(self, pids):
        for pid in pids:
            self._sh("kill -9 %s 2>/dev/null" % pid, timeout=5.0)
        if pids:
            self._owned_pids.difference_update(pids)
            time.sleep(0.35)

    def _stop_all_daemons(self, why):
        pids = self._daemon_pids()
        if not pids:
            return
        log.info("停止现有 uitest daemon（pid %s）：%s", ", ".join(pids), why)
        self._stop_pids(pids)

    def _place_remote(self, tmp, dest, expected_md5):
        """Move a verified temp file over dest; never leaves a half-written
        dest.  Prefer an atomic rename, fall back to rm+mv in one device
        shell when overwriting an existing executable is refused."""
        _rc, out = self._sh(
            "mv -f {0} {1} 2>/dev/null; md5sum {1} 2>/dev/null".format(
                tmp, dest))
        if _parse_md5(out) == expected_md5:
            return True
        _rc, out = self._sh(
            "rm -f {0}; mv -f {1} {0}; md5sum {0}".format(dest, tmp))
        return _parse_md5(out) == expected_md5

    def _preserve_original_agent(self, remote_md5):
        backup_md5 = self._remote_md5(BACKUP_REMOTE)
        if backup_md5 == remote_md5:
            return
        if backup_md5 and backup_md5 != AGENT_MD5:
            log.info("保留已有原 agent 备份 %s（%s），不覆盖", BACKUP_REMOTE,
                     backup_md5)
            return
        _rc, out = self._sh(
            "rm -f {0}; cp {1} {0} && chmod 644 {0} && md5sum {0}".format(
                BACKUP_TMP_REMOTE, AGENT_REMOTE))
        if _parse_md5(out) != remote_md5:
            self._sh("rm -f %s" % BACKUP_TMP_REMOTE)
            raise RpcTransportError("备份原 agent.so 失败: %s" % _short(out))
        if not self._place_remote(BACKUP_TMP_REMOTE, BACKUP_REMOTE, remote_md5):
            self._sh("rm -f %s" % BACKUP_TMP_REMOTE)
            raise RpcTransportError("写入原 agent 备份失败: %s" % BACKUP_REMOTE)
        log.info("已备份原 agent.so（%s）-> %s", remote_md5, BACKUP_REMOTE)

    def _restore_from_backup(self, original_md5, why="agent 安装失败"):
        """Restore the original agent through a temp file as well."""
        if not original_md5:
            return False
        _rc, out = self._sh(
            "rm -f {0}; cp {1} {0} && chmod 644 {0} && md5sum {0}".format(
                TMP_REMOTE, BACKUP_REMOTE))
        if _parse_md5(out) != original_md5:
            self._sh("rm -f %s" % TMP_REMOTE)
            log.warning("%s，且读取备份失败: %s", why, _short(out))
            return False
        restored = self._place_remote(TMP_REMOTE, AGENT_REMOTE, original_md5)
        self._sh("rm -f %s" % TMP_REMOTE)
        if restored:
            log.warning("%s，已从备份恢复原 agent.so（%s）", why, original_md5)
            return True
        log.warning("%s，且备份恢复未成功", why)
        return False

    def _install_agent(self, asset, original_md5):
        send_path = os.path.abspath(asset)
        if os.name == "nt":
            send_path = send_path.replace("/", "\\")
        # Stage to a temp path first: an interrupted upload leaves the
        # deployed agent.so untouched.
        self._sh("rm -f %s" % TMP_REMOTE)
        rc, out = check_device.run(
            ["file", "send", send_path, TMP_REMOTE],
            hdc=self._hdc, serial=self._serial, timeout=60.0,
            cancel=self._stop)
        if rc == -3 or self._stop.is_set():
            self._sh("rm -f %s" % TMP_REMOTE)
            raise RpcTransportError("RPC 后端已关闭")
        if rc != 0:
            self._sh("rm -f %s" % TMP_REMOTE)
            raise RpcTransportError("推送 agent.so 失败 rc=%s: %s"
                                    % (rc, _short(out)))
        _rc, out = self._sh("chmod 755 {0}; md5sum {0}".format(TMP_REMOTE))
        if _parse_md5(out) != AGENT_MD5:
            self._sh("rm -f %s" % TMP_REMOTE)
            raise RpcTransportError("远端 agent.so 校验失败: %s" % _short(out))
        if self._stop.is_set():
            self._sh("rm -f %s" % TMP_REMOTE)
            raise RpcTransportError("RPC 后端已关闭")
        # Only now that the new file is complete and verified, stop daemons
        # and swap; these steps are short and must not be cancelled midway.
        self._stop_all_daemons("切换 agent.so 必须先停掉加载旧 so 的 daemon")
        if self._place_remote(TMP_REMOTE, AGENT_REMOTE, AGENT_MD5):
            log.info("uitest agent.so 已替换（%s）", AGENT_MD5)
            return
        self._restore_from_backup(original_md5, why="agent 替换校验失败")
        self._sh("rm -f %s" % TMP_REMOTE)
        raise RpcTransportError("替换远端 agent.so 失败")

    def _start_daemon(self):
        if self._stop.is_set():
            raise RpcTransportError("RPC 后端已关闭")
        before = set(self._daemon_pids())
        _rc, out = self._sh(
            "uitest start-daemon singleness 2>&1 | head -5; echo rc=$?",
            timeout=12.0, cancel=self._stop)
        pids = [pid for pid in self._daemon_pids() if pid not in before]
        if self._stop.is_set():
            if pids:
                self._owned_pids.update(pids)
            # 取消只杀了本地 hdc，设备端可能稍晚才把 daemon 拉起，复查一次
            time.sleep(0.3)
            for pid in self._daemon_pids():
                if pid not in before and pid not in pids:
                    pids.append(pid)
            if pids:
                self._owned_pids.update(pids)
                self._stop_pids(pids)
                log.info("停止期间拉起的 uitest daemon 已停止（pid %s）",
                         ", ".join(pids))
            raise RpcTransportError("RPC 后端已关闭")
        if pids:
            self._owned_pids.update(pids)
            log.info("已启动 uitest daemon（pid %s）", ", ".join(pids))
        up = self._wait_port(6.0)
        if self._stop.is_set():
            raise RpcTransportError("RPC 后端已关闭")
        if not up:
            raise RpcTransportError("daemon 未监听 %d: %s"
                                    % (DAEMON_PORT, _short(out)))

    def _provision_once(self):
        asset = find_agent_asset()
        if not asset:
            raise RpcTransportError("找不到内嵌的 %s" % AGENT_FILENAME)
        if _md5_file(asset) != AGENT_MD5:
            raise RpcTransportError("内嵌 agent 资源哈希不匹配: %s" % asset)

        remote_md5 = self._remote_md5(AGENT_REMOTE)
        original_md5 = ""
        if remote_md5 != AGENT_MD5:
            backup_md5 = self._remote_md5(BACKUP_REMOTE)
            if (backup_md5 and backup_md5 != AGENT_MD5 and
                    remote_md5 != backup_md5):
                log.warning("检测到 agent.so 缺失/异常（%s），先恢复备份 %s",
                            remote_md5 or "缺失", backup_md5)
                self._restore_from_backup(backup_md5, why="启动自愈")
                remote_md5 = self._remote_md5(AGENT_REMOTE)
            if backup_md5 and backup_md5 != AGENT_MD5:
                original_md5 = backup_md5
            elif remote_md5:
                original_md5 = remote_md5
            if remote_md5:
                self._preserve_original_agent(remote_md5)
            log.info("切换 uitest agent.so（当前 %s -> %s）",
                     remote_md5 or "缺失", AGENT_MD5)
            self._install_agent(asset, original_md5)
        if self._stop.is_set():
            raise RpcTransportError("RPC 后端已关闭")

        pids = self._daemon_pids()
        listening = self._port_listening()
        if not listening:
            if pids:
                log.info("发现未监听 %d 的旧 uitest daemon（pid %s），重启",
                         DAEMON_PORT, ", ".join(pids))
                self._stop_pids(pids)
            self._start_daemon()
            restarted = True
        else:
            restarted = False

        last_exc = None
        for attempt in (0, 1):
            if self._stop.is_set():
                raise RpcTransportError("RPC 后端已关闭")
            session = RpcSession(self._hdc, self._serial)
            try:
                session.open()
                return session
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                session.close()
            if restarted:
                break
            log.info("daemon 已在监听但 RPC 握手失败（%s），重启 daemon 后重试",
                     _short(str(last_exc)))
            self._stop_all_daemons("清掉内存中可能仍加载旧 agent 的 daemon")
            self._start_daemon()
            restarted = True
        raise RpcTransportError("建立 RPC 会话失败: %s" % _short(str(last_exc)))

    def _cleanup(self):
        try:
            with self._op_lock:
                with self._cond:
                    session = self._session
                    self._session = None
                    self._state = "closed"
                if session is not None:
                    session.close()
                self._cleanup_daemons()
        except Exception as exc:  # noqa: BLE001
            log.debug("uitest RPC 关闭清理异常: %s", exc)

    def _cleanup_daemons(self):
        if not self._owned_pids:
            return
        current = self._daemon_pids()
        mine = [pid for pid in current if pid in self._owned_pids]
        others = [pid for pid in current if pid not in self._owned_pids]
        if mine:
            self._stop_pids(mine)
            log.info("已停止本实例启动的 uitest daemon（pid %s）",
                     ", ".join(mine))
        if others:
            log.info("检测到外部重启的 uitest daemon（pid %s），保留不动",
                     ", ".join(others))
        self._owned_pids.clear()

    def close(self, timeout=6.0):
        self._stop.set()
        with self._cond:
            session = self._session
            self._cond.notify_all()
        if session is not None:
            session.interrupt()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
            if thread.is_alive():
                log.warning("uitest RPC 后台线程未在 %.1fs 内结束", timeout)
