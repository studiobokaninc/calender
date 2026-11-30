import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, status, Query, BackgroundTasks, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from .. import crud, models, schemas, security
from ..database import get_db

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/projects", tags=["Projects"])

@router.get("", response_model=List[schemas.ProjectResponse])
def get_projects_endpoint(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
    skip: int = 0,
    limit: int = 10000,
    display_status: Optional[str] = Query(None, description="表示ステータスでフィルタ (カンマ区切りで複数指定可: online,offline,archived)")
):
    """プロジェクトのリストを取得"""
    display_status_list = None
    if display_status:
        display_status_list = [s.strip() for s in display_status.split(',') if s.strip() in ['online', 'offline', 'archived']]
        if not display_status_list:
            display_status_list = None 
    
    if current_user.role == 'admin':
        if display_status_list is None:
            display_status_list = ['online', 'offline', 'archived']
    else:
        # 一般ユーザーは online のみ表示
        display_status_list = ['online']
            
    projects = crud.get_projects(db=db, skip=skip, limit=limit, display_status_in=display_status_list)
    return projects


# ---------------------------------------------------------------------------
# 終了プロジェクトの廃棄（完全削除・一括）  ※ "/{project_id}" より前に定義すること
# ---------------------------------------------------------------------------
PURGE_CONFIRM_WORD = "削除"


class PurgeRequest(BaseModel):
    project_ids: List[int] = Field(..., min_length=1, max_length=200)
    confirm: str  # 誤操作防止のため PURGE_CONFIRM_WORD の入力を必須にする


@router.get("/purge/candidates")
def get_purge_candidates(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """廃棄できるプロジェクト（完了・キャンセル）の一覧と、消えるデータの件数（管理者のみ）"""
    from ..crud.project_purge import PURGEABLE_STATUSES, count_project_dependents
    projects = (db.query(models.Project)
                .filter(models.Project.status.in_(PURGEABLE_STATUSES))
                .order_by(models.Project.end_date.desc(), models.Project.id.desc())
                .all())
    return [{
        "id": p.id,
        "name": p.name,
        "status": p.status.value if p.status else None,
        "display_status": p.display_status,
        "start_date": p.start_date,
        "end_date": p.end_date,
        "updated_at": p.updated_at,
        "color": p.color,
        "counts": count_project_dependents(db, p.id),
    } for p in projects]


@router.post("/purge")
def purge_projects(
    body: PurgeRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """終了したプロジェクトを関連データ・ファイルごと完全削除する（管理者のみ・元に戻せない）"""
    from ..crud.project_purge import is_purgeable

    if body.confirm.strip() != PURGE_CONFIRM_WORD:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail=f"確認のため「{PURGE_CONFIRM_WORD}」と入力してください")

    ids = list(dict.fromkeys(body.project_ids))
    projects = {p.id: p for p in db.query(models.Project).filter(models.Project.id.in_(ids)).all()}
    missing = [i for i in ids if i not in projects]
    not_finished = [projects[i].name for i in ids if i in projects and not is_purgeable(projects[i])]
    if missing or not_finished:
        msg = []
        if missing:
            msg.append(f"見つからないプロジェクト: {missing}")
        if not_finished:
            msg.append(f"完了・キャンセル以外のプロジェクトは廃棄できません: {', '.join(not_finished)}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=" / ".join(msg))

    # 先に名前を控える（削除後はORMオブジェクトが使えないため）
    targets = [(i, projects[i].name) for i in ids]
    purged, failed = [], []
    for project_id, name in targets:
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if not project:
            failed.append({"id": project_id, "name": name, "error": "見つかりません"})
            continue
        try:
            purged.append(_purge_project_fully(db, project, current_user.id, background_tasks, action="project.purge"))
        except Exception as e:
            logger.exception("Error purging project %s", project_id)
            failed.append({"id": project_id, "name": name, "error": str(getattr(e, "detail", e))})
    return {"purged": purged, "failed": failed}


@router.get("/{project_id}", response_model=schemas.ProjectResponse)
def get_project_endpoint(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user)
):
    """プロジェクト詳細を取得"""
    db_project = crud.get_project(db=db, project_id=project_id)
    if db_project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")
    return db_project


@router.post("", response_model=schemas.ProjectResponse, status_code=status.HTTP_201_CREATED)
def create_project_endpoint(
    project_data: schemas.ProjectCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """新規プロジェクトを作成（管理者のみ）"""
    created_project = crud.create_project(db=db, project=project_data)
    
    from app.services.meeting_scanner import create_project_folder
    create_project_folder(created_project.name)
    
    from app.services.google_sync import auto_sync_project_bg
    background_tasks.add_task(auto_sync_project_bg, created_project.id)
    
    return created_project


@router.put("/{project_id}", response_model=schemas.ProjectResponse)
def update_project_endpoint(
    project_id: int,
    project_data: schemas.ProjectUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """プロジェクト情報を更新（管理者のみ）"""
    db_project = crud.get_project(db=db, project_id=project_id)
    if db_project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")
    
    old_name = db_project.name
    updated_project = crud.update_project(db=db, db_project=db_project, project_in=project_data)
    
    if old_name != updated_project.name:
        from app.services.meeting_scanner import rename_project_folder
        rename_project_folder(old_name, updated_project.name)

    if updated_project.status in [models.ProjectStatus.COMPLETED, models.ProjectStatus.CANCELLED]:
        crud.complete_tasks_for_project(db=db, project_id=project_id, changed_by=current_user.id)

    from app.services.google_sync import auto_sync_project_bg
    background_tasks.add_task(auto_sync_project_bg, updated_project.id)
    
    return updated_project


def _remove_meeting_audio(audio_files) -> int:
    """廃棄したプロジェクトの議事録音声を data/audio から消す（単体の議事録削除と同じ探し方）。"""
    import os
    from .meetings import AUDIO_DIR
    removed = 0
    for uuid, audio_url in audio_files:
        candidates = []
        if uuid:
            candidates += [AUDIO_DIR / f"{uuid}{ext}" for ext in (".webm", ".m4a", ".mp3", ".mp4", ".wav")]
        if audio_url:
            filename = os.path.basename(audio_url)
            if "." in filename:
                candidates.append(AUDIO_DIR / filename)
        for path in candidates:
            try:
                if path.is_file():
                    path.unlink()
                    removed += 1
            except Exception as e:
                logger.warning("Failed to delete audio file %s: %s", path, e)
    return removed


def _remove_knowledge_files(knowledge_items) -> int:
    import os
    from .knowledge import KNOWLEDGE_DIR
    removed = 0
    for _item_id, file_path in knowledge_items:
        if not file_path:
            continue
        path = KNOWLEDGE_DIR / os.path.basename(file_path)
        try:
            if path.is_file():
                path.unlink()
                removed += 1
        except Exception as e:
            logger.warning("Failed to delete knowledge file %s: %s", path, e)
    return removed


async def _remove_knowledge_from_rag(item_ids: List[int]) -> None:
    from ..services.rag import rag_service
    for item_id in item_ids:
        try:
            await rag_service.delete_item(item_id)
        except Exception as e:
            logger.error("Failed to delete knowledge %s from RAG: %s", item_id, e)


def _purge_project_fully(
    db: Session,
    project: models.Project,
    actor_uid: Optional[int],
    background_tasks: Optional[BackgroundTasks],
    action: str,
) -> dict:
    """プロジェクトを関連データ・ファイルごと削除する（単体削除・一括廃棄の共通処理）。"""
    from ..crud.project_purge import purge_project, count_project_dependents
    from ..services.audit_service import record_event

    project_id, project_name = project.id, project.name
    counts = count_project_dependents(db, project_id)

    # Google カレンダー側の予定を先に消す（同期行が DB から消えると Google 側を追えなくなるため）
    try:
        from ..services.google_sync import delete_project_syncs
        delete_project_syncs(db, project_id)
    except Exception as e:
        logger.warning("Google sync cleanup failed for project %s (continuing): %s", project_id, e)

    result = purge_project(db, project_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")

    audio_removed = _remove_meeting_audio(result["audio_files"])
    knowledge_removed = _remove_knowledge_files(result["knowledge_items"])
    k_ids = [k[0] for k in result["knowledge_items"]]
    if k_ids:
        if background_tasks is not None:
            background_tasks.add_task(_remove_knowledge_from_rag, k_ids)
        else:
            logger.warning("RAG cleanup skipped for knowledge items %s (no background task runner)", k_ids)

    # 議事録フォルダは消さずに "(deleted)" を付けてリネーム（スキャン対象から外す）
    try:
        from app.services.meeting_scanner import delete_project_folder
        delete_project_folder(project_name)
    except Exception as e:
        logger.warning("Folder rename failed for project %s: %s", project_name, e)

    record_event(
        db, action, actor_uid=actor_uid, target_type="project", target_id=project_id,
        detail={"name": project_name, "counts": counts, "deleted_rows": result["deleted"],
                "audio_files_removed": audio_removed, "knowledge_files_removed": knowledge_removed},
        level="warning",
    )
    return {"id": project_id, "name": project_name, "counts": counts,
            "audio_files_removed": audio_removed, "knowledge_files_removed": knowledge_removed}


@router.delete("/{project_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_project_endpoint(
    project_id: int,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """プロジェクトを削除（議事録・ノート・決定事項・履歴・ファイル等を含めて完全削除、管理者のみ）"""
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")
    try:
        _purge_project_fully(db, project, current_user.id, background_tasks, action="project.delete")
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error deleting project")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(e))

