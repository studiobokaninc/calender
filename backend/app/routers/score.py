from fastapi import APIRouter, Depends, HTTPException, Header, status, Form, UploadFile, File, Body, Query, Response
from sqlalchemy.orm import Session, selectinload
from sqlalchemy import or_, and_, func, text
from typing import List, Optional
from .. import models, schemas, database, security, status_transitions, retake_lifecycle
from .. import cut_status as _cut_status
from ..crud import tasks as crud_tasks
from ..crud.tasks import _resolve_dm_thread_id, _resolve_task_dm_thread_id, _recalc_shot_status, _enforce_status_transition
from ..database import get_db
from ..security import get_current_user
from datetime import datetime
from ..timezone import now_jst_naive, JST
from ..services.audit_service import record_event
from sqlalchemy.exc import IntegrityError
import hashlib
import re
import base64
import uuid
import os
import shutil
import json as _json
from pathlib import Path
import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["score"])

# --- Helpers ---

def _get_pm_director_project_ids(db: Session, actor_id: int) -> List[int]:
    """
    ある actor が PM / Director / Lead として設定されているプロジェクトID を返す。
    score_user_roles テーブルで role が 'pm' / 'director' / 'lead' のエントリを検索する
    (lead は 2026-12-10 の要望でディレクターと同権限)。

    注意: 以前は User.role in ('pm', 'admin') の場合に全 online プロジェクトを返す
    ショートカットが存在したが、以下の副作用があったため廃止した:
      - admin ユーザーの /api/me/tasks に、割当のない他人のタスクが混入する
      - admin ユーザーの /api/me/projects に、role assignment のないプロジェクトが混入する
    ロールごとの見え方は score_user_roles テーブルを唯一の真実源として扱う。
    """
    roles = db.query(models.ScoreUserRole).filter(
        models.ScoreUserRole.user_id == actor_id,
        # 2026-12-10: lead はディレクターと同権限のため、プロジェクト全体の可視範囲にも含める
        models.ScoreUserRole.role.in_(['pm', 'director', 'lead'])
    ).all()
    return [r.project_id for r in roles]

def _env_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "on", "yes")


def _reject_silent_actor_header(current_user: models.User, x_actor_user_id: Optional[int]) -> None:
    """cmd_815 R13: admin でない本人が、自分以外の id を X-Actor-User-Id で名乗ったら黙って捨てず 403+理由で拒む。
    環境変数 ACTOR_HEADER_STRICT=1 の時のみ(既定 off=従前どおり黙って自分の id を使う)。
    CLI バイパス経路は current_user が既に名乗った本人ゆえ一致して通る。"""
    if not _env_on("ACTOR_HEADER_STRICT"):
        return
    if current_user.role != 'admin' and x_actor_user_id and x_actor_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="X-Actor-User-Id で別の利用者を名乗れるのは管理者のみです(自分の id と異なるヘッダは受け付けません)",
        )


# ACTOR relay 専用ロガー(名前固定)。本番は root=WARNING(main.py の basicConfig)ゆえ、
# 通常の logger.info では app.log に残らぬ。このロガーだけ INFO を当て、propagate で root のハンドラ
# (app.log / stderr)へ届ける(ハンドラ側に水準は無いので INFO 行がそのまま出る)。root の水準・他の INFO は不変。
ACTOR_RELAY_LOGGER_NAME = "calender.actor_relay"
actor_relay_logger = logging.getLogger(ACTOR_RELAY_LOGGER_NAME)
actor_relay_logger.setLevel(logging.INFO)


def _log_actor_relay(principal_id, actor_id) -> None:
    """管理者の代理操作(X-Actor-User-Id)の記録。ID のみ・トークン等の秘密は出さぬ。"""
    actor_relay_logger.info(
        "ACTOR relay: principal admin user_id=%s acting as actor_id=%s",
        principal_id, actor_id,
    )


def get_actor_user_id(
    x_actor_user_id: Optional[int] = Header(None),
    current_user: models.User = Depends(get_current_user)
) -> int:
    """
    ヘッダーから実操作者のIDを取得します。
    管理者のみ X-Actor-User-Id ヘッダーで任意のユーザーIDを指定できます。
    一般ユーザーがヘッダーを指定した場合は、自分自身のIDを使用します。
    bypass経路: security.py で X-Actor-User-Id のユーザーが直接 current_user として渡るため、
    bypass判定ロジック不要。
    """
    if current_user.role == 'admin':
        if x_actor_user_id:
            _log_actor_relay(current_user.id, x_actor_user_id)
            return x_actor_user_id
        return current_user.id
    _reject_silent_actor_header(current_user, x_actor_user_id)
    return current_user.id


async def get_actor_id_for_write_eps(
    authorization: Optional[str] = Header(None),
    x_actor_user_id: Optional[int] = Header(None),
    db: Session = Depends(get_db),
) -> int:
    """
    POST /api/assets と POST /api/reference_materials 専用の二経路 dep。
    CASPER_WRITE_TOKEN 経路: X-Actor-User-Id 必須 → actor_id を返す。
    JWT 経路: get_current_user() 経由の通常認証 → actor_id を返す（既存JWT経路非破壊）。
    """
    casper_token = os.getenv("CASPER_WRITE_TOKEN")
    bearer = None
    if authorization and authorization.startswith("Bearer "):
        bearer = authorization.split("Bearer ", 1)[1].strip()

    if casper_token and bearer == casper_token:
        if not x_actor_user_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="X-Actor-User-Id ヘッダーは CASPER_WRITE_TOKEN 使用時に必須です。"
            )
        logger.info("CASPER_WRITE relay: actor_id=%s", x_actor_user_id)
        return x_actor_user_id

    # JWT path — call get_current_user directly with extracted bearer token
    current_user = await security.get_current_user(token=bearer or "", x_actor_user_id=x_actor_user_id, db=db)
    if current_user.role == 'admin':
        if x_actor_user_id:
            _log_actor_relay(current_user.id, x_actor_user_id)
            return x_actor_user_id
        return current_user.id
    _reject_silent_actor_header(current_user, x_actor_user_id)
    return current_user.id


# --- cmd_815 R21: 閲覧口の所属検査 ---
def _view_membership_enforced() -> bool:
    """環境変数 VIEW_MEMBERSHIP_ENFORCE=1 の時だけ、閲覧口が案件の所属を検める。既定 off=今の挙動(認証のみ)。"""
    return _env_on("VIEW_MEMBERSHIP_ENFORCE")


def _member_project_ids(db: Session, user: models.User) -> Optional[List[int]]:
    """利用者が所属する案件 id(score_user_roles に行が有る・または案件の task の担当)。admin は None(=全件)。"""
    if user.role == 'admin':
        return None
    ids = {r[0] for r in db.query(models.ScoreUserRole.project_id).filter(models.ScoreUserRole.user_id == user.id).all()}
    ids |= {r[0] for r in db.query(models.Task.project_id).filter(models.Task.assigned_to == user.id).distinct().all() if r[0] is not None}
    return sorted(ids)


def _require_project_member(db: Session, user: models.User, project_id: int) -> None:
    if not _view_membership_enforced():
        return
    ids = _member_project_ids(db, user)
    if ids is not None and project_id not in ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="この案件の閲覧権がありません(案件に所属していません)")


# --- Write APIs (18 endpoints) ---

def _retake_fingerprint(shot_id, task_id, overall_comment, rows) -> str:
    """冪等の「中身が同じ」判定: shot_id・task_id・overall_comment・timecodes(timecode,comment)の正規化ハッシュ"""
    norm = {
        "shot_id": shot_id,
        "task_id": task_id,
        "overall_comment": (overall_comment or "").strip(),
        "timecodes": sorted(((t or "").strip(), (c or "").strip()) for t, c in rows),
    }
    return hashlib.sha256(_json.dumps(norm, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


PAINT_ALLOWED_MIMES = ("image/png", "image/jpeg", "image/webp", "image/gif")


# cmd_815 R05: 既定の上限(復号後バイト)。Score 控えの実測最大 6,097,406 バイト(12/18 会議室)を収める 10 MiB。
# RETAKE_PAINT_MAX_BYTES で上書き、0 以下を明示すると無制限。
PAINT_DEFAULT_MAX_BYTES = 10 * 1024 * 1024


def _paint_max_bytes() -> Optional[int]:
    raw = os.getenv("RETAKE_PAINT_MAX_BYTES", "").strip()
    if not raw:
        return PAINT_DEFAULT_MAX_BYTES
    try:
        n = int(raw)
    except ValueError:
        return PAINT_DEFAULT_MAX_BYTES
    return n if n > 0 else None


def _omit_paint_enabled() -> bool:
    """cmd_815 R05: 一覧から paint 本体を外す(has_paint と取得口のみ)。環境変数 RETAKE_LIST_OMIT_PAINT_BODY=1 で有効・既定 off。"""
    return os.getenv("RETAKE_LIST_OMIT_PAINT_BODY", "").strip().lower() in ("1", "true", "on", "yes")


def _retakes_for_list(rows):
    """一覧の返り。フラグ on なら pydantic 化して timecodes[].paint_image を None にする(ORM は変えぬ=DB へ書かれぬ)。"""
    if not _omit_paint_enabled():
        return rows
    out = []
    for r in rows:
        m = schemas.Retake.model_validate(r)
        for tc in m.timecodes:
            tc.has_paint = bool(tc.paint_image) or tc.has_paint
            tc.paint_image = None
        out.append(m)
    return out


def _paint_strip_prefix(data: str) -> str:
    if data.startswith("data:") and "," in data[:200]:
        return data.split(",", 1)[1]
    return data


def _paint_decoded_size(data: str) -> int:
    """base64 本文の復号後バイト数の見積り(data URL 接頭辞は除く)"""
    b64 = _paint_strip_prefix(data).strip()
    pad = b64.count("=", max(0, len(b64) - 2))
    return max(0, (len(b64) * 3) // 4 - pad)


def _asset_version_normalize_enabled() -> bool:
    """cmd_815 R17: 版の表記ゆれ("1"=="v1")を同じ版として扱う。環境変数 ASSET_VERSION_NORMALIZE=1 で有効・既定 off(今の完全一致のまま)。"""
    return os.getenv("ASSET_VERSION_NORMALIZE", "").strip().lower() in ("1", "true", "on", "yes")


def _normalize_asset_version(v) -> str:
    """"v1"・"V01"・" 1 " → "1"。数字だけに直せぬ版(例 "final")は小文字・前後空白除去のみ。"""
    s = str(v if v is not None else "").strip().lower()
    m = re.match(r"^v?0*(\d+)$", s)
    return m.group(1) if m else s


def _client_fb_actor_check_enabled() -> bool:
    """cmd_824 R94: 先方FB登録を名乗られた本人の権で検める。環境変数 CLIENT_FB_ACTOR_CHECK=1 で有効・既定 off(今のまま)。"""
    return os.getenv("CLIENT_FB_ACTOR_CHECK", "").strip().lower() in ("1", "true", "on", "yes")


def _unprocessable(detail: str):
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=detail)


@router.post("/retakes", response_model=schemas.Retake, status_code=status.HTTP_201_CREATED)
def create_retake(
    retake_in: schemas.RetakeCreate,
    response: Response,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id),
    current_user: models.User = Depends(get_current_user),
    x_actor_user_id: Optional[int] = Header(None),
):
    source = retake_in.source or "internal_qc"

    # R19/R13: 先方FB登録口は admin または「先方FB登録役」の権(users.can_register_client_fb)を持つ者のみ。
    # 名乗り(ヘッダ)は使わず認証した本人の id に固定する。Score 道(internal_qc)には掛けぬ。
    if source == "client_fb":
        if _client_fb_actor_check_enabled():
            # cmd_824 R94(旗 CLIENT_FB_ACTOR_CHECK on の時のみ): 資格の主でなく名乗られた本人の権で検め、起票者を其の本人とする。
            # 名乗り=X-Actor-User-Id(admin のみ有効・get_actor_user_id が解決済)。admin が名乗り無しで呼べば本人不明ゆえ 403。
            # 非 admin 本人(自分の JWT・CLI バイパスで current_user が既に名乗った本人)は其の本人で検める。
            if current_user.role == "admin" and not x_actor_user_id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="先方FBの登録は登録する本人の名乗り(X-Actor-User-Id)が必要です")
            named = db.query(models.User).filter(models.User.id == actor_id).first()
            if named is None or not named.is_active:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="先方FBの登録は先方FB登録役(権を付与された利用者または管理者)のみ可能です")
            if named.role != "admin" and not named.can_register_client_fb:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="先方FBの登録は先方FB登録役(権を付与された利用者または管理者)のみ可能です")
            # actor_id は get_actor_user_id が返した名乗られた本人のまま(起票者=本人)
        else:
            if current_user.role != "admin" and not current_user.can_register_client_fb:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="先方FBの登録は先方FB登録役(権を付与された利用者または管理者)のみ可能です")
            actor_id = current_user.id

    # R13: 名乗った id が実在・有効でなければ 422+理由(Step A はリテイク受け口に限る)
    actor_user = db.query(models.User).filter(models.User.id == actor_id).first()
    if actor_user is None:
        raise _unprocessable("操作者の id が存在しません")
    if not actor_user.is_active:
        raise _unprocessable("操作者のアカウントが無効です")

    # R22/R35: shot_id が欠落または 0 で task_id が有る時、RETAKE_SHOT_FROM_TASK が on(既定)なら task の shot から補う
    # (案4。shot の無い task は補えず従前どおり 422・shot_id=0 の行を増やさぬ)。0/false/off/no で止めれば従前どおり shot 必須。
    if schemas._shot_from_task_enabled() and retake_in.task_id is not None and not retake_in.shot_id:
        _t = db.query(models.Task).filter(models.Task.id == retake_in.task_id).first()
        if _t is None:
            raise _unprocessable("task_id に該当するタスクが存在しません")
        if _t.shot_id is None:
            raise _unprocessable("この task には shot が無く、shot_id を補えません。shot の無い task への発令は受け付けておりません(shot に紐付かぬ FB は POST /api/project-posts に kind=fb で記録できます)")
        retake_in.shot_id = _t.shot_id

    # R04: shot の実在・task/asset の所属検査
    shot = db.query(models.Shot).filter(models.Shot.id == retake_in.shot_id).first()
    if shot is None:
        raise _unprocessable("shot_id に該当するカットが存在しません")
    task = None
    if retake_in.task_id is not None:
        task = db.query(models.Task).filter(models.Task.id == retake_in.task_id).first()
        if task is None:
            raise _unprocessable("task_id に該当するタスクが存在しません")
        # N3: task 側の shot が空なら通す(asset と同じ扱い)。空でなく食い違う時だけ拒む
        if task.shot_id is not None and task.shot_id != shot.id:
            raise _unprocessable("task_id が shot_id のカットに属していません")
    if retake_in.asset_id is not None:
        asset = db.query(models.Asset).filter(models.Asset.id == retake_in.asset_id).first()
        if asset is None:
            raise _unprocessable("asset_id に該当するアセットが存在しません")
        if asset.shot_id is not None and asset.shot_id != shot.id:
            raise _unprocessable("asset_id が shot_id のカットに属していません")
        if retake_in.task_id is not None and asset.task_id is not None and asset.task_id != retake_in.task_id:
            raise _unprocessable("asset_id が task_id のタスクに属していません")

    # R05: ペイント画像の MIME・上限を受け口で検査し、超えたら理由つきで拒む。
    # 上限は環境変数 RETAKE_PAINT_MAX_BYTES(未設定/0 以下 = 無制限。実測で数を決めるまで今の送り手を拒まぬ)。
    paint_max = _paint_max_bytes()
    for i, tc in enumerate(retake_in.timecodes):
        if not tc.paint_image:
            continue
        mime = (tc.paint_mime or "image/png").lower()
        if mime not in PAINT_ALLOWED_MIMES:
            raise _unprocessable(f"timecodes[{i}] の paint_mime は許可外です(許可: {', '.join(PAINT_ALLOWED_MIMES)})")
        if paint_max is not None:
            size = _paint_decoded_size(tc.paint_image)
            if size > paint_max:
                raise _unprocessable(f"timecodes[{i}] のペイント画像が上限を超えています(上限 {paint_max} バイト・実寸 約{size} バイト)")

    # R12: assigned_to は指定があればその id(実在・有効)、なければ task の担当者から補う
    assigned_to = retake_in.assigned_to
    if assigned_to is not None:
        assignee = db.query(models.User).filter(models.User.id == assigned_to).first()
        if assignee is None:
            raise _unprocessable("assigned_to のユーザーが存在しません")
        if not assignee.is_active:
            raise _unprocessable("assigned_to のアカウントが無効です")
    elif task is not None:
        assigned_to = task.assigned_to

    # introduced_by(伝えた人): 実在 id のみ・推して埋めぬ
    if retake_in.introduced_by is not None:
        if db.query(models.User.id).filter(models.User.id == retake_in.introduced_by).first() is None:
            raise _unprocessable("introduced_by のユーザーが存在しません")

    # R03: 冪等。同じ (source, client_request_id) で中身が同じなら 200 で既存行、違えば 409
    new_fp = _retake_fingerprint(
        shot.id, retake_in.task_id, retake_in.overall_comment,
        [(t.timecode, t.comment) for t in retake_in.timecodes],
    )

    def _existing_response():
        ex = db.query(models.Retake).filter(
            models.Retake.source == source,
            models.Retake.client_request_id == retake_in.client_request_id,
        ).first()
        if ex is None:
            return None
        ex_fp = _retake_fingerprint(
            ex.shot_id, ex.task_id, ex.overall_comment,
            [(t.timecode, t.comment) for t in ex.timecodes],
        )
        if ex_fp != new_fp:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="同じ client_request_id で中身の異なる発令が既に登録されています",
            )
        response.status_code = status.HTTP_200_OK
        return ex

    if retake_in.client_request_id is not None:
        ex = _existing_response()
        if ex is not None:
            retake_lifecycle.attach_derived(db, [ex])
            return ex

    now = now_jst_naive()
    received_at = retake_in.received_at or now
    if received_at.tzinfo is not None:
        received_at = received_at.astimezone(JST).replace(tzinfo=None)
    db_retake = models.Retake(
        shot_id=retake_in.shot_id,
        overall_comment=retake_in.overall_comment,
        priority=retake_in.priority,
        deadline=retake_in.deadline,
        assigned_to=assigned_to,
        created_by=actor_id,
        created_at=now,
        updated_at=now,  # cmd_809 R10: 作成時から埋める(既存行の遡及補填はせぬ)
        client_request_id=retake_in.client_request_id,
        source=source,
        client_fb_ref=retake_in.client_fb_ref,
        task_id=retake_in.task_id,
        task_missing_reason=retake_in.task_missing_reason,
        asset_id=retake_in.asset_id,
        asset_missing_reason=retake_in.asset_missing_reason,
        reference_url=retake_in.reference_url,
        attachments=_json.dumps(retake_in.attachments, ensure_ascii=False) if retake_in.attachments else None,
        received_at=received_at,
        thread_id=retake_in.thread_id,
        message_id=retake_in.message_id,
        introduced_by=retake_in.introduced_by,
        video_url=retake_in.video_url, thumbnail_url=retake_in.thumbnail_url,  # cmd_817 ⑦
        from_label=(retake_in.from_label or "").strip() or None,  # cmd_818 ③: 名義のみ(記録者 created_by は人のまま)
    )
    _cut_status.auto_worker_ball(db_retake, actor_id, now, shot.project_id)   # cmd_823: 書込の旗が其の案件で on の時のみ球=作業側
    db.add(db_retake)
    db.flush()

    for tc in retake_in.timecodes:
        db_tc = models.RetakeTimecode(
            retake_id=db_retake.id,
            timecode=tc.timecode,
            comment=tc.comment,
            paint_image=tc.paint_image,
            paint_mime=tc.paint_mime or "image/png"
        )
        db.add(db_tc)

    # R08(後継): 同じ task・同じ送り手の先の open なリテイクを閉じる(同一取引)
    retake_lifecycle.close_superseded_retakes(db, db_retake, actor_id)
    # R14-B: Score 道の発令は Calendar 自身が同一取引の中で task を qc_fb へ替える(役職の関を通さぬ内部書込)。
    # 先方FBは対象外。admin の JWT の道はもとより素通り。非 admin の道・on 運用時に効く。
    if task is not None and source == "internal_qc":
        retake_lifecycle.apply_qc_fb_from_retake(db, task, actor_id)

    try:
        db.commit()
    except IntegrityError:
        # 同鍵の同時送信(一意索引に負けた側)。巻き戻して既存行を引き直す
        db.rollback()
        if retake_in.client_request_id is not None:
            ex = _existing_response()
            if ex is not None:
                return ex
        raise
    db.refresh(db_retake)
    retake_lifecycle.attach_derived(db, [db_retake])

    # R01: 別名で受けた回数を計数(名前のみ・本文/値は入れぬ)。commit 後に書く(record_event が commit するため)
    if retake_in.alias_used:
        record_event(
            db, "retake.alias_used", actor_uid=actor_id,
            target_type="retake", target_id=db_retake.id,
            detail={"aliases": retake_in.alias_used, "source": source},
        )
    return db_retake


@router.patch("/retakes/{id}/refs", response_model=schemas.Retake)
def update_retake_refs(
    id: int,
    refs_in: schemas.RetakeRefsUpdate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id),
    current_user: models.User = Depends(get_current_user),
):
    """R20: Score が後から thread_id / message_id を付けられる更新口。
    書込は当該リテイクの作成者・登録役(暫定 admin)のみ。"""
    db_retake = db.query(models.Retake).filter(models.Retake.id == id).first()
    if not db_retake:
        raise HTTPException(status_code=404, detail="Retake not found")
    if not (current_user.role == "admin" or db_retake.created_by in (actor_id, current_user.id)):
        raise HTTPException(status_code=403, detail="このリテイクの参照を更新する権限がありません")
    data = refs_in.model_dump(exclude_unset=True)
    for k in ("thread_id", "message_id", "video_url", "thumbnail_url", "from_label"):
        if k in data:
            v = data[k]
            if k == "from_label" and isinstance(v, str):
                v = v.strip() or None  # cmd_818 ③
            setattr(db_retake, k, v)
    db_retake.updated_at = now_jst_naive()
    db.commit()
    db.refresh(db_retake)
    return db_retake

@router.patch("/retakes/{id}/status", response_model=schemas.Retake)
def update_retake_status(
    id: int,
    status_in: schemas.RetakeStatusUpdate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_retake = db.query(models.Retake).filter(models.Retake.id == id).first()
    if not db_retake:
        raise HTTPException(status_code=404, detail="Retake not found")
    db_retake.status = status_in.status
    db_retake.updated_at = now_jst_naive()
    db_retake.status_changed_by = actor_id
    if status_in.status == "closed":
        # R08: 手動 closed の印。全行済でも自動では閉じず、閉じる時に「未対応n行」を名乗るだけ(R06)
        db_retake.closed_at = db_retake.updated_at
        db_retake.closed_by = actor_id
        db_retake.closed_reason = "manual"
    db.commit()
    db.refresh(db_retake)
    retake_lifecycle.attach_derived(db, [db_retake])
    return db_retake


@router.post("/retakes/{id}/acknowledge", response_model=schemas.Retake)
def acknowledge_retake(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id),
    current_user: models.User = Depends(get_current_user),
):
    """cmd_815 R07: 作業側が「受け取った」と明示して返す口。GET では受領を付けぬ(読みに書込副作用を持たせぬ)。
    書ける者=admin・発令者・リテイクの担当者・task の担当者。最初の受領を残し、再送は 200 で既存を返す(上書きせぬ)。"""
    db_retake = db.query(models.Retake).filter(models.Retake.id == id).first()
    if not db_retake:
        raise HTTPException(status_code=404, detail="Retake not found")
    allowed = {db_retake.created_by, db_retake.assigned_to}
    if db_retake.task_id:
        t_asg = db.query(models.Task.assigned_to).filter(models.Task.id == db_retake.task_id).scalar()
        allowed.add(t_asg)
    if not (current_user.role == "admin" or actor_id in allowed):
        raise HTTPException(status_code=403, detail="このリテイクを受領する権限がありません")
    if db_retake.acknowledged_at is None:
        now = now_jst_naive()
        db_retake.acknowledged_at = now
        db_retake.acknowledged_by = actor_id
        db_retake.updated_at = now
        db.commit()
        db.refresh(db_retake)
    retake_lifecycle.attach_derived(db, [db_retake])
    return db_retake


@router.patch("/retakes/timecodes/{tc_id}/resolution", response_model=schemas.RetakeTimecode)
def update_retake_timecode_resolution(
    tc_id: int,
    res_in: schemas.RetakeTimecodeResolutionUpdate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id),
    current_user: models.User = Depends(get_current_user),
):
    """R06: 行ごとの対応結果(対応済/未対応・理由)を書く口。書込は当該リテイクの作成者・担当者・admin。
    全行が済になってもリテイクは閉じぬ。"""
    tc = db.query(models.RetakeTimecode).filter(models.RetakeTimecode.id == tc_id).first()
    if not tc:
        raise HTTPException(status_code=404, detail="Retake timecode not found")
    rt = db.query(models.Retake).filter(models.Retake.id == tc.retake_id).first()
    if not (current_user.role == "admin" or actor_id in (rt.created_by, rt.assigned_to)):
        raise HTTPException(status_code=403, detail="この行の対応結果を書く権限がありません")
    tc.resolution_status = res_in.resolution_status
    tc.resolution_reason = res_in.resolution_reason
    tc.resolved_at = now_jst_naive() if res_in.resolution_status == "resolved" else None
    tc.resolved_by = actor_id if res_in.resolution_status == "resolved" else None
    rt.updated_at = now_jst_naive()
    db.commit()
    db.refresh(tc)
    return tc


@router.get("/retakes/timecodes/{tc_id}/paint")
def get_retake_timecode_paint(
    tc_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """R05: ペイント画像をバイトで返す口(Content-Type=paint_mime)。"""
    tc = db.query(models.RetakeTimecode).filter(models.RetakeTimecode.id == tc_id).first()
    if not tc or not tc.paint_image:
        raise HTTPException(status_code=404, detail="Paint not found")
    try:
        raw = base64.b64decode(_paint_strip_prefix(tc.paint_image), validate=False)
    except Exception:
        raise HTTPException(status_code=422, detail="ペイント画像が base64 として読めません")
    return Response(content=raw, media_type=tc.paint_mime or "image/png")

@router.post("/shots/{id}/approve", response_model=schemas.ShotResponse)
def approve_shot(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_shot = db.query(models.Shot).filter(models.Shot.id == id).first()
    if not db_shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    tasks = db.query(models.Task).filter(models.Task.shot_id == id).all()
    try:
        for t in tasks:
            if t.status == models.TaskStatus.DELIVER:
                continue  # 完了済みタスクはAPPROVEDへ降格させない
            # CON-3/BC-1: crud非経由の直代入経路にも遷移検証を通す(Score書込ゲートの抜け穴防止)。
            # on: 違反時は TransitionError を送出(下のexceptで409/403へ変換)。
            # warn(既定): 拒否せず logger.warning のみ(_enforce_status_transition内で実施済み)。
            raw_status = t.status.value if hasattr(t.status, "value") else t.status
            canonical_from = schemas.canonicalize_task_status(raw_status)
            _enforce_status_transition(db, actor_id, db_shot.project_id, canonical_from, "ap", task_id=t.id)
            t.status = models.TaskStatus.AP
            retake_lifecycle.close_internal_retakes_on_ap(db, t.id, actor_id)  # cmd_809 R08
            db.add(models.TaskStatusHistory(
                task_id=t.id,
                status=t.status,
                changed_at=now_jst_naive(),
                changed_by=actor_id,
                change_source='score_approve'  # cmd_809 R15: approve の二口(shot/task)に道の印
            ))
    except status_transitions.TransitionError as exc:
        db.rollback()
        crud_tasks.audit_transition_rejected(db, exc, "score_approve_shot")  # cmd_809 R16
        body = dict(exc.body)
        http_status_code = body.pop("http_status", 409)
        raise HTTPException(status_code=http_status_code, detail=body)
    _recalc_shot_status(db, id)
    db_shot.updated_at = now_jst_naive()
    db.commit()
    db.refresh(db_shot)
    return db_shot


@router.post("/tasks/{task_id}/approve")
def approve_task(
    task_id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_task = db.query(models.Task).filter(models.Task.id == task_id).first()
    if not db_task:
        raise HTTPException(status_code=404, detail="Task not found")

    # CON-3/BC-1: crud非経由の直代入経路にも遷移検証を通す(Score書込ゲートの抜け穴防止)。
    raw_status = db_task.status.value if hasattr(db_task.status, "value") else db_task.status
    canonical_from = schemas.canonicalize_task_status(raw_status)
    try:
        warning = _enforce_status_transition(db, actor_id, db_task.project_id, canonical_from, "ap", task_id=db_task.id)
    except status_transitions.TransitionError as exc:
        crud_tasks.audit_transition_rejected(db, exc, "score_approve_task")  # cmd_809 R16
        body = dict(exc.body)
        http_status_code = body.pop("http_status", 409)
        raise HTTPException(status_code=http_status_code, detail=body)

    db_task.status = models.TaskStatus.AP
    retake_lifecycle.close_internal_retakes_on_ap(db, db_task.id, actor_id)  # cmd_809 R08
    db.add(models.TaskStatusHistory(
        task_id=db_task.id,
        status=db_task.status,
        changed_at=now_jst_naive(),
        changed_by=actor_id,
        change_source='score_approve'  # cmd_809 R15
    ))
    if db_task.shot_id:
        _recalc_shot_status(db, db_task.shot_id)
    db.commit()
    result = {"message": "approved", "task_id": task_id}
    if warning:
        result["warning"] = warning
    return result

@router.post("/look_distributions", response_model=schemas.LookDistribution, status_code=status.HTTP_201_CREATED)
def create_look_distribution(
    dist_in: schemas.LookDistributionCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_dist = models.LookDistribution(
        **dist_in.dict(),
        created_by=actor_id,
        created_at=now_jst_naive()
    )
    db.add(db_dist)
    db.commit()
    db.refresh(db_dist)
    return db_dist

@router.post("/timecards/clock_out", response_model=schemas.Timecard, status_code=status.HTTP_201_CREATED)
def clock_out(
    timecard_in: schemas.TimecardCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    # actor_id を強制適用
    user_id = actor_id if timecard_in.user_id is None else timecard_in.user_id
    
    # default for_date to timecard_in.date's date string if not provided
    for_date = timecard_in.for_date
    if not for_date and timecard_in.date:
        for_date = timecard_in.date.strftime("%Y-%m-%d")

    db_timecard = models.Timecard(
        user_id=user_id,
        date=timecard_in.date,
        clock_out_at=timecard_in.clock_out_at or now_jst_naive(),
        worked_minutes=timecard_in.worked_minutes,
        break_minutes=timecard_in.break_minutes,
        memo=timecard_in.memo,
        type=timecard_in.type or "clock_out",
        mode=timecard_in.mode or "current",
        created_at=timecard_in.created_at or now_jst_naive(),
        submitted_at=timecard_in.submitted_at or timecard_in.clock_out_at or now_jst_naive(),
        for_date=for_date,
        fields=timecard_in.fields
    )
    db.add(db_timecard)
    db.commit()
    db.refresh(db_timecard)
    return db_timecard

@router.post("/routines", response_model=schemas.Routine, status_code=status.HTTP_201_CREATED)
def submit_routine(
    routine_in: schemas.RoutineCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    user_id = actor_id if routine_in.user_id is None else routine_in.user_id
    
    db_routine = models.Routine(
        user_id=user_id,
        date=routine_in.date,
        condition=routine_in.condition,
        blockers=routine_in.blockers,
        ai_priorities_adopted=routine_in.ai_priorities_adopted
    )
    db.add(db_routine)
    db.commit()
    db.refresh(db_routine)
    return db_routine

@router.post("/change_requests", response_model=schemas.ChangeRequest, status_code=status.HTTP_201_CREATED)
def create_change_request(
    request_in: schemas.ChangeRequestCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_request = models.ChangeRequest(
        **request_in.dict(),
        created_by=actor_id,
        created_at=now_jst_naive()
    )
    db.add(db_request)
    db.commit()
    db.refresh(db_request)
    return db_request

@router.post("/troubles", response_model=schemas.Trouble, status_code=status.HTTP_201_CREATED)
def report_trouble(
    trouble_in: schemas.TroubleCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_trouble = models.Trouble(
        **trouble_in.dict(),
        created_by=actor_id,
        created_at=now_jst_naive()
    )
    db.add(db_trouble)
    db.commit()
    db.refresh(db_trouble)
    return db_trouble

@router.patch("/troubles/{id}/resolve", response_model=schemas.Trouble)
def resolve_trouble(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_trouble = db.query(models.Trouble).filter(models.Trouble.id == id).first()
    if not db_trouble:
        raise HTTPException(status_code=404, detail="Trouble report not found")
    
    db_trouble.status = "resolved"
    # 追加の解決情報が必要な場合はモデルを拡張
    db.commit()
    db.refresh(db_trouble)
    return db_trouble

@router.patch("/troubles/{id}/reopen", response_model=schemas.Trouble)
def reopen_trouble(
    id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_active_admin)
):
    """Admin: re-open a resolved trouble report (idempotent)."""
    db_trouble = db.query(models.Trouble).filter(models.Trouble.id == id).first()
    if not db_trouble:
        raise HTTPException(status_code=404, detail="Trouble report not found")
    db_trouble.status = "open"
    db.commit()
    db.refresh(db_trouble)
    return db_trouble

@router.post("/messages", response_model=schemas.UserMessage, status_code=status.HTTP_201_CREATED)
def send_message(
    msg_in: schemas.UserMessageCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_msg = models.UserMessage(
        **msg_in.dict(),
        author_id=actor_id,
        created_at=now_jst_naive()
    )
    db.add(db_msg)
    db.commit()
    db.refresh(db_msg)
    return db_msg

@router.patch("/notifications/{id}/read", response_model=schemas.Notification)
def read_notification(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_notif = db.query(models.Notification).filter(
        models.Notification.id == id,
        models.Notification.recipient_id == actor_id
    ).first()
    if not db_notif:
        raise HTTPException(status_code=404, detail="Notification not found")
    
    db_notif.is_read = True
    db.commit()
    db.refresh(db_notif)
    return db_notif

# --- New Write APIs for U-01 ---

@router.post("/shots/{id}/comments", response_model=schemas.UserMessage, status_code=status.HTTP_201_CREATED)
def create_shot_comment(
    id: int,
    msg_in: schemas.UserMessageCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_msg = models.UserMessage(
        channel_id=f"shot_{id}",
        shot_id=id,
        body=msg_in.body,
        timecode=msg_in.timecode,
        author_id=actor_id,
        created_at=now_jst_naive()
    )
    db.add(db_msg)
    db.commit()
    db.refresh(db_msg)
    return db_msg

@router.get("/assets", response_model=List[schemas.AssetResponse])
def list_assets(
    shot_id: Optional[int] = Query(None),
    task_id: Optional[int] = Query(None),
    project_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    q = db.query(models.Asset)
    if shot_id is not None:
        q = q.filter(models.Asset.shot_id == shot_id)
    if task_id is not None:
        q = q.filter(models.Asset.task_id == task_id)
    if project_id is not None:
        shot_ids = [row.id for row in db.query(models.Shot.id).filter(models.Shot.project_id == project_id).all()]
        task_ids = [row.id for row in db.query(models.Task.id).filter(models.Task.project_id == project_id).all()]
        q = q.filter(or_(models.Asset.shot_id.in_(shot_ids), models.Asset.task_id.in_(task_ids)))
    rows = q.all()
    # cmd_809 R17: 既存の重複行は触らず、読みの返りで「版が重なっている」と名乗る(導出・DBに持たぬ)
    keys = {(a.shot_id, a.task_id, a.version) for a in rows if a.shot_id is not None and a.task_id is not None}
    dup_keys = set()
    norm = _asset_version_normalize_enabled()
    if keys:
        shot_set = {k[0] for k in keys}
        if norm:
            # R17: 版の表記を揃えて数える(フラグ on のみ)
            from collections import Counter
            cnt = Counter()
            for s_id, t_id, ver in db.query(models.Asset.shot_id, models.Asset.task_id, models.Asset.version).filter(
                models.Asset.shot_id.in_(shot_set), models.Asset.task_id.isnot(None),
            ).all():
                cnt[(s_id, t_id, _normalize_asset_version(ver))] += 1
            dup_keys = {k for k, n in cnt.items() if n > 1}
        else:
            grouped = db.query(models.Asset.shot_id, models.Asset.task_id, models.Asset.version, func.count(models.Asset.id)).filter(
                models.Asset.shot_id.in_(shot_set), models.Asset.task_id.isnot(None),
            ).group_by(models.Asset.shot_id, models.Asset.task_id, models.Asset.version).having(func.count(models.Asset.id) > 1).all()
            dup_keys = {(g[0], g[1], g[2]) for g in grouped}
    for a in rows:
        k = (a.shot_id, a.task_id, _normalize_asset_version(a.version) if norm else a.version)
        a.version_duplicate = k in dup_keys
    return rows

@router.post("/assets", response_model=schemas.AssetResponse, status_code=status.HTTP_201_CREATED)
def upload_asset(
    file: UploadFile = File(...),
    shot_id: Optional[int] = Form(None),
    task_id: Optional[int] = Form(None),
    version: Optional[str] = Form(None),
    data: Optional[str] = Form(None),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_id_for_write_eps)
):
    # Casper 書込経路: data JSON からフィールドを補完
    if data:
        try:
            data_dict = _json.loads(data)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="data フィールドは有効な JSON 文字列である必要があります。")
        if shot_id is None and "shot_id" in data_dict:
            shot_id = data_dict["shot_id"]
        if task_id is None and "task_id" in data_dict:
            task_id = data_dict["task_id"]
        if version is None and "version" in data_dict:
            version = str(data_dict["version"])

    if version is None:
        version = "1"

    # shot_idが指定されておらず、task_idがある場合はタスク情報から補完する
    if shot_id is None and task_id is not None:
        db_task = db.query(models.Task).filter(models.Task.id == task_id).first()
        if db_task:
            shot_id = db_task.shot_id

    BASE_DIR = Path(__file__).resolve().parent.parent.parent
    assets_dir = BASE_DIR / "static" / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    # cmd_809 R17: ファイルを書く前に (shot, task, 版) の重複を検べ 409 で拒む(新規の登録のみ・版は完全一致で比べる)。
    # shot または task が空の組は検査の外。DB の一意縛りは張らぬ(既存の重複行があるため)。
    if shot_id is not None and task_id is not None:
        if _asset_version_normalize_enabled():
            # cmd_815 R17: 版の表記を揃えて比べる("1" == "v1" == "V01")。フラグ ASSET_VERSION_NORMALIZE(既定 off)
            want = _normalize_asset_version(version)
            dup = next((v for (v,) in db.query(models.Asset.version).filter(
                models.Asset.shot_id == shot_id, models.Asset.task_id == task_id,
            ).all() if _normalize_asset_version(v) == want), None)
            dup = True if dup is not None else None
        else:
            dup = db.query(models.Asset.id).filter(
                models.Asset.shot_id == shot_id,
                models.Asset.task_id == task_id,
                models.Asset.version == version,
            ).first()
        if dup is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="同じ カット・タスク・版 のアセットが既に登録されています",
            )

    shot_id_str = str(shot_id) if shot_id is not None else "none"
    file_path = assets_dir / f"shot_{shot_id_str}_task_{task_id}_{version}_{file.filename}"
    # 既存の同名ファイルは上書きせぬ(既存を壊さぬ)
    if file_path.exists():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="同名のファイルが既に存在します")
    # 一時名で書き、成功後に本名へ(既存があれば置き換えず失敗)。失敗時は自分が作った物だけ消す。
    tmp_path = assets_dir / f".uploading_{uuid.uuid4().hex}"
    created_final = False
    try:
        with open(tmp_path, "wb") as f:
            shutil.copyfileobj(file.file, f)
        try:
            os.link(tmp_path, file_path)  # 本名が既にあれば FileExistsError(上書きせぬ)
            created_final = True
            tmp_path.unlink(missing_ok=True)
        except FileExistsError:
            tmp_path.unlink(missing_ok=True)
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="同名のファイルが既に存在します")
        except OSError:
            # ハードリンク非対応の置き場所: 存在を再確認の上で改名
            if file_path.exists():
                tmp_path.unlink(missing_ok=True)
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="同名のファイルが既に存在します")
            os.replace(tmp_path, file_path)
            created_final = True
    except HTTPException:
        raise
    except OSError as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"ファイルの保存に失敗しました: {e}"
        )

    db_asset = models.Asset(
        shot_id=shot_id,
        task_id=task_id,
        version=version,
        file_path=str(file_path.as_posix()),
        created_by=actor_id,
        created_at=now_jst_naive()
    )
    try:
        db.add(db_asset)
        db.commit()
        db.refresh(db_asset)
    except Exception as e:
        db.rollback()
        if created_final:  # 自分が作った物だけ消す(既存の同名ファイルは上の検査で来ない)
            try:
                file_path.unlink(missing_ok=True)
            except Exception:
                pass
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"アセットの DB 保存に失敗しました: {e}"
        )
    return db_asset

@router.delete("/assets/{id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_asset(
    id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
    actor_id: int = Depends(get_actor_user_id)
):
    db_asset = db.query(models.Asset).filter(models.Asset.id == id).first()
    if not db_asset:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="アセットが見つかりません")

    # 削除権限の検証 (本人であるか、または admin ロールであること)
    if current_user.role != "admin" and db_asset.created_by != actor_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="このアセットを削除する権限がありません"
        )

    # 物理ファイルの削除
    if db_asset.file_path:
        file_path = Path(db_asset.file_path)
        if file_path.exists() and file_path.is_file():
            try:
                file_path.unlink()
            except Exception as e:
                logger.warning(f"Failed to remove physical file {file_path}: {e}")

    # 関連する LookDistribution の result_asset_id を NULL に更新する (ソフト参照のクリーンアップ)
    db.query(models.LookDistribution).filter(models.LookDistribution.result_asset_id == id).update(
        {models.LookDistribution.result_asset_id: None},
        synchronize_session=False
    )

    # データベースレコードの削除
    db.delete(db_asset)
    db.commit()

@router.get("/deliveries", response_model=List[schemas.DeliveryResponse])
def list_deliveries(
    task_id: Optional[int] = None,
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    query = db.query(models.Delivery)
    if task_id:
        query = query.filter(models.Delivery.task_id == task_id)
    if project_id:
        query = query.join(models.Task, models.Delivery.task_id == models.Task.id)\
                     .filter(models.Task.project_id == project_id)
    return query.order_by(models.Delivery.created_at.desc()).all()

@router.post("/deliveries/{id}/receive", response_model=schemas.DeliveryResponse)
def receive_delivery(
    id: int,
    qc_status: str = Body(..., embed=True),
    memo: Optional[str] = Body(None, embed=True),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_delivery = db.query(models.Delivery).filter(models.Delivery.id == id).first()
    if not db_delivery:
        db_delivery = models.Delivery(
            task_id=id,
            status="received",
            qc_status=qc_status,
            memo=memo,
            created_by=actor_id,
            created_at=now_jst_naive()
        )
        db.add(db_delivery)
    else:
        db_delivery.status = "received"
        db_delivery.qc_status = qc_status
        db_delivery.memo = memo
    db.commit()
    db.refresh(db_delivery)
    return db_delivery

@router.patch("/look_distributions/{id}/accept", response_model=schemas.LookDistribution)
def accept_look_distribution(
    id: int,
    estimated_hours: int = Body(..., embed=True),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    dist = db.query(models.LookDistribution).filter(models.LookDistribution.id == id).first()
    if not dist:
        raise HTTPException(status_code=404, detail="Look distribution not found")
    dist.status = "in_progress"
    dist.estimated_hours = estimated_hours
    db.commit()
    db.refresh(dist)
    return dist

@router.patch("/look_distributions/{id}/complete", response_model=schemas.LookDistribution)
def complete_look_distribution(
    id: int,
    result_asset_id: int = Body(..., embed=True),
    notes: Optional[str] = Body(None, embed=True),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    dist = db.query(models.LookDistribution).filter(models.LookDistribution.id == id).first()
    if not dist:
        raise HTTPException(status_code=404, detail="Look distribution not found")
    dist.status = "completed"
    dist.result_asset_id = result_asset_id
    dist.notes = notes
    db.commit()
    db.refresh(dist)
    return dist

@router.post("/dm", response_model=schemas.DirectMessageResponse, status_code=status.HTTP_201_CREATED)
def send_direct_message(
    dm_in: schemas.DirectMessageCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    recipient_id = dm_in.recipient_id
    thread_id = dm_in.thread_id
    
    if thread_id:
        if thread_id >= 10000000:
            # 3人以上の多人数スレッド（dm_thread_participantsで参加者確認）
            rows = db.query(models.DmThreadParticipant.user_id).filter(
                models.DmThreadParticipant.thread_id == thread_id
            ).all()
            if not rows:
                raise HTTPException(status_code=404, detail="スレッドに対応する参加者が見つかりません")
            participants = [row[0] for row in rows]
            if actor_id not in participants:
                raise HTTPException(status_code=403, detail="このスレッドの参加者ではありません")
        else:
            # 1対1スレッド
            p1 = thread_id // 10000
            p2 = thread_id % 10000
            participants = [p1, p2]
    else:
        if not recipient_id:
            raise HTTPException(status_code=400, detail="thread_id または recipient_id のいずれかが必要です")
        participants = [actor_id, recipient_id]
        thread_id = min(actor_id, recipient_id) * 10000 + max(actor_id, recipient_id)

    other_participants = [p for p in set(participants) if p != actor_id]
    if not other_participants:
        raise HTTPException(status_code=400, detail="有効な受信者が存在しません")
        
    representative_id = other_participants[0]

    db_dm = models.DirectMessage(
        thread_id=thread_id,
        sender_id=actor_id,
        recipient_id=representative_id,
        body=dm_in.body,
        context_json=dm_in.context_json,
        created_at=now_jst_naive()
    )
    db.add(db_dm)
    db.commit()
    db.refresh(db_dm)

    from app.utils.webhook_sender import send_webhook_in_thread
    from app.utils.webhook_sender import dm_task_context
    send_webhook_in_thread("dm_thread.new_message", {
        **dm_task_context(db, db_dm.thread_id),   # cmd_818 ⑤: project_id・task_id(task 専用スレッドのみ・追加の欄)
        "thread_id": db_dm.thread_id,
        "message_id": db_dm.id,
        "sender_id": db_dm.sender_id,
        "participants": participants,
        "body": db_dm.body,
        "created_at": db_dm.created_at.isoformat() if db_dm.created_at else None,
    })

    return db_dm

@router.post("/dm/threads", response_model=schemas.DMThreadResponse, status_code=status.HTTP_201_CREATED)
def create_dm_thread(
    thread_in: schemas.DMThreadCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    participants = thread_in.participant_ids
    if len(participants) < 2:
        raise HTTPException(status_code=400, detail="スレッドには少なくとも2人の参加者が必要です")
        
    try:
        task_for_thread = None
        if thread_in.task_id:
            task_for_thread = db.query(models.Task).filter(models.Task.id == thread_in.task_id).first()
        if task_for_thread:
            # cmd_774: 新規作成時も既存スレッド再取得時も、タスク現担当者を必ず参加者に含める
            if task_for_thread.assigned_to and task_for_thread.assigned_to not in participants:
                participants = list(participants) + [task_for_thread.assigned_to]
            thread_id = _resolve_task_dm_thread_id(db, participants, thread_in.task_id)
        else:
            thread_id = _resolve_dm_thread_id(db, participants)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
        
    existing = db.query(models.DirectMessage).filter(models.DirectMessage.thread_id == thread_id).first()
    if not existing:
        other_participants = [p for p in set(participants) if p != actor_id]
        recipient_id = other_participants[0] if other_participants else participants[0]
        
        db_dm = models.DirectMessage(
            thread_id=thread_id,
            sender_id=actor_id,
            recipient_id=recipient_id,
            body="Thread started.",
            created_at=now_jst_naive()
        )
        db.add(db_dm)
        db.commit()
        
    if thread_in.task_id:
        db_task = db.query(models.Task).filter(models.Task.id == thread_in.task_id).first()
        if db_task:
            db_task.thread_id = thread_id
            db.commit()
            
    participants_info = []
    for pid in sorted(list(set(participants))):
        user = db.query(models.User).filter(models.User.id == pid).first()
        name = user.full_name or user.username if user else f"User {pid}"
        participants_info.append({"user_id": pid, "name": name})
        
    return {"thread_id": thread_id, "participants": participants_info}

@router.post("/group_dm", response_model=schemas.GroupDirectMessageResponse, status_code=status.HTTP_201_CREATED)
def send_group_direct_message(
    gdm_in: schemas.GroupDirectMessageCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    db_gdm = models.GroupDirectMessage(
        group_id=gdm_in.group_id,
        sender_id=actor_id,
        body=gdm_in.body,
        created_at=now_jst_naive()
    )
    db.add(db_gdm)
    db.commit()
    db.refresh(db_gdm)
    return db_gdm

@router.patch("/notifications/read_all")
def read_all_notifications(
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    notifs = db.query(models.Notification).filter(
        models.Notification.recipient_id == actor_id,
        models.Notification.is_read == False
    ).all()
    
    marked_count = len(notifs)
    for n in notifs:
        n.is_read = True
    db.commit()
    return {"marked_count": marked_count}

# --- Read APIs (22 endpoints) ---

@router.get("/me", response_model=schemas.UserResponse)
def get_my_profile(
    response: Response,
    current_user: models.User = Depends(get_current_user),
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    # 本人識別レスポンスは中間プロキシ/ブラウザにキャッシュさせない（別ユーザーへの漏洩防止）
    response.headers["Cache-Control"] = "no-store, private"
    # actor_id が指定されている場合はそのユーザーを返す（Score Backend からの中継用）
    user = db.query(models.User).filter(models.User.id == actor_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
    user_data = schemas.UserResponse.from_orm(user)
    if not user_data.avatar_url:
        user_data.avatar_url = f"/api/users/{user.id}/avatar"
    return user_data

@router.get("/me/tasks", response_model=List[schemas.TaskResponse])
def get_my_tasks(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    """自分が assigned_to のタスクのみを返す (strict assignment)。
    オフラインプロジェクトのタスクは、PM/Director として登録されていても表示しない。

    以前は PM/Director プロジェクトの全タスクを合流させていたが、
    Score ダッシュボードで「他人のタスクが本日 TODO に載る」原因となっていたため撤廃。
    プロジェクトの可視性は /api/me/projects で別途担保する。
    """
    query = db.query(models.Task).outerjoin(
        models.Project, models.Task.project_id == models.Project.id
    ).filter(
        models.Task.assigned_to == actor_id,  # 割当のみ
    ).filter(
        or_(
            models.Task.project_id.is_(None),
            models.Project.display_status == 'online',
        )
    )
    return query.distinct().all()

@router.get("/me/shots", response_model=List[schemas.ShotResponse])
def get_my_shots(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    # タスクがアサインされているショット + オンラインの PM/Director プロジェクトのすべてのショット
    # (オフラインプロジェクトのショットは PM/Director でも表示しない)
    pm_director_project_ids = _get_pm_director_project_ids(db, actor_id)
    cond = [
        models.Shot.id.in_(
            db.query(models.Task.shot_id).filter(
                models.Task.assigned_to == actor_id,
                models.Task.shot_id.isnot(None)
            )
        )
    ]
    if pm_director_project_ids:
        cond.append(models.Shot.project_id.in_(pm_director_project_ids))

    query = db.query(models.Shot).outerjoin(models.Project, models.Shot.project_id == models.Project.id).filter(
        or_(
            models.Shot.project_id.is_(None),
            models.Project.display_status == 'online',
        )
    )
    return query.filter(or_(*cond)).distinct().all()

@router.get("/me/notifications", response_model=List[schemas.Notification])
def get_my_notifications(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    query = db.query(
        models.Notification,
        models.Project.name.label("project_name")
    ).outerjoin(models.Shot, models.Notification.body.contains(models.Shot.shot_code))\
     .outerjoin(models.Project, models.Shot.project_id == models.Project.id)\
     .filter(models.Notification.recipient_id == actor_id)\
     .filter((models.Project.display_status == 'online') | (models.Project.id == None))
    
    results = query.order_by(models.Notification.created_at.desc()).limit(50).all()
    
    for n, pn in results:
        n.project_name = pn
    return [n for n, pn in results]

@router.get("/me/projects", response_model=List[schemas.ProjectResponse])
def get_my_projects(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    # タスクがアサインされているプロジェクト + PM/Director プロジェクト
    # ただし display_status='online' のプロジェクトのみを返す
    # (オフラインは PM/Director 割当があっても表示しない)
    task_project_ids = [
        t.project_id for t in
        db.query(models.Task.project_id).filter(
            models.Task.assigned_to == actor_id,
            models.Task.project_id.isnot(None)
        ).distinct().all()
    ]
    pm_director_project_ids = _get_pm_director_project_ids(db, actor_id)
    all_project_ids = list(set(task_project_ids + pm_director_project_ids))
    if not all_project_ids:
        return []
    return db.query(models.Project).filter(
        models.Project.id.in_(all_project_ids),
        models.Project.display_status == 'online',
    ).all()

@router.get("/me/retakes", response_model=List[schemas.Retake])
def get_my_retakes(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    # 自分が発行した、または自分の担当ショットに対するリテイク
    # + PM/Director として設定されているプロジェクトのすべてのリテイク
    from sqlalchemy.orm import aliased
    Creator = aliased(models.User)
    pm_director_project_ids = _get_pm_director_project_ids(db, actor_id)
    query = db.query(
        models.Retake,
        models.Shot.shot_code,
        models.Project.name.label("project_name"),
        Creator.full_name.label("creator_name")
    ).join(models.Shot, models.Retake.shot_id == models.Shot.id)\
     .join(models.Project, models.Shot.project_id == models.Project.id)\
     .join(Creator, models.Retake.created_by == Creator.id)\
     .join(models.Task, models.Task.shot_id == models.Shot.id, isouter=True)

    retake_cond = [
        models.Retake.created_by == actor_id,
        models.Task.assigned_to == actor_id,
    ]
    if pm_director_project_ids:
        retake_cond.append(models.Shot.project_id.in_(pm_director_project_ids))
    query = query.filter(or_(*retake_cond)).distinct()

    # オフラインプロジェクトのリテイクは PM/Director でも表示しない
    query = query.filter(models.Project.display_status == 'online')

    results = query.options(selectinload(models.Retake.timecodes)).all()
    
    for r, sc, pn, cn in results:
        r.shot_code = sc
        r.project_name = pn
        r.creator_name = cn
    retake_lifecycle.attach_derived(db, [r for r, sc, pn, cn in results])  # cmd_809 R11
    return _retakes_for_list([r for r, sc, pn, cn in results])

@router.get("/me/timecards", response_model=List[schemas.Timecard])
def get_my_timecards(
    from_date: Optional[str] = Query(None, alias="from"),
    to_date: Optional[str] = Query(None, alias="to"),
    type: Optional[str] = Query(None),
    limit: int = Query(100, le=500),
    actor_user_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db),
):
    from datetime import datetime, timedelta
    
    if not from_date:
        from_date = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
    if not to_date:
        to_date = datetime.now().strftime("%Y-%m-%d")
        
    query = db.query(models.Timecard).filter(models.Timecard.user_id == actor_user_id)
    if from_date:
        query = query.filter(func.date(models.Timecard.date) >= from_date)
    if to_date:
        query = query.filter(func.date(models.Timecard.date) <= to_date)
    if type:
        query = query.filter(models.Timecard.type == type)
        
    return query.order_by(models.Timecard.date.desc()).limit(limit).all()

@router.get("/me/troubles", response_model=List[schemas.Trouble])
def get_my_troubles(
    actor_id: int = Depends(get_actor_user_id),
    db: Session = Depends(get_db)
):
    # 自分が報告した、または自分にアサインされたトラブル
    # + PM/Director として設定されているプロジェクトのすべてのトラブル
    from sqlalchemy.orm import aliased
    Reporter = aliased(models.User)
    Assignee = aliased(models.User)
    pm_director_project_ids = _get_pm_director_project_ids(db, actor_id)
    query = db.query(
        models.Trouble,
        models.Shot.shot_code,
        models.Project.name.label("project_name"),
        Reporter.full_name.label("reporter_name"),
        Assignee.full_name.label("assigned_to_name")
    ).join(models.Shot, models.Trouble.shot_id == models.Shot.id)\
     .join(models.Project, models.Shot.project_id == models.Project.id)\
     .join(Reporter, models.Trouble.created_by == Reporter.id)\
     .outerjoin(Assignee, models.Trouble.assigned_to == Assignee.id)

    trouble_cond = [
        models.Trouble.created_by == actor_id,
        models.Trouble.assigned_to == actor_id,
    ]
    if pm_director_project_ids:
        trouble_cond.append(models.Shot.project_id.in_(pm_director_project_ids))
    query = query.filter(or_(*trouble_cond))

    # オフラインプロジェクトのトラブルは PM/Director でも表示しない
    query = query.filter(models.Project.display_status == 'online')

    results = query.all()
    
    for t, sc, pn, rn, an in results:
        t.shot_code = sc
        t.project_name = pn
        t.reporter_name = rn
        t.assigned_to_name = an
    return [t for t, sc, pn, rn, an in results]

@router.get("/shots/similar", response_model=List[schemas.ShotResponse])
def get_similar_shots(
    based_on: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    # 簡易実装: 同じプロジェクトのショットを返す
    target_shot = db.query(models.Shot).filter(models.Shot.id == based_on).first()
    if not target_shot:
        raise HTTPException(status_code=404, detail="Source shot not found")
    
    return db.query(models.Shot).filter(
        models.Shot.project_id == target_shot.project_id,
        models.Shot.id != based_on
    ).limit(5).all()

@router.get("/projects/{project_id}/production-tracker")
def get_score_production_tracker(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """【制作現場専用】ショット・タスク進捗およびリテイク・トラブル状況を取得"""
    from sqlalchemy import func
    _require_project_member(db, current_user, project_id)  # cmd_815 R21(フラグ時のみ)
    
    # 1. プロジェクトに紐づくすべてのショットを取得
    shots = db.query(models.Shot).filter(models.Shot.project_id == project_id).order_by(models.Shot.seq_code, models.Shot.display_order).all()
    
    # 2. ショットに関連付けられたタスクを取得
    tasks = db.query(models.Task).filter(
        models.Task.project_id == project_id,
        models.Task.display_status == 'online'
    ).all()
    
    # 3. リテイクとトラブルの集計（ショットごと）
    retake_counts = db.query(
        models.Retake.shot_id, 
        func.count(models.Retake.id).label('count')
    ).filter(models.Retake.status != 'closed').group_by(models.Retake.shot_id).all()
    retake_map = {r.shot_id: r.count for r in retake_counts}
    
    trouble_counts = db.query(
        models.Trouble.shot_id, 
        func.count(models.Trouble.id).label('count')
    ).filter(models.Trouble.status == 'open').group_by(models.Trouble.shot_id).all()
    trouble_map = {t.shot_id: t.count for t in trouble_counts}

    # 構造化: seq_code -> shots
    sequences = {}
    all_types = set()
    
    # タスクをショットIDごとにマッピング
    shot_tasks_map = {}
    for t in tasks:
        if t.shot_id not in shot_tasks_map:
            shot_tasks_map[t.shot_id] = {}
        
        t_type = t.type or "other"
        all_types.add(t_type)
        
        if t_type not in shot_tasks_map[t.shot_id]:
            shot_tasks_map[t.shot_id][t_type] = []
            
        shot_tasks_map[t.shot_id][t_type].append({
            "id": t.id,
            "name": t.name,
            "status": t.status.value if hasattr(t.status, 'value') else str(t.status or "todo"),
            "assignee": t.assignee.full_name if t.assignee else (t.assignee.username if t.assignee else None),
            "due_date": t.due_date.isoformat() if t.due_date else None
        })

    for s in shots:
        seq = s.seq_code or "Other"
        if seq not in sequences:
            sequences[seq] = []
            
        sequences[seq].append({
            "id": s.id,
            "shotID": s.shot_code,
            "status": s.status,
            "thumbnail_url": s.thumbnail_url,
            "retakes_count": retake_map.get(s.id, 0),
            "troubles_count": trouble_map.get(s.id, 0),
            "tasks": shot_tasks_map.get(s.id, {}),
            "cut": s.cut,
            "description": s.description,
            "action": s.action,
            "dialogue": s.dialogue,
            "bg": s.bg,
            "ch": s.ch,
            "prop": s.prop,
            "note": s.note,
            "frame_in": s.frame_in,
            "frame_out": s.frame_out,
            "duration": s.duration,
            "second": s.second,
            "frame_rem": s.frame_rem,
            "sl_no": s.sl_no,
        })

    # ショットに紐づかないタスクがある場合、またはショットが1つもない場合
    tasks_without_shot = [t for t in tasks if t.shot_id is None]
    if tasks_without_shot or not shots:
        seq = "General"
        if seq not in sequences:
            sequences[seq] = []
            
        sequences[seq].append({
            "id": 0,
            "shotID": "General Tasks",
            "status": "active",
            "thumbnail_url": None,
            "retakes_count": 0,
            "troubles_count": 0,
            "tasks": shot_tasks_map.get(None, {})
        })

    # シーケンスを整理
    result_sequences = []
    for seq_id in sorted(sequences.keys()):
        result_sequences.append({
            "seqID": seq_id,
            "shots": sequences[seq_id]
        })
    
    # 表示順序の定義
    priority_types = ["design", "asset", "animation", "fx", "lighting", "comp", "review", "other"]
    sorted_types = sorted(list(all_types), key=lambda x: priority_types.index(x) if x in priority_types else 999)

    return {
        "sequences": result_sequences,
        "types": sorted_types
    }

@router.get("/projects/summary")
def get_all_projects_production_summary(
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """【管理者用】全プロジェクトのショット・リテイク・トラブルのサマリーを取得"""
    from sqlalchemy import func
    
    # 1. ショット数の集計
    shot_counts = db.query(
        models.Shot.project_id,
        func.count(models.Shot.id).label('count')
    ).group_by(models.Shot.project_id).all()
    
    # 2. 保留中リテイクの集計 (Shot経由でプロジェクトIDを取得)
    retake_counts = db.query(
        models.Shot.project_id,
        func.count(models.Retake.id).label('count')
    ).join(models.Retake, models.Retake.shot_id == models.Shot.id)\
    .filter(models.Retake.status != 'closed').group_by(models.Shot.project_id).all()
    
    # 3. 未解決トラブルの集計 (Shot経由でプロジェクトIDを取得)
    trouble_counts = db.query(
        models.Shot.project_id,
        func.count(models.Trouble.id).label('count')
    ).join(models.Trouble, models.Trouble.shot_id == models.Shot.id)\
    .filter(models.Trouble.status == 'open').group_by(models.Shot.project_id).all()

    result = {}
    for pid, count in shot_counts:
        spid = str(pid)
        if spid not in result: result[spid] = {"shots": 0, "retakes": 0, "troubles": 0}
        result[spid]["shots"] = count
    
    for pid, count in retake_counts:
        spid = str(pid)
        if spid not in result: result[spid] = {"shots": 0, "retakes": 0, "troubles": 0}
        result[spid]["retakes"] = count
        
    for pid, count in trouble_counts:
        spid = str(pid)
        if spid not in result: result[spid] = {"shots": 0, "retakes": 0, "troubles": 0}
        result[spid]["troubles"] = count

    return result

# --- Admin/Viewer APIs (Listing all data) ---

@router.get("/retakes", response_model=List[schemas.Retake])
def list_retakes(
    response: Response,
    shot_id: Optional[int] = None,
    project_id: Optional[int] = None,
    limit: Optional[int] = Query(None, ge=1, le=500, description="cmd_809 R11: 指定時のみ頁送り(総数は X-Total-Count)。未指定は従前どおり全件"),
    offset: int = Query(0, ge=0),
    unacknowledged_days: Optional[int] = Query(None, ge=0, description="cmd_815 R07: 未受領(acknowledged_at 無し・closed でない)のまま N 日以上経ったものだけ"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    from sqlalchemy.orm import aliased
    Creator = aliased(models.User)
    Assignee = aliased(models.User)
    query = db.query(
        models.Retake,
        models.Shot.shot_code,
        models.Project.name.label("project_name"),
        Creator.full_name.label("creator_name"),
        Assignee.full_name.label("assignee_name")
    ).join(models.Shot, models.Retake.shot_id == models.Shot.id)\
     .join(models.Project, models.Shot.project_id == models.Project.id)\
     .join(Creator, models.Retake.created_by == Creator.id)\
     .outerjoin(Assignee, models.Retake.assigned_to == Assignee.id)\
     .filter(models.Project.display_status == 'online')\
     .options(selectinload(models.Retake.timecodes))

    if shot_id:
        query = query.filter(models.Retake.shot_id == shot_id)
    if project_id:
        query = query.filter(models.Shot.project_id == project_id)
    if unacknowledged_days is not None:
        query = query.filter(*retake_lifecycle.unacknowledged_filter(unacknowledged_days))
    # cmd_815 R21(フラグ時のみ): admin 以外は所属する案件の分だけ返す。案件を名指しして所属外なら 403
    if _view_membership_enforced():
        _mine = _member_project_ids(db, current_user)
        if _mine is not None:
            if project_id and project_id not in _mine:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="この案件の閲覧権がありません(案件に所属していません)")
            query = query.filter(models.Shot.project_id.in_(_mine))

    query = query.order_by(models.Retake.created_at.desc(), models.Retake.id.desc())
    if limit is not None:
        response.headers["X-Total-Count"] = str(query.order_by(None).count())
        results = query.offset(offset).limit(limit).all()
    else:
        results = query.all()

    for r, sc, pn, cn, an in results:
        r.shot_code = sc
        r.project_name = pn
        r.creator_name = cn
        r.assignee_name = an
    retake_lifecycle.attach_derived(db, [r for r, sc, pn, cn, an in results])
    return _retakes_for_list([r for r, sc, pn, cn, an in results])

@router.get("/troubles", response_model=List[schemas.Trouble])
def list_troubles(
    shot_id: Optional[int] = None,
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    from sqlalchemy.orm import aliased
    Reporter = aliased(models.User)
    Assignee = aliased(models.User)
    query = db.query(
        models.Trouble,
        models.Shot.shot_code,
        models.Project.name.label("project_name"),
        Reporter.full_name.label("reporter_name"),
        Assignee.full_name.label("assigned_to_name")
    ).join(models.Shot, models.Trouble.shot_id == models.Shot.id)\
     .join(models.Project, models.Shot.project_id == models.Project.id)\
     .join(Reporter, models.Trouble.created_by == Reporter.id)\
     .outerjoin(Assignee, models.Trouble.assigned_to == Assignee.id)\
     .filter(models.Project.display_status == 'online')
     
    if shot_id:
        query = query.filter(models.Trouble.shot_id == shot_id)
    if project_id:
        query = query.filter(models.Shot.project_id == project_id)
        
    results = query.order_by(models.Trouble.created_at.desc()).all()
    
    for t, sc, pn, rn, an in results:
        t.shot_code = sc
        t.project_name = pn
        t.reporter_name = rn
        t.assigned_to_name = an
    return [t for t, sc, pn, rn, an in results]

@router.get("/change_requests", response_model=List[schemas.ChangeRequest])
def list_change_requests(
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    query = db.query(models.ChangeRequest)
    if project_id:
        query = query.join(models.Shot).filter(models.Shot.project_id == project_id)
    return query.order_by(models.ChangeRequest.created_at.desc()).all()

@router.get("/look_distributions", response_model=List[schemas.LookDistribution])
def list_look_distributions(
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    import json
    from sqlalchemy.orm import aliased
    Assignee = aliased(models.User)
    query = db.query(
        models.LookDistribution,
        Assignee.full_name.label("assignee_name")
    ).outerjoin(Assignee, models.LookDistribution.assigned_to == Assignee.id)

    raw = query.order_by(models.LookDistribution.created_at.desc()).all()
    for r, an in raw:
        r.assignee_name = an
    results = [r for r, an in raw]

    if project_id:
        shot_ids = db.query(models.Shot.id).filter(models.Shot.project_id == project_id).all()
        project_shot_ids = set(s[0] for s in shot_ids)

        filtered_results = []
        for r in results:
            r_shot_ids = json.loads(r.shot_ids) if isinstance(r.shot_ids, str) else r.shot_ids
            if set(r_shot_ids).intersection(project_shot_ids):
                filtered_results.append(r)
        return filtered_results

    return results

@router.get("/timecards", response_model=List[schemas.Timecard])
def list_timecards(
    user_id: Optional[int] = None,
    date: Optional[datetime] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    query = db.query(models.Timecard)
    if current_user.role != "admin":
        if user_id is not None and user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="他のユーザーのタイムカードを閲覧する権限がありません",
            )
        query = query.filter(models.Timecard.user_id == current_user.id)
    else:
        if user_id:
            query = query.filter(models.Timecard.user_id == user_id)
    if date:
        # 日付のみで比較（時間の無視）
        from sqlalchemy import func
        query = query.filter(func.date(models.Timecard.date) == date.date())
    return query.order_by(models.Timecard.date.desc()).all()

@router.get("/routines", response_model=List[schemas.Routine])
def list_routines(
    user_id: Optional[int] = None,
    date: Optional[datetime] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    query = db.query(models.Routine)
    if current_user.role != "admin":
        if user_id is not None and user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="他のユーザーのルーティンを閲覧する権限がありません",
            )
        query = query.filter(models.Routine.user_id == current_user.id)
    else:
        if user_id:
            query = query.filter(models.Routine.user_id == user_id)
    if date:
        from sqlalchemy import func
        query = query.filter(func.date(models.Routine.date) == date.date())
    return query.order_by(models.Routine.date.desc()).all()

@router.get("/notifications", response_model=List[schemas.Notification])
def list_notifications(
    recipient_id: Optional[int] = None,
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    from sqlalchemy import or_
    query = db.query(models.Notification)
    if current_user.role != "admin":
        # 一般ユーザーは自分宛ての通知のみ閲覧可能
        query = query.filter(models.Notification.recipient_id == current_user.id)
    elif recipient_id:
        query = query.filter(models.Notification.recipient_id == recipient_id)
    if project_id:
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if project:
            # project_id列がある新規レコード: 直接参照。NULLの旧レコード: body文字列マッチで後方互換
            query = query.filter(
                or_(
                    models.Notification.project_id == project_id,
                    models.Notification.project_id.is_(None) & models.Notification.body.contains(project.name)
                )
            )

    return query.order_by(models.Notification.created_at.desc()).all()

@router.post("/notifications", response_model=schemas.Notification, status_code=status.HTTP_201_CREATED)
def create_notification(
    payload: schemas.NotificationCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    db_notif = models.Notification(
        recipient_id=payload.recipient_id,
        title=payload.title,
        body=payload.body,
        type=payload.type,
        meta=payload.meta or {},
        project_id=payload.project_id,
    )
    db.add(db_notif)
    db.commit()
    db.refresh(db_notif)
    return db_notif

@router.get("/user_messages", response_model=List[schemas.UserMessage])
def list_user_messages(
    shot_id: Optional[int] = None,
    author_id: Optional[int] = None,
    project_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    query = db.query(models.UserMessage)
    if shot_id:
        query = query.filter(models.UserMessage.shot_id == shot_id)
    if author_id:
        query = query.filter(models.UserMessage.author_id == author_id)
    if project_id:
        query = query.join(models.Shot).filter(models.Shot.project_id == project_id)

    msgs = query.order_by(models.UserMessage.created_at.desc()).all()
    if not msgs:
        return []
    user_ids = {m.author_id for m in msgs}
    users = db.query(models.User).filter(models.User.id.in_(user_ids)).all()
    user_name_map = {u.id: ((u.full_name or '').strip() or (u.username or '').strip() or None) for u in users}
    user_username_map = {u.id: u.username for u in users}
    user_email_map = {u.id: u.email for u in users}
    result = []
    for m in msgs:
        item = schemas.UserMessage.model_validate(m)
        item.author_name = user_name_map.get(m.author_id)
        item.author_username = user_username_map.get(m.author_id)
        item.author_email = user_email_map.get(m.author_id)
        result.append(item)
    return result

# --- New Read APIs for U-03 ---

@router.get("/me/shots/{id}")
def get_my_shot_detail(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    shot = db.query(models.Shot).filter(models.Shot.id == id).first()
    if not shot:
        raise HTTPException(status_code=404, detail="Shot not found")

    # オフラインプロジェクトのショットは PM/Director でもアクセス不可
    project = db.query(models.Project).filter(models.Project.id == shot.project_id).first()
    if project and project.display_status != 'online':
        raise HTTPException(status_code=403, detail="Access denied for offline project")
        
    my_tasks = db.query(models.Task).filter(
        models.Task.shot_id == id,
        models.Task.assigned_to == actor_id
    ).all()
    
    assets = db.query(models.Asset).filter(models.Asset.shot_id == id).all()
    
    return {
        "shot_id": shot.id,
        "shot_code": shot.shot_code,
        "seq_code": shot.seq_code,
        "status": shot.status,
        "my_tasks": [schemas.TaskResponse.from_orm(t) for t in my_tasks],
        "asset_list": [schemas.AssetResponse.from_orm(a) for a in assets],
        "upstream": []
    }

@router.get("/me/events", response_model=List[schemas.EventResponse])
def get_my_events(
    start_date: Optional[datetime] = Query(None, alias="from"),
    end_date: Optional[datetime] = Query(None, alias="to"),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    user = db.query(models.User).filter(models.User.id == actor_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    # actor がメンバーであるプロジェクトIDの一覧を取得
    role_project_ids = [r.project_id for r in db.query(models.ScoreUserRole).filter(models.ScoreUserRole.user_id == actor_id).all()]
    task_project_ids = [t.project_id for t in db.query(models.Task).filter(models.Task.assigned_to == actor_id).all() if t.project_id is not None]
    member_project_ids = list(set(role_project_ids + task_project_ids))

    query = db.query(models.Event)
    
    # フィルタ条件の構築
    # (A) 参加者として設定されているイベント (actor_id が event.user_ids に含まれる、または participants に含まれる)
    cond_a_list = [models.Event.user_ids.contains(actor_id)]
    if user.email:
        cond_a_list.append(models.Event.participants.like(f"%{user.email}%"))
    if user.full_name:
        cond_a_list.append(models.Event.participants.like(f"%{user.full_name}%"))
        
    cond_a = or_(*cond_a_list)
    
    # (B) 関連するプロジェクトに属するイベント (project_id が member_project_ids に含まれる)
    # これにより、イベントタイプごとの項目差異に関わらず、関連プロジェクトのイベントはすべて取得可能です。
    if member_project_ids:
        cond_b = models.Event.project_id.in_(member_project_ids)
        query = query.filter(or_(cond_a, cond_b))
    else:
        query = query.filter(cond_a)
        
    # 一般ユーザー（非特権ユーザー）は、自分がPM/Directorになっていないオフラインプロジェクトのイベントを除外する
    pm_director_project_ids = _get_pm_director_project_ids(db, actor_id)
    query = query.outerjoin(models.Project, models.Event.project_id == models.Project.id).filter(
        or_(
            models.Event.project_id.is_(None),
            models.Project.display_status == 'online',
            models.Event.project_id.in_(pm_director_project_ids)
        )
    )

    # 定例の展開(from・to の両方が在り、期間に収まる定例が在る時のみ)。他は従来どおり
    from ..crud.events import collect_with_recurrence
    from ..recurrence import RecurrenceError
    if start_date and end_date:
        try:
            expanded = collect_with_recurrence(
                query,
                [models.Event.start_time >= start_date, models.Event.end_time <= end_date],
                start_date, end_date,
                keep=lambda s, e: s >= start_date and e <= end_date,
            )
        except RecurrenceError as e:
            raise HTTPException(status_code=400, detail=str(e))
        if expanded is not None:
            expanded.sort(key=lambda ev: (ev.start_time, ev.id, getattr(ev, "occurrence_index", None) or 0))
            return expanded

    if start_date:
        query = query.filter(models.Event.start_time >= start_date)
    if end_date:
        query = query.filter(models.Event.end_time <= end_date)
        
    return query.all()

@router.get("/me/projects/{id}")
def get_my_project_detail(
    id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    project = db.query(models.Project).filter(models.Project.id == id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")

    # cmd_815 R21(フラグ時のみ): 操作者が案件に所属していなければ 403
    if _view_membership_enforced():
        _actor = db.query(models.User).filter(models.User.id == actor_id).first()
        if _actor is not None:
            _require_project_member(db, _actor, id)

    # オフラインプロジェクトは PM/Director でもアクセス不可
    if project.display_status != 'online':
        raise HTTPException(status_code=403, detail="Access denied for offline project")
        
    my_shots = db.query(models.Shot).join(models.Task).filter(
        models.Shot.project_id == id,
        models.Task.assigned_to == actor_id
    ).distinct().all()
    
    members = db.query(models.User).join(models.Task).filter(
        models.Task.project_id == id
    ).distinct().all()
    
    return {
        "project_id": project.id,
        "name": project.name,
        "status": project.status,
        "my_shots": [schemas.ShotResponse.from_orm(s) for s in my_shots],
        "my_team_members": [{"user_id": m.id, "name": m.full_name or m.username} for m in members]
    }

@router.get("/me/messages", response_model=List[schemas.UserMessage])
def get_my_messages_read(
    since: Optional[datetime] = None,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    my_shot_ids = [s.id for s in db.query(models.Shot).join(models.Task).filter(models.Task.assigned_to == actor_id).all()]

    query = db.query(models.UserMessage)
    if my_shot_ids:
        query = query.filter(models.UserMessage.shot_id.in_(my_shot_ids))
    else:
        query = query.filter(models.UserMessage.author_id == actor_id)

    if since:
        query = query.filter(models.UserMessage.created_at >= since)

    msgs = query.order_by(models.UserMessage.created_at.desc()).limit(100).all()
    if not msgs:
        return []
    user_ids = {m.author_id for m in msgs}
    users = db.query(models.User).filter(models.User.id.in_(user_ids)).all()
    user_name_map = {u.id: ((u.full_name or '').strip() or (u.username or '').strip() or None) for u in users}
    user_username_map = {u.id: u.username for u in users}
    user_email_map = {u.id: u.email for u in users}
    result = []
    for m in msgs:
        item = schemas.UserMessage.model_validate(m)
        item.author_name = user_name_map.get(m.author_id)
        item.author_username = user_username_map.get(m.author_id)
        item.author_email = user_email_map.get(m.author_id)
        result.append(item)
    return result

@router.get("/me/dm/threads")
def get_my_dm_threads(
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    # Use ORM to fetch distinct thread_ids for the current actor
    dm_threads = db.query(models.DirectMessage.thread_id).filter(
        (models.DirectMessage.sender_id == actor_id) | (models.DirectMessage.recipient_id == actor_id)
    ).distinct().all()
    dm_tids = [row[0] for row in dm_threads]
    
    # actor_idが参加するDMスレッド(3人以上)のthread_idを取得
    g_tids_rows = db.query(models.DmThreadParticipant.thread_id).filter(
        models.DmThreadParticipant.user_id == actor_id
    ).distinct().all()
    g_tids = [row[0] for row in g_tids_rows]

    all_tids = list(set(dm_tids + g_tids))
    if not all_tids:
        return []

    dms = db.query(models.DirectMessage).filter(
        models.DirectMessage.thread_id.in_(all_tids)
    ).order_by(models.DirectMessage.created_at.desc()).all()

    # 各thread_idの参加者を取得
    group_participants = {}
    for tid in g_tids:
        members = db.query(models.DmThreadParticipant.user_id).filter(
            models.DmThreadParticipant.thread_id == tid
        ).all()
        group_participants[tid] = set(uid for (uid,) in members)
                
    threads = {}
    for dm in dms:
        tid = dm.thread_id
        if tid not in threads:
            if tid >= 10000000:
                p_ids = list(group_participants.get(tid, {dm.sender_id, dm.recipient_id}))
            else:
                p1 = tid // 10000
                p2 = tid % 10000
                p_ids = [p1, p2]
                
            participants_info = []
            for pid in sorted(list(set(p_ids))):
                if pid == actor_id:
                    participants_info.append({"user_id": actor_id, "name": "Me"})
                else:
                    user = db.query(models.User).filter(models.User.id == pid).first()
                    name = user.full_name or user.username if user else f"User {pid}"
                    participants_info.append({"user_id": pid, "name": name})
                    
            threads[tid] = {
                "thread_id": tid,
                "participants": participants_info,
                "last_message": dm.body,
                "updated_at": dm.created_at.isoformat()
            }
            
    return list(threads.values())

@router.get("/dm/threads/{thread_id}/messages", response_model=List[schemas.DMMessageResponse])
def get_dm_thread_messages(
    thread_id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    # Thread membership check
    if thread_id >= 10000000:
        member = db.query(models.DmThreadParticipant).filter(
            models.DmThreadParticipant.thread_id == thread_id,
            models.DmThreadParticipant.user_id == actor_id
        ).first()
        if not member:
            raise HTTPException(status_code=403, detail="このスレッドの参加者ではありません")
    else:
        p1 = thread_id // 10000
        p2 = thread_id % 10000
        if actor_id not in (p1, p2):
            raise HTTPException(status_code=403, detail="このスレッドの参加者ではありません")

    messages = db.query(models.DirectMessage).filter(
        models.DirectMessage.thread_id == thread_id
    ).order_by(models.DirectMessage.created_at.asc()).all()
    return messages

@router.post("/dm/threads/{thread_id}/read", response_model=schemas.DMReadResponse)
def mark_dm_thread_read(
    thread_id: int,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    # Thread membership check
    if thread_id >= 10000000:
        member = db.query(models.DmThreadParticipant).filter(
            models.DmThreadParticipant.thread_id == thread_id,
            models.DmThreadParticipant.user_id == actor_id
        ).first()
        if not member:
            raise HTTPException(status_code=403, detail="このスレッドの参加者ではありません")
    else:
        p1 = thread_id // 10000
        p2 = thread_id % 10000
        if actor_id not in (p1, p2):
            raise HTTPException(status_code=403, detail="このスレッドの参加者ではありません")

    unread = db.query(models.DirectMessage).filter(
        models.DirectMessage.thread_id == thread_id,
        models.DirectMessage.sender_id != actor_id,
        models.DirectMessage.read_at == None  # noqa: E711
    ).all()
    now = now_jst_naive()
    for msg in unread:
        msg.read_at = now
    db.commit()
    return {"thread_id": thread_id, "read_count": len(unread)}

@router.get("/me/meeting_tasks", response_model=List[schemas.MeetingTaskResponse])
def get_my_meeting_tasks(
    status: Optional[str] = "pending",
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    user = db.query(models.User).filter(models.User.id == actor_id).first()
    if not user:
        return []
        
    query = db.query(models.MeetingTask)
    if status:
        query = query.filter(models.MeetingTask.status == status)
        
    conditions = []
    if user.full_name:
        conditions.append(models.MeetingTask.assignee_suggestion.contains(user.full_name))
    if user.username:
        conditions.append(models.MeetingTask.assignee_suggestion.contains(user.username))
        
    if conditions:
        query = query.filter(or_(*conditions))
    else:
        return []
        
    return query.all()

@router.get("/me/routines/latest")
def get_latest_routine(
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    latest = db.query(models.Routine).filter(models.Routine.user_id == actor_id).order_by(models.Routine.date.desc()).first()
    
    previous_tasks = []
    if latest:
        return {
            "routine_id": latest.id,
            "condition": latest.condition,
            "ai_priorities": latest.ai_priorities_adopted,
            "previous_tasks": previous_tasks
        }
    return {
        "routine_id": None,
        "condition": None,
        "ai_priorities": [],
        "previous_tasks": []
    }

@router.get("/projects/{project_id}/roles", response_model=schemas.ProjectRolesResponse)
def get_project_roles(
    project_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """プロジェクトのDirector/PMなど制作ロールをまとめて返す。role名→user_id の辞書形式。"""
    _require_project_member(db, current_user, project_id)  # cmd_815 R21(フラグ時のみ)
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="プロジェクトが見つかりません")
    role_entries = db.query(models.ScoreUserRole).filter(
        models.ScoreUserRole.project_id == project_id
    ).all()
    roles: dict = {}
    for entry in role_entries:
        if entry.role not in roles:
            roles[entry.role] = entry.user_id
    return schemas.ProjectRolesResponse(project_id=project_id, roles=roles)


@router.get("/score_user_roles", response_model=List[schemas.ScoreUserRole])
def list_score_user_roles(
    project_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """全てのScore制作ロールを取得。project_id を指定するとそのプロジェクトのみ返す。"""
    query = db.query(models.ScoreUserRole)
    if project_id is not None:
        query = query.filter(models.ScoreUserRole.project_id == project_id)
    return query.all()


@router.post("/score_user_roles", response_model=schemas.ScoreUserRole, status_code=status.HTTP_201_CREATED)
def create_score_user_role(
    payload: schemas.ScoreUserRoleCreate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """Score制作ロールを新規登録。
    409 を返すケース:
      - 同一 (user_id, project_id) が既存 (1 user は 1 project につき 1 role)
      - 同一 (project_id, role) が既存 (1 project は 1 role につき 1 user、director/PM の重複割当防止)
    role は normalize_role() で正規化して保存する(表記ゆれによる UNIQUE 制約すり抜け・
    role.in_(['pm','director']) リテラル比較でのプロジェクト可視性喪失を根治するため)。
    未知の役職表記は 422 で親切に拒否する。
    """
    normalized_role = status_transitions.normalize_role(payload.role)
    if normalized_role is None:
        raise HTTPException(
            status_code=422,
            detail=f"role='{payload.role}' は認識できません。認識可能な役職: {sorted(status_transitions.ROLE_RANK.keys())}",
        )
    existing_user = db.query(models.ScoreUserRole).filter(
        models.ScoreUserRole.user_id == payload.user_id,
        models.ScoreUserRole.project_id == payload.project_id
    ).first()
    if existing_user:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="この user_id + project_id の組み合わせは既に登録されています")
    if normalized_role in ('director', 'pm', 'lead'):
        existing_role = db.query(models.ScoreUserRole).filter(
            models.ScoreUserRole.project_id == payload.project_id,
            models.ScoreUserRole.role == normalized_role
        ).first()
        if existing_role:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"project_id={payload.project_id} には既に role='{normalized_role}' の担当者 (user_id={existing_role.user_id}) が割り当てられています。先に既存割当を削除・変更してください。",
            )
    new_role = models.ScoreUserRole(
        user_id=payload.user_id,
        project_id=payload.project_id,
        role=normalized_role
    )
    db.add(new_role)
    db.commit()
    db.refresh(new_role)
    return new_role


@router.patch("/score_user_roles/{role_id}", response_model=schemas.ScoreUserRole)
def update_score_user_role(
    role_id: int,
    payload: schemas.ScoreUserRoleUpdate,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """Score制作ロールのroleフィールドを変更。
    role は normalize_role() で正規化して保存する。未知の役職表記は 422。
    変更後の (project_id, role) が別レコードと衝突する場合は 409。
    """
    target = db.query(models.ScoreUserRole).filter(models.ScoreUserRole.id == role_id).first()
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定されたロール割当が見つかりません")
    normalized_role = status_transitions.normalize_role(payload.role)
    if normalized_role is None:
        raise HTTPException(
            status_code=422,
            detail=f"role='{payload.role}' は認識できません。認識可能な役職: {sorted(status_transitions.ROLE_RANK.keys())}",
        )
    if normalized_role != target.role and normalized_role in ('director', 'pm', 'lead'):
        conflict = db.query(models.ScoreUserRole).filter(
            models.ScoreUserRole.project_id == target.project_id,
            models.ScoreUserRole.role == normalized_role,
            models.ScoreUserRole.id != role_id,
        ).first()
        if conflict:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"project_id={target.project_id} には既に role='{normalized_role}' の担当者 (user_id={conflict.user_id}) が割り当てられています",
            )
    target.role = normalized_role
    db.commit()
    db.refresh(target)
    return target


@router.delete("/score_user_roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_score_user_role(
    role_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user)
):
    """Score制作ロール割当を削除"""
    target = db.query(models.ScoreUserRole).filter(models.ScoreUserRole.id == role_id).first()
    if not target:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定されたロール割当が見つかりません")
    db.delete(target)
    db.commit()


@router.post("/reference_materials", response_model=schemas.ReferenceMaterial, status_code=status.HTTP_201_CREATED)
def create_reference_material(
    payload: schemas.ReferenceMaterialCreate,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_id_for_write_eps)
):
    """参考資料を新規登録"""
    created_by = actor_id if payload.created_by is None else payload.created_by
    new_material = models.ReferenceMaterial(
        shot_id=payload.shot_id,
        task_id=payload.task_id,
        title=payload.title,
        media_type=payload.media_type,
        file_path=payload.file_path,
        created_by=created_by,
        created_at=now_jst_naive()
    )
    try:
        db.add(new_material)
        db.commit()
        db.refresh(new_material)
    except Exception as e:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"参考資料の DB 保存に失敗しました: {e}"
        )
    return new_material


@router.get("/me/reference_materials", response_model=List[schemas.ReferenceMaterial])
def get_my_reference_materials(
    shot_id: Optional[int] = Query(None),
    task_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    """参考資料一覧を取得"""
    query = db.query(models.ReferenceMaterial)
    if shot_id is not None:
        query = query.filter(models.ReferenceMaterial.shot_id == shot_id)
    if task_id is not None:
        query = query.filter(models.ReferenceMaterial.task_id == task_id)
    return query.all()


@router.post("/score/change-password", response_model=dict)
def change_password_from_score(
    password_data: schemas.UserPasswordChange,
    db: Session = Depends(get_db),
    actor_id: int = Depends(get_actor_user_id)
):
    """将来的にScoreからログインユーザーのパスワード変更を受け付けるための受け口API"""
    user = db.query(models.User).filter(models.User.id == actor_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="ユーザーが見つかりません")
        
    if not security.verify_password(password_data.current_password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="現在のパスワードが正しくありません。"
        )
        
    user.hashed_password = security.get_password_hash(password_data.new_password)
    db.add(user)
    db.commit()
    db.refresh(user)
    return {"status": "ok", "message": "パスワードを更新しました。"}


