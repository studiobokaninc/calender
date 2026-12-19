"""リテイクと task 状態の連動(cmd_809 R14 / R08 / R11 の導出)。

- apply_qc_fb_from_retake (R14-B): create_retake が task_id を受けたら Calendar 自身が同一取引の中で
  task を qc_fb へ替える。役職の関(TASK_TRANSITION_ENFORCE)を通さぬ内部の書き込み。履歴に change_source='score_retake'。
- actor_has_open_retake_for_task (R14-A): 同じ task に同じ actor が作った open のリテイクが在る時だけ、
  update_task の qc_fb 遷移の役職検査を免除する。時間の窓は使わぬ(軍師F3)。
- close_internal_retakes_on_ap / close_superseded_retakes (R08 社内QC側): ap・後継発令で closed。
  先方FB(client_fb)の client_ap/deliver 閉じは数待ちゆえ作らぬ。
- derive_stage (R11): 段は読む時に導出し列に持たぬ。

★どの関数も commit しない。呼び出し側の取引に乗せること(巻き戻りと同一 commit を保つため)。
"""
from __future__ import annotations

from typing import Iterable, Optional

from sqlalchemy.orm import Session

from . import models, schemas
from .timezone import now_jst_naive

SOURCE_INTERNAL = "internal_qc"
OPEN_STATUSES = ("open", "in_progress")


def _canonical_status(task: models.Task) -> Optional[str]:
    raw = task.status.value if hasattr(task.status, "value") else task.status
    return schemas.canonicalize_task_status(raw) if raw is not None else None


def actor_has_open_retake_for_task(db: Session, actor_id: Optional[int], task_id: Optional[int]) -> bool:
    """R14-A: 同じ task に、同じ actor が作った open のリテイク(社内QC)が在るか。"""
    if not actor_id or not task_id:
        return False
    return db.query(models.Retake.id).filter(
        models.Retake.task_id == task_id,
        models.Retake.created_by == actor_id,
        models.Retake.status.in_(OPEN_STATUSES),
        models.Retake.source == SOURCE_INTERNAL,
    ).first() is not None


def apply_qc_fb_from_retake(db: Session, task: models.Task, actor_id: Optional[int]) -> bool:
    """R14-B: task を qc_fb へ替える(既に qc_fb なら何もせぬ)。commit はせぬ。替えたら True。"""
    from .crud import tasks as crud_tasks  # 循環 import 回避

    from_canon = _canonical_status(task)
    if from_canon == "qc_fb":
        return False
    now = now_jst_naive()
    original_status_val = (task.status.value if hasattr(task.status, "value") else str(task.status)).lower()
    task.status = models.TaskStatus.QC_FB
    task.updated_at = now
    # 完了カテゴリからの差し戻しなら completed_at をリセット(update_task と同じ規則)
    if from_canon in crud_tasks._COMPLETED_STATUSES:
        task.completed_at = None
    db.add(models.TaskStatusHistory(
        task_id=task.id,
        status=models.TaskStatus.QC_FB,
        changed_at=now,
        changed_by=actor_id,
        change_source="score_retake",
    ))
    try:
        crud_tasks._notify_status_change(db, task, from_canon, "qc_fb", actor_id)
    except Exception:  # 通知の失敗で発令を落とさぬ
        crud_tasks.logger.warning("リテイク由来 qc_fb の通知生成に失敗 (task_id=%s)", task.id)
    if task.shot_id is not None:
        crud_tasks._recalc_shot_status(db, task.shot_id)
    return True


def _close(retake: models.Retake, actor_id: Optional[int], reason: str, now) -> None:
    retake.status = "closed"
    retake.closed_at = now
    retake.closed_by = actor_id
    retake.closed_reason = reason
    retake.updated_at = now
    retake.status_changed_by = actor_id


def close_internal_retakes_on_ap(db: Session, task_id: Optional[int], actor_id: Optional[int]) -> int:
    """R08: task が ap になったら、その task の open な社内QCリテイクを closed(reason=ap)にする。
    先方FB(client_fb)は閉じぬ。task_id の無い既存行は対象外(遡及せぬ)。閉じた件数を返す。"""
    if not task_id:
        return 0
    rows = db.query(models.Retake).filter(
        models.Retake.task_id == task_id,
        models.Retake.source == SOURCE_INTERNAL,
        models.Retake.status.in_(OPEN_STATUSES),
    ).all()
    now = now_jst_naive()
    for r in rows:
        _close(r, actor_id, "ap", now)
    return len(rows)


def close_client_retakes_on_task_status(db: Session, task_id: Optional[int], new_status: Optional[str], actor_id: Optional[int]) -> int:
    """cmd_815 R09(殿判断 12/17 13:45): 先方FB(client_fb)は task が client_ap になったら closed(reason=client_ap)。
    deliver で閉じるのは client_ap を経た行のみ(task の状態履歴に、そのリテイクが届いた時刻以後の client_ap が在る行・reason=deliver)。
    環境変数 RETAKE_CLOSE_CLIENT_FB が 1/true/on/yes の時だけ働く(既定 off=今まで通り閉じぬ。
    案件115 では client_ap・deliver が 0 件ゆえ既定では作らぬ旨の殿判断に沿う)。commit はせぬ。閉じた件数を返す。"""
    import os
    if os.getenv("RETAKE_CLOSE_CLIENT_FB", "").strip().lower() not in ("1", "true", "on", "yes"):
        return 0
    if not task_id or new_status not in ("client_ap", "deliver"):
        return 0
    rows = db.query(models.Retake).filter(
        models.Retake.task_id == task_id,
        models.Retake.source == "client_fb",
        models.Retake.status.in_(OPEN_STATUSES),
    ).all()
    now = now_jst_naive()
    n = 0
    for r in rows:
        if new_status == "deliver":
            base = r.received_at or r.created_at
            q = db.query(models.TaskStatusHistory.id).filter(
                models.TaskStatusHistory.task_id == task_id,
                models.TaskStatusHistory.status == models.TaskStatus.CLIENT_AP,
            )
            if base is not None:
                q = q.filter(models.TaskStatusHistory.changed_at >= base)
            if q.first() is None:
                continue
        _close(r, actor_id, new_status, now)
        n += 1
    return n


def close_superseded_retakes(db: Session, new_retake: models.Retake, actor_id: Optional[int]) -> int:
    """R08: 後継の発令。同じ task・同じ送り手(source)の中で、先の open なリテイクを closed(reason=successor)に。"""
    if not new_retake.task_id:
        return 0
    rows = db.query(models.Retake).filter(
        models.Retake.task_id == new_retake.task_id,
        models.Retake.source == (new_retake.source or SOURCE_INTERNAL),
        models.Retake.status.in_(OPEN_STATUSES),
        models.Retake.id != new_retake.id,
    ).all()
    now = now_jst_naive()
    for r in rows:
        _close(r, actor_id, "successor", now)
    return len(rows)


def derive_stage(retake: models.Retake, task_status: Optional[str]) -> str:
    """R11: 段を読む時に導出する(列に持たぬ)。仮の定義 — 裁定があれば従う。
    closed → closed / 社内QC で task が qc → internal_check_pending(社内確認待ち) /
    先方FB で task が client_ap・deliver・completed → client_reply_pending(先方返答待ち) / 他は retake.status。"""
    if retake.status == "closed":
        return "closed"
    src = retake.source or SOURCE_INTERNAL
    if src == SOURCE_INTERNAL and task_status == "qc":
        return "internal_check_pending"
    if src == "client_fb" and task_status in ("client_ap", "deliver", "completed"):
        return "client_reply_pending"
    return retake.status or "open"


def attach_derived(db: Session, retakes: Iterable[models.Retake]) -> None:
    """一覧の各リテイクに stage(導出)と unresolved_rows(導出)を載せる。一括で task 状態を引く(N+1 回避)。"""
    retakes = list(retakes)
    task_ids = {r.task_id for r in retakes if r.task_id}
    status_by_task = {}
    assignee_by_task = {}
    if task_ids:
        for tid, st, asg in db.query(models.Task.id, models.Task.status, models.Task.assigned_to).filter(models.Task.id.in_(task_ids)).all():
            raw = st.value if hasattr(st, "value") else st
            status_by_task[tid] = schemas.canonicalize_task_status(raw) if raw is not None else None
            assignee_by_task[tid] = asg
    # cmd_818 ⑦: カット名(shot_code)を shot_id から導出して載せる(列は増やさぬ・読む時だけ)。一括で引く。
    shot_ids = {r.shot_id for r in retakes if r.shot_id}
    code_by_shot = {}
    if shot_ids:
        code_by_shot = dict(db.query(models.Shot.id, models.Shot.shot_code).filter(models.Shot.id.in_(shot_ids)).all())
    now = now_jst_naive()
    for r in retakes:
        r.shot_code = code_by_shot.get(r.shot_id)
        r.stage = derive_stage(r, status_by_task.get(r.task_id))
        r.unresolved_rows = unresolved_rows(r)
        r.unacknowledged_days = unacknowledged_days(r, now)
        # R12: task の今の担当(読む時に導く)。task が無ければ発令時の assigned_to
        r.current_assignee_id = assignee_by_task.get(r.task_id, r.assigned_to) if r.task_id else r.assigned_to


def unacknowledged_days(retake: models.Retake, now=None) -> Optional[int]:
    """R07: 受領されぬまま経った日数。受領済み・closed は None。起点は届いた時刻(received_at)、無ければ created_at。"""
    if retake.acknowledged_at is not None or retake.status == "closed":
        return None
    base = retake.received_at or retake.created_at
    if base is None:
        return None
    now = now or now_jst_naive()
    return max(0, (now - base).days)


def unacknowledged_filter(days: int):
    """R07: 一覧の絞り条件(未受領・closed でない・届いてから days 日以上)。"""
    from datetime import timedelta
    from sqlalchemy import func
    cutoff = now_jst_naive() - timedelta(days=days)
    return (
        models.Retake.acknowledged_at.is_(None),
        models.Retake.status != "closed",
        func.coalesce(models.Retake.received_at, models.Retake.created_at) <= cutoff,
    )


def follow_task_assignee(db: Session, task_id: int, old_assignee: Optional[int], new_assignee: Optional[int]) -> int:
    """R12: task の担当が替わった時、open/in_progress のリテイクの assigned_to を追随させる(環境変数
    RETAKE_FOLLOW_TASK_ASSIGNEE が 1/true/on の時だけ・既定 off)。発令時の値が旧担当(または空)と同じ行のみ。
    手で別の人に付けた行は触らぬ。commit はせぬ。更新件数を返す。"""
    import os
    if os.getenv("RETAKE_FOLLOW_TASK_ASSIGNEE", "").strip().lower() not in ("1", "true", "on", "yes"):
        return 0
    if not task_id or old_assignee == new_assignee:
        return 0
    q = db.query(models.Retake).filter(models.Retake.task_id == task_id, models.Retake.status.in_(OPEN_STATUSES))
    now = now_jst_naive()
    n = 0
    for r in q.all():
        if r.assigned_to is None or r.assigned_to == old_assignee:
            r.assigned_to = new_assignee
            r.updated_at = now
            n += 1
    return n


def unresolved_rows(retake: models.Retake) -> int:
    """R06: 未対応の行数(中身のある行のうち resolution_status が resolved でないもの)。閉じぬ・名乗るだけ。"""
    n = 0
    for tc in retake.timecodes:
        has_content = bool((tc.timecode or "").strip() or (tc.comment or "").strip() or tc.paint_image)
        if has_content and tc.resolution_status != "resolved":
            n += 1
    return n
