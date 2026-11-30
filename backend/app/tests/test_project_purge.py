"""終了プロジェクトの廃棄（完全削除）API のテスト。

GET  /api/projects/purge/candidates
POST /api/projects/purge
DELETE /api/projects/{id}（同じ削除処理を共有）
"""
from datetime import datetime

import pytest
from jose import jwt

from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash


def _token(email: str) -> dict:
    return {"Authorization": f"Bearer {jwt.encode({'sub': email}, SECRET_KEY, algorithm=ALGORITHM)}"}


def _user(db, name, role):
    u = models.User(username=name, email=f"{name}@example.com", hashed_password=get_password_hash("pw"), role=role)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


@pytest.fixture
def admin(db):
    return _user(db, "purge_admin", "admin")


@pytest.fixture
def member(db):
    return _user(db, "purge_member", "user")


def _populate(db, project, user, other_user):
    """プロジェクトにぶら下がるデータを一通り作る。作った行の ID を返す。"""
    shot = models.Shot(project_id=project.id, seq_code="s01", shot_code="c001")
    db.add(shot)
    db.flush()
    task = models.Task(project_id=project.id, name="[s01_c001] COMP", shot_id=shot.id)
    db.add(task)
    db.flush()
    db.add(models.TaskStatusHistory(task_id=task.id, status=models.TaskStatus.DELIVER))
    retake = models.Retake(shot_id=shot.id, created_by=user.id)
    db.add(retake)
    event = models.Event(project_id=project.id, title="MTG", type=models.EventType.MEETING, start_time=datetime(2026, 1, 1, 10), end_time=datetime(2026, 1, 1, 11))
    db.add(event)
    db.flush()
    meeting = models.Meeting(project_id=project.id, title="定例", event_id=event.id, status="completed")
    db.add(meeting)
    db.flush()
    event.minutes_id = meeting.id
    db.add(models.MeetingTask(meeting_id=meeting.id, content="やること", task_id=task.id))
    db.add(models.Decision(meeting_id=meeting.id, project_id=project.id, content="決定"))
    db.add(models.Note(project_id=project.id, created_by=user.id, title="メモ", content="本文"))
    # タスク専用DMスレッド
    db.add(models.TaskDmThread(task_id=task.id, thread_id=10000001))
    db.add(models.DmThreadParticipant(thread_id=10000001, user_id=user.id))
    db.add(models.DirectMessage(thread_id=10000001, sender_id=user.id, recipient_id=other_user.id, body="タスクの件"))
    db.commit()
    return {"shot": shot.id, "task": task.id, "event": event.id, "meeting": meeting.id, "retake": retake.id}


def _count(db, model, **filters):
    q = db.query(model)
    for k, v in filters.items():
        q = q.filter(getattr(model, k) == v)
    return q.count()


def test_candidates_lists_only_finished_projects_with_counts(client, db, admin, member):
    done = models.Project(name="Done", status=models.ProjectStatus.COMPLETED)
    cancelled = models.Project(name="Cancelled", status=models.ProjectStatus.CANCELLED)
    active = models.Project(name="Active", status=models.ProjectStatus.IN_PROGRESS)
    db.add_all([done, cancelled, active])
    db.commit()
    _populate(db, done, admin, member)

    res = client.get("/api/projects/purge/candidates", headers=_token(admin.email))
    assert res.status_code == 200
    by_name = {p["name"]: p for p in res.json()}
    assert set(by_name) == {"Done", "Cancelled"}
    c = by_name["Done"]["counts"]
    assert c["tasks"] == 1 and c["meetings"] == 1 and c["shots"] == 1
    assert c["decisions"] == 1 and c["notes"] == 1 and c["task_dm_messages"] == 1


def test_purge_endpoints_require_admin(client, db, member):
    p = models.Project(name="Done", status=models.ProjectStatus.COMPLETED)
    db.add(p)
    db.commit()
    h = _token(member.email)
    assert client.get("/api/projects/purge/candidates", headers=h).status_code in (401, 403)
    res = client.post("/api/projects/purge", json={"project_ids": [p.id], "confirm": "削除"}, headers=h)
    assert res.status_code in (401, 403)
    assert _count(db, models.Project, id=p.id) == 1


def test_purge_requires_confirm_word(client, db, admin):
    p = models.Project(name="Done", status=models.ProjectStatus.COMPLETED)
    db.add(p)
    db.commit()
    res = client.post("/api/projects/purge", json={"project_ids": [p.id], "confirm": "yes"}, headers=_token(admin.email))
    assert res.status_code == 400
    assert _count(db, models.Project, id=p.id) == 1


def test_purge_refuses_unfinished_project_and_deletes_nothing(client, db, admin):
    done = models.Project(name="Done", status=models.ProjectStatus.COMPLETED)
    active = models.Project(name="Active", status=models.ProjectStatus.IN_PROGRESS)
    db.add_all([done, active])
    db.commit()
    res = client.post("/api/projects/purge", json={"project_ids": [done.id, active.id], "confirm": "削除"},
                      headers=_token(admin.email))
    assert res.status_code == 400
    assert "Active" in res.json()["detail"]
    # 一部だけ消えることはない
    assert _count(db, models.Project, id=done.id) == 1
    assert _count(db, models.Project, id=active.id) == 1


def test_purge_removes_all_related_data_and_keeps_other_projects(client, db, admin, member):
    done = models.Project(name="Done", status=models.ProjectStatus.COMPLETED)
    other = models.Project(name="Other", status=models.ProjectStatus.IN_PROGRESS)
    db.add_all([done, other])
    db.commit()
    ids = _populate(db, done, admin, member)
    other_task = models.Task(project_id=other.id, name="他案件のタスク", shot_id=ids["shot"])  # 廃棄対象のショットを参照
    other_note = models.Note(project_id=other.id, created_by=admin.id, title="残る", content="")
    personal_dm = models.DirectMessage(thread_id=5, sender_id=admin.id, recipient_id=member.id, body="個人DM")
    db.add_all([other_task, other_note, personal_dm])
    db.commit()
    done_id, other_task_id = done.id, other_task.id

    res = client.post("/api/projects/purge", json={"project_ids": [done_id], "confirm": "削除"},
                      headers=_token(admin.email))
    assert res.status_code == 200, res.text
    body = res.json()
    assert [p["id"] for p in body["purged"]] == [done_id] and body["failed"] == []

    db.expire_all()
    assert _count(db, models.Project, id=done_id) == 0
    assert _count(db, models.Task, project_id=done_id) == 0
    assert _count(db, models.Shot, project_id=done_id) == 0
    assert _count(db, models.Event, project_id=done_id) == 0
    assert _count(db, models.Meeting, project_id=done_id) == 0
    assert _count(db, models.Note, project_id=done_id) == 0
    assert _count(db, models.Decision, project_id=done_id) == 0
    assert _count(db, models.TaskStatusHistory, task_id=ids["task"]) == 0
    assert _count(db, models.MeetingTask, meeting_id=ids["meeting"]) == 0
    assert _count(db, models.Retake, id=ids["retake"]) == 0
    assert _count(db, models.TaskDmThread, task_id=ids["task"]) == 0
    assert _count(db, models.DirectMessage, thread_id=10000001) == 0
    assert _count(db, models.DmThreadParticipant, thread_id=10000001) == 0

    # 他プロジェクトのデータと個人DMは残る。廃棄ショットへの参照だけ外れる
    assert _count(db, models.Project, id=other.id) == 1
    assert _count(db, models.Note, project_id=other.id) == 1
    assert _count(db, models.DirectMessage, thread_id=5) == 1
    t = db.query(models.Task).filter(models.Task.id == other_task_id).one()
    assert t.shot_id is None

    # 監査ログが残る
    log = db.query(models.AuditLog).filter(models.AuditLog.action == "project.purge").one()
    assert log.target_id == done_id and log.actor_uid == admin.id


def test_single_delete_also_removes_meetings_and_notes(client, db, admin, member):
    p = models.Project(name="Any", status=models.ProjectStatus.IN_PROGRESS)
    db.add(p)
    db.commit()
    _populate(db, p, admin, member)
    pid = p.id
    res = client.delete(f"/api/projects/{pid}", headers=_token(admin.email))
    assert res.status_code == 204
    db.expire_all()
    assert _count(db, models.Meeting, project_id=pid) == 0
    assert _count(db, models.Note, project_id=pid) == 0
    assert _count(db, models.Decision, project_id=pid) == 0
