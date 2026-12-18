"""cmd_815 第一便: R05 既定上限・本体除去 / R07 受領 / R12 追随 / R17 版の正規化"""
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


def _asset(client, env, shot, task, version, name):
    import uuid
    name = uuid.uuid4().hex[:8] + "_" + name  # 保存名の衝突(前回の残りファイル)で 409 にならぬよう一意にする
    return client.post("/api/assets", files={"file": (name, io.BytesIO(b"x"), "video/mp4")},
                       data={"shot_id": str(shot), "task_id": str(task), "version": version}, headers=H(env["admin"].email))


def test_r05_default_limit_applies_and_zero_means_unlimited(client, env, monkeypatch):
    big = base64.b64encode(b"a" * (10 * 1024 * 1024 + 100)).decode()
    body = {"shot_id": env["s1"].id, "overall_comment": "x", "timecodes": [{"timecode": "", "comment": "c", "paint_image": big, "paint_mime": "image/png"}]}
    r = mk(client, env, body)
    assert r.status_code == 422 and "上限" in r.text
    monkeypatch.setenv("RETAKE_PAINT_MAX_BYTES", "0")
    assert mk(client, env, body).status_code == 201


def test_r05_list_omits_paint_body_only_with_flag(client, env, monkeypatch):
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "timecodes": [{"timecode": "", "comment": "c", "paint_image": PNG}]})
    assert r.status_code == 201
    rows = client.get("/api/retakes?project_id=%d" % env["p"].id, headers=H(env["admin"].email)).json()
    assert rows[0]["timecodes"][0]["paint_image"] == PNG and rows[0]["timecodes"][0]["has_paint"] is True
    monkeypatch.setenv("RETAKE_LIST_OMIT_PAINT_BODY", "1")
    rows = client.get("/api/retakes?project_id=%d" % env["p"].id, headers=H(env["admin"].email)).json()
    tc = rows[0]["timecodes"][0]
    assert tc["paint_image"] is None and tc["has_paint"] is True
    # バイト口は従前どおり本体を返す(DB は書き換わっておらぬ)
    g = client.get("/api/retakes/timecodes/%d/paint" % tc["id"], headers=H(env["admin"].email))
    assert g.status_code == 200 and g.content == base64.b64decode(PNG)


def test_r07_acknowledge_get_has_no_side_effect(client, env, db):
    r = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["t1"].id})
    rid = r.json()["id"]
    client.get("/api/retakes?project_id=%d" % env["p"].id, headers=H(env["other"].email))
    db.expire_all()
    assert db.query(models.Retake).get(rid).acknowledged_at is None
    # 権のない者は 403
    assert client.post("/api/retakes/%d/acknowledge" % rid, headers=H(env["plain"].email)).status_code == 403
    a = client.post("/api/retakes/%d/acknowledge" % rid, headers=H(env["other"].email))  # task の担当
    assert a.status_code == 200 and a.json()["acknowledged_by"] == env["other"].id
    first = a.json()["acknowledged_at"]
    b = client.post("/api/retakes/%d/acknowledge" % rid, headers=H(env["admin"].email))
    assert b.json()["acknowledged_at"] == first and b.json()["acknowledged_by"] == env["other"].id


def test_r07_unacknowledged_days_filter(client, env, db):
    from datetime import timedelta
    from app.timezone import now_jst_naive
    old = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "old"}).json()["id"]
    new = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "new"}).json()["id"]
    r = db.query(models.Retake).get(old); r.created_at = r.received_at = now_jst_naive() - timedelta(days=5); db.commit()
    h = H(env["admin"].email)
    ids = [x["id"] for x in client.get("/api/retakes?unacknowledged_days=3", headers=h).json()]
    assert ids == [old]
    item = [x for x in client.get("/api/retakes", headers=h).json() if x["id"] == old][0]
    assert item["unacknowledged_days"] == 5
    client.post("/api/retakes/%d/acknowledge" % old, headers=h)
    assert client.get("/api/retakes?unacknowledged_days=3", headers=h).json() == []
    ro = client.get("/api/readonly/retakes?unacknowledged_days=0", headers={"X-Readonly-Token": "test_readonly_token_abc"})
    assert ro.status_code == 200 and ro.json()["total"] == 1


def test_r12_current_assignee_derived_and_follow_flag(client, env, db, monkeypatch):
    rid = mk(client, env, {"shot_id": env["s1"].id, "overall_comment": "x", "task_id": env["t1"].id}).json()["id"]
    assert db.query(models.Retake).get(rid).assigned_to == env["other"].id
    # 担当替え(フラグ off): assigned_to は発令時のまま・current_assignee_id は今の担当
    t = db.query(models.Task).get(env["t1"].id); t.assigned_to = env["plain"].id; db.commit()
    db.expire_all()
    row = [x for x in client.get("/api/retakes", headers=H(env["admin"].email)).json() if x["id"] == rid][0]
    assert row["assigned_to"] == env["other"].id and row["current_assignee_id"] == env["plain"].id
    # フラグ on: crud.update_task 経由の担当替えで open な行が追随
    monkeypatch.setenv("RETAKE_FOLLOW_TASK_ASSIGNEE", "1")
    from app import retake_lifecycle
    n = retake_lifecycle.follow_task_assignee(db, env["t1"].id, env["other"].id, env["plain"].id)
    db.commit()
    assert n == 1 and db.query(models.Retake).get(rid).assigned_to == env["plain"].id
    # 手で別の人に付けた行は触らぬ
    db.query(models.Retake).get(rid).assigned_to = env["admin"].id; db.commit()
    assert retake_lifecycle.follow_task_assignee(db, env["t1"].id, env["plain"].id, env["other"].id) == 0


def test_r17_version_normalize_flag(client, env, monkeypatch):
    s, t = env["s1"].id, env["t1"].id
    assert _asset(client, env, s, t, "71", "a.mp4").status_code == 201
    # 既定(off)は従来どおり完全一致のみ: "v1" は別版として通る
    assert _asset(client, env, s, t, "v71", "b.mp4").status_code == 201
    monkeypatch.setenv("ASSET_VERSION_NORMALIZE", "1")
    assert _asset(client, env, s, t, "V071", "c.mp4").status_code == 409
    assert _asset(client, env, s, t, "v72", "d.mp4").status_code == 201
    assert _asset(client, env, s, t, "72", "e.mp4").status_code == 409
    rows = client.get("/api/assets?shot_id=%d" % s, headers=H(env["admin"].email)).json()
    dup = {r["version"]: r["version_duplicate"] for r in rows}
    assert dup["71"] is True and dup["v71"] is True and dup["v72"] is False


def test_r17_normalize_function():
    from app.routers.score import _normalize_asset_version as n
    assert n("1") == n("v1") == n(" V01 ") == "1"
    assert n("0") == "0" and n("final") == "final"


def _client_fb(db, env, rid_src="client_fb"):
    from app.timezone import now_jst_naive
    r = models.Retake(shot_id=env["s1"].id, task_id=env["t1"].id, overall_comment="c", source=rid_src,
                      status="open", created_by=env["admin"].id, created_at=now_jst_naive(), received_at=now_jst_naive())
    db.add(r); db.commit()
    return r.id


def test_r09_client_fb_close_flag_off_by_default(db, env):
    from app import retake_lifecycle
    rid = _client_fb(db, env)
    assert retake_lifecycle.close_client_retakes_on_task_status(db, env["t1"].id, "client_ap", env["admin"].id) == 0
    db.commit()
    assert db.query(models.Retake).get(rid).status == "open"


def test_r09_client_ap_closes_and_deliver_needs_client_ap(db, env, monkeypatch):
    from datetime import timedelta
    from app import retake_lifecycle
    from app.timezone import now_jst_naive
    monkeypatch.setenv("RETAKE_CLOSE_CLIENT_FB", "1")
    a = _client_fb(db, env)
    internal = _client_fb(db, env, "internal_qc")
    # client_ap を経ずに deliver → 閉じぬ
    assert retake_lifecycle.close_client_retakes_on_task_status(db, env["t1"].id, "deliver", 1) == 0
    # client_ap → 先方FB のみ closed(reason=client_ap)・社内QCは閉じぬ
    assert retake_lifecycle.close_client_retakes_on_task_status(db, env["t1"].id, "client_ap", env["admin"].id) == 1
    db.commit()
    r = db.query(models.Retake).get(a)
    assert r.status == "closed" and r.closed_reason == "client_ap" and r.closed_by == env["admin"].id
    assert db.query(models.Retake).get(internal).status == "open"
    # deliver: 届いた後の client_ap 履歴が在る行だけ
    b = _client_fb(db, env)
    db.add(models.TaskStatusHistory(task_id=env["t1"].id, status=models.TaskStatus.CLIENT_AP, changed_at=now_jst_naive() + timedelta(seconds=5))); db.commit()
    assert retake_lifecycle.close_client_retakes_on_task_status(db, env["t1"].id, "deliver", 1) == 1
    db.commit()
    assert db.query(models.Retake).get(b).closed_reason == "deliver"
