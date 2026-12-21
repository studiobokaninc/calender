"""cmd_820 (a): 案件と外部の部屋(Chatwork/Slack/Discord 等)の対応を持つ(設計=820_design.md §1〜§4・決め打ち ①〜⑧)。

Calendar は部屋の**所在(種類+id)だけ**を案件に紐づけて持つ。発言本文・発言者・添付・トークン・Webhook URL は持たぬ・Chatwork/Slack へも書かぬ。
追加のみの新表 project_rooms(FK なし)と新口。既存の表・口・応答の形は変えぬ。
書込: 案件の PM・Lead 以上(または admin)。JWT か CASPER_WRITE_TOKEN+X-Actor-User-Id(Casper 経路も「名乗った人」の役職で検める=トークンだけでは書けぬ)。
読取: 案件を見られる者(VIEW_MEMBERSHIP_ENFORCE に追従)+ readonly/Casper 読取の道(readonly の _timeline_viewer を流用)。
 合意記録の「当事者のみ」の絞りは使わぬ(所在は発言より機密度が低く、Casper が全案件の部屋を引けねば用を成さぬ=決め打ち⑥・殿が絞れと裁けば後から足せる)。
"""
import re
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from ..timezone import now_jst_naive
from . import consensus as _c

router = APIRouter(prefix="/api/project-rooms", tags=["project-rooms"])
readonly_router = APIRouter(prefix="/api/readonly", tags=["readonly"])

# 語彙の拡張はここへ足すだけ(列は自由語・表は変えぬ)。mattermost/zulip は選定後に足す(決め打ち㉘・当面は other)。
ROOM_KINDS = ("chatwork", "slack", "discord", "other", "mattermost")  # cmd_823 amendment_1: mattermost を足す(語彙のみ・基点/チーム名は裁定待ちで未対応)
MAX_ROOMS_PER_PROJECT = 50

_FORBIDDEN_SUBSTR = ("://", "http", "xox", "xapp-", "hooks.slack.com", "webhook", "token", "secret")
_BAD_CHARS = re.compile(r"[\s\x00-\x1f\x7f/\\?#@:]")
_RE = {
    "chatwork": re.compile(r"^[0-9]{1,15}$"),
    "slack": re.compile(r"^[CGD][A-Z0-9]{8,14}$"),
    "discord": re.compile(r"^[0-9]{17,20}$"),
    "other": re.compile(r"^[A-Za-z0-9._\-]{1,128}$"),
    # Mattermost のチャンネル id は英小文字と数字の26字が基本だが断定できぬため、other と同じ許しに倒す(弾き過ぎぬ)。URL 様の語・不正文字は共通の検めで弾く
    "mattermost": re.compile(r"^[A-Za-z0-9._\-]{1,128}$"),
}


def _check_room_id(kind: str, raw: str) -> str:
    """部屋の id の書式検査(純関数・DB 不要)。正規化した id を返し、不正は ValueError(文言は 422 の detail)。"""
    if kind not in ROOM_KINDS:
        raise ValueError(f"room_kind は {'|'.join(ROOM_KINDS)} のいずれか")
    s = (raw or "").strip()
    if not (1 <= len(s) <= 128):
        raise ValueError("room_id は 1〜128 文字")
    low = s.lower()
    if any(w in low for w in _FORBIDDEN_SUBSTR):
        raise ValueError("room_id に URL・トークン様の語は入れられません(部屋の id のみ)")
    if kind == "chatwork" and low.startswith("rid"):
        s = s[3:]                                   # URL の #!rid123 をコピーしがち
    elif kind == "slack":
        s = s.upper()                               # 大文字化してから検める(名前 #xxx は ':'/'#' で弾かれる)
    if _BAD_CHARS.search(s):
        raise ValueError("room_id に空白・制御文字・/ \\ ? # @ : は使えません")
    if not _RE[kind].match(s):
        raise ValueError(f"room_id が {kind} の書式ではありません")
    return s


def _check_display_name(v: Optional[str]) -> Optional[str]:
    v = _c._clean(v)
    if v is None:
        return None
    if len(v) > 100:
        raise ValueError("display_name は 100 文字まで")
    if "http" in v.lower() or "@" in v:
        raise ValueError("display_name に URL・メンションは入れられません(社外の氏名も書かないでください)")
    return v


class ProjectRoomCreate(BaseModel):
    project_id: int
    room_kind: str = Field(..., max_length=20, description="chatwork|slack|discord|other|mattermost")
    room_id: str = Field(..., max_length=128, description="部屋/チャンネルの id のみ(URL・トークンは不可)")
    display_name: Optional[str] = Field(None, max_length=100, description="表示名(任意)。社外の氏名は書かない")


class ProjectRoomPatch(BaseModel):
    display_name: Optional[str] = Field(None, max_length=100)


class ProjectRoomOut(BaseModel):
    id: int
    project_id: int
    room_kind: str
    room_id: str
    display_name: Optional[str] = None
    created_by: int
    created_at: datetime
    updated_at: Optional[datetime] = None

    class Config:
        from_attributes = True


def _may_edit(db: Session, actor: "_c._Actor", project_id: int) -> bool:
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not u.is_active:
        return False
    return u.role == "admin" or _c._is_pm_or_above(db, u.id, project_id)


def _forbid():
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="部屋の登録は案件の PM・Lead 以上(または管理者)のみ")


@router.post("", response_model=ProjectRoomOut, status_code=status.HTTP_201_CREATED)
async def create_room(body: ProjectRoomCreate, response: Response, db: Session = Depends(get_db),
                      actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    kind = (body.room_kind or "").strip().lower()
    try:
        rid = _check_room_id(kind, body.room_id)
        name = _check_display_name(body.display_name)
    except ValueError as e:
        raise _c._unprocessable(str(e))
    if db.query(models.Project.id).filter(models.Project.id == body.project_id).first() is None:
        raise _c._unprocessable("project_id に該当する案件が存在しません")
    if not _may_edit(db, actor, body.project_id):
        raise _forbid()
    M = models.ProjectRoom

    def _existing():
        ex = db.query(M).filter(M.project_id == body.project_id, M.room_kind == kind, M.room_id == rid).first()
        if ex is None:
            return None
        if (ex.display_name or None) != (name or None) and name is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="同じ部屋が別の表示名で既に登録されています(PATCH で直してください)")
        response.status_code = status.HTTP_200_OK
        return ex

    ex = _existing()
    if ex is not None:
        return ex
    if db.query(M.id).filter(M.project_id == body.project_id).count() >= MAX_ROOMS_PER_PROJECT:
        raise _c._unprocessable(f"1 案件あたりの部屋は {MAX_ROOMS_PER_PROJECT} 件までです")
    row = M(project_id=body.project_id, room_kind=kind, room_id=rid, display_name=name,
            created_by=actor.user_id, created_at=now_jst_naive())
    db.add(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        ex = _existing()
        if ex is not None:
            return ex
        raise
    db.refresh(row)
    return row


def _get_or_404(db: Session, room_id: int):
    row = db.query(models.ProjectRoom).filter(models.ProjectRoom.id == room_id).first()
    if row is None:
        raise HTTPException(status_code=404, detail="部屋が見つかりません")
    return row


@router.patch("/{room_pk}", response_model=ProjectRoomOut)
async def patch_room(room_pk: int, body: ProjectRoomPatch, db: Session = Depends(get_db),
                     actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    row = _get_or_404(db, room_pk)
    if not _may_edit(db, actor, row.project_id):
        raise _forbid()
    try:
        row.display_name = _check_display_name(body.display_name)
    except ValueError as e:
        raise _c._unprocessable(str(e))
    row.updated_at = now_jst_naive()
    db.commit()
    db.refresh(row)
    return row


@router.delete("/{room_pk}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(room_pk: int, db: Session = Depends(get_db), actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    row = _get_or_404(db, room_pk)
    if not _may_edit(db, actor, row.project_id):
        raise _forbid()
    db.delete(row)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---- 読取(readonly の道を流用: readonly トークン/Casper 読取の道/JWT) ----
def _scoped_query(db: Session, viewer: Optional[models.User]):
    """VIEW_MEMBERSHIP_ENFORCE が on で、通常認証の非 admin の見る人なら所属案件の部屋のみ。viewer=None(readonly トークン)は絞らぬ。"""
    from .score import _view_membership_enforced, _member_project_ids
    q = db.query(models.ProjectRoom)
    if viewer is not None and _view_membership_enforced():
        ids = _member_project_ids(db, viewer)
        if ids is not None:
            q = q.filter(models.ProjectRoom.project_id.in_(ids)) if ids else q.filter(models.ProjectRoom.id < 0)
    return q


def _register_reads():
    from .readonly import _timeline_viewer

    @readonly_router.get("/projects/{project_id}/rooms", response_model=List[ProjectRoomOut])
    def list_project_rooms(project_id: int, viewer: Optional[models.User] = Depends(_timeline_viewer), db: Session = Depends(get_db)):
        if db.query(models.Project.id).filter(models.Project.id == project_id).first() is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if viewer is not None:
            from .score import _require_project_member
            _require_project_member(db, viewer, project_id)
        return (db.query(models.ProjectRoom).filter(models.ProjectRoom.project_id == project_id)
                .order_by(models.ProjectRoom.id.asc()).all())

    @readonly_router.get("/project-rooms", response_model=List[ProjectRoomOut])
    def list_all_rooms(room_kind: Optional[str] = Query(None), limit: int = Query(500, ge=1, le=2000), offset: int = Query(0, ge=0),
                       viewer: Optional[models.User] = Depends(_timeline_viewer), db: Session = Depends(get_db)):
        q = _scoped_query(db, viewer)
        if room_kind:
            q = q.filter(models.ProjectRoom.room_kind == room_kind.strip().lower())
        return q.order_by(models.ProjectRoom.id.asc()).offset(offset).limit(limit).all()

    @router.get("", response_model=List[ProjectRoomOut])
    def list_rooms_human(project_id: Optional[int] = Query(None), viewer: Optional[models.User] = Depends(_timeline_viewer),
                         db: Session = Depends(get_db)):
        """人(画面)向けの同じ一覧(?project_id=)。"""
        if project_id is not None and viewer is not None:
            from .score import _require_project_member
            _require_project_member(db, viewer, project_id)
        q = _scoped_query(db, viewer)
        if project_id is not None:
            q = q.filter(models.ProjectRoom.project_id == project_id)
        return q.order_by(models.ProjectRoom.id.asc()).all()


_register_reads()
