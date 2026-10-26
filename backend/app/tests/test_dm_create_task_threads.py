"""cmd_737 (735d): create_task の自動スレッドがタスク別(task_dm_threads)になる事の試験。"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from jose import jwt

from app import models, schemas, crud
from app.security import SECRET_KEY, ALGORITHM, get_password_hash


def make_token(email: str) -> str:
    return jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)


def _mk_user(db: Session, name: str, role: str = "user") -> models.User:
    u = models.User(username=name, email=f"{name}@example.com",
                    hashed_password=get_password_hash("pw"), role=role)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _mk_project(db: Session, name: str, supervisors: dict) -> models.Project:
    p = models.Project(name=name, status=models.ProjectStatus.PLANNING)
    db.add(p)
    db.commit()
    db.refresh(p)
    for user, role in supervisors.items():
        db.execute(models.Base.metadata.tables["score_user_roles"].insert().values(
            user_id=user.id, project_id=p.id, role=role))
    db.commit()
    return p


def _create(db: Session, proj, assignee, name: str):
    return crud.create_task(db, schemas.TaskCreate(
        name=name, project_id=proj.id, assigned_to=assignee.id))


def _participants(db: Session, thread_id: int) -> set:
    return {r.user_id for r in db.query(models.DmThreadParticipant)
            .filter(models.DmThreadParticipant.thread_id == thread_id).all()}


def _msgs(db: Session, thread_id: int):
    return db.query(models.DirectMessage).filter(
        models.DirectMessage.thread_id == thread_id).all()


@pytest.fixture
def two_person(db: Session):
    lead = _mk_user(db, "c2_lead")
    assignee = _mk_user(db, "c2_assignee")
    proj = _mk_project(db, "C2 Proj", {lead: "lead"})
    return proj, lead, assignee


@pytest.fixture
def four_person(db: Session):
    d = _mk_user(db, "c4_dir")
    l = _mk_user(db, "c4_lead")
    pm = _mk_user(db, "c4_pm")
    assignee = _mk_user(db, "c4_assignee")
    proj = _mk_project(db, "C4 Proj", {d: "director", l: "lead", pm: "pm"})
    return proj, {d, l, pm}, assignee


def test_two_person_create_task_gets_task_thread(db: Session, two_person):
    proj, lead, assignee = two_person
    task = _create(db, proj, assignee, "T2P")

    assert task.thread_id is not None
    assert task.thread_id >= 10000000
    # 従来の 2人符号(min*10000+max)ではない
    assert task.thread_id != min(lead.id, assignee.id) * 10000 + max(lead.id, assignee.id)

    rows = db.query(models.TaskDmThread).filter(models.TaskDmThread.task_id == task.id).all()
    assert len(rows) == 1
    assert rows[0].thread_id == task.thread_id
    assert _participants(db, task.thread_id) == {lead.id, assignee.id}

    msgs = _msgs(db, task.thread_id)
    assert len(msgs) == 1
    assert msgs[0].body == "Task message thread initialized."


def test_same_participants_two_tasks_get_separate_threads(db: Session, two_person):
    proj, lead, assignee = two_person
    t1 = _create(db, proj, assignee, "T-A")
    t2 = _create(db, proj, assignee, "T-B")

    assert t1.thread_id != t2.thread_id
    assert t1.thread_id >= 10000000 and t2.thread_id >= 10000000
    assert _participants(db, t1.thread_id) == _participants(db, t2.thread_id) == {lead.id, assignee.id}
    mapping = {r.task_id: r.thread_id for r in db.query(models.TaskDmThread).all()}
    assert mapping[t1.id] == t1.thread_id
    assert mapping[t2.id] == t2.thread_id
    # それぞれの新スレッドに初期メッセージが1通ずつ
    assert len(_msgs(db, t1.thread_id)) == 1
    assert len(_msgs(db, t2.thread_id)) == 1


def test_three_plus_participants_separate_threads(db: Session, four_person):
    proj, sups, assignee = four_person
    t1 = _create(db, proj, assignee, "T4-A")
    t2 = _create(db, proj, assignee, "T4-B")

    assert t1.thread_id != t2.thread_id
    expected = sups | {assignee}
    expected_ids = {u.id for u in expected}
    assert _participants(db, t1.thread_id) == expected_ids
    assert _participants(db, t2.thread_id) == expected_ids
    for t in (t1, t2):
        msgs = _msgs(db, t.thread_id)
        assert len(msgs) == 1
        assert msgs[0].body == "Task message thread initialized."


def test_manual_thread_without_task_id_unchanged(client: TestClient, db: Session, two_person, four_person):
    """task_id 無しの POST /api/dm/threads は従来どおり(集合一致で再利用・2人は符号)。"""
    admin = _mk_user(db, "c_admin", role="admin")
    headers = {"Authorization": f"Bearer {make_token(admin.email)}"}
    u1, u2, u3 = _mk_user(db, "m1"), _mk_user(db, "m2"), _mk_user(db, "m3")

    r1 = client.post("/api/dm/threads", json={"participant_ids": [u1.id, u2.id, u3.id]}, headers=headers)
    r2 = client.post("/api/dm/threads", json={"participant_ids": [u1.id, u2.id, u3.id]}, headers=headers)
    assert r1.status_code == r2.status_code == 201
    assert r1.json()["thread_id"] == r2.json()["thread_id"] >= 10000000

    r3 = client.post("/api/dm/threads", json={"participant_ids": [u1.id, u2.id]}, headers=headers)
    assert r3.status_code == 201
    assert r3.json()["thread_id"] == u1.id * 10000 + u2.id

    # 手動の集合一致検索は、タスク用スレッドを拾わない
    proj, sups, assignee = four_person
    task = _create(db, proj, assignee, "T-excl")
    members = [u.id for u in sups | {assignee}]
    r4 = client.post("/api/dm/threads", json={"participant_ids": members}, headers=headers)
    assert r4.status_code == 201
    assert r4.json()["thread_id"] != task.thread_id
