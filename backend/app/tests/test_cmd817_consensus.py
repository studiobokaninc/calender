"""cmd_817: 合意記録の確定・承認・期限と種別・閲覧の絞り・数え・フェーズの印"""
from datetime import timedelta
import pytest
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash
from app.timezone import now_jst_naive

B = "/api/consensus-records"


def H(email, actor=None, token=None):
    h = {"Authorization": "Bearer " + (token or jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM))}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture
def env(db):
    mk = lambda n, role="user": models.User(username=n, email=n + "@example.com", hashed_password=get_password_hash("p"), role=role, is_active=True)
    admin, pm, art, other, pm2 = mk("adm", "admin"), mk("pm"), mk("art"), mk("oth"), mk("pm2")
    db.add_all([admin, pm, art, other, pm2]); db.commit()
    p = models.Project(name="P", display_status="online"); q = models.Project(name="Q", display_status="online")
    db.add_all([p, q]); db.commit()
    db.add_all([models.ScoreUserRole(user_id=pm.id, project_id=p.id, role="pm"),
                models.ScoreUserRole(user_id=art.id, project_id=p.id, role="compositor"),
                models.ScoreUserRole(user_id=pm2.id, project_id=q.id, role="pm"),
                models.ScoreUserRole(user_id=other.id, project_id=p.id, role="artist")])
    t = models.Task(name="T1", project_id=p.id, status=models.TaskStatus.WIP, assigned_to=None, display_status="online")
    db.add(t); db.commit()
    return dict(admin=admin, pm=pm, art=art, other=other, pm2=pm2, p=p, q=q, t=t)


def mkrec(client, env, who="pm", **kw):
    body = {"subject": "担当の打診", "from_user_id": env["pm"].id, "to_user_id": env["art"].id, "kind": "assignment", "task_id": env["t"].id}
    body.update(kw)
    r = client.post(B, json=body, headers=H(env[who].email))
    assert r.status_code == 201, r.text
    return r.json()


def tr(client, env, rid, who, status, **kw):
    return client.post(f"{B}/{rid}/transition", json={"status": status, **kw}, headers=H(env[who].email))


def test_kind_due_label_on_create_and_validation(client, env):
    due = (now_jst_naive() + timedelta(days=2)).isoformat()
    j = mkrec(client, env, response_due_at=due, from_label="Casper")
    assert j["kind"] == "assignment" and j["response_due_at"] and j["from_label"] == "Casper"
    r = client.post(B, json={"subject": "x", "to_user_id": env["art"].id, "kind": "Bad Kind!"}, headers=H(env["pm"].email))
    assert r.status_code == 422
    past = (now_jst_naive() - timedelta(days=1)).isoformat()
    r = client.post(B, json={"subject": "x", "to_user_id": env["art"].id, "response_due_at": past}, headers=H(env["pm"].email))
    assert r.status_code == 422
    # 打診元なし・名義のみ(宛先だけ)でも作れる
    r = client.post(B, json={"subject": "x", "to_user_id": env["art"].id, "from_label": "Casper"}, headers=H(env["pm"].email))
    assert r.status_code == 201 and r.json()["from_user_id"] is None


def test_patch_due_kind_logs_history(client, env):
    rid = mkrec(client, env)["id"]
    due = (now_jst_naive() + timedelta(days=3)).isoformat()
    r = client.patch(f"{B}/{rid}", json={"response_due_at": due, "kind": "schedule"}, headers=H(env["pm"].email))
    assert r.status_code == 200 and r.json()["kind"] == "schedule" and r.json()["response_due_at"]
    assert r.json()["history"][-1]["from_status"] == r.json()["history"][-1]["to_status"] == "proposed"
    assert client.patch(f"{B}/{rid}", json={}, headers=H(env["pm"].email)).status_code == 422
    assert client.patch(f"{B}/{rid}", json={"kind": "x"}, headers=H(env["other"].email)).status_code == 403


def test_approve_pm_only_idempotent_and_reask_clears(client, env):
    rid = mkrec(client, env)["id"]
    assert client.post(f"{B}/{rid}/approve", json={}, headers=H(env["art"].email)).status_code == 403   # 一般は不可
    assert client.post(f"{B}/{rid}/approve", json={}, headers=H(env["pm2"].email)).status_code == 403   # 他案件の PM も不可
    r = client.post(f"{B}/{rid}/approve", json={"note": "送ってよし"}, headers=H(env["pm"].email))
    j = r.json()
    assert r.status_code == 200 and j["approved_by"] == env["pm"].id and j["approved_at"] and j["status"] == "proposed"
    n = len(j["history"])
    r = client.post(f"{B}/{rid}/approve", json={}, headers=H(env["pm"].email))
    assert r.status_code == 200 and len(r.json()["history"]) == n and r.json()["approved_at"] == j["approved_at"]
    tr(client, env, rid, "art", "declined")
    assert client.post(f"{B}/{rid}/approve", json={}, headers=H(env["pm"].email)).status_code == 409  # 打診中のみ
    r = tr(client, env, rid, "pm", "proposed")   # 再打診 → 承認はやり直し
    assert r.status_code == 200 and r.json()["approved_by"] is None and r.json()["approved_at"] is None


def test_confirm_flow_records_who_and_leaves_task(client, env, db):
    rid = mkrec(client, env)["id"]
    assert client.post(f"{B}/{rid}/confirm", json={}, headers=H(env["pm"].email)).status_code == 409   # 承諾前は不可
    assert tr(client, env, rid, "pm", "confirmed").status_code == 409                                  # 汎用遷移では確定できぬ
    tr(client, env, rid, "art", "accepted")
    assert client.post(f"{B}/{rid}/confirm", json={}, headers=H(env["art"].email)).status_code == 403   # 本人は確定できぬ
    r = client.post(f"{B}/{rid}/confirm", json={"note": "確定"}, headers=H(env["pm"].email))
    j = r.json()
    assert r.status_code == 200 and j["status"] == "confirmed" and j["confirmed_by"] == env["pm"].id and j["confirmed_at"]
    assert j["applied_to_task"] is False and j["history"][-1]["to_status"] == "confirmed"
    db.expire_all()
    assert db.get(models.Task, env["t"].id).assigned_to is None   # 既定は task に触れぬ
    assert tr(client, env, rid, "pm", "withdrawn").status_code == 200   # 確定の取り消し


def test_confirm_apply_to_task(client, env, db):
    rid = mkrec(client, env)["id"]
    tr(client, env, rid, "art", "accepted")
    r = client.post(f"{B}/{rid}/confirm", json={"apply_to_task": True}, headers=H(env["pm"].email))
    assert r.status_code == 200, r.text
    assert r.json()["applied_to_task"] is True
    db.expire_all()
    assert db.get(models.Task, env["t"].id).assigned_to == env["art"].id


def test_confirm_apply_requires_assignment_kind_and_task(client, env):
    rid = mkrec(client, env, kind="schedule")["id"]
    tr(client, env, rid, "art", "accepted")
    assert client.post(f"{B}/{rid}/confirm", json={"apply_to_task": True}, headers=H(env["pm"].email)).status_code == 422
    rid2 = mkrec(client, env, task_id=None, project_id=env["p"].id)["id"]
    tr(client, env, rid2, "art", "accepted")
    assert client.post(f"{B}/{rid2}/confirm", json={"apply_to_task": True}, headers=H(env["pm"].email)).status_code == 422
    assert client.post(f"{B}/{rid2}/confirm", json={}, headers=H(env["pm"].email)).status_code == 200


def test_confirm_by_casper_token_uses_actor_role(client, env, monkeypatch):
    monkeypatch.setenv("CASPER_WRITE_TOKEN", "tok-817")
    rid = mkrec(client, env)["id"]
    tr(client, env, rid, "art", "accepted")
    # 鍵だけ(名乗りなし)は 400、名乗りが一般利用者なら 403、PM なら通る
    assert client.post(f"{B}/{rid}/confirm", json={}, headers=H("x", token="tok-817")).status_code == 400
    assert client.post(f"{B}/{rid}/confirm", json={}, headers=H("x", actor=env["art"].id, token="tok-817")).status_code == 403
    r = client.post(f"{B}/{rid}/confirm", json={}, headers=H("x", actor=env["pm"].id, token="tok-817"))
    assert r.status_code == 200 and r.json()["confirmed_by"] == env["pm"].id


def test_overdue_filter_and_kind_filter(client, env, db):
    a = mkrec(client, env, response_due_at=(now_jst_naive() + timedelta(days=1)).isoformat())
    b = mkrec(client, env, kind="schedule", response_due_at=(now_jst_naive() + timedelta(days=1)).isoformat())
    # 期限を過去へ(直接)
    rec = db.get(models.ConsensusRecord, a["id"]); rec.response_due_at = now_jst_naive() - timedelta(hours=1); db.commit()
    h = H(env["pm"].email)
    assert [x["id"] for x in client.get(B + "?overdue=true", headers=h).json()] == [a["id"]]
    assert [x["id"] for x in client.get(B + "?kind=schedule", headers=h).json()] == [b["id"]]


def test_view_default_open_then_membership_then_parties(client, env, monkeypatch):
    rid = mkrec(client, env)["id"]
    h_pm2, h_oth, h_art, h_adm = (H(env[w].email) for w in ("pm2", "other", "art", "admin"))
    # 既定 = 今の挙動(認証済みなら誰でも)
    assert client.get(f"{B}/{rid}", headers=h_pm2).status_code == 200
    # 既存フラグ: 所属外は見えぬ・名指しは 403・所属内/当事者は見える
    monkeypatch.setenv("VIEW_MEMBERSHIP_ENFORCE", "1")
    assert client.get(f"{B}/{rid}", headers=h_pm2).status_code == 403
    assert client.get(B, headers=h_pm2).json() == []
    assert client.get(f"{B}?project_id={env['p'].id}", headers=h_pm2).status_code == 403
    assert client.get(f"{B}/{rid}", headers=h_oth).status_code == 200      # 案件に所属(artist)
    assert client.get(f"{B}/{rid}", headers=h_adm).status_code == 200
    # 新フラグ: 当事者・記録者・案件の PM 以上のみ(所属しただけの者は見えぬ)
    monkeypatch.setenv("CONSENSUS_VIEW_PARTIES_ONLY", "1")
    assert client.get(f"{B}/{rid}", headers=h_oth).status_code == 403
    assert client.get(B, headers=h_oth).json() == []
    assert client.get(f"{B}/{rid}", headers=h_art).status_code == 200      # 当事者(宛先)
    assert client.get(f"{B}/{rid}", headers=H(env["pm"].email)).status_code == 200
    assert client.get(f"{B}/{rid}", headers=h_adm).status_code == 200
    assert client.get(f"{B}/summary", headers=h_oth).json()["total_records"] == 0
    assert client.get(f"{B}/summary", headers=h_art).json()["total_records"] == 1


def test_parties_only_pm_of_project_sees_others_records(client, env, monkeypatch):
    rid = mkrec(client, env, from_user_id=env["art"].id, to_user_id=env["other"].id, task_id=None, project_id=env["p"].id)["id"]
    monkeypatch.setenv("CONSENSUS_VIEW_PARTIES_ONLY", "1")
    assert client.get(f"{B}/{rid}", headers=H(env["pm"].email)).status_code == 200   # 当事者でないが案件の PM
    assert client.get(f"{B}/{rid}", headers=H(env["pm2"].email)).status_code == 403  # 他案件の PM


def test_summary_counts_separate_accepted_and_confirmed(client, env):
    h = H(env["pm"].email)
    r1 = mkrec(client, env)["id"]; r2 = mkrec(client, env)["id"]; r3 = mkrec(client, env)["id"]; r4 = mkrec(client, env)["id"]
    tr(client, env, r1, "art", "accepted"); client.post(f"{B}/{r1}/confirm", json={}, headers=h)   # 承諾→確定
    tr(client, env, r2, "art", "accepted")                                                           # 承諾のみ
    tr(client, env, r3, "art", "declined")
    j = client.get(B + "/summary", headers=h).json()
    f = j["funnel"]
    assert j["total_records"] == 4
    assert f["accepted_by_person_ever"] == 2 and f["confirmed_by_pm"] == 1       # 承諾2・確定1 を分ける
    assert f["accepted_now"] == 1 and f["confirmed_now"] == 1 and f["declined_ever"] == 1
    assert j["by_status"] == {"confirmed": 1, "accepted": 1, "declined": 1, "proposed": 1}
    assert j["by_kind"] == {"assignment": 4}
    assert j["no_response"]["open_proposed"] == 1 and j["no_response"]["not_yet_due"] == 1 and j["no_response"]["no_response"] == 0
    assert j["distinct_users"] == {"proposers": 1, "targets": 1, "recorders": 1}


def _set_times(db, rid, proposed_at, history_at=None, due=None):
    """試験用: 打診日時・履歴の時刻・期限を直接置く(履歴は id 順に history_at の並びで)。"""
    rec = db.get(models.ConsensusRecord, rid)
    rec.proposed_at = proposed_at
    rec.response_due_at = due
    hs = db.query(models.ConsensusRecordHistory).filter_by(record_id=rid).order_by(models.ConsensusRecordHistory.id).all()
    for h, at in zip(hs, [proposed_at] + list(history_at or [])):
        h.changed_at = at
    db.commit()


def test_summary_no_response_follows_k5_definition(client, env, db):
    """§6.6: 回答は履歴で判定・分母は満期到達・満期前取り下げは除外・遅れた回答は分子かつ別掲・猶予は7日の一値"""
    h = H(env["pm"].email)
    now = now_jst_naive()
    d10 = now - timedelta(days=10)
    a = mkrec(client, env)["id"]                                                       # 満期未到来(期限+1日)
    b = mkrec(client, env)["id"]                                                       # 期限なし・10日前・無応答 → 分子
    c = mkrec(client, env)["id"]; tr(client, env, c, "art", "accepted")                # 期限内に回答
    d = mkrec(client, env)["id"]; tr(client, env, d, "art", "declined"); tr(client, env, d, "pm", "proposed")  # 辞退→再打診(今は打診中)
    e = mkrec(client, env)["id"]; tr(client, env, e, "art", "accepted")                # 満期後に遅れて回答
    f = mkrec(client, env)["id"]; tr(client, env, f, "pm", "withdrawn")                # 満期前に取り下げ
    g = mkrec(client, env)["id"]; tr(client, env, g, "pm", "withdrawn")                # 満期後に取り下げ・回答なし
    _set_times(db, a, now - timedelta(hours=1), due=now + timedelta(days=1))
    _set_times(db, b, d10)
    _set_times(db, c, d10, [d10 + timedelta(days=2)])                                  # 7日猶予の内
    _set_times(db, d, d10, [d10 + timedelta(days=1), d10 + timedelta(days=2)])         # 回答済み(再打診で状態は proposed)
    _set_times(db, e, d10, [d10 + timedelta(days=9)])                                  # 満期(7日)後
    _set_times(db, f, d10, [d10 + timedelta(days=2)])                                  # 満期(7日)前の取り下げ
    _set_times(db, g, d10, [d10 + timedelta(days=8)])                                  # 満期後の取り下げ
    j = client.get(B + "/summary", headers=h).json()
    nr = j["no_response"]
    assert nr["denominator"] == 5 and nr["no_response"] == 3 and nr["late_responses"] == 1
    assert nr["not_yet_due"] == 1 and nr["excluded_withdrawn_before_due"] == 1
    assert nr["rate"] == pytest.approx(0.6) and nr["small_sample"] is True and nr["grace_days_without_due"] == 7
    assert j["by_status"]["proposed"] == 3          # 状態の数(a・b・d)は率の分子と別物
    # 同じ返事で数が二通りにならぬ: 再打診した d は回答済みのまま(状態が打診中でも分子に入らぬ)
    assert j["funnel"]["responded_ever"] == 3       # c・d・e
    # 基準日を動かしても定義は一値(猶予の引数は無い)。as_of を11日後にすれば a も満期到達で分子へ
    j2 = client.get(B + "/summary?as_of=" + (now + timedelta(days=2)).isoformat(), headers=h).json()["no_response"]
    assert j2["denominator"] == 6 and j2["no_response"] == 4 and j2["not_yet_due"] == 0
    # 猶予のクエリ引数は受けぬ(無視され数は変わらぬ)
    assert client.get(B + "/summary?grace_days=1", headers=h).json()["no_response"] == nr


def test_summary_response_hours_uses_first_response_not_responded_at(client, env, db):
    h = H(env["pm"].email)
    t0 = now_jst_naive() - timedelta(days=3)
    rid = mkrec(client, env)["id"]
    tr(client, env, rid, "art", "conditional", condition_text="納期を延ばせるなら"); tr(client, env, rid, "art", "accepted")
    _set_times(db, rid, t0, [t0 + timedelta(hours=2), t0 + timedelta(hours=30)])
    rh = client.get(B + "/summary", headers=h).json()["response_hours"]
    assert rh["count"] == 1 and rh["median"] == 2.0 and rh["p90"] == 2.0   # 30時間(最終承諾・responded_at)ではない
    assert client.get(B + f"/{rid}", headers=h).json()["responded_at"]       # responded_at は後の時刻に上書きされている


def test_summary_is_read_only_and_empty_ok(client, env, db):
    h = H(env["pm"].email)
    j = client.get(B + "/summary", headers=h).json()
    assert j["total_records"] == 0 and j["no_response"]["rate"] is None and j["friction_rate"] is None and j["no_response"]["small_sample"] is True
    assert db.query(models.ConsensusRecord).count() == 0


def test_project_phase_mark_additive(client, env, db):
    h = H(env["admin"].email)
    r = client.get(f"/api/projects/{env['p'].id}", headers=h)
    assert r.status_code == 200 and r.json().get("phase") is None
    r = client.put(f"/api/projects/{env['p'].id}", json={"phase": " mass_production "}, headers=h)
    assert r.status_code == 200 and r.json()["phase"] == "mass_production"
    r = client.put(f"/api/projects/{env['p'].id}", json={"description": "d"}, headers=h)   # 別項目の更新は phase を消さぬ
    assert r.json()["phase"] == "mass_production"
    assert client.put(f"/api/projects/{env['p'].id}", json={"phase": "x" * 51}, headers=h).status_code == 422
    r = client.put(f"/api/projects/{env['p'].id}", json={"phase": ""}, headers=h)
    assert r.status_code == 200 and r.json()["phase"] is None


def test_migration_adds_columns_to_816_era_schema(tmp_path, monkeypatch):
    """816 時点の合意表(新列なし)と phase 列なしの projects を持つ旧DBに db_auto_migrate を2回流す: 列が足り、既存行は不変"""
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
    c.execute("ALTER TABLE projects DROP COLUMN phase")
    c.execute("""CREATE TABLE consensus_records (id INTEGER PRIMARY KEY AUTOINCREMENT, subject TEXT NOT NULL, project_id INTEGER, task_id INTEGER,
        from_user_id INTEGER, to_user_id INTEGER, status VARCHAR(20) NOT NULL DEFAULT 'proposed', condition_text TEXT, proposed_at DATETIME,
        responded_at DATETIME, recorded_by INTEGER, source VARCHAR(50), client_request_id VARCHAR(255), source_ref VARCHAR(255), created_at DATETIME, updated_at DATETIME)""")
    c.execute("INSERT INTO consensus_records (subject, status, to_user_id) VALUES ('old', 'accepted', 7)")
    c.execute("INSERT INTO projects (name, display_status) VALUES ('keep', 'online')"); c.commit(); c.close()
    monkeypatch.setattr(db_auto_migrate, "__file__", str(fake / "db_auto_migrate.py"))
    db_auto_migrate.check_and_migrate_db(); db_auto_migrate.check_and_migrate_db()
    c = sqlite3.connect(dbp)
    cols = {r[1] for r in c.execute("PRAGMA table_info(consensus_records)")}
    assert {"kind", "response_due_at", "from_label", "approved_by", "approved_at", "confirmed_by", "confirmed_at"} <= cols
    assert "phase" in {r[1] for r in c.execute("PRAGMA table_info(projects)")}
    assert c.execute("select subject, status, to_user_id, kind from consensus_records").fetchall() == [("old", "accepted", 7, None)]
    assert c.execute("select name, phase from projects").fetchall() == [("keep", None)]
    c.close()
