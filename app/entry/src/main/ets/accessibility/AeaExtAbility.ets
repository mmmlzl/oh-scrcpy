/*
 * 无障碍扩展服务：设备端控制注入的执行端。
 *
 * 本扩展由用户在「设置→辅助功能」手动启用的 AEA(无障碍扩展)进程，
 * 通过 TCP 连到同应用 native 服务的回环桥(127.0.0.1:1235)，接收
 * 已折叠好的手势包(0x31)，用 injectGestureSync 注入，并回 ACK(0x32)
 * / STATE(0x33)。协议见 server/aea_link.c。
 *
 * 只做“收包 → 构造 GesturePath → 注入”这一件事，业务逻辑全部在
 * native 侧，最小化零售机上的风险面。
 */
import AccessibilityExtensionAbility, { AccessibilityExtensionContext } from '@ohos.application.AccessibilityExtensionAbility';
import { GesturePath } from '@ohos.accessibility.GesturePath';
import { GesturePoint } from '@ohos.accessibility.GesturePoint';
import socket from '@ohos.net.socket';
import hilog from '@ohos.hilog';
import { BusinessError } from '@ohos.base';

const TAG: string = 'OHScrcpyAea';
const DOMAIN: number = 0xD003F00;
const AEA_PORT: number = 1235;
const PKT_HELLO: number = 0x30;
const PKT_GESTURE: number = 0x31;
const PKT_ACK: number = 0x32;
const PKT_STATE: number = 0x33;
const RETRY_MS: number = 1000;
const MAX_PACKET: number = 4096;

class AeaBridge {
  private ctx: AccessibilityExtensionContext | null = null;
  private tcp: socket.TCPSocket | null = null;
  private rx: ArrayBuffer = new ArrayBuffer(1024);
  private rxLen: number = 0;
  private connected: boolean = false;
  private retryTimer: number = -1;
  private active: boolean = false;

  start(ctx: AccessibilityExtensionContext): void {
    this.ctx = ctx;
    this.active = true;
    this.connect();
  }

  stop(): void {
    this.active = false;
    if (this.retryTimer >= 0) {
      clearTimeout(this.retryTimer);
      this.retryTimer = -1;
    }
    this.connected = false;
    const tcp = this.tcp;
    this.tcp = null;
    if (tcp !== null) {
      tcp.close().catch((e: BusinessError) => {
        hilog.warn(DOMAIN, TAG, 'close failed code=%{public}d', e ? e.code : -1);
      });
    }
  }

  private connect(): void {
    if (!this.active) {
      return;
    }
    const tcp = socket.constructTCPSocketInstance();
    this.tcp = tcp;
    tcp.on('message', (info: socket.SocketMessageInfo) => {
      this.onData(info.message);
    });
    tcp.on('close', () => {
      this.onDrop('closed');
    });
    tcp.on('error', (err: BusinessError) => {
      this.onDrop('error ' + (err ? err.code : ''));
    });
    const options: socket.TCPConnectOptions = {
      address: { address: '127.0.0.1', port: AEA_PORT, family: 1 },
      timeout: 1000
    };
    tcp.connect(options).then(() => {
      if (!this.active) {
        tcp.close().catch((e: BusinessError) => {
          hilog.warn(DOMAIN, TAG, 'close failed code=%{public}d', e ? e.code : -1);
        });
        return;
      }
      this.connected = true;
      this.rxLen = 0;
      hilog.info(DOMAIN, TAG, 'native 回环桥已连接 127.0.0.1:%{public}d', AEA_PORT);
    }).catch((e: BusinessError) => {
      this.onDrop('connect failed');
    });
  }

  private onDrop(why: string): void {
    const wasConnected = this.connected;
    this.connected = false;
    this.rxLen = 0;
    const tcp = this.tcp;
    this.tcp = null;
    if (tcp !== null) {
      tcp.close().catch((e: BusinessError) => {
        hilog.warn(DOMAIN, TAG, 'close failed code=%{public}d', e ? e.code : -1);
      });
    }
    if (wasConnected) {
      hilog.warn(DOMAIN, TAG, '回环桥断开（%{public}s），%{public}d ms 后重连', why, RETRY_MS);
    }
    if (this.active && this.retryTimer < 0) {
      this.retryTimer = setTimeout(() => {
        this.retryTimer = -1;
        this.connect();
      }, RETRY_MS);
    }
  }

  private onData(message: ArrayBuffer): void {
    if (this.rxLen + message.byteLength > this.rx.byteLength) {
      const bigger = new ArrayBuffer(this.rxLen + message.byteLength + 512);
      new Uint8Array(bigger).set(new Uint8Array(this.rx, 0, this.rxLen));
      this.rx = bigger;
    }
    new Uint8Array(this.rx, this.rxLen).set(new Uint8Array(message));
    this.rxLen += message.byteLength;

    let off = 0;
    while (this.rxLen - off >= 8) {
      const dv = new DataView(this.rx, off);
      const type = dv.getUint32(0);
      const len = dv.getUint32(4);
      if (len > MAX_PACKET) {
        hilog.error(DOMAIN, TAG, '非法包长度 %{public}d，断开重连', len);
        this.onDrop('bad length');
        return;
      }
      if (this.rxLen - off - 8 < len) {
        break;
      }
      if (type === PKT_GESTURE) {
        this.onGesture(new DataView(this.rx, off + 8, len), len);
      }
      /* PKT_HELLO 及未知类型直接忽略 */
      off += 8 + len;
    }
    if (off > 0) {
      new Uint8Array(this.rx).copyWithin(0, off, this.rxLen);
      this.rxLen -= off;
    }
  }

  private onGesture(dv: DataView, len: number): void {
    if (len < 9) {
      return;
    }
    const seq = dv.getUint32(0);
    const kind = dv.getUint8(4);
    const dur = dv.getUint16(5);
    const n = dv.getUint16(7);
    if (n < 1 || 9 + n * 4 > len) {
      hilog.error(DOMAIN, TAG, '非法手势包 seq=%{public}d n=%{public}d', seq, n);
      return;
    }
    const path = new GesturePath(dur);
    for (let i = 0; i < n; i++) {
      const x = dv.getUint16(9 + i * 4);
      const y = dv.getUint16(9 + i * 4 + 2);
      path.points.push(new GesturePoint(x, y));
    }
    const started = Date.now();
    const ctx = this.ctx;
    try {
      if (ctx === null) {
        throw new Error('context not ready');
      }
      ctx.injectGestureSync(path);
      const took = Date.now() - started;
      this.sendAck(seq, 0, took);
      hilog.info(DOMAIN, TAG,
        'inject seq=%{public}d kind=%{public}d n=%{public}d dur=%{public}dms took=%{public}dms',
        seq, kind, n, dur, took);
    } catch (e) {
      const be = e as BusinessError;
      const code = be && be.code !== undefined ? be.code : -1;
      const took = Date.now() - started;
      this.sendAck(seq, code & 0xFF, took);
      this.sendState(1, code & 0xFF);
      hilog.error(DOMAIN, TAG,
        'inject 失败 seq=%{public}d code=%{public}d（检查辅助功能里是否已授予“手势注入”）',
        seq, code);
    }
  }

  private send(type: number, payload: Uint8Array): void {
    const tcp = this.tcp;
    if (tcp === null || !this.connected) {
      return;
    }
    const buf = new ArrayBuffer(8 + payload.byteLength);
    const dv = new DataView(buf);
    dv.setUint32(0, type);
    dv.setUint32(4, payload.byteLength);
    new Uint8Array(buf, 8).set(payload);
    tcp.send({ data: buf }).catch((e: BusinessError) => {
      hilog.warn(DOMAIN, TAG, 'send 失败 code=%{public}d', e ? e.code : -1);
    });
  }

  private sendAck(seq: number, code: number, injectMs: number): void {
    const payload = new Uint8Array(7);
    const dv = new DataView(payload.buffer);
    dv.setUint32(0, seq);
    dv.setUint8(4, code & 0xFF);
    dv.setUint16(5, injectMs & 0xFFFF);
    this.send(PKT_ACK, payload);
  }

  private sendState(state: number, code: number): void {
    const payload = new Uint8Array(2);
    payload[0] = state & 0xFF;
    payload[1] = code & 0xFF;
    this.send(PKT_STATE, payload);
  }
}

const g_bridge: AeaBridge = new AeaBridge();

export default class AeaExtAbility extends AccessibilityExtensionAbility {
  onConnect(): void {
    hilog.info(DOMAIN, TAG, '无障碍扩展服务已启用（onConnect）');
    g_bridge.start(this.context);
  }

  onDisconnect(): void {
    hilog.info(DOMAIN, TAG, '无障碍扩展服务已停用（onDisconnect）');
    g_bridge.stop();
  }
}
