"""cmd_736 / subtask_736a: 既存DMスレッドへ参加者を追加する管理者専用API の試験 (T1〜T7)。"""
import pytest
from jose import jwt
from sqlalchemy.orm import Session

from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

TID = 10000035
BASE = "/api/admin/score/dm/threads"


def _h(user) -> dict:
    tok = jwt.encode({"sub": user.email}, SECRET_KEY, algorithm=ALGORITHM)
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def world(db: Session):
    admin = models.User(username="da_admin", email="da_admin@example.com",
                        hashed_password=get_password_hash("pw"), role="admin")
    members = [models.User(username=f"da_m{i}", email=f"da_m{i}@example.com",
                           hashed_password=get_password_hash("pw"), role="user") for i in range(2)]
    outsider = models.User(username="da_out", email="da_out@example.com",
                           hashed_password=get_password_hash("pw"), role="user")
    db.add_all([admin, outsider] + members)
    db.commit()
    for u in [admin, outsider] + members:
        db.refresh(u)
    for m in members:
        db.add(models.DmThreadParticipant(thread_id=TID, user_id=m.id))
    db.commit()
    return admin, members, outsider


def _count(db):
    return db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == TID).count()


def _audits(db):
    return db.query(models.AuditLog).filter(
        models.AuditLog.action == "dm_thread_add_participant").all()


def test_t1_non_admin_forbidden(client, db, world):
    admin, members, outsider = world
    r = client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(members[0]))
    assert r.status_code == 403
    assert client.get(f"{BASE}/{TID}/participants", headers=_h(members[0])).status_code == 403
    assert _count(db) == 2


def test_t2_added_user_gains_access(client, db, world):
    admin, members, outsider = world
    assert client.get(f"/api/dm/threads/{TID}/messages", headers=_h(outsider)).status_code == 403
    r = client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    assert r.status_code == 200, r.text
    assert r.json()["added"] is True
    assert client.get(f"/api/dm/threads/{TID}/messages", headers=_h(outsider)).status_code == 200


def test_t3_idempotent(client, db, world):
    admin, members, outsider = world
    client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    r = client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    assert r.status_code == 200
    assert r.json()["added"] is False
    assert _count(db) == 3


def test_t4_missing_thread_or_user_404(client, db, world):
    admin, members, outsider = world
    assert client.post(f"{BASE}/{TID + 999}/participants", json={"user_id": outsider.id},
                       headers=_h(admin)).status_code == 404
    assert client.post(f"{BASE}/{TID}/participants", json={"user_id": 999999},
                       headers=_h(admin)).status_code == 404
    assert client.get(f"{BASE}/{TID + 999}/participants", headers=_h(admin)).status_code == 404
    assert _count(db) == 2


def test_t5_pair_thread_rejected_400(client, db, world):
    admin, members, outsider = world
    pair_tid = min(members[0].id, members[1].id) * 10000 + max(members[0].id, members[1].id)
    r = client.post(f"{BASE}/{pair_tid}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    assert r.status_code == 400
    assert "1対1" in r.json()["detail"]
    g = client.get(f"{BASE}/{pair_tid}/participants", headers=_h(admin))
    assert g.status_code == 200 and g.json()["kind"] == "pair"
    assert len(g.json()["participants"]) == 2


def test_t6_audit_only_on_actual_add(client, db, world):
    admin, members, outsider = world
    client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    client.post(f"{BASE}/{TID}/participants", json={"user_id": members[0].id}, headers=_h(admin))
    rows = _audits(db)
    assert len(rows) == 1
    a = rows[0]
    assert a.actor_uid == admin.id and a.target_type == "dm_thread" and a.target_id == TID
    assert str(outsider.id) in a.detail


def test_t7_get_reflects_addition(client, db, world):
    admin, members, outsider = world
    g0 = client.get(f"{BASE}/{TID}/participants", headers=_h(admin)).json()
    assert g0["kind"] == "participants"
    assert sorted(p["user_id"] for p in g0["participants"]) == sorted(m.id for m in members)
    client.post(f"{BASE}/{TID}/participants", json={"user_id": outsider.id}, headers=_h(admin))
    g1 = client.get(f"{BASE}/{TID}/participants", headers=_h(admin)).json()
    assert outsider.id in [p["user_id"] for p in g1["participants"]]
    assert {"user_id", "name", "email"} <= set(g1["participants"][0])
