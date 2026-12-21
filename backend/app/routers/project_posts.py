"""cmd_818 ①②: 案件単位の人の投稿(と shot に紐付かぬ FB)の受け口。

追加のみの新表 project_posts + 新口。既存の表・口・応答の形は変えぬ(常時有効・既定で今の挙動に触れぬ)。
・①人が案件(任意で task・カット)に自由に書く投稿。返信は parent_id で束ねる。
・②shot に紐付かぬ FB: Retake は shot が必須(列が NOT NULL・FK)ゆえ表を作り替えず、kind=fb の投稿として案件(+任意の task)に紐付けて受ける。
   Retake と同じ欄(client_fb_ref・reference_url・video_url・thumbnail_url・attachments・received_at)を揃えた。
書き手: JWT(通常) または CASPER_WRITE_TOKEN + X-Actor-User-Id(Casper 代行)=合意記録と同じ。記録者(posted_by)は実在・有効な利用者のみ。
 名義(from_label)は自由記述で利用者行は作らぬ(殿命 12/18: 記録者=人・名義だけ Casper)。
閲覧: 殿の裁定2(当事者・記録者・案件 PM 以上)。合意記録と同じ仕組み(CONSENSUS_VIEW_PARTIES_ONLY=既定 on・外す時だけ 0/false/off/no・
 外せば VIEW_MEMBERSHIP_ENFORCE の段)で、読取の道(Casper の機械の読取を含む)も合意記録と同じ。
"""
import hashlib
import json as _json
import logging
import os
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import models, schemas, security
from .. import cut_status as _cut_status
from ..database import get_db
from ..timezone import now_jst_naive
from . import consensus as _c
from .. import project_post_files as _pf

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/project-posts", tags=["project-posts"])

KIND_COMMENT = "comment"   # 既定: 人の自由な投稿
KIND_FB = "fb"             # shot に紐付かぬ FB(1 FB=1 カード)


class ProjectPostCreate(BaseModel):
    project_id: int
    body: str = Field(..., min_length=1, max_length=20000)
    title: Optional[str] = Field(None, max_length=120, description="題・要旨(任意・120字まで)。URL・メンションは不可。社外の氏名は書かない(cmd_820 (b))")
    task_id: Optional[int] = None
    shot_id: Optional[int] = None
    parent_id: Optional[int] = None
    kind: Optional[str] = Field(KIND_COMMENT, max_length=50)
    from_label: Optional[str] = Field(None, max_length=100)
    to_user_id: Optional[int] = None
    source: Optional[str] = Field("manual", max_length=50)
    client_request_id: Optional[str] = Field(None, max_length=255)
    source_ref: Optional[str] = Field(None, max_length=255)
    # kind=fb 向け(全て任意)
    client_fb_ref: Optional[str] = Field(None, max_length=255)
    reference_url: Optional[str] = None
    video_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    attachments: Optional[List[str]] = Field(None, max_length=50)
    received_at: Optional[datetime] = None


class ProjectPostOut(BaseModel):
    id: int
    project_id: int
    task_id: Optional[int] = None
    shot_id: Optional[int] = None
    parent_id: Optional[int] = None
    kind: str
    body: str
    title: Optional[str] = None
    from_label: Optional[str] = None
    posted_by: int
    to_user_id: Optional[int] = None
    source: Optional[str] = None
    client_request_id: Optional[str] = None
    source_ref: Optional[str] = None
    client_fb_ref: Optional[str] = None
    reference_url: Optional[str] = None
    video_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    attachments: Optional[str] = None   # JSON 文字列(Retake と同じ形)
    received_at: Optional[datetime] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    files: Optional[List[dict]] = None   # cmd_820 (c): 旗 PROJECT_POST_FILES_ENABLED が on の時だけ載る(off=None=今の応答と同じ)

    class Config:
        from_attributes = True


def _check_url(v: Optional[str], label: str) -> Optional[str]:
    try:
        return schemas._check_card_url(v)
    except ValueError as e:
        raise _c._unprocessable(f"{label}: {e}")


def _clean_title(v: Optional[str]) -> Optional[str]:
    """題の検査: 前後空白除去・改行は半角空白・空は None・URL/メンション(http / @)は 422(混入防止)。"""
    if v is None:
        return None
    t = " ".join(v.replace("\r", " ").replace("\n", " ").split()).strip()
    if not t:
        return None
    if len(t) > 120:
        raise _c._unprocessable("title は 120 文字までです")
    if "http" in t.lower() or "@" in t:
        raise _c._unprocessable("title に URL・メンションは入れられません(社外の氏名も書かないでください)")
    return t


# ---- 閲覧の絞り(殿の裁定2・合意記録と同じ段) -------------------------------------------------------------------
def _visible_clause(db: Session, user: models.User):
    """閲覧の SQL 条件。絞らぬ時(絞りが両方 off・admin・識別不要の機械の道)は None。
    parties(既定): 自分が記録者/宛先の投稿 + 自分が PM・Lead 以上の案件の投稿。membership: 所属案件の投稿 + 自分の投稿/宛先。"""
    mode = _c._visibility_mode()
    if mode is None or user is None or user.role == "admin":
        return None
    M = models.ProjectPost
    own = or_(M.posted_by == user.id, M.to_user_id == user.id)
    ids = _c._pm_project_ids(db, user.id) if mode == "parties" else (_c._member_project_ids(db, user) or [])
    return or_(own, M.project_id.in_(ids)) if ids else own


def _can_view(db: Session, user: models.User, post) -> bool:
    clause = _visible_clause(db, user)
    if clause is None:
        return True
    return db.query(models.ProjectPost.id).filter(models.ProjectPost.id == post.id, clause).first() is not None


def _fingerprint(p) -> tuple:
    """冪等の「中身が同じ」: 案件・task・shot・親・種別・本文・名義・宛先(状態を持たぬ表ゆえ全部比べる)。"""
    return (p["project_id"], p["task_id"], p["shot_id"], p["parent_id"], p["kind"], (p["body"] or "").strip(),
            p["from_label"], p["to_user_id"], p.get("title") or None)


def _row_fp(r) -> tuple:
    return _fingerprint(dict(project_id=r.project_id, task_id=r.task_id, shot_id=r.shot_id, parent_id=r.parent_id,
                             kind=r.kind, body=r.body, from_label=r.from_label, to_user_id=r.to_user_id, title=r.title))


@router.post("", response_model=ProjectPostOut, status_code=status.HTTP_201_CREATED)
async def create_post(
    body: ProjectPostCreate,
    response: Response,
    db: Session = Depends(get_db),
    actor: _c._Actor = Depends(_c.get_consensus_actor),
):
    text = _c._clean(body.body)
    if not text:
        raise _c._unprocessable("body(本文)が必要です")
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    _c._require_active_user(db, body.to_user_id, "to_user_id")
    kind = _c._clean_kind(body.kind) or KIND_COMMENT
    from_label = _c._clean(body.from_label)
    source = _c._clean(body.source) or "manual"
    crid = _c._clean(body.client_request_id)
    if body.client_request_id is not None and not crid:
        raise _c._unprocessable("client_request_id が空です")
    title = _clean_title(body.title)
    reference_url = _check_url(body.reference_url, "reference_url")
    video_url = _check_url(body.video_url, "video_url")
    thumbnail_url = _check_url(body.thumbnail_url, "thumbnail_url")
    if body.attachments and any(len(a) > 1024 for a in body.attachments):
        raise _c._unprocessable("attachments は参照(パス)のみ受け付けます。本体は送らないでください(1件1024文字まで)")

    # 先方FBの登録は Retake と同じ役(admin または先方FB登録役)のみ。名乗りでなく記録者として検める。
    if source == "client_fb":
        au = db.query(models.User).filter(models.User.id == actor.user_id).first()
        if au is None or (au.role != "admin" and not au.can_register_client_fb):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="先方FBの登録は先方FB登録役(権を付与された利用者または管理者)のみ可能です")

    # 案件・task・shot・親の実在と所属(案件をまたぐ紐づけを拒む)
    if db.query(models.Project.id).filter(models.Project.id == body.project_id).first() is None:
        raise _c._unprocessable("project_id に該当する案件が存在しません")
    if body.task_id is not None:
        t = db.query(models.Task).filter(models.Task.id == body.task_id).first()
        if t is None:
            raise _c._unprocessable("task_id に該当するタスクが存在しません")
        if t.project_id != body.project_id:
            raise _c._unprocessable("task_id の案件と project_id が一致しません")
    if body.shot_id is not None:
        sh = db.query(models.Shot).filter(models.Shot.id == body.shot_id).first()
        if sh is None:
            raise _c._unprocessable("shot_id に該当するカットが存在しません")
        if sh.project_id != body.project_id:
            raise _c._unprocessable("shot_id の案件と project_id が一致しません")
    if body.parent_id is not None:
        par = db.query(models.ProjectPost).filter(models.ProjectPost.id == body.parent_id).first()
        if par is None:
            raise _c._unprocessable("parent_id に該当する投稿が存在しません")
        if par.project_id != body.project_id:
            raise _c._unprocessable("parent_id の案件と project_id が一致しません")

    new_fp = _fingerprint(dict(project_id=body.project_id, task_id=body.task_id, shot_id=body.shot_id, parent_id=body.parent_id,
                               kind=kind, body=text, from_label=from_label, to_user_id=body.to_user_id, title=title))

    def _existing():
        ex = db.query(models.ProjectPost).filter_by(source=source, client_request_id=crid).first()
        if ex is None:
            return None
        if _row_fp(ex) != new_fp:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="同じ client_request_id で中身の異なる投稿が既に登録されています")
        response.status_code = status.HTTP_200_OK
        return ex

    if crid:
        ex = _existing()
        if ex is not None:
            return ex

    now = now_jst_naive()
    received_at = body.received_at
    if received_at is not None and received_at.tzinfo is not None:
        from ..timezone import JST
        received_at = received_at.astimezone(JST).replace(tzinfo=None)
    post = models.ProjectPost(
        project_id=body.project_id, task_id=body.task_id, shot_id=body.shot_id, parent_id=body.parent_id,
        kind=kind, body=text, title=title, from_label=from_label, posted_by=actor.user_id, to_user_id=body.to_user_id,
        source=source, client_request_id=crid, source_ref=_c._clean(body.source_ref),
        client_fb_ref=_c._clean(body.client_fb_ref), reference_url=reference_url, video_url=video_url, thumbnail_url=thumbnail_url,
        attachments=_json.dumps(body.attachments, ensure_ascii=False) if body.attachments else None,
        received_at=received_at or (now if kind == KIND_FB else None), created_at=now, updated_at=now,
    )
    if kind == KIND_FB:
        _cut_status.auto_worker_ball(post, actor.user_id, now, body.project_id)   # cmd_823: 書込の旗が其の案件で on の時のみ球=作業側
    db.add(post)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if crid:
            ex = _existing()
            if ex is not None:
                return ex
        raise
    db.refresh(post)
    _after_create(db, post)
    _attach_files_info(db, [post])
    return post


@router.get("", response_model=List[ProjectPostOut])
async def list_posts(
    project_id: Optional[int] = None,
    task_id: Optional[int] = None,
    shot_id: Optional[int] = None,
    parent_id: Optional[int] = None,
    kind: Optional[str] = None,
    posted_by: Optional[int] = None,
    client_fb_ref: Optional[str] = None,
    since: Optional[datetime] = Query(None, description="この時刻以後に書かれた投稿"),
    until: Optional[datetime] = Query(None, description="この時刻より前に書かれた投稿"),
    order: str = Query("desc", pattern="^(asc|desc)$", description="desc=新しい順(既定)/asc=古い順"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    after_id: Optional[int] = Query(None, description="この id より後の投稿のみ(既読位置の続きを 1 呼びで取る用。order=asc と併用)"),
    fields: str = Query("basic", pattern="^(basic|extended)$", description="basic(既定・従来の欄のみ)|extended(cmd_822: ball/ball_label/ball_by/ball_at/awaiting_reply を足す)"),
    check_attachments: int = Query(0, ge=0, le=1, description="cmd_822 ②: 1=attachments_check(と本体の files[].present)を足す(旗 ATTACHMENT_FS_CHECK_ENABLED が on の時のみ検べる・limit は 50 に切詰め)"),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_c._consensus_reader),
):
    _c._check_named_project(db, current_user, project_id)
    M = models.ProjectPost
    q = db.query(M)
    clause = _visible_clause(db, current_user)
    if clause is not None:
        q = q.filter(clause)
    if project_id is not None:
        q = q.filter(M.project_id == project_id)
    if task_id is not None:
        q = q.filter(M.task_id == task_id)
    if shot_id is not None:
        q = q.filter(M.shot_id == shot_id)
    if parent_id is not None:
        q = q.filter(M.parent_id == parent_id)
    if kind:
        q = q.filter(M.kind == kind.strip().lower())
    if posted_by is not None:
        q = q.filter(M.posted_by == posted_by)
    if client_fb_ref:
        q = q.filter(M.client_fb_ref == client_fb_ref)
    if after_id is not None:
        q = q.filter(M.id > after_id)
    if since is not None:
        q = q.filter(M.created_at >= since)
    if until is not None:
        q = q.filter(M.created_at < until)
    q = q.order_by(M.created_at.asc(), M.id.asc()) if order == "asc" else q.order_by(M.created_at.desc(), M.id.desc())
    limit_applied = False
    if check_attachments == 1 and limit > 50:
        limit, limit_applied = 50, True
    rows = q.offset(offset).limit(limit).all()
    _attach_files_info(db, rows)
    if fields == "extended" or check_attachments == 1:
        return _cmd822_extended_response(rows, fields == "extended", check_attachments == 1, limit_applied)
    return rows


# ---- cmd_820 (c): 起票時の通知/webhook(旗別々・既定 off・201 の時だけ・失敗しても起票は成功) -------------------------------------
def _env_on(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "on", "yes")


def _post_recipients(db: Session, post) -> List[int]:
    """この投稿を閲覧の絞りの下で見てよい利用者 id(起票者・無効な利用者・admin を除く)。
    parties(既定): 記録者・宛先 + 案件の PM 以上 / membership・絞り無し: 案件の所属者(score_user_roles の行 + 案件の task の担当)。"""
    mode = _c._visibility_mode()
    ids = set()
    if mode == "parties":
        ids.add(post.posted_by)
        if post.to_user_id:
            ids.add(post.to_user_id)
        for uid, role in db.query(models.ScoreUserRole.user_id, models.ScoreUserRole.role).filter(models.ScoreUserRole.project_id == post.project_id).all():
            if _c.status_transitions._rank_meets_requirement(role, "pm_or_above"):
                ids.add(uid)
    else:
        ids |= {r[0] for r in db.query(models.ScoreUserRole.user_id).filter(models.ScoreUserRole.project_id == post.project_id).all()}
        ids |= {r[0] for r in db.query(models.Task.assigned_to).filter(models.Task.project_id == post.project_id, models.Task.assigned_to.isnot(None)).distinct().all()}
        ids.add(post.posted_by)
        if post.to_user_id:
            ids.add(post.to_user_id)
    ids.discard(post.posted_by)
    if not ids:
        return []
    ok = db.query(models.User.id).filter(models.User.id.in_(sorted(ids)), models.User.is_active == True, models.User.role != "admin").all()  # noqa: E712
    return sorted(r[0] for r in ok)


def _after_create(db: Session, post) -> None:
    """201(新規作成)の commit 直後だけ呼ぶ。冪等の再送(200)では呼ばれぬ=二重通知なし。例外は呼び手へ伝えぬ。
    旗: PROJECT_POST_NOTIFY(アプリ内通知)・PROJECT_POST_WEBHOOK(外へ)。本文・題・名義・URL・添付は一切載せぬ(ID 類のみ)。"""
    try:
        notify, hook = _env_on("PROJECT_POST_NOTIFY"), _env_on("PROJECT_POST_WEBHOOK")
        if not (notify or hook):
            return
        rcpt = _post_recipients(db, post)
        if notify and rcpt:
            for r in rcpt:
                db.add(models.Notification(recipient_id=r, type="project_post", title="案件に新しい投稿", body=f"種別={post.kind}",
                                           meta={"post_id": post.id, "project_id": post.project_id, "task_id": post.task_id, "shot_id": post.shot_id},
                                           project_id=post.project_id, is_read=False, created_at=now_jst_naive()))
            db.commit()
        if hook:
            from ..utils.webhook_sender import send_webhook_in_thread
            send_webhook_in_thread("project_post.created", {
                "post_id": post.id, "project_id": post.project_id, "task_id": post.task_id, "shot_id": post.shot_id,
                "parent_id": post.parent_id, "kind": post.kind, "source": post.source, "posted_by": post.posted_by,
                "to_user_id": post.to_user_id, "recipients": rcpt, "created_at": post.created_at.isoformat() if post.created_at else None,
            })
    except Exception:
        logger.exception("project_post after_create failed (起票は成功のまま)")
        try:
            db.rollback()
        except Exception:
            pass


def _cmd822_extend_posts(posts, extended: bool, check: bool):
    """cmd_822(F1=㉚): 新しい欄は fields=extended / check_attachments=1 の時のみ。既定の応答は不変。
    ②: 参照の在否は index と state のみ。820 の本体は files[].present(realpath/stat は待ち時間の内側=check_stored_files)。"""
    from .. import attachment_check as _ac
    from .. import cut_status as _cs
    from fastapi.encoders import jsonable_encoder
    budget = None
    meta = {}
    if check:
        if _ac.enabled():
            budget = _ac.Budget()
        else:
            meta["attachments_check_status"] = "disabled"
    out = []
    for p in posts:
        d = jsonable_encoder(ProjectPostOut.from_orm(p))
        if extended:
            d.update(_cs.card_fields_post(p))
        if check:
            d["attachments_check"] = _ac.check_card_attachments(p.attachments, budget) if budget is not None else None
            if budget is not None and d.get("files"):
                paths = []
                for f in d["files"]:
                    try:
                        paths.append(str(_pf.stored_path(p.project_id, p.id, (getattr(p, "_stored_names", {}) or {})[f["id"]])))
                    except Exception:
                        paths.append("")
                states = _ac.check_stored_files([x for x in paths if x], budget)
                it = iter(states)
                for f, pth in zip(d["files"], paths):
                    st = next(it) if pth else "unchecked"
                    f["present"] = True if st == "present" else (False if st == "absent" else None)
        out.append(d)
    if budget is not None:
        meta["attachments_check_status"] = budget.status
    return out, meta


def _cmd822_extended_response(posts, extended: bool, check: bool, limit_applied: bool = False):
    from fastapi.encoders import jsonable_encoder
    from fastapi.responses import JSONResponse
    items, meta = _cmd822_extend_posts(posts, extended, check)
    if limit_applied:
        meta["attachments_check_limit_applied"] = True
    if meta:
        return JSONResponse(content=jsonable_encoder({"items": items, **meta}))
    return JSONResponse(content=jsonable_encoder(items))


def _attach_files_info(db: Session, posts) -> None:
    """旗 on の時だけ、各投稿に files(id・name・content_type・size_bytes)を載せる。off は何もせぬ(応答は今と同じ)。"""
    if not _pf.enabled() or not posts:
        return
    ids = [p.id for p in posts]
    by = {}
    stored = {}
    for f in db.query(models.ProjectPostFile).filter(models.ProjectPostFile.post_id.in_(ids)).order_by(models.ProjectPostFile.id.asc()).all():
        by.setdefault(f.post_id, []).append({"id": f.id, "name": f.original_name, "content_type": f.content_type, "size_bytes": f.size_bytes})
        stored.setdefault(f.post_id, {})[f.id] = f.stored_name
    for p in posts:
        p.files = by.get(p.id, [])
        p._stored_names = stored.get(p.id, {})   # cmd_822 ②: 在否の検査用(応答には出さぬ)


# ---- cmd_820 (c): 人ごと・案件ごとの既読位置(本人の分のみ・JWT のみ・Casper 経路は不可) -----------------------------------------
async def _self_user(token: str = Depends(security.oauth2_scheme), db: Session = Depends(get_db)) -> models.User:
    """本人(JWT)のみ。X-Actor-User-Id による admin 代行も効かせぬ(他人の既読位置を指す手段を作らぬ)。"""
    return await security.verify_token(token, db, None)


class ReadPositionPut(BaseModel):
    project_id: int
    last_read_post_id: Optional[int] = Field(None, ge=0)
    up_to: Optional[str] = Field(None, description="'latest' で自分に見える最新の投稿まで進める")


def _unread_count(db: Session, user: models.User, project_id: int, last: int) -> int:
    M = models.ProjectPost
    q = db.query(func.count(M.id)).filter(M.project_id == project_id, M.id > last, M.posted_by != user.id)
    clause = _visible_clause(db, user)
    if clause is not None:
        q = q.filter(clause)
    return q.scalar() or 0


def _read_row(db: Session, user_id: int, project_id: int):
    return db.query(models.ProjectPostRead).filter_by(user_id=user_id, project_id=project_id).first()


def _read_out(db, user, project_id, row):
    last = row.last_read_post_id if row else 0
    return {"project_id": project_id, "last_read_post_id": last, "last_read_at": row.last_read_at if row else None,
            "unread_count": _unread_count(db, user, project_id, last)}


def _project_for_read(db: Session, user: models.User, project_id: int):
    if db.query(models.Project.id).filter(models.Project.id == project_id).first() is None:
        raise HTTPException(status_code=404, detail="Project not found")
    _c._check_named_project(db, user, project_id)


@router.get("/read-position")
async def get_read_position(project_id: int, db: Session = Depends(get_db), user: models.User = Depends(_self_user)):
    _project_for_read(db, user, project_id)
    return _read_out(db, user, project_id, _read_row(db, user.id, project_id))


@router.put("/read-position")
async def put_read_position(body: ReadPositionPut, db: Session = Depends(get_db), user: models.User = Depends(_self_user)):
    _project_for_read(db, user, body.project_id)
    M = models.ProjectPost
    if (body.up_to is None) == (body.last_read_post_id is None):
        raise _c._unprocessable("last_read_post_id か up_to='latest' のどちらか一方を指定してください")
    if body.up_to is not None:
        if body.up_to != "latest":
            raise _c._unprocessable("up_to は 'latest' のみ")
        q = db.query(func.max(M.id)).filter(M.project_id == body.project_id)
        clause = _visible_clause(db, user)
        if clause is not None:
            q = q.filter(clause)
        target = q.scalar() or 0
    else:
        target = body.last_read_post_id
        if target > 0:
            q = db.query(M.id).filter(M.id == target, M.project_id == body.project_id)   # 他案件の id・無い id は 422
            clause = _visible_clause(db, user)
            if clause is not None:
                q = q.filter(clause)   # 見えぬ投稿の id で存在を探らせぬ(無い id と同じ 422)
            if q.first() is None:
                raise _c._unprocessable("last_read_post_id に該当する(見える)投稿がこの案件にありません")
    for _ in range(2):
        row = _read_row(db, user.id, body.project_id)
        now = now_jst_naive()
        if row is None:
            row = models.ProjectPostRead(user_id=user.id, project_id=body.project_id, last_read_post_id=target, last_read_at=now)
            db.add(row)
        elif target > row.last_read_post_id:        # 前へだけ進める(古い端末の巻き戻しを防ぐ)
            row.last_read_post_id, row.last_read_at, row.updated_at = target, now, now
        try:
            db.commit()
            break
        except IntegrityError:                       # 同時 PUT の一意競合 → 読み直して max を取り直す
            db.rollback()
    row = _read_row(db, user.id, body.project_id)
    return _read_out(db, user, body.project_id, row)


@router.get("/{post_id}", response_model=ProjectPostOut)
async def get_post(
    post_id: int,
    fields: str = Query("basic", pattern="^(basic|extended)$", description="basic(既定)|extended(cmd_822: ball 系の欄を足す)"),
    check_attachments: int = Query(0, ge=0, le=1, description="cmd_822 ②: 1=attachments_check と files[].present を足す(旗 on の時のみ検べる)"),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_c._consensus_reader),
):
    post = db.query(models.ProjectPost).filter(models.ProjectPost.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=404, detail="投稿が見つかりません")
    if not _can_view(db, current_user, post):
        raise HTTPException(status_code=403, detail="この投稿の閲覧権がありません(当事者・記録者・案件の PM 以上のみ)")
    _attach_files_info(db, [post])
    if fields == "extended" or check_attachments == 1:
        from fastapi.encoders import jsonable_encoder
        from fastapi.responses import JSONResponse
        items, meta = _cmd822_extend_posts([post], fields == "extended", check_attachments == 1)
        return JSONResponse(content=jsonable_encoder({**items[0], **meta}))
    return post


# ---- cmd_820 (c)/§12: 添付の本体(旗 PROJECT_POST_FILES_ENABLED・既定 off=口は 404=今の挙動)--------------------------------------
def _files_gate():
    if not _pf.enabled():
        raise HTTPException(status_code=404, detail="Not Found")   # 旗 off の間は口の存在を出さぬ


def _post_or_404(db: Session, post_id: int):
    post = db.query(models.ProjectPost).filter(models.ProjectPost.id == post_id).first()
    if post is None:
        raise HTTPException(status_code=404, detail="投稿が見つかりません")
    return post


def _may_manage_files(db: Session, actor: "_c._Actor", post) -> bool:
    """足す・消す人: 記録者本人・案件 PM 以上・admin(Casper 経路も名乗った人で見る)。"""
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not u.is_active:
        return False
    return u.role == "admin" or u.id == post.posted_by or _c._is_pm_or_above(db, u.id, post.project_id)


def _file_out(f) -> dict:
    return {"id": f.id, "name": f.original_name, "content_type": f.content_type, "size_bytes": f.size_bytes}


@router.post("/{post_id}/files", status_code=status.HTTP_201_CREATED)
async def upload_post_file(post_id: int, response: Response, file: UploadFile = File(...), db: Session = Depends(get_db),
                           actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    _files_gate()
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    post = _post_or_404(db, post_id)
    if not _may_manage_files(db, actor, post):
        raise HTTPException(status_code=403, detail="添付を足せるのは投稿の記録者・案件の PM 以上・管理者のみです")
    me = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if not _can_view(db, me, post):
        raise HTTPException(status_code=403, detail="この投稿の閲覧権がありません")
    orig = _pf.clean_original_name(file.filename)
    ext = _pf.ext_of(orig)
    if ext not in _pf.ALLOWED:
        raise _c._unprocessable(f"この種類のファイルは受け付けません(許可: {', '.join(sorted(_pf.ALLOWED))})")
    ctype = _pf.ALLOWED[ext][0]
    F = models.ProjectPostFile
    if db.query(func.count(F.id)).filter(F.post_id == post.id).scalar() >= _pf.MAX_FILES_PER_POST:
        raise _c._unprocessable(f"1 投稿あたりの添付は {_pf.MAX_FILES_PER_POST} 件までです")
    used = db.query(func.coalesce(func.sum(F.size_bytes), 0)).scalar() or 0

    stored = _pf.new_stored_name()
    final = _pf.stored_path(post.project_id, post.id, stored)
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp = final.with_name(stored + ".part")
    limit, h, size, head = _pf.max_bytes(), hashlib.sha256(), 0, b""
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = await file.read(1024 * 1024)
                if not chunk:
                    break
                if not head:
                    head = chunk[:64]
                size += len(chunk)
                if size > limit:                      # 読みながら数える(Content-Length を当てにせず分割転送でも効く)
                    raise _c._unprocessable(f"ファイルが大きすぎます(上限 {limit} バイト)")
                if used + size > _pf.total_max_bytes():
                    raise _c._unprocessable("添付の総量の上限に達しています")
                h.update(chunk)
                out.write(chunk)
        if size == 0:
            raise _c._unprocessable("空のファイルは受け付けません")
        if not _pf.sniff_ok(ext, head):
            raise _c._unprocessable("拡張子と中身が一致しません")
        digest = h.hexdigest()
        dup = db.query(F).filter(F.post_id == post.id, F.sha256 == digest).first()
        if dup is not None:                           # 同一投稿・同一内容は重複として既存を返す
            tmp.unlink(missing_ok=True)
            response.status_code = status.HTTP_200_OK
            return _file_out(dup)
        os.replace(tmp, final)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)               # 自分が作った一時ファイルだけ消す
        except OSError:
            pass
        raise
    row = F(post_id=post.id, project_id=post.project_id, stored_name=stored, original_name=orig, content_type=ctype,
            size_bytes=size, sha256=digest, created_by=actor.user_id, created_at=now_jst_naive())
    db.add(row)
    try:
        db.commit()
    except Exception:
        db.rollback()
        final.unlink(missing_ok=True)
        raise
    db.refresh(row)
    return _file_out(row)


def _serve(f) -> "FileResponse":
    from fastapi.responses import FileResponse
    path = _pf.stored_path(f.project_id, f.post_id, f.stored_name)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="ファイルの実体がありません")
    inline = _pf.ALLOWED.get(_pf.ext_of(f.original_name or ""), (None, False))[1]
    return FileResponse(path, media_type=f.content_type or "application/octet-stream", filename=f.original_name or "file",
                        content_disposition_type="inline" if inline else "attachment",
                        headers={"X-Content-Type-Options": "nosniff"})


def _file_or_404(db: Session, post_id: int, file_id: int):
    f = db.query(models.ProjectPostFile).filter(models.ProjectPostFile.id == file_id, models.ProjectPostFile.post_id == post_id).first()
    if f is None:
        raise HTTPException(status_code=404, detail="ファイルが見つかりません")
    return f


@router.get("/{post_id}/files/{file_id}")
async def get_post_file(post_id: int, file_id: int, db: Session = Depends(get_db),
                        current_user: Optional[models.User] = Depends(_c._consensus_reader)):
    _files_gate()
    post = _post_or_404(db, post_id)
    if not _can_view(db, current_user, post):
        raise HTTPException(status_code=403, detail="この投稿の閲覧権がありません(当事者・記録者・案件の PM 以上のみ)")
    return _serve(_file_or_404(db, post_id, file_id))


@router.delete("/{post_id}/files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_post_file(post_id: int, file_id: int, db: Session = Depends(get_db), actor: "_c._Actor" = Depends(_c.get_consensus_actor)):
    _files_gate()
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    post = _post_or_404(db, post_id)
    if not _may_manage_files(db, actor, post):
        raise HTTPException(status_code=403, detail="添付を消せるのは投稿の記録者・案件の PM 以上・管理者のみです")
    f = _file_or_404(db, post_id, file_id)
    path = _pf.stored_path(f.project_id, f.post_id, f.stored_name)
    db.delete(f)
    db.commit()
    path.unlink(missing_ok=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{post_id}/files/{file_id}/url")
async def sign_post_file_url(post_id: int, file_id: int, db: Session = Depends(get_db),
                             current_user: Optional[models.User] = Depends(_c._consensus_reader)):
    """画面の <video>/<img src> 用の短寿命の署名つき URL(認証ヘッダーを付けられぬ要素向け)。閲覧の絞りを通した者だけが得られる。
    PROJECT_POST_FILE_SIGN_KEY 未設定なら 404=安全側。"""
    _files_gate()
    if _pf.sign_key() is None:
        raise HTTPException(status_code=404, detail="Not Found")
    post = _post_or_404(db, post_id)
    if not _can_view(db, current_user, post):
        raise HTTPException(status_code=403, detail="この投稿の閲覧権がありません(当事者・記録者・案件の PM 以上のみ)")
    _file_or_404(db, post_id, file_id)
    import time
    exp = int(time.time()) + _pf.url_ttl()
    return {"url": f"/api/project-posts/{post_id}/files/{file_id}/raw?exp={exp}&sig={_pf.make_sig(file_id, exp)}", "expires_at": exp}


@router.get("/{post_id}/files/{file_id}/raw")
async def get_post_file_raw(post_id: int, file_id: int, exp: int, sig: str, db: Session = Depends(get_db)):
    _files_gate()
    if not _pf.verify_sig(file_id, exp, sig):
        raise HTTPException(status_code=403, detail="URL の期限切れまたは署名が不正です")
    return _serve(_file_or_404(db, post_id, file_id))
