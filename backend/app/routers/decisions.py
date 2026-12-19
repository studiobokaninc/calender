"""cmd_820 (e)/§22: 決定(Decision)を外から受ける書込の口 POST /api/decisions(旗 DECISION_INGEST_ENABLED・既定 off=口は 404)。

認証は合意記録の口に揃える(JWT か CASPER_WRITE_TOKEN+X-Actor-User-Id)。★名乗った人が admin か案件の PM 以上でなければ 403
(Casper 書込鍵だけでは通らぬ=「決まった事のみ PM の承認で上げる」を口で担保)。冪等は (source, client_request_id)・書込鍵経路は鍵必須。
本文は 2000 字まで(生の発言を丸ごと流し込ませぬ・AI の文脈 chat_context を汚さぬ)・未来の日付は不可・議事録の画面(meetings.decisions の JSON)は触れぬ。
meeting_id は NULL か案件一致の会議のみ: 議事録解析の superseded 一括更新(join(Meeting)・meeting_id != 自分)には外部の行(meeting_id NULL)は巻き込まれぬ。
webhook は送らぬ(Casper が書いた物を Casper が受け直す往復を避ける)。
"""
import os
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from ..timezone import now_jst_naive
from . import consensus as _c

router = APIRouter(prefix="/api/decisions", tags=["decisions"])
MAX_CONTENT = 2000


def enabled() -> bool:
    return (os.getenv("DECISION_INGEST_ENABLED") or "").strip().lower() in ("1", "true", "on", "yes")


class DecisionIngest(BaseModel):
    project_id: int
    content: str = Field(..., min_length=1, max_length=20000, description=f"決まった事の要旨(最大 {MAX_CONTENT} 字・生の発言は不可)")
    date: Optional[datetime] = Field(None, description="決まった日時(既定=今・未来は不可)")
    meeting_id: Optional[int] = None
    task_id: Optional[int] = None
    shot_id: Optional[int] = None
    source: Optional[str] = Field("manual", max_length=50)
    source_ref: Optional[str] = Field(None, max_length=255)
    client_request_id: Optional[str] = Field(None, max_length=255)


class DecisionIngestOut(BaseModel):
    id: int
    project_id: Optional[int] = None
    meeting_id: Optional[int] = None
    task_id: Optional[int] = None
    shot_id: Optional[int] = None
    content: str
    date: Optional[datetime] = None
    superseded: bool = False
    source: Optional[str] = None
    source_ref: Optional[str] = None
    client_request_id: Optional[str] = None
    recorded_by: Optional[int] = None
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


def _identity(project_id, content, meeting_id, task_id, shot_id):
    return (project_id, (content or "").strip(), meeting_id, task_id, shot_id)


@router.post("", response_model=DecisionIngestOut, status_code=status.HTTP_201_CREATED)
async def ingest_decision(body: DecisionIngest, response: Response, db: Session = Depends(get_db),
                          actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    if not enabled():
        raise HTTPException(status_code=404, detail="Not Found")   # 旗 off の間は口の存在を出さぬ
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    content = _c._clean(body.content)
    if not content:
        raise _c._unprocessable("content(決まった事)が必要です")
    if len(content) > MAX_CONTENT:
        raise _c._unprocessable(f"content は {MAX_CONTENT} 文字までです(要旨のみ・生の発言を丸ごと入れないでください)")
    if db.query(models.Project.id).filter(models.Project.id == body.project_id).first() is None:
        raise _c._unprocessable("project_id に該当する案件が存在しません")
    # PM 以上の検め(Casper 書込鍵でも名乗った人の役職で見る)
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not (u.role == "admin" or _c._is_pm_or_above(db, u.id, body.project_id)):
        raise HTTPException(status_code=403, detail="決定の登録は案件の PM・Lead 以上(または管理者)のみ")
    source = _c._clean(body.source) or "manual"
    crid = _c._clean(body.client_request_id)
    if body.client_request_id is not None and not crid:
        raise _c._unprocessable("client_request_id が空です")
    if actor.trusted and not crid:
        raise _c._unprocessable("Casper の書込鍵経路では client_request_id(冪等の鍵)が必須です")
    now = now_jst_naive()
    when = body.date or now
    if when.tzinfo is not None:
        from ..timezone import JST
        when = when.astimezone(JST).replace(tzinfo=None)
    if when > now:
        raise _c._unprocessable("date は未来にできません")
    if body.meeting_id is not None:
        m = db.query(models.Meeting).filter(models.Meeting.id == body.meeting_id).first()
        if m is None or m.project_id != body.project_id:
            raise _c._unprocessable("meeting_id が存在しない、または案件が一致しません")
    if body.task_id is not None:
        t = db.query(models.Task).filter(models.Task.id == body.task_id).first()
        if t is None or t.project_id != body.project_id:
            raise _c._unprocessable("task_id が存在しない、または案件が一致しません")
    if body.shot_id is not None:
        sh = db.query(models.Shot).filter(models.Shot.id == body.shot_id).first()
        if sh is None or sh.project_id != body.project_id:
            raise _c._unprocessable("shot_id が存在しない、または案件が一致しません")

    new_id = _identity(body.project_id, content, body.meeting_id, body.task_id, body.shot_id)
    D = models.Decision

    def _existing():
        ex = db.query(D).filter(D.source == source, D.client_request_id == crid).first()
        if ex is None:
            return None
        if _identity(ex.project_id, ex.content, ex.meeting_id, ex.task_id, ex.shot_id) != new_id:
            raise HTTPException(status_code=409, detail="同じ client_request_id で中身の異なる決定が既に登録されています")
        response.status_code = status.HTTP_200_OK
        return ex

    if crid:
        ex = _existing()
        if ex is not None:
            return ex
    row = D(project_id=body.project_id, meeting_id=body.meeting_id, task_id=body.task_id, shot_id=body.shot_id, content=content,
            date=when, superseded=False, source=source, source_ref=_c._clean(body.source_ref), client_request_id=crid,
            recorded_by=actor.user_id, created_at=now)
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if crid:
            ex = _existing()
            if ex is not None:
                return ex
        raise
    db.refresh(row)
    return row
