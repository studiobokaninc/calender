"""cmd_827 R104: dependsOn だけを書く一括登録口の判定(純ロジック)。

保存形=既存と同じ『task id の文字列の配列』(フロント EventAddModal・CSV 取込と同形)。読みは cut_status._iter_deps(826)と同じ。
- 辺は『task_id は depends_on_id に依存する』。既存の dependsOn へ足すのみ(消さぬ・並べ替えぬ・他の欄に触れぬ)。
- 検め: 存在・自己参照・同案件(跨ぎは常に拒む)・同カット(既定。allow_cross_shot=True で外せる)・閉路(既存の辺+この要求で先に通った辺)。
- 全か無か: 1 組でも拒めば何も書かぬ(dry_run は書かずに組ごとの結果だけ返す)。
"""
import json
from typing import Dict, List, Optional, Set

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from . import cut_status as cs
from . import models

MAX_PAIRS = 500

REASONS = {
    "task_not_found": "task_id の task が存在しません",
    "depends_on_not_found": "依存先の task が存在しません",
    "self_reference": "自分自身には依存できません",
    "cross_project": "別の案件の task には依存できません",
    "cross_shot": "別のカットの task への依存は既定で拒みます(allow_cross_shot=true で許可)",
    "no_shot": "カット未割当の task は同じカットかを確かめられぬため拒みます(allow_cross_shot=true で許可)",
    "cycle": "この依存を足すと閉路になります",
}


def stored_list(raw) -> list:
    """保存された dependsOn を list にする(JSON 文字列の旧形も読む・壊れた値は空)。"""
    v = raw
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return []
    return list(v) if isinstance(v, (list, tuple)) else []


class _Graph:
    """既存の辺(DB)と、この要求で先に通った辺(overlay)を合わせた依存グラフを、必要な所だけ遅延で読む。"""

    def __init__(self, db: Session):
        self.db = db
        self.tasks: Dict[int, Optional[models.Task]] = {}
        self.deps: Dict[int, Set[int]] = {}
        self.overlay: Dict[int, Set[int]] = {}

    def task(self, tid: int) -> Optional[models.Task]:
        if tid not in self.tasks:
            self.tasks[tid] = self.db.query(models.Task).filter(models.Task.id == tid).first()
        return self.tasks[tid]

    def existing_deps(self, tid: int) -> Set[int]:
        if tid in self.deps:
            return self.deps[tid]
        out: Set[int] = set()
        t = self.task(tid)
        if t is not None:
            for kind, val in cs._iter_deps(stored_list(t.dependsOn)):
                if kind == "id":
                    out.add(val)
                else:   # 名前は同案件で 1 本に解ける時のみ(826 と同じ)
                    ids = [r[0] for r in self.db.query(models.Task.id).filter(
                        models.Task.project_id == t.project_id, models.Task.name == val).all()]
                    if len(ids) == 1:
                        out.add(ids[0])
        self.deps[tid] = out
        return out

    def all_deps(self, tid: int) -> Set[int]:
        return self.existing_deps(tid) | self.overlay.get(tid, set())

    def reaches(self, start: int, goal: int) -> bool:
        """start から『依存先』をたどって goal に着くか。"""
        seen: Set[int] = set()
        stack = [start]
        while stack:
            cur = stack.pop()
            if cur == goal:
                return True
            if cur in seen:
                continue
            seen.add(cur)
            stack.extend(self.all_deps(cur))
        return False


def evaluate(db: Session, pairs: List[tuple], allow_cross_shot: bool = False):
    """pairs=[(task_id, depends_on_id)]。戻り=(results, graph)。results の各要素は index/task_id/depends_on_id/result(ok|already|rejected)/reason/detail。"""
    g = _Graph(db)
    results = []
    for i, (tid, did) in enumerate(pairs):
        r = {"index": i, "task_id": tid, "depends_on_id": did, "result": "ok", "reason": None, "detail": None}

        def reject(code: str):
            r.update(result="rejected", reason=code, detail=REASONS[code])
            results.append(r)

        t = g.task(tid)
        if t is None:
            reject("task_not_found"); continue
        if tid == did:
            reject("self_reference"); continue
        d = g.task(did)
        if d is None:
            reject("depends_on_not_found"); continue
        if t.project_id != d.project_id:
            reject("cross_project"); continue
        if not allow_cross_shot:
            if t.shot_id is None or d.shot_id is None:
                reject("no_shot"); continue
            if t.shot_id != d.shot_id:
                reject("cross_shot"); continue
        if did in g.all_deps(tid):
            r.update(result="already", reason="already_present" if did in g.existing_deps(tid) else "duplicate_in_request")
            results.append(r); continue
        if g.reaches(did, tid):     # did が(間接にでも)tid に依存しているなら、足すと閉路
            reject("cycle"); continue
        g.overlay.setdefault(tid, set()).add(did)
        results.append(r)
    return results, g


def apply_writes(g: _Graph) -> int:
    """overlay の辺を task.dependsOn へ足す(既存の要素はそのまま・末尾に str(id) を追記・他の欄は触れぬ)。書いた task 数を返す。"""
    n = 0
    for tid, add in g.overlay.items():
        t = g.task(tid)
        cur = stored_list(t.dependsOn)
        for did in sorted(add):
            cur.append(str(did))
        t.dependsOn = cur
        flag_modified(t, "dependsOn")
        n += 1
    return n


# ───────────────────────── cmd_829: 依存を外す道 ─────────────────────────
def _entry_target(g: _Graph, t: models.Task, e) -> Optional[int]:
    """dependsOn の 1 要素が指す task id(読みは cs._iter_deps と同じ・名前は同案件で 1 本に解ける時のみ)。解けねば None。"""
    for kind, val in cs._iter_deps([e]):
        if kind == "id":
            return val
        ids = [r[0] for r in g.db.query(models.Task.id).filter(
            models.Task.project_id == t.project_id, models.Task.name == val).all()]
        return ids[0] if len(ids) == 1 else None
    return None


def evaluate_remove(db: Session, pairs: List[tuple]):
    """pairs=[(task_id, depends_on_id)]=『task_id が depends_on_id に依存する辺』を外す。
    戻り=(results, removals)。result は removed|already_absent|rejected(task_not_found のみ)。
    その辺が無ければ already_absent(書かぬ・冪等)。依存先 task が消えていても、残った id は外せる。
    removals={task_id: set(外す depends_on_id)}。"""
    g = _Graph(db)
    results, removals = [], {}
    for i, (tid, did) in enumerate(pairs):
        r = {"index": i, "task_id": tid, "depends_on_id": did, "result": "removed", "reason": None, "detail": None}
        t = g.task(tid)
        if t is None:
            r.update(result="rejected", reason="task_not_found", detail=REASONS["task_not_found"])
        else:
            present = any(_entry_target(g, t, e) == did for e in stored_list(t.dependsOn))
            if not present or did in removals.get(tid, set()):
                r.update(result="already_absent", reason="already_absent" if not present else "duplicate_in_request",
                         detail="その依存は元から在りません" if not present else "要求内で重複しています")
            else:
                removals.setdefault(tid, set()).add(did)
        results.append(r)
    return results, removals, g


def apply_removals(g: _Graph, removals: Dict[int, Set[int]]) -> int:
    """該当要素だけを除く(他の要素・並び・他の欄は不変)。除いた task 数を返す。"""
    n = 0
    for tid, rm in removals.items():
        t = g.task(tid)
        cur = stored_list(t.dependsOn)
        t.dependsOn = [e for e in cur if _entry_target(g, t, e) not in rm]
        flag_modified(t, "dependsOn")
        n += 1
    return n
