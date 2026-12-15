"""
カレンダーAI予測・提案サービス (cmd_568 / MVP)

役割:
  既存 tasks/shots テーブルから集計統計を抽出する。
  （LLM による AI インサイト・担当者推薦は、LLM サーバーを使わない方針のため削除した）
"""
import logging
from typing import Dict, Any, Optional

from sqlalchemy.orm import Session

from .. import models
from ..timezone import now_jst_naive
from ..status_meta import COMPLETED_STATUSES, HELD_STATUSES

logger = logging.getLogger(__name__)

# task_status_redesign_v2: 完了カテゴリ {ap, client_ap, deliver}
_DONE_STATUSES = {models.TaskStatus.AP, models.TaskStatus.CLIENT_AP, models.TaskStatus.DELIVER}
_IN_PROGRESS_STATUS = models.TaskStatus.WIP


def _status_value(st) -> Optional[str]:
    if st is None:
        return None
    return (st.value if hasattr(st, "value") else str(st)).lower()


def _is_delayed(task, now) -> bool:
    """遅延判定 (§2): 期日超過 かつ 未完了 かつ 非待機(wt/omit以外)。"""
    if task.due_date is None:
        return False
    sv = _status_value(task.status)
    if sv in COMPLETED_STATUSES or sv in HELD_STATUSES:
        return False
    try:
        return task.due_date < now
    except TypeError:
        return False


def get_task_completion_stats(
    db: Session,
    project_id: Optional[int] = None,
    task_type: Optional[str] = None,
) -> Dict[str, Any]:
    """
    tasks テーブルから担当者別・種別別・優先度別の集計統計を返す。
    新規テーブル・マイグレーション不要。既存データのみ使用。
    """
    query = db.query(models.Task).filter(models.Task.display_status == "online")
    if project_id is not None:
        query = query.filter(models.Task.project_id == project_id)
    if task_type:
        query = query.filter(models.Task.type == task_type)

    tasks = query.limit(2000).all()

    by_assignee: Dict[int, Dict] = {}
    by_type: Dict[str, int] = {}
    by_priority: Dict[str, int] = {}
    total_progress = 0
    progress_count = 0
    total_delayed = 0

    _now = now_jst_naive()
    for t in tasks:
        st = t.status if isinstance(t.status, models.TaskStatus) else None
        delayed = _is_delayed(t, _now)
        if delayed:
            total_delayed += 1

        # 担当者別集計
        if t.assigned_to:
            if t.assigned_to not in by_assignee:
                by_assignee[t.assigned_to] = {
                    "user_id": t.assigned_to,
                    "total": 0,
                    "completed": 0,
                    "in_progress": 0,
                    "delayed": 0,
                    "todo": 0,
                }
            by_assignee[t.assigned_to]["total"] += 1
            if st in _DONE_STATUSES:
                by_assignee[t.assigned_to]["completed"] += 1
            elif delayed:
                by_assignee[t.assigned_to]["delayed"] += 1
            elif st == _IN_PROGRESS_STATUS:
                by_assignee[t.assigned_to]["in_progress"] += 1
            else:
                by_assignee[t.assigned_to]["todo"] += 1

        # 種別別
        tp = t.type or "other"
        by_type[tp] = by_type.get(tp, 0) + 1

        # 優先度別
        pr = (t.priority.value if hasattr(t.priority, "value") else str(t.priority)) if t.priority else "unknown"
        by_priority[pr] = by_priority.get(pr, 0) + 1

        # 進捗
        if t.progress is not None:
            total_progress += t.progress
            progress_count += 1

    # ユーザー名解決
    user_ids = list(by_assignee.keys())
    users = db.query(models.User).filter(models.User.id.in_(user_ids)).all() if user_ids else []
    user_map = {u.id: (u.full_name or u.username or f"User#{u.id}") for u in users}

    assignee_stats = []
    for uid, data in by_assignee.items():
        data["name"] = user_map.get(uid, f"User#{uid}")
        data["completion_rate"] = (
            round(data["completed"] / data["total"] * 100, 1) if data["total"] > 0 else 0
        )
        assignee_stats.append(data)
    assignee_stats.sort(key=lambda x: x["total"], reverse=True)

    return {
        "total_tasks": len(tasks),
        "avg_progress": round(total_progress / progress_count, 1) if progress_count > 0 else 0,
        "by_assignee": assignee_stats[:20],
        "by_type": by_type,
        "by_priority": by_priority,
        "total_delayed": total_delayed,
    }
