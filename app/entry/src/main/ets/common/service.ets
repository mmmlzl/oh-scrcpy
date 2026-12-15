import native from 'libohscrcpy.so';
import display from '@ohos.display';
import hilog from '@ohos.hilog';

const TAG = 'OHScrcpy';

/**
 * 确保设备端 native 服务已启动。
 * 返回 0 表示已在运行或启动成功；非 0 为失败码。
 * Index 页与 EntryAbility.onCreate 共用，Ability 重建后无需页面先加载即可监听端口。
 */
export function ensureService(): number {
  try {
    if (native.isRunning()) {
      return 0;
    }
    const d = display.getDefaultDisplaySync();
    const rc = native.start({
      port: 1080,
      fps: 30,
      bitrate: 8000000,
      width: d.width,
      height: d.height,
      audio: true,
      audioSource: 'playback',
      fake: false
    });
    hilog.info(0x0000, TAG, 'ensureService rc=%{public}d display=%{public}dx%{public}d',
      rc, d.width, d.height);
    return rc;
  } catch (e) {
    hilog.error(0x0000, TAG, 'ensureService exception %{public}s', JSON.stringify(e));
    return -1;
  }
}
