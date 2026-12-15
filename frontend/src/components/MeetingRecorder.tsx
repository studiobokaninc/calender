import React, { useState, useEffect, useRef } from 'react';
import {
  Box, Button, Typography, Paper, Dialog, DialogTitle,
  DialogContent, DialogActions, CircularProgress, Alert, IconButton, Tooltip,
  TextField, Autocomplete, Chip
} from '@mui/material';
import {
  Mic as MicIcon,
  Stop as StopIcon,
  Pause as PauseIcon,
  PlayArrow as PlayArrowIcon,
  VolumeOff as VolumeOffIcon,
  VolumeUp as VolumeUpIcon,
  Warning as WarningIcon
} from '@mui/icons-material';
import api from '../services/api';
import { saveChunk, deleteChunk, getUnsentChunks, clearMeetingChunks } from '../utils/indexedDB';
import { acquireRecorderLock, isRecorderLocked, notifyRecorderChanged } from '../utils/recorderWindow';
import {
  SILENCE_LIMIT_MS, SILENCE_GRACE_MS, LENGTH_LIMIT_MS, LENGTH_GRACE_MS, LENGTH_EXTENSION_MS, hasVoice, beep
} from '../utils/recordingAutoStop';

interface MeetingRecorderProps {
  projectId: number;
  onRecordingStart?: () => void;
  onRecordingComplete: () => void;
}

interface SavedRecording {
  meetingId: number;
  meetingUuid: string;
  projectId: number;
  title: string;
  startTime: number;
  attendees?: string[];
}

class RecorderBusyError extends Error {}

const loadSavedRecording = (): SavedRecording | null => {
  try {
    return JSON.parse(localStorage.getItem('current_recording') || 'null');
  } catch (e) {
    console.error('Failed to parse saved recording:', e);
    return null;
  }
};

// この端末に残っている未送信チャンクを送る（失敗時は端末側のデータを消さずに例外を投げる）
const sendUnsentChunks = async (meetingId: number) => {
  for (const item of await getUnsentChunks(meetingId)) {
    const formData = new FormData();
    formData.append('file', item.blob, `chunk_${item.index}.webm`);
    formData.append('chunk_index', item.index.toString());
    await api.post(`/meetings/${meetingId}/record/chunk`, formData, {
      headers: { 'Content-Type': 'multipart/form-data' }
    });
    await deleteChunk(meetingId, item.index);
  }
};

// 参加者名の自由入力欄（開始・停止両ダイアログで共用。ProjectMeetingsからも再利用）
export const AttendeesInput: React.FC<{ value: string[]; onChange: (v: string[]) => void }> = ({ value, onChange }) => (
  <Autocomplete
    multiple
    freeSolo
    options={[]}
    value={value}
    onChange={(_e, newValue) => onChange(newValue as string[])}
    renderTags={(tagValue, getTagProps) =>
      tagValue.map((option, index) => (
        <Chip variant="outlined" label={option} size="small" {...getTagProps({ index })} />
      ))
    }
    renderInput={(params) => (
      <TextField
        {...params}
        variant="outlined"
        label="会議参加者（任意）"
        placeholder="名前を入力してEnter"
        helperText="登録ユーザーでなくても自由に入力できます。議事録の担当者名の精度が上がります。"
        sx={{ mt: 1 }}
      />
    )}
  />
);

const MeetingRecorder: React.FC<MeetingRecorderProps> = ({ projectId, onRecordingStart, onRecordingComplete }) => {
  const [isRecording, setIsRecording] = useState(false);
  const [isPaused, setIsPaused] = useState(false);
  const [isMuted, setIsMuted] = useState(false);
  const [isSaving, setIsSaving] = useState(false);
  const [timer, setTimer] = useState(0);
  const [title, setTitle] = useState('');
  const [error, setError] = useState<string | null>(null);
  const [uploadingStatus, setUploadingStatus] = useState<string>('');
  // 再送を繰り返しているチャンク番号（送れたら消える）
  const [failingChunks, setFailingChunks] = useState<number[]>([]);
  const [authExpired, setAuthExpired] = useState(false);

  // 停止し忘れ対策: 応答がなければ deadline に自動停止する
  const [autoStopPrompt, setAutoStopPrompt] = useState<{ reason: 'silence' | 'length'; deadline: number } | null>(null);
  const [autoStopNotice, setAutoStopNotice] = useState<string | null>(null);
  const lastVoiceAtRef = useRef(0);
  const lengthLimitAtRef = useRef(0);

  // 復旧ダイアログ用
  const [pendingRecording, setPendingRecording] = useState<SavedRecording | null>(null);
  const [isRecovering, setIsRecovering] = useState(false);

  // 開始ダイアログ（タイトル＋参加者）
  const [showStartDialog, setShowStartDialog] = useState(false);
  const [draftTitle, setDraftTitle] = useState('');
  const [draftAttendees, setDraftAttendees] = useState<string[]>([]);

  // 停止確認ダイアログ（参加者の追記・修正が可能）
  const [showStopDialog, setShowStopDialog] = useState(false);
  const [stopAttendees, setStopAttendees] = useState<string[]>([]);

  // このセッションで確定している参加者（復旧フローや停止ダイアログの初期値に使う）
  const sessionAttendeesRef = useRef<string[]>([]);

  // マイク(getUserMedia)はセキュアコンテキスト(HTTPS/localhost)限定。http://<LAN-IP> 等では
  // navigator.mediaDevices が無く、Chromeのサイト設定でもマイク許可がグレーアウトして変更できない。
  const [showMicHelp, setShowMicHelp] = useState(false);
  const micUnavailable = typeof window !== 'undefined'
    && (!window.isSecureContext || !navigator.mediaDevices?.getUserMedia);
  const pageOrigin = typeof window !== 'undefined' ? window.location.origin : '';
  const copyText = async (text: string) => {
    try {
      if (navigator.clipboard?.writeText) { await navigator.clipboard.writeText(text); return; }
    } catch { /* fallthrough to execCommand */ }
    try {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); document.execCommand('copy'); document.body.removeChild(ta);
    } catch { /* noop */ }
  };

  const streamRef = useRef<MediaStream | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);
  const chunkIntervalRef = useRef<NodeJS.Timeout | null>(null);
  const timerIntervalRef = useRef<NodeJS.Timeout | null>(null);
  
  const currentChunkIndexRef = useRef<number>(0);
  const isStoppingRef = useRef<boolean>(false);
  const wakeLockRef = useRef<any>(null);
  const releaseLockRef = useRef<(() => void) | null>(null);
  const releaseRecorderLock = () => {
    releaseLockRef.current?.();
    releaseLockRef.current = null;
  };
  
  const meetingIdRef = useRef<number | null>(null);
  const [activeMeetingId, setActiveMeetingId] = useState<number | null>(null);

  // マウント時に未完了の録音がないかチェック（別ウィンドウで録音中のものは「中断」ではないので除く）
  useEffect(() => {
    const saved = loadSavedRecording();
    if (!saved) return;
    let cancelled = false;
    isRecorderLocked().then((locked) => {
      if (!cancelled && !locked) setPendingRecording(saved);
    });
    return () => { cancelled = true; };
  }, []);

  // 録音タイマーの管理
  useEffect(() => {
    if (isRecording && !isPaused) {
      timerIntervalRef.current = setInterval(() => {
        setTimer((prev) => prev + 1);
      }, 1000);
    } else {
      if (timerIntervalRef.current) clearInterval(timerIntervalRef.current);
    }
    return () => {
      if (timerIntervalRef.current) clearInterval(timerIntervalRef.current);
    };
  }, [isRecording, isPaused]);

  // グローバルフラグの管理（SPA内の画面移動やログアウト時に検知可能にする）
  useEffect(() => {
    (window as any).__isMeetingRecordingActive = isRecording || isSaving;
    return () => {
      (window as any).__isMeetingRecordingActive = false;
    };
  }, [isRecording, isSaving]);

  // 停止し忘れの監視。PCのスリープから復帰した直後に即停止しないよう、期限は確認を出した時点から数える。
  useEffect(() => {
    if (!isRecording || isSaving) return;
    const id = setInterval(() => {
      if (isStoppingRef.current) return;
      const now = Date.now();
      if (!autoStopPrompt) {
        if (now >= lengthLimitAtRef.current) {
          setAutoStopPrompt({ reason: 'length', deadline: now + LENGTH_GRACE_MS });
          beep();
        } else if (now - lastVoiceAtRef.current >= SILENCE_LIMIT_MS) {
          setAutoStopPrompt({ reason: 'silence', deadline: now + SILENCE_GRACE_MS });
          beep();
        }
      } else if (autoStopPrompt.reason === 'silence' && now - lastVoiceAtRef.current < SILENCE_LIMIT_MS) {
        setAutoStopPrompt(null); // 声が戻った
      } else if (now >= autoStopPrompt.deadline) {
        const reason = autoStopPrompt.reason;
        setAutoStopPrompt(null);
        setAutoStopNotice(
          reason === 'silence'
            ? '長時間、声が入らなかったため、録音を自動で終了しました。'
            : '録音が長時間続いたため、自動で終了しました。会議が続いている場合は、新しく録音を開始してください。'
        );
        setShowStopDialog(false);
        stopRecording(sessionAttendeesRef.current);
      }
    }, 1000);
    return () => clearInterval(id);
  }, [isRecording, isSaving, autoStopPrompt]);

  // 確認に応答があるまで、1分ごとに音で知らせる
  useEffect(() => {
    if (!autoStopPrompt) return;
    const id = setInterval(beep, 60000);
    return () => clearInterval(id);
  }, [autoStopPrompt]);

  const handleKeepRecording = () => {
    const now = Date.now();
    lastVoiceAtRef.current = now;
    lengthLimitAtRef.current = Math.max(lengthLimitAtRef.current, now + LENGTH_EXTENSION_MS);
    setAutoStopPrompt(null);
  };

  // 録音中であることをサーバーへ定期通知する。途絶えるとサーバー側が録音を自動確定するため、
  // チャンクが発生しない一時停止中も送り続ける。
  useEffect(() => {
    if (!isRecording || !activeMeetingId) return;
    const sendHeartbeat = () => {
      api.post(`/meetings/${activeMeetingId}/record/heartbeat`)
        .then(() => setAuthExpired(false))
        .catch((e) => {
          if (e?.response?.status === 401) setAuthExpired(true);
          console.warn('Recording heartbeat failed:', e);
        });
    };
    sendHeartbeat();
    const id = setInterval(sendHeartbeat, 15000);
    return () => clearInterval(id);
  }, [isRecording, activeMeetingId]);

  // 録音中または保存中にブラウザを閉じる・他サイトへ移動する・リロードする場合の警告ダイアログ
  useEffect(() => {
    const handleBeforeUnload = (e: BeforeUnloadEvent) => {
      if (isRecording || isSaving) {
        e.preventDefault();
        // モダンブラウザでは戻り値またはreturnValueを設定することで標準の離脱確認ダイアログが表示される
        const message = '議事録の録音または保存処理が進行中です。ページを離れると録音が中断される可能性があります。';
        e.returnValue = message;
        return message;
      }
    };

    if (isRecording || isSaving) {
      window.addEventListener('beforeunload', handleBeforeUnload);
    }

    return () => {
      window.removeEventListener('beforeunload', handleBeforeUnload);
    };
  }, [isRecording, isSaving]);

  // 録音中のブラウザ戻る・進むボタン操作に対する警告
  useEffect(() => {
    if (!isRecording && !isSaving) return;

    window.history.pushState(null, '', window.location.href);

    const handlePopState = () => {
      const confirmed = window.confirm(
        '議事録の録音または保存処理が進行中です。前のページに戻ると録音が中断されますが、よろしいですか？'
      );
      if (!confirmed) {
        window.history.pushState(null, '', window.location.href);
      } else {
        (window as any).__isMeetingRecordingActive = false;
        window.history.back();
      }
    };

    window.addEventListener('popstate', handlePopState);
    return () => {
      window.removeEventListener('popstate', handlePopState);
    };
  }, [isRecording, isSaving]);

  // コンポーネントアンマウント時の安全なクリーンアップ
  useEffect(() => {
    return () => {
      if (chunkIntervalRef.current) {
        clearInterval(chunkIntervalRef.current);
        chunkIntervalRef.current = null;
      }
      if (timerIntervalRef.current) {
        clearInterval(timerIntervalRef.current);
        timerIntervalRef.current = null;
      }
      if (streamRef.current) {
        streamRef.current.getTracks().forEach(track => track.stop());
        streamRef.current = null;
      }
      releaseWakeLock();
      releaseRecorderLock();
      (window as any).__isMeetingRecordingActive = false;
    };
  }, []);

  // Wake Lock の取得
  const requestWakeLock = async () => {
    try {
      if ('wakeLock' in navigator) {
        wakeLockRef.current = await (navigator as any).wakeLock.request('screen');
        console.log('Wake Lock acquired successfully.');
      }
    } catch (err) {
      console.warn('Wake Lock request failed:', err);
    }
  };

  // Wake Lock の解放
  const releaseWakeLock = () => {
    if (wakeLockRef.current) {
      wakeLockRef.current.release().then(() => {
        wakeLockRef.current = null;
        console.log('Wake Lock released.');
      });
    }
  };

  // 録音開始ボタン：非セキュア接続ならヘルプを、それ以外はタイトル＋参加者ダイアログを開く
  const handleStart = () => {
    setError(null);
    if (micUnavailable) { setShowMicHelp(true); return; }
    setDraftTitle(`定例会議_${new Date().toLocaleDateString('ja-JP')}`);
    setDraftAttendees([]);
    setShowStartDialog(true);
  };

  // マイク切断・デバイス異常などで録音が続けられなくなったときの後始末。
  // 会議は「途切れた録音」として残し、同じ会議の続きを録音できるようにする。
  const interruptRecording = (message: string) => {
    if (isStoppingRef.current) return; // ユーザーが停止操作をした後は通常の完了処理に任せる
    setError(message);
    isStoppingRef.current = true;
    if (chunkIntervalRef.current) { clearInterval(chunkIntervalRef.current); chunkIntervalRef.current = null; }
    if (mediaRecorderRef.current && mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }
    streamRef.current?.getTracks().forEach(t => t.stop());
    streamRef.current = null;
    releaseWakeLock();
    releaseRecorderLock();
    setIsRecording(false);
    setPendingRecording(loadSavedRecording());
  };

  // マイクを取得し、録音ウィンドウの占有ロックを取る
  const openMicrophone = async () => {
    const release = await acquireRecorderLock();
    if (!release) throw new RecorderBusyError();
    releaseLockRef.current = release;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    streamRef.current = stream;
    // マイク切断（デバイス取り外し等）の検知。無音のまま録音が続くのを防ぐ。
    stream.getAudioTracks().forEach(track => {
      track.onended = () => interruptRecording('マイクの接続が切れたため、録音が止まりました。マイクを確認して「続きを録音」を押してください。');
    });
  };

  // マイク取得後、指定のチャンク番号から録音を始める（新規・続きで共用）
  const beginRecording = async (meetingId: number, firstChunkIndex: number) => {
    meetingIdRef.current = meetingId;
    setActiveMeetingId(meetingId);
    setIsRecording(true);
    setIsPaused(false);
    setIsMuted(false);
    setTimer(firstChunkIndex * 60);
    setFailingChunks([]);
    setAuthExpired(false);
    currentChunkIndexRef.current = firstChunkIndex;
    isStoppingRef.current = false;
    lastVoiceAtRef.current = Date.now();
    lengthLimitAtRef.current = Date.now() + LENGTH_LIMIT_MS;
    setAutoStopPrompt(null);
    setAutoStopNotice(null);
    onRecordingStart?.();

    await requestWakeLock();
    startChunkRecording();
    // 60秒ごとのチャンクローテーション
    chunkIntervalRef.current = setInterval(() => {
      rotateChunk();
    }, 60000);

    // カレンダー本体（ヘッダーインジケーター等）へ録音開始を通知
    notifyRecorderChanged();
  };

  const abortStart = (err: any, fallbackMessage: string) => {
    console.error('Failed to start recording:', err);
    streamRef.current?.getTracks().forEach(t => t.stop());
    streamRef.current = null;
    releaseRecorderLock();
    const detail = err?.response?.data?.detail;
    if (err instanceof RecorderBusyError) {
      setError('このブラウザの別のウィンドウで録音中です。そちらのウィンドウで停止してください。');
    } else if (typeof detail === 'string') {
      setError(detail);
    } else {
      setError(fallbackMessage);
    }
  };

  // ダイアログ確定後の実際の録音開始処理
  const handleConfirmStart = async () => {
    setShowStartDialog(false);
    const finalTitle = draftTitle.trim() || `定例会議_${new Date().toLocaleDateString('ja-JP')}`;
    const attendeeNames = draftAttendees.map(a => a.trim()).filter(Boolean);
    setTitle(finalTitle);
    sessionAttendeesRef.current = attendeeNames;

    try {
      await openMicrophone();

      const formData = new FormData();
      formData.append('title', finalTitle);
      formData.append('date', new Date().toISOString());
      formData.append('attendees', JSON.stringify(attendeeNames));
      const res = await api.post(`/projects/${projectId}/meetings/record/start`, formData);
      const { meeting_id, meeting_uuid } = res.data;

      // ローカルストレージへの保存（復旧用）
      localStorage.setItem('current_recording', JSON.stringify({
        meetingId: meeting_id,
        meetingUuid: meeting_uuid,
        projectId,
        title: finalTitle,
        startTime: Date.now(),
        attendees: attendeeNames
      }));
      await beginRecording(meeting_id, 0);
    } catch (err) {
      abortStart(err, 'マイクの使用許可がないか、録音セッションの開始に失敗しました。');
    }
  };

  // 途切れた録音の続きを、同じ会議として録音する
  const handleResume = async () => {
    if (!pendingRecording) return;
    setIsRecovering(true);
    setError(null);
    try {
      await openMicrophone();
      // 番号が衝突しないよう、端末に残っているチャンクを先に送ってから続きの番号をもらう
      await sendUnsentChunks(pendingRecording.meetingId);
      const res = await api.post(`/meetings/${pendingRecording.meetingId}/record/resume`);
      setTitle(pendingRecording.title);
      sessionAttendeesRef.current = pendingRecording.attendees || [];
      setPendingRecording(null);
      await beginRecording(pendingRecording.meetingId, res.data.next_chunk_index);
    } catch (err) {
      abortStart(err, '録音を再開できませんでした。マイクの許可とサーバーへの接続を確認してください。');
    } finally {
      setIsRecovering(false);
    }
  };

  // チャンク録音処理
  const startChunkRecording = () => {
    if (!streamRef.current) return;

    audioChunksRef.current = [];
    
    // ブラウザごとの適切なmimeTypeの選択
    let options = { mimeType: 'audio/webm;codecs=opus' };
    if (!MediaRecorder.isTypeSupported(options.mimeType)) {
      options = { mimeType: 'audio/webm' };
    }
    if (!MediaRecorder.isTypeSupported(options.mimeType)) {
      options = { mimeType: 'audio/ogg;codecs=opus' };
    }
    if (!MediaRecorder.isTypeSupported(options.mimeType)) {
      options = { mimeType: '' }; // ブラウザ既定値
    }

    try {
      const recorder = new MediaRecorder(streamRef.current, options);
      mediaRecorderRef.current = recorder;

      recorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) {
          audioChunksRef.current.push(e.data);
        }
      };

      recorder.onstop = async () => {
        const blob = new Blob(audioChunksRef.current, { type: options.mimeType || 'audio/webm' });
        const chunkIndex = currentChunkIndexRef.current;
        const currentMeetingId = meetingIdRef.current;

        if (!currentMeetingId) return;

        // 録音終了フラグが立っていない場合は、ただちに次のチャンクの録音を開始
        if (!isStoppingRef.current) {
          currentChunkIndexRef.current++;
          startChunkRecording();
        }

        hasVoice(blob).then((voiced) => { if (voiced) lastVoiceAtRef.current = Date.now(); });

        // IndexedDBにバックアップ保存 (送信が完了するまで保持)
        await saveChunk(currentMeetingId, chunkIndex, blob);

        // アップロード処理
        uploadChunk(currentMeetingId, chunkIndex, blob);
      };

      // MediaRecorder自体がエラーを起こした場合（ドライバ異常等）、
      // 何も知らせないと「録音中」表示のまま実際は何も録れていない状態になる。
      recorder.onerror = (event: any) => {
        console.error('MediaRecorder error:', event?.error || event);
        interruptRecording(`録音デバイスでエラーが発生し、録音が止まりました（${event?.error?.name || 'unknown'}）。「続きを録音」を押してください。`);
      };

      // 録音開始
      recorder.start();

    } catch (e) {
      console.error('Failed to initialize MediaRecorder:', e);
      setError('録音の開始に失敗しました。お使いのブラウザが録音に対応していない可能性があります。');
    }
  };

  // チャンクのローテーション（現在の録音を止めて onstop を発火させ、即時再開）
  const rotateChunk = () => {
    if (mediaRecorderRef.current && mediaRecorderRef.current.state === 'recording') {
      mediaRecorderRef.current.stop();
    }
  };

  // チャンクのアップロード（失敗時は自動で裏でリトライする）
  const uploadChunk = async (mId: number, index: number, blob: Blob, attempt = 1) => {
    const formData = new FormData();
    formData.append('file', blob, `chunk_${index}.webm`);
    formData.append('chunk_index', index.toString());

    try {
      setUploadingStatus(`チャンク ${index + 1} 送信中...`);
      await api.post(`/meetings/${mId}/record/chunk`, formData, {
        headers: { 'Content-Type': 'multipart/form-data' }
      });
      // 送信成功したためIndexedDBから削除
      await deleteChunk(mId, index);
      setUploadingStatus('');
      setFailingChunks(prev => prev.filter(i => i !== index));
      setAuthExpired(false);
    } catch (err: any) {
      console.warn(`Chunk ${index} upload failed (attempt ${attempt}):`, err);
      const st = err?.response?.status;
      if (st === 400 || st === 404) {
        // 会議が削除・確定済みなど、再送しても受け付けられない
        setError(`音声をサーバーに保存できません（${err.response?.data?.detail || st}）。録音データはこのブラウザに残っています。`);
        return;
      }
      // 通信断・サーバー再起動・ログイン切れは、いずれ回復するので送れるまで続ける。
      // ログイン切れは、別タブで再ログインされれば次の試行から新しいトークンが使われる。
      if (st === 401) setAuthExpired(true);
      if (attempt >= 3) setFailingChunks(prev => (prev.includes(index) ? prev : [...prev, index]));
      setTimeout(() => {
        uploadChunk(mId, index, blob, attempt + 1);
      }, Math.min(5000 * attempt, 30000));
    }
  };

  // 一時停止・再開
  const handlePauseToggle = () => {
    if (!mediaRecorderRef.current) return;

    try {
      if (isPaused) {
        mediaRecorderRef.current.resume();
        setIsPaused(false);
      } else {
        mediaRecorderRef.current.pause();
        setIsPaused(true);
      }
    } catch (e) {
      console.error('Failed to toggle pause state:', e);
      setError('一時停止/再開の操作に失敗しました。録音デバイスの状態を確認してください。');
    }
  };

  // ミュート・解除（音声トラックを有効/無効化する）
  const handleMuteToggle = () => {
    if (!streamRef.current) return;

    try {
      const audioTrack = streamRef.current.getAudioTracks()[0];
      if (audioTrack) {
        audioTrack.enabled = isMuted; // 有効化フラグを設定
        setIsMuted(!isMuted);
      }
    } catch (e) {
      console.error('Failed to toggle mute state:', e);
      setError('ミュート/解除の操作に失敗しました。');
    }
  };

  // 録音停止ボタン：確認＋参加者の最終確認ダイアログを開く
  const handleStop = () => {
    if (!mediaRecorderRef.current || !meetingIdRef.current) return;
    setStopAttendees(sessionAttendeesRef.current);
    setShowStopDialog(true);
  };

  // ダイアログ確定後の実際の停止処理
  const handleConfirmStop = async () => {
    setShowStopDialog(false);
    await stopRecording(stopAttendees.map(a => a.trim()).filter(Boolean));
  };

  // 録音を停止し、全チャンクの送信を待って議事録作成を始める（手動停止・自動停止で共用）
  const stopRecording = async (attendeeNames: string[]) => {
    if (!mediaRecorderRef.current || !meetingIdRef.current) return;
    sessionAttendeesRef.current = attendeeNames;
    setAutoStopPrompt(null);

    setIsSaving(true);
    isStoppingRef.current = true;

    // チャンクローテーション＆経過タイマーの解除（停止時は必ず両方止める）
    // ※タイマーが止まらない不具合対策: 従来は chunkInterval のみ解除し timerInterval が回り続けていた
    if (chunkIntervalRef.current) {
      clearInterval(chunkIntervalRef.current);
      chunkIntervalRef.current = null;
    }
    if (timerIntervalRef.current) {
      clearInterval(timerIntervalRef.current);
      timerIntervalRef.current = null;
    }

    // 録音の停止（最終チャンクの onstop が走り、最後のアップロードが起動する）
    if (mediaRecorderRef.current.state !== 'inactive') {
      mediaRecorderRef.current.stop();
    }

    // マイクストリームの停止
    if (streamRef.current) {
      streamRef.current.getTracks().forEach(track => track.stop());
      streamRef.current = null;
    }

    // バックグラウンドでの全チャンクアップロード完了を待機して、完了リクエストを送る
    const currentMeetingId = meetingIdRef.current;
    const totalChunks = currentChunkIndexRef.current + 1;

    let pollAttempts = 0;
    const MAX_POLL_ATTEMPTS = 150; // 2秒間隔 * 150 = 5分でタイムアウト
    const checkAndComplete = setInterval(async () => {
      pollAttempts++;
      try {
        const unsent = await getUnsentChunks(currentMeetingId);
        if (unsent.length > 0) {
          if (pollAttempts >= MAX_POLL_ATTEMPTS) {
            clearInterval(checkAndComplete);
            setIsSaving(false);
            setUploadingStatus('');
            setError(`一部の音声データ（${unsent.length}件）を送信できませんでした。このウィンドウを閉じずにネットワークとログイン状態を確認し、もう一度「録音を終了して保存」を押してください。`);
            return;
          }
          setUploadingStatus(`残りの音声データを送信中... (残り: ${unsent.length}件)`);
          return;
        }
        clearInterval(checkAndComplete);
        setUploadingStatus('音声ファイルを結合・解析しています...');

        try {
          // 完了APIの呼び出し (force=true で結合)
          const completeData = new FormData();
          completeData.append('total_chunks', totalChunks.toString());
          completeData.append('force', 'true');
          completeData.append('attendees', JSON.stringify(attendeeNames));
          await api.post(`/meetings/${currentMeetingId}/record/complete`, completeData);

          // 成功時のみローカルをクリーンアップ
          localStorage.removeItem('current_recording');
          await clearMeetingChunks(currentMeetingId);
          releaseWakeLock();
          setIsRecording(false);
          setIsSaving(false);
          setUploadingStatus('');
          releaseRecorderLock();
          onRecordingComplete();
        } catch (err: any) {
          // 完了APIが失敗（401=認証切れ等）。UIを必ず復帰させ、原因を明示する。
          // 録音データ(IndexedDB / current_recording)は消さず、再ログイン後に「復旧」できるようにする。
          console.error('record/complete failed:', err);
          releaseWakeLock();
          releaseRecorderLock();
          setPendingRecording(loadSavedRecording());
          setIsRecording(false);
          setIsSaving(false);
          setUploadingStatus('');
          const st = err?.response?.status;
          setError(
            st === 401
              ? '録音の完了処理に失敗しました（ログインの有効期限が切れている可能性）。別のタブで再ログインしてから、下の「ここまでで議事録作成」を押してください。録音データは保存されています。'
              : '録音の完了処理に失敗しました。録音データは保存されているので、下の「ここまでで議事録作成」を押してください。'
          );
        }
      } catch (e) {
        // getUnsentChunks 等の一時エラーはリトライ継続
        console.error('Error during upload check:', e);
      }
    }, 2000);
  };

  // 中断された録音の復旧（残りのチャンクをアップロードして強制完了させる）
  const handleRecover = async () => {
    if (!pendingRecording) return;
    setIsRecovering(true);
    setError(null);

    const mId = pendingRecording.meetingId;
    const attendeeNames = pendingRecording.attendees || [];

    try {
      await sendUnsentChunks(mId);

      const finalizeData = new FormData();
      finalizeData.append('force', 'true');
      finalizeData.append('attendees', JSON.stringify(attendeeNames));
      const res = await api.post(`/meetings/${mId}/record/finalize`, finalizeData);

      if (res.data.status === 'no_data') {
        // チャンクが無くても結合済み音声が残っていれば再解析できる
        const reanalyzeData = new FormData();
        reanalyzeData.append('attendees', JSON.stringify(attendeeNames));
        await api.post(`/projects/${pendingRecording.projectId}/meetings/${mId}/reanalyze`, reanalyzeData);
      }

      localStorage.removeItem('current_recording');
      setPendingRecording(null);
      onRecordingComplete();
      alert(
        res.data.status === 'already_finalized'
          ? 'この録音はサーバー側ですでに確定済みです。会議一覧から議事録を確認してください。'
          : '中断された録音データの復旧・解析依頼が完了しました。'
      );
    } catch (err: any) {
      console.error('Failed to recover recording:', err);
      const detail = err?.response?.data?.detail;
      setError(`録音データの復旧に失敗しました。${typeof detail === 'string' ? detail : 'サーバーに接続できない可能性があります。'}（未送信のデータは端末に残っています）`);
    } finally {
      setIsRecovering(false);
    }
  };

  // 復旧データの破棄
  const handleDiscardPending = async () => {
    if (!pendingRecording) return;
    if (window.confirm('未送信の録音データを破棄しますか？この操作は取り消せません。')) {
      const mId = pendingRecording.meetingId;
      try {
        // サーバー側のレコードも削除を試みる（自動確定済みの議事録は消さない）
        // 単体取得は /api 付きのルートしか無く、プロキシが先頭の /api を1つ外すため重ねて指定する
        const { data } = await api.get(`/api/meetings/${mId}`);
        if (data.status === 'recording' || data.status === 'failed') {
          await api.delete(`/projects/${pendingRecording.projectId}/meetings/${mId}`);
        }
      } catch (e) {
        console.warn('Failed to delete pending meeting on server:', e);
      }
      localStorage.removeItem('current_recording');
      await clearMeetingChunks(mId);
      setPendingRecording(null);
    }
  };

  // 時間フォーマット (ss -> hh:mm:ss)
  const formatTime = (seconds: number) => {
    const hrs = Math.floor(seconds / 3600);
    const mins = Math.floor((seconds % 3600) / 60);
    const secs = seconds % 60;
    return [
      hrs.toString().padStart(2, '0'),
      mins.toString().padStart(2, '0'),
      secs.toString().padStart(2, '0')
    ].join(':');
  };

  return (
    <Box sx={{ mb: 3 }}>
      {error && (
        <Alert severity="error" sx={{ mb: 2 }} onClose={() => setError(null)}>
          {error}
        </Alert>
      )}

      {autoStopNotice && (
        <Alert severity="info" sx={{ mb: 2 }} onClose={() => setAutoStopNotice(null)}>
          {autoStopNotice}
        </Alert>
      )}

      {/* 停止し忘れの確認。誤って閉じて見落とさないよう、ボタン以外では閉じない */}
      <Dialog open={!!autoStopPrompt} maxWidth="sm" fullWidth>
        <DialogTitle>会議は終わりましたか？</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body1">
            {autoStopPrompt?.reason === 'silence' ? '30分以上、声が入っていません。' : '録音が長時間続いています。'}
            応答がない場合は、
            <b>{autoStopPrompt && new Date(autoStopPrompt.deadline).toLocaleTimeString('ja-JP', { hour: '2-digit', minute: '2-digit' })}</b>
            に録音を終了し、議事録を作成します。ここまでの録音は保存されます。
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => { setAutoStopPrompt(null); stopRecording(sessionAttendeesRef.current); }}>終了して議事録を作成</Button>
          <Button variant="contained" color="error" onClick={handleKeepRecording}>録音を続ける</Button>
        </DialogActions>
      </Dialog>

      {/* 非セキュア接続でマイクが使えない場合の案内バナー */}
      {micUnavailable && !isRecording && (
        <Alert
          severity="warning"
          sx={{ mb: 2 }}
          action={
            <Button color="inherit" size="small" onClick={() => setShowMicHelp(true)}>
              解決方法
            </Button>
          }
        >
          このページ（{pageOrigin}）はHTTPSではないため、ブラウザがマイクを許可しません。録音するには対処が必要です。
        </Alert>
      )}

      {/* 録音開始ダイアログ（タイトル＋参加者） */}
      <Dialog open={showStartDialog} onClose={() => setShowStartDialog(false)} maxWidth="sm" fullWidth>
        <DialogTitle>録音を開始</DialogTitle>
        <DialogContent dividers>
          <TextField
            autoFocus
            fullWidth
            label="会議のタイトル"
            value={draftTitle}
            onChange={(e) => setDraftTitle(e.target.value)}
            sx={{ mb: 2 }}
          />
          <AttendeesInput value={draftAttendees} onChange={setDraftAttendees} />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setShowStartDialog(false)}>キャンセル</Button>
          <Button variant="contained" color="error" onClick={handleConfirmStart}>開始</Button>
        </DialogActions>
      </Dialog>

      {/* 録音停止確認ダイアログ（参加者の追記・修正が可能） */}
      <Dialog open={showStopDialog} onClose={() => setShowStopDialog(false)} maxWidth="sm" fullWidth>
        <DialogTitle>録音を終了して議事録を作成しますか？</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body2" sx={{ mb: 1 }} color="text.secondary">
            参加者名を確認・追記してください。担当者名の抽出精度が上がります。
          </Typography>
          <AttendeesInput value={stopAttendees} onChange={setStopAttendees} />
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setShowStopDialog(false)}>キャンセル</Button>
          <Button variant="contained" color="error" onClick={handleConfirmStop}>終了して作成</Button>
        </DialogActions>
      </Dialog>

      {/* マイク有効化の手順ダイアログ（Chromeフラグによる回避策） */}
      <Dialog open={showMicHelp} onClose={() => setShowMicHelp(false)} maxWidth="sm" fullWidth>
        <DialogTitle>マイクを有効にする方法</DialogTitle>
        <DialogContent dividers>
          <Typography variant="body2" sx={{ mb: 2 }}>
            ブラウザのマイク（録音）は <b>HTTPS</b> か <b>localhost</b> でしか使えません。
            現在のURLは非セキュアなため、Chromeがマイクをブロックし、サイト設定のマイク許可もグレーアウトして変更できません。
          </Typography>

          <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.5 }}>方法A（このPCだけで試す）</Typography>
          <Typography variant="body2" sx={{ mb: 2 }}>
            アドレスバーで <code>http://localhost:5175</code> を開いてください（localhost は例外的にマイクが使えます）。
          </Typography>

          <Typography variant="subtitle2" sx={{ fontWeight: 700, mb: 0.5 }}>方法B（このURLのまま使う・Chrome）</Typography>
          <Box component="ol" sx={{ pl: 3, m: 0, mb: 2, '& li': { mb: 1.5 } }}>
            <li>
              次のURLをアドレスバーに貼り付けて開く：
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mt: 0.5 }}>
                <Box component="code" sx={{ px: 1, py: 0.5, bgcolor: 'action.hover', borderRadius: 1, fontSize: '0.8rem', wordBreak: 'break-all' }}>
                  chrome://flags/#unsafely-treat-insecure-origin-as-secure
                </Box>
                <Button size="small" onClick={() => copyText('chrome://flags/#unsafely-treat-insecure-origin-as-secure')}>コピー</Button>
              </Box>
            </li>
            <li>
              「Insecure origins treated as secure」のテキスト欄に次を入力：
              <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mt: 0.5 }}>
                <Box component="code" sx={{ px: 1, py: 0.5, bgcolor: 'action.hover', borderRadius: 1, fontSize: '0.8rem', wordBreak: 'break-all' }}>
                  {pageOrigin}
                </Box>
                <Button size="small" onClick={() => copyText(pageOrigin)}>コピー</Button>
              </Box>
            </li>
            <li>右のドロップダウンを <b>Enabled</b> にして、<b>Chromeを再起動</b>。</li>
            <li>再度このページを開き、「ブラウザ録音を開始」→ マイクの使用を「許可」。</li>
          </Box>

          <Typography variant="caption" color="text.secondary">
            ※方法Bはテスト用の回避策で、デバイスごとに設定が必要です。複数端末や本番運用では HTTPS 化（ngrok 等）を推奨します。
          </Typography>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setShowMicHelp(false)}>閉じる</Button>
        </DialogActions>
      </Dialog>

      {/* 復旧確認ダイアログ */}
      {pendingRecording && (
        <Paper sx={{ p: 2, mb: 2, border: '1px solid', borderColor: 'warning.main', bgcolor: 'warning.50', color: 'warning.900' }}>
          <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, mb: 1 }}>
            <WarningIcon color="warning" />
            <Typography variant="subtitle2" sx={{ fontWeight: 'bold' }}>
              途切れた録音があります
            </Typography>
          </Box>
          <Typography variant="body2" sx={{ mb: 2 }}>
            「{pendingRecording.title}」（{new Date(pendingRecording.startTime).toLocaleString('ja-JP')} 開始）の録音が途中で止まっています。会議が続いている場合は「続きを録音」を押してください。1つの議事録にまとまります。
          </Typography>
          <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap' }}>
            <Button
              variant="contained"
              color="error"
              size="small"
              onClick={handleResume}
              disabled={isRecovering || micUnavailable}
              startIcon={<MicIcon />}
            >
              続きを録音
            </Button>
            <Button
              variant="contained"
              color="warning"
              size="small"
              onClick={handleRecover}
              disabled={isRecovering}
              startIcon={isRecovering ? <CircularProgress size={16} color="inherit" /> : null}
            >
              ここまでで議事録作成
            </Button>
            <Button
              variant="outlined"
              color="error"
              size="small"
              onClick={handleDiscardPending}
              disabled={isRecovering}
            >
              破棄する
            </Button>
          </Box>
        </Paper>
      )}

      {/* 録音コントロールパネル */}
      {!isRecording ? (
        <Button
          variant="contained"
          color="error"
          startIcon={<MicIcon />}
          onClick={handleStart}
          disabled={!!pendingRecording}
          sx={{
            borderRadius: 2,
            px: 3,
            fontWeight: 600,
            boxShadow: '0 4px 12px rgba(244, 67, 54, 0.3)',
            bgcolor: '#F44336',
            '&:hover': {
              bgcolor: '#D32F2F',
              boxShadow: '0 6px 16px rgba(244, 67, 54, 0.4)',
            }
          }}
        >
          録音を開始
        </Button>
      ) : (
        <Paper
          elevation={3}
          sx={{
            p: 2.5,
            borderRadius: 3,
            borderLeft: '6px solid',
            borderColor: '#F44336',
            background: (theme) => theme.palette.mode === 'dark' ? 'rgba(255, 255, 255, 0.05)' : '#fff',
          }}
        >
          <Box sx={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 2 }}>
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 2 }}>
              {/* 赤い点滅インジケータ */}
              <Box
                sx={{
                  width: 12,
                  height: 12,
                  borderRadius: '50%',
                  bgcolor: '#F44336',
                  animation: !isPaused ? 'pulse 1.5s infinite' : 'none',
                  '@keyframes pulse': {
                    '0%': { transform: 'scale(0.95)', boxShadow: '0 0 0 0 rgba(244, 67, 54, 0.7)' },
                    '70%': { transform: 'scale(1)', boxShadow: '0 0 0 10px rgba(244, 67, 54, 0)' },
                    '100%': { transform: 'scale(0.95)', boxShadow: '0 0 0 0 rgba(244, 67, 54, 0)' },
                  }
                }}
              />
              <Box>
                <Typography variant="subtitle1" sx={{ fontWeight: 'bold' }}>
                  {title}
                </Typography>
                <Typography variant="body2" color="text.secondary">
                  {isPaused ? '録音一時停止中' : isMuted ? 'ミュート中（無音録音）' : 'ミーティングを録音中...'}
                </Typography>
              </Box>
            </Box>

            {/* タイマー表示 */}
            <Typography
              variant="h4"
              sx={{
                fontFamily: 'monospace',
                fontWeight: 'bold',
                color: isPaused ? 'text.secondary' : '#F44336'
              }}
            >
              {formatTime(timer)}
            </Typography>

            {/* アクションボタン */}
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
              {/* ミュートボタン */}
              <Tooltip title={isMuted ? 'マイクをミュート解除' : 'マイクをミュート（一時的に消音）'}>
                <IconButton
                  onClick={handleMuteToggle}
                  color={isMuted ? 'error' : 'default'}
                  disabled={isSaving}
                >
                  {isMuted ? <VolumeOffIcon /> : <VolumeUpIcon />}
                </IconButton>
              </Tooltip>

              {/* 一時停止/再開 */}
              <Tooltip title={isPaused ? '録音を再開' : '録音を一時停止'}>
                <IconButton
                  onClick={handlePauseToggle}
                  color="primary"
                  disabled={isSaving}
                >
                  {isPaused ? <PlayArrowIcon /> : <PauseIcon />}
                </IconButton>
              </Tooltip>

              {/* 終了して保存 */}
              <Button
                variant="contained"
                color="error"
                startIcon={isSaving ? <CircularProgress size={16} color="inherit" /> : <StopIcon />}
                onClick={handleStop}
                disabled={isSaving}
                sx={{ borderRadius: 2, ml: 1 }}
              >
                録音を終了して保存
              </Button>
            </Box>
          </Box>

          {authExpired && (
            <Alert
              severity="error"
              sx={{ mt: 2 }}
              action={<Button color="inherit" size="small" href="/login" target="_blank">ログイン画面を開く</Button>}
            >
              ログインの期限が切れました。<b>録音は続いています。このウィンドウは閉じず、</b>別のタブでログインし直してください。未送信の音声は自動で送信されます。
            </Alert>
          )}
          {failingChunks.length > 0 && !authExpired && (
            <Alert severity="warning" sx={{ mt: 2 }}>
              サーバーに音声を送信できていません（{failingChunks.length}件）。録音は続いていて、つながり次第自動で送信します。このウィンドウを閉じないでください。
            </Alert>
          )}

          {/* アップロード中のステータス表示 */}
          {uploadingStatus && (
            <Box sx={{ display: 'flex', alignItems: 'center', gap: 1.5, mt: 2, pt: 1.5, borderTop: '1px solid', borderColor: 'divider' }}>
              <CircularProgress size={16} />
              <Typography variant="caption" color="text.secondary">
                {uploadingStatus}
              </Typography>
            </Box>
          )}
        </Paper>
      )}
    </Box>
  );
};

export default MeetingRecorder;
