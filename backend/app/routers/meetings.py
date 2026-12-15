from fastapi import APIRouter, Depends, HTTPException, status, UploadFile, File, BackgroundTasks, Form
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session
from typing import List, Optional
import os
import asyncio
import json
import mimetypes
import uuid
import shutil
import subprocess
from pathlib import Path
from .. import crud, models, schemas
from ..database import get_db, SessionLocal
from ..security import get_current_user, get_current_user_for_audio, get_current_user_or_agent_for_audio, get_meeting_write_principal, verify_minutes_agent_token
import logging
from ..services.llm import get_llm_client
from ..services import recording_recovery

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/projects/{project_id}/meetings", tags=["Meetings"])
# 新規追加: プロジェクト特定なしのグローバルな会議管理用ルーター
root_router = APIRouter(prefix="/meetings", tags=["Meetings (All)"])

# プライベートな音声データの保存先 (data/audio)
BASE_DIR = Path(__file__).resolve().parent.parent.parent
AUDIO_DIR = BASE_DIR / "data" / "audio"

def ensure_audio_dir():
    if not AUDIO_DIR.exists():
        AUDIO_DIR.mkdir(parents=True, exist_ok=True)


def _parse_attendee_names(raw: Optional[str]) -> List[str]:
    """会議参加者名のJSON配列文字列（例: '["田中","鈴木"]'）をパースする。
    不正な入力でも生成処理自体は止めたくないため、失敗時は空リストを返す。"""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except Exception:
        logger.warning(f"Failed to parse attendees JSON: {raw!r}")
        return []
    if not isinstance(parsed, list):
        return []
    return [str(n).strip() for n in parsed if str(n).strip()]


# 音声の物理ファイルとして許可するディレクトリ。
# audio_url に絶対パスが入る経路（meeting_scanner のネットワークドライブ取込）があるため、
# 静的トークンで叩けるエンドポイントから任意ファイルを読み出されないようホワイトリストで縛る。
def _audio_allowed_roots() -> List[Path]:
    roots = [AUDIO_DIR, BASE_DIR / "static" / "audio"]
    try:
        from ..services.meeting_scanner import BASE_DIR as SCAN_BASE_DIR
        roots.append(Path(SCAN_BASE_DIR))
    except Exception:
        pass
    return roots


def _is_within_allowed_roots(path: Path) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    for root in _audio_allowed_roots():
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False


# 音声ファイルの拡張子候補（reanalyze と揃える）
AUDIO_EXTENSIONS = (".webm", ".m4a", ".mp3", ".mp4", ".wav", ".ogg", ".opus", ".aac")


def resolve_meeting_audio_path(db_meeting: models.Meeting) -> Optional[Path]:
    """会議の音声ファイルの実体を探す。

    1) data/audio/{uuid}.{ext}                    … アップロード・ブラウザ録音
    2) audio_url がホワイトリスト配下の実在する絶対パス … ネットワークドライブ取込(X:\\...)
    3) data/audio/{basename(audio_url)}
    4) static/audio/{basename(audio_url)}
    """
    if db_meeting.uuid:
        for ext in AUDIO_EXTENSIONS:
            candidate = AUDIO_DIR / f"{db_meeting.uuid}{ext}"
            if candidate.exists():
                return candidate

    audio_url = db_meeting.audio_url
    if audio_url:
        # 2) 絶対パス（meeting_scanner が登録した X:\cg\proj\... など）
        if os.path.isabs(audio_url):
            candidate = Path(audio_url)
            try:
                if candidate.is_file() and _is_within_allowed_roots(candidate):
                    return candidate
            except OSError:
                pass

        filename = os.path.basename(audio_url)
        if "." in filename:
            for base in (AUDIO_DIR, BASE_DIR / "static" / "audio"):
                candidate = base / filename
                if candidate.exists():
                    return candidate
    return None

@router.post("/upload", response_model=schemas.MeetingResponse)
async def upload_meeting_audio(
    project_id: int,
    background_tasks: BackgroundTasks,
    title: str = Form("新規会議"),
    date: Optional[str] = Form(None),
    attendees: Optional[str] = Form(None),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """会議音声をアップロードし、AI解析をバックグラウンドで開始する"""
    ensure_audio_dir()
    
    # 1. 保存先の決定
    meeting_uuid = str(uuid.uuid4())
    file_ext = os.path.splitext(file.filename)[1] or ".m4a"
    unique_filename = f"{meeting_uuid}{file_ext}"
    file_path = AUDIO_DIR / unique_filename
    
    # 2. ファイルを保存
    logger.info(f"Uploading meeting audio: {file.filename} -> {unique_filename}")
    try:
        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        logger.error(f"Failed to save file: {e}")
        raise HTTPException(status_code=500, detail="ファイルの保存に失敗しました")
    
    # 3. DBレコード作成
    try:
        from ..timezone import now_jst_naive
        meeting_date = None
        
        # A. 送信された date パラメータがある場合
        if date:
             try:
                 from datetime import datetime
                 meeting_date = datetime.fromisoformat(date.replace('Z', '+00:00')).replace(tzinfo=None)
             except:
                 pass
        
        # B. date がない、またはパース失敗した場合、ファイル名（file.filename）から日付 (YYYYMMDD や YYYY-MM-DD 等) を抽出
        if not meeting_date and file.filename:
             import re
             from datetime import datetime
             # 8桁の数字（YYYYMMDD）や区切り文字付き日付を検索
             match = re.search(r'(\d{4})[-/_]?(\d{2})[-/_]?(\d{2})', file.filename)
             if match:
                 try:
                     year, month, day = match.groups()
                     # 月日の妥当性チェックも兼ねて datetime オブジェクトを作成
                     meeting_date = datetime(int(year), int(month), int(day))
                 except ValueError:
                     pass

        attendee_names = _parse_attendee_names(attendees)
        meeting_in = schemas.MeetingCreate(
            title=title,
            project_id=project_id,
            date=meeting_date or now_jst_naive(),
            attendees=[{"name": n} for n in attendee_names] or None
        )
        db_meeting = crud.create_meeting(db, meeting=meeting_in)
        db_meeting.uuid = meeting_uuid
        
        # 保存先URLを更新 (クライアントからのアクセス用)
        db_meeting.audio_url = f"/api/projects/{project_id}/meetings/{db_meeting.id}/audio"
        db.commit()
        db.refresh(db_meeting)
        
        # 4. バックグラウンドでAI解析を開始
        from ..services import minutes_agent
        api_key = ""
        try:
            api_key = get_llm_client().api_key
        except Exception as e:
            # エージェントへ委譲する場合、ローカルLLMのキーが無くても解析は開始できる
            if not minutes_agent.is_enabled():
                logger.error(f"LLM API Key is not set. Background analysis will not start: {e}")
        asyncio.create_task(
            analyze_meeting_background(db_meeting.id, str(file_path), api_key, project_id=project_id)
        )
        
        return db_meeting
    except Exception as e:
        logger.exception("Error in upload_meeting_audio")
        # 失敗した場合はファイルを削除
        if 'file_path' in locals() and file_path.exists():
            file_path.unlink()
        raise HTTPException(status_code=500, detail=str(e))

@router.get("", response_model=List[schemas.MeetingResponse])
async def list_meetings(
    project_id: int,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """プロジェクトの会議一覧を取得（最新順）"""
    return crud.get_meetings_by_project(db, project_id=project_id, skip=skip, limit=limit)

@router.delete("/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_meeting(
    project_id: int,
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """会議データを削除する（音声ファイルも削除）"""
    db_meeting = crud.get_meeting(db, meeting_id=meeting_id)
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")
    
    if db_meeting.project_id != project_id:
        raise HTTPException(status_code=400, detail="プロジェクトIDが一致しません")

    # 音声ファイルの削除
    if db_meeting.audio_url:
        file_path = None
        if db_meeting.uuid:
            for ext in [".webm", ".m4a", ".mp3", ".mp4"]:
                candidate = AUDIO_DIR / f"{db_meeting.uuid}{ext}"
                if candidate.exists():
                    file_path = candidate
                    break
        if not file_path:
            filename = os.path.basename(db_meeting.audio_url)
            if "." in filename:
                candidate = AUDIO_DIR / filename
                if candidate.exists():
                    file_path = candidate
        
        if file_path and file_path.exists():
            try:
                file_path.unlink()
                logger.info(f"Deleted audio file: {file_path}")
            except Exception as e:
                logger.warning(f"Failed to delete file {file_path}: {e}")

    crud.delete_meeting(db, db_meeting)
    return None

@router.get("/{meeting_id}/audio")
async def get_meeting_audio_stream(
    project_id: int,
    meeting_id: int,
    db: Session = Depends(get_db),
    principal: Optional[models.User] = Depends(get_current_user_or_agent_for_audio)
):
    """音声ファイルを直接ストリーミング配信する (認証必須)。

    principal が None の場合は議事録生成AIエージェント（別PC）からの取得。
    """
    db_meeting = crud.get_meeting(db, meeting_id=meeting_id)
    if not db_meeting:
        raise HTTPException(status_code=404, detail="音声データが見つかりません")
    if db_meeting.project_id != project_id:
        raise HTTPException(status_code=400, detail="プロジェクトIDが一致しません")

    # 物理ファイルの特定（ネットワークドライブ取込の絶対パスも解決する）
    file_path = resolve_meeting_audio_path(db_meeting)

    if not file_path or not file_path.exists():
        logger.error(f"Audio file not found on disk for meeting {meeting_id}")
        raise HTTPException(status_code=404, detail="ファイルが物理的に見つかりません")

    if principal is None:
        # エージェント向け: 実際の拡張子・MIMEをそのまま伝える。
        # ffmpeg / faster-whisper 側がコンテナ種別を誤認しないようにするため
        # （ブラウザ録音は .webm(Opus) で、audio/mpeg と偽ると扱いを誤る）。
        media_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        logger.info(f"minutes-agent: serving audio for meeting {meeting_id} ({file_path.name}, {media_type})")
        return FileResponse(
            path=str(file_path),
            media_type=media_type,
            filename=file_path.name,
            content_disposition_type="inline",
        )

    # 大きなファイルの場合、ブラウザのRangeリクエストを確実に処理するためのヘッダー調整
    file_size = os.path.getsize(file_path)

    # 完全に手動でのRange処理は複雑なので、一旦標準のFileResponseに任せつつ、
    # 巨大なファイル向けにブラウザが要求しやすいようヘッダーを補助する
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(file_size),
        "Cache-Control": "max-age=3600",
        "Content-Type": "audio/mpeg"  # m4aであっても一度mpeg(mp3互換)として試す
    }

    return FileResponse(
        path=str(file_path),
        media_type="audio/mpeg",
        headers=headers
    )


@root_router.get("/active-status")
def get_active_meetings_status(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    現在アクティブな会議タスク（ブラウザ録音中、または議事録生成中）のステータスを取得する。
    他のユーザーが録音中・議事録生成中に誤ってサーバーを再起動しないようフロントエンドで可視化するための監視用API。
    """
    active_meetings = (
        db.query(models.Meeting)
        .filter(models.Meeting.status.in_(["recording", "processing"]))
        .order_by(models.Meeting.updated_at.desc(), models.Meeting.id.desc())
        .all()
    )

    recording_count = 0
    processing_count = 0
    meetings_data = []

    for m in active_meetings:
        if m.status == "recording":
            recording_count += 1
        elif m.status == "processing":
            processing_count += 1

        # 参加者リストの文字列化
        attendee_list = []
        if m.attendees:
            for a in m.attendees:
                if isinstance(a, dict):
                    attendee_list.append(a.get("name") or "")
                elif isinstance(a, str):
                    attendee_list.append(a)
        attendee_list = [a for a in attendee_list if a]

        # 録音中のみ: ブラウザとの最終通信からの経過と受信済み音声量（1チャンク≒1分）
        idle_seconds = None
        chunk_count = None
        if m.status == "recording":
            idle, chunk_count = recording_recovery.recording_activity(m)
            idle_seconds = int(idle) if idle != float("inf") else None

        meetings_data.append({
            "id": m.id,
            "project_id": m.project_id,
            "project_name": m.project.name if m.project else f"プロジェクト #{m.project_id}",
            "title": m.title,
            "status": m.status,
            "date": m.date.isoformat() if m.date else None,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "updated_at": m.updated_at.isoformat() if m.updated_at else None,
            "attendees": attendee_list,
            "analysis_progress": m.analysis_progress,
            "analysis_backend": m.analysis_backend,
            "idle_seconds": idle_seconds,
            "chunk_count": chunk_count,
            # 録音元のブラウザが通信していない＝今この瞬間は録音されていない
            "interrupted": (
                m.status == "recording"
                and (idle_seconds is None or idle_seconds >= recording_recovery.INTERRUPTED_IDLE_SEC)
            ),
        })

    return {
        "has_active_tasks": len(active_meetings) > 0,
        "recording_count": recording_count,
        "processing_count": processing_count,
        "total_active_count": len(active_meetings),
        "meetings": meetings_data
    }


@root_router.post("/scan")
async def scan_network_drive(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """Xレポジトリをスキャンして未処理の会議音声を一括登録・解析開始する"""
    try:
        client = get_llm_client()
        api_key = client.api_key
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"LLM API Key is not configured: {e}")
        
    from ..services.meeting_scanner import run_batch_scan
    # バックグラウンドではなく、まずはスキャン自体を走らせる（解析は各々内部で非同期タスクとして起動）
    await run_batch_scan(api_key)
    return {"message": "Scanning started, new meetings will appear as they are processed."}

async def analyze_meeting_background(
    meeting_id: int,
    audio_path: str,
    api_key: str,
    project_id: Optional[int] = None,
    transcript_prefix: str = "",
):
    """バックグラウンド解析タスク。

    議事録AIエージェント(別PC)が有効ならそちらへ委譲し、無効・失敗時は
    従来どおりローカルの MeetingAnalyzer で解析する。
    """
    try:
        from ..services import minutes_agent
        await minutes_agent.analyze(
            meeting_id,
            audio_path,
            project_id=project_id,
            api_key=api_key,
            transcript_prefix=transcript_prefix,
        )
    except Exception as e:
        logger.exception(f"Background analysis for meeting {meeting_id} failed: {e}")


# --- §2 新規 API エンドポイントの実装 (API v3) ---

api_router = APIRouter(prefix="/api", tags=["Meetings (API v3)"])

@api_router.get("/events/{event_id}/meetings")
async def get_event_meetings(
    event_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    §2.3 指定されたイベントに紐づく議事録一覧を取得します。
    """
    meetings = db.query(models.Meeting).filter(models.Meeting.event_id == event_id).all()
    result = []
    for m in meetings:
        result.append({
            "id": m.id,
            "event_id": m.event_id,
            "project_id": m.project_id,
            "title": m.title,
            "date": m.date.isoformat() if m.date else None,
            "transcript": m.transcript,
            "decisions": m.decisions or [],
            "tasks": m.tasks or [],
            "deadlines": m.deadlines or [],
            "attendees": m.attendees or []
        })
    return {"meetings": result}


@api_router.get("/meetings/{meeting_id}", response_model=schemas.MeetingResponse)
async def get_meeting_details(
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    §2.4 指定された議事録の単体詳細を取得します。
    """
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会議が見つかりません")
    return db_meeting


@api_router.post("/projects/{project_id}/meetings", response_model=schemas.MeetingResponse, status_code=status.HTTP_201_CREATED)
async def create_manual_meeting(
    project_id: int,
    meeting_data: schemas.MeetingCreateManual,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """
    §2.5 手動で議事録を作成・登録します。
    """
    from ..timezone import now_jst_naive
    
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")

    db_meeting = models.Meeting(
        project_id=project_id,
        title=meeting_data.title,
        date=meeting_data.date or now_jst_naive(),
        event_id=meeting_data.event_id,
        status="completed",
        transcript=meeting_data.transcript,
        decisions=meeting_data.decisions,
        tasks=meeting_data.tasks,
        discussion_points=meeting_data.discussion_points,
        deadlines=meeting_data.deadlines,
        attendees=meeting_data.attendees,
        version_group=meeting_data.version_group
    )
    
    db.add(db_meeting)
    db.commit()
    db.refresh(db_meeting)
    
    # もし event_id が指定されているなら、対応するイベントの minutes_id にも紐づける
    if meeting_data.event_id:
        db_event = db.query(models.Event).filter(models.Event.id == meeting_data.event_id).first()
        if db_event:
            db_event.minutes_id = db_meeting.id
            db.commit()
            
    return db_meeting


@api_router.patch("/meetings/{meeting_id}", response_model=schemas.MeetingResponse)
async def update_meeting_manual(
    meeting_id: int,
    meeting_data: schemas.MeetingPatchBody,
    db: Session = Depends(get_db),
    principal: Optional[models.User] = Depends(get_meeting_write_principal)
):
    """
    §2.6 議事録を手動編集・部分更新します。

    principal が None の場合は議事録生成AIエージェント(別PC)からの解析結果コールバック
    （docs/calendar_integration_spec.md §3【ステップ3】）として処理する。
    人間の手動編集経路は従来と同一。
    """
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会議が見つかりません")

    if principal is None:
        # --- 議事録AIエージェントからのコールバック ---
        from ..services import minutes_agent
        result = await minutes_agent.apply_agent_result(meeting_id, meeting_data)
        logger.info(f"minutes-agent: callback for meeting {meeting_id} -> {result}")
        db.expire_all()
        return db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()

    update_dict = meeting_data.model_dump(exclude_unset=True)
    # 手動編集では解析ステータス系を触らせない（従来の MeetingUpdateManual と同じ挙動を維持）
    update_dict.pop("status", None)
    update_dict.pop("analysis_seconds", None)
    update_dict.pop("error", None)
    for key, value in update_dict.items():
        setattr(db_meeting, key, value)
    if update_dict:
        from ..timezone import now_jst_naive
        db_meeting.updated_at = now_jst_naive()

    db.commit()
    db.refresh(db_meeting)
    
    # event_id が変更された場合、対応するイベントの minutes_id を更新
    if "event_id" in update_dict and update_dict["event_id"]:
        db_event = db.query(models.Event).filter(models.Event.id == update_dict["event_id"]).first()
        if db_event:
            db_event.minutes_id = db_meeting.id
            db.commit()
            
    return db_meeting


@api_router.patch("/minutes-agent/meetings/{meeting_id}")
async def minutes_agent_callback(
    meeting_id: int,
    payload: schemas.MeetingAgentResult,
    db: Session = Depends(get_db),
    _: None = Depends(verify_minutes_agent_token),
):
    """議事録AIエージェント専用のコールバック（JWTでは叩けない）。

    正式な連携パスは PATCH /api/meetings/{meeting_id}（仕様書 §3）だが、
    エージェント無しで後処理チェーンを curl 検証するため、および将来の
    移行先として、エージェント専用の別名を用意しておく。
    """
    from ..services import minutes_agent
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会議が見つかりません")

    body = schemas.MeetingPatchBody(**payload.model_dump(exclude_unset=True))
    result = await minutes_agent.apply_agent_result(meeting_id, body)
    logger.info(f"minutes-agent: alias callback for meeting {meeting_id} -> {result}")
    return {"result": result, "meeting_id": meeting_id}


# --- 録音・自動作成機能用 API エンドポイント ---

def _queue_finalize(db: Session, db_meeting: models.Meeting, background_tasks: BackgroundTasks) -> bool:
    """受信済みチャンクでの結合・解析を予約する。他の処理が先に確定していれば False。"""
    meeting_id, meeting_uuid = db_meeting.id, db_meeting.uuid
    if not recording_recovery.claim_for_processing(db, meeting_id, ["recording", "failed", "completed"]):
        return False
    background_tasks.add_task(
        process_concat_and_analyze,
        meeting_id=meeting_id,
        temp_dir_path=str(recording_recovery.chunk_dir(meeting_uuid)),
        total_chunks=recording_recovery.next_chunk_index(meeting_uuid),
        force=True
    )
    return True


@router.post("/record/start")
async def start_recording(
    project_id: int,
    background_tasks: BackgroundTasks,
    title: str = Form("新規録音会議"),
    date: Optional[str] = Form(None),
    attendees: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """録音セッションの開始（会議レコードの作成）"""
    # 同一プロジェクトで現在録音中の会議がないか重複チェック
    existing_recordings = db.query(models.Meeting).filter(
        models.Meeting.project_id == project_id,
        models.Meeting.status == "recording"
    ).all()
    activities = [(m, *recording_recovery.recording_activity(m)) for m in existing_recordings]
    if any(idle < recording_recovery.INTERRUPTED_IDLE_SEC for _, idle, _ in activities):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="このプロジェクトではすでに録音中の会議が存在します。"
        )
    # 途切れたまま残っている録音は、録り直しの妨げにならないようここまでの音声で確定する
    for interrupted, _, chunk_count in activities:
        if chunk_count == 0:
            interrupted.status = "failed"
            db.commit()
        else:
            recording_recovery.mark_retained(interrupted.uuid)
            _queue_finalize(db, interrupted, background_tasks)

    from ..timezone import now_jst_naive
    meeting_date = None
    if date:
        try:
            from datetime import datetime
            meeting_date = datetime.fromisoformat(date.replace('Z', '+00:00')).replace(tzinfo=None)
        except:
            pass

    meeting_uuid = str(uuid.uuid4())
    attendee_names = _parse_attendee_names(attendees)

    db_meeting = models.Meeting(
        project_id=project_id,
        title=title,
        date=meeting_date or now_jst_naive(),
        status="recording",
        uuid=meeting_uuid,
        attendees=[{"name": n} for n in attendee_names] or None
    )
    db.add(db_meeting)
    db.commit()
    db.refresh(db_meeting)

    return {
        "meeting_id": db_meeting.id,
        "meeting_uuid": db_meeting.uuid
    }


@root_router.post("/{meeting_id}/record/chunk")
async def upload_audio_chunk(
    meeting_id: int,
    chunk_index: int = Form(...),
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """分割された音声チャンクを受信し、一時ディレクトリに保存する"""
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")
    # 'failed' も許容する: バックエンド再起動時のクリーンアップ等で recording→failed になった後でも、
    # temp_audio に残っているチャンクへ復旧アップロードできるようにするため。
    # ブラウザ不在のまま確定した録音も、後から戻ってきた未送信チャンクを受け付ける。
    if db_meeting.status not in ("recording", "failed") and not recording_recovery.is_retained(db_meeting.uuid):
        raise HTTPException(status_code=400, detail="この会議は録音中ではありません")

    # 一時保存先ディレクトリ: temp_audio/temp_{uuid}/chunk_{chunk_index}
    temp_dir = recording_recovery.chunk_dir(db_meeting.uuid)
    temp_dir.mkdir(parents=True, exist_ok=True)

    chunk_file_path = temp_dir / f"chunk_{chunk_index}"
    try:
        with open(chunk_file_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)
    except Exception as e:
        logger.error(f"Failed to save chunk {chunk_index} for meeting {meeting_id}: {e}")
        raise HTTPException(status_code=500, detail="チャンクの保存に失敗しました")

    return {"status": "ok", "chunk_index": chunk_index}


@root_router.post("/{meeting_id}/record/heartbeat")
def recording_heartbeat(
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """録音中のブラウザが生きていることを通知する（一時停止中はチャンクが届かないため）"""
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")
    if db_meeting.status == "recording" and db_meeting.uuid:
        recording_recovery.touch_heartbeat(db_meeting.uuid)
    return {"status": db_meeting.status}


@root_router.post("/{meeting_id}/record/resume")
def resume_recording(
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """途切れた録音の続きを、同じ会議として録音する。

    録音元と同じブラウザ専用。未送信チャンクを送り終えてから呼ぶこと
    （番号はサーバーにあるチャンクの続きから振るため、後から送ると上書きし合う）。
    """
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")
    if db_meeting.status != "recording" or not db_meeting.uuid:
        raise HTTPException(status_code=409, detail="この録音はすでに確定されています。新しい録音として開始してください。")

    recording_recovery.touch_heartbeat(db_meeting.uuid)
    return {"meeting_id": db_meeting.id, "next_chunk_index": recording_recovery.next_chunk_index(db_meeting.uuid)}


@root_router.post("/{meeting_id}/record/finalize")
def finalize_recording(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    force: bool = Form(False),
    attendees: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """録音元のブラウザが無くても、サーバーに届いているチャンクで録音を確定する。

    force は録音元ブラウザ自身の復旧用。それ以外（他の端末からの操作）では、
    進行中の録音を誤って打ち切らないよう、通信が途絶えている場合だけ受け付ける。
    """
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")

    meeting_uuid = db_meeting.uuid
    if db_meeting.status == "processing":
        raise HTTPException(status_code=409, detail="この録音は現在処理中です。完了してからもう一度お試しください。")
    if db_meeting.status not in ("recording", "failed") and not (
        meeting_uuid and recording_recovery.has_chunks_after_finalize(meeting_uuid)
    ):
        return {"status": "already_finalized", "message": "この録音はすでに確定済みです。"}

    idle, chunk_count = recording_recovery.recording_activity(db_meeting)
    if db_meeting.status == "recording" and not force and idle < recording_recovery.INTERRUPTED_IDLE_SEC:
        raise HTTPException(
            status_code=409,
            detail="録音元のブラウザがまだ通信中です。録音している端末で停止してください。"
        )

    if chunk_count == 0:
        db_meeting.status = "failed"
        db.commit()
        return {"status": "no_data", "message": "サーバーに音声データが届いていません。"}

    attendee_names = _parse_attendee_names(attendees)
    if attendee_names:
        db_meeting.attendees = [{"name": n} for n in attendee_names]
        db.commit()

    if not force or recording_recovery.is_retained(meeting_uuid):
        recording_recovery.mark_retained(meeting_uuid)
    if not _queue_finalize(db, db_meeting, background_tasks):
        raise HTTPException(status_code=409, detail="この録音は現在処理中です。完了してからもう一度お試しください。")
    return {"status": "processing", "chunk_count": chunk_count, "message": "録音を確定し、議事録の作成を開始しました。"}


@root_router.post("/{meeting_id}/record/complete")
async def complete_recording(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    total_chunks: int = Form(...),
    force: bool = Form(False),
    attendees: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """録音完了通知を受け取り、非同期で結合・解析タスクを開始する"""
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")
    # 'failed' も許容する: バックエンド再起動時のクリーンアップ等で recording→failed になった後でも、
    # temp_audio に残っているチャンクから復旧・完了できるようにするため。
    # 'completed' は、自動確定された後も録音を続けていたブラウザが停止した場合のみ（チャンクが残っている）。
    retained = recording_recovery.is_retained(db_meeting.uuid)
    if db_meeting.status not in ("recording", "failed") and not (db_meeting.status == "completed" and retained):
        raise HTTPException(status_code=400, detail="この会議は録音完了処理を行えません")

    temp_dir = recording_recovery.chunk_dir(db_meeting.uuid)
    
    # チャンクの存在確認
    existing_indices = set()
    if temp_dir.exists():
        for p in temp_dir.glob("chunk_*"):
            try:
                existing_indices.add(int(p.stem.split("_")[1]))
            except (ValueError, IndexError):
                pass

    missing_chunks = [i for i in range(total_chunks) if i not in existing_indices]

    if missing_chunks and not force:
        return {
            "status": "missing_chunks",
            "missing_indexes": missing_chunks,
            "message": "一部のチャンクがサーバー上に存在しません。再送信するか、欠損したまま結合（force=true）してください。"
        }

    # 参加者リストが送られてきていれば、録音停止時点の最終値として上書きする
    attendee_names = _parse_attendee_names(attendees)
    if attendee_names:
        db_meeting.attendees = [{"name": n} for n in attendee_names]

    # ステータスを processing に更新
    if retained:
        recording_recovery.mark_retained(db_meeting.uuid)
    db_meeting.status = "processing"
    db.commit()

    # 非同期タスクの起動
    background_tasks.add_task(
        process_concat_and_analyze,
        meeting_id=meeting_id,
        temp_dir_path=str(temp_dir),
        total_chunks=total_chunks,
        force=force
    )

    return {
        "status": "processing",
        "message": "結合および解析処理を開始しました。"
    }


async def process_concat_and_analyze(
    meeting_id: int, 
    temp_dir_path: str, 
    total_chunks: int, 
    force: bool
):
    # ----------------------------------------------------
    # PHASE 1: 会議情報の取得 (DBセッション1)
    # ----------------------------------------------------
    with SessionLocal() as db:
        db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
        if not db_meeting:
            logger.error(f"Meeting {meeting_id} not found in background task.")
            return
        uuid_str = db_meeting.uuid
        project_id = db_meeting.project_id
    
    temp_dir = Path(temp_dir_path)
    warning_header = ""
    output_audio_path = AUDIO_DIR / f"{uuid_str}.webm"
    
    try:
        # ----------------------------------------------------
        # PHASE 2: ffmpegによる音声結合処理 (DBセッションなし)
        # ----------------------------------------------------
        # ffmpeg の実行パスチェック
        ffmpeg_exe = shutil.which("ffmpeg") or "ffmpeg"

        all_chunks = recording_recovery.list_chunks(temp_dir)
        chunk_files, broken_chunks = await asyncio.to_thread(
            recording_recovery.split_playable_chunks, ffmpeg_exe, all_chunks
        )
        if broken_chunks:
            logger.warning(f"Meeting {meeting_id}: 破損チャンクを除外して結合します: {[p.name for p in broken_chunks]}")
        if not chunk_files:
            raise Exception("結合可能な音声チャンクファイルがサーバー上に存在しません。")
            
        missing_chunk_indexes = []
        existing_indices = {recording_recovery.chunk_index(p) for p in chunk_files}
        for idx in range(total_chunks):
            if idx not in existing_indices:
                missing_chunk_indexes.append(idx)
                
        if missing_chunk_indexes:
            lost_segments = ", ".join(f"第{idx+1}セグメント" for idx in missing_chunk_indexes)
            warning_header = (
                f"【⚠️システム警告: 一部の録音データが通信不良により消失した状態で議事録が作成されました】\n"
                f"消失区間: {lost_segments}\n"
                f"上記セグメントの発言は音声結合時にスキップされており、文字起こしや決定事項の抽出に含まれません。\n"
                f"--------------------------------------------------\n\n"
            )
        
        concat_list_path = temp_dir / "concat_list.txt"
        with open(concat_list_path, "w", encoding="utf-8") as f:
            for chunk_file in chunk_files:
                escaped_path = chunk_file.resolve().as_posix().replace("'", "'\\''")
                f.write(f"file '{escaped_path}'\n")
                
        ensure_audio_dir()

        # 途中で失敗した不完全なファイルを完成品として扱わないよう、別名で作ってから置き換える
        partial_audio_path = AUDIO_DIR / f"{uuid_str}.part.webm"

        cmd = [
            ffmpeg_exe, "-y", "-f", "concat", "-safe", "0", 
            "-i", str(concat_list_path),
            "-c:a", "libopus", "-b:a", "64k", "-ar", "48000",
            str(partial_audio_path)
        ]
        # 長時間録音でも打ち切られないよう、チャンク数(≒分)に応じて延ばす
        concat_timeout = max(1800, len(chunk_files) * 3)

        # 重要: asyncio.create_subprocess_exec は稼働中uvicornワーカーのイベントループ上で
        # Windows 上 NotImplementedError(空)になり必ず失敗する（whisper/split と同じ地雷）。
        # 実績のある subprocess.run + asyncio.to_thread（イベントループを塞がずスレッドで実行）に統一する。
        def _run_concat():
            return subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="ignore", timeout=concat_timeout,
            )
        proc = await asyncio.to_thread(_run_concat)
        if proc.returncode != 0:
            raise Exception(f"ffmpeg concat failed: {(proc.stderr or '')[-1000:]}")
        if "Impossible to open" in (proc.stderr or ""):
            # 終了コード0でも以降の音声が捨てられている
            raise Exception("ffmpeg concat が途中のチャンクで打ち切られました。")
        os.replace(partial_audio_path, output_audio_path)

        # ----------------------------------------------------
        # PHASE 3: 音声パスの更新 (DBセッション2)
        # ----------------------------------------------------
        with SessionLocal() as db:
            db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
            if db_meeting:
                db_meeting.audio_url = f"/api/projects/{project_id}/meetings/{meeting_id}/audio"
                db.commit()

        # ----------------------------------------------------
        # PHASE 4: AI解析パイプラインの実行 (DBセッションなし)
        # ----------------------------------------------------
        # 注意: 警告ヘッダー(warning_header)は「解析が終わってから後付け」してはいけない。
        # 議事録AIエージェントへ委譲する場合、ここは受理された時点ですぐ返るため、
        # 後段で status=="completed" を見て追記しようとしても必ず取りこぼす。
        # そのため transcript_prefix として確定処理(finalize_minutes)まで持ち回る。
        from ..services import minutes_agent
        api_key = ""
        try:
            api_key = get_llm_client().api_key
        except Exception as e:
            if not minutes_agent.is_enabled():
                raise
            logger.warning(f"LLM API Key 未設定だがエージェント委譲のため続行します: {e}")
        await minutes_agent.analyze(
            meeting_id,
            str(output_audio_path),
            project_id=project_id,
            api_key=api_key,
            transcript_prefix=warning_header,
        )

        # 成功時のみ一時チャンクを削除する（結合済み音声が復旧元として残る）。
        # 失敗時・途中再起動時はチャンクを保持し、後から再解析(復旧)できるようにする。
        # ブラウザ不在で確定した録音と破損チャンクを含む録音は、追加復旧できるよう残す。
        if not broken_chunks and not recording_recovery.is_retained(uuid_str):
            shutil.rmtree(temp_dir, ignore_errors=True)

    except Exception as e:
        logger.exception(f"Failed to process and analyze meeting {meeting_id}")
        # ----------------------------------------------------
        # PHASE 6: エラー時のステータス更新 (DBセッション4)
        # ----------------------------------------------------
        # 注意: 失敗時は temp_dir を削除しない。録音チャンクを保持することで、
        # サーバ再起動やffmpeg/解析エラーが起きても /reanalyze で復旧できるようにする。
        with SessionLocal() as db:
            try:
                db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
                if db_meeting and db_meeting.status != "failed":
                    db_meeting.status = "failed"
                    db.commit()
            except Exception as db_err:
                logger.error(f"Failed to update meeting status to failed: {db_err}")

    return db_meeting


async def _reanalyze_existing_audio(meeting_id: int, audio_path: str, project_id: Optional[int] = None):
    """結合済み音声から解析のみ再実行する（復旧用）。失敗時は status=failed に戻す。"""
    try:
        from ..services import minutes_agent
        api_key = ""
        try:
            api_key = get_llm_client().api_key
        except Exception as e:
            if not minutes_agent.is_enabled():
                raise
            logger.warning(f"LLM API Key 未設定だがエージェント委譲のため続行します: {e}")
        await minutes_agent.analyze(meeting_id, audio_path, project_id=project_id, api_key=api_key)
    except Exception:
        logger.exception(f"reanalyze existing audio failed (meeting {meeting_id})")
        with SessionLocal() as db:
            m = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
            if m and m.status != "failed":
                m.status = "failed"
                db.commit()


@router.post("/{meeting_id}/reanalyze")
async def reanalyze_meeting(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    attendees: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """失敗・中断した議事録を、サーバに残っている録音データから再解析(復旧)する。
    - 結合済み音声(data/audio/{uuid}.* 等)があれば解析のみ再実行。
    - 無ければ temp_audio の録音チャンクから結合＋解析。
    ブラウザ不要でサーバ側ディスクのデータから復旧できる（再起動で解析が失敗しても救済可能）。"""
    db_meeting = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not db_meeting:
        raise HTTPException(status_code=404, detail="会議が見つかりません")

    # 参加者リストが送られてきていれば、再生成前に上書きしておく（音声/チャンクどちらの経路でも共通で反映）
    attendee_names = _parse_attendee_names(attendees)
    if attendee_names:
        db_meeting.attendees = [{"name": n} for n in attendee_names]
        db.commit()

    uuid_str = db_meeting.uuid

    # 1) 結合済み音声を探す
    audio_path = None
    candidates = []
    if uuid_str:
        for ext in (".webm", ".m4a", ".mp3", ".wav", ".ogg", ".mp4", ".opus"):
            candidates.append(AUDIO_DIR / f"{uuid_str}{ext}")
    if db_meeting.audio_url:
        fn = os.path.basename(db_meeting.audio_url)
        if "." in fn:
            candidates.append(AUDIO_DIR / fn)
            candidates.append(BASE_DIR / "static" / "audio" / fn)
    for c in candidates:
        try:
            if c.exists():
                audio_path = str(c)
                break
        except Exception:
            pass

    if audio_path:
        db_meeting.status = "processing"
        db.commit()
        background_tasks.add_task(_reanalyze_existing_audio, meeting_id, audio_path, db_meeting.project_id)
        return {"status": "processing", "source": "audio", "message": "既存の録音音声から再解析(復旧)を開始しました。"}

    # 2) 結合済みが無ければ録音チャンクから結合＋解析
    if uuid_str:
        temp_dir = recording_recovery.chunk_dir(uuid_str)
        if temp_dir.exists():
            chunks = recording_recovery.list_chunks(temp_dir)
            if chunks:
                total = recording_recovery.chunk_index(chunks[-1]) + 1
                db_meeting.status = "processing"
                db.commit()
                background_tasks.add_task(
                    process_concat_and_analyze,
                    meeting_id=meeting_id,
                    temp_dir_path=str(temp_dir),
                    total_chunks=total,
                    force=True,
                )
                return {"status": "processing", "source": "chunks", "message": "サーバに残っている録音チャンクから結合・再解析(復旧)を開始しました。"}

    raise HTTPException(status_code=400, detail="復旧できる録音データ（結合済み音声・録音チャンク）がサーバに見つかりません。")

