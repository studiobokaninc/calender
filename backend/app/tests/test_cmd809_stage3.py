"""cmd_809 段3: R14/R08/R11/R05/R17/R06/R16/R19 + N3"""
import base64
import io
import json
import os
import pytest
from jose import jwt
from app import models, schemas, crud
from app.crud import tasks as crud_tasks
from app import status_transitions
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

PNG = base64.b64encode(b"\x89PNG-fake-bytes" * 10).decode()


def H(email, actor=None):
    h = {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture(autouse=True)
def enforce_on(monkeypatch):
    monkeypatch.setenv("TASK_TRANSITION_ENFORCE", "on")
    monkeypatch.setenv("SCORE_READONLY_TOKEN", "test_readonly_token_abc")
    monkeypatch.delenv("RETAKE_PAINT_MAX_BYTES", raising=False)


@pytest.fixture
def env(db):
    admin = models.User(username="adm", email="adm@example.com", hashed_password=get_password_hash("p"), role="admin", is_active=True)
    plain = models.User(username="usr", email="usr@example.com", hashed_password=get_password_hash("p"), role="user", is_active=True)
    other = models.User(username="oth", email="oth@example.com", hashed_password=get_password_hash("p"), role="user", is_active=True)
    db.add_all([admin, plain, other]); db.commit()
    p = models.Project(name="P", display_status="online"); db.add(p)
    p2 = models.Project(name="P2", display_status="online"); db.add(p2); db.commit()
    s1 = models.Shot(project_id=p.id, seq_code="s", shot_code="s001")
    s3 = models.Shot(project_id=p2.id, seq_code="s", shot_code="s900")
    db.add_all([s1, s3]); db.commit()
    t1 = models.Task(name="T1", project_id=p.id, shot_id=s1.id, status=models.TaskStatus.QC, assigned_to=other.id, display_status="online")
    tnos = models.Task(name="Tnoshot", project_id=p.id, shot_id=None, status=models.TaskStatus.WIP, display_status="online")
    db.add_all([t1, tnos]); db.commit()
    return dict(admin=admin, plain=plain, other=other, p=p, p2=p2, s1=s1, s3=s3, t1=t1, tnos=tnos)


def mk(client, env, body, who="admin", actor=None):
    return client.post("/api/retakes", json=body, headers=H(env[who].email, actor))


def hist(db, tid):
    return db.query(models.TaskStatusHistory).filter_by(task_id=tid).order_by(models.TaskStatusHistory.id.desc()).first()


def test_n3_task_without_shot_passes(client, env):
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["tnos"].id})
    assert r.status_code == 201, r.text


def test_r14b_create_retake_sets_qc_fb_without_role_gate(client, env, db):
    # 役職なし(plain)が名乗って発令 → Calendar 自身が qc_fb へ(同一取引・内部書込)
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["t1"].id}, actor=env["plain"].id)
    assert r.status_code == 201, r.text
    db.expire_all()
    t = db.query(models.Task).get(env["t1"].id)
    assert t.status == models.TaskStatus.QC_FB
    h = hist(db, t.id)
    assert h.change_source == "score_retake" and h.changed_by == env["plain"].id
    # 再送(冪等)・既に qc_fb でも履歴を増やさぬ
    n = db.query(models.TaskStatusHistory).filter_by(task_id=t.id).count()
    mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "y", "task_id": env["t1"].id}, actor=env["plain"].id)
    assert db.query(models.TaskStatusHistory).filter_by(task_id=t.id).count() == n


def test_r14b_not_for_client_fb(client, env, db):
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["t1"].id,
                         "source": "client_fb", "asset_missing_reason": "なし"})
    assert r.status_code == 201, r.text
    db.expire_all()
    assert db.query(models.Task).get(env["t1"].id).status == models.TaskStatus.QC


def test_r14a_exempt_only_with_own_open_retake(client, env, db):
    mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["t1"].id}, actor=env["plain"].id)
    t = db.query(models.Task).get(env["t1"].id)

    def reset():
        t.status = models.TaskStatus.QC; db.commit()
    # 作った本人 → 通る
    reset()
    crud.update_task(db, t, schemas.TaskUpdate(status="qc_fb"), actor_id=env["plain"].id)
    assert t.status == models.TaskStatus.QC_FB and hist(db, t.id).change_source == "score_retake"
    # 他者(retake を作っていない)→ 役職なしゆえ拒否
    reset()
    with pytest.raises(status_transitions.TransitionError):
        crud.update_task(db, t, schemas.TaskUpdate(status="qc_fb"), actor_id=env["other"].id)
    # retake が閉じたら免除なし
    rt = db.query(models.Retake).first(); rt.status = "closed"; db.commit()
    reset()
    with pytest.raises(status_transitions.TransitionError):
        crud.update_task(db, t, schemas.TaskUpdate(status="qc_fb"), actor_id=env["plain"].id)


def test_r08_ap_closes_internal_not_client_fb_and_successor(client, env, db):
    sid, tid = env["s1"].id, env["t1"].id
    a = mk(client, env, {"shot_id": sid, "overall_comment": "a", "task_id": tid}).json()
    c = mk(client, env, {"shot_id": sid, "overall_comment": "c", "task_id": tid, "source": "client_fb", "asset_missing_reason": "r"}).json()
    # 後継: 同じ task・同じ source の先の open が closed(reason=successor)
    b = mk(client, env, {"shot_id": sid, "overall_comment": "b", "task_id": tid}).json()
    db.expire_all()
    ra = db.query(models.Retake).get(a["id"])
    assert ra.status == "closed" and ra.closed_reason == "successor"
    assert db.query(models.Retake).get(c["id"]).status == "open"  # source 違いは閉じぬ
    # ap(approve)で b が closed(reason=ap)・client_fb は閉じぬ
    r = client.post(f"/api/tasks/{tid}/approve", headers=H(env["admin"].email))
    assert r.status_code == 200, r.text
    db.expire_all()
    rb = db.query(models.Retake).get(b["id"])
    assert rb.status == "closed" and rb.closed_reason == "ap" and rb.closed_at is not None
    assert db.query(models.Retake).get(c["id"]).status == "open"


def test_r08_update_task_ap_closes(client, env, db):
    tid = env["t1"].id
    b = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "b", "task_id": tid}).json()
    t = db.query(models.Task).get(tid)
    crud.update_task(db, t, schemas.TaskUpdate(status="ap"), actor_id=env["admin"].id)
    db.expire_all()
    assert db.query(models.Retake).get(b["id"]).closed_reason == "ap"


def test_r05_paint_mime_limit_and_bytes_endpoint(client, env, monkeypatch):
    sid = env["s1"].id
    bad = mk(client, env, {"shot_id": sid, "overall_comment": "x", "timecodes": [{"timecode": "1", "paint_image": PNG, "paint_mime": "text/html"}]})
    assert bad.status_code == 422
    ok = mk(client, env, {"shot_id": sid, "overall_comment": "x", "timecodes": [{"timecode": "1", "paint_image": PNG}]})
    assert ok.status_code == 201
    tc = ok.json()["timecodes"][0]
    assert tc["has_paint"] is True
    r = client.get(f"/api/retakes/timecodes/{tc['id']}/paint", headers=H(env["admin"].email))
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content == base64.b64decode(PNG)
    monkeypatch.setenv("RETAKE_PAINT_MAX_BYTES", "10")
    over = mk(client, env, {"shot_id": sid, "overall_comment": "x", "timecodes": [{"timecode": "1", "paint_image": PNG}]})
    assert over.status_code == 422 and "上限" in json.dumps(over.json(), ensure_ascii=False)
    # 絵なしの行は上限の影響を受けぬ
    assert mk(client, env, {"shot_id": sid, "overall_comment": "x", "timecodes": [{"timecode": "1", "comment": "c"}]}).status_code == 201


def test_r06_resolution_and_unresolved_count(client, env, db):
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x",
                         "timecodes": [{"timecode": "", "comment": "時刻なし"}, {"timecode": "00:02", "comment": "b"}]})
    assert r.status_code == 201
    body = r.json()
    assert body["unresolved_rows"] == 2
    tc1 = body["timecodes"][0]["id"]
    p = client.patch(f"/api/retakes/timecodes/{tc1}/resolution", json={"resolution_status": "resolved", "resolution_reason": "直した"},
                     headers=H(env["admin"].email))
    assert p.status_code == 200 and p.json()["resolution_status"] == "resolved" and p.json()["resolved_by"] == env["admin"].id
    # 他人は 403
    assert client.patch(f"/api/retakes/timecodes/{tc1}/resolution", json={"resolution_status": "unresolved"},
                        headers=H(env["plain"].email)).status_code == 403
    # 閉じる時に未対応n行を名乗るだけ(閉じは手動)
    c = client.patch(f"/api/retakes/{body['id']}/status", json={"status": "closed"}, headers=H(env["admin"].email))
    assert c.status_code == 200 and c.json()["unresolved_rows"] == 1 and c.json()["closed_reason"] == "manual"


def test_r11_project_filter_and_paging(client, env, db):
    for i in range(3):
        mk(client, env, {"shot_id": env["s1"].id, "overall_comment": f"a{i}"})
    mk(client, env, {"shot_id": env["s3"].id, "overall_comment": "other proj"})
    hdr = {"X-Readonly-Token": "test_readonly_token_abc"}
    r = client.get(f"/api/readonly/retakes?project_id={env['p'].id}&limit=2", headers=hdr)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["total"] == 3 and len(j["items"]) == 2 and "stage" in j["items"][0]
    r = client.get(f"/api/retakes?project_id={env['p'].id}&limit=2&offset=2", headers=H(env["admin"].email))
    assert r.headers["X-Total-Count"] == "3" and len(r.json()) == 1
    # 未指定は従前どおり全件・ヘッダなし
    r = client.get(f"/api/retakes?project_id={env['p'].id}", headers=H(env["admin"].email))
    assert len(r.json()) == 3 and "X-Total-Count" not in r.headers


_U = __import__("uuid").uuid4().hex[:8]


def _upload(client, env, version="1", name="a.txt", task=None, shot=None):
    name = f"{_U}_{name}"
    return client.post("/api/assets", data={"shot_id": str(shot or env["s1"].id), "task_id": str(task or env["t1"].id), "version": version},
                       files={"file": (name, io.BytesIO(b"hello"), "text/plain")}, headers=H(env["admin"].email))


def test_r17_duplicate_version_409_and_existing_file_kept(client, env, db):
    r1 = _upload(client, env, name="dupe_a.txt")
    assert r1.status_code == 201, r1.text
    path = r1.json()["file_path"]
    before = open(path, "rb").read()
    r2 = _upload(client, env, name="dupe_b.txt")  # 同 (shot,task,版)
    assert r2.status_code == 409
    # 版違いは通る・"1" と "v1" は別(完全一致)
    assert _upload(client, env, version="v1", name="dupe_c.txt").status_code == 201
    assert _upload(client, env, version="2", name="dupe_a.txt").status_code == 201  # 同名ファイル名でも版が違えば別パス
    assert open(path, "rb").read() == before
    # 空 task の組は検査の外
    r = client.post("/api/assets", data={"shot_id": str(env["s1"].id), "version": "1"},
                    files={"file": (_U + "_n1.txt", io.BytesIO(b"x"), "text/plain")}, headers=H(env["admin"].email))
    assert r.status_code == 201
    r = client.post("/api/assets", data={"shot_id": str(env["s1"].id), "version": "1"},
                    files={"file": (_U + "_n2.txt", io.BytesIO(b"x"), "text/plain")}, headers=H(env["admin"].email))
    assert r.status_code == 201
    # 既存同名ファイルがあれば(DB行なしでも)上書きせず 409
    r = _upload(client, env, version="9", name="orph.txt")
    assert r.status_code == 201
    row = db.query(models.Asset).get(r.json()["id"]); db.delete(row); db.commit()
    assert _upload(client, env, version="9", name="orph.txt").status_code == 409
    assert os.path.exists(r.json()["file_path"])


def test_r17_list_marks_existing_duplicates(client, env, db):
    for fp in ("x1", "x2"):
        db.add(models.Asset(shot_id=env["s1"].id, task_id=env["t1"].id, version="3", file_path=fp, created_by=env["admin"].id))
    db.add(models.Asset(shot_id=env["s1"].id, task_id=env["t1"].id, version="4", file_path="y", created_by=env["admin"].id))
    db.commit()
    rows = client.get(f"/api/assets?shot_id={env['s1'].id}", headers=H(env["admin"].email)).json()
    by_ver = {}
    for a in rows:
        by_ver.setdefault(a["version"], []).append(a["version_duplicate"])
    assert by_ver["3"] == [True, True] and by_ver["4"] == [False]


def test_r16_rejection_audit_row_without_body(env, db):
    t = env["t1"]
    t.status = models.TaskStatus.QC; db.commit()
    with pytest.raises(status_transitions.TransitionError) as ei:
        crud.update_task(db, t, schemas.TaskUpdate(status="ap"), actor_id=env["plain"].id)
    crud_tasks.audit_transition_rejected(db, ei.value, "tasks_update")
    ev = db.query(models.AuditLog).filter(models.AuditLog.action == "task.transition_rejected").all()
    assert len(ev) == 1
    d = json.loads(ev[0].detail)
    assert d["from"] == "qc" and d["to"] == "ap" and d["route"] == "tasks_update" and ev[0].target_id == t.id
    assert ev[0].actor_uid == env["plain"].id


def test_r16_warn_writes_no_audit(env, db, monkeypatch):
    monkeypatch.setenv("TASK_TRANSITION_ENFORCE", "warn")
    t = env["t1"]
    crud.update_task(db, t, schemas.TaskUpdate(status="ap"), actor_id=env["plain"].id)
    assert db.query(models.AuditLog).filter(models.AuditLog.action == "task.transition_rejected").count() == 0


def test_r19_client_fb_gate_and_attachment_refs_only(client, env):
    body = {"shot_id": env["s1"].id, "overall_comment": "先方", "source": "client_fb", "client_request_id": "dc-1",
            "task_id": env["t1"].id, "asset_missing_reason": "素材なし", "attachments": ["//nas/x/a.png"],
            "received_at": "2026-12-17T10:00:00+09:00", "client_fb_ref": "FB-7"}
    assert mk(client, env, body, who="plain").status_code == 403
    r = mk(client, env, body)
    assert r.status_code == 201, r.text
    j = r.json()
    assert json.loads(j["attachments"]) == ["//nas/x/a.png"] and j["received_at"].startswith("2026-12-17T10:00")
    assert mk(client, env, body).status_code == 200  # 同鍵再送
    assert mk(client, env, {**body, "client_request_id": "dc-2", "attachments": ["x" * 2000]}).status_code == 422


def test_r06_migrate_adds_timecode_resolution_cols(monkeypatch):
    import sqlite3, tempfile
    from sqlalchemy import create_engine
    from app.database import Base
    from app import db_auto_migrate
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as d:
        mod_dir = os.path.join(d, "app"); os.makedirs(mod_dir)
        dbp = os.path.join(mod_dir, "project_management.db")
        eng = create_engine("sqlite:///" + dbp); Base.metadata.create_all(bind=eng); eng.dispose()
        con = sqlite3.connect(dbp)
        con.execute("DROP TABLE retake_timecodes")
        con.execute("CREATE TABLE retake_timecodes (id INTEGER PRIMARY KEY, retake_id INTEGER, timecode VARCHAR(20) NOT NULL, comment TEXT, paint_image TEXT, paint_mime VARCHAR(50) NOT NULL DEFAULT 'image/png')")
        con.execute("INSERT INTO retake_timecodes (retake_id, timecode, comment) VALUES (1, '00:01', 'keep')")
        con.commit(); con.close()
        monkeypatch.setattr(db_auto_migrate, "__file__", os.path.join(mod_dir, "db_auto_migrate.py"))
        for _ in range(2):
            db_auto_migrate.check_and_migrate_db()
        con = sqlite3.connect(dbp)
        cols = {r[1] for r in con.execute("PRAGMA table_info(retake_timecodes)")}
        assert {"resolution_status", "resolution_reason", "resolved_at", "resolved_by"} <= cols
        assert con.execute("SELECT comment, resolution_status FROM retake_timecodes").fetchall() == [("keep", None)]
        con.execute("INSERT INTO retake_timecodes (retake_id, timecode) VALUES (1, '')")  # 空文字の timecode は NOT NULL のまま可
        con.close()
