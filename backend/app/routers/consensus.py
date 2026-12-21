"""cmd_816 ②: 合意の記録(打診中・承諾・条件付き等の過程)の受け口。

既存の task / assigned_to には触れぬ追加のみ。常時有効(画面・Score を壊さぬ新表+新口)。
書き手: JWT(通常) または CASPER_WRITE_TOKEN + X-Actor-User-Id(Casper 代行)。記録者は実在・有効な利用者のみ。
"""
import os
import re
import logging
from datetime import datetime, timedelta
from typing import Optional, List

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, computed_field
from sqlalchemy import or_, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, security, schemas, status_transitions, casper_read
from ..database import get_db
from ..security import get_current_user
from ..timezone import now_jst_naive
from .score import _log_actor_relay, _member_project_ids, _view_membership_enforced, _env_on

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/consensus-records", tags=["consensus"])

STATUSES = ("proposed", "conditional", "accepted", "declined", "withdrawn", "confirmed", "done")   # cmd_823 R91: done=依頼が済んだ(confirmed とは別語)
# 過程の許す動き(決め打ち: 報告に明記)。withdrawn は終端。accepted は後から取り下げのみ。declined は再打診(proposed)のみ。
TRANSITIONS = {
    "proposed": {"conditional", "accepted", "declined", "withdrawn"},
    "conditional": {"conditional", "accepted", "declined", "withdrawn"},
    "accepted": {"withdrawn", "confirmed", "done"},   # cmd_817: 承諾の後は PM の一押しで確定、または取り下げ
    "confirmed": {"withdrawn", "done"},               # 確定の取り消しは取り下げ(task の担当は戻さぬ・別途手で)
    "declined": {"proposed"},
    "withdrawn": set(),
    "done": set(),                            # cmd_823 R91: 済んだは終端(書けるのは依頼を受けた当人と PM 以上)
}
RESPONSE_STATUSES = {"conditional", "accepted", "declined"}
# 打診の種別(cmd_817)。当面は assignment=担当の打診 のみ使う想定。語彙は固定せず、小文字の短い語なら拡張できる。
KIND_ASSIGNMENT = "assignment"
KIND_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]{0,49}$")


class ConsensusCreate(BaseModel):
    subject: str = Field(..., min_length=1, max_length=4000)
    from_user_id: Optional[int] = None
    to_user_id: Optional[int] = None
    task_id: Optional[int] = None
    project_id: Optional[int] = None
    status: str = "proposed"
    condition_text: Optional[str] = Field(None, max_length=4000)
    proposed_at: Optional[datetime] = None
    source: Optional[str] = Field("manual", max_length=50)
    client_request_id: Optional[str] = Field(None, max_length=255)
    source_ref: Optional[str] = Field(None, max_length=255)
    note: Optional[str] = Field(None, max_length=4000)
    kind: Optional[str] = Field(None, max_length=50)           # 打診の種別(例 assignment)
    response_due_at: Optional[datetime] = None                 # 回答の期限
    from_label: Optional[str] = Field(None, max_length=100)    # 打診の名義(例 Casper)


class ConsensusPatch(BaseModel):
    """期限・種別・名義の後からの直し(状態は動かさぬ)。送った項目だけ直す。null を明示すると消す。"""
    kind: Optional[str] = Field(None, max_length=50)
    response_due_at: Optional[datetime] = None
    from_label: Optional[str] = Field(None, max_length=100)
    note: Optional[str] = Field(None, max_length=4000)


class ConsensusApprove(BaseModel):
    note: Optional[str] = Field(None, max_length=4000)


class ConsensusConfirm(BaseModel):
    note: Optional[str] = Field(None, max_length=4000)
    apply_to_task: bool = False   # True なら確定と同時に task.assigned_to = to_user_id(kind=assignment のみ・既定は書かぬ)


class ConsensusTransition(BaseModel):
    status: str
    condition_text: Optional[str] = Field(None, max_length=4000)
    note: Optional[str] = Field(None, max_length=4000)
    source: Optional[str] = Field(None, max_length=50)


class HistoryOut(BaseModel):
    id: int
    record_id: int
    from_status: Optional[str] = None
    to_status: str
    condition_text: Optional[str] = None
    note: Optional[str] = None
    changed_at: datetime
    changed_by: Optional[int] = None
    change_source: Optional[str] = None

    class Config:
        from_attributes = True


class ConsensusOut(BaseModel):
    id: int
    subject: str
    project_id: Optional[int] = None
    task_id: Optional[int] = None
    from_user_id: Optional[int] = None
    to_user_id: Optional[int] = None
    status: str
    condition_text: Optional[str] = None
    proposed_at: datetime
    responded_at: Optional[datetime] = None
    recorded_by: Optional[int] = None
    source: Optional[str] = None
    client_request_id: Optional[str] = None
    source_ref: Optional[str] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    kind: Optional[str] = None
    response_due_at: Optional[datetime] = None
    from_label: Optional[str] = None
    approved_by: Optional[int] = None
    approved_at: Optional[datetime] = None
    confirmed_by: Optional[int] = None
    confirmed_at: Optional[datetime] = None

    @computed_field
    @property
    def pm_approved(self) -> bool:
        """PM の承認の印が在るか(裁定2: 名義は PM 承認済みと明記)。"""
        return self.approved_at is not None

    @computed_field
    @property
    def notice(self) -> Optional[str]:
        """名義(from_label)が在り、かつ PM が承認した時だけ出す明記の文言(裁定2: Casper 名・PM 承認済みと明記・断る自由を明示)。
        未承認の間は None(偽の『承認済み』を出さず、pm_approved=false で Casper が送らぬ判断をする)。"""
        if not self.from_label or self.approved_at is None:
            return None
        return f"{self.from_label} 名義の打診です(PM承認済み)。お断りいただけます。"

    class Config:
        from_attributes = True


class ConsensusDetail(ConsensusOut):
    history: List[HistoryOut] = []
    applied_to_task: Optional[bool] = None   # confirm 応答でのみ入る(task の担当を書いたか)


def _unprocessable(detail: str):
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


class _Actor:
    def __init__(self, user_id: int, trusted: bool, is_admin: bool):
        self.user_id, self.trusted, self.is_admin = user_id, trusted, is_admin


async def get_consensus_actor(
    authorization: Optional[str] = Header(None),
    x_actor_user_id: Optional[int] = Header(None),
    db: Session = Depends(get_db),
) -> _Actor:
    """記録者の解決。CASPER_WRITE_TOKEN 経路は X-Actor-User-Id 必須(信頼された代行)。JWT 経路は
    admin のみ X-Actor-User-Id で代行でき、一般利用者は自分自身(他人名乗りは 403)。"""
    token = os.getenv("CASPER_WRITE_TOKEN")
    bearer = None
    if authorization and authorization.startswith("Bearer "):
        bearer = authorization.split("Bearer ", 1)[1].strip()
    if token and bearer == token:
        if not x_actor_user_id:
            raise HTTPException(status_code=400, detail="X-Actor-User-Id ヘッダーは CASPER_WRITE_TOKEN 使用時に必須です。")
        return _Actor(x_actor_user_id, True, False)
    user = await security.get_current_user(token=bearer or "", x_actor_user_id=x_actor_user_id, db=db)
    if user.role == "admin":
        if x_actor_user_id:
            _log_actor_relay(user.id, x_actor_user_id)  # R43: admin 代行は ACTOR relay 行に残す(Casper 経路は別行)
        return _Actor(x_actor_user_id or user.id, False, True)
    if x_actor_user_id and x_actor_user_id != user.id:
        raise HTTPException(status_code=403, detail="他の利用者の id を名乗ることはできません")
    return _Actor(user.id, False, False)


def _require_active_user(db: Session, uid: Optional[int], label: str, required: bool = False):
    if uid is None:
        if required:
            raise _unprocessable(f"{label}が必要です")
        return
    u = db.query(models.User).filter(models.User.id == uid).first()
    if u is None:
        raise _unprocessable(f"{label}の id が存在しません")
    if not u.is_active:
        raise _unprocessable(f"{label}のアカウントが無効です")


def _clean(s: Optional[str]) -> Optional[str]:
    if s is None:
        return None
    s = s.strip()
    return s or None


def _add_history(db, rec, from_status, to_status, actor_id, note, source):
    db.add(models.ConsensusRecordHistory(
        record_id=rec.id, from_status=from_status, to_status=to_status,
        condition_text=rec.condition_text, note=_clean(note),
        changed_at=now_jst_naive(), changed_by=actor_id, change_source=source,
    ))


def _clean_kind(kind: Optional[str]) -> Optional[str]:
    k = _clean(kind)
    if k is None:
        return None
    k = k.lower()
    if not KIND_RE.match(k):
        raise _unprocessable("kind は小文字英数字・_・- の短い語(50字まで)で指定してください(例 assignment)")
    return k


def _is_pm_or_above(db: Session, user_id: int, project_id: Optional[int]) -> bool:
    """案件の PM・Lead 以上か(score_user_roles・admin は別扱いで呼び手が先に見る)。案件が無ければ False。"""
    if not project_id:
        return False
    rows = db.query(models.ScoreUserRole.role).filter(
        models.ScoreUserRole.user_id == user_id, models.ScoreUserRole.project_id == project_id).all()
    return any(status_transitions._rank_meets_requirement(r[0], "pm_or_above") for r in rows)


def _actor_may_decide(db: Session, rec, actor: "_Actor") -> bool:
    """承認・確定を押せる人: admin、または案件の PM・Lead 以上。Casper 経路でも「名乗った人」の役職で見る
    (トークンだけでは押せぬ=PM の一押しの代行のみ)。"""
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not u.is_active:
        return False
    return u.role == "admin" or _is_pm_or_above(db, u.id, rec.project_id)


def _idempotent_response(dup, response, subject, from_user_id, to_user_id, task_id, project_id):
    """同じ (source, client_request_id) の再送。同一性(何の件・誰から誰へ・task・案件)が同じなら 200 で既存、
    違えば 409。状態・条件は後から動くので比べぬ。"""
    same = (dup.subject == subject and dup.from_user_id == from_user_id and dup.to_user_id == to_user_id
            and dup.task_id == task_id and dup.project_id == project_id)
    if not same:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="同じ client_request_id で中身の異なる記録が既に登録されています")
    response.status_code = status.HTTP_200_OK
    return dup


@router.post("", response_model=ConsensusDetail, status_code=status.HTTP_201_CREATED)
async def create_record(
    body: ConsensusCreate,
    response: Response,
    db: Session = Depends(get_db),
    actor: _Actor = Depends(get_consensus_actor),
):
    subject = _clean(body.subject)
    if not subject:
        raise _unprocessable("subject(何の件)が必要です")
    if body.status not in STATUSES:
        raise _unprocessable(f"status は {list(STATUSES)} のいずれか")
    if body.status == "done":
        raise _unprocessable("done は作成時には指定できません(transition で accepted/confirmed から動かす)")
    cond = _clean(body.condition_text)
    if body.status == "conditional" and not cond:
        raise _unprocessable("status=conditional には condition_text(条件の文言)が必要です")
    if body.from_user_id is None and body.to_user_id is None:
        raise _unprocessable("from_user_id と to_user_id のどちらかは必要です")
    _require_active_user(db, actor.user_id, "記録者", required=True)
    _require_active_user(db, body.from_user_id, "from_user_id")
    _require_active_user(db, body.to_user_id, "to_user_id")

    project_id = body.project_id
    if body.task_id is not None:
        t = db.query(models.Task).filter(models.Task.id == body.task_id).first()
        if t is None:
            raise _unprocessable("task_id に該当するタスクが存在しません")
        if project_id is not None and t.project_id != project_id:
            raise _unprocessable("task_id の案件と project_id が一致しません")
        project_id = t.project_id
    elif project_id is not None:
        if db.query(models.Project).filter(models.Project.id == project_id).first() is None:
            raise _unprocessable("project_id に該当する案件が存在しません")

    kind = _clean_kind(body.kind)
    from_label = _clean(body.from_label)
    proposed_at_v = body.proposed_at or now_jst_naive()
    if body.response_due_at is not None and body.response_due_at <= proposed_at_v:
        raise _unprocessable("response_due_at(回答の期限)は打診日時より後にしてください")

    source = _clean(body.source) or "manual"
    crid = _clean(body.client_request_id)
    if crid:
        dup = db.query(models.ConsensusRecord).filter_by(source=source, client_request_id=crid).first()
        if dup is not None:  # R03 と同じ契約: 同じ鍵で中身が同じなら 200 で既存、違えば 409
            return _idempotent_response(dup, response, subject, body.from_user_id, body.to_user_id, body.task_id, project_id)

    now = now_jst_naive()
    rec = models.ConsensusRecord(
        subject=subject, project_id=project_id, task_id=body.task_id,
        from_user_id=body.from_user_id, to_user_id=body.to_user_id,
        status=body.status, condition_text=cond if body.status == "conditional" else None,
        proposed_at=proposed_at_v,
        kind=kind, response_due_at=body.response_due_at, from_label=from_label,
        responded_at=now if body.status in RESPONSE_STATUSES else None,
        recorded_by=actor.user_id, source=source, client_request_id=crid,
        source_ref=_clean(body.source_ref), created_at=now, updated_at=now,
    )
    db.add(rec)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        dup = db.query(models.ConsensusRecord).filter_by(source=source, client_request_id=crid).first()
        if dup is not None:
            return _idempotent_response(dup, response, subject, body.from_user_id, body.to_user_id, body.task_id, project_id)
        raise
    _add_history(db, rec, None, rec.status, actor.user_id, body.note, source)
    db.commit()
    db.refresh(rec)
    return rec


def _involved(rec, actor: _Actor) -> bool:
    return actor.trusted or actor.is_admin or actor.user_id in (rec.from_user_id, rec.to_user_id, rec.recorded_by)


def _may_mark_done(db: Session, rec, actor: _Actor) -> bool:
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not u.is_active:
        return False
    return u.role == "admin" or u.id == rec.to_user_id or _is_pm_or_above(db, u.id, rec.project_id)


@router.post("/{record_id}/transition", response_model=ConsensusDetail)
async def transition_record(
    record_id: int,
    body: ConsensusTransition,
    db: Session = Depends(get_db),
    actor: _Actor = Depends(get_consensus_actor),
):
    rec = db.query(models.ConsensusRecord).filter(models.ConsensusRecord.id == record_id).first()
    if rec is None:
        raise HTTPException(status_code=404, detail="合意の記録が見つかりません")
    if body.status == "done":
        # R91: 『済んだ』を書けるのは依頼を受けた当人(to_user)と、案件の PM・Lead 以上(admin 含む)のみ。名乗った人の役職で見る
        if not _may_mark_done(db, rec, actor):
            raise HTTPException(status_code=403, detail="done にできるのは依頼を受けた当人か、案件の PM・Lead 以上(管理者含む)のみです")
    elif not _involved(rec, actor):
        raise HTTPException(status_code=403, detail="この記録を動かせるのは当事者・記録者・管理者のみです")
    _require_active_user(db, actor.user_id, "記録者", required=True)
    if body.status not in STATUSES:
        raise _unprocessable(f"status は {list(STATUSES)} のいずれか")
    if body.status == "confirmed":
        raise HTTPException(status_code=409, detail="確定は POST /api/consensus-records/{id}/confirm(PM・Lead 以上の一押し)で行ってください")
    if body.status not in TRANSITIONS[rec.status]:
        raise HTTPException(status_code=409, detail=f"{rec.status} から {body.status} へは動かせません(許す先: {sorted(TRANSITIONS[rec.status])})")
    cond = _clean(body.condition_text)
    if body.status == "conditional" and not cond:
        raise _unprocessable("status=conditional には condition_text(条件の文言)が必要です")
    prev = rec.status
    now = now_jst_naive()
    rec.status = body.status
    if body.status == "conditional":
        rec.condition_text = cond
    elif body.status == "accepted":
        rec.condition_text = cond or rec.condition_text  # 承諾時の条件は残す(条件付き承諾の経緯を保つ)
    elif body.status == "proposed":
        rec.condition_text = None
        rec.responded_at = None
        rec.approved_by = None   # 再打診は新しい送りゆえ PM の承認もやり直し(旧承認は履歴に残る)
        rec.approved_at = None
    if body.status in RESPONSE_STATUSES:
        rec.responded_at = now
    rec.updated_at = now
    _add_history(db, rec, prev, rec.status, actor.user_id, body.note, _clean(body.source) or rec.source)
    db.commit()
    db.refresh(rec)
    return rec


# ---- 閲覧の絞り(cmd_817 ③・殿の裁定 21:02 の2: 閲覧は当事者・記録者・案件 PM 以上に限定) ------------------
# ★既定は「当事者・記録者・案件 PM 以上のみ」(admin は全件)。環境変数 CONSENSUS_VIEW_PARTIES_ONLY を 0/false/off/no に
#   した時だけこの絞りを外す(外した後は VIEW_MEMBERSHIP_ENFORCE の段か、無ければ認証済みなら全件=816 当初の挙動)。
#   段は二つ:
#   parties(既定): admin 以外は「自分が当事者(from/to)・記録者の記録」+「自分が PM・Lead 以上の案件の記録」のみ。断る自由のための絞り。
#   membership(parties を外し VIEW_MEMBERSHIP_ENFORCE=1 の時): 「所属案件の記録」+「自分が当事者/記録者の記録」。
#       名指しした案件が所属外なら 403。案件なしの記録は当事者・記録者・admin のみ。
def parties_only_enabled() -> bool:
    v = os.getenv("CONSENSUS_VIEW_PARTIES_ONLY")
    if v is None or not v.strip():
        return True
    return v.strip().lower() not in ("0", "false", "off", "no")


def _visibility_mode() -> Optional[str]:
    if parties_only_enabled():
        return "parties"
    if _view_membership_enforced():
        return "membership"
    return None


def _pm_project_ids(db: Session, user_id: int) -> List[int]:
    rows = db.query(models.ScoreUserRole.project_id, models.ScoreUserRole.role).filter(models.ScoreUserRole.user_id == user_id).all()
    return sorted({pid for pid, role in rows if status_transitions._rank_meets_requirement(role, "pm_or_above")})


def _visible_clause(db: Session, user: models.User):
    """閲覧の絞りの SQL 条件。絞らぬ時(既定・admin)は None。"""
    mode = _visibility_mode()
    if mode is None or user is None or user.role == "admin":   # user None=機械の道で識別不要の口(絞りが効かぬ時のみ到達)
        return None
    M = models.ConsensusRecord
    own = or_(M.from_user_id == user.id, M.to_user_id == user.id, M.recorded_by == user.id)
    ids = _pm_project_ids(db, user.id) if mode == "parties" else (_member_project_ids(db, user) or [])
    return or_(own, M.project_id.in_(ids)) if ids else own


def _can_view(db: Session, user: models.User, rec) -> bool:
    clause = _visible_clause(db, user)
    if clause is None:
        return True
    return db.query(models.ConsensusRecord.id).filter(models.ConsensusRecord.id == rec.id, clause).first() is not None


def _check_named_project(db: Session, user: models.User, project_id: Optional[int]):
    """membership 段で、所属外の案件を名指しした閲覧は 403(R21 と同じ)。parties 段は clause で絞るのみ。"""
    if user is not None and project_id is not None and _visibility_mode() == "membership":
        ids = _member_project_ids(db, user)
        if ids is not None and project_id not in ids:
            raise HTTPException(status_code=403, detail="この案件の閲覧権がありません(案件に所属していません)")


async def _consensus_reader(
    authorization: Optional[str] = Header(None),
    x_casper_read_token: Optional[str] = Header(None),
    x_actor_user_id: Optional[int] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[models.User]:
    """読む人。通常は従前どおり JWT(同じ 401)。cmd_817 ⑧: CASPER_READ_ENABLED=1 かつ CASPER_READ_TOKEN 一致の時だけ機械の読取の道。
    合意の閲覧の絞りが効いている間(既定)は X-Actor-User-Id 必須で、その利用者として絞る(Casper は読み書き口・裁定1)。"""
    if casper_read.is_casper_read_request(authorization, x_casper_read_token):
        return casper_read.resolve_machine_viewer(db, x_actor_user_id, _visibility_mode() is not None)
    bearer = casper_read.bearer_of(authorization)
    if not bearer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    return await security.verify_token(bearer, db, x_actor_user_id)


def _visible_query(db: Session, user: models.User):
    q = db.query(models.ConsensusRecord)
    clause = _visible_clause(db, user)
    return q if clause is None else q.filter(clause)


@router.get("", response_model=List[ConsensusOut])
async def list_records(
    task_id: Optional[int] = None,
    project_id: Optional[int] = None,
    from_user_id: Optional[int] = None,
    to_user_id: Optional[int] = None,
    status_: Optional[str] = Query(None, alias="status"),
    kind: Optional[str] = None,
    overdue: Optional[bool] = Query(None, description="True=回答の期限を過ぎて未回答(打診中)の物のみ"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_consensus_reader),
):
    _check_named_project(db, current_user, project_id)
    q = _visible_query(db, current_user)
    if task_id is not None:
        q = q.filter(models.ConsensusRecord.task_id == task_id)
    if project_id is not None:
        q = q.filter(models.ConsensusRecord.project_id == project_id)
    if from_user_id is not None:
        q = q.filter(models.ConsensusRecord.from_user_id == from_user_id)
    if to_user_id is not None:
        q = q.filter(models.ConsensusRecord.to_user_id == to_user_id)
    if status_:
        q = q.filter(models.ConsensusRecord.status == status_)
    if kind:
        q = q.filter(models.ConsensusRecord.kind == kind.strip().lower())
    if overdue:
        q = q.filter(models.ConsensusRecord.status == "proposed",
                     models.ConsensusRecord.response_due_at.isnot(None),
                     models.ConsensusRecord.response_due_at < now_jst_naive())
    return q.order_by(models.ConsensusRecord.id.desc()).offset(offset).limit(limit).all()


def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


NO_DUE_GRACE_DAYS = 7   # 回答の期限が無い打診の満期=打診日時+7日(§6.6 の案。定義の一値・クエリで変えさせぬ=同じ返事で数が二通りにならぬ)
SMALL_SAMPLE = 10       # 分母がこれ未満の間は率でなく件数で読む(small_sample=True)


def _due_at(r):
    """満期(回答の期限)。期限の欄が在ればそれ、無ければ打診日時+NO_DUE_GRACE_DAYS。"""
    if r.response_due_at is not None:
        return r.response_due_at
    return r.proposed_at + timedelta(days=NO_DUE_GRACE_DAYS) if r.proposed_at is not None else None


def _percentile(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def build_summary(rows, first_response, first_withdrawn, accepted_ids, conditional_ids, declined_ids, as_of: datetime) -> dict:
    """「使われているか」「打診への無応答率」の数(KPI の分母に使える形)。純関数。§6.6(K5)・K1 の定義どおり:
    ・「回答した」= 履歴に to_status が conditional/accepted/declined の行が在る(first_response[id]=その最初の changed_at)。
      今の状態や responded_at(直近で上書きされ、再打診で NULL に戻る)では判定せぬ=再打診しても回答済みのまま。
    ・満期 = response_due_at、無ければ打診日時+NO_DUE_GRACE_DAYS(7日)。
    ・分母 = 満期に達した(満期 <= as_of)打診。ただし満期より前に打診側が取り下げ、かつそれ以前に回答の無い件は外す。
      満期が未到来の件は not_yet_due に別数。
    ・分子 = 分母のうち、満期までに(満期ちょうども期限内)回答の履歴が1行も無い件。満期後に遅れて回答した件も分子で、late_responses に別掲。
    ・合意までの時間(K1)= 最初の回答の changed_at − proposed_at(履歴から。conditional→accepted の後の時刻は使わぬ)。
    ・承諾(本人の返事)と確定(PM の一押し)は別の数。確定を本人の承諾とみなさぬ。無応答は承諾に数えぬ。"""
    by_status, by_kind, by_source = {}, {}, {}
    users_from, users_to, users_rec = set(), set(), set()
    approved = confirmed = open_proposed = 0
    denom = numer = late = excluded_withdrawn = not_yet_due = 0
    lead_hours = []
    for r in rows:
        by_status[r.status] = by_status.get(r.status, 0) + 1
        by_kind[r.kind or "(none)"] = by_kind.get(r.kind or "(none)", 0) + 1
        by_source[r.source or "(none)"] = by_source.get(r.source or "(none)", 0) + 1
        if r.from_user_id: users_from.add(r.from_user_id)
        if r.to_user_id: users_to.add(r.to_user_id)
        if r.recorded_by: users_rec.add(r.recorded_by)
        if r.approved_at is not None: approved += 1
        if r.confirmed_at is not None: confirmed += 1
        if r.status == "proposed": open_proposed += 1
        fr = first_response.get(r.id)
        if fr is not None and r.proposed_at is not None and fr >= r.proposed_at:
            lead_hours.append((fr - r.proposed_at).total_seconds() / 3600.0)
        due = _due_at(r)
        if due is None:
            continue
        if due > as_of:                      # 満期が未到来
            if fr is None and r.id not in first_withdrawn:
                not_yet_due += 1
            continue
        wd = first_withdrawn.get(r.id)
        if wd is not None and wd < due and (fr is None or fr > wd):
            excluded_withdrawn += 1           # 満期前に取り下げ・それ以前に回答なし=分母に入れぬ
            continue
        denom += 1
        if fr is None or fr > due:
            numer += 1
            if fr is not None:
                late += 1
    total = len(rows)
    ids = {r.id for r in rows}
    acc = len(ids & accepted_ids); cond = len(ids & conditional_ids); dec = len(ids & declined_ids)
    responded_ever = len(ids & set(first_response))
    return {
        "as_of": as_of.isoformat(),
        "total_records": total,
        "by_status": by_status, "by_kind": by_kind, "by_source": by_source,
        "distinct_users": {"proposers": len(users_from), "targets": len(users_to), "recorders": len(users_rec)},
        "funnel": {
            "approved_by_pm": approved,
            "responded_ever": responded_ever,
            "accepted_by_person_ever": acc,       # 本人が承諾した(履歴に accepted が在る)件
            "conditional_ever": cond,
            "declined_ever": dec,
            "confirmed_by_pm": confirmed,         # PM の一押しで確定した件(承諾とは別・本人の承諾ではない)
            "accepted_now": by_status.get("accepted", 0),
            "confirmed_now": by_status.get("confirmed", 0),
        },
        "no_response": {
            "open_proposed": open_proposed,              # 今の状態が打診中の件(参考。率の分子ではない)
            "denominator": denom,                        # 満期に達した打診(満期前取り下げを除く)
            "no_response": numer,                        # 満期までに回答の履歴が無い件(遅れた回答を含む)
            "late_responses": late,                      # うち満期後に遅れて回答した件
            "not_yet_due": not_yet_due,                  # 満期が未到来(打診中の経過)
            "excluded_withdrawn_before_due": excluded_withdrawn,
            "grace_days_without_due": NO_DUE_GRACE_DAYS,
            "rate": (round(numer / denom, 4) if denom else None),
            "small_sample": denom < SMALL_SAMPLE,        # True の間は率でなく件数で読む
            "note": "無応答は承諾に数えぬ。回答の判定は履歴(conditional/accepted/declined の行)で、再打診しても回答済みのまま。",
        },
        "friction_rate": (round((cond + dec) / responded_ever, 4) if responded_ever else None),  # 返事のうち条件付き・辞退の割合
        "response_hours": {"count": len(lead_hours), "basis": "最初の回答(履歴)− 打診日時",
                           "median": (round(_percentile(lead_hours, 0.5), 2) if lead_hours else None),
                           "p90": (round(_percentile(lead_hours, 0.9), 2) if lead_hours else None),
                           "avg": (round(sum(lead_hours) / len(lead_hours), 2) if lead_hours else None)},
    }


@router.get("/summary")
async def summary(
    project_id: Optional[int] = None,
    kind: Optional[str] = None,
    since: Optional[datetime] = Query(None, description="打診日時がこれ以後"),
    until: Optional[datetime] = Query(None, description="打診日時がこれ未満"),
    as_of: Optional[datetime] = Query(None, description="満期の判定の基準日時(既定=今)・再現用"),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_consensus_reader),
):
    """読取専用・DB に書かぬ。閲覧の絞りに従い、見える記録だけを数える。定義は §6.6(K5)・K1。"""
    _check_named_project(db, current_user, project_id)
    q = _visible_query(db, current_user)
    if project_id is not None:
        q = q.filter(models.ConsensusRecord.project_id == project_id)
    if kind:
        q = q.filter(models.ConsensusRecord.kind == kind.strip().lower())
    if since is not None:
        q = q.filter(models.ConsensusRecord.proposed_at >= since)
    if until is not None:
        q = q.filter(models.ConsensusRecord.proposed_at < until)
    rows = q.all()
    ids = [r.id for r in rows]
    H = models.ConsensusRecordHistory
    first_response, first_withdrawn, ever = {}, {}, {"accepted": set(), "conditional": set(), "declined": set()}
    for i in range(0, len(ids), 500):
        for rid, to_st, from_st, at in db.query(H.record_id, H.to_status, H.from_status, H.changed_at).filter(
                H.record_id.in_(ids[i:i + 500]), H.to_status.in_(["conditional", "accepted", "declined", "withdrawn"])).all():
            if to_st == "withdrawn":
                if rid not in first_withdrawn or at < first_withdrawn[rid]:
                    first_withdrawn[rid] = at
                continue
            if rid not in first_response or at < first_response[rid]:
                first_response[rid] = at
            if from_st is None or from_st != to_st:
                ever[to_st].add(rid)
    return build_summary(rows, first_response, first_withdrawn, ever["accepted"], ever["conditional"], ever["declined"], as_of or now_jst_naive())


@router.get("/{record_id}", response_model=ConsensusDetail)
async def get_record(
    record_id: int,
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_consensus_reader),
):
    rec = db.query(models.ConsensusRecord).filter(models.ConsensusRecord.id == record_id).first()
    if rec is None:
        raise HTTPException(status_code=404, detail="合意の記録が見つかりません")
    if not _can_view(db, current_user, rec):
        raise HTTPException(status_code=403, detail="この記録の閲覧権がありません(当事者・記録者・案件の PM 以上のみ)")
    return rec


@router.patch("/{record_id}", response_model=ConsensusDetail)
async def patch_record(
    record_id: int,
    body: ConsensusPatch,
    db: Session = Depends(get_db),
    actor: _Actor = Depends(get_consensus_actor),
):
    """回答の期限・種別・名義の直し(状態は動かさぬ)。履歴に直しの跡(状態は同じ)を一行残す。"""
    rec = db.query(models.ConsensusRecord).filter(models.ConsensusRecord.id == record_id).first()
    if rec is None:
        raise HTTPException(status_code=404, detail="合意の記録が見つかりません")
    if not _involved(rec, actor):
        raise HTTPException(status_code=403, detail="この記録を直せるのは当事者・記録者・管理者のみです")
    _require_active_user(db, actor.user_id, "記録者", required=True)
    if rec.status in ("withdrawn", "confirmed", "done"):
        raise HTTPException(status_code=409, detail=f"{rec.status} の記録は直せません")
    fields = getattr(body, "model_fields_set", None) or getattr(body, "__fields_set__", set())
    changes = []
    if "kind" in fields:
        new = _clean_kind(body.kind)
        changes.append(f"kind: {rec.kind}→{new}"); rec.kind = new
    if "response_due_at" in fields:
        if body.response_due_at is not None and rec.proposed_at is not None and body.response_due_at <= rec.proposed_at:
            raise _unprocessable("response_due_at(回答の期限)は打診日時より後にしてください")
        changes.append(f"response_due_at: {rec.response_due_at}→{body.response_due_at}"); rec.response_due_at = body.response_due_at
    if "from_label" in fields:
        new = _clean(body.from_label)
        changes.append(f"from_label: {rec.from_label}→{new}"); rec.from_label = new
    if not changes:
        raise _unprocessable("直す項目(kind / response_due_at / from_label)を送ってください")
    rec.updated_at = now_jst_naive()
    note = "; ".join(changes) + (f" / {_clean(body.note)}" if _clean(body.note) else "")
    _add_history(db, rec, rec.status, rec.status, actor.user_id, note, "patch")
    db.commit()
    db.refresh(rec)
    return rec


@router.post("/{record_id}/approve", response_model=ConsensusDetail)
async def approve_record(
    record_id: int,
    body: ConsensusApprove,
    db: Session = Depends(get_db),
    actor: _Actor = Depends(get_consensus_actor),
):
    """PM の承認の印(誰がいつ承認したか)。打診中の記録のみ・案件の PM・Lead 以上か admin。状態は動かさぬ。
    承認済みへの再送は 200 で何も変えぬ(冪等)。"""
    rec = db.query(models.ConsensusRecord).filter(models.ConsensusRecord.id == record_id).first()
    if rec is None:
        raise HTTPException(status_code=404, detail="合意の記録が見つかりません")
    if not _actor_may_decide(db, rec, actor):
        raise HTTPException(status_code=403, detail="承認できるのは案件の PM・Lead 以上か管理者のみです")
    if rec.status != "proposed":
        raise HTTPException(status_code=409, detail=f"承認は打診中(proposed)の記録のみ(今は {rec.status})")
    if rec.approved_at is None:
        now = now_jst_naive()
        rec.approved_by, rec.approved_at, rec.updated_at = actor.user_id, now, now
        _add_history(db, rec, rec.status, rec.status, actor.user_id, "PM承認" + (f" / {_clean(body.note)}" if _clean(body.note) else ""), "approve")
        db.commit()
        db.refresh(rec)
    return rec


@router.post("/{record_id}/confirm", response_model=ConsensusDetail)
async def confirm_record(
    record_id: int,
    body: ConsensusConfirm,
    db: Session = Depends(get_db),
    actor: _Actor = Depends(get_consensus_actor),
):
    """確定の一押し: 承諾(accepted)の記録を確定(confirmed)へ。誰がいつ確定したかを残す。
    押せるのは案件の PM・Lead 以上か admin(Casper 経路でも名乗った人の役職で見る)。
    既定では task / assigned_to に触れぬ。apply_to_task=true の時だけ、kind=assignment の記録で
    task.assigned_to = to_user_id を通常の担当変更の経路(crud.update_task・役職の関つき)で書く。"""
    rec = db.query(models.ConsensusRecord).filter(models.ConsensusRecord.id == record_id).first()
    if rec is None:
        raise HTTPException(status_code=404, detail="合意の記録が見つかりません")
    if not _actor_may_decide(db, rec, actor):
        raise HTTPException(status_code=403, detail="確定できるのは案件の PM・Lead 以上か管理者のみです")
    if rec.status != "accepted":
        raise HTTPException(status_code=409, detail=f"確定は承諾(accepted)の記録のみ(今は {rec.status})")
    applied = False
    if body.apply_to_task:
        if rec.kind != KIND_ASSIGNMENT:
            raise _unprocessable("apply_to_task は kind=assignment の記録のみ")
        if rec.task_id is None or rec.to_user_id is None:
            raise _unprocessable("apply_to_task には task_id と to_user_id が要ります")
        from .. import crud
        task = db.query(models.Task).filter(models.Task.id == rec.task_id).first()
        if task is None:
            raise _unprocessable("task_id に該当するタスクが存在しません")
        _require_active_user(db, rec.to_user_id, "to_user_id")
        if task.assigned_to != rec.to_user_id:
            try:
                crud.update_task(db=db, db_task=task, task_in=schemas.TaskUpdate(assigned_to=rec.to_user_id), actor_id=actor.user_id, history_ref=f"consensus:{rec.id}")
            except status_transitions.TransitionError as exc:
                db.rollback()
                raise HTTPException(status_code=403, detail=getattr(exc, "body", {}).get("detail", "担当の変更が許されていません"))
            applied = True
        db.refresh(rec)
    now = now_jst_naive()
    prev = rec.status
    rec.status = "confirmed"
    rec.confirmed_by, rec.confirmed_at, rec.updated_at = actor.user_id, now, now
    note = ("PM確定" + (" +担当を task へ反映" if applied else "")) + (f" / {_clean(body.note)}" if _clean(body.note) else "")
    _add_history(db, rec, prev, "confirmed", actor.user_id, note, "confirm")
    db.commit()
    db.refresh(rec)
    out = ConsensusDetail.model_validate(rec) if hasattr(ConsensusDetail, "model_validate") else ConsensusDetail.from_orm(rec)
    out.applied_to_task = applied
    return out
