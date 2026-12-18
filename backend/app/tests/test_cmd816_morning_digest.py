"""cmd_816 R47: 始業時まとめの読み出し口 /api/morning-digest と純関数 build_digest"""
from datetime import date, datetime, timedelta
import pytest
from jose import jwt
from app import models, morning_digest
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

TODAY = date(2026, 12, 18)
D = lambda n: datetime(2026, 12, 18) + timedelta(days=n)


def H(email):
    return {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}


@pytest.fixture
def world(db):
    mk = lambda n, role="user": models.User(username=n, email=n + "@example.com", hashed_password=get_password_hash("p"), role=role, is_active=True)
    admin, a, b = mk("adm", "admin"), mk("a"), mk("b")
    db.add_all([admin, a, b]); db.commit()
    p1 = models.Project(name="P1", display_status="online", budget=None, end_date=None)
    p2 = models.Project(name="P2", display_status="online", budget=100.0, end_date=D(30))
    p3 = models.Project(name="OFF", display_status="offline")
    db.add_all([p1, p2, p3]); db.commit()
    S = models.TaskStatus
    def T(name, proj, st, due, who, dep=None, upd=None):
        t = models.Task(name=name, project_id=proj.id, status=st, due_date=due, assigned_to=who.id if who else None,
                        display_status="online", dependsOn=dep, updated_at=upd, created_at=upd)
        db.add(t); db.commit(); return t
    t = {}
    t["nodue"] = T("nodue", p1, S.WIP, None, a, upd=D(-1))
    t["noasg"] = T("noasg", p1, S.MK, D(3), None, upd=D(-1))
    t["over"] = T("over", p1, S.QC, D(-5), a, upd=D(-20))
    t["today"] = T("today", p1, S.WIP, D(0), b, upd=D(-1))
    t["d6"] = T("d6", p1, S.WIP, D(6), b, upd=D(-1))
    t["d7"] = T("d7", p1, S.WIP, D(7), b, upd=D(-1))
    t["done"] = T("done", p1, S.AP, None, None)          # 完了=対象外
    t["held"] = T("held", p1, S.WT, None, None)          # 保留=対象外
    t["omit"] = T("omit", p1, S.OMIT, None, None)
    t["off"] = T("off", p3, S.WIP, None, None)           # offline 案件=対象外
    t["p2"] = T("p2", p2, S.QC_FB, D(2), a, upd=D(-2))
    t["dep"] = T("dep", p2, S.WIP, D(2), a, dep=[str(t["over"].id), str(t["done"].id)], upd=D(-2))
    db.add(models.TaskStatusHistory(task_id=t["over"].id, status=S.QC, changed_at=D(-9), changed_by=admin.id))
    db.add(models.TaskStatusHistory(task_id=t["over"].id, status=S.QC, changed_at=D(-30), changed_by=admin.id))
    db.add(models.TaskDueDateHistory(task_id=t["over"].id, old_due_date=D(-10), new_due_date=D(-8), changed_by=admin.id, change_source="manual"))
    db.add(models.TaskDueDateHistory(task_id=t["over"].id, old_due_date=D(-8), new_due_date=D(-5), changed_by=admin.id, change_source="manual"))
    db.add(models.TaskDueDateHistory(task_id=t["over"].id, old_due_date=D(-5), new_due_date=D(-9), changed_by=admin.id, change_source="manual"))  # 前倒しは数えぬ
    sh = models.Shot(project_id=p1.id, seq_code="s", shot_code="s01"); db.add(sh); db.commit()
    db.add(models.Retake(shot_id=sh.id, status="open", created_by=admin.id, created_at=D(-20), assigned_to=None, deadline=None))
    db.add(models.Retake(shot_id=sh.id, status="closed", created_by=admin.id, created_at=D(-20)))
    db.add(models.Retake(shot_id=sh.id, status="in_progress", created_by=admin.id, created_at=D(-2), assigned_to=a.id, deadline=D(3)))
    db.commit()
    return dict(admin=admin, a=a, b=b, p1=p1, p2=p2, p3=p3, t=t)


def get(client, who, **q):
    q.setdefault("as_of", "2026-12-18")
    return client.get("/api/morning-digest", params=q, headers=H(who.email))


def names(sec):
    return sorted(i["name"] for i in sec["items"])


def test_definitions(client, world):
    j = get(client, world["admin"]).json()
    assert j["scope"]["tasks"] == 8 and j["scope"]["projects"] == 2   # done/held/omit/off は対象外
    T = j["tasks"]
    assert names(T["due_date_null"]) == ["nodue"] and T["due_date_null"]["count"] == 1
    assert names(T["assignee_null"]) == ["noasg"]
    assert names(T["overdue"]) == ["over"] and T["overdue"]["items"][0]["days_overdue"] == 5   # 期日=今日は超過でない
    assert names(T["due_soon"]) == ["d6", "dep", "noasg", "p2", "today"]   # 7日=今日〜+6日(d7 は含まず)
    assert T["review_waiting"]["count"] == 2


def test_window_boundary(client, world):
    # 今日を含む N 日間: 7日=今日〜+6日, 8日=今日〜+7日(実測 32/36 の境と同じ規則)
    s7 = names(get(client, world["admin"], due_within_days=7).json()["tasks"]["due_soon"])
    s8 = names(get(client, world["admin"], due_within_days=8).json()["tasks"]["due_soon"])
    assert "d6" in s7 and "d7" not in s7 and "d7" in s8
    s1 = names(get(client, world["admin"], due_within_days=1).json()["tasks"]["due_soon"])
    assert s1 == ["today"]


def test_stagnant_basis_and_threshold(client, world):
    T = get(client, world["admin"], stagnant_days=14).json()["tasks"]
    # over: 履歴の最大 changed_at は -9 → 9日で閾値14を超えぬ。履歴なしは updated_at を代用(basis 明記)
    assert "over" not in names(T["stagnant"])
    T = get(client, world["admin"], stagnant_days=8).json()["tasks"]
    row = [i for i in T["stagnant"]["items"] if i["name"] == "over"][0]
    assert row["days_since_status_change"] == 9 and row["basis"] == "status_history"
    # 履歴なしの p2(qc_fb) は updated_at 代用(basis 明記)。「超」ゆえ 2日>1 で滞り入り・1日は入らぬ
    T = get(client, world["admin"], stagnant_days=1).json()["tasks"]
    sub = {i["name"]: i for i in T["stagnant"]["items"]}
    assert sub["p2"]["basis"] == "updated_at" and sub["p2"]["days_since_status_change"] == 2
    assert "nodue" not in sub


def test_postponed_dependency_projects_retakes(client, world):
    j = get(client, world["admin"]).json()
    assert names(j["tasks"]["due_postponed"]) == ["over"] and j["tasks"]["due_postponed"]["items"][0]["postponed_count"] == 2
    assert names(get(client, world["admin"], postponed_min=3).json()["tasks"]["due_postponed"]) == []
    dep = j["tasks"]["dependency_blocked"]["items"]
    assert [i["name"] for i in dep] == ["dep"] and [b["id"] for b in dep[0]["blocked_by"]] == [world["t"]["over"].id]  # 完了済 done は塞がぬ
    assert [x["name"] for x in j["projects"]["budget_null"]["items"]] == ["P1"]
    assert [x["name"] for x in j["projects"]["end_date_null"]["items"]] == ["P1"]
    R = j["retakes"]
    assert R["open"]["count"] == 2 and R["open_no_assignee"]["count"] == 1 and R["open_no_deadline"]["count"] == 1
    assert R["open_over_days"]["count"] == 1   # closed は数えぬ・受領後20日>14


def test_filters_and_limit(client, world):
    j = get(client, world["admin"], project_id=world["p2"].id).json()
    assert j["scope"]["tasks"] == 2 and j["scope"]["projects"] == 1
    j = get(client, world["admin"], assigned_to=world["a"].id).json()
    assert all(i["assigned_to"] == world["a"].id for sec in j["tasks"].values() for i in sec["items"])
    j = get(client, world["admin"], item_limit=1).json()
    sec = j["tasks"]["due_soon"]
    assert sec["count"] > 1 and len(sec["items"]) == 1 and sec["truncated"] is True


def test_auth_and_membership(client, world, monkeypatch):
    assert client.get("/api/morning-digest").status_code in (401, 403)
    # 既定 off=既存の閲覧口と同じ(認証のみ)
    assert get(client, world["b"]).json()["scope"]["projects"] == 2
    monkeypatch.setenv("VIEW_MEMBERSHIP_ENFORCE", "1")
    # b は p1 の task を担当=p1 だけ所属。p2 を名指しすれば 403
    j = get(client, world["b"]).json()
    assert j["scope"]["projects"] == 1 and {i["project_id"] for s in j["tasks"].values() for i in s["items"]} <= {world["p1"].id}
    assert get(client, world["b"], project_id=world["p2"].id).status_code == 403
    assert get(client, world["admin"]).json()["scope"]["projects"] == 2


def test_pure_function_readonly_and_no_unfetchable():
    out = morning_digest.build_digest(today=TODAY, projects=[], tasks=[], users={}, last_status_change={}, postponements={}, retakes=[])
    assert set(out) == {"as_of", "params", "scope", "tasks", "projects", "retakes"}
    assert set(out["tasks"]) == {"due_date_null", "assignee_null", "overdue", "due_soon", "stagnant", "review_waiting", "due_postponed", "dependency_blocked"}
