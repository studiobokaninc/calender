import axios from 'axios';
import { MockDataImport, NoteCreate, NoteUpdate, Asset } from '../types';
import { appendLog } from '../utils/opLog';

// APIクライアントの設定
// APIの呼び出しは baseURL(/api)相対で記述すること。/api プレフィックスの重複は docs/d1_api_prefix_note.md 参照。
const baseURL = '/api'; // 相対パスに変更
const api = axios.create({
  baseURL,
  timeout: 30000, // タイムアウトを30秒に延長
  headers: {
    'Content-Type': 'application/json',
  },
  withCredentials: true, // ← これを追加
});

// グローバル認証エラーコールバック（アプリ全体で一貫した認証エラー処理のため）
type AuthErrorCallback = () => void;
let globalAuthErrorCallback: AuthErrorCallback | null = null;

// 認証エラーコールバックの設定関数
export const setAuthErrorCallback = (callback: AuthErrorCallback) => {
  globalAuthErrorCallback = callback;
};

// opLog: API呼び出しをログ記録 (url のみ、body には触れない)
api.interceptors.request.use(config => {
  if (config.url) appendLog(`[api] ${config.method?.toUpperCase()} ${config.url}`);
  return config;
});

// ★★★ リクエストインターセプター - 認証を確認 ★★★
api.interceptors.request.use(
  (config) => {
    // FormDataを使用する場合、Content-Typeを自動設定するため、手動で設定しない
    if (config.data instanceof FormData) {
      // FormDataの場合、Content-Typeヘッダーを削除（ブラウザが自動設定）
      // axiosのheadersオブジェクトからContent-Typeを削除
      if (config.headers) {
        delete config.headers['Content-Type'];
        // または、delete演算子で削除
        if ('Content-Type' in config.headers) {
          delete (config.headers as any)['Content-Type'];
        }
      }
    }

    // トークンが存在すれば、リクエストヘッダーに追加
    const token = localStorage.getItem('token');
    if (token) {
      config.headers.Authorization = `Bearer ${token}`;
    }

    return config;
  },
  (error) => {
    return Promise.reject(error);
  }
);

// ★★★ レスポンスインターセプター - エラー処理 ★★★
api.interceptors.response.use(
  (response) => {
    return response;
  },
  (error) => {
    if (error.response) {
      // 422エラーの場合、バリデーションエラーの詳細を表示
      if (error.response.status === 422) {
        const validationErrors = error.response.data.detail;
        if (Array.isArray(validationErrors)) {
          const errorMessages = validationErrors.map(err => {
            if (typeof err === 'object' && err.loc && err.msg) {
              return `${err.loc.join('.')}: ${err.msg}`;
            }
            return err;
          }).join('\n');
          error.message = `バリデーションエラー:\n${errorMessages}`;
        } else if (typeof validationErrors === 'string') {
          error.message = validationErrors;
        }
      }

      // 401エラーの場合、ログアウト処理（トークン無効の場合）
      // チャットのタスクアクションの 401 はログアウトせず、Dashboard でメッセージ表示する
      const requestUrl = error.config?.url ?? '';
      const isChatAction = String(requestUrl).includes('chat/actions/task');
      if (error.response.status === 401 && !isChatAction) {
        // 古いトークンでの失敗が遅れて届いても、別タブで再ログインした新しいトークンは消さない
        const current = localStorage.getItem('token');
        if (!current || error.config?.headers?.Authorization === `Bearer ${current}`) {
          localStorage.removeItem('token');
          if (globalAuthErrorCallback) {
            globalAuthErrorCallback();
          }
        }
      }
    }
    return Promise.reject(error);
  }
);

// モックデータのインポート/エクスポート関連の機能
export const mockDataApi = {
  // モックデータのエクスポート（全データ）
  exportMockData: async () => {
    try {
      const response = await api.post('/admin/mock-data/export');
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // モックデータのインポート（全データ）
  importMockData: async (data: any) => {
    try {
      const response = await api.post('/admin/mock-data/import', data);
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // データベースの全19テーブルを丸ごとJSONとしてエクスポート
  exportAllDatabaseJson: async () => {
    try {
      const response = await api.get('/admin/database/export-json');
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // データベースの全19テーブルを丸ごとJSONから復元
  importAllDatabaseJson: async (data: any) => {
    try {
      const response = await api.post('/admin/database/import-json', data);
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // ユーザーデータとイベントデータを結合してインポート
  importCombinedData: async (userData: any, eventData: any) => {
    try {
      // 現在のデータを取得
      const currentData = await mockDataApi.exportMockData();

      // 更新データを準備（結合）
      const combinedData = {
        ...currentData,
        // ユーザーデータとイベントデータで上書き
        ...(userData.users ? { users: userData.users } : {}),
        ...(eventData.events ? { events: eventData.events } : {})
      };

      // 結合したデータをインポート
      const response = await api.post('/admin/mock-data/import', combinedData);
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // CSVデータのインポート
  importCsvData: async (formData: FormData) => {
    try {
      const response = await api.post('/admin/mock-data/import-csv', formData, {
        headers: {
          'Content-Type': 'multipart/form-data',
        },
      });
      return response.data;
    } catch (error: any) {
      // エラーレスポンスから詳細なメッセージを取得
      if (error.response?.data?.detail) {
        throw new Error(error.response.data.detail);
      }
      throw error;
    }
  },

  // プロジェクト名からIDへのマッピングを取得
  getProjectMapping: async () => {
    try {
      const response = await api.get('/admin/projects/mapping');
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // プロジェクト削除
  deleteProject: async (projectId: number) => {
    try {
      const response = await api.delete(`/projects/${projectId}`);
      return response.data;
    } catch (error) {
      throw error;
    }
  },

  // ショット進捗トラッカーデータの取得
  getProductionTracker: async (projectId: number) => {
    try {
      // Score専用の新しいエンドポイントを使用
      const response = await api.get(`/api/projects/${projectId}/production-tracker`)
      return response.data;
    } catch (error) {
      throw error;
    }
  },
};

// --- データ取得API ---

/**
 * 全てのモックデータ（ユーザー、プロジェクト、タスク等）をエクスポートします。
 * 要管理者権ライ。
 */
export const exportMockData = async (): Promise<MockDataImport> => {
  return await mockDataApi.exportMockData();
};

/**
 * モックデータをインポートします。
 * 要管理者権限。
 * @param data インポートするデータ (MockDataImport形式)
 */
export const importMockData = async (data: MockDataImport): Promise<any> => {
  return await mockDataApi.importMockData(data);
};

/**
 * データベースの全19テーブルを丸ごとJSONとしてエクスポートします。
 * 要管理者権限。
 */
export const exportAllDatabaseJson = async (): Promise<any> => {
  return await mockDataApi.exportAllDatabaseJson();
};

/**
 * データベースの全19テーブルを丸ごとJSONから復元します。
 * 要管理者権限。
 */
export const importAllDatabaseJson = async (data: any): Promise<any> => {
  return await mockDataApi.importAllDatabaseJson(data);
};

export const fetchUsers = async () => (await api.get('/users')).data;
export const fetchTasks = async () => (await api.get('/tasks')).data;
export const fetchProjects = async () => (await api.get('/projects')).data;
export const fetchGroups = async () => (await api.get('/api/groups')).data;
export const fetchEvents = async () => (await api.get('/calendar/events')).data;

export const fetchProjectRoles = async (projectId: number) =>
  (await api.get('/api/score_user_roles', { params: { project_id: projectId } })).data;

export const createScoreUserRole = async (payload: { user_id: number; project_id: number; role: string }) =>
  (await api.post('/api/score_user_roles', payload)).data;

export const updateScoreUserRole = async (id: number, payload: { role: string }) =>
  (await api.patch(`/api/score_user_roles/${id}`, payload)).data;

export const deleteScoreUserRole = async (id: number) =>
  (await api.delete(`/api/score_user_roles/${id}`)).data;

export default api;

// --- Chat API ---
export const chatApi = {
  send: async (query: string): Promise<{ answer: string; conversation_id?: string; message_id?: string }> => {
    const res = await api.post('/chat', { query })
    return res.data
  },
}

// --- Notes API ---
export const notesApi = {
  // メモ一覧を取得（プロジェクトフィルター対応）
  getNotes: async (skip: number = 0, limit: number = 100, projectId?: number | null) => {
    const params = new URLSearchParams({ skip: skip.toString(), limit: limit.toString() })
    if (projectId !== undefined && projectId !== null && typeof projectId === 'number') {
      // 数値のプロジェクトIDの場合
      params.append('project_id', projectId.toString())
    } else if (projectId === null) {
      // projectIdが明示的にnullの場合、「その他」（project_idがnullのメモ）を取得
      params.append('project_id_is_null', 'true')
    }
    // projectIdがundefinedの場合は何も追加しない（全件取得）
    const response = await api.get(`/notes?${params.toString()}`)
    return response.data
  },

  // メモを取得
  getNote: async (noteId: number) => {
    const response = await api.get(`/notes/${noteId}`)
    return response.data
  },

  // メモを作成
  createNote: async (note: NoteCreate) => {
    const response = await api.post('/notes', note)
    return response.data
  },

  // メモを更新
  updateNote: async (noteId: number, note: NoteUpdate) => {
    const response = await api.put(`/notes/${noteId}`, note)
    return response.data
  },

  // メモを削除
  deleteNote: async (noteId: number) => {
    const response = await api.delete(`/notes/${noteId}`)
    return response.data
  },

  // 画像をアップロード
  uploadImage: async (file: File): Promise<{ url: string }> => {
    const formData = new FormData()
    formData.append('file', file)
    const headers: any = {}
    const response = await api.post('/notes/upload-image', formData, {
      headers,
    })
    return response.data
  },

  // PDFをアップロード
  uploadPdf: async (file: File): Promise<{ url: string }> => {
    const formData = new FormData()
    formData.append('file', file)
    const headers: any = {}
    const response = await api.post('/notes/upload-pdf', formData, {
      headers,
    })
    return response.data
  },

  // 音声をアップロード
  uploadAudio: async (file: File): Promise<{ url: string }> => {
    const formData = new FormData()
    formData.append('file', file)
    const headers: any = {}
    const response = await api.post('/notes/upload-audio', formData, {
      headers,
    })
    return response.data
  },
}

// --- UserActivity API ---
export const userActivityApi = {
  // アクティビティを記録
  recordActivity: async () => {
    const response = await api.post('/api/user-activities', {})
    return response.data
  },

  // アクティビティを取得
  getActivities: async (params?: { user_id?: number; cycle_date?: string }) => {
    const response = await api.get('/api/user-activities', { params })
    return response.data
  },
}

// --- Shots API ---
export const shotsApi = {
  createShot: async (shot: any) => {
    const response = await api.post('/api/shots', shot)
    return response.data
  },
  getMyRetakes: async () => {
    const response = await api.get('/api/me/retakes')
    return response.data
  },
  getMyTroubles: async () => {
    const response = await api.get('/api/me/troubles')
    return response.data
  },
  // --- Admin/Viewer Score Data APIs ---
  getRetakes: async (params?: { shot_id?: number; project_id?: number }) => {
    const response = await api.get('/api/retakes', { params })
    return response.data
  },
  // R05: ペイント画像はバイト口から取る(一覧に本体は載せない)。認証ヘッダ付きで blob 取得
  getRetakeTimecodePaint: async (tcId: number): Promise<Blob> => {
    const response = await api.get(`/api/retakes/timecodes/${tcId}/paint`, { responseType: 'blob' })
    return response.data
  },
  getTroubles: async (params?: { shot_id?: number; project_id?: number; status?: string }) => {
    const response = await api.get('/api/troubles', { params })
    return response.data
  },
  getChangeRequests: async (params?: { project_id?: number; status?: string }) => {
    const response = await api.get('/api/change_requests', { params })
    return response.data
  },
  getLookDistributions: async (params?: { project_id?: number }) => {
    const response = await api.get('/api/look_distributions', { params })
    return response.data
  },
  getDeliveries: async (params?: { task_id?: number; project_id?: number }) => {
    const response = await api.get('/api/deliveries', { params })
    return response.data
  },
  getNotifications: async (params?: { recipient_id?: number | string; project_id?: number }) => {
    const response = await api.get('/api/notifications', { params })
    return response.data
  },
  getUserMessages: async (params?: { shot_id?: number; author_id?: number; project_id?: number }) => {
    const response = await api.get('/api/user_messages', { params })
    return response.data
  },

}

// --- Score Admin APIs (Phase1: read-only) ---
export const fetchAdminTimecards = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/timecards', { params });
  return response.data;
};

export const fetchAdminRoutines = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/routines', { params });
  return response.data;
};

export const fetchAdminNotifications = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/notifications', { params });
  return response.data;
};

export const fetchAdminUserMessages = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/user_messages', { params });
  return response.data;
};

export const fetchAdminDeliveries = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/admin/score/deliveries', { params });
  return response.data.items;
};

export const fetchAdminReferenceMaterials = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/admin/score/reference_materials', { params });
  return response.data.items;
};

export const fetchAdminDMThreads = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/admin/score/dm/threads', { params });
  return response.data.items;
};

export const fetchAdminDMMessages = async (threadId: number, params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/admin/score/dm/messages', { params: { thread_id: threadId, ...params } });
  return response.data.items;
};

export const fetchAdminScoreUserRoles = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/score_user_roles', { params });
  return response.data;
};

export const fetchAdminTroubles = async (params?: { limit?: number; offset?: number }): Promise<any[]> => {
  const response = await api.get('/api/troubles', { params });
  return response.data;
};

export const patchAdminTroubleResolve = async (id: number): Promise<any> =>
  (await api.patch(`/api/troubles/${id}/resolve`)).data;

export const patchAdminTroubleReopen = async (id: number): Promise<any> =>
  (await api.patch(`/api/troubles/${id}/reopen`)).data;

export const patchAdminNotificationRead = async (id: number): Promise<any> =>
  (await api.patch(`/api/admin/score/notifications/${id}/read`)).data;

// --- Assets API ---
export const fetchAssets = async (params: {
  shot_id?: number;
  task_id?: number;
  project_id?: number;
}): Promise<Asset[]> => {
  const response = await api.get('/api/assets', { params });
  return response.data;
};

export const deleteAsset = async (assetId: number): Promise<void> => {
  await api.delete(`/api/assets/${assetId}`);
};

export const fetchShots = (projectId: number) =>
  api.get(`/api/shots`, { params: { project_id: projectId } });

export const updateShot = (id: number, payload: Record<string, unknown>) =>
  api.patch(`/api/shots/${id}`, payload);

export const deleteShot = (id: number) =>
  api.delete(`/api/shots/${id}`);

export const uploadShotThumbnail = async (file: File): Promise<{ url: string }> => {
  const formData = new FormData();
  formData.append('file', file);
  const response = await api.post('/notes/upload-image', formData);
  return response.data;
};

export const importShotlist = async (
  projectId: number,
  file: File,
  dryRun: boolean = true,
  seqCode?: string
): Promise<any> => {
  const formData = new FormData();
  formData.append('file', file);
  let url = `/api/projects/${projectId}/shots/import?dry_run=${dryRun}`;
  if (seqCode) {
    url += `&seq_code=${encodeURIComponent(seqCode)}`;
  }
  const response = await api.post(url, formData);
  return response.data;
};

// ---- BugReport ----
export const createBugReport = (payload: {
  title: string; description: string; severity?: string;
  page_url?: string; operation_log?: string;
}) => api.post('/bug_reports', payload).then(r => r.data);

export const getBugReportsRecent = () =>
  api.get('/bug_reports/recent').then(r => r.data);

export const exportBugReportsCsv = () =>
  api.get('/bug_reports/export.csv', { responseType: 'blob' }).then(r => r.data as Blob);

// --- AI Import API ---
export interface AIImportPayload {
  title_or_name: string | null;
  description: string | null;
  event_type: string | null;
  task_priority: string | null;
  start: string | null;
  end_or_due: string | null;
  location: string | null;
}

export interface AIImportResult {
  kind: 'task' | 'event' | 'unknown';
  confidence: number;
  notes: string | null;
  payload: AIImportPayload;
}

export const parseAIImport = async (text: string, maxChars?: number): Promise<AIImportResult> => {
  const body: { text: string; max_chars?: number } = { text };
  if (maxChars !== undefined) body.max_chars = maxChars;
  const response = await api.post('/ai-import/parse', body);
  return response.data;
};

export const askQuestion = async (question: string): Promise<{ answer: string; sources: string[] }> => {
  const res = await api.post('/ask', { question, mode: 'history' });
  return res.data;
};

// --- Score Admin: DM スレッド参加者の閲覧・追加 (cmd_736) ---
export interface AdminDmParticipant {
  user_id: number;
  name: string | null;
  email: string | null;
  // cmd_739: この人が担当者になっているタスク(空=外してもタスク通知に影響しない)
  assignee_of?: { task_id: number; task_name: string | null }[];
}

export interface AdminDmParticipants {
  thread_id: number;
  kind: 'participants' | 'pair';
  participants: AdminDmParticipant[];
}

export interface AdminDmAddResult {
  thread_id: number;
  user_id: number;
  added: boolean;
  participants: AdminDmParticipant[];
}

export const fetchAdminDmParticipants = async (threadId: number): Promise<AdminDmParticipants> =>
  (await api.get(`/api/admin/score/dm/threads/${threadId}/participants`)).data;

export const addAdminDmParticipant = async (threadId: number, userId: number): Promise<AdminDmAddResult> =>
  (await api.post(`/api/admin/score/dm/threads/${threadId}/participants`, { user_id: userId })).data;

export interface AdminDmRemoveResult {
  thread_id: number;
  user_id: number;
  removed: boolean;
  participants: AdminDmParticipant[];
}

export const removeAdminDmParticipant = async (threadId: number, userId: number): Promise<AdminDmRemoveResult> =>
  (await api.delete(`/api/admin/score/dm/threads/${threadId}/participants/${userId}`)).data;

// --- Score Admin: DM スレッドを案件名/タスク名で引く (cmd_738) ---
export interface AdminDmThreadTask {
  task_id: number;
  task_name: string | null;
  project_id: number | null;
  project_name: string | null;
  shot_code: string | null;
}

export interface AdminDmLookupItem extends AdminDmThreadTask {
  thread_id: number | null;
  shared_task_count: number;
}

export interface AdminDmLookupProject {
  project_id: number;
  project_name: string | null;
}

export const lookupAdminDmThreads = async (params: {
  q?: string;
  project_id?: number | null;
  limit?: number;
}): Promise<{ items: AdminDmLookupItem[] }> => {
  const { project_id, ...rest } = params;
  return (
    await api.get('/api/admin/score/dm/thread-lookup', {
      params: { ...rest, ...(project_id != null ? { project_id } : {}) },
    })
  ).data;
};

export const fetchAdminDmLookupProjects = async (): Promise<{ items: AdminDmLookupProject[] }> =>
  (await api.get('/api/admin/score/dm/thread-lookup/projects')).data;
