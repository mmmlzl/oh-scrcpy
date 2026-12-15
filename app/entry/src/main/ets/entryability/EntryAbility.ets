import UIAbility from '@ohos.app.ability.UIAbility';
import window from '@ohos.window';
import hilog from '@ohos.hilog';
import { BusinessError } from '@ohos.base';
import { ensureService } from '../common/service';
import { ensureBackgroundTask } from '../common/background';

const TAG = 'OHScrcpy';

export default class EntryAbility extends UIAbility {
  onCreate(): void {
    // 进程被回收后 aa start 冷启动时 onCreate 先于页面执行：立即恢复监听，
    // 桌面端重连后无需人工点“启动服务”。
    const rc = ensureService();
    hilog.info(0x0000, TAG, 'onCreate ensureService rc=%{public}d', rc);
  }

  onForeground(): void {
    // Ability 回到前台时补申请长时任务（页面重建时 aboutToAppear 也会申请）
    ensureBackgroundTask(this.context);
  }

  onWindowStageCreate(windowStage: window.WindowStage): void {
    windowStage.loadContent('pages/Index', (err) => {
      if (err.code) {
        hilog.error(0x0000, TAG, 'loadContent failed: %{public}s',
          JSON.stringify(err));
      }
    });
    try {
      windowStage.getMainWindow((err: BusinessError, win: window.Window) => {
        if (err.code) {
          hilog.error(0x0000, TAG, 'getMainWindow failed: %{public}s',
            JSON.stringify(err));
          return;
        }
        // App 在前台时保持屏幕常亮，降低熄屏停帧的概率
        win.setWindowKeepScreenOn(true).catch((e: BusinessError) => {
          hilog.warn(0x0000, TAG, 'setWindowKeepScreenOn failed: %{public}s',
            JSON.stringify(e));
        });
      });
    } catch (e) {
      hilog.error(0x0000, TAG, 'getMainWindow exception: %{public}s',
        JSON.stringify(e));
    }
  }
}
