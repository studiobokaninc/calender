"""cmd_817 ⑥: 案件ごとの時系列 GET /api/readonly/projects/{id}/timeline(読取専用)"""
from datetime import datetime, timedelta
import pytest
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

D = datetime(2026, 12, 1, 10, 0, 0)


def H(email=None, token=None, actor=None):
    h = {}
    if email:
        h["Authorization"] = "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)
    if token:
        h["X-Readonly-Token"] = token
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


@pytest.fixture
def env(db):
    mk = lambda n, role="user": models.User(username=n, email=n + "@example.com", hashed_password=get_password_hash("p"), role=role, is_active=True)
    admin, mem, out = mk("adm", "admin"), mk("mem"), mk("out")
    db.add_all([admin, mem, out]); db.commit()
    p = models.Project(name="P", display_status="online"); q = models.Project(name="Q", display_status="online")
    db.add_all([p, q]); db.commit()
    db.add(models.ScoreUserRole(user_id=mem.id, project_id=p.id, role="pm"))
    sh = models.Shot(project_id=p.id, seq_code="s01", shot_code="c010", status="planning"); db.add(sh); db.commit()
    t = models.Task(name="T1", project_id=p.id, shot_id=sh.id, status=models.TaskStatus.WIP, created_at=D, display_status="online")
    tq = models.Task(name="Tq", project_id=q.id, status=models.TaskStatus.WIP, created_at=D, display_status="online")
    db.add_all([t, tq]); db.commit()
    db.add_all([
        models.TaskStatusHistory(task_id=t.id, status=models.TaskStatus.WIP, changed_at=D + timedelta(hours=1), changed_by=mem.id),
        models.TaskStatusHistory(task_id=tq.id, status=models.TaskStatus.WIP, changed_at=D + timedelta(hours=1)),
        models.TaskDueDateHistory(task_id=t.id, old_due_date=None, new_due_date=D + timedelta(days=5), changed_at=D + timedelta(hours=2), changed_by=mem.id),
    ])
    m = models.Meeting(project_id=p.id, title="定例", date=D + timedelta(hours=3), status="completed"); db.add(m); db.commit()
    db.add_all([
        models.Decision(meeting_id=m.id, content="会議経由の決定(案件の欄なし)", date=D + timedelta(hours=3, minutes=1)),
        models.Decision(project_id=p.id, content="直接の決定", date=D + timedelta(hours=3, minutes=2)),
        models.Retake(shot_id=sh.id, overall_comment="リテイク1", status="open", created_by=mem.id, created_at=D + timedelta(hours=4), source="client_fb"),
        models.Delivery(task_id=t.id, status="pending", created_by=mem.id, created_at=D + timedelta(hours=5)),
        models.Asset(shot_id=sh.id, version="v1", file_path="x", created_by=mem.id, created_at=D + timedelta(hours=6)),
        models.Note(title="メモ", content="本文は載せぬ", project_id=p.id, created_by=mem.id, created_at=D + timedelta(hours=7)),
        models.Event(project_id=p.id, title="未来の試写", start_time=datetime(2099, 1, 1), end_time=datetime(2099, 1, 1, 1), type=list(models.EventType)[0]),
        models.Meeting(project_id=q.id, title="他案件", date=D, status="completed"),
    ]); db.commit()
    return dict(admin=admin, mem=mem, out=out, p=p, q=q, t=t, sh=sh)


def get(client, env, path="", who="admin", **params):
    h = H(env[who].email)
    return client.get(f"/api/readonly/projects/{env['p'].id}/timeline{path}", params=params, headers=h)


def test_merges_sources_newest_first_and_excludes_other_project(client, env):
    j = get(client, env).json()
    types = [x["type"] for x in j["items"]]
    assert set(types) == {"task_created", "task_status", "task_due_change", "meeting", "decision", "retake_created", "delivery", "asset", "note"}
    assert j["total"] == len(j["items"]) == 10  # decision 2件
    ats = [x["at"] for x in j["items"]]
    assert ats == sorted(ats, reverse=True)
    assert all(x["title"] != "他案件" and x["title"] != "Tq" for x in j["items"])
    assert not any(x["type"] == "event" for x in j["items"])   # 未来の予定は既定で除く
    assert sum(j["counts_by_type"].values()) == 10
    # 会議経由の決定が案件へ補われる
    assert any(x["type"] == "decision" and "会議経由" in x["title"] for x in j["items"])
    # ノートは題のみ
    note = [x for x in j["items"] if x["type"] == "note"][0]
    assert note["title"] == "メモ" and "本文" not in str(note)


def test_asc_order_and_future_events(client, env):
    a = get(client, env, order="asc").json()["items"]
    assert [x["at"] for x in a] == sorted(x["at"] for x in a)
    f = get(client, env, include_future="true").json()
    assert any(x["type"] == "event" for x in f["items"]) and f["items"][0]["type"] == "event"


def test_types_filter_since_until_and_errors(client, env):
    j = get(client, env, types="meeting,decision").json()
    assert {x["type"] for x in j["items"]} == {"meeting", "decision"}
    assert get(client, env, types="bogus").status_code == 400
    j = get(client, env, since=(D + timedelta(hours=4)).isoformat(), until=(D + timedelta(hours=6)).isoformat()).json()
    assert {x["type"] for x in j["items"]} == {"retake_created", "delivery"}
    assert get(client, env, since="not-a-date").status_code == 400
    assert client.get("/api/readonly/projects/99999/timeline", headers=H(env["admin"].email)).status_code == 404
    assert client.get(f"/api/readonly/projects/{env['p'].id}/timeline").status_code == 401


def test_cursor_paging_walks_everything_once(client, env, db):
    # 同刻の行が複数でも欠落・重複せぬ
    for i in range(4):
        db.add(models.Note(title=f"同刻{i}", project_id=env["p"].id, created_by=env["mem"].id, created_at=D + timedelta(hours=7)))
    db.commit()
    full = get(client, env, limit=500).json()
    seen, cur, pages = [], None, 0
    while True:
        params = {"limit": 3}
        if cur:
            params["cursor"] = cur
        j = get(client, env, **params).json()
        seen += [(x["at"], x["type"], x["source_id"]) for x in j["items"]]
        pages += 1
        cur = j["next_cursor"]
        if not cur:
            break
    assert pages > 3 and len(seen) == len(set(seen)) == full["total"]
    assert seen == [(x["at"], x["type"], x["source_id"]) for x in full["items"]]
    assert get(client, env, cursor="garbage").status_code == 400


def test_legend_lists_what_is_not_included(client, env):
    j = get(client, env, legend="true").json()
    assert "task_status" in j["types"] and len(j["not_in_timeline"]) >= 8
    assert all({"what", "why", "to_add"} <= set(x) for x in j["not_in_timeline"])
    assert "legend" not in get(client, env).json() and "not_in_timeline" not in get(client, env).json()


def test_read_only_writes_nothing(client, env, db):
    before = {n: db.query(getattr(models, n)).count() for n in ("Task", "TaskStatusHistory", "Meeting", "Decision", "Retake", "AuditLog")}
    get(client, env, legend="true", include_future="true")
    db.expire_all()
    assert before == {n: db.query(getattr(models, n)).count() for n in before}


def test_membership_enforce_gates_jwt_viewers_only(client, env, monkeypatch):
    # 既定 off = 今の挙動(所属外でも通る)
    assert get(client, env, who="out").status_code == 200
    monkeypatch.setenv("VIEW_MEMBERSHIP_ENFORCE", "1")
    assert get(client, env, who="out").status_code == 403
    assert get(client, env, who="mem").status_code == 200
    assert get(client, env, who="admin").status_code == 200
    # 専用 readonly トークン(識別なし)は他の readonly 口と同じく絞らぬ。X-Actor-User-Id を添えればその人として絞る
    monkeypatch.setenv("SCORE_READONLY_TOKEN", "ro-817")
    url = f"/api/readonly/projects/{env['p'].id}/timeline"
    assert client.get(url, headers=H(token="ro-817")).status_code == 200
    assert client.get(url, headers=H(token="ro-817", actor=env["out"].id)).status_code == 403
    assert client.get(url, headers=H(token="ro-817", actor=env["mem"].id)).status_code == 200
    assert client.get(url, headers=H(token="ro-817", actor=99999)).status_code == 422


def test_consensus_rows_follow_parties_only_flag(client, env, db, monkeypatch):
    from app.timezone import now_jst_naive
    now = now_jst_naive()
    rec = models.ConsensusRecord(subject="担当の打診", project_id=env["p"].id, from_user_id=env["admin"].id, to_user_id=env["admin"].id,
                                 status="proposed", proposed_at=now - timedelta(hours=1), recorded_by=env["admin"].id, kind="assignment",
                                 created_at=now, updated_at=now)
    db.add(rec); db.commit()
    db.add(models.ConsensusRecordHistory(record_id=rec.id, from_status=None, to_status="proposed", changed_at=now - timedelta(hours=1), changed_by=env["admin"].id))
    db.commit()
    has = lambda who: any(x["type"] == "consensus" for x in get(client, env, who=who).json()["items"])
    assert has("out") and has("mem")                       # 既定: 見える
    monkeypatch.setenv("CONSENSUS_VIEW_PARTIES_ONLY", "1")
    assert not has("out")                                  # 当事者でも PM でもない
    assert has("mem")                                      # 案件の PM
    assert has("admin")
