import logging
import os
from sqlalchemy import func, or_
from datetime import datetime
from typing import Optional


from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import models, schemas, retake_lifecycle
from ..crud import meetings as crud_meetings
from ..crud.events import collect_with_recurrence
from ..recurrence import RecurrenceError, sort_key_desc
from ..database import get_db
from ..readonly_paging import page_rows
from ..security import verify_readonly_token, verify_token
from .. import project_timeline, casper_read

logger = logging.getLogger(__name__)

router = APIRouter()


def _public_url(url: Optional[str]) -> Optional[str]:
    """Return url only if HTTP/HTTPS; local paths return None (§4.5)."""
    if url and (url.startswith("http://") or url.startswith("https://")):
        return url
    return None


def _parse_updated_since(value: Optional[str]) -> Optional[datetime]:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="updated_since は ISO8601 形式で指定してください。")


# ---- Projects ----

@router.get("/projects", response_model=schemas.ReadonlyListResponse)
def list_projects(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Project)
    dt = _parse_updated_since(updated_since)
    if dt:
        if (os.getenv("READONLY_PROJECTS_INCLUDE_UNDATED") or "").strip().lower() in ("1", "true", "on", "yes"):
            # cmd_820 (d) 旗(既定 off=今と同じ): 更新時刻が NULL の旧案件(新設時に時刻が入らなかった行)も差分に常に含める
            q = q.filter(or_(models.Project.updated_at >= dt, models.Project.updated_at.is_(None)))
        else:
            q = q.filter(models.Project.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.Project.id, [models.Project.created_at.desc(), models.Project.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyProject.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


@router.get("/projects/{project_id}", response_model=schemas.ReadonlyProject)
def get_project(
    project_id: int,
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Project not found")
    return schemas.ReadonlyProject.from_orm(row)


@router.get("/projects/{project_id}/shots", response_model=schemas.ReadonlyListResponse)
def list_project_shots(
    project_id: int,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Shot).filter(
        models.Shot.project_id == project_id,
        models.Shot.is_deleted == False,
    )
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.Shot.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.Shot.id, [models.Shot.created_at.desc(), models.Shot.id.desc()], limit, offset, cursor)
    items = []
    for r in rows:
        s = schemas.ReadonlyShot.from_orm(r)
        s.thumbnail_url = _public_url(s.thumbnail_url)
        items.append(s)
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Shots ----

@router.get("/shots", response_model=schemas.ReadonlyListResponse)
def list_shots(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    project_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Shot).filter(models.Shot.is_deleted == False)
    if project_id is not None:
        q = q.filter(models.Shot.project_id == project_id)
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.Shot.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.Shot.id, [models.Shot.created_at.desc(), models.Shot.id.desc()], limit, offset, cursor)
    items = []
    for r in rows:
        s = schemas.ReadonlyShot.from_orm(r)
        s.thumbnail_url = _public_url(s.thumbnail_url)
        items.append(s)
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


@router.get("/shots/{shot_id}", response_model=schemas.ReadonlyShot)
def get_shot(
    shot_id: int,
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Shot).filter(
        models.Shot.id == shot_id,
        models.Shot.is_deleted == False,
    ).first()
    if not row:
        raise HTTPException(status_code=404, detail="Shot not found")
    s = schemas.ReadonlyShot.from_orm(row)
    s.thumbnail_url = _public_url(s.thumbnail_url)
    return s


@router.get("/shots/{shot_id}/tasks", response_model=schemas.ReadonlyListResponse)
def list_shot_tasks(
    shot_id: int,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Task).filter(models.Task.shot_id == shot_id)
    total, rows, next_cursor = page_rows(q, models.Task.id, [models.Task.created_at.desc(), models.Task.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyTask.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Tasks ----

@router.get("/tasks", response_model=schemas.ReadonlyListResponse)
def list_tasks(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    project_id: Optional[int] = Query(default=None),
    shot_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Task)
    if project_id is not None:
        q = q.filter(models.Task.project_id == project_id)
    if shot_id is not None:
        q = q.filter(models.Task.shot_id == shot_id)
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.Task.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.Task.id, [models.Task.created_at.desc(), models.Task.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyTask.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


@router.get("/tasks/{task_id}", response_model=schemas.ReadonlyTask)
def get_task(
    task_id: int,
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Task).filter(models.Task.id == task_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    return schemas.ReadonlyTask.from_orm(row)


@router.get("/tasks/{task_id}/thread", response_model=schemas.ReadonlyTaskThread)
def get_task_thread(
    task_id: int,
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Task).filter(models.Task.id == task_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Task not found")
    return schemas.ReadonlyTaskThread(task_id=task_id, thread_id=row.thread_id)


# ---- Events ----

@router.get("/events", response_model=schemas.ReadonlyListResponse)
def list_events(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    project_id: Optional[int] = Query(default=None),
    start_date: Optional[datetime] = Query(default=None, description="期間の始端 ISO8601。start_date と end_date の両方を指定した時のみ期間絞込み+定例の展開を行う"),
    end_date: Optional[datetime] = Query(default=None, description="期間の終端 ISO8601"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Event)
    if project_id is not None:
        q = q.filter(models.Event.project_id == project_id)
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.Event.updated_at >= dt)
    if start_date is not None and end_date is not None:
        if cursor is not None:
            raise HTTPException(status_code=400, detail="start_date/end_date(定例の展開)指定時は cursor を使えません。")
        # 期間指定あり(新引数): 重なりで絞り、定例を展開する。指定なしの従来呼出は下の無改変の経路
        try:
            expanded = collect_with_recurrence(
                q,
                [models.Event.end_time >= start_date, models.Event.start_time <= end_date],
                start_date, end_date,
                keep=lambda s, e: e >= start_date and s <= end_date,
            )
        except RecurrenceError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if expanded is None:
            q = q.filter(models.Event.end_time >= start_date, models.Event.start_time <= end_date)
        else:
            expanded.sort(key=sort_key_desc, reverse=True)
            items = [schemas.ReadonlyEvent.from_orm(r) for r in expanded[offset:offset + limit]]
            return schemas.ReadonlyListResponse(total=len(expanded), limit=limit, offset=offset, items=items)
    total, rows, next_cursor = page_rows(q, models.Event.id, [models.Event.start_time.desc(), models.Event.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyEvent.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Users ----

@router.get("/users", response_model=schemas.ReadonlyListResponse)
def list_users(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.User)
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.User.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.User.id, [models.User.created_at.desc(), models.User.id.desc()], limit, offset, cursor)
    items = []
    for r in rows:
        u = schemas.ReadonlyUser.from_orm(r)
        u.avatar_url = _public_url(u.avatar_url)
        items.append(u)
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Notifications ----

@router.get("/notifications", response_model=schemas.ReadonlyListResponse)
def list_notifications(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Notification)
    total, rows, next_cursor = page_rows(q, models.Notification.id, [models.Notification.created_at.desc(), models.Notification.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyNotification.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Meetings ----

@router.get("/meetings", response_model=schemas.ReadonlyListResponse)
def list_meetings(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    updated_since: Optional[str] = Query(default=None),
    project_id: Optional[int] = Query(default=None),
    title: Optional[str] = Query(default=None, description="題名の部分一致(大文字小文字を区別しない)"),
    date_from: Optional[str] = Query(default=None, description="会議日の下限(ISO8601・含む)"),
    date_to: Optional[str] = Query(default=None, description="会議日の上限(ISO8601・含む。日付のみなら当日末まで)"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    try:
        d_from = crud_meetings.parse_date_bound(date_from)
        d_to = crud_meetings.parse_date_bound(date_to, end=True)
    except ValueError:
        raise HTTPException(status_code=400, detail="date_from / date_to は ISO8601 形式で指定してください。")
    q = crud_meetings.filter_meetings(db.query(models.Meeting), project_id, title, d_from, d_to)
    dt = _parse_updated_since(updated_since)
    if dt:
        q = q.filter(models.Meeting.updated_at >= dt)
    total, rows, next_cursor = page_rows(q, models.Meeting.id, [models.Meeting.date.desc(), models.Meeting.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyMeeting.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


@router.get("/meetings/{meeting_id}", response_model=schemas.ReadonlyMeeting)
def get_meeting(
    meeting_id: int,
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Meeting).filter(models.Meeting.id == meeting_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return schemas.ReadonlyMeeting.from_orm(row)


# ---- Decisions ----

@router.get("/decisions", response_model=schemas.ReadonlyListResponse)
def list_decisions(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    project_id: Optional[int] = Query(default=None),
    meeting_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Decision)
    if project_id is not None:
        q = q.filter(models.Decision.project_id == project_id)
    if meeting_id is not None:
        q = q.filter(models.Decision.meeting_id == meeting_id)
    total, rows, next_cursor = page_rows(q, models.Decision.id, [models.Decision.date.desc(), models.Decision.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyDecision.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- ScoreUserRoles ----

@router.get("/score_user_roles", response_model=schemas.ReadonlyListResponse)
def list_score_user_roles(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    project_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.ScoreUserRole)
    if project_id is not None:
        q = q.filter(models.ScoreUserRole.project_id == project_id)
    total, rows, next_cursor = page_rows(q, models.ScoreUserRole.id, [models.ScoreUserRole.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyScoreUserRole.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Retakes ----

@router.get("/retakes", response_model=schemas.ReadonlyListResponse)
def list_readonly_retakes(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    shot_id: Optional[int] = Query(default=None),
    project_id: Optional[int] = Query(default=None, description="cmd_809 R11: 案件単位で絞る(カットの所属で判定)"),
    status: Optional[str] = Query(default=None),
    unacknowledged_days: Optional[int] = Query(default=None, ge=0, description="cmd_815 R07: 未受領(closed でない)のまま N 日以上経ったものだけ"),
    fields: str = Query(default="basic", description="basic(既定・従来の欄のみ)|extended(cmd_822: ball/ball_label/ball_by/ball_at/awaiting_reply を各行へ足す)"),
    check_attachments: int = Query(default=0, ge=0, le=1, description="cmd_822 ②: 1=各行に attachments_check を足す(旗 ATTACHMENT_FS_CHECK_ENABLED が on の時のみ検べる・検べた一覧は limit を 50 に切詰め)"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    if fields not in ("basic", "extended"):
        raise HTTPException(status_code=400, detail="fields は basic|extended のいずれか")
    limit_applied = False
    if check_attachments == 1 and limit > 50:
        limit, limit_applied = 50, True
    q = db.query(models.Retake)
    if unacknowledged_days is not None:
        q = q.filter(*retake_lifecycle.unacknowledged_filter(unacknowledged_days))
    if shot_id is not None:
        q = q.filter(models.Retake.shot_id == shot_id)
    if project_id is not None:
        q = q.filter(models.Retake.shot_id.in_(db.query(models.Shot.id).filter(models.Shot.project_id == project_id)))
    if status is not None:
        q = q.filter(models.Retake.status == status)
    total, rows, next_cursor = page_rows(q, models.Retake.id, [models.Retake.created_at.desc(), models.Retake.id.desc()], limit, offset, cursor)
    retake_lifecycle.attach_derived(db, rows)
    items = [schemas.ReadonlyRetake.from_orm(r) for r in rows]
    if fields == "extended" or check_attachments == 1:
        items, meta = _cmd822_extend_retakes(rows, items, fields == "extended", check_attachments == 1)
        if limit_applied:
            meta["attachments_check_limit_applied"] = True
        return JSONResponse(content=jsonable_encoder({"total": total, "limit": limit, "offset": offset, "items": items,
                                                      "next_cursor": next_cursor, **meta}))
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


def _cmd822_extend_retakes(rows, items, extended: bool, check: bool):
    """cmd_822(F1=㉚): 新しい欄は fields=extended / check_attachments=1 の時のみ。既定(basic)の応答は 1 字も変えぬ。"""
    from .. import attachment_check as _ac
    from .. import cut_status as _cs
    budget = None
    meta = {}
    if check:
        if _ac.enabled():
            budget = _ac.Budget()
        else:
            meta["attachments_check_status"] = "disabled"
    out = []
    for r, it in zip(rows, items):
        d = jsonable_encoder(it)
        if extended:
            d.update(_cs.card_fields_retake(r))
        if check:
            d["attachments_check"] = _ac.check_card_attachments(r.attachments, budget) if budget is not None else None
        out.append(d)
    if budget is not None:
        meta["attachments_check_status"] = budget.status
    return out, meta


@router.get("/retakes/{retake_id}", response_model=None)
def get_readonly_retake(
    retake_id: int,
    fields: str = Query(default="basic", description="basic(既定)|extended(cmd_822: ball 系の欄を足す)"),
    check_attachments: int = Query(default=0, ge=0, le=1, description="cmd_822 ②: 1=attachments_check を足す(旗 on の時のみ検べる)"),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    row = db.query(models.Retake).filter(models.Retake.id == retake_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Retake not found")
    if fields not in ("basic", "extended"):
        raise HTTPException(status_code=400, detail="fields は basic|extended のいずれか")
    retake_lifecycle.attach_derived(db, [row])
    out = schemas.ReadonlyRetake.from_orm(row)
    if fields == "extended" or check_attachments == 1:
        items, meta = _cmd822_extend_retakes([row], [out], fields == "extended", check_attachments == 1)
        return JSONResponse(content=jsonable_encoder({**items[0], **meta}))
    return out


# ---- Assets ----

@router.get("/assets", response_model=schemas.ReadonlyListResponse)
def list_readonly_assets(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    shot_id: Optional[int] = Query(default=None),
    task_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.Asset)
    if shot_id is not None:
        q = q.filter(models.Asset.shot_id == shot_id)
    if task_id is not None:
        q = q.filter(models.Asset.task_id == task_id)
    total, rows, next_cursor = page_rows(q, models.Asset.id, [models.Asset.created_at.desc(), models.Asset.id.desc()], limit, offset, cursor)
    items = []
    for r in rows:
        a = schemas.ReadonlyAsset.from_orm(r)
        a.filename = os.path.basename(r.file_path) if r.file_path else None
        a.file_path = _public_url(a.file_path)
        items.append(a)
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)


# ---- Task Status History ----

@router.get("/task_status_history", response_model=schemas.ReadonlyListResponse)
def list_readonly_task_status_history(
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    cursor: Optional[str] = Query(default=None, description="続きから取る頁送り。1回目は start、以降は直前の応答の next_cursor をそのまま指定(offset とは併用不可)。この指定時の並びは id 降順"),
    task_id: Optional[int] = Query(default=None),
    project_id: Optional[int] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    q = db.query(models.TaskStatusHistory)
    if task_id is not None:
        q = q.filter(models.TaskStatusHistory.task_id == task_id)
    if project_id is not None:
        q = q.join(models.Task, models.TaskStatusHistory.task_id == models.Task.id).filter(
            models.Task.project_id == project_id
        )
    total, rows, next_cursor = page_rows(q, models.TaskStatusHistory.id, [models.TaskStatusHistory.changed_at.desc(), models.TaskStatusHistory.id.desc()], limit, offset, cursor)
    items = [schemas.ReadonlyTaskStatusHistory.from_orm(r) for r in rows]
    return schemas.ReadonlyListResponse(total=total, limit=limit, offset=offset, items=items, next_cursor=next_cursor)



# ---- Task status metadata ----

@router.get("/task-statuses", response_model=list[dict])
def get_task_statuses(
    _: None = Depends(verify_readonly_token),
):
    """ステータスメタデータ一覧 (凡例・フィルタ・ピッカー用)"""
    from app.status_meta import STATUS_META_LIST
    return STATUS_META_LIST





@router.get("/onschedule")
def get_onschedule_stats(
    group_by: Optional[str] = Query(default=None, description="group_by fields, e.g., 'assignee', 'type', or 'assignee,type'"),
    project_id: Optional[int] = Query(default=None),
    assignee_id: Optional[int] = Query(default=None),
    type: Optional[str] = Query(default=None),
    _: None = Depends(verify_readonly_token),
    db: Session = Depends(get_db),
):
    """オンスケ率の統計情報を集計して取得する"""
    from sqlalchemy import func
    import math

    # 1. オンラインプロジェクトに紐づき、かつ wt 以外のタスクを対象にする
    q = db.query(models.Task).join(models.Project, models.Task.project_id == models.Project.id)
    q = q.filter(models.Project.display_status == 'online')
    q = q.filter(~func.lower(models.Task.status).in_(['wt']))

    # フィルタ
    if project_id is not None:
        q = q.filter(models.Task.project_id == project_id)
    if assignee_id is not None:
        q = q.filter(models.Task.assigned_to == assignee_id)
    if type is not None:
        q = q.filter(models.Task.type == type)

    tasks = q.all()

    # ユーザー表示名解決用の辞書
    users_dict = {u.id: u.full_name or u.username for u in db.query(models.User).all()}

    # グルーピングキーのパース
    group_keys = []
    if group_by:
        group_keys = [k.strip() for k in group_by.split(",") if k.strip()]

    # 集計処理
    from app.status_meta import COMPLETED_STATUSES
    groups = {}
    for task in tasks:
        gk = []
        for key in group_keys:
            if key == "assignee":
                gk.append(str(task.assigned_to or "unassigned"))
            elif key == "type":
                gk.append(str(task.type or "other"))
            else:
                gk.append("all")
        
        gk_tuple = tuple(gk)
        if gk_tuple not in groups:
            groups[gk_tuple] = {
                "completed": 0,
                "on_time": 0,
                "assignee_id": task.assigned_to if "assignee" in group_keys else None,
                "assignee_name": users_dict.get(task.assigned_to) if "assignee" in group_keys and task.assigned_to else None,
                "type": task.type if "type" in group_keys else None,
            }
        
        status_str = task.status.value if hasattr(task.status, 'value') else str(task.status or '')
        if status_str.lower() in COMPLETED_STATUSES:
            groups[gk_tuple]["completed"] += 1
            # 期日内完了の判定
            is_on_time_task = True
            if task.due_date:
                if task.completed_at:
                    is_on_time_task = (task.completed_at.date() <= task.due_date.date())
                else:
                    is_on_time_task = (task.updated_at.date() <= task.due_date.date()) if task.updated_at else False
            if is_on_time_task:
                groups[gk_tuple]["on_time"] += 1

    results = []
    for gk_tuple, data in groups.items():
        n = data["completed"]
        on_time = data["on_time"]
        rate = round(on_time / n, 3) if n > 0 else None
        
        # Wilsonスコア区間計算 (95% 信頼区間)
        if n > 0:
            p = on_time / n
            z = 1.96
            denominator = 1 + z**2 / n
            center = (p + z**2 / (2 * n)) / denominator
            spread = z * math.sqrt((p * (1 - p) / n) + (z**2 / (4 * n**2))) / denominator
            ci_lower = max(0.0, center - spread)
            ci_upper = min(1.0, center + spread)
            ci = [round(ci_lower, 3), round(ci_upper, 3)]
        else:
            ci = [0.0, 1.0]

        results.append({
            "assignee_id": data["assignee_id"],
            "assignee_name": data["assignee_name"],
            "type": data["type"],
            "completed": n,
            "on_time": on_time,
            "rate": rate,
            "n": n,
            "ci": ci
        })

    # ソートして決定論的に返す
    results.sort(key=lambda x: (x["assignee_name"] or "", x["type"] or ""))
    return results


# ---- cmd_817 ⑥: 案件ごとの時系列(読取専用・新表なし・既存の口は不変) ----

async def _timeline_viewer(
    x_casper_read_token: Optional[str] = Header(None),
    x_readonly_token: Optional[str] = Header(None),
    authorization: Optional[str] = Header(None),
    x_actor_user_id: Optional[int] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[models.User]:
    """認可は他の readonly 口と同じ(専用トークンか通常の認証)。閲覧の絞り(VIEW_MEMBERSHIP_ENFORCE)に使う『見る人』を返す:
    ・JWT/CLI の通常認証 → その利用者(X-Actor-User-Id の扱いは verify_token に従う)。
    ・専用 readonly トークン → 本人の識別が無いゆえ None=絞らぬ(他の readonly 口と同じ)。ただし X-Actor-User-Id を添えれば、その利用者として絞る。"""
    # cmd_817 ⑧: Casper の機械の読取の道(既定 off・CASPER_READ_ENABLED=1 かつ CASPER_READ_TOKEN 一致の時のみ)。絞りが on なら X-Actor-User-Id 必須。
    if casper_read.is_casper_read_request(authorization, x_casper_read_token):
        return casper_read.resolve_machine_viewer(db, x_actor_user_id, casper_read.membership_enforced())
    await verify_readonly_token(x_readonly_token=x_readonly_token, authorization=authorization, x_actor_user_id=x_actor_user_id, db=db)
    bearer = authorization.split("Bearer ", 1)[1].strip() if authorization and authorization.startswith("Bearer ") else None
    svc = os.getenv("SCORE_READONLY_TOKEN")
    cand = x_readonly_token or bearer
    if svc and cand and cand == svc:
        if x_actor_user_id is None:
            return None
        u = db.query(models.User).filter(models.User.id == x_actor_user_id).first()
        if u is None:
            raise HTTPException(status_code=422, detail="X-Actor-User-Id の利用者が存在しません")
        return u
    return await verify_token(bearer, db, x_actor_user_id)


@router.get("/projects/{project_id}/timeline")
def get_project_timeline(
    project_id: int,
    types: Optional[str] = Query(default=None, description="カンマ区切りで種類を絞る(project_timeline.TIMELINE_TYPES)。省略=全種"),
    since: Optional[str] = Query(default=None, description="この時刻以後(ISO8601)"),
    until: Optional[str] = Query(default=None, description="この時刻より前(ISO8601)"),
    order: str = Query(default="desc", pattern="^(asc|desc)$", description="desc=新しい順(既定)/asc=古い順"),
    limit: int = Query(default=100, ge=1, le=500),
    cursor: Optional[str] = Query(default=None, description="続きから。直前の応答の next_cursor をそのまま指定"),
    include_future: bool = Query(default=False, description="未来の予定(events)も含める。既定は今まで"),
    legend: bool = Query(default=False, description="種類の説明と『載らぬ物』の一覧を応答に付ける"),
    include_undated: bool = Query(default=False, description="作成時刻が空の task を at=null・time_unknown=true の task_created として最も古い側の末尾へ足す(既定 off・since/until 指定時は足さぬ・推した時刻で埋めぬ)"),
    fields: str = Query(default="basic", description="basic(既定・従来の欄のみ)|extended(origin/role/via_machine/has_attachment/version を各行へ足す)"),
    viewer: Optional[models.User] = Depends(_timeline_viewer),
    db: Session = Depends(get_db),
):
    """案件の時系列を一本で返す(読むだけ)。閲覧の絞りは VIEW_MEMBERSHIP_ENFORCE=1 の時、通常認証の利用者(admin 以外)が
    所属外の案件を名指せば 403。合意記録の行は CONSENSUS_VIEW_PARTIES_ONLY=1 でも絞る(見る人が分かる時)。"""
    if fields not in ("basic", "extended"):
        raise HTTPException(status_code=400, detail="fields は basic|extended のいずれか")
    if db.query(models.Project.id).filter(models.Project.id == project_id).first() is None:
        raise HTTPException(status_code=404, detail="Project not found")
    from .score import _require_project_member
    from . import consensus as _consensus
    from . import project_posts as _project_posts
    consensus_filter = None
    post_filter = None
    if viewer is not None:
        _require_project_member(db, viewer, project_id)  # フラグ on の時のみ効く(既定 off=今の挙動)
        consensus_filter = _consensus._visible_clause(db, viewer)
        post_filter = _project_posts._visible_clause(db, viewer)  # cmd_818 ①: 案件の投稿も同じ絞り
    dm_filter = project_timeline.task_dm_clause(viewer, db, project_id) if (viewer is not None and project_timeline.task_dm_enabled()) else None  # cmd_818 ④: 旗 off/識別なしは載せぬ
    consensus_hidden = viewer is None and _consensus.parties_only_enabled()  # 識別の無い読み手には合意の行を出さぬ(裁定: 閲覧は当事者・記録者・PM以上)
    wanted = None
    if types:
        wanted = [t.strip() for t in types.split(",") if t.strip()] or None   # 「,」だけ等は絞り無し
        bad = [t for t in (wanted or []) if t not in project_timeline.TIMELINE_TYPES]
        if bad:
            raise HTTPException(status_code=400, detail=f"未知の種類: {bad}。有効: {sorted(project_timeline.TIMELINE_TYPES)}")
    if consensus_hidden:
        # 識別の無い読み手には、閲覧が当事者・記録者・PM 以上に限られる種(合意・案件の投稿)の行を出さぬ
        wanted = [t for t in (wanted if wanted is not None else project_timeline.TIMELINE_TYPES) if t not in ("consensus", "project_post")]
    from ..timezone import now_jst_naive
    items, trunc = project_timeline.collect_items(
        db, project_id, wanted, _parse_updated_since(since), _parse_updated_since(until), include_future, now_jst_naive(), consensus_filter, post_filter,
        dm_filter, project_timeline.task_dm_since(), include_undated)
    out = project_timeline.build_timeline(items, trunc, order, limit, cursor)
    out["project_id"] = project_id
    if fields == "extended":
        project_timeline.add_extended_fields(db, out["items"])
    if legend:
        out["types"] = project_timeline.TIMELINE_TYPES
        out["not_in_timeline"] = project_timeline.NOT_IN_TIMELINE
        out["extended_fields"] = project_timeline.EXTENDED_FIELDS
        first = db.query(func.min(models.TaskAssigneeHistory.changed_at)).scalar()
        out["assignee_history_since"] = first.isoformat(timespec="microseconds") if first else None
    return out
