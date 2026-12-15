export interface StartOptions {
  port?: number;
  fps?: number;
  bitrate?: number;
  width?: number;
  height?: number;
  audio?: boolean;
  /** 'playback' (内录) | 'mic' */
  audioSource?: string;
  fake?: boolean;
  /** 无障碍扩展回环桥端口(127.0.0.1),0=关闭;默认 1235 */
  aeaPort?: number;
}

export interface ServerStats {
  running: boolean;
  clientConnected: boolean;
  width: number;
  height: number;
  /** 0 = off, 1 = playback(内录), 2 = mic, -1 = 未知 */
  audioSource: number;
  /** bit0 = 无障碍扩展注入就绪 */
  aeaCaps: number;
  framesSent: number;
  bytesSent: number;
  audioChunksSent: number;
  audioBytesSent: number;
}

export const start: (opts?: StartOptions) => number;
export const stop: () => void;
export const isRunning: () => boolean;
export const getStats: () => ServerStats;
