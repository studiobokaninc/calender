"""cmd_816 ②: 合意の記録(consensus_records)の欄・受け口・履歴"""
import pytest
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash


def H(email, actor=None):
    h = {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture
def env(db):
    mk = lambda n, role="user", act=True: models.User(username=n, email=n + "@example.com", hashed_password=get_password_hash("p"), role=role, is_active=act)
    admin, pm, art, stranger, off = mk("adm", "admin"), mk("pm"), mk("art"), mk("str"), mk("off", act=False)
    db.add_all([admin, pm, art, stranger, off]); db.commit()
    p = models.Project(name="P", display_status="online"); db.add(p); db.commit()
    t = models.Task(name="T1", project_id=p.id, status=models.TaskStatus.WIP, assigned_to=art.id, display_status="online")
    db.add(t); db.commit()
    return dict(admin=admin, pm=pm, art=art, stranger=stranger, off=off, p=p, t=t)


def create(client, env, who="pm", **kw):
    body = {"subject": "s001 の FX をお願いできますか", "from_user_id": env["pm"].id, "to_user_id": env["art"].id}
    body.update(kw)
    return client.post("/api/consensus-records", json=body, headers=H(env[who].email))


def test_create_defaults_and_history(client, env, db):
    r = create(client, env, task_id=env["t"].id)
    assert r.status_code == 201, r.text
    j = r.json()
    assert j["status"] == "proposed" and j["recorded_by"] == env["pm"].id
    assert j["project_id"] == env["p"].id and j["responded_at"] is None
    assert len(j["history"]) == 1 and j["history"][0]["from_status"] is None and j["history"][0]["to_status"] == "proposed"
    # 既存 task は不変
    db.expire_all()
    t = db.get(models.Task, env["t"].id)
    assert t.assigned_to == env["art"].id and t.status == models.TaskStatus.WIP


def test_conditional_flow_and_history(client, env):
    rid = create(client, env).json()["id"]
    h = H(env["art"].email)
    r = client.post(f"/api/consensus-records/{rid}/transition", json={"status": "conditional"}, headers=h)
    assert r.status_code == 422  # 条件の文言が要る
    r = client.post(f"/api/consensus-records/{rid}/transition", json={"status": "conditional", "condition_text": "納期を2日延ばせるなら", "note": "電話"}, headers=h)
    assert r.status_code == 200 and r.json()["condition_text"] == "納期を2日延ばせるなら" and r.json()["responded_at"]
    r = client.post(f"/api/consensus-records/{rid}/transition", json={"status": "accepted"}, headers=h)
    j = r.json()
    assert j["status"] == "accepted" and j["condition_text"] == "納期を2日延ばせるなら"
    assert [x["to_status"] for x in j["history"]] == ["proposed", "conditional", "accepted"]
    assert [x["changed_by"] for x in j["history"]] == [env["pm"].id, env["art"].id, env["art"].id]
    assert j["history"][1]["note"] == "電話" and j["history"][1]["condition_text"] == "納期を2日延ばせるなら"


def test_illegal_transition_409_and_withdrawn_terminal(client, env):
    rid = create(client, env).json()["id"]
    h = H(env["pm"].email)
    assert client.post(f"/api/consensus-records/{rid}/transition", json={"status": "withdrawn"}, headers=h).status_code == 200
    assert client.post(f"/api/consensus-records/{rid}/transition", json={"status": "accepted"}, headers=h).status_code == 409
    assert client.post(f"/api/consensus-records/{rid}/transition", json={"status": "bogus"}, headers=h).status_code == 422


def test_declined_can_reask(client, env):
    rid = create(client, env).json()["id"]
    client.post(f"/api/consensus-records/{rid}/transition", json={"status": "declined"}, headers=H(env["art"].email))
    r = client.post(f"/api/consensus-records/{rid}/transition", json={"status": "proposed"}, headers=H(env["pm"].email))
    assert r.status_code == 200 and r.json()["responded_at"] is None


def test_stranger_cannot_transition_but_can_read(client, env):
    rid = create(client, env).json()["id"]
    r = client.post(f"/api/consensus-records/{rid}/transition", json={"status": "accepted"}, headers=H(env["stranger"].email))
    assert r.status_code == 403
    assert client.get(f"/api/consensus-records/{rid}", headers=H(env["stranger"].email)).status_code == 200
    # admin は動かせる
    assert client.post(f"/api/consensus-records/{rid}/transition", json={"status": "accepted"}, headers=H(env["admin"].email)).status_code == 200


def test_actor_spoof_rules(client, env):
    # 一般利用者の他人名乗りは 403
    r = client.post("/api/consensus-records", json={"subject": "x", "to_user_id": env["art"].id}, headers=H(env["pm"].email, actor=env["art"].id))
    assert r.status_code == 403
    # admin の代行は記録者が名乗った人になる
    r = client.post("/api/consensus-records", json={"subject": "x", "to_user_id": env["art"].id}, headers=H(env["admin"].email, actor=env["pm"].id))
    assert r.status_code == 201 and r.json()["recorded_by"] == env["pm"].id


def test_casper_token_path(client, env, monkeypatch):
    monkeypatch.setenv("CASPER_WRITE_TOKEN", "casper_tok")
    h = {"Authorization": "Bearer casper_tok"}
    body = {"subject": "x", "from_user_id": env["pm"].id, "to_user_id": env["art"].id, "source": "casper", "client_request_id": "r1"}
    assert client.post("/api/consensus-records", json=body, headers=h).status_code == 400  # actor 必須
    h["X-Actor-User-Id"] = str(env["pm"].id)
    r = client.post("/api/consensus-records", json=body, headers=h)
    assert r.status_code == 201 and r.json()["source"] == "casper"
    # 冪等(R03 と同契約): 同じ中身の再送は 200 で同じ記録・中身違いは 409
    r2 = client.post("/api/consensus-records", json=body, headers=h)
    assert r2.status_code == 200 and r2.json()["id"] == r.json()["id"]
    assert client.post("/api/consensus-records", json={**body, "subject": "違う件"}, headers=h).status_code == 409
    assert len(client.get("/api/consensus-records", headers=H(env["admin"].email)).json()) == 1
    # 信頼経路は当事者でなくても動かせる
    r3 = client.post(f"/api/consensus-records/{r.json()['id']}/transition", json={"status": "accepted"}, headers=h)
    assert r3.status_code == 200


def test_validation(client, env):
    assert create(client, env, from_user_id=None, to_user_id=None).status_code == 422
    assert create(client, env, to_user_id=env["off"].id).status_code == 422  # 無効アカウント
    assert create(client, env, to_user_id=99999).status_code == 422
    assert create(client, env, task_id=99999).status_code == 422
    assert create(client, env, status="conditional").status_code == 422
    assert create(client, env, subject="   ").status_code == 422
    assert create(client, env, status="bogus").status_code == 422
    r = create(client, env, status="conditional", condition_text="来週なら")
    assert r.status_code == 201 and r.json()["responded_at"]
    assert create(client, env, task_id=env["t"].id, project_id=12345).status_code == 422


def test_list_filters(client, env):
    create(client, env, task_id=env["t"].id)
    create(client, env, status="accepted")
    h = H(env["admin"].email)
    assert len(client.get("/api/consensus-records", headers=h).json()) == 2
    assert len(client.get(f"/api/consensus-records?task_id={env['t'].id}", headers=h).json()) == 1
    assert len(client.get("/api/consensus-records?status=accepted", headers=h).json()) == 1
    assert len(client.get(f"/api/consensus-records?to_user_id={env['art'].id}", headers=h).json()) == 2
    assert client.get("/api/consensus-records/9999", headers=h).status_code == 404
    assert client.get("/api/consensus-records").status_code == 401


def test_auto_migrate_creates_tables_idempotently(tmp_path, monkeypatch):
    """合意の2表だけ欠いた旧スキーマの一時DBに db_auto_migrate を2回流す: 新表ができ、既存行は不変、再実行で壊れぬ"""
    import sqlite3
    from sqlalchemy import create_engine
    from app import db_auto_migrate
    from app.database import Base
    fake = tmp_path / "app"; fake.mkdir()
    dbp = fake / "project_management.db"
    eng = create_engine(f"sqlite:///{dbp}")
    tables = [t for n, t in Base.metadata.tables.items() if n not in ("consensus_records", "consensus_record_history")]
    Base.metadata.create_all(bind=eng, tables=tables)
    eng.dispose()
    c = sqlite3.connect(dbp)
    c.execute("INSERT INTO projects (name, display_status) VALUES ('keep', 'online')"); c.commit()
    before = c.execute("select count(*) from sqlite_master where type='table'").fetchone()[0]
    c.close()
    monkeypatch.setattr(db_auto_migrate, "__file__", str(fake / "db_auto_migrate.py"))
    db_auto_migrate.check_and_migrate_db(); db_auto_migrate.check_and_migrate_db()
    c = sqlite3.connect(dbp)
    names = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
    assert {"consensus_records", "consensus_record_history"} <= names
    cols = {r[1] for r in c.execute("PRAGMA table_info(consensus_records)")}
    assert {"subject", "from_user_id", "to_user_id", "status", "condition_text", "recorded_by", "client_request_id"} <= cols
    assert c.execute("select name from projects").fetchall() == [("keep",)]
    c.close()


def test_admin_relay_logs_actor_relay_line(client, env, caplog):
    import logging
    with caplog.at_level(logging.INFO, logger="calender.actor_relay"):
        r = client.post("/api/consensus-records", json={"subject": "x", "to_user_id": env["art"].id}, headers=H(env["admin"].email, actor=env["pm"].id))
    assert r.status_code == 201
    lines = [x.getMessage() for x in caplog.records if x.name == "calender.actor_relay"]
    assert len(lines) == 1 and str(env["pm"].id) in lines[0]
    # 代行でない admin の通常書込・一般利用者は行を書かぬ
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="calender.actor_relay"):
        client.post("/api/consensus-records", json={"subject": "y", "to_user_id": env["art"].id}, headers=H(env["pm"].email))
        client.post("/api/consensus-records", json={"subject": "z", "to_user_id": env["art"].id}, headers=H(env["admin"].email))
    assert not [x for x in caplog.records if x.name == "calender.actor_relay"]
