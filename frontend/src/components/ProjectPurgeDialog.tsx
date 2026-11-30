import React, { useEffect, useMemo, useState } from 'react';
import {
    Alert, Box, Button, Checkbox, Chip, CircularProgress, Dialog, DialogActions, DialogContent,
    DialogTitle, Table, TableBody, TableCell, TableContainer, TableHead, TableRow, TextField,
    Typography, useMediaQuery, useTheme,
} from '@mui/material';
import { DeleteForever as DeleteForeverIcon } from '@mui/icons-material';
import api from '../services/api';

// 確認のため入力してもらう語（バックエンドの PURGE_CONFIRM_WORD と一致させる）
const CONFIRM_WORD = '削除';

interface PurgeCounts {
    tasks: number;
    events: number;
    meetings: number;
    shots: number;
    decisions: number;
    notes: number;
    knowledge_items: number;
    troubles: number;
    task_dm_messages: number;
}

interface PurgeCandidate {
    id: number;
    name: string;
    status: string | null;
    display_status: string | null;
    start_date: string | null;
    end_date: string | null;
    color: string | null;
    counts: PurgeCounts;
}

interface PurgeResult {
    purged: { id: number; name: string }[];
    failed: { id: number; name: string; error: string }[];
}

interface Props {
    open: boolean;
    onClose: () => void;
    /** 1件以上廃棄したあとに呼ばれる（一覧の再取得用） */
    onPurged: (purgedIds: number[]) => void | Promise<void>;
}

const COUNT_LABELS: [keyof PurgeCounts, string][] = [
    ['tasks', 'タスク'],
    ['shots', 'ショット'],
    ['events', '予定'],
    ['meetings', '議事録'],
    ['decisions', '決定事項'],
    ['notes', 'ノート'],
    ['knowledge_items', '資料'],
    ['troubles', 'トラブル'],
    ['task_dm_messages', 'タスクDM'],
];

const fmtDate = (s: string | null): string => (s ? new Date(s).toLocaleDateString('ja-JP') : '—');

const statusChip = (status: string | null) =>
    status === 'cancelled'
        ? <Chip size="small" label="キャンセル" variant="outlined" />
        : <Chip size="small" label="完了" color="success" variant="outlined" />;

const ProjectPurgeDialog: React.FC<Props> = ({ open, onClose, onPurged }) => {
    const theme = useTheme();
    const isMobile = useMediaQuery(theme.breakpoints.down('sm'));

    const [candidates, setCandidates] = useState<PurgeCandidate[]>([]);
    const [loading, setLoading] = useState(false);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [selected, setSelected] = useState<Set<number>>(new Set());
    const [step, setStep] = useState<'select' | 'confirm' | 'done'>('select');
    const [confirmText, setConfirmText] = useState('');
    const [purging, setPurging] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [result, setResult] = useState<PurgeResult | null>(null);

    const load = async () => {
        setLoading(true);
        setLoadError(null);
        try {
            const res = await api.get<PurgeCandidate[]>('/projects/purge/candidates');
            setCandidates(res.data);
        } catch (err: any) {
            console.error('Failed to load purge candidates:', err);
            setLoadError(err?.response?.data?.detail || '一覧の取得に失敗しました');
        } finally {
            setLoading(false);
        }
    };

    useEffect(() => {
        if (!open) return;
        setSelected(new Set());
        setStep('select');
        setConfirmText('');
        setError(null);
        setResult(null);
        load();
    }, [open]);

    const selectedList = useMemo(() => candidates.filter(c => selected.has(c.id)), [candidates, selected]);
    const totals = useMemo(() => {
        const t = {} as PurgeCounts;
        COUNT_LABELS.forEach(([k]) => { t[k] = selectedList.reduce((sum, c) => sum + (c.counts[k] || 0), 0); });
        return t;
    }, [selectedList]);

    const allChecked = candidates.length > 0 && selected.size === candidates.length;
    const toggleAll = () => setSelected(allChecked ? new Set() : new Set(candidates.map(c => c.id)));
    const toggle = (id: number) => {
        const next = new Set(selected);
        if (next.has(id)) next.delete(id); else next.add(id);
        setSelected(next);
    };

    const handleClose = () => {
        if (purging) return;
        onClose();
    };

    const handlePurge = async () => {
        if (confirmText.trim() !== CONFIRM_WORD || selected.size === 0) return;
        setPurging(true);
        setError(null);
        try {
            const res = await api.post<PurgeResult>('/projects/purge', {
                project_ids: Array.from(selected),
                confirm: confirmText.trim(),
            });
            setResult(res.data);
            setStep('done');
            if (res.data.purged.length > 0) {
                await onPurged(res.data.purged.map(p => p.id));
            }
        } catch (err: any) {
            console.error('Purge failed:', err);
            const detail = err?.response?.data?.detail;
            setError(typeof detail === 'string' ? detail : '廃棄に失敗しました');
        } finally {
            setPurging(false);
        }
    };

    const countSummary = (c: PurgeCounts) =>
        COUNT_LABELS.filter(([k]) => c[k] > 0).map(([k, label]) => `${label} ${c[k]}`).join(' / ') || 'データなし';

    return (
        <Dialog open={open} onClose={handleClose} maxWidth="md" fullWidth fullScreen={isMobile}>
            <DialogTitle sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                <DeleteForeverIcon color="error" /> 終了プロジェクトの廃棄
            </DialogTitle>
            <DialogContent dividers>
                {step === 'select' && (
                    <>
                        <Alert severity="warning" sx={{ mb: 2 }}>
                            完了・キャンセルになったプロジェクトを、タスク・予定・議事録（音声ファイルを含む）・ショット・
                            ノート・決定事項などの関連データごと<b>完全に削除</b>します。元に戻せません。
                        </Alert>
                        {loading ? (
                            <Box sx={{ display: 'flex', justifyContent: 'center', p: 4 }}><CircularProgress /></Box>
                        ) : loadError ? (
                            <Alert severity="error">{loadError}</Alert>
                        ) : candidates.length === 0 ? (
                            <Typography color="text.secondary" sx={{ p: 2, textAlign: 'center' }}>
                                廃棄できるプロジェクト（完了・キャンセル）はありません。
                            </Typography>
                        ) : (
                            <TableContainer sx={{ maxHeight: isMobile ? 'none' : 420 }}>
                                <Table size="small" stickyHeader>
                                    <TableHead>
                                        <TableRow>
                                            <TableCell padding="checkbox">
                                                <Checkbox
                                                    checked={allChecked}
                                                    indeterminate={selected.size > 0 && !allChecked}
                                                    onChange={toggleAll}
                                                    inputProps={{ 'aria-label': 'すべて選択' }}
                                                />
                                            </TableCell>
                                            <TableCell>プロジェクト</TableCell>
                                            <TableCell sx={{ whiteSpace: 'nowrap' }}>状態</TableCell>
                                            {!isMobile && <TableCell sx={{ whiteSpace: 'nowrap' }}>終了日</TableCell>}
                                            {!isMobile && <TableCell>消えるデータ</TableCell>}
                                        </TableRow>
                                    </TableHead>
                                    <TableBody>
                                        {candidates.map(c => (
                                            <TableRow key={c.id} hover onClick={() => toggle(c.id)} sx={{ cursor: 'pointer' }}>
                                                <TableCell padding="checkbox">
                                                    <Checkbox checked={selected.has(c.id)} inputProps={{ 'aria-label': c.name }} />
                                                </TableCell>
                                                <TableCell>
                                                    <Box sx={{ display: 'flex', alignItems: 'center', gap: 1 }}>
                                                        <Box sx={{ width: 10, height: 10, borderRadius: '50%', bgcolor: c.color || 'divider', flexShrink: 0 }} />
                                                        <Typography variant="body2" sx={{ fontWeight: 600 }}>{c.name}</Typography>
                                                    </Box>
                                                    {isMobile && (
                                                        <Typography variant="caption" color="text.secondary">{countSummary(c.counts)}</Typography>
                                                    )}
                                                </TableCell>
                                                <TableCell>{statusChip(c.status)}</TableCell>
                                                {!isMobile && <TableCell sx={{ whiteSpace: 'nowrap' }}>{fmtDate(c.end_date)}</TableCell>}
                                                {!isMobile && (
                                                    <TableCell>
                                                        <Typography variant="caption" color="text.secondary">{countSummary(c.counts)}</Typography>
                                                    </TableCell>
                                                )}
                                            </TableRow>
                                        ))}
                                    </TableBody>
                                </Table>
                            </TableContainer>
                        )}
                    </>
                )}

                {step === 'confirm' && (
                    <>
                        <Alert severity="error" sx={{ mb: 2 }}>
                            次の {selectedList.length} 件のプロジェクトを完全に削除します。<b>この操作は元に戻せません。</b>
                        </Alert>
                        <Box component="ul" sx={{ mt: 0, mb: 2, pl: 3, maxHeight: 160, overflow: 'auto' }}>
                            {selectedList.map(c => <li key={c.id}><Typography variant="body2">{c.name}</Typography></li>)}
                        </Box>
                        <Typography variant="body2" sx={{ mb: 0.5, fontWeight: 600 }}>消えるデータの合計</Typography>
                        <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>{countSummary(totals)}</Typography>
                        <TextField
                            fullWidth
                            autoFocus
                            label={`確認のため「${CONFIRM_WORD}」と入力`}
                            value={confirmText}
                            onChange={e => setConfirmText(e.target.value)}
                            onKeyDown={e => { if (e.key === 'Enter') handlePurge(); }}
                            disabled={purging}
                        />
                        {error && <Alert severity="error" sx={{ mt: 2 }}>{error}</Alert>}
                    </>
                )}

                {step === 'done' && result && (
                    <>
                        {result.purged.length > 0 && (
                            <Alert severity="success" sx={{ mb: 2 }}>
                                {result.purged.length} 件のプロジェクトを廃棄しました。
                            </Alert>
                        )}
                        {result.failed.length > 0 && (
                            <Alert severity="error">
                                {result.failed.length} 件は削除できませんでした:
                                <Box component="ul" sx={{ m: 0, pl: 3 }}>
                                    {result.failed.map(f => <li key={f.id}>{f.name}: {f.error}</li>)}
                                </Box>
                            </Alert>
                        )}
                    </>
                )}
            </DialogContent>
            <DialogActions>
                {step === 'select' && (
                    <>
                        <Typography variant="body2" color="text.secondary" sx={{ mr: 'auto', ml: 1 }}>
                            {selected.size} 件選択中
                        </Typography>
                        <Button onClick={handleClose}>キャンセル</Button>
                        <Button
                            variant="contained"
                            color="error"
                            disabled={selected.size === 0}
                            onClick={() => { setConfirmText(''); setError(null); setStep('confirm'); }}
                        >
                            次へ
                        </Button>
                    </>
                )}
                {step === 'confirm' && (
                    <>
                        <Button onClick={() => setStep('select')} disabled={purging}>戻る</Button>
                        <Button
                            variant="contained"
                            color="error"
                            startIcon={purging ? <CircularProgress size={18} color="inherit" /> : <DeleteForeverIcon />}
                            disabled={purging || confirmText.trim() !== CONFIRM_WORD}
                            onClick={handlePurge}
                        >
                            {selected.size} 件を完全に削除
                        </Button>
                    </>
                )}
                {step === 'done' && <Button variant="contained" onClick={handleClose}>閉じる</Button>}
            </DialogActions>
        </Dialog>
    );
};

export default ProjectPurgeDialog;
