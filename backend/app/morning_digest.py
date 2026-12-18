"""cmd_816 R47: 始業時まとめの材料(読取専用)。

対応表 queue/reports/816_morning_digest_map.md の『Calendar から引ける物』だけを、件数と該当の一覧で返す。
引けぬ物(合意の跡・未決定事項の解消速度・通知の宛先等)は応答に含めぬ。

★新しい純関数のみ。DB は load_* が読むだけで書かぬ(commit/flush なし)。既存の挙動は変えぬ。
定義(対応表 §1・§2):
- 今日の対象 = 案件の display_status='online' の task で、状態(新体系へ畳んだ後)が
  ap/client_ap/deliver/completed(完了)・wt/omit(保留) 以外のもの。状態が空の task・案件なしの task は対象外。
- 期日超過 = 期日の日付が今日より前。期日が今日なら超過ではない。
- 今日から数日内 = 今日を含む N 日間(N=7 なら今日〜+6日=32件相当、N=8 なら今日〜+7日=36件相当・12/18 実測)。
- 状態の滞り = 状態が最後に動いた日(task_status_history の最大 changed_at)からの日数が閾値を『超える』。
  履歴が無い物は tasks.updated_at → created_at を代用し basis に明記。どれも無ければ滞り判定から外し no_basis に数える。
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from . import models, schemas
from .status_meta import COMPLETED_STATUSES, HELD_STATUSES

REVIEW = frozenset({"qc", "qc_fb"})
OPEN_RETAKE = ("open", "in_progress")

DEFAULT_PARAMS = {
    "due_within_days": 7,      # 今日を含む N 日間(7=今日〜+6日 / 8=今日〜+7日)
    "stagnant_days": 14,       # 状態が動かず この日数を『超えた』物
    "postponed_min": 2,        # 期日を後ろへ動かした回数がこれ以上
    "retake_open_days": 14,    # open のリテイクが受領後この日数を『超えた』物
    "item_limit": 500,         # 各一覧に載せる最大件数(件数 count は常に全数)
}


def canon_status(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    return schemas.canonicalize_task_status(raw.value if hasattr(raw, "value") else raw)


def in_scope_status(status: Optional[str]) -> bool:
    """今日の対象の状態か(完了・保留・空以外)。"""
    return status is not None and status not in COMPLETED_STATUSES and status not in HELD_STATUSES


def _d(v: Optional[datetime]) -> Optional[date]:
    return v.date() if isinstance(v, datetime) else v


def _iso(v: Optional[datetime]) -> Optional[str]:
    return v.isoformat() if v is not None else None


def _dep_ids(raw: Any) -> List[int]:
    out: List[int] = []
    if isinstance(raw, (list, tuple)):
        for x in raw:
            try:
                out.append(int(x))
            except (TypeError, ValueError):
                continue
    return out


def _section(items: List[dict], limit: int) -> dict:
    return {"count": len(items), "truncated": len(items) > limit, "items": items[:limit]}


def build_digest(
    *,
    today: date,
    projects: List[dict],      # id,name,display_status,budget,end_date
    tasks: List[dict],         # id,name,project_id,assigned_to,due_date,status,dependsOn,updated_at,created_at
    users: Dict[int, str],     # user_id -> 表示名
    last_status_change: Dict[int, datetime],   # task_id -> 履歴の最大 changed_at
    postponements: Dict[int, int],             # task_id -> 期日を後ろへ動かした回数
    retakes: List[dict],       # id,shot_id,shot_code,project_id,status,deadline,assigned_to,received_at,created_at,task_id
    params: Optional[dict] = None,
    visible_project_ids: Optional[Iterable[int]] = None,   # None=全件
    project_id: Optional[int] = None,
    assigned_to: Optional[int] = None,
) -> dict:
    p = {**DEFAULT_PARAMS, **(params or {})}
    limit = int(p["item_limit"])
    vis = None if visible_project_ids is None else set(visible_project_ids)

    online = {x["id"]: x for x in projects if x.get("display_status") == "online"}
    if vis is not None:
        online = {k: v for k, v in online.items() if k in vis}
    if project_id is not None:
        online = {k: v for k, v in online.items() if k == project_id}

    def base(t: dict, st: str) -> dict:
        pr = online.get(t["project_id"], {})
        return {
            "id": t["id"], "name": t["name"],
            "project_id": t["project_id"], "project_name": pr.get("name"),
            "assigned_to": t["assigned_to"], "assignee_name": users.get(t["assigned_to"]) if t["assigned_to"] else None,
            "due_date": _iso(t["due_date"]), "status": st,
        }

    status_by_id = {t["id"]: canon_status(t["status"]) for t in tasks}
    scope = []
    for t in tasks:
        st = status_by_id[t["id"]]
        if t["project_id"] in online and in_scope_status(st):
            if assigned_to is not None and t["assigned_to"] != assigned_to:
                continue
            scope.append((t, st))

    due_null, assignee_null, overdue, due_soon, stagnant, review_wait, postponed, dep_blocked = [], [], [], [], [], [], [], []
    no_basis = 0
    horizon = today + timedelta(days=int(p["due_within_days"]) - 1)
    for t, st in scope:
        dd = _d(t["due_date"])
        if dd is None:
            due_null.append(base(t, st))
        else:
            if dd < today:
                overdue.append({**base(t, st), "days_overdue": (today - dd).days})
            elif dd <= horizon:
                due_soon.append({**base(t, st), "days_until_due": (dd - today).days})
        if t["assigned_to"] is None:
            assignee_null.append(base(t, st))

        ch = last_status_change.get(t["id"])
        basis = "status_history"
        if ch is None:
            ch, basis = t.get("updated_at"), "updated_at"
        if ch is None:
            ch, basis = t.get("created_at"), "created_at"
        days_in = (today - _d(ch)).days if ch is not None else None
        if days_in is None:
            no_basis += 1
        else:
            row = {**base(t, st), "days_since_status_change": days_in, "basis": basis}
            if days_in > int(p["stagnant_days"]):
                stagnant.append(row)
            if st in REVIEW:
                review_wait.append(row)

        n_post = postponements.get(t["id"], 0)
        if n_post >= int(p["postponed_min"]):
            postponed.append({**base(t, st), "postponed_count": n_post})

        deps = _dep_ids(t.get("dependsOn"))
        if deps:
            blockers = []
            for d in deps:
                ds = status_by_id.get(d)
                if d in status_by_id and ds not in COMPLETED_STATUSES:
                    blockers.append({"id": d, "status": ds})
            if blockers:
                dep_blocked.append({**base(t, st), "blocked_by": blockers})

    key = lambda r: (r["project_id"] if r["project_id"] is not None else 0, r["id"])
    due_soon.sort(key=lambda r: (r["days_until_due"], key(r)))
    overdue.sort(key=lambda r: (-r["days_overdue"], key(r)))
    stagnant.sort(key=lambda r: (-r["days_since_status_change"], key(r)))
    review_wait.sort(key=lambda r: (-r["days_since_status_change"], key(r)))
    postponed.sort(key=lambda r: (-r["postponed_count"], key(r)))
    for lst in (due_null, assignee_null, dep_blocked):
        lst.sort(key=key)

    # 案件(予算空・終了日空)
    budget_null = [
        {"id": x["id"], "name": x["name"], "end_date": _iso(x.get("end_date"))}
        for x in online.values() if x.get("budget") is None
    ]
    end_null = [
        {"id": x["id"], "name": x["name"], "budget": x.get("budget")}
        for x in online.values() if x.get("end_date") is None
    ]
    budget_null.sort(key=lambda r: r["id"]); end_null.sort(key=lambda r: r["id"])

    # リテイク(open・担当空・期限空・受領後の経過)
    rt_open_all = []
    for r in retakes:
        if r["status"] not in OPEN_RETAKE or r["project_id"] not in online:
            continue
        if assigned_to is not None and r["assigned_to"] != assigned_to:
            continue
        recv = r.get("received_at") or r.get("created_at")
        rt_open_all.append({
            "id": r["id"], "shot_code": r.get("shot_code"), "task_id": r.get("task_id"),
            "project_id": r["project_id"], "project_name": online[r["project_id"]].get("name"),
            "assigned_to": r["assigned_to"], "assignee_name": users.get(r["assigned_to"]) if r["assigned_to"] else None,
            "deadline": _iso(r.get("deadline")), "status": r["status"],
            "days_since_received": (today - _d(recv)).days if recv is not None else None,
        })
    rt_open_all.sort(key=lambda r: (-(r["days_since_received"] or 0), r["id"]))
    rt_no_assignee = [r for r in rt_open_all if r["assigned_to"] is None]
    rt_no_deadline = [r for r in rt_open_all if r["deadline"] is None]
    rt_old = [r for r in rt_open_all if r["days_since_received"] is not None and r["days_since_received"] > int(p["retake_open_days"])]

    return {
        "as_of": today.isoformat(),
        "params": {**p, "project_id": project_id, "assigned_to": assigned_to},
        "scope": {
            "definition": "online案件のtaskのうち、状態が ap/client_ap/deliver/completed/wt/omit 以外(状態空・案件なしは除く)",
            "projects": len(online), "tasks": len(scope),
        },
        "tasks": {
            "due_date_null": _section(due_null, limit),
            "assignee_null": _section(assignee_null, limit),
            "overdue": _section(overdue, limit),
            "due_soon": _section(due_soon, limit),
            "stagnant": {**_section(stagnant, limit), "no_basis": no_basis},
            "review_waiting": _section(review_wait, limit),
            "due_postponed": _section(postponed, limit),
            "dependency_blocked": _section(dep_blocked, limit),
        },
        "projects": {
            "budget_null": _section(budget_null, limit),
            "end_date_null": _section(end_null, limit),
        },
        "retakes": {
            "open": _section(rt_open_all, limit),
            "open_no_assignee": _section(rt_no_assignee, limit),
            "open_no_deadline": _section(rt_no_deadline, limit),
            "open_over_days": _section(rt_old, limit),
        },
    }


def load_digest(
    db: Session, today: date, params: Optional[dict] = None,
    visible_project_ids: Optional[Iterable[int]] = None,
    project_id: Optional[int] = None, assigned_to: Optional[int] = None,
) -> dict:
    """DB を読むだけ(書かぬ)。必要な列だけ引く。"""
    projects = [
        {"id": r[0], "name": r[1], "display_status": r[2], "budget": r[3], "end_date": r[4]}
        for r in db.query(models.Project.id, models.Project.name, models.Project.display_status,
                          models.Project.budget, models.Project.end_date).all()
    ]
    tasks = [
        {"id": r[0], "name": r[1], "project_id": r[2], "assigned_to": r[3], "due_date": r[4], "status": r[5],
         "dependsOn": r[6], "updated_at": r[7], "created_at": r[8]}
        for r in db.query(models.Task.id, models.Task.name, models.Task.project_id, models.Task.assigned_to,
                          models.Task.due_date, models.Task.status, models.Task.dependsOn,
                          models.Task.updated_at, models.Task.created_at).all()
    ]
    from sqlalchemy import func
    last = {tid: ch for tid, ch in db.query(models.TaskStatusHistory.task_id,
                                            func.max(models.TaskStatusHistory.changed_at))
            .group_by(models.TaskStatusHistory.task_id).all() if ch is not None}
    post: Dict[int, int] = {}
    for tid, old, new in db.query(models.TaskDueDateHistory.task_id, models.TaskDueDateHistory.old_due_date,
                                  models.TaskDueDateHistory.new_due_date).all():
        if old is not None and new is not None and new > old:   # 後ろへ動かした(先送り)
            post[tid] = post.get(tid, 0) + 1
    users = {r[0]: (r[1] or r[2]) for r in db.query(models.User.id, models.User.full_name, models.User.username).all()}
    retakes = [
        {"id": r[0], "shot_id": r[1], "status": r[2], "deadline": r[3], "assigned_to": r[4], "received_at": r[5],
         "created_at": r[6], "task_id": r[7], "shot_code": r[8], "project_id": r[9]}
        for r in db.query(models.Retake.id, models.Retake.shot_id, models.Retake.status, models.Retake.deadline,
                          models.Retake.assigned_to, models.Retake.received_at, models.Retake.created_at,
                          models.Retake.task_id, models.Shot.shot_code, models.Shot.project_id)
        .join(models.Shot, models.Shot.id == models.Retake.shot_id).all()
    ]
    return build_digest(today=today, projects=projects, tasks=tasks, users=users, last_status_change=last,
                        postponements=post, retakes=retakes, params=params,
                        visible_project_ids=visible_project_ids, project_id=project_id, assigned_to=assigned_to)
