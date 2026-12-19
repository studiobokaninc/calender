import logging
from datetime import datetime, time
from typing import List, Optional
from sqlalchemy.orm import Session, Query
from .. import models, schemas
from ..timezone import now_jst_naive

logger = logging.getLogger(__name__)

def get_meeting(db: Session, meeting_id: int) -> Optional[models.Meeting]:
    """ID で議事録を取得"""
    return db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()

def get_meetings_by_project(db: Session, project_id: int, skip: int = 0, limit: int = 100) -> List[models.Meeting]:
    """プロジェクト別の議事録リストを取得"""
    return db.query(models.Meeting).filter(models.Meeting.project_id == project_id).order_by(models.Meeting.date.desc()).offset(skip).limit(limit).all()

def parse_date_bound(value: Optional[str], *, end: bool = False) -> Optional[datetime]:
    """ISO8601 文字列を datetime にする。日付のみ(YYYY-MM-DD)の上限は当日の終わりまで含める。
    不正な形式は ValueError。"""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    dt = datetime.fromisoformat(text)
    if end and len(text) <= 10:
        dt = datetime.combine(dt.date(), time.max)
    return dt

def filter_meetings(
    query: Query,
    project_id: Optional[int] = None,
    title: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
) -> Query:
    """議事録クエリへ案件(任意)・題名の部分一致・日付範囲を足す。題名は crud/search.py の ilike 流儀を踏襲。"""
    if project_id is not None:
        query = query.filter(models.Meeting.project_id == project_id)
    if title is not None and title.strip():
        query = query.filter(models.Meeting.title.ilike(f"%{title.strip()}%"))
    if date_from is not None:
        query = query.filter(models.Meeting.date >= date_from)
    if date_to is not None:
        query = query.filter(models.Meeting.date <= date_to)
    return query

def search_meetings(
    db: Session,
    project_id: Optional[int] = None,
    title: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    skip: int = 0,
    limit: int = 100,
) -> List[models.Meeting]:
    """案件任意・題名・日付範囲で議事録を引く(date 降順・id 降順)"""
    q = filter_meetings(db.query(models.Meeting), project_id, title, date_from, date_to)
    return q.order_by(models.Meeting.date.desc(), models.Meeting.id.desc()).offset(skip).limit(limit).all()

def create_meeting(db: Session, meeting: schemas.MeetingCreate) -> models.Meeting:
    """新規議事録を作成"""
    db_meeting = models.Meeting(
        title=meeting.title,
        project_id=meeting.project_id,
        date=meeting.date or now_jst_naive(),
        version_group=meeting.version_group,
        attendees=meeting.attendees,
        created_at=now_jst_naive(),
        updated_at=now_jst_naive()
    )
    db.add(db_meeting)
    db.commit()
    db.refresh(db_meeting)
    return db_meeting

def update_meeting(db: Session, db_meeting: models.Meeting, updates: dict) -> models.Meeting:
    """議事録情報を更新"""
    for key, value in updates.items():
        if hasattr(db_meeting, key):
            setattr(db_meeting, key, value)
    db_meeting.updated_at = now_jst_naive()
    db.commit()
    db.refresh(db_meeting)
    return db_meeting

def delete_meeting(db: Session, db_meeting: models.Meeting) -> models.Meeting:
    """議事録を削除"""
    db.delete(db_meeting)
    db.commit()
    return db_meeting

# Decision CRUD
def create_decision(db: Session, decision: schemas.DecisionCreate) -> models.Decision:
    """決定事項を作成"""
    db_decision = models.Decision(
        meeting_id=decision.meeting_id,
        content=decision.content,
        date=decision.date or now_jst_naive(),
        superseded=decision.superseded,
        project_id=decision.project_id,
        shot_id=decision.shot_id,   # cmd_820 (e): 従来は捨てていた(既存の呼び手は None を渡しており不変)
        task_id=decision.task_id,
    )
    db.add(db_decision)
    db.commit()
    db.refresh(db_decision)
    return db_decision

def get_decisions(db: Session, project_id: Optional[int] = None, meeting_id: Optional[int] = None, superseded: Optional[bool] = None) -> List[models.Decision]:
    """決定事項を取得"""
    query = db.query(models.Decision)
    if project_id is not None:
        query = query.filter(models.Decision.project_id == project_id)
    if meeting_id is not None:
        query = query.filter(models.Decision.meeting_id == meeting_id)
    if superseded is not None:
        query = query.filter(models.Decision.superseded == superseded)
    return query.order_by(models.Decision.date.desc()).all()

def get_decisions_timeline(db: Session, project_id: Optional[int] = None, limit: int = 50) -> List[models.Decision]:
    """決定事項を date 昇順(時系列)で取得する。経緯検索(cmd_539/540)用。
    呼び出し側は各 Decision.superseded(bool) で「旧(=True)/有効(=False)」を区分する想定。
    date が NULL の行は末尾に回す(nulls last 相当: (date IS NULL, date ASC) でSQLite含め移植性確保)。
    project_id 指定時はそのプロジェクトの決定のみ。
    NOTE: superseded_by 等の上書き系譜 FK は models.Decision に未実装(Phase2対象)。
          よって「どの決定が何を上書きしたか」は date 順 + superseded bool で推定するしかない。
    """
    query = db.query(models.Decision)
    if project_id is not None:
        query = query.filter(models.Decision.project_id == project_id)
    return (
        query.order_by(models.Decision.date.is_(None), models.Decision.date.asc())
        .limit(limit)
        .all()
    )

def get_latest_meeting(db: Session, project_id: Optional[int] = None) -> Optional[models.Meeting]:
    """最新の完了済み議事録を1件取得"""
    query = db.query(models.Meeting).filter(models.Meeting.status == "completed")
    if project_id:
        query = query.filter(models.Meeting.project_id == project_id)
    return query.order_by(models.Meeting.date.desc()).first()

def update_decision(db: Session, db_decision: models.Decision, updates: dict) -> models.Decision:
    """決定事項を更新"""
    for key, value in updates.items():
        if hasattr(db_decision, key):
            setattr(db_decision, key, value)
    db.commit()
    db.refresh(db_decision)
    return db_decision

def get_all_meeting_summaries(db: Session, project_id: Optional[int] = None) -> str:
    """全議事録の要約を返す（AI用）"""
    query = db.query(models.Meeting).filter(models.Meeting.status == "completed")
    if project_id:
        query = query.filter(models.Meeting.project_id == project_id)
    items = query.order_by(models.Meeting.date.desc()).limit(10).all()
    
    if not items:
        return "利用可能な議事録はありません。"
        
    context = ""
    for item in items:
        date_str = item.date.strftime("%Y-%m-%d") if item.date else "不明"
        context += f"- 【会議：{item.title}】 (ID: {item.id}, 日付: {date_str}, グループ: {item.version_group or 'なし'})\n"
        if item.decisions:
            context += "  決定事項:\n"
            for d in item.decisions[:10]:
                context += f"    - {d}\n"
        if item.tasks:
            context += "  タスク:\n"
            for t in item.tasks[:10]:
                context += f"    - {t}\n"
        if item.discussion_points:
            context += "  議論事項:\n"
            for dp in item.discussion_points[:15]:
                context += f"    - {dp}\n"
        if item.deadlines:
            context += "  期限:\n"
            for dl in item.deadlines[:10]:
                context += f"    - {dl}\n"
    return context

# MeetingTask CRUD
def create_meeting_task(db: Session, meeting_task: schemas.MeetingTaskCreate) -> models.MeetingTask:
    """検出されたタスクを作成"""
    db_meeting_task = models.MeetingTask(
        meeting_id=meeting_task.meeting_id,
        content=meeting_task.content,
        type=meeting_task.type,
        assignee_suggestion=meeting_task.assignee_suggestion,
        due_date_suggestion=meeting_task.due_date_suggestion,
        status=meeting_task.status or "detected",
        task_id=meeting_task.task_id
    )
    db.add(db_meeting_task)
    db.commit()
    db.refresh(db_meeting_task)
    return db_meeting_task

def get_meeting_tasks(db: Session, meeting_id: Optional[int] = None, status: Optional[str] = None) -> List[models.MeetingTask]:
    """検出されたタスク一覧を取得"""
    from sqlalchemy.orm import joinedload
    from sqlalchemy import or_
    query = db.query(models.MeetingTask).join(
        models.Meeting, models.MeetingTask.meeting_id == models.Meeting.id
    ).join(
        models.Project, models.Meeting.project_id == models.Project.id
    ).options(
        joinedload(models.MeetingTask.meeting).joinedload(models.Meeting.project)
    ).filter(
        or_(
            models.Project.display_status == 'online',
            models.Project.display_status.is_(None)
        )
    )
    if meeting_id is not None:
        query = query.filter(models.MeetingTask.meeting_id == meeting_id)
    if status is not None:
        query = query.filter(models.MeetingTask.status == status)
    return query.order_by(models.MeetingTask.created_at.desc()).all()

def update_meeting_task(db: Session, db_task: models.MeetingTask, updates: dict) -> models.MeetingTask:
    """検出されたタスクを更新"""
    for key, value in updates.items():
        if hasattr(db_task, key):
            setattr(db_task, key, value)
    db.commit()
    db.refresh(db_task)
    return db_task
