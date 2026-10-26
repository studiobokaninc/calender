import React, { useEffect, useMemo, useState } from 'react';
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  Chip,
  CircularProgress,
  Dialog,
  DialogActions,
  DialogContent,
  DialogContentText,
  DialogTitle,
  Paper,
  TextField,
  Typography,
} from '@mui/material';
import { PersonAdd as PersonAddIcon } from '@mui/icons-material';
import {
  addAdminDmParticipant,
  fetchAdminDmParticipants,
  fetchAdminDmLookupProjects,
  fetchUsers,
  lookupAdminDmThreads,
  AdminDmLookupItem,
  AdminDmLookupProject,
  AdminDmParticipants,
} from '../../services/api';

interface UserOption {
  id: number;
  label: string;
}

const taskLabel = (o: AdminDmLookupItem): string =>
  `${o.project_name || '（案件なし）'} / ${o.task_name || `タスク#${o.task_id}`}${o.shot_code ? `（${o.shot_code}）` : ''}`;

type Result = { severity: 'success' | 'info' | 'error'; text: string } | null;

const errorText = (e: any): string => {
  const status = e?.response?.status;
  const detail = e?.response?.data?.detail;
  const body = typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : e?.message ?? '不明なエラー';
  return status ? `HTTP ${status}: ${body}` : body;
};

/**
 * 既存 DM スレッドへ参加者を追加する管理者用パネル（cmd_736）。
 * スレッドを一覧から選ぶか thread_id を直接入力 → 現在の参加者を表示 → 利用者を選んで追加。
 * kind="pair"（1対1符号化スレッド）は閲覧のみ。
 */
const DmParticipantsAdmin: React.FC = () => {
  const [projects, setProjects] = useState<AdminDmLookupProject[]>([]);
  const [projectId, setProjectId] = useState<number | null>(null);
  const [query, setQuery] = useState<string>('');
  const [taskOptions, setTaskOptions] = useState<AdminDmLookupItem[]>([]);
  const [lookupLoading, setLookupLoading] = useState<boolean>(false);
  const [lookupError, setLookupError] = useState<string | null>(null);
  const [selectedTask, setSelectedTask] = useState<AdminDmLookupItem | null>(null);
  const [userOptions, setUserOptions] = useState<UserOption[]>([]);
  const [threadInput, setThreadInput] = useState<string>('');
  const [threadId, setThreadId] = useState<number | null>(null);
  const [info, setInfo] = useState<AdminDmParticipants | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [selectedUser, setSelectedUser] = useState<UserOption | null>(null);
  const [confirmOpen, setConfirmOpen] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [result, setResult] = useState<Result>(null);

  useEffect(() => {
    fetchAdminDmLookupProjects()
      .then((r) => setProjects(Array.isArray(r?.items) ? r.items : []))
      .catch(() => {});
    fetchUsers()
      .then((users: any[]) => {
        setUserOptions(
          users.map((u: any) => ({
            id: u.id,
            label: (u.full_name || '').trim() || (u.name || '').trim() || u.username || u.email || String(u.id),
          })),
        );
      })
      .catch(() => {});
  }, []);

  // 入力途中の候補表示: 打鍵が止まってから lookup を呼ぶ(古い応答は捨てる)
  useEffect(() => {
    let alive = true;
    setLookupLoading(true);
    setLookupError(null);
    const timer = setTimeout(() => {
      lookupAdminDmThreads({ q: query.trim(), project_id: projectId, limit: 50 })
        .then((r) => {
          if (alive) setTaskOptions(Array.isArray(r?.items) ? r.items : []);
        })
        .catch((e: any) => {
          if (alive) {
            setTaskOptions([]);
            setLookupError(`候補を取得できませんでした（${errorText(e)}）`);
          }
        })
        .finally(() => {
          if (alive) setLookupLoading(false);
        });
    }, 300);
    return () => {
      alive = false;
      clearTimeout(timer);
    };
  }, [query, projectId]);

  const loadThread = async (id: number) => {
    setThreadId(id);
    setInfo(null);
    setLoadError(null);
    setResult(null);
    setSelectedUser(null);
    setLoading(true);
    try {
      setInfo(await fetchAdminDmParticipants(id));
    } catch (e: any) {
      setLoadError(errorText(e));
    } finally {
      setLoading(false);
    }
  };

  const onLoadClick = () => {
    setSelectedTask(null);
    const id = Number(threadInput.trim());
    if (!Number.isInteger(id) || id <= 0) {
      setLoadError('thread_id は正の整数で入力してください');
      return;
    }
    loadThread(id);
  };

  const isPair = info?.kind === 'pair';
  const memberIds = useMemo(() => new Set((info?.participants ?? []).map((p) => p.user_id)), [info]);
  const candidates = useMemo(() => userOptions.filter((u) => !memberIds.has(u.id)), [userOptions, memberIds]);

  const doAdd = async () => {
    if (threadId == null || !selectedUser) return;
    setConfirmOpen(false);
    setSubmitting(true);
    setResult(null);
    try {
      const r = await addAdminDmParticipant(threadId, selectedUser.id);
      setInfo((prev) => ({ thread_id: r.thread_id, kind: prev?.kind ?? 'participants', participants: r.participants }));
      setResult(
        r.added
          ? { severity: 'success', text: `${selectedUser.label} さんをスレッド ${threadId} に追加しました。` }
          : { severity: 'info', text: `${selectedUser.label} さんは既にこのスレッドの参加者です（変更なし）。` },
      );
      setSelectedUser(null);
    } catch (e: any) {
      setResult({ severity: 'error', text: `追加に失敗しました（${errorText(e)}）` });
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Paper variant="outlined" sx={{ borderRadius: 2, p: 2.5, mb: 3 }}>
      <Typography sx={{ fontWeight: 700, fontSize: '1.05rem', mb: 0.5 }}>スレッドへ参加者を追加</Typography>
      <Typography sx={{ fontSize: '0.9rem', color: 'text.secondary', mb: 2 }}>
        案件（任意）とタスク名/ショット名の一部を入力して候補から選ぶと、そのタスクのスレッドの現在の参加者を確認して利用者を追加できます。thread_id の直接入力も使えます。
      </Typography>

      <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'flex-start', mb: 2 }}>
        <Autocomplete
          size="small"
          sx={{ minWidth: 220, flex: '0 1 240px' }}
          options={projects}
          getOptionLabel={(o) => o.project_name || `案件#${o.project_id}`}
          isOptionEqualToValue={(a, b) => a.project_id === b.project_id}
          onChange={(_, v) => {
            setProjectId(v ? v.project_id : null);
            setSelectedTask(null);
          }}
          renderInput={(params) => <TextField {...params} label="案件で絞る（任意）" />}
          noOptionsText="該当する案件がありません"
        />
        <Autocomplete
          size="small"
          sx={{ minWidth: 320, flex: '1 1 320px' }}
          options={taskOptions}
          loading={lookupLoading}
          value={selectedTask}
          filterOptions={(x) => x}
          getOptionLabel={taskLabel}
          isOptionEqualToValue={(a, b) => a.task_id === b.task_id}
          getOptionDisabled={(o) => o.thread_id == null}
          onInputChange={(_, v, reason) => {
            if (reason === 'input' || reason === 'clear') setQuery(v);
          }}
          onChange={(_, v) => {
            setSelectedTask(v);
            if (v && v.thread_id != null) {
              setThreadInput(String(v.thread_id));
              loadThread(v.thread_id);
            }
          }}
          renderOption={(props, o) => (
            <li {...props} key={o.task_id}>
              <Box sx={{ minWidth: 0 }}>
                <Typography sx={{ fontSize: '1rem', overflowWrap: 'anywhere' }}>{taskLabel(o)}</Typography>
                <Typography sx={{ fontSize: '0.85rem', color: 'text.secondary' }}>
                  {o.thread_id == null
                    ? 'このタスクにはまだ専用スレッドがないため選べません'
                    : o.shared_task_count >= 2
                      ? `thread_id ${o.thread_id} ・ このスレッドは他に${o.shared_task_count - 1}件のタスクと共用`
                      : `thread_id ${o.thread_id}`}
                </Typography>
              </Box>
            </li>
          )}
          renderInput={(params) => (
            <TextField {...params} label="タスク名/ショット名で探す" helperText={lookupError ?? undefined} error={!!lookupError} />
          )}
          noOptionsText={lookupLoading ? '検索中…' : '該当するタスクがありません'}
        />
        <TextField
          size="small"
          label="thread_id を直接入力"
          value={threadInput}
          onChange={(e) => setThreadInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') onLoadClick();
          }}
          sx={{ width: 220 }}
        />
        <Button variant="outlined" onClick={onLoadClick} sx={{ height: 40, fontSize: '0.95rem' }}>
          参加者を表示
        </Button>
      </Box>

      {loading && <CircularProgress size={26} />}
      {loadError && (
        <Alert severity="error" sx={{ fontSize: '0.95rem', mb: 2 }}>
          {loadError}
        </Alert>
      )}

      {info && (
        <>
          <Typography sx={{ fontWeight: 700, fontSize: '0.95rem', mb: 1 }}>
            {selectedTask ? taskLabel(selectedTask) : `スレッド ${info.thread_id}`} の現在の参加者（{info.participants.length}人）
            <Typography component="span" sx={{ fontSize: '0.8rem', color: 'text.secondary', ml: 1 }}>
              thread_id {info.thread_id}
            </Typography>
          </Typography>
          {selectedTask && selectedTask.shared_task_count >= 2 && (
            <Alert severity="warning" sx={{ fontSize: '0.95rem', mb: 1.5 }}>
              このスレッドは他に{selectedTask.shared_task_count - 1}件のタスクと共用です。
            </Alert>
          )}
          <Box sx={{ display: 'flex', gap: 1, flexWrap: 'wrap', mb: 2 }}>
            {info.participants.length === 0 && (
              <Typography sx={{ fontSize: '0.9rem', color: 'text.secondary' }}>参加者はいません。</Typography>
            )}
            {info.participants.map((p) => (
              <Chip
                key={p.user_id}
                label={`${p.name || `#${p.user_id}`}${p.email ? `（${p.email}）` : ''}`}
                sx={{ fontSize: '0.9rem', height: 32, maxWidth: '100%' }}
              />
            ))}
          </Box>

          {isPair && (
            <Alert severity="info" sx={{ fontSize: '0.95rem', mb: 2 }}>
              これは1対1のスレッドです。参加者は ID の符号で決まっており、追加すると意味が壊れるため、閲覧のみで追加できません。
            </Alert>
          )}

          <Box sx={{ display: 'flex', gap: 1.5, flexWrap: 'wrap', alignItems: 'flex-start' }}>
            <Autocomplete
              size="small"
              sx={{ minWidth: 320, flex: '1 1 320px' }}
              disabled={isPair || submitting}
              options={candidates}
              value={selectedUser}
              getOptionLabel={(o) => o.label}
              isOptionEqualToValue={(a, b) => a.id === b.id}
              onChange={(_, v) => setSelectedUser(v)}
              renderInput={(params) => <TextField {...params} label="追加する利用者" />}
              noOptionsText="該当する利用者がいません"
            />
            <Button
              variant="contained"
              startIcon={<PersonAddIcon />}
              disabled={isPair || submitting || !selectedUser}
              onClick={() => setConfirmOpen(true)}
              sx={{ height: 40, fontSize: '0.95rem' }}
            >
              追加
            </Button>
          </Box>
        </>
      )}

      {result && (
        <Alert severity={result.severity} sx={{ fontSize: '0.95rem', mt: 2 }} onClose={() => setResult(null)}>
          {result.text}
        </Alert>
      )}

      <Dialog open={confirmOpen} onClose={() => setConfirmOpen(false)}>
        <DialogTitle sx={{ fontSize: '1.1rem' }}>参加者の追加を確認</DialogTitle>
        <DialogContent>
          <DialogContentText sx={{ fontSize: '1rem', color: 'text.primary' }}>
            {selectedUser?.label} さんを{selectedTask ? `「${taskLabel(selectedTask)}」のスレッド` : `スレッド ${threadId}`}に追加します。
            このスレッドの過去のメッセージ(共用されている他タスク分を含む)が全て見えるようになります。追加しますか?
          </DialogContentText>
        </DialogContent>
        <DialogActions>
          <Button onClick={() => setConfirmOpen(false)} sx={{ fontSize: '0.95rem' }}>
            キャンセル
          </Button>
          <Button variant="contained" onClick={doAdd} sx={{ fontSize: '0.95rem' }}>
            追加する
          </Button>
        </DialogActions>
      </Dialog>
    </Paper>
  );
};

export default DmParticipantsAdmin;
