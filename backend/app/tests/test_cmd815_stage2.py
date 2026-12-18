"""cmd_815 第二便: R13 権の列・ヘッダ拒否 / R19 登録口 / R21 閲覧口の所属検査 / R22・R35 shot を task から補う"""
import pytest
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash


def H(email, actor=None):
    h = {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture(autouse=True)
def base_env(monkeypatch):
    monkeypatch.setenv("TASK_TRANSITION_ENFORCE", "on")
    for k in ("ACTOR_HEADER_STRICT", "VIEW_MEMBERSHIP_ENFORCE", "RETAKE_SHOT_FROM_TASK"):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def env(db):
    def u(n, role="user", reg=False):
        return models.User(username=n, email=n + "@example.com", hashed_password=get_password_hash("p"),
                           role=role, is_active=True, can_register_client_fb=reg)
    admin, plain, reg, member = u("adm", "admin"), u("usr"), u("reg", reg=True), u("mem")
    db.add_all([admin, plain, reg, member]); db.commit()
    p1 = models.Project(name="P1", display_status="online")
    p2 = models.Project(name="P2", display_status="online")
    db.add_all([p1, p2]); db.commit()
    s1 = models.Shot(project_id=p1.id, seq_code="s", shot_code="s001")
    s2 = models.Shot(project_id=p2.id, seq_code="s", shot_code="s900")
    db.add_all([s1, s2]); db.commit()
    t1 = models.Task(name="T1", project_id=p1.id, shot_id=s1.id, status=models.TaskStatus.WIP, assigned_to=member.id, display_status="online")
    tno = models.Task(name="Tno", project_id=p1.id, shot_id=None, status=models.TaskStatus.WIP, display_status="online")
    db.add_all([t1, tno]); db.commit()
    return dict(admin=admin, plain=plain, reg=reg, member=member, p1=p1, p2=p2, s1=s1, s2=s2, t1=t1, tno=tno)


def fb(env, **kw):
    b = {"shot_id": env["s1"].id, "overall_comment": "x", "source": "client_fb", "task_id": env["t1"].id,
         "client_request_id": "d1-c1", "client_fb_ref": "c001-1218",
         "asset_missing_reason": "未納品"}
    b.update(kw)
    return b


# ---- R13/R19 ----
def test_client_fb_requires_admin_or_flag(client, env):
    assert client.post("/api/retakes", json=fb(env), headers=H(env["plain"].email)).status_code == 403
    r = client.post("/api/retakes", json=fb(env), headers=H(env["reg"].email, actor=env["admin"].id))
    assert r.status_code == 201 and r.json()["created_by"] == env["reg"].id  # ヘッダは使わず認証本人に固定
    assert client.post("/api/retakes", json=fb(env, client_request_id="d1-c2"), headers=H(env["admin"].email)).status_code == 201


def test_flag_does_not_gate_score_path(client, env):
    r = client.post("/api/retakes", json={"shot_id": env["s1"].id, "overall_comment": "x"}, headers=H(env["plain"].email))
    assert r.status_code == 201


def test_grant_only_by_admin(client, env, db):
    uid = env["plain"].id
    r = client.put("/api/users/%d" % uid, json={"can_register_client_fb": True}, headers=H(env["plain"].email))
    assert r.status_code == 403
    r = client.put("/api/users/%d" % uid, json={"can_register_client_fb": True}, headers=H(env["admin"].email))
    assert r.status_code == 200 and r.json()["can_register_client_fb"] is True
    db.refresh(env["plain"]); assert env["plain"].can_register_client_fb is True
    # 権に触れぬ更新は列を変えぬ
    r = client.put("/api/users/%d" % uid, json={"full_name": "Z"}, headers=H(env["plain"].email))
    assert r.status_code == 200 and r.json()["can_register_client_fb"] is True


def test_create_user_with_grant(client, env, db):
    body = {"email": "new@example.com", "username": "newu", "password": "pw12345678", "can_register_client_fb": True}
    r = client.post("/api/users", json=body, headers=H(env["admin"].email))
    assert r.status_code == 201 and r.json()["can_register_client_fb"] is True
    body2 = {"email": "new2@example.com", "username": "newu2", "password": "pw12345678"}
    r = client.post("/api/users", json=body2, headers=H(env["admin"].email))
    assert r.status_code == 201 and r.json()["can_register_client_fb"] is False


def test_actor_header_silently_dropped_by_default_rejected_with_flag(client, env, monkeypatch):
    body = {"shot_id": env["s1"].id, "overall_comment": "x"}
    r = client.post("/api/retakes", json=body, headers=H(env["plain"].email, actor=env["member"].id))
    assert r.status_code == 201 and r.json()["created_by"] == env["plain"].id
    monkeypatch.setenv("ACTOR_HEADER_STRICT", "1")
    r = client.post("/api/retakes", json=body, headers=H(env["plain"].email, actor=env["member"].id))
    assert r.status_code == 403 and "管理者のみ" in r.text
    # 自分の id・ヘッダ無し・admin は通る
    assert client.post("/api/retakes", json=body, headers=H(env["plain"].email, actor=env["plain"].id)).status_code == 201
    assert client.post("/api/retakes", json=body, headers=H(env["plain"].email)).status_code == 201
    assert client.post("/api/retakes", json=body, headers=H(env["admin"].email, actor=env["member"].id)).json()["created_by"] == env["member"].id


# ---- R21 ----
def test_view_membership_flag(client, env, monkeypatch):
    pid1, pid2 = env["p1"].id, env["p2"].id
    ok = lambda url, who: client.get(url, headers=H(env[who].email)).status_code
    # 既定は今のまま(所属なしでも読める)
    assert ok("/api/projects/%d/roles" % pid1, "plain") == 200
    assert ok("/api/me/projects/%d" % pid1, "plain") == 200
    monkeypatch.setenv("VIEW_MEMBERSHIP_ENFORCE", "1")
    assert ok("/api/projects/%d/roles" % pid1, "plain") == 403
    assert ok("/api/projects/%d/roles" % pid1, "member") == 200      # task 担当 = 所属
    assert ok("/api/projects/%d/roles" % pid2, "member") == 403
    assert ok("/api/projects/%d/roles" % pid1, "admin") == 200
    assert ok("/api/projects/%d/production-tracker" % pid1, "plain") == 403
    assert ok("/api/projects/%d/production-tracker" % pid1, "member") == 200
    assert ok("/api/me/projects/%d" % pid1, "plain") == 403
    assert ok("/api/me/projects/%d" % pid1, "member") == 200
    assert ok("/api/retakes?project_id=%d" % pid1, "plain") == 403
    assert ok("/api/retakes?project_id=%d" % pid1, "member") == 200
    assert client.get("/api/retakes", headers=H(env["plain"].email)).json() == []


def test_view_membership_role_row_counts(client, env, db, monkeypatch):
    db.add(models.ScoreUserRole(user_id=env["plain"].id, project_id=env["p2"].id, role="pm")); db.commit()
    monkeypatch.setenv("VIEW_MEMBERSHIP_ENFORCE", "1")
    assert client.get("/api/projects/%d/roles" % env["p2"].id, headers=H(env["plain"].email)).status_code == 200


# ---- R22/R35 ----
def test_shot_from_task(client, env, monkeypatch):
    body = {"shot_id": 0, "task_id": env["t1"].id, "overall_comment": "x"}
    nob = {"task_id": env["t1"].id, "overall_comment": "x"}
    # 明示的に off(0): 従前どおり shot_id=0 は 422・欠落も 422
    monkeypatch.setenv("RETAKE_SHOT_FROM_TASK", "0")
    assert client.post("/api/retakes", json=body, headers=H(env["admin"].email)).status_code == 422
    assert client.post("/api/retakes", json=nob, headers=H(env["admin"].email)).status_code == 422
    # 既定(未設定)は on
    monkeypatch.delenv("RETAKE_SHOT_FROM_TASK", raising=False)
    r = client.post("/api/retakes", json=body, headers=H(env["admin"].email))
    assert r.status_code == 201 and r.json()["shot_id"] == env["s1"].id
    r = client.post("/api/retakes", json=nob, headers=H(env["admin"].email))
    assert r.status_code == 201 and r.json()["shot_id"] == env["s1"].id
    # shot の無い task は補えず 422(shot_id=0 の行を作らぬ)
    r = client.post("/api/retakes", json={"shot_id": 0, "task_id": env["tno"].id, "overall_comment": "x"}, headers=H(env["admin"].email))
    assert r.status_code == 422 and "shot" in r.text
    # task 無しの shot 欠落/0 は on でも 422
    assert client.post("/api/retakes", json={"overall_comment": "x"}, headers=H(env["admin"].email)).status_code == 422
    assert client.post("/api/retakes", json={"shot_id": 0, "overall_comment": "x"}, headers=H(env["admin"].email)).status_code == 422
    # 実在する別 shot を明示して食い違えば従前の所属検査で 422
    assert client.post("/api/retakes", json={"shot_id": env["s2"].id, "task_id": env["t1"].id, "overall_comment": "x"}, headers=H(env["admin"].email)).status_code == 422


def test_migration_adds_user_column(tmp_path, monkeypatch):
    """既存行を壊さず列が足される(一時DB・本物の写しには触れぬ)。再実行も安全。
    モデルから一時DBを作り、新列だけ外した旧形を再現して移行を2回流す。"""
    import sqlite3
    from sqlalchemy import create_engine
    from app import db_auto_migrate
    from app.database import Base
    dbf = tmp_path / "project_management.db"
    eng = create_engine("sqlite:///" + str(dbf))
    Base.metadata.create_all(eng)
    eng.dispose()
    c = sqlite3.connect(dbf)
    c.execute("ALTER TABLE users DROP COLUMN can_register_client_fb")
    c.execute("INSERT INTO users (email, username, hashed_password, role, is_active) VALUES ('a@x.com','a','h','user',1)")
    c.commit()
    assert "can_register_client_fb" not in [r[1] for r in c.execute("PRAGMA table_info(users)")]
    c.close()
    monkeypatch.setattr(db_auto_migrate, "__file__", str(tmp_path / "db_auto_migrate.py"))
    for _ in range(2):
        db_auto_migrate.check_and_migrate_db()
    c = sqlite3.connect(dbf)
    cols = [r[1] for r in c.execute("PRAGMA table_info(users)")]
    assert "can_register_client_fb" in cols
    assert c.execute("SELECT can_register_client_fb FROM users WHERE email='a@x.com'").fetchall() == [(0,)]
    assert c.execute("SELECT COUNT(*) FROM users WHERE can_register_client_fb IS NULL").fetchone()[0] == 0
    c.close()
