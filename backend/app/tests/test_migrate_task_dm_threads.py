"""cmd_737 / subtask_737c: 既存タスクを専用DMスレッドへ寄せる移行スクリプトの試験。"""
import hashlib
import importlib.util
import sqlite3
from pathlib import Path

import pytest
from jose import jwt
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app import models
from app.database import Base
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "migrate_task_dm_threads.py"
_spec = importlib.util.spec_from_file_location("migrate_task_dm_threads", _SCRIPT)
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)

THREAD_SHARED = 10000500   # 参加者型の共用スレッド (3タスク)
PAIR_THREAD = 28 * 10000 + 31   # 1対1符号 (2タスク)


def _headers(user) -> dict:
    return {"Authorization": "Bearer " + jwt.encode({"sub": user.email}, SECRET_KEY, algorithm=ALGORITHM)}


def _mk_users(db: Session, ids):
    for uid in ids:
        db.add(models.User(id=uid, username=f"mu{uid}", email=f"mu{uid}@example.com",
                           hashed_password=get_password_hash("pw"), role="user"))
    db.commit()


def _msg(db, tid, sender, recipient, body, read=True, minute=0):
    from datetime import datetime
    m = models.DirectMessage(
        thread_id=tid, sender_id=sender, recipient_id=recipient, body=body,
        created_at=datetime(2026, 10, 1, 10, minute, 0),
        read_at=datetime(2026, 10, 2, 9, 0, 0) if read else None)
    db.add(m)
    db.commit()
    db.refresh(m)
    return m


@pytest.fixture
def world(db: Session):
    """共用スレッドに3タスク(A=101,B=102,C=103)、1対1符号に2タスク(D=104,E=105)。"""
    _mk_users(db, [28, 29, 31, 39, 40])
    proj = models.Project(name="Mig Proj", status=models.ProjectStatus.PLANNING)
    db.add(proj)
    db.commit()
    for tid, thread, assignee in [(101, THREAD_SHARED, 39), (102, THREAD_SHARED, 31),
                                  (103, THREAD_SHARED, 40), (104, PAIR_THREAD, 28),
                                  (105, PAIR_THREAD, None)]:
        db.add(models.Task(id=tid, name=f"T{tid}", project_id=proj.id, thread_id=thread, assigned_to=assignee))
    db.add_all([models.DmThreadParticipant(thread_id=THREAD_SHARED, user_id=u) for u in (28, 31, 39)])
    db.commit()

    msgs = {
        "url_a": _msg(db, THREAD_SHARED, 28, 31, "QC依頼 http://x/review?task_id=101&shot=1", read=True, minute=1),
        "retake_a": _msg(db, THREAD_SHARED, 31, 28, "Retake http://x/retake_view/7/101", read=False, minute=2),
        "paren_b": _msg(db, THREAD_SHARED, 28, 39, "Approved (task:102)", read=True, minute=3),
        "shot_b": _msg(db, THREAD_SHARED, 28, 39, "shot: 5 / task: 102", read=False, minute=4),
        "none": _msg(db, THREAD_SHARED, 31, 28, "了解です", read=True, minute=5),
        "other_task": _msg(db, THREAD_SHARED, 28, 31, "参照 http://x/review?task_id=999", read=True, minute=6),
        "multi": _msg(db, THREAD_SHARED, 28, 31, "task: 101 と task: 102", read=True, minute=7),
        "system": _msg(db, THREAD_SHARED, 28, 31, "Thread started.", read=True, minute=0),
        "pair_d": _msg(db, PAIR_THREAD, 28, 31, "QC ?task_id=104", read=True, minute=8),
        "pair_e_other": _msg(db, PAIR_THREAD, 31, 28, "task:104 を参照", read=True, minute=9),
    }
    return msgs


def _counts(db):
    return {
        "dm": db.query(models.DirectMessage).count(),
        "dtp": db.query(models.DmThreadParticipant).count(),
        "map": db.query(models.TaskDmThread).count(),
    }


def _old_rows(db):
    dm = [(m.id, m.thread_id, m.sender_id, m.recipient_id, m.body, m.created_at, m.read_at, m.context_json)
          for m in db.query(models.DirectMessage).filter(
              models.DirectMessage.thread_id.in_([THREAD_SHARED, PAIR_THREAD])).order_by(models.DirectMessage.id)]
    dtp = [(p.thread_id, p.user_id) for p in db.query(models.DmThreadParticipant).filter(
        models.DmThreadParticipant.thread_id == THREAD_SHARED).order_by(models.DmThreadParticipant.user_id)]
    return dm, dtp


def test_extract_task_ids():
    assert mig.extract_task_ids("a http://x?task_id=12&b=1") == {12}
    assert mig.extract_task_ids("/retake_view/3/45") == {45}
    assert mig.extract_task_ids("(task:3651)") == {3651}
    assert mig.extract_task_ids("shot: 1 / task: 7") == {7}
    assert mig.extract_task_ids("task: 1 ?x=1&task_id=2") == {1, 2}
    assert mig.extract_task_ids("なし") == set()


def test_dry_run_plan_writes_nothing(db, world):
    before = _counts(db)
    plan = mig.build_plan(db, {})
    assert _counts(db) == before
    assert {t.task_id for t in plan.active} == {101, 102, 103, 104, 105}
    by = {t.task_id: t for t in plan.tasks}
    assert by[101].copy_msg_ids == [world["url_a"].id, world["retake_a"].id]
    assert by[102].copy_msg_ids == [world["paren_b"].id, world["shot_b"].id]
    assert by[103].copy_msg_ids == []
    assert by[104].copy_msg_ids == [world["pair_d"].id, world["pair_e_other"].id]
    assert by[105].copy_msg_ids == []
    assert plan.pending_copies == 6


def test_participants_rules(db, world):
    plan = mig.build_plan(db, {101: [29], 103: [999]})
    by = {t.task_id: t for t in plan.tasks}
    # 元(28,31,39) + 担当39(既在) + 追加29
    assert by[101].participants == [28, 29, 31, 39]
    assert by[101].added_participants == [29]
    # 現担当者 40 は元に居らぬ → 加わる。999 は実在せぬので無視
    assert by[103].participants == [28, 31, 39, 40]
    assert any("999" in s for s in plan.ignored_extra)
    # 1対1符号は min/max の2名
    assert by[105].participants == [28, 31]


def test_fewer_than_two_fills_uid28(db):
    _mk_users(db, [28, 31, 77])
    proj = models.Project(name="P", status=models.ProjectStatus.PLANNING)
    db.add(proj)
    db.commit()
    # 参加者が実在者1人(77)だけの旧スレッド
    db.add(models.DmThreadParticipant(thread_id=10000900, user_id=77))
    db.add(models.DmThreadParticipant(thread_id=10000900, user_id=5555))  # 実在せぬ
    db.add(models.Task(id=300, name="solo", project_id=proj.id, thread_id=10000900))
    db.commit()
    plan = mig.build_plan(db, {})
    tp = plan.tasks[0]
    assert tp.filled_fallback is True
    assert tp.participants == [28, 77]


def test_apply_creates_threads_copies_and_is_idempotent(db, world, monkeypatch):
    calls = []
    import app.utils.webhook_sender as ws
    monkeypatch.setattr(ws, "send_webhook_in_thread", lambda *a, **k: calls.append((a, k)))

    old_before = _old_rows(db)
    plan = mig.build_plan(db, {101: [29]})
    stats = mig.apply_plan(db, plan)
    assert stats["tasks_migrated"] == 5 and stats["threads_created"] == 5
    assert stats["messages_copied"] == 6 and stats["initial_messages"] == 5
    assert calls == []

    db.expire_all()
    assert db.query(models.TaskDmThread).count() == 5
    # 旧スレッドは一字一句不変
    assert _old_rows(db) == old_before

    t101 = db.get(models.Task, 101)
    new = t101.thread_id
    assert new >= 10000000 and new != THREAD_SHARED
    assert db.get(models.TaskDmThread, 101).thread_id == new
    assert sorted(p.user_id for p in db.query(models.DmThreadParticipant)
                  .filter(models.DmThreadParticipant.thread_id == new)) == [28, 29, 31, 39]

    new_msgs = db.query(models.DirectMessage).filter(models.DirectMessage.thread_id == new)\
        .order_by(models.DirectMessage.created_at, models.DirectMessage.id).all()
    assert [m.body for m in new_msgs][0] == mig.INIT_BODY
    assert new_msgs[0].read_at is not None            # 初期メッセージは既読
    assert new_msgs[0].created_at < new_msgs[1].created_at
    copied = new_msgs[1:]
    assert len(copied) == 2
    # read_at は元の値(既読/未読)を保つ
    assert copied[0].read_at == world["url_a"].read_at and copied[0].read_at is not None
    assert copied[1].read_at is None
    assert copied[0].created_at == world["url_a"].created_at
    assert copied[0].context_json["migrated_from"] == {"message_id": world["url_a"].id, "thread_id": THREAD_SHARED}
    assert copied[0].context_json["task_id"] == 101

    # 他スレッド参照・参照無し・複数参照・システム文はどの新スレッドにも写らぬ
    all_copied = db.query(models.DirectMessage).filter(models.DirectMessage.context_json.isnot(None)).all()
    skipped_ids = {world[k].id for k in ("none", "other_task", "multi", "system")}
    assert not ({m.context_json["migrated_from"]["message_id"] for m in all_copied} & skipped_ids)

    # 二度目は全行数が不変・対象 0
    before = _counts(db)
    plan2 = mig.build_plan(db, {101: [29]})
    assert plan2.active == [] and plan2.pending_copies == 0
    assert mig.apply_plan(db, plan2) == {}
    assert _counts(db) == before


def test_resume_after_partial_apply(db, world):
    """採番(対応表)だけ済んで落ちた状態から再実行で残りが補われ、二重にならぬ。"""
    from app.crud.tasks import _resolve_task_dm_thread_id
    new = _resolve_task_dm_thread_id(db, [28, 31, 39], 101)  # tasks.thread_id は旧のまま
    plan = mig.build_plan(db, {})
    tp = {t.task_id: t for t in plan.tasks}[101]
    assert tp.mapped_thread_id == new
    mig.apply_plan(db, plan)
    assert mig.apply_plan(db, mig.build_plan(db, {})) == {}  # 二度目は何もしない
    db.expire_all()
    assert db.get(models.Task, 101).thread_id == new
    msgs = db.query(models.DirectMessage).filter(models.DirectMessage.thread_id == new).all()
    assert sum(1 for m in msgs if m.body == mig.INIT_BODY) == 1
    assert sum(1 for m in msgs if m.context_json) == 2


def test_access_after_migration(client, db, world):
    mig.apply_plan(db, mig.build_plan(db, {101: [29]}))
    db.expire_all()
    new = db.get(models.Task, 101).thread_id
    u29, u40 = db.get(models.User, 29), db.get(models.User, 40)
    r = client.get(f"/api/dm/threads/{new}/messages", headers=_headers(u29))
    assert r.status_code == 200 and len(r.json()) == 3
    # 新参加者でない者は 403 (40 は task101 の参加者でない)
    r = client.get(f"/api/dm/threads/{new}/messages", headers=_headers(u40))
    assert r.status_code == 403
    # 元スレッドの非参加者は新スレッドにも入れぬ
    r = client.get(f"/api/dm/threads/{THREAD_SHARED}/messages", headers=_headers(u29))
    assert r.status_code == 403


# ---- ファイルDB(バックアップ・CLI) ----
@pytest.fixture
def file_db(tmp_path):
    path = tmp_path / "pm.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    S = sessionmaker(bind=engine)()
    _mk_users(S, [28, 31, 39])
    proj = models.Project(name="F", status=models.ProjectStatus.PLANNING)
    S.add(proj)
    S.commit()
    S.add(models.Task(id=1, name="t", project_id=proj.id, thread_id=28 * 10000 + 31, assigned_to=39))
    S.commit()
    _msg(S, 28 * 10000 + 31, 28, 31, "QC ?task_id=1")
    S.close()
    engine.dispose()
    return path


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_backup_db_integrity_ok(file_db, tmp_path):
    dest = mig.backup_db(file_db, tmp_path / "bk")
    assert dest.name.startswith("pre_cmd737_") and dest.name.endswith("pm.db")
    c = sqlite3.connect(str(dest))
    try:
        assert c.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert c.execute("SELECT COUNT(*) FROM direct_messages").fetchone()[0] == 1
    finally:
        c.close()


def test_cli_dry_run_leaves_file_untouched_and_apply_backs_up(file_db, tmp_path, capsys):
    csvp = tmp_path / "plan.csv"
    sha = _sha(file_db)
    assert mig.main(["--db", str(file_db), "--add-participant", "1:28", "--csv", str(csvp)]) == 0
    assert _sha(file_db) == sha
    assert "DRY-RUN" in capsys.readouterr().out
    assert csvp.read_text(encoding="utf-8-sig").splitlines()[1].startswith("1,")

    bk = tmp_path / "bk"
    assert mig.main(["--db", str(file_db), "--apply", "--backup-dir", str(bk)]) == 0
    assert len(list(bk.glob("pre_cmd737_*"))) == 1
    assert "再計画" in capsys.readouterr().out
    # 二度目: 対象 0 で正常終了、新たな行は増えぬ
    c = sqlite3.connect(str(file_db))
    n1 = c.execute("SELECT COUNT(*) FROM direct_messages").fetchone()[0]
    c.close()
    assert mig.main(["--db", str(file_db), "--apply", "--backup-dir", str(bk)]) == 0
    c = sqlite3.connect(str(file_db))
    n2 = c.execute("SELECT COUNT(*) FROM direct_messages").fetchone()[0]
    c.close()
    assert n1 == n2 == 3  # 旧1 + 初期1 + 写し1


def test_prerequisites_missing_aborts_before_backup(tmp_path, capsys):
    path = tmp_path / "old.db"
    c = sqlite3.connect(str(path))
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    c.commit()
    c.close()
    bk = tmp_path / "bk"
    assert mig.main(["--db", str(path), "--apply", "--backup-dir", str(bk)]) == 1
    assert "ABORT" in capsys.readouterr().out
    assert not bk.exists()


def test_db_arg_required_and_missing_file(tmp_path):
    with pytest.raises(SystemExit):
        mig.main([])
    assert mig.main(["--db", str(tmp_path / "nope.db")]) == 1
