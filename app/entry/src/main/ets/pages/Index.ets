import native from 'libohscrcpy.so';
import hilog from '@ohos.hilog';
import common from '@ohos.app.ability.common';
import { ensureService } from '../common/service';
import {
  ensureBackgroundTask,
  requestBgPermissions,
  stopBackgroundTask,
  backgroundText
} from '../common/background';

const TAG = 'OHScrcpy';

@Entry
@Component
struct Index {
  @State running: boolean = false;
  @State message: string = '正在启动…';
  @State detail: string = '';
  @State bgText: string = '后台保活：申请中…';
  private timerId: number = -1;

  aboutToAppear(): void {
    this.timerId = setInterval(() => this.refresh(), 1000);
    this.startServer();
  }

  aboutToDisappear(): void {
    if (this.timerId >= 0) {
      clearInterval(this.timerId);
      this.timerId = -1;
    }
  }

  startServer(): void {
    try {
      const rc = ensureService();
      if (rc === 0) {
        this.running = true;
        this.message = '服务已启动，等待 PC 连接（127.0.0.1:1080）';
      } else {
        this.message = '启动失败 rc=' + rc;
      }
      const ctx = getContext(this) as common.UIAbilityContext;
      // 先拿权限（拒绝也继续），再由 background.ets 申请/重试长时任务
      requestBgPermissions(ctx);
      ensureBackgroundTask(ctx);
      this.refresh();
    } catch (e) {
      this.message = '启动异常: ' + JSON.stringify(e);
      hilog.error(0x0000, TAG, 'start exception %{public}s', JSON.stringify(e));
    }
  }

  stopServer(): void {
    try {
      native.stop();
      stopBackgroundTask(getContext(this) as common.UIAbilityContext);
      this.message = '已请求停止服务';
      setTimeout(() => this.refresh(), 800);
    } catch (e) {
      this.message = '停止异常: ' + JSON.stringify(e);
    }
  }

  refresh(): void {
    try {
      const s = native.getStats();
      const wasRunning = this.running;
      this.running = s.running;
      const audioText = s.audioSource === 2 ? '麦克风' : (s.audioSource === 1 ? '内录' : '关闭');
      this.detail = '采集 ' + s.width + 'x' + s.height + '　已发送 ' + s.framesSent + ' 帧'
        + '　音频 ' + audioText
        + (s.clientConnected ? '　PC 已连接' : '　等待连接');
      this.bgText = backgroundText();
      if (wasRunning && !s.running) {
        this.message = '服务未运行';
      }
    } catch (e) {
      // NAPI 暂不可用时不打断 UI
    }
  }

  build() {
    Column({ space: 16 }) {
      Text('OHScrcpy Server')
        .fontSize(26)
        .fontWeight(FontWeight.Bold)
        .fontColor('#E8F0FF')
      Text(this.message)
        .fontSize(16)
        .fontColor('#9FC3FF')
        .textAlign(TextAlign.Center)
        .padding({ left: 24, right: 24 })
      Text(this.detail)
        .fontSize(14)
        .fontColor('#8A94A6')
        .textAlign(TextAlign.Center)
        .padding({ left: 24, right: 24 })
      Row({ space: 24 }) {
        Button('启动服务')
          .onClick(() => this.startServer())
          .enabled(!this.running)
        Button('停止服务')
          .onClick(() => this.stopServer())
          .enabled(this.running)
      }
      .margin({ top: 12 })
      Text('提示：' + this.bgText + '\n' +
        '请保持屏幕常亮（设置 > 显示 > 休眠 > 永不，或开发者选项"充电时保持唤醒"）。\n' +
        'PC 端连接时若弹出录屏授权，请点"允许"；控制注入由 PC 侧 uitest 完成。')
        .fontSize(12)
        .fontColor('#5F6B7C')
        .textAlign(TextAlign.Center)
        .padding({ left: 24, right: 24 })
    }
    .width('100%')
    .height('100%')
    .justifyContent(FlexAlign.Center)
    .backgroundColor('#101418')
  }
}
