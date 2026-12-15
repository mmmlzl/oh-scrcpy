import backgroundTaskManager from '@ohos.resourceschedule.backgroundTaskManager';
import wantAgent from '@ohos.app.ability.wantAgent';
import abilityAccessCtrl from '@ohos.abilityAccessCtrl';
import common from '@ohos.app.ability.common';
import { BusinessError } from '@ohos.base';
import hilog from '@ohos.hilog';

const TAG = 'OHScrcpy';

// 按优先级尝试的长时任务模式。audioRecording 即官方口径的
// 「后台录制与录屏」；其余为兜底探测。
const PRIMARY_MODES: string[] = ['audioRecording', 'dataTransfer'];
const FALLBACK_CHAINS: string[][] = [
  ['audioRecording'],
  ['multiDeviceConnection'],
  ['audioPlayback'],
  ['dataTransfer']
];

// 模块级状态：页面重建/Ability 往返前台都不丢
let bgActive: boolean = false;
let bgTaskId: number = -1;
let bgModes: string[] = [];
let retryTimer: number = -1;
let updateTimer: number = -1;
let listenersReady: boolean = false;

export function isBackgroundActive(): boolean {
  return bgActive;
}

export function backgroundText(): string {
  if (bgActive) {
    return '后台保活：长时任务已生效（系统通知不可移除）';
  }
  return '后台保活：未生效，正在重试（退后台可能被回收，桌面端会自动拉起）';
}

function logBusiness(prefix: string, e: BusinessError): void {
  hilog.error(0x0000, TAG, '%{public}s code=%{public}d msg=%{public}s',
    prefix, e.code, e.message);
}

/** 申请长时任务所需的 user_grant 权限（弹系统授权框，已经被拒绝也继续）。 */
export function requestBgPermissions(ctx: common.UIAbilityContext): void {
  try {
    const at = abilityAccessCtrl.createAtManager();
    at.requestPermissionsFromUser(ctx, [
      'ohos.permission.MICROPHONE',
      'ohos.permission.DISTRIBUTED_DATASYNC'
    ])
      .then((result) => {
        hilog.info(0x0000, TAG, '权限申请结果 authResults=%{public}s',
          JSON.stringify(result.authResults));
      })
      .catch((e: BusinessError) => {
        logBusiness('权限申请失败', e);
      });
  } catch (e) {
    hilog.error(0x0000, TAG, '权限申请异常 %{public}s', JSON.stringify(e));
  }
}

function buildWantAgent() {
  const info: wantAgent.WantAgentInfo = {
    wants: [{ bundleName: 'com.ohscrcpy.server', abilityName: 'EntryAbility' }],
    actionType: wantAgent.OperationType.START_ABILITY,
    requestCode: 0,
    actionFlags: [wantAgent.WantAgentFlags.CONSTANT_FLAG]
  };
  return wantAgent.getWantAgent(info);
}

function clearRetry(): void {
  if (retryTimer >= 0) {
    clearTimeout(retryTimer);
    retryTimer = -1;
  }
}

function scheduleEnsure(ctx: common.UIAbilityContext, delayMs: number): void {
  clearRetry();
  retryTimer = setTimeout(() => {
    retryTimer = -1;
    ensureBackgroundTask(ctx);
  }, delayMs);
}

function startUpdateTimer(ctx: common.UIAbilityContext): void {
  if (updateTimer >= 0) {
    clearInterval(updateTimer);
    updateTimer = -1;
  }
  if (bgModes.indexOf('dataTransfer') < 0) {
    return; // dataTransfer 才要求定期 update
  }
  updateTimer = setInterval(() => {
    if (!bgActive) {
      return;
    }
    backgroundTaskManager.updateBackgroundRunning(ctx, bgModes)
      .then(() => {
        hilog.info(0x0000, TAG, '长时任务 update 成功');
      })
      .catch((e: BusinessError) => {
        hilog.warn(0x0000, TAG, '长时任务 update 失败 code=%{public}d msg=%{public}s',
          e.code, e.message);
      });
  }, 300000);
}

function registerListeners(ctx: common.UIAbilityContext): void {
  if (listenersReady) {
    return;
  }
  listenersReady = true;
  try {
    backgroundTaskManager.on('continuousTaskCancel',
      (info: backgroundTaskManager.ContinuousTaskCancelInfo) => {
        hilog.warn(0x0000, TAG,
          '长时任务被取消 id=%{public}d reason=%{public}d detailed=%{public}s',
          info.id, info.reason, JSON.stringify(info.detailedReason));
        bgActive = false;
        bgModes = [];
        const userCancel = info.reason === backgroundTaskManager.ContinuousTaskCancelReason.USER_CANCEL
          || info.reason === backgroundTaskManager.ContinuousTaskCancelReason.USER_CANCEL_REMOVE_NOTIFICATION;
        scheduleEnsure(ctx, userCancel ? 60000 : 10000);
      });
    backgroundTaskManager.on('continuousTaskSuspend',
      (info: backgroundTaskManager.ContinuousTaskSuspendInfo) => {
        hilog.warn(0x0000, TAG,
          '长时任务被挂起 id=%{public}d suspend=%{public}s reason=%{public}d',
          info.continuousTaskId, JSON.stringify(info.suspendState), info.suspendReason);
      });
    hilog.info(0x0000, TAG, '长时任务事件监听已注册');
  } catch (e) {
    hilog.error(0x0000, TAG, '注册长时任务监听失败 %{public}s', JSON.stringify(e));
  }
}

function startChain(ctx: common.UIAbilityContext, index: number): void {
  if (bgActive) {
    return;
  }
  let modes: string[] = [];
  if (index === 0) {
    modes = PRIMARY_MODES;
  } else if (index - 1 < FALLBACK_CHAINS.length) {
    modes = FALLBACK_CHAINS[index - 1];
  } else {
    hilog.error(0x0000, TAG, '所有后台长时任务模式均被拒绝，60s 后重试');
    scheduleEnsure(ctx, 60000);
    return;
  }
  buildWantAgent()
    .then((agent) => {
      backgroundTaskManager.startBackgroundRunning(ctx, modes, agent)
        .then((notification: backgroundTaskManager.ContinuousTaskNotification) => {
          const id = notification.continuousTaskId;
          bgActive = true;
          bgTaskId = id === undefined ? -1 : id;
          bgModes = modes;
          hilog.info(0x0000, TAG,
            '长时任务已启动 modes=%{public}s id=%{public}d',
            JSON.stringify(modes), bgTaskId);
          startUpdateTimer(ctx);
        })
        .catch((e: BusinessError) => {
          hilog.error(0x0000, TAG,
            '长时任务模式失败 modes=%{public}s code=%{public}d msg=%{public}s',
            JSON.stringify(modes), e.code, e.message);
          startChain(ctx, index + 1);
        });
    })
    .catch((e: BusinessError) => {
      logBusiness('getWantAgent 失败', e);
      scheduleEnsure(ctx, 60000);
    });
}

/** 幂等：已生效则直接返回；否则查重后按优先级申请，失败自动重试。 */
export function ensureBackgroundTask(ctx: common.UIAbilityContext): void {
  if (bgActive) {
    return;
  }
  registerListeners(ctx);
  backgroundTaskManager.getAllContinuousTasks(ctx)
    .then((tasks: backgroundTaskManager.ContinuousTaskInfo[]) => {
      const list = tasks === undefined ? [] : tasks;
      if (list.length > 0) {
        bgActive = true;
        bgTaskId = list[0].continuousTaskId;
        bgModes = list[0].backgroundModes;
        hilog.info(0x0000, TAG,
          '已有长时任务在运行 id=%{public}d modes=%{public}s',
          bgTaskId, JSON.stringify(bgModes));
        startUpdateTimer(ctx);
        return;
      }
      startChain(ctx, 0);
    })
    .catch((e: BusinessError) => {
      logBusiness('getAllContinuousTasks 失败（继续尝试申请）', e);
      startChain(ctx, 0);
    });
}

export function stopBackgroundTask(ctx: common.UIAbilityContext): void {
  clearRetry();
  if (updateTimer >= 0) {
    clearInterval(updateTimer);
    updateTimer = -1;
  }
  if (!bgActive) {
    return;
  }
  bgActive = false;
  const id = bgTaskId;
  bgTaskId = -1;
  bgModes = [];
  const stopPromise: Promise<void> = id >= 0
    ? backgroundTaskManager.stopBackgroundRunning(ctx, id)
    : backgroundTaskManager.stopBackgroundRunning(ctx);
  stopPromise
    .then(() => {
      hilog.info(0x0000, TAG, '长时任务已停止');
    })
    .catch((e: BusinessError) => {
      logBusiness('停止长时任务失败', e);
    });
}
