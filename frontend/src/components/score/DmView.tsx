import React, { useEffect, useState } from 'react';
import {
  Box,
  Typography,
  Paper,
  CircularProgress,
  Alert,
  Chip,
  List,
  ListItem,
  ListItemText,
  Divider,
  Avatar,
  Tooltip,
} from '@mui/material';
import { MailOutline as MailIcon } from '@mui/icons-material';
import { fetchAdminDMThreads } from '../../services/api';
import DmParticipantsAdmin from './DmParticipantsAdmin';

interface DmViewProps {
  userMap: Record<number, string>;
}

/**
 * Score 連携の DM スレッド一覧を表示する。
 * BE のレスポンス形が確定していないため、参加者・最新メッセージ・未読数を
 * 複数のフィールド名候補から防御的に解決する。BE未実装時はエラーを graceful に表示。
 */
const DmThreadList: React.FC<DmViewProps> = ({ userMap }) => {
  const [threads, setThreads] = useState<any[]>([]);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    setLoading(true);
    setError(null);
    fetchAdminDMThreads({ limit: 200 })
      .then((rows) => {
        if (alive) setThreads(Array.isArray(rows) ? rows : []);
      })
      .catch((e: any) => {
        if (alive) setError(e?.response?.data?.detail ?? 'DMの取得に失敗しました（BE未実装の可能性があります）');
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, []);

  const nameOf = (id: any) => (id != null && userMap[id] ? userMap[id] : id != null ? `#${id}` : '—');

  const participantsOf = (t: any): string => {
    const p = t.participants ?? t.participant_user_ids ?? t.participant_ids ?? t.members ?? [];
    if (!Array.isArray(p) || p.length === 0) return '—';
    return (
      p
        .map((x: any) => (typeof x === 'object' && x != null ? x.name || nameOf(x.user_id ?? x.id) : nameOf(x)))
        .join(', ') || '—'
    );
  };

  const taskText = (k: any): string =>
    `${k.project_name || '（案件なし）'} / ${k.task_name || `タスク#${k.task_id}`}${k.shot_code ? `（${k.shot_code}）` : ''}`;

  // 一覧行の主表示: 属するタスク(案件名 / タスク名)。2件以上は共用。
  // tasks が空でも former_tasks(旧共用スレッドの来歴)があれば一般DMとは出さず旧の旨を示す
  const titleOf = (t: any): { text: string; hover?: string } => {
    const tasks: any[] = Array.isArray(t.tasks) ? t.tasks : [];
    const former: any[] = Array.isArray(t.former_tasks) ? t.former_tasks : [];
    const formerHover = former.length > 0 ? `過去に属したタスク:\n${former.map(taskText).join('\n')}` : '';
    if (tasks.length === 0) {
      if (former.length === 1) return { text: `(旧)${taskText(former[0])}` };
      if (former.length > 1) return { text: `旧共用スレッド(過去のタスク${former.length}件)`, hover: formerHover };
      return { text: `一般DM（${participantsOf(t)}）` };
    }
    const main =
      tasks.length === 1
        ? { text: taskText(tasks[0]), hover: undefined as string | undefined }
        : { text: `タスク${tasks.length}件で共用`, hover: tasks.map(taskText).join('\n') };
    if (former.length === 0) return main;
    return { text: main.text, hover: `${main.hover ?? main.text}\n\n${formerHover}` };
  };

  const lastMsgOf = (t: any): string => {
    const lm =
      t.last_message ?? t.latest_message ?? (Array.isArray(t.messages) ? t.messages[t.messages.length - 1] : null);
    if (!lm) return '';
    return typeof lm === 'string' ? lm : lm.body || lm.content || '';
  };

  if (loading) {
    return (
      <Box sx={{ display: 'flex', justifyContent: 'center', py: 4 }}>
        <CircularProgress size={28} />
      </Box>
    );
  }
  if (error) {
    return (
      <Alert severity="warning" sx={{ fontSize: '0.8rem' }}>
        {error}
      </Alert>
    );
  }
  if (threads.length === 0) {
    return (
      <Box sx={{ p: 5, textAlign: 'center' }}>
        <MailIcon sx={{ fontSize: 48, color: 'text.disabled', mb: 2 }} />
        <Typography color="text.secondary">DMスレッドはありません。</Typography>
      </Box>
    );
  }

  return (
    <Paper variant="outlined" sx={{ borderRadius: 2 }}>
      <List disablePadding>
        {threads.map((t: any, i: number) => {
          const unread = t.unread_count ?? t.unread ?? 0;
          const ts = t.updated_at || t.created_at || (t.last_message && t.last_message.created_at);
          return (
            <React.Fragment key={t.id ?? t.thread_id ?? i}>
              {i > 0 && <Divider component="li" />}
              <ListItem
                alignItems="flex-start"
                sx={{ py: 1.2 }}
                secondaryAction={
                  unread > 0 ? (
                    <Chip size="small" color="primary" label={`未読 ${unread}`} sx={{ height: 20, fontSize: '0.65rem' }} />
                  ) : undefined
                }
              >
                <Avatar sx={{ width: 32, height: 32, mr: 1.5, mt: 0.5, bgcolor: 'primary.light' }}>
                  <MailIcon fontSize="small" />
                </Avatar>
                <ListItemText
                  primary={
                    <Tooltip title={<span style={{ whiteSpace: 'pre-line' }}>{titleOf(t).hover ?? titleOf(t).text}</span>} placement="top-start">
                      <Typography sx={{ fontWeight: 700, fontSize: '0.85rem' }} noWrap>
                        {titleOf(t).text}
                      </Typography>
                    </Tooltip>
                  }
                  secondary={
                    <>
                      <Typography
                        component="span"
                        sx={{ fontSize: '0.78rem', color: 'text.secondary', display: 'block' }}
                        noWrap
                      >
                        {lastMsgOf(t) || '（メッセージなし）'}
                      </Typography>
                      {Array.isArray(t.tasks) && (t.tasks.length > 0 || (Array.isArray(t.former_tasks) && t.former_tasks.length > 0)) && (
                        <Typography component="span" sx={{ fontSize: '0.78rem', color: 'text.secondary', display: 'block' }} noWrap>
                          参加者: {participantsOf(t)}
                        </Typography>
                      )}
                      {Array.isArray(t.tasks) && t.tasks.length > 0 && Array.isArray(t.former_tasks) && t.former_tasks.length > 0 && (
                        <Tooltip title={<span style={{ whiteSpace: 'pre-line' }}>{t.former_tasks.map(taskText).join('\n')}</span>} placement="top-start">
                          <Typography component="span" sx={{ fontSize: '0.78rem', color: 'text.secondary', display: 'block' }} noWrap>
                            (旧)過去のタスク{t.former_tasks.length}件: {t.former_tasks.map(taskText).join(' ・ ')}
                          </Typography>
                        </Tooltip>
                      )}
                      {(t.id ?? t.thread_id) != null && (
                        <Typography component="span" sx={{ fontSize: '0.68rem', color: 'text.disabled', mr: 1 }}>
                          thread_id {t.id ?? t.thread_id}
                        </Typography>
                      )}
                      {ts && (
                        <Typography component="span" sx={{ fontSize: '0.68rem', color: 'text.disabled' }}>
                          {new Date(ts).toLocaleString()}
                        </Typography>
                      )}
                    </>
                  }
                />
              </ListItem>
            </React.Fragment>
          );
        })}
      </List>
    </Paper>
  );
};

const DmView: React.FC<DmViewProps> = ({ userMap }) => (
  <>
    <DmParticipantsAdmin />
    <DmThreadList userMap={userMap} />
  </>
);

export default DmView;
