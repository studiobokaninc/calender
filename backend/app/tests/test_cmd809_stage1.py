"""cmd_809 段1: R02(列・索引・migrate) / R10(updated_at) / R15(履歴の道の印・操作者不明)"""
import os
import sqlite3
import tempfile
import pytest
from jose import jwt
from app import models, crud, schemas
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

CONTRACT_COLS = [
    "client_request_id", "source", "client_fb_ref", "task_id", "task_missing_reason",
    "asset_id", "asset_missing_reason", "reference_url", "attachments", "received_at",
    "thread_id", "message_id", "closed_at", "closed_by", "closed_reason", "introduced_by",
]


def _headers(email):
    return {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}


def _user(db, name="u1", role="admin"):
    u = models.User(username=name, email=f"{name}@example.com",
                    hashed_password=get_password_hash("pw"), role=role, is_active=True)
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _shot(db):
    p = models.Project(name="P", display_status="online")
    db.add(p)
    db.commit()
    s = models.Shot(project_id=p.id, seq_code="s", shot_code="s001")
    db.add(s)
    db.commit()
    db.refresh(s)
    return p, s


def test_model_has_contract_columns(db):
    cols = {r[1] for r in db.get_bind().connect().exec_driver_sql("PRAGMA table_info(retakes)").fetchall()}
    for c in CONTRACT_COLS:
        assert c in cols


def _old_retakes_db(path):
    """全表を create_all で作り、retakes だけ旧形(契約列・updated_at なし)に作り直す"""
    from sqlalchemy import create_engine
    from app.database import Base
    eng = create_engine("sqlite:///" + path)
    Base.metadata.create_all(bind=eng)
    eng.dispose()
    con = sqlite3.connect(path)
    con.execute("DROP TABLE retake_timecodes")
    con.execute("DROP TABLE retakes")
    con.execute("""CREATE TABLE retakes (id INTEGER PRIMARY KEY, shot_id INTEGER, overall_comment TEXT,
        status VARCHAR(50), priority VARCHAR(50), deadline DATETIME, assigned_to INTEGER,
        created_by INTEGER, created_at DATETIME)""")
    con.execute("INSERT INTO retakes (shot_id, overall_comment, status, created_by) VALUES (1,'a','open',1)")
    con.execute("INSERT INTO retakes (shot_id, overall_comment, status, created_by) VALUES (1,'b','open',1)")
    con.commit()
    con.close()


def test_migrate_idempotent_on_old_db(monkeypatch):
    """旧DB(列なし・updated_at無し)に check_and_migrate_db を2回: 冪等・行数不変・source既定・一意索引"""
    from app import db_auto_migrate
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        fake_mod_dir = os.path.join(d, "app")
        os.makedirs(fake_mod_dir)
        dbp = os.path.join(fake_mod_dir, "project_management.db")
        _old_retakes_db(dbp)
        monkeypatch.setattr(db_auto_migrate, "__file__", os.path.join(fake_mod_dir, "db_auto_migrate.py"))
        for _ in range(2):
            db_auto_migrate.check_and_migrate_db()
        con = sqlite3.connect(dbp)
        cols = {r[1] for r in con.execute("PRAGMA table_info(retakes)")}
        for c in CONTRACT_COLS:
            assert c in cols
        assert con.execute("SELECT COUNT(*) FROM retakes").fetchone()[0] == 2
        assert [r[0] for r in con.execute("SELECT source FROM retakes")] == ["internal_qc", "internal_qc"]
        idx = {r[1]: r[2] for r in con.execute("PRAGMA index_list(retakes)")}
        assert idx.get("uq_retakes_source_client_request") == 1  # unique
        # 既存行(client_request_id NULL)が複数あっても一意索引は壊れず、同鍵の重複だけ拒む
        con.execute("INSERT INTO retakes (shot_id, created_by, source, client_request_id) VALUES (1,1,'client_fb','k1')")
        with pytest.raises(sqlite3.IntegrityError):
            con.execute("INSERT INTO retakes (shot_id, created_by, source, client_request_id) VALUES (1,1,'client_fb','k1')")
        con.execute("INSERT INTO retakes (shot_id, created_by, source, client_request_id) VALUES (1,1,'internal_qc','k1')")
        con.close()
        import gc; gc.collect()


def test_create_retake_fills_updated_at(client, db):
    u = _user(db)
    _, s = _shot(db)
    r = client.post("/api/retakes", json={"shot_id": s.id, "overall_comment": "x"}, headers=_headers(u.email))
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["updated_at"] is not None
    assert body["source"] == "internal_qc"
    assert body["created_at"] == body["updated_at"]


def test_history_change_source_and_no_assignee_fill(db):
    actor = _user(db, "act", "user")
    asg = _user(db, "asg", "user")
    p = models.Project(name="P2", display_status="online")
    db.add(p); db.commit()
    t = models.Task(name="T", project_id=p.id, status=models.TaskStatus.WIP, assigned_to=asg.id, display_status="online")
    db.add(t); db.commit(); db.refresh(t)
    # 操作者不明(None)・bulk_update: 担当者で埋めず NULL・道の印は bulk_update
    crud.update_task(db, t, schemas.TaskUpdate(status="qc"), actor_id=None,
                     change_source=models.TaskChangeSource.BULK_UPDATE)
    h = db.query(models.TaskStatusHistory).filter_by(task_id=t.id).order_by(models.TaskStatusHistory.id.desc()).first()
    assert h.changed_by is None
    assert h.change_source == "bulk_update"
    # 操作者あり・既定は manual
    crud.update_task(db, t, schemas.TaskUpdate(status="wip"), actor_id=actor.id)
    h = db.query(models.TaskStatusHistory).filter_by(task_id=t.id).order_by(models.TaskStatusHistory.id.desc()).first()
    assert h.changed_by == actor.id
    assert h.change_source == "manual"


def test_approve_endpoints_stamp_change_source(client, db):
    u = _user(db)
    p, s = _shot(db)
    t = models.Task(name="T", project_id=p.id, shot_id=s.id, status=models.TaskStatus.QC, display_status="online")
    db.add(t); db.commit(); db.refresh(t)
    r = client.post(f"/api/tasks/{t.id}/approve", headers=_headers(u.email))
    assert r.status_code == 200, r.text
    h = db.query(models.TaskStatusHistory).filter_by(task_id=t.id).order_by(models.TaskStatusHistory.id.desc()).first()
    assert h.change_source == "score_approve" and h.changed_by == u.id
    t2 = models.Task(name="T2", project_id=p.id, shot_id=s.id, status=models.TaskStatus.QC, display_status="online")
    db.add(t2); db.commit(); db.refresh(t2)
    r = client.post(f"/api/shots/{s.id}/approve", headers=_headers(u.email))
    assert r.status_code == 200, r.text
    h = db.query(models.TaskStatusHistory).filter_by(task_id=t2.id).order_by(models.TaskStatusHistory.id.desc()).first()
    assert h.change_source == "score_approve"
