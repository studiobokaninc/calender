/**
 * 録音は専用の別ウィンドウで行う。カレンダー本体を閉じる・移動する・ログアウトしても
 * 録音（ブラウザのマイク）が止まらないようにするため。
 */
const WINDOW_NAME = 'meetingRecorder';
const LOCK_NAME = 'meeting-recorder';
const CHANNEL_NAME = 'meeting-recorder';

/** 録音ウィンドウを開く。録音中のウィンドウがあれば、遷移させずに前面へ出すだけにする。 */
export const openRecorderWindow = (projectId: number): boolean => {
  const w = window.open('', WINDOW_NAME, 'popup,width=560,height=720');
  if (!w) return false; // ポップアップブロック
  if (!(w as any).__isMeetingRecordingActive) {
    w.location.href = `/recorder?projectId=${projectId}`;
  }
  w.focus();
  return true;
};

// --- 同じブラウザでの二重録音防止（Web Locks。ウィンドウが消えれば自動で解放される） ---

/** ロックを取得し、解放関数を返す。他のウィンドウが録音中なら null。 */
export const acquireRecorderLock = (): Promise<(() => void) | null> =>
  new Promise((resolve, reject) => {
    if (!navigator.locks) { resolve(() => {}); return; }
    navigator.locks.request(LOCK_NAME, { ifAvailable: true }, (lock) => {
      if (!lock) { resolve(null); return; }
      return new Promise<void>((release) => resolve(release));
    }).catch(reject);
  });

export const isRecorderLocked = async (): Promise<boolean> => {
  if (!navigator.locks) return false;
  const state = await navigator.locks.query();
  return (state.held || []).some((l) => l.name === LOCK_NAME);
};

// --- 録音ウィンドウ → カレンダー本体への通知 ---

export const notifyRecorderChanged = () => {
  const channel = new BroadcastChannel(CHANNEL_NAME);
  channel.postMessage('changed');
  channel.close();
};

export const subscribeRecorderChanged = (callback: () => void): (() => void) => {
  const channel = new BroadcastChannel(CHANNEL_NAME);
  channel.onmessage = callback;
  return () => channel.close();
};
