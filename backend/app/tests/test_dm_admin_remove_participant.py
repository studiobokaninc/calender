"""cmd_739 / subtask_739a: DMスレッドから参加者を外す管理者専用API の試験 (T1〜T9)。"""
import pytest
from jose import jwt
from sqlalchemy.orm import Session

from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

TID = 10000035
T_OLD = 10000036   # 旧共用スレッド(tasks.thread_id)
BASE = "/api/admin/score/dm/threads"


def _h(user) -> dict:
    tok = jwt.encode({"sub": user.email}, SECRET_KEY, algorithm=ALGORITHM)
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def world(db: Session):
    admin = models.User(username="dr_admin", email="dr_admin@example.com",
                        hashed_password=get_password_hash("pw"), role="admin")
    members = [models.User(username=f"dr_m{i}", email=f"dr_m{i}@example.com",
                           hashed_password=get_password_hash("pw"), role="user") for i in range(2)]
    db.add_all([admin] + members)
    db.commit()
    for u in [admin] + members:
        db.refresh(u)
    for tid in (TID, T_OLD):
        for m in members:
            db.add(models.DmThreadParticipant(thread_id=tid, user_id=m.id))
    proj = models.Project(name="Drop Proj")
    db.add(proj)
    db.commit()
    db.refresh(proj)
    t_ded = models.Task(name="Dedicated task", project_id=proj.id, assigned_to=members[0].id)
    t_old = models.Task(name="Old shared task", project_id=proj.id, thread_id=T_OLD,
                        assigned_to=members[0].id)
    db.add_all([t_ded, t_old])
    db.commit()
    db.refresh(t_ded)
    db.refresh(t_old)
    db.add(models.TaskDmThread(task_id=t_ded.id, thread_id=TID))
    db.commit()
    return admin, members, t_ded, t_old


def _count(db, tid=TID):
    return db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == tid).count()


def _audits(db):
    return db.query(models.AuditLog).filter(
        models.AuditLog.action == "dm_thread_remove_participant").all()


def test_t1_non_admin_forbidden(client, db, world):
    admin, members, *_ = world
    r = client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(members[0]))
    assert r.status_code == 403
    assert _count(db) == 2


def test_t2_removed_user_loses_access(client, db, world):
    admin, members, *_ = world
    assert client.get(f"/api/dm/threads/{TID}/messages", headers=_h(members[1])).status_code == 200
    r = client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(admin))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"] is True and body["thread_id"] == TID and body["user_id"] == members[1].id
    assert _count(db) == 1
    assert client.get(f"/api/dm/threads/{TID}/messages", headers=_h(members[1])).status_code == 403


def test_t3_pair_thread_400(client, db, world):
    admin, members, *_ = world
    pair_tid = min(members[0].id, members[1].id) * 10000 + max(members[0].id, members[1].id)
    r = client.delete(f"{BASE}/{pair_tid}/participants/{members[0].id}", headers=_h(admin))
    assert r.status_code == 400
    assert "1対1" in r.json()["detail"]


def test_t4_missing_thread_or_participant_404(client, db, world):
    admin, members, *_ = world
    assert client.delete(f"{BASE}/{TID + 999}/participants/{members[0].id}",
                         headers=_h(admin)).status_code == 404
    assert client.delete(f"{BASE}/{TID}/participants/{admin.id}", headers=_h(admin)).status_code == 404
    assert _count(db) == 2


def test_t5_last_one_cannot_be_removed(client, db, world):
    admin, members, *_ = world
    assert client.delete(f"{BASE}/{TID}/participants/{members[0].id}", headers=_h(admin)).status_code == 200
    r = client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(admin))
    assert r.status_code == 400
    assert "最後の1人" in r.json()["detail"]
    assert _count(db) == 1


def test_t6_audit_only_on_actual_removal(client, db, world):
    admin, members, *_ = world
    pre_add = db.query(models.AuditLog).filter(
        models.AuditLog.action == "dm_thread_add_participant").count()
    client.delete(f"{BASE}/{TID}/participants/{admin.id}", headers=_h(admin))      # 404
    client.delete(f"{BASE}/{TID}/participants/{members[0].id}", headers=_h(members[1]))  # 403
    assert _audits(db) == []
    client.delete(f"{BASE}/{TID}/participants/{members[0].id}", headers=_h(admin))  # 200
    client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(admin))  # 400 last
    rows = _audits(db)
    assert len(rows) == 1
    a = rows[0]
    assert a.actor_uid == admin.id and a.target_type == "dm_thread" and a.target_id == TID
    assert str(members[0].id) in a.detail
    assert db.query(models.AuditLog).filter(
        models.AuditLog.action == "dm_thread_add_participant").count() == pre_add


def test_t7_response_participants_reflect_removal(client, db, world):
    admin, members, *_ = world
    r = client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(admin)).json()
    assert [p["user_id"] for p in r["participants"]] == [members[0].id]
    g = client.get(f"{BASE}/{TID}/participants", headers=_h(admin)).json()
    assert [p["user_id"] for p in g["participants"]] == [members[0].id]
    assert {"user_id", "name", "email", "assignee_of"} <= set(g["participants"][0])


def test_t8_assignee_of(client, db, world):
    admin, members, t_ded, t_old = world
    g = client.get(f"{BASE}/{TID}/participants", headers=_h(admin)).json()
    by = {p["user_id"]: p["assignee_of"] for p in g["participants"]}
    assert by[members[0].id] == [{"task_id": t_ded.id, "task_name": "Dedicated task"}]
    assert by[members[1].id] == []
    g2 = client.get(f"{BASE}/{T_OLD}/participants", headers=_h(admin)).json()
    by2 = {p["user_id"]: p["assignee_of"] for p in g2["participants"]}
    assert by2[members[0].id] == [{"task_id": t_old.id, "task_name": "Old shared task"}]
    assert by2[members[1].id] == []


def test_t9_remove_then_add_roundtrip(client, db, world):
    admin, members, *_ = world
    assert client.delete(f"{BASE}/{TID}/participants/{members[1].id}", headers=_h(admin)).status_code == 200
    r = client.post(f"{BASE}/{TID}/participants", json={"user_id": members[1].id}, headers=_h(admin))
    assert r.status_code == 200 and r.json()["added"] is True
    assert _count(db) == 2
    assert client.get(f"/api/dm/threads/{TID}/messages", headers=_h(members[1])).status_code == 200
