"""cmd_809 段2: R01/R03/R04/R12/R13/R19(暫定)/R20 + F1(空の発令)"""
import json
import pytest
from jose import jwt
from app import models, schemas
from app.security import SECRET_KEY, ALGORITHM, get_password_hash


def H(email, actor=None):
    h = {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture
def env(db):
    admin = models.User(username="adm", email="adm@example.com", hashed_password=get_password_hash("p"), role="admin", is_active=True)
    plain = models.User(username="usr", email="usr@example.com", hashed_password=get_password_hash("p"), role="user", is_active=True)
    off = models.User(username="off", email="off@example.com", hashed_password=get_password_hash("p"), role="user", is_active=False)
    db.add_all([admin, plain, off]); db.commit()
    p = models.Project(name="P", display_status="online"); db.add(p); db.commit()
    s1 = models.Shot(project_id=p.id, seq_code="s", shot_code="s001")
    s2 = models.Shot(project_id=p.id, seq_code="s", shot_code="s002")
    db.add_all([s1, s2]); db.commit()
    t1 = models.Task(name="T1", project_id=p.id, shot_id=s1.id, status=models.TaskStatus.WIP, assigned_to=plain.id, display_status="online")
    t2 = models.Task(name="T2", project_id=p.id, shot_id=s2.id, status=models.TaskStatus.WIP, display_status="online")
    db.add_all([t1, t2]); db.commit()
    a1 = models.Asset(shot_id=s1.id, task_id=t1.id, version="1", file_path="x", created_by=admin.id)
    a2 = models.Asset(shot_id=s2.id, task_id=t2.id, version="1", file_path="y", created_by=admin.id)
    db.add_all([a1, a2]); db.commit()
    return dict(admin=admin, plain=plain, off=off, s1=s1, s2=s2, t1=t1, t2=t2, a1=a1, a2=a2)


def post(client, env, body, who="admin", actor=None):
    return client.post("/api/retakes", json=body, headers=H(env[who].email, actor))


def test_plain_create_regression(client, env):
    r = post(client, env, {"shot_id": env["s1"].id, "overall_comment": "直して", "timecodes": [{"timecode": "00:01", "comment": "c"}]})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["source"] == "internal_qc" and len(b["timecodes"]) == 1


def test_empty_retake_rejected(client, env):
    sid = env["s1"].id
    assert post(client, env, {"shot_id": sid}).status_code == 422
    assert post(client, env, {"shot_id": sid, "overall_comment": "  ", "timecodes": [{"timecode": "", "comment": ""}]}).status_code == 422
    assert post(client, env, {"shot_id": sid, "overall_comment": "本文のみ"}).status_code == 201
    assert post(client, env, {"shot_id": sid, "timecodes": [{"timecode": "", "comment": "cのみ"}]}).status_code == 201


def test_alias_absorb_and_count(client, env, db):
    r = post(client, env, {"shot_id": env["s1"].id, "direction": "旧名", "due_date": "2026-12-20T00:00:00",
                           "comments": [{"timecode": "00:02", "comment": "x"}], "retake_id": "rq-1",
                           "ref_a": "/nas/a.png", "ref_a_count": 1})
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["overall_comment"] == "旧名" and b["client_request_id"] == "rq-1"
    assert b["deadline"].startswith("2026-12-20") and len(b["timecodes"]) == 1
    assert json.loads(b["attachments"]) == ["/nas/a.png"]
    ev = db.query(models.AuditLog).filter(models.AuditLog.action == "retake.alias_used").all()
    assert len(ev) == 1
    d = json.loads(ev[0].detail)
    assert "旧名" not in ev[0].detail and "direction" in d["aliases"]


def test_alias_and_canonical_together_422(client, env):
    sid = env["s1"].id
    assert post(client, env, {"shot_id": sid, "direction": "a", "overall_comment": "b"}).status_code == 422
    assert post(client, env, {"shot_id": sid, "overall_comment": "b", "retake_id": "k", "client_request_id": "k"}).status_code == 422
    assert post(client, env, {"shot_id": sid, "overall_comment": "b", "ref_x": "p", "attachments": ["q"]}).status_code == 422


def test_unknown_keys_flag(client, env, monkeypatch):
    body = {"shot_id": env["s1"].id, "overall_comment": "b", "zzz": 1}
    monkeypatch.delenv("RETAKE_STRICT_KEYS", raising=False)
    assert post(client, env, body).status_code == 201
    monkeypatch.setenv("RETAKE_STRICT_KEYS", "on")
    assert post(client, env, body).status_code == 422
    # 別名・正名のみなら strict でも通る
    assert post(client, env, {"shot_id": env["s1"].id, "direction": "b"}).status_code == 201


def test_idempotency_200_409(client, env, db):
    body = {"shot_id": env["s1"].id, "overall_comment": "同じ", "client_request_id": "k1", "timecodes": [{"timecode": "1", "comment": "a"}]}
    r1 = post(client, env, body); assert r1.status_code == 201
    r2 = post(client, env, body); assert r2.status_code == 200
    assert r2.json()["id"] == r1.json()["id"]
    assert db.query(models.Retake).count() == 1
    assert post(client, env, {**body, "overall_comment": "違う"}).status_code == 409
    # 空白差は同じ内容扱い
    assert post(client, env, {**body, "overall_comment": " 同じ "}).status_code == 200
    # source が違えば別行
    r3 = post(client, env, {**body, "source": "client_fb", "task_id": env["t1"].id, "asset_id": env["a1"].id})
    assert r3.status_code == 201 and r3.json()["id"] != r1.json()["id"]


def test_shot_task_asset_ownership(client, env):
    s1 = env["s1"].id
    assert post(client, env, {"shot_id": 99999, "overall_comment": "x"}).status_code == 422
    assert post(client, env, {"shot_id": s1, "overall_comment": "x", "task_id": env["t2"].id}).status_code == 422
    assert post(client, env, {"shot_id": s1, "overall_comment": "x", "task_id": 99999}).status_code == 422
    assert post(client, env, {"shot_id": s1, "overall_comment": "x", "asset_id": env["a2"].id}).status_code == 422
    assert post(client, env, {"shot_id": s1, "overall_comment": "x", "task_id": env["t1"].id, "asset_id": env["a1"].id}).status_code == 201
    # internal_qc は空で通る
    assert post(client, env, {"shot_id": s1, "overall_comment": "x"}).status_code == 201


def test_client_fb_requires_task_and_asset_or_reasons(client, env):
    base = {"shot_id": env["s1"].id, "overall_comment": "x", "source": "client_fb"}
    assert post(client, env, base).status_code == 422
    assert post(client, env, {**base, "task_id": env["t1"].id}).status_code == 422
    assert post(client, env, {**base, "task_missing_reason": "未割当", "asset_missing_reason": "素材なし"}).status_code == 201


def test_client_fb_admin_only_and_actor_pinned(client, env):
    body = {"shot_id": env["s1"].id, "overall_comment": "x", "source": "client_fb", "task_missing_reason": "r", "asset_missing_reason": "r"}
    assert post(client, env, body, who="plain").status_code == 403
    r = post(client, env, body, who="admin", actor=env["plain"].id)  # ヘッダの名乗りは無視
    assert r.status_code == 201
    assert r.json()["created_by"] == env["admin"].id


def test_actor_header_validation(client, env):
    body = {"shot_id": env["s1"].id, "overall_comment": "x"}
    r = post(client, env, body, actor=env["off"].id)
    assert r.status_code == 422
    r = post(client, env, body, actor=987654)
    assert r.status_code == 422
    r = post(client, env, body, actor=env["plain"].id)
    assert r.status_code == 201 and r.json()["created_by"] == env["plain"].id


def test_assigned_to(client, env):
    sid, tid = env["s1"].id, env["t1"].id
    r = post(client, env, {"shot_id": sid, "overall_comment": "x", "assigned_to": env["admin"].id})
    assert r.json()["assigned_to"] == env["admin"].id
    assert post(client, env, {"shot_id": sid, "overall_comment": "x", "assigned_to": 987654}).status_code == 422
    assert post(client, env, {"shot_id": sid, "overall_comment": "x", "assigned_to": env["off"].id}).status_code == 422
    r = post(client, env, {"shot_id": sid, "overall_comment": "x", "task_id": tid})
    assert r.json()["assigned_to"] == env["plain"].id  # task の担当から補う


def test_refs_patch(client, env):
    r = post(client, env, {"shot_id": env["s1"].id, "overall_comment": "x"}, who="plain")
    rid = r.json()["id"]
    ok = client.patch(f"/api/retakes/{rid}/refs", json={"thread_id": "T", "message_id": "M"}, headers=H(env["plain"].email))
    assert ok.status_code == 200 and ok.json()["thread_id"] == "T"
    # 他人は不可・admin は可
    other = models.User  # noqa
    r2 = post(client, env, {"shot_id": env["s1"].id, "overall_comment": "y"}, who="admin")
    ng = client.patch(f"/api/retakes/{r2.json()['id']}/refs", json={"thread_id": "T"}, headers=H(env["plain"].email))
    assert ng.status_code == 403
    assert client.patch(f"/api/retakes/{rid}/refs", json={"message_id": "M2"}, headers=H(env["admin"].email)).status_code == 200
