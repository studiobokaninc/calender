"""cmd_817 ⑦: 1 FB=1 カードの直リンク2種+個別サムネ(retakes.qc_url / video_url / thumbnail_url・追加のみ)"""
import pytest
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

URLS = {"qc_url": "https://score.example.com/qc/123", "video_url": "https://nas.example.com/v/s001_v3.mp4", "thumbnail_url": "https://nas.example.com/t/s001_fb1.jpg"}


def H(email):
    return {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}


@pytest.fixture
def env(db):
    admin = models.User(username="adm", email="adm@example.com", hashed_password=get_password_hash("p"), role="admin", is_active=True)
    plain = models.User(username="usr", email="usr@example.com", hashed_password=get_password_hash("p"), role="user", is_active=True)
    db.add_all([admin, plain]); db.commit()
    p = models.Project(name="P", display_status="online"); db.add(p); db.commit()
    s = models.Shot(project_id=p.id, seq_code="s", shot_code="s001"); db.add(s); db.commit()
    return dict(admin=admin, plain=plain, s=s)


def post(client, env, **kw):
    body = {"shot_id": env["s"].id, "overall_comment": "ここを直す", "source": "client_fb", "task_missing_reason": "r", "asset_missing_reason": "r",
            "client_fb_ref": "s001_1218"}
    body.update(kw)
    return client.post("/api/retakes", json=body, headers=H(env["admin"].email))


def test_card_urls_roundtrip_in_create_get_and_readonly(client, env):
    r = post(client, env, **URLS, reference_url="https://x.example.com/old")
    assert r.status_code == 201, r.text
    j = r.json()
    assert all(j[k] == v for k, v in URLS.items()) and j["reference_url"] == "https://x.example.com/old"   # 従前の1本は不変
    ro = client.get(f"/api/readonly/retakes/{j['id']}", headers=H(env["admin"].email)).json()
    assert all(ro[k] == v for k, v in URLS.items())
    lst = client.get(f"/api/readonly/retakes", headers=H(env["admin"].email)).json()["items"]
    assert lst[0]["qc_url"] == URLS["qc_url"]


def test_absent_means_null_and_existing_behaviour_unchanged(client, env):
    j = post(client, env).json()
    assert j["qc_url"] is None and j["video_url"] is None and j["thumbnail_url"] is None
    assert j["client_fb_ref"] == "s001_1218" and j["source"] == "client_fb"


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "ftp://x/y", "//evil/x", "/mnt/nas/x.mp4", "x" * 2001])
def test_non_http_urls_rejected(client, env, bad):
    for k in URLS:
        assert post(client, env, **{k: bad}).status_code == 422


def test_blank_url_is_unset_and_idempotent_replay_unchanged(client, env):
    j = post(client, env, qc_url="   ", client_request_id="k1").json()
    assert j["qc_url"] is None
    again = post(client, env, client_request_id="k1", qc_url=URLS["qc_url"])   # 同じ鍵・同じ中身(本文・行)=200で既存を返す
    assert again.status_code == 200 and again.json()["id"] == j["id"]


def test_refs_patch_sets_and_clears_card_urls(client, env):
    rid = post(client, env).json()["id"]
    h = H(env["admin"].email)
    r = client.patch(f"/api/retakes/{rid}/refs", json=URLS, headers=h)
    assert r.status_code == 200 and all(r.json()[k] == v for k, v in URLS.items())
    r = client.patch(f"/api/retakes/{rid}/refs", json={"video_url": None}, headers=h)   # 送った物だけ直す・null で消す
    assert r.json()["video_url"] is None and r.json()["qc_url"] == URLS["qc_url"] and r.json()["thumbnail_url"] == URLS["thumbnail_url"]
    assert client.patch(f"/api/retakes/{rid}/refs", json={"qc_url": "javascript:x"}, headers=h).status_code == 422
    # 権限は従前どおり(他人は不可)
    assert client.patch(f"/api/retakes/{rid}/refs", json={"qc_url": URLS["qc_url"]}, headers=H(env["plain"].email)).status_code == 403


def test_migration_adds_card_columns_to_old_retakes(tmp_path, monkeypatch):
    import sqlite3
    from sqlalchemy import create_engine
    from app import db_auto_migrate
    from app.database import Base
    fake = tmp_path / "app"; fake.mkdir()
    dbp = fake / "project_management.db"
    eng = create_engine(f"sqlite:///{dbp}")
    Base.metadata.create_all(bind=eng); eng.dispose()
    c = sqlite3.connect(dbp)
    for col in ("qc_url", "video_url", "thumbnail_url"):
        c.execute(f"ALTER TABLE retakes DROP COLUMN {col}")
    c.execute("INSERT INTO projects (name, display_status) VALUES ('p','online')")
    c.execute("INSERT INTO shots (project_id, seq_code, shot_code) VALUES (1,'s','c')")
    c.execute("INSERT INTO users (username,email,hashed_password,role,is_active) VALUES ('u','u@e.com','x','user',1)")
    c.execute("INSERT INTO retakes (shot_id, overall_comment, status, created_by, created_at) VALUES (1,'keep','open',1,'2026-12-01')")
    c.commit(); c.close()
    monkeypatch.setattr(db_auto_migrate, "__file__", str(fake / "db_auto_migrate.py"))
    db_auto_migrate.check_and_migrate_db(); db_auto_migrate.check_and_migrate_db()
    c = sqlite3.connect(dbp)
    assert {"qc_url", "video_url", "thumbnail_url"} <= {r[1] for r in c.execute("PRAGMA table_info(retakes)")}
    assert c.execute("select overall_comment, qc_url from retakes").fetchall() == [("keep", None)]
    c.close()
