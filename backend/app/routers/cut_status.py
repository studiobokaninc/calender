"""cmd_822: 球の所在(作業側/社内確認/先方)・『返答待ち』・次の版/前回出荷の版の口。

- 書込 `/api/cut-status/ball`・`/api/cut-status/submissions`: 旗 CUT_STATUS_WRITE_ENABLED(既定 off=404=口の存在を出さぬ)。
  CUT_STATUS_WRITE_PROJECT_IDS(空=旗 on で全案件・値=列挙の案件のみ・対象外の案件は 404)。
  cmd_823 R90: 提出の記録は task の担当者も己が task に限り可(立てられる球は internal_review のみ・省略時も internal_review)。球の口 set_ball は PM 以上のまま。
  記録者は consensus と同じ解決(JWT、または CASPER_WRITE_TOKEN+X-Actor-User-Id)。許す人=admin か対象の案件の PM・Lead 以上
  (名乗った人の役職で見る・書込鍵だけでは通らぬ)。task.status 等へは連動せぬ(読む側で導くのみ)。
- 読取 `GET /api/readonly/projects/{project_id}/cut-status`: 旗なし(追加のみ・新しい口)。認可と閲覧の絞りは timeline と同じ。
"""
import logging
import re
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import attachment_check as _ac
from .. import cut_status as cs
from .. import models
from ..database import get_db
from ..timezone import now_jst_naive
from . import consensus as _c
from .readonly import _timeline_viewer
from .score import _env_on, _normalize_asset_version, _require_project_member

logger = logging.getLogger(__name__)


def _write_gate():
    """旗 off の間は口の存在を出さぬ(auth より先に評価される=ルーターの dependencies)。"""
    if not _env_on("CUT_STATUS_WRITE_ENABLED"):
        raise HTTPException(status_code=404, detail="Not Found")


router = APIRouter(prefix="/api/cut-status", tags=["cut-status"], dependencies=[Depends(_write_gate)])
readonly_router = APIRouter(tags=["cut-status"])


# ---- 書込の共通 -----------------------------------------------------------------------------------------------------

def _project_gate(project_id: Optional[int]) -> None:
    """CUT_STATUS_WRITE_PROJECT_IDS の絞り: 対象外の案件は旗 off と同じ 404(口の存在を出さぬ)。"""
    if not cs.write_enabled_for(project_id):
        raise HTTPException(status_code=404, detail="Not Found")


def _is_assignee(db: Session, actor: "_c._Actor", task) -> bool:
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    return u is not None and bool(u.is_active) and task is not None and task.assigned_to == u.id


def _may_write(db: Session, actor: "_c._Actor", project_id: Optional[int]) -> bool:
    """admin、または対象の案件の PM・Lead 以上(名乗った人の役職で見る)。案件が解けぬ(None)なら admin のみ。"""
    u = db.query(models.User).filter(models.User.id == actor.user_id).first()
    if u is None or not u.is_active:
        return False
    if u.role == "admin":
        return True
    return _c._is_pm_or_above(db, u.id, project_id) if project_id else False


def _relay_log(actor, what: str, target: str, ident) -> None:
    logger.info("cut-status %s: actor=%s target=%s id=%s trusted=%s", what, actor.user_id, target, ident, actor.trusted)


class BallBody(BaseModel):
    target: str = Field(..., description="retake | post | delivery")
    id: int
    ball: Optional[str] = Field(None, description="worker | internal_review | client | null(=不明に戻す)")
    note: Optional[str] = Field(None, max_length=500, description="記録のみ(ログに残す・保存はせぬ)")


class SubmissionBody(BaseModel):
    task_id: int
    version: str = Field(..., min_length=1, max_length=200)
    shipped_at: Optional[datetime] = None
    asset_id: Optional[int] = None
    ball: Optional[str] = None
    memo: Optional[str] = Field(None, max_length=4000)


def _clean_ball(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    s = v.strip().lower()
    if not s:
        return None            # 空は NULL(不明)に正規化
    if s not in cs.BALLS:
        raise _c._unprocessable(f"ball は {list(cs.BALLS)} のいずれか(または null)で指定してください")
    return s


def _delivery_out(d) -> dict:
    return {
        "id": d.id, "task_id": d.task_id, "status": d.status, "qc_status": d.qc_status, "memo": d.memo,
        "created_by": d.created_by, "created_at": d.created_at,
        "version": d.version, "asset_id": d.asset_id, "shipped_at": d.shipped_at, **cs.ball_fields(d),
    }


@router.post("/ball")
async def set_ball(
    body: BallBody,
    db: Session = Depends(get_db),
    actor: "_c._Actor" = Depends(_c.get_consensus_actor),
):
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    target = (body.target or "").strip().lower()
    ball = _clean_ball(body.ball)
    if target == "retake":
        row = db.query(models.Retake).filter(models.Retake.id == body.id).first()
        if row is None:
            raise HTTPException(status_code=404, detail="リテイクが見つかりません")
        shot = db.query(models.Shot).filter(models.Shot.id == row.shot_id).first() if row.shot_id else None
        project_id = shot.project_id if shot else None
    elif target == "post":
        row = db.query(models.ProjectPost).filter(models.ProjectPost.id == body.id).first()
        if row is None:
            raise HTTPException(status_code=404, detail="投稿が見つかりません")
        project_id = row.project_id
    elif target == "delivery":
        row = db.query(models.Delivery).filter(models.Delivery.id == body.id).first()
        if row is None:
            raise HTTPException(status_code=404, detail="提出が見つかりません")
        task = db.query(models.Task).filter(models.Task.id == row.task_id).first()
        project_id = task.project_id if task else None
    else:
        raise _c._unprocessable("target は retake | post | delivery のいずれかです")
    _project_gate(project_id)
    if not _may_write(db, actor, project_id):
        raise HTTPException(status_code=403, detail="球を書けるのは、案件の PM・Lead 以上か管理者のみです")
    if target == "retake" and row.status == "closed":
        raise HTTPException(status_code=409, detail="closed のリテイクの球は書き換えられません")
    changed = (row.ball != ball)
    if changed:
        now = now_jst_naive()
        row.ball, row.ball_by, row.ball_at = ball, actor.user_id, now
        if target in ("retake", "post"):
            row.updated_at = now
        db.commit()
        db.refresh(row)
        _relay_log(actor, "ball", target, body.id)
    out = {"target": target, "id": body.id, "project_id": project_id, "changed": changed, **cs.ball_fields(row)}
    if target == "retake":
        out["awaiting_reply"] = cs.card_awaiting_reply(row.status, row.ball)
    elif target == "post":
        out["awaiting_reply"] = cs.card_awaiting_reply(None, row.ball)
    return out


_BAD_VERSION_RE = re.compile(r"[/\\:\x00-\x1f\x7f]")


@router.post("/submissions")
async def record_submission(
    body: SubmissionBody,
    response: Response,
    db: Session = Depends(get_db),
    actor: "_c._Actor" = Depends(_c.get_consensus_actor),
):
    _c._require_active_user(db, actor.user_id, "記録者", required=True)
    task = db.query(models.Task).filter(models.Task.id == body.task_id).first()
    if task is None:
        raise HTTPException(status_code=404, detail="task が見つかりません")
    _project_gate(task.project_id)
    pm_level = _may_write(db, actor, task.project_id)
    if not pm_level and not _is_assignee(db, actor, task):   # R90: task の担当者は己が担当の task の提出の記録に限り書ける
        raise HTTPException(status_code=403, detail="提出を記録できるのは、その task の担当者か、案件の PM・Lead 以上か管理者のみです")
    version = (body.version or "").strip()
    if not version or len(version) > 50:
        raise _c._unprocessable("version は 1〜50 字で指定してください")
    if _BAD_VERSION_RE.search(version) or ".." in version or version.lower().startswith("http"):
        raise _c._unprocessable("version に URL・パス区切り・制御文字は使えません")
    ball = _clean_ball(body.ball)
    if ball is None:
        ball = cs.BALL_INTERNAL      # amendment_3(i): 省いた時は社内確認の球を立てる
    elif not pm_level and ball != cs.BALL_INTERNAL:
        raise HTTPException(status_code=403, detail="担当者が提出の記録で立てられる球は internal_review のみです(先方・作業側は PM・Lead 以上)")
    memo = _c._clean(body.memo)
    if body.shipped_at is not None and body.shipped_at > now_jst_naive() + timedelta(days=1):
        raise _c._unprocessable("shipped_at は未来にできません(猶予 1 日)")
    if body.asset_id is not None:
        asset = db.query(models.Asset).filter(models.Asset.id == body.asset_id).first()
        if asset is None or asset.task_id != task.id:
            raise _c._unprocessable("asset_id が存在しない、または同じ task の物ではありません")
    norm = _normalize_asset_version(version)
    for d in db.query(models.Delivery).filter(models.Delivery.task_id == task.id, models.Delivery.version.isnot(None)).all():
        if _normalize_asset_version(d.version) == norm:
            same = (d.shipped_at == body.shipped_at and d.asset_id == body.asset_id and d.ball == ball and (d.memo or None) == memo)
            if not same:
                raise HTTPException(status_code=409, detail="同じ task・同じ版の提出が、中身の異なる形で既に記録されています")
            response.status_code = status.HTTP_200_OK
            return _delivery_out(d)
    now = now_jst_naive()
    d = models.Delivery(
        task_id=task.id, status="submitted", qc_status=None, memo=memo, created_by=actor.user_id, created_at=now,
        version=version, asset_id=body.asset_id, shipped_at=body.shipped_at,
        ball=ball, ball_by=actor.user_id, ball_at=now,
    )
    db.add(d)
    db.commit()
    db.refresh(d)
    _relay_log(actor, "submission", "delivery", d.id)
    response.status_code = status.HTTP_201_CREATED
    return _delivery_out(d)


# ---- 読取: カット単位の一枚 -------------------------------------------------------------------------------------------

_SCAN_BATCH = 200
_SCAN_LIMIT = 5000   # awaiting_reply=1 で絞る時に 1 リクエストで走査する task の上限(超えたら cursor で続き)


def _shot_task_rows(db: Session, project_id: int, shot_id: Optional[int], shot_code: Optional[str], after_id: int, n: int):
    q = (db.query(models.Task, models.Shot)
         .join(models.Shot, models.Task.shot_id == models.Shot.id)
         .filter(models.Task.project_id == project_id, models.Shot.is_deleted == False, models.Task.id > after_id))  # noqa: E712
    if shot_id is not None:
        q = q.filter(models.Shot.id == shot_id)
    if shot_code:
        q = q.filter(models.Shot.shot_code == shot_code)
    return q.order_by(models.Task.id.asc()).limit(n).all()


def _build_rows(db: Session, pairs, viewer, project_id: int, now: datetime, budget: Optional["_ac.Budget"]) -> List[dict]:
    from . import consensus as _consensus
    from . import project_posts as _pp
    task_ids = [t.id for t, _ in pairs]
    shot_ids = sorted({s.id for _, s in pairs})
    deliveries: Dict[int, list] = {}
    for d in db.query(models.Delivery).filter(models.Delivery.task_id.in_(task_ids)).all():
        deliveries.setdefault(d.task_id, []).append(d)
    retakes_by: Dict[int, list] = {}
    for r in db.query(models.Retake).filter(models.Retake.task_id.in_(task_ids)).all():
        retakes_by.setdefault(r.task_id, []).append(r)
    posts_by: Dict[int, list] = {}
    pq = db.query(models.ProjectPost).filter(models.ProjectPost.project_id == project_id, models.ProjectPost.task_id.in_(task_ids),
                                              models.ProjectPost.kind == "fb")
    if viewer is not None:
        clause = _pp._visible_clause(db, viewer)
        if clause is not None:
            pq = pq.filter(clause)
        posts = pq.all()
    elif _consensus.parties_only_enabled():
        posts = []          # 識別の無い読み手には案件の投稿を出さぬ(timeline と同じ)
    else:
        posts = pq.all()
    for p in posts:
        posts_by.setdefault(p.task_id, []).append(p)
    status_times: Dict[int, List[datetime]] = {}
    for tid, at in (db.query(models.TaskStatusHistory.task_id, models.TaskStatusHistory.changed_at)
                    .filter(models.TaskStatusHistory.task_id.in_(task_ids),
                            models.TaskStatusHistory.status.in_([models.TaskStatus.CLIENT_AP, models.TaskStatus.COMPLETED])).all()):
        if at is not None:
            status_times.setdefault(tid, []).append(at)
    assets: Dict[tuple, list] = {}
    for a in db.query(models.Asset).filter(models.Asset.task_id.in_(task_ids)).all():
        assets.setdefault((a.shot_id, a.task_id), []).append(a)
    any_rt_flag = cs.any_retake_ends_wait_on(project_id)   # cmd_828: 旗 off / 絞り外 / 書込旗 off は False=従来どおり
    out = []
    for t, s in pairs:
        raw_status = t.status.value if hasattr(t.status, "value") else t.status
        rts = retakes_by.get(t.id, [])
        open_r = [r for r in rts if r.status in cs.OPEN_STATUSES]
        open_p = posts_by.get(t.id, [])
        cards = ([{"kind": "retake", "id": r.id, "ball": r.ball} for r in open_r]
                 + [{"kind": "post", "id": p.id, "ball": p.ball} for p in open_p])
        fb_times = [(r.received_at or r.created_at) for r in rts if r.source == "client_fb"]
        aw = cs.derive_awaiting(deliveries.get(t.id, []), cards, fb_times, status_times.get(t.id, []), now,
                                retake_times=[r.created_at for r in rts], any_retake_ends_wait=any_rt_flag)
        row = {
            "shot_id": s.id, "shot_code": s.shot_code, "seq_code": s.seq_code,
            "task_id": t.id, "task_name": t.name, "task_type": t.type, "task_status": raw_status,
            "ball": _latest_delivery_ball(deliveries.get(t.id, [])),
            **aw,
            "version": cs.version_section(assets.get((s.id, t.id), []), deliveries.get(t.id, [])),
            "open_cards": len(open_r) + len(open_p),
        }
        if budget is not None:
            checks = []
            for r in open_r:
                checks.extend(_ac.check_card_attachments(r.attachments, budget) or [])
            for p in open_p:
                checks.extend(_ac.check_card_attachments(p.attachments, budget) or [])
            row["attachments_summary"] = _ac.summarize(checks)
        out.append(row)
    return out


def _latest_delivery_ball(deliveries: list) -> dict:
    """最新の提出の球(提出が無ければ NULL=不明)。"""
    if not deliveries:
        return {"ball": None, "ball_label": cs.BALL_UNKNOWN_LABEL, "ball_by": None, "ball_at": None, "delivery_id": None}
    d = max(deliveries, key=lambda x: (x.created_at or datetime.min, x.id))
    return {**cs.ball_fields(d), "delivery_id": d.id}


# ---- cmd_826: group=shot(1 カット 1 行)--------------------------------------------------------------------------------
_SCAN_LIMIT_SHOTS = 1000   # awaiting_reply=1 の時に 1 リクエストで走査するカット数の上限(超えたら cursor で続き)
_SHOT_CURSOR_RE = re.compile(r"^s(\d+)$")


def _shot_page(db: Session, project_id: int, shot_id: Optional[int], shot_code: Optional[str], after_sid: int, n: int):
    """task を 1 本以上持つ(=既存の inner join と同じ)・削除されておらぬ shot を shot.id 昇順で n 件。"""
    has_task = db.query(models.Task.id).filter(models.Task.shot_id == models.Shot.id, models.Task.project_id == project_id).exists()
    q = db.query(models.Shot).filter(models.Shot.project_id == project_id, models.Shot.is_deleted == False,  # noqa: E712
                                     models.Shot.id > after_sid, has_task)
    if shot_id is not None:
        q = q.filter(models.Shot.id == shot_id)
    if shot_code:
        q = q.filter(models.Shot.shot_code == shot_code)
    return q.order_by(models.Shot.id.asc()).limit(n).all()


def _roll_shots(db: Session, shots, project_id: int, viewer, now: datetime, budget) -> List[dict]:
    """shots(Shot 行)をカット行へ。task は 200 本ずつ既存 _build_rows へ(SQLite の変数上限を避ける)。"""
    shot_by_id = {s.id: s for s in shots}
    tasks = (db.query(models.Task).filter(models.Task.project_id == project_id, models.Task.shot_id.in_(list(shot_by_id)))
             .order_by(models.Task.id.asc()).all())
    rows_by_task: Dict[int, dict] = {}
    deliveries: Dict[int, list] = {}
    for i in range(0, len(tasks), _SCAN_BATCH):
        chunk = tasks[i:i + _SCAN_BATCH]
        for r in _build_rows(db, [(t, shot_by_id[t.shot_id]) for t in chunk], viewer, project_id, now, budget):
            rows_by_task[r["task_id"]] = r
        for d in db.query(models.Delivery).filter(models.Delivery.task_id.in_([t.id for t in chunk])).all():
            deliveries.setdefault(d.task_id, []).append(d)
    # 名前で書かれた dependsOn の解決(同案件内の完全一致が 1 本だけの時のみ)
    need = {n for t in tasks for n in cs.dep_name_candidates(t.dependsOn)}
    name_index: Dict[str, List[int]] = {}
    if need:
        for tid, nm in db.query(models.Task.id, models.Task.name).filter(models.Task.project_id == project_id).all():
            if nm is not None and nm.strip() in need:
                name_index.setdefault(nm.strip(), []).append(tid)
    by_shot: Dict[int, list] = {}
    for t in tasks:
        by_shot.setdefault(t.shot_id, []).append(t)
    out = []
    for s in shots:
        ts = by_shot.get(s.id, [])
        out.append(cs.cut_rollup(
            {"id": s.id, "shot_code": s.shot_code, "seq_code": s.seq_code},
            [{"id": t.id, "dependsOn": t.dependsOn} for t in ts],
            [rows_by_task[t.id] for t in ts], deliveries, name_index))
    return out


def _cut_rollup_response(db: Session, project, viewer, shot_id, shot_code, awaiting_reply, check_attachments, limit, cursor):
    project_id = project.id
    after = 0
    if cursor:
        m = _SHOT_CURSOR_RE.match(cursor)
        if not m:
            raise HTTPException(status_code=400, detail="cursor が不正です")
        after = int(m.group(1))
    want = (awaiting_reply == 1)
    budget = None
    att_status = None
    if check_attachments == 1:
        if _ac.enabled():
            budget = _ac.Budget()
        else:
            att_status = "disabled"
    now = now_jst_naive()
    items: List[dict] = []
    scanned = 0
    last_id = after
    exhausted = False
    while True:
        need = _SCAN_BATCH if want else min(_SCAN_BATCH, limit - len(items))
        shots = _shot_page(db, project_id, shot_id, shot_code, last_id, need)
        if not shots:
            exhausted = True
            break
        built = _roll_shots(db, shots, project_id, viewer, now, budget)
        for s, cut in zip(shots, built):
            last_id = s.id
            scanned += 1
            if want and cut["awaiting_reply"] is not True:
                continue
            items.append(cut)
            if len(items) >= limit:
                break
        if len(items) >= limit:
            break
        if len(shots) < need:
            exhausted = True
            break
        if want and scanned >= _SCAN_LIMIT_SHOTS:
            break
    more = False
    if not exhausted:
        more = bool(_shot_page(db, project_id, shot_id, shot_code, last_id, 1))
    out = {
        "project_id": project_id, "project_client_ref": project.client_ref, "group": "shot", "total_returned": len(items),
        "items": items, "next_cursor": f"s{last_id}" if more else None,
        "ball_vocabulary": {k: cs.BALL_LABELS[k] for k in cs.BALLS},
    }
    if check_attachments == 1:
        out["attachments_check_status"] = att_status if att_status else (budget.status if budget else "disabled")
    return jsonable_encoder(out)


def _register_readonly():
    @readonly_router.get("/api/readonly/projects/{project_id}/cut-status")
    def get_project_cut_status(
        project_id: int,
        shot_id: Optional[int] = Query(default=None),
        shot_code: Optional[str] = Query(default=None, description="カット名で絞る(管理 No=project.client_ref と併せて鍵にできる)"),
        awaiting_reply: Optional[int] = Query(default=None, description="1=返答待ち(awaiting_reply=true)の行だけ"),
        check_attachments: int = Query(default=0, ge=0, le=1, description="1=開いているカードの添付の在否の件数を足す(旗 ATTACHMENT_FS_CHECK_ENABLED が on の時のみ)"),
        limit: int = Query(default=100, ge=1, le=200),
        cursor: Optional[str] = Query(default=None, description="続きから。直前の応答の next_cursor をそのまま指定"),
        group: Optional[str] = Query(default=None, pattern="^shot$", description="shot=1 カット 1 行の集約(cmd_826)。省けば従来の 1 task 1 行"),
        viewer: Optional[models.User] = Depends(_timeline_viewer),
        db: Session = Depends(get_db),
    ):
        project = db.query(models.Project).filter(models.Project.id == project_id).first()
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        if viewer is not None:
            _require_project_member(db, viewer, project_id)   # 絞りが on の時のみ効く
        if group == "shot":
            return _cut_rollup_response(db, project, viewer, shot_id, shot_code, awaiting_reply, check_attachments, limit, cursor)
        after = 0
        if cursor:
            try:
                after = int(cursor)
            except ValueError:
                raise HTTPException(status_code=400, detail="cursor が不正です")
        want = (awaiting_reply == 1)
        budget = None
        att_status = None
        if check_attachments == 1:
            if _ac.enabled():
                budget = _ac.Budget()
            else:
                att_status = "disabled"
        now = now_jst_naive()
        rows: List[dict] = []
        scanned = 0
        last_id = after
        exhausted = False
        while True:
            need = _SCAN_BATCH if want else min(_SCAN_BATCH, limit - len(rows))
            batch = _shot_task_rows(db, project_id, shot_id, shot_code, last_id, need)
            if not batch:
                exhausted = True
                break
            built = _build_rows(db, batch, viewer, project_id, now, budget)
            for (t, _s), r in zip(batch, built):
                last_id = t.id
                scanned += 1
                if want and r["awaiting_reply"] is not True:
                    continue
                rows.append(r)
                if len(rows) >= limit:
                    break
            if len(rows) >= limit:
                break
            if len(batch) < need:
                exhausted = True
                break
            if want and scanned >= _SCAN_LIMIT:
                break
        more = False
        if not exhausted:
            more = db.query(models.Task.id).join(models.Shot, models.Task.shot_id == models.Shot.id).filter(
                models.Task.project_id == project_id, models.Shot.is_deleted == False, models.Task.id > last_id).first() is not None  # noqa: E712
        out = {
            "project_id": project_id, "project_client_ref": project.client_ref, "total_returned": len(rows),
            "items": rows, "next_cursor": str(last_id) if more else None,
            "ball_vocabulary": {k: cs.BALL_LABELS[k] for k in cs.BALLS},
        }
        if check_attachments == 1:
            out["attachments_check_status"] = att_status if att_status else (budget.status if budget else "disabled")
        return jsonable_encoder(out)


_register_readonly()
