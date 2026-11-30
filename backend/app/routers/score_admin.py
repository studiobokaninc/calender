import re
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, select, or_

from .. import models, schemas, security
from ..database import get_db
from ..services import audit_service
from ..timezone import now_jst_naive

router = APIRouter(tags=["score_admin"])


@router.get("/deliveries")
def list_deliveries(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    rows = (
        db.query(models.Delivery)
        .order_by(models.Delivery.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    total = db.query(func.count(models.Delivery.id)).scalar()
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": [
            {
                "id": r.id,
                "task_id": r.task_id,
                "status": r.status,
                "qc_status": r.qc_status,
                "memo": r.memo,
                "created_by": r.created_by,
                "created_at": r.created_at,
            }
            for r in rows
        ],
    }


@router.get("/reference_materials")
def list_reference_materials(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    rows = (
        db.query(models.ReferenceMaterial)
        .order_by(models.ReferenceMaterial.created_at.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    total = db.query(func.count(models.ReferenceMaterial.id)).scalar()
    return {
        "total": total,
        "offset": offset,
        "limit": limit,
        "items": [
            {
                "id": r.id,
                "shot_id": r.shot_id,
                "task_id": r.task_id,
                "title": r.title,
                "media_type": r.media_type,
                "created_by": r.created_by,
                "created_at": r.created_at,
            }
            for r in rows
        ],
    }


def _task_brief(t: "models.Task") -> dict:
    return {
        "task_id": t.id,
        "task_name": t.name,
        "project_id": t.project_id,
        "project_name": t.project.name if t.project else None,
        "shot_code": t.shot.shot_code if t.shot else None,
    }


def _tasks_by_thread(db: Session, thread_ids: list) -> dict:
    """thread_id -> [Task...]。tasks.thread_id と task_dm_threads の和集合(重複排除)。ID群をまとめて引く。"""
    out: dict = {tid: {} for tid in thread_ids}
    if not thread_ids:
        return out
    opts = (joinedload(models.Task.project), joinedload(models.Task.shot))
    for t in db.query(models.Task).options(*opts).filter(models.Task.thread_id.in_(thread_ids)).all():
        out[t.thread_id][t.id] = t
    rows = (
        db.query(models.TaskDmThread.thread_id, models.Task)
        .join(models.Task, models.Task.id == models.TaskDmThread.task_id)
        .options(*opts)
        .filter(models.TaskDmThread.thread_id.in_(thread_ids))
        .all()
    )
    for tid, t in rows:
        out[tid][t.id] = t
    return {tid: sorted(d.values(), key=lambda x: x.id) for tid, d in out.items()}


# cmd_737 移行スクリプト(backend/scripts/migrate_task_dm_threads.py)の TASK_REF_PATTERNS と同一。
# scripts は import 時に sys.path を変える単体スクリプトゆえ、ここへ写して保つ(変えるなら両方)。
_TASK_REF_PATTERNS = [
    re.compile(r"[?&]task_id=(\d+)"),
    re.compile(r"/retake_view/\d+/(\d+)"),
    re.compile(r"\btask:\s*(\d+)"),
]


def _former_tasks_by_thread(db: Session, thread_ids: list, current: dict) -> dict:
    """thread_id -> 過去にその thread へ属したが今は別の専用スレッドへ移ったタスクの _task_brief 群。
    出所 ①移行で写した行 context_json.migrated_from.thread_id → context_json.task_id
         ②旧スレッド自身の本文に含まれる task_id 参照(専用スレッドは対象外)。
    current(= _tasks_by_thread の結果)に居るタスクは除く。実在タスクのみ、task_id 昇順。本文は返さぬ。"""
    out: dict = {tid: [] for tid in thread_ids}
    if not thread_ids:
        return out
    cand: dict = {tid: set() for tid in thread_ids}

    mf = func.json_extract(models.DirectMessage.context_json, "$.migrated_from.thread_id")
    tk = func.json_extract(models.DirectMessage.context_json, "$.task_id")
    for old_tid, task_id in (
        db.query(mf, tk)
        .filter(models.DirectMessage.context_json.isnot(None), mf.in_(thread_ids))
        .distinct()
        .all()
    ):
        if old_tid in cand and isinstance(task_id, int):
            cand[old_tid].add(task_id)

    dedicated = {
        r[0] for r in db.query(models.TaskDmThread.thread_id)
        .filter(models.TaskDmThread.thread_id.in_(thread_ids)).all()
    }
    body_tids = [t for t in thread_ids if t not in dedicated]
    if body_tids:
        like = or_(
            models.DirectMessage.body.like("%task_id=%"),
            models.DirectMessage.body.like("%/retake_view/%"),
            models.DirectMessage.body.like("%task:%"),
        )
        for tid, body in (
            db.query(models.DirectMessage.thread_id, models.DirectMessage.body)
            .filter(models.DirectMessage.thread_id.in_(body_tids), like)
            .all()
        ):
            for pat in _TASK_REF_PATTERNS:
                for m in pat.finditer(body or ""):
                    cand[tid].add(int(m.group(1)))

    all_ids = set().union(*cand.values())
    if not all_ids:
        return out
    opts = (joinedload(models.Task.project), joinedload(models.Task.shot))
    tasks = {
        t.id: t for t in db.query(models.Task).options(*opts).filter(models.Task.id.in_(all_ids)).all()
    }
    for tid, ids in cand.items():
        now_ids = {t.id for t in current.get(tid, [])}
        out[tid] = [_task_brief(tasks[i]) for i in sorted(ids) if i in tasks and i not in now_ids]
    return out


def _like_escape(q: str) -> str:
    return q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@router.get("/dm/threads")
def list_dm_threads(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """DMスレッドのメタデータのみ返却。本文(body)は含まない。"""
    subq = (
        db.query(
            models.DirectMessage.thread_id,
            func.count(models.DirectMessage.id).label("message_count"),
            func.max(models.DirectMessage.created_at).label("last_updated"),
        )
        .group_by(models.DirectMessage.thread_id)
        .subquery()
    )

    total_q = db.query(func.count()).select_from(subq).scalar()

    thread_rows = (
        db.query(subq)
        .order_by(subq.c.last_updated.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )

    page_tids = [r.thread_id for r in thread_rows]
    tasks_map = _tasks_by_thread(db, page_tids)
    former_map = _former_tasks_by_thread(db, page_tids, tasks_map)
    result = []
    for row in thread_rows:
        participants = (
            db.query(models.DirectMessage.sender_id, models.DirectMessage.recipient_id)
            .filter(models.DirectMessage.thread_id == row.thread_id)
            .distinct()
            .all()
        )
        participant_ids = list(
            {uid for pair in participants for uid in (pair.sender_id, pair.recipient_id)}
        )
        result.append(
            {
                "thread_id": row.thread_id,
                "participant_user_ids": participant_ids,
                "message_count": row.message_count,
                "last_updated": row.last_updated,
                "tasks": [_task_brief(t) for t in tasks_map.get(row.thread_id, [])],
                "former_tasks": former_map.get(row.thread_id, []),
            }
        )

    return {
        "total": total_q,
        "offset": offset,
        "limit": limit,
        "items": result,
    }


@router.get("/dm/thread-lookup/projects")
def dm_thread_lookup_projects(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """スレッドを持つタスクが1件以上ある案件の一覧。"""
    has_thread = or_(
        models.Task.thread_id.isnot(None),
        models.Task.id.in_(select(models.TaskDmThread.task_id)),
    )
    rows = (
        db.query(models.Project.id, models.Project.name)
        .join(models.Task, models.Task.project_id == models.Project.id)
        .filter(has_thread)
        .distinct()
        .order_by(models.Project.name)
        .all()
    )
    return {"items": [{"project_id": r.id, "project_name": r.name} for r in rows]}


@router.get("/dm/thread-lookup")
def dm_thread_lookup(
    q: str = Query(default=""),
    project_id: Optional[int] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """task名・案件名・shot_code の部分一致でタスクを探し、対応する thread_id を返す。本文は含まない。"""
    query = (
        db.query(models.Task)
        .options(joinedload(models.Task.project), joinedload(models.Task.shot))
        .outerjoin(models.Project, models.Project.id == models.Task.project_id)
        .outerjoin(models.Shot, models.Shot.id == models.Task.shot_id)
    )
    q = (q or "").strip()
    if q:
        pat = f"%{_like_escape(q.lower())}%"
        query = query.filter(or_(
            func.lower(models.Task.name).like(pat, escape="\\"),
            func.lower(models.Project.name).like(pat, escape="\\"),
            func.lower(models.Shot.shot_code).like(pat, escape="\\"),
        ))
    if project_id is not None:
        query = query.filter(models.Task.project_id == project_id)
    tasks = query.order_by(models.Task.id.desc()).limit(limit).all()

    ids = [t.id for t in tasks]
    dedicated = {}
    if ids:
        dedicated = {
            r.task_id: r.thread_id
            for r in db.query(models.TaskDmThread).filter(models.TaskDmThread.task_id.in_(ids)).all()
        }
    eff = {t.id: dedicated.get(t.id) or t.thread_id for t in tasks}
    tmap = _tasks_by_thread(db, sorted({v for v in eff.values() if v is not None}))
    items = []
    for t in tasks:
        tid = eff[t.id]
        items.append({
            **_task_brief(t),
            "thread_id": tid,
            "shared_task_count": len(tmap[tid]) if tid is not None else 0,
        })
    return {"items": items}


@router.get("/dm/messages")
def list_dm_messages(
    thread_id: int = Query(...),
    limit: int = Query(default=1000, ge=1, le=5000),
    offset: int = Query(default=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """指定スレッドのDM本文を時系列で返す（管理者用・参加者制限なし）。"""
    q = (
        db.query(models.DirectMessage)
        .filter(models.DirectMessage.thread_id == thread_id)
        .order_by(models.DirectMessage.created_at.asc())
    )
    total = q.count()
    rows = q.offset(offset).limit(limit).all()
    items = [
        {
            "id": m.id,
            "thread_id": m.thread_id,
            "sender_id": m.sender_id,
            "recipient_id": m.recipient_id,
            "body": m.body,
            "created_at": m.created_at.isoformat() if m.created_at else None,
            "read_at": m.read_at.isoformat() if m.read_at else None,
        }
        for m in rows
    ]
    return {"total": total, "offset": offset, "limit": limit, "items": items}


@router.patch("/notifications/{id}/read", response_model=schemas.Notification)
def admin_read_notification(
    id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    """Admin: mark any user's notification as read (cross-user)."""
    db_notif = db.query(models.Notification).filter(models.Notification.id == id).first()
    if not db_notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    db_notif.is_read = True
    db.commit()
    db.refresh(db_notif)
    return db_notif


# --- cmd_736: 既存DMスレッドへ参加者を追加 (管理者専用) ---
DM_PARTICIPANT_THREAD_MIN = 10000000  # これ以上は dm_thread_participants、未満は min*10000+max 符号


class DmAddParticipantBody(BaseModel):
    user_id: int


def _dm_thread_participants_payload(db: Session, thread_id: int) -> dict:
    """GET/POST 共通の参加者一覧。該当無しは 404。"""
    if thread_id >= DM_PARTICIPANT_THREAD_MIN:
        user_ids = [
            r[0] for r in db.query(models.DmThreadParticipant.user_id)
            .filter(models.DmThreadParticipant.thread_id == thread_id)
            .order_by(models.DmThreadParticipant.user_id).all()
        ]
        kind = "participants"
    else:
        user_ids = sorted({thread_id // 10000, thread_id % 10000})
        kind = "pair"
    users = {
        u.id: u for u in db.query(models.User).filter(models.User.id.in_(user_ids)).all()
    } if user_ids else {}
    if kind == "pair" and len(users) < len(user_ids):
        raise HTTPException(status_code=404, detail="Thread not found")
    if not user_ids:
        raise HTTPException(status_code=404, detail="Thread not found")
    # 外すとタスク通知が届かなくなる人の目印: そのスレッドを指すタスクのうち、その user が担当のもの
    assignee_of: dict = {uid: [] for uid in user_ids}
    for t in _tasks_by_thread(db, [thread_id]).get(thread_id, []):
        if t.assigned_to in assignee_of:
            assignee_of[t.assigned_to].append({"task_id": t.id, "task_name": t.name})
    participants = [
        {"user_id": uid, "name": users[uid].username, "email": users[uid].email,
         "assignee_of": assignee_of.get(uid, [])}
        for uid in user_ids if uid in users
    ]
    return {"thread_id": thread_id, "kind": kind, "participants": participants}


@router.get("/dm/threads/{thread_id}/participants")
def admin_get_dm_thread_participants(
    thread_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    return _dm_thread_participants_payload(db, thread_id)


@router.post("/dm/threads/{thread_id}/participants")
def admin_add_dm_thread_participant(
    thread_id: int,
    body: DmAddParticipantBody,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    if thread_id < DM_PARTICIPANT_THREAD_MIN:
        raise HTTPException(
            status_code=400,
            detail="1対1符号化スレッド(min*10000+max)へは参加者を追加できません(符号の意味が壊れるため)",
        )
    exists_any = db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == thread_id).first()
    if not exists_any:
        raise HTTPException(status_code=404, detail="Thread not found")
    if not db.query(models.User.id).filter(models.User.id == body.user_id).first():
        raise HTTPException(status_code=404, detail="User not found")

    already = db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == thread_id,
        models.DmThreadParticipant.user_id == body.user_id,
    ).first()
    added = already is None
    if added:
        db.add(models.DmThreadParticipant(
            thread_id=thread_id, user_id=body.user_id, created_at=now_jst_naive()))
        db.commit()
        audit_service.record_event(
            db,
            action="dm_thread_add_participant",
            actor_uid=current_user.id,
            target_type="dm_thread",
            target_id=thread_id,
            detail={"user_id": body.user_id},
        )
    payload = _dm_thread_participants_payload(db, thread_id)
    return {"thread_id": thread_id, "user_id": body.user_id, "added": added,
            "participants": payload["participants"]}


@router.delete("/dm/threads/{thread_id}/participants/{user_id}")
def admin_remove_dm_thread_participant(
    thread_id: int,
    user_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin),
):
    if thread_id < DM_PARTICIPANT_THREAD_MIN:
        raise HTTPException(
            status_code=400,
            detail="1対1符号化スレッド(min*10000+max)からは参加者を外せません(符号の意味が壊れるため)",
        )
    rows = db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == thread_id).all()
    if not rows:
        raise HTTPException(status_code=404, detail="Thread not found")
    target = next((r for r in rows if r.user_id == user_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Participant not found")
    if len(rows) <= 1:
        raise HTTPException(
            status_code=400,
            detail="最後の1人は外せません(0人になるとスレッドが存在しない扱いになり、追加もできなくなるため)",
        )
    db.delete(target)
    db.commit()
    audit_service.record_event(
        db,
        action="dm_thread_remove_participant",
        actor_uid=current_user.id,
        target_type="dm_thread",
        target_id=thread_id,
        detail={"user_id": user_id},
    )
    payload = _dm_thread_participants_payload(db, thread_id)
    return {"thread_id": thread_id, "user_id": user_id, "removed": True,
            "participants": payload["participants"]}
