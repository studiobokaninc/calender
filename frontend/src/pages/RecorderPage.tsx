import React, { useEffect, useState } from 'react';
import { useSearchParams } from 'react-router-dom';
import { Alert, Box, Typography } from '@mui/material';
import api from '../services/api';
import { Project } from '../types';
import MeetingRecorder from '../components/MeetingRecorder';
import { notifyRecorderChanged } from '../utils/recorderWindow';

/** 録音専用ウィンドウ。Layout（自動ログアウトや画面遷移）の外に置く。 */
const RecorderPage: React.FC = () => {
  const [params] = useSearchParams();
  const projectId = Number(params.get('projectId'));
  const [projectName, setProjectName] = useState('');
  const [completed, setCompleted] = useState(false);

  useEffect(() => {
    document.title = '議事録の録音';
    if (!projectId) return;
    api.get<Project>(`/projects/${projectId}`)
      .then((res) => setProjectName(res.data.name))
      .catch((e) => console.warn('Failed to fetch project:', e));
  }, [projectId]);

  if (!projectId) {
    return <Alert severity="error" sx={{ m: 2, width: '100%' }}>プロジェクトが指定されていません。カレンダーの議事録画面から開き直してください。</Alert>;
  }

  return (
    <Box sx={{ p: 2, width: '100%', overflow: 'auto' }}>
      <Typography variant="h6" sx={{ fontWeight: 700 }}>議事録の録音</Typography>
      <Typography variant="body2" color="text.secondary" sx={{ mb: 2 }}>{projectName}</Typography>
      <Alert severity="warning" sx={{ mb: 2 }}>
        <b>録音が終わるまで、このウィンドウを閉じないでください。</b>閉じると録音が止まります。
        最小化しても録音は続きます。カレンダー本体は閉じても問題ありません。
      </Alert>
      {completed && (
        <Alert severity="success" sx={{ mb: 2 }}>
          録音を保存し、議事録の作成を開始しました。このウィンドウは閉じて構いません。
        </Alert>
      )}
      <MeetingRecorder
        projectId={projectId}
        onRecordingStart={() => setCompleted(false)}
        onRecordingComplete={() => { setCompleted(true); notifyRecorderChanged(); }}
      />
    </Box>
  );
};

export default RecorderPage;
