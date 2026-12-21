from contextlib import asynccontextmanager
from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.responses import RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
import asyncio
import sys
import os
import logging
import mimetypes
from datetime import datetime
from pathlib import Path
from dotenv import load_dotenv
load_dotenv(dotenv_path=Path(__file__).resolve().parent.parent / ".env")

# WindowsではProactorEventLoopを使用することでサブプロセス実行を安定させる
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from . import models, database, security
from .database import engine
from .timezone import now_jst_aware

print("Main: 初期化モジュールをインポート中...")
from . import mock_data
print(f"Main: mock_data インポート完了")

print("Main: ルーターをインポート中...")
from .routers import (
    chat as chat_router,
    meetings as meetings_router,
    knowledge as knowledge_router,
    tts as tts_router,
    auth as auth_router,
    metrics as metrics_router,
    search as search_router,
    google as google_router,
    projects as projects_router,
    tasks as tasks_router,
    events as events_router,
    users as users_router,
    groups as groups_router,
    notes as notes_router,
    activities as activities_router,
    meeting_tasks as meeting_tasks_router,
    admin as admin_router,
    ask as ask_router,
    external as external_router,
    shots as shots_router,
    score as score_router,
    holidays as holidays_router,
    project_column_settings as project_column_settings_router,
    shot_import as shot_import_router,
    score_admin as score_admin_router,
    bug_reports as bug_reports_router,
    readonly as readonly_router,
    ai_import as ai_import_router,
    prediction as prediction_router,
    audit as audit_router,
    consensus as consensus_router,
    project_posts as project_posts_router,
    project_rooms as project_rooms_router,
    cut_status as cut_status_router,
    decisions as decisions_router,
    morning_digest as morning_digest_router,
)
print("Main: ルーター読み込み完了")

# .m4a などのオーディオファイルのMIMEタイプを追加
mimetypes.add_type('audio/mp4', '.m4a')
mimetypes.add_type('audio/mp4', '.mp4')
mimetypes.add_type('audio/mpeg', '.mp3')
mimetypes.add_type('video/mp4', '.mp4')

class IgnoreClientDisconnectFilter(logging.Filter):
    """Filter out ClientDisconnect exception tracebacks to avoid polluting uvicorn logs."""
    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info:
            exc_type, exc_val, exc_tb = record.exc_info
            if exc_type is not None and exc_type.__name__ == "ClientDisconnect":
                return False
        msg = record.getMessage()
        if "ClientDisconnect" in msg:
            return False
        return True

# ログの設定
logging.basicConfig(
    level=logging.WARNING,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler('app.log')
    ]
)

client_disconnect_filter = IgnoreClientDisconnectFilter()
for handler in logging.getLogger().handlers:
    handler.addFilter(client_disconnect_filter)

logging.getLogger("google_genai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# DBマイグレーション
print("Main: DBマイグレーションを開始...")
from . import db_auto_migrate
db_auto_migrate.check_and_migrate_db()
print("Main: DBマイグレーション完了")

# データベーステーブルの作成
print("Main: テーブル作成(metadata.create_all)を開始...")
models.Base.metadata.create_all(bind=engine)
print("Main: テーブル作成完了")

# MCP lifespan 配線
from .mcp_server import mcp_http, _MCPAuthMiddleware, mcp


def cleanup_orphaned_meetings():
    """サーバー起動時に、前回の実行で中断された会議ステータスをクリーンアップする。

    'processing' はバックグラウンド解析タスクがプロセスと共に確実に死んでいるため無条件で failed にする。
    'recording' はブラウザ録音がDBの status=='recording' だけを見て継続・完了できる設計のため、
    ここでは音声が1つも届いていない古いものだけを failed にする。音声があるものは、
    recording_recovery の監視ループが無通信を確認してから自動で確定(結合＋解析)する。
    """
    from .database import SessionLocal
    from . import models
    from .timezone import now_jst_naive
    from .services import recording_recovery

    logger = logging.getLogger(__name__)

    with SessionLocal() as db:
        try:
            agent_ttl = int(os.getenv("MINUTES_AGENT_JOB_TIMEOUT_SEC", "21600"))
            processing = db.query(models.Meeting).filter(
                models.Meeting.status == "processing"
            ).all()
            for m in processing:
                # 議事録AIエージェント(別PC)へ委譲中のジョブは、こちらの再起動では死んでいない。
                # TTL 内なら processing のまま残し、後から届く PATCH コールバックを待つ。
                if (
                    getattr(m, "analysis_backend", None) == "agent"
                    and getattr(m, "agent_dispatched_at", None)
                    and (now_jst_naive() - m.agent_dispatched_at).total_seconds() < agent_ttl
                ):
                    logger.info(
                        f"Meeting {m.id} left as 'processing' on startup (minutes-agent job still within TTL)"
                    )
                    continue
                m.status = "failed"
                logger.warning(f"Cleaned up orphaned meeting {m.id} (status reset from 'processing' to 'failed' on startup)")

            recording = db.query(models.Meeting).filter(
                models.Meeting.status == "recording"
            ).all()
            for m in recording:
                idle, chunk_count = recording_recovery.recording_activity(m)
                if chunk_count == 0 and idle >= recording_recovery.auto_finalize_idle_sec():
                    m.status = "failed"
                    logger.warning(f"Cleaned up orphaned meeting {m.id} (status reset from 'recording' to 'failed' on startup: no audio received)")
                else:
                    logger.info(f"Meeting {m.id} left as 'recording' on startup ({chunk_count} chunks, idle {idle:.0f}s)")

            if processing or recording:
                db.commit()
        except Exception as e:
            logger.error(f"Failed to cleanup orphaned meetings on startup: {e}")


@asynccontextmanager
async def lifespan(app):
    async with mcp_http.lifespan(app):
        try:
            cleanup_orphaned_meetings()
            # 議事録AIエージェントへ委譲したまま残っている会議に、タイムアウト監視を貼り直す
            try:
                from .services import minutes_agent
                asyncio.create_task(minutes_agent.rearm_watchdogs())
            except Exception as e:
                logging.getLogger(__name__).warning(f"minutes-agent watchdog の再設定をスキップしました: {e}")
            from .services.recording_recovery import abandoned_recording_loop
            asyncio.create_task(abandoned_recording_loop())
            print("Main: RAGサービスの初期化(インデックス読み込み)を開始します。これには数分かかる場合があります...")
            # RAG（LLMサーバー依存）が失敗しても、後続の自動バックアップ・Google同期は必ず起動する
            try:
                from .services.rag import rag_service
                await rag_service._ensure_initialized()
                print("Main: RAGサービスの初期化が完了しました。")
            except Exception as e:
                print(f"Main: RAGサービスの初期化に失敗しました（AI検索系の機能のみ使えません）: {e}")
            from .services.auto_backup import auto_backup_loop
            asyncio.create_task(auto_backup_loop())
            from .services.google_sync import google_pull_loop
            asyncio.create_task(google_pull_loop())

        except Exception as e:
            print(f"Main: サービスの初期化に失敗しました: {e}")
        yield


# FastAPIアプリケーションインスタンス
app = FastAPI(
    title="プロジェクト管理API",
    description="プロジェクト、タスク、イベント、ユーザーを管理するためのAPI",
    version="0.1.0",
    lifespan=lifespan,
)

# 静的ファイル配信のマウント
from fastapi.staticfiles import StaticFiles
from pathlib import Path
BASE_DIR = Path(__file__).resolve().parent.parent
static_dir = BASE_DIR / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# /uploads/avatars を直接マウント (StaticFiles = 無認証, img タグで取得可)
# DBに /uploads/avatars/xxx 形式で保存されたエントリも含め全て配信できるようにする
avatar_upload_dir = static_dir / "uploads" / "avatars"
avatar_upload_dir.mkdir(parents=True, exist_ok=True)
app.mount("/uploads/avatars", StaticFiles(directory=str(avatar_upload_dir)), name="avatars")

# CORSミドルウェア
_cors_allow_all = os.getenv("CORS_ALLOW_ALL", "false").lower() == "true"
_default_origins = "http://localhost:5175,http://192.168.44.253:5175,http://localhost:5173"
_cors_origins_str = os.getenv("CORS_ORIGINS", _default_origins)

if _cors_allow_all:
    # 資格情報(Credentials)を使用する場合、allow_origins=["*"] は使えないため
    # 全てのオリジンに一致する正規表現を使用するか、リクエストのOriginを動的に許可する設定にする
    CORS_ORIGINS = []
    CORS_ORIGIN_REGEX = ".*" # 全オリジンを許可
else:
    CORS_ORIGINS = [o.strip() for o in _cors_origins_str.split(",") if o.strip()]
    CORS_ORIGIN_REGEX = None

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_origin_regex=CORS_ORIGIN_REGEX,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["Content-Range", "Accept-Ranges", "Content-Length", "Content-Type", "Content-Disposition"]
)


# PERF_SLOW 警告から除外するパス（bcrypt 検証など正常に時間がかかるエンドポイント）
_PERF_SLOW_EXCLUDE_PATHS = {"/api/auth/token", "/auth/token"}

@app.middleware("http")
async def timing_middleware(request: Request, call_next):
    return await call_next(request)


# --- Router Registration ---
app.include_router(auth_router.router)
app.include_router(metrics_router.router)
app.include_router(search_router.router)
app.include_router(google_router.router)
app.include_router(projects_router.router)
app.include_router(tasks_router.router)
app.include_router(events_router.router)
app.include_router(users_router.router)
app.include_router(users_router.me_router)
app.include_router(groups_router.router)
app.include_router(notes_router.router)
app.include_router(activities_router.router)
app.include_router(admin_router.router)
app.include_router(external_router.router)
app.include_router(shots_router.router)
app.include_router(score_router.router)
app.include_router(project_column_settings_router.router)
app.include_router(shot_import_router.router)
app.include_router(score_admin_router.router, prefix="/api/admin/score", tags=["score_admin"])
app.include_router(bug_reports_router.router)
app.include_router(readonly_router.router, prefix="/api/readonly", tags=["readonly"])
app.include_router(ai_import_router.router)  # bare: /ai-import/parse (vite dev proxy経由)
app.include_router(ai_import_router.router, prefix="/api")  # /api/ai-import/parse (prod直結)

# §1 プレフィックス不整合対策: URL Prefix 二重化 (エイリアス・ルーティング)
app.include_router(projects_router.router, prefix="/api")
app.include_router(tasks_router.router, prefix="/api")
app.include_router(events_router.router, prefix="/api")
app.include_router(notes_router.router, prefix="/api")
app.include_router(admin_router.router, prefix="/api")
app.include_router(chat_router.router, prefix="/api", tags=["Chat"])
app.include_router(meetings_router.router, prefix="/api", tags=["Meetings"])
app.include_router(meetings_router.root_router, prefix="/api", tags=["Meetings (All)"])
app.include_router(knowledge_router.router, prefix="/api", tags=["Knowledge Base"])
app.include_router(meeting_tasks_router.router, prefix="/api", tags=["Meeting Tasks"])
app.include_router(tts_router.router, prefix="/api/tts", tags=["TTS"])
app.include_router(ask_router.router, prefix="/api", tags=["Ask"])
app.include_router(score_router.router, prefix="/api")
app.include_router(bug_reports_router.router, prefix="/api")


# §2 新規 API ルーターのインクルード
app.include_router(prediction_router.router, prefix="/api")  # /api/ai/stats, /api/ai/suggest
app.include_router(holidays_router.router)
app.include_router(meetings_router.api_router)
app.include_router(audit_router.router, prefix="/api")
app.include_router(consensus_router.router)  # cmd_816 ②: /api/consensus-records
app.include_router(project_posts_router.router)  # cmd_818 ①②: /api/project-posts(案件単位の人の投稿・shot に紐付かぬ FB)
app.include_router(decisions_router.router)  # cmd_820 (e): POST /api/decisions(旗 DECISION_INGEST_ENABLED 既定 off=404)
app.include_router(project_rooms_router.router)  # cmd_820 (a): /api/project-rooms(案件と外部の部屋の対応・所在のみ)
app.include_router(project_rooms_router.readonly_router)  # cmd_820 (a): /api/readonly/projects/{id}/rooms・/api/readonly/project-rooms
app.include_router(cut_status_router.router)  # cmd_822: /api/cut-status/ball・/submissions(旗 CUT_STATUS_WRITE_ENABLED 既定 off=404)
app.include_router(cut_status_router.readonly_router)  # cmd_822: GET /api/readonly/projects/{id}/cut-status(読取のみ)
app.include_router(morning_digest_router.router)  # cmd_816 R47: /api/morning-digest (読取専用)

app.include_router(chat_router.router, tags=["Chat"])
app.include_router(meetings_router.router, tags=["Meetings"])
app.include_router(meetings_router.root_router, tags=["Meetings (All)"])
app.include_router(knowledge_router.router, tags=["Knowledge Base"])
app.include_router(meeting_tasks_router.router, tags=["Meeting Tasks"])
app.include_router(tts_router.router, prefix="/tts", tags=["TTS"])
app.include_router(ask_router.router, tags=["Ask"])

@app.get("/tts_debug")
async def tts_debug():
    return {"status": "ok", "message": "TTS route should be active"}

@app.get("/")
async def root():
    return {"message": "Welcome to the Project Management API"}

@app.get("/health", include_in_schema=False)
async def health_check():
    tools = await mcp.list_tools()
    return {"status": "ok", "tools": len(tools)}

from .services.audit_service import record_event as _audit_record
from .database import SessionLocal as _SessionLocal


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    try:
        with _SessionLocal() as db:
            _audit_record(db, "system.error", level="error",
                          detail={"path": str(request.url.path),
                                  "error_type": type(exc).__name__})
    except Exception:
        pass
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


# MCP server (§MVP_a: same-process mount at /mcp)
app.mount("/mcp", _MCPAuthMiddleware(mcp_http))