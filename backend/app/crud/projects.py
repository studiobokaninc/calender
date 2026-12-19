import logging
from typing import List, Optional, Any
from sqlalchemy.orm import Session
from sqlalchemy import text, or_, and_

from .. import models, schemas
from ..timezone import now_jst_naive
from .base import _parse_datetime, _parse_int_safe, _safe_json_load

logger = logging.getLogger(__name__)

def get_project(db: Session, project_id: int) -> Optional[models.Project]:
    """ID でプロジェクトを取得"""
    return db.query(models.Project).filter(models.Project.id == project_id).first()

def get_project_by_name(db: Session, name: str) -> Optional[models.Project]:
    """プロジェクト名からプロジェクトを取得"""
    return db.query(models.Project).filter(models.Project.name == name).first()

def get_project_by_client_ref(db: Session, client_ref: str) -> Optional[models.Project]:
    """client_ref からプロジェクトを取得"""
    return db.query(models.Project).filter(models.Project.client_ref == client_ref).first()

def get_projects(db: Session, skip: int = 0, limit: int = 100, display_status_in: Optional[List[str]] = None) -> List[models.Project]:
    """プロジェクトを取得（フィルタ・ページネーション対応）"""
    query = db.query(models.Project)
    if display_status_in:
        query = query.filter(models.Project.display_status.in_(display_status_in))
    return query.offset(skip).limit(limit).all()

def create_project(db: Session, project: schemas.ProjectCreate, source: str = "api") -> models.Project:
    """新規プロジェクトを作成。cmd_820 (d): created_at/updated_at を新設時に入れる(以前は NULL=readonly の updated_since から漏れた・既存行は書き換えぬ)。
    commit 後に旗 PROJECT_CREATED_WEBHOOK(既定 off)で新設を知らせる(source=api|mcp)。"""
    _now = now_jst_naive()
    db_project = models.Project(
        created_at=_now,
        updated_at=_now,
        name=project.name,
        description=project.description,
        status=project.status or models.ProjectStatus.PLANNING,
        display_status=project.display_status or 'online',
        start_date=_parse_datetime(project.start_date),
        end_date=_parse_datetime(project.end_date),
        color=project.color,
        client_ref=project.client_ref,
        phase=project.phase,
    )
    db.add(db_project)
    db.commit()
    db.refresh(db_project)
    from ..utils.project_events import notify_project_created
    notify_project_created(db_project, source)
    return db_project

def update_project(db: Session, db_project: models.Project, project_in: schemas.ProjectUpdate) -> models.Project:
    """プロジェクトを更新"""
    update_data = project_in.dict(exclude_unset=True)
    
    # フィールド名のマッピング定義
    field_map = {
        "startDate": ("start_date", _parse_datetime),
        "endDate": ("end_date", _parse_datetime),
        "start_date": ("start_date", _parse_datetime),
        "end_date": ("end_date", _parse_datetime)
    }

    for key, value in update_data.items():
        if key == "display_status" and value not in ['online', 'offline', 'archived']:
            continue
            
        db_key, converter = field_map.get(key, (key, None))
        parsed_value = converter(value) if converter else value

        if hasattr(db_project, db_key):
            setattr(db_project, db_key, parsed_value)

    db_project.updated_at = now_jst_naive()
    db.commit()
    db.refresh(db_project)
    return db_project

def delete_project_with_cascade(db: Session, project_id: int) -> bool:
    """プロジェクトを関連データ（タスク・予定・議事録・ショット・ノート・決定事項・履歴等）ごと削除する。
    実体は crud.project_purge.purge_project。ファイル・RAG の後始末は呼び出し側の責務。
    見つからなければ False。"""
    from .project_purge import purge_project
    return purge_project(db, project_id) is not None

def complete_tasks_for_project(db: Session, project_id: int, changed_by: Optional[int] = None) -> int:
    """プロジェクトに属する未完了タスクをすべて完了にする。完了にしたタスク数を返す。
    changed_by: 履歴に残す操作者ユーザーID。未指定時は各タスクの assigned_to を用いる(既存挙動・後方互換)。"""
    tasks = db.query(models.Task).filter(
        models.Task.project_id == project_id,
        models.Task.status != models.TaskStatus.DELIVER
    ).all()

    count = 0
    now = now_jst_naive()
    for task in tasks:
        task.status = models.TaskStatus.DELIVER
        if task.completed_at is None:
            task.completed_at = now
        task.updated_at = now
        db.add(models.TaskStatusHistory(
            task_id=task.id,
            status=models.TaskStatus.DELIVER,
            changed_at=now,
            changed_by=changed_by if changed_by is not None else task.assigned_to
        ))
        db.flush()
        from .. import retake_lifecycle
        retake_lifecycle.close_client_retakes_on_task_status(db, task.id, "deliver", changed_by)  # cmd_815 R09(フラグ既定 off)
        count += 1

    db.commit()
    return count
