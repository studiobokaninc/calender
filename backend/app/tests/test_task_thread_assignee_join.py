"""cmd_774: タスク専用スレッドに現担当者を必ず参加させる試験。"""
import importlib.util
import sqlite3
from pathlib import Path

import pytest
from jose import jwt
from sqlalchemy.orm import Session

from app import crud, models, schemas
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "backfill_task_thread_assignee.py"


def _hdr(user, actor=None):
    tok = jwt.encode({"sub": user.email}, SECRET_KEY, algorithm=ALGORITHM)
    h = {"Authorization": f"Bearer {tok}"}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor.id)
    return h


@pytest.fixture
def env(db: Session):
    admin = models.User(username="a774", email="a774@example.com",
                        hashed_password=get_password_hash("pw"), role="admin")
    us = [models.User(username=f"u774_{i}", email=f"u774_{i}@example.com",
                      hashed_password=get_password_hash("pw"), role="user") for i in range(3)]
    db.add_all([admin] + us)
    db.commit()
    proj = models.Project(name="P774", status=models.ProjectStatus.PLANNING)
    db.add(proj)
    db.commit()
    task = models.Task(name="T774", project_id=proj.id, assigned_to=us[0].id)
    db.add(task)
    db.commit()
    return admin, us, task


def _make_thread(client, admin, us, task):
    r = client.post("/api/dm/threads", json={"participant_ids": [admin.id, us[0].id], "task_id": task.id},
                    headers=_hdr(admin))
    assert r.status_code == 201, r.text
    return r.json()["thread_id"]


def _members(db, tid):
    db.expire_all()
    return {p.user_id for p in db.query(models.DmThreadParticipant).filter_by(thread_id=tid)}


def _read(client, admin, user, tid):
    return client.get(f"/api/dm/threads/{tid}/messages", headers=_hdr(admin, actor=user)).status_code


def test_reassign_adds_new_assignee_keeps_old(client, db, env):
    admin, us, task = env
    tid = _make_thread(client, admin, us, task)
    assert _read(client, admin, us[1], tid) == 403
    crud.update_task(db, task, schemas.TaskUpdate(assigned_to=us[1].id), actor_id=admin.id)
    assert _read(client, admin, us[1], tid) == 200      # 403 -> 200
    assert _read(client, admin, us[0], tid) == 200      # 旧担当者も読める


def test_reassign_via_bulk_update(client, db, env):
    admin, us, task = env
    tid = _make_thread(client, admin, us, task)
    crud.bulk_update_tasks(db, [task.id], {"assigned_to": us[2].id}, actor_id=admin.id)
    assert us[2].id in _members(db, tid)


def test_post_refetch_adds_missing_and_assignee_idempotent(client, db, env):
    admin, us, task = env
    tid = _make_thread(client, admin, us, task)
    # 担当者を直に差し替え(スレッド側は未反映の状態を作る)
    task.assigned_to = us[1].id
    db.commit()
    r = client.post("/api/dm/threads", json={"participant_ids": [admin.id, us[0].id, us[2].id], "task_id": task.id},
                    headers=_hdr(admin))
    assert r.json()["thread_id"] == tid
    assert _members(db, tid) == {admin.id, us[0].id, us[1].id, us[2].id}
    n = len(_members(db, tid))
    client.post("/api/dm/threads", json={"participant_ids": [admin.id, us[0].id, us[2].id], "task_id": task.id},
                headers=_hdr(admin))
    assert len(_members(db, tid)) == n                   # 二度目は増えない


def test_new_thread_includes_current_assignee(client, db, env):
    admin, us, task = env
    r = client.post("/api/dm/threads", json={"participant_ids": [admin.id, us[1].id], "task_id": task.id},
                    headers=_hdr(admin))
    assert us[0].id in _members(db, r.json()["thread_id"])   # 現担当者 us[0] が自動で入る


def test_one_to_one_thread_untouched(db, env):
    admin, us, task = env
    assert crud.tasks.ensure_users_in_task_dm_thread(db, task.id, [us[1].id]) == []  # 対応表なし


def _load_script():
    spec = importlib.util.spec_from_file_location("backfill774", _SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_backfill_script_dry_run_then_apply_idempotent(client, db, env, tmp_path):
    admin, us, task = env
    tid = _make_thread(client, admin, us, task)
    db.query(models.DmThreadParticipant).filter_by(thread_id=tid, user_id=us[0].id).delete()
    db.commit()
    dbfile = tmp_path / "t.db"
    src = db.get_bind().raw_connection()
    dst = sqlite3.connect(str(dbfile))
    src.driver_connection.backup(dst)
    dst.close()
    m = _load_script()
    assert m.main(["--db", str(dbfile)]) == 0                       # dry-run
    chk = sqlite3.connect(str(dbfile))
    cnt = lambda: chk.execute("SELECT count(*) FROM dm_thread_participants WHERE thread_id=? AND user_id=?",
                              (tid, us[0].id)).fetchone()[0]
    assert cnt() == 0                                                # 書込まれない
    assert m.main(["--db", str(dbfile), "--apply", "--backup-dir", str(tmp_path / "bk")]) == 0
    assert cnt() == 1
    assert m.main(["--db", str(dbfile), "--apply", "--backup-dir", str(tmp_path / "bk")]) == 0
    assert cnt() == 1                                                # 二度流しても増えぬ
    chk.close()
