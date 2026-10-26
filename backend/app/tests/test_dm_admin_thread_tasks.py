"""cmd_738 / subtask_738a: DMスレッドをタスク名/案件名で引ける管理者API の試験 (T1〜T8)。"""
import pytest
from jose import jwt
from sqlalchemy.orm import Session

from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash

LIST = "/api/admin/score/dm/threads"
LOOK = "/api/admin/score/dm/thread-lookup"
PROJ = "/api/admin/score/dm/thread-lookup/projects"

T_DEDICATED = 10000101   # 専用スレッド(task_dm_threads)
T_SHARED = 10000102      # 旧共用スレッド(tasks.thread_id を2タスクが指す)
T_GENERAL = 10000103     # タスク無しの一般DM
SECRET_BODY = "SECRET_BODY_TEXT_738"


def _h(user) -> dict:
    tok = jwt.encode({"sub": user.email}, SECRET_KEY, algorithm=ALGORITHM)
    return {"Authorization": f"Bearer {tok}"}


@pytest.fixture
def world(db: Session):
    admin = models.User(username="tt_admin", email="tt_admin@example.com",
                        hashed_password=get_password_hash("pw"), role="admin")
    user = models.User(username="tt_user", email="tt_user@example.com",
                       hashed_password=get_password_hash("pw"), role="user")
    db.add_all([admin, user])
    db.commit()
    db.refresh(admin)
    db.refresh(user)

    pa = models.Project(name="Alpha Film")
    pb = models.Project(name="Beta 100%_x")
    db.add_all([pa, pb])
    db.commit()
    db.refresh(pa)
    db.refresh(pb)

    shot = models.Shot(project_id=pa.id, seq_code="s01", shot_code="c010")
    db.add(shot)
    db.commit()
    db.refresh(shot)

    t_ded = models.Task(name="Lighting work", project_id=pa.id, shot_id=shot.id)
    t_sh1 = models.Task(name="Comp A", project_id=pa.id, thread_id=T_SHARED)
    t_sh2 = models.Task(name="Comp B", project_id=pb.id, thread_id=T_SHARED)
    t_none = models.Task(name="NoThread task", project_id=pa.id)
    t_pct = models.Task(name="50%_off", project_id=pb.id)
    db.add_all([t_ded, t_sh1, t_sh2, t_none, t_pct])
    db.commit()
    for t in (t_ded, t_sh1, t_sh2, t_none, t_pct):
        db.refresh(t)
    db.add(models.TaskDmThread(task_id=t_ded.id, thread_id=T_DEDICATED))
    db.commit()

    for tid in (T_DEDICATED, T_SHARED, T_GENERAL):
        db.add(models.DirectMessage(thread_id=tid, sender_id=admin.id, recipient_id=user.id,
                                    body=SECRET_BODY))
    db.commit()
    return dict(admin=admin, user=user, pa=pa, pb=pb, ded=t_ded, sh1=t_sh1, sh2=t_sh2,
                none=t_none, pct=t_pct)


def _items_by_thread(client, w):
    r = client.get(LIST, headers=_h(w["admin"]))
    assert r.status_code == 200, r.text
    return {i["thread_id"]: i for i in r.json()["items"]}


def test_t1_non_admin_forbidden(client, db, world):
    h = _h(world["user"])
    assert client.get(LIST, headers=h).status_code == 403
    assert client.get(LOOK, params={"q": "a"}, headers=h).status_code == 403
    assert client.get(PROJ, headers=h).status_code == 403


def test_t2_list_items_have_tasks(client, db, world):
    by = _items_by_thread(client, world)
    assert [t["task_id"] for t in by[T_DEDICATED]["tasks"]] == [world["ded"].id]
    d = by[T_DEDICATED]["tasks"][0]
    assert d == {"task_id": world["ded"].id, "task_name": "Lighting work",
                 "project_id": world["pa"].id, "project_name": "Alpha Film", "shot_code": "c010"}
    assert sorted(t["task_id"] for t in by[T_SHARED]["tasks"]) == sorted(
        [world["sh1"].id, world["sh2"].id])
    assert by[T_GENERAL]["tasks"] == []
    assert {"thread_id", "participant_user_ids", "message_count", "last_updated"} <= set(by[T_GENERAL])


def test_t2b_task_in_both_sources_deduped(client, db, world):
    world["ded"].thread_id = T_DEDICATED
    db.commit()
    by = _items_by_thread(client, world)
    assert len(by[T_DEDICATED]["tasks"]) == 1


def test_t3_no_body_leak(client, db, world):
    r1 = client.get(LIST, headers=_h(world["admin"]))
    r2 = client.get(LOOK, params={"q": ""}, headers=_h(world["admin"]))
    r3 = client.get(PROJ, headers=_h(world["admin"]))
    for r in (r1, r2, r3):
        assert SECRET_BODY not in r.text
    for it in r1.json()["items"]:
        for t in it["tasks"]:
            assert set(t) == {"task_id", "task_name", "project_id", "project_name", "shot_code"}


def test_t4_lookup_partial_match_and_counts(client, db, world):
    h = _h(world["admin"])
    by_name = client.get(LOOK, params={"q": "lighting"}, headers=h).json()["items"]
    assert [i["task_id"] for i in by_name] == [world["ded"].id]
    assert by_name[0]["thread_id"] == T_DEDICATED and by_name[0]["shared_task_count"] == 1
    assert by_name[0]["shot_code"] == "c010" and by_name[0]["project_name"] == "Alpha Film"

    by_proj = client.get(LOOK, params={"q": "ALPHA"}, headers=h).json()["items"]
    assert {i["task_id"] for i in by_proj} == {
        world["ded"].id, world["sh1"].id, world["none"].id}

    by_shot = client.get(LOOK, params={"q": "C01"}, headers=h).json()["items"]
    assert [i["task_id"] for i in by_shot] == [world["ded"].id]

    shared = client.get(LOOK, params={"q": "comp"}, headers=h).json()["items"]
    assert {i["task_id"] for i in shared} == {world["sh1"].id, world["sh2"].id}
    assert all(i["thread_id"] == T_SHARED and i["shared_task_count"] == 2 for i in shared)

    ids = [i["task_id"] for i in client.get(LOOK, params={"q": ""}, headers=h).json()["items"]]
    assert ids == sorted(ids, reverse=True)


def test_t5_project_filter(client, db, world):
    h = _h(world["admin"])
    r = client.get(LOOK, params={"project_id": world["pb"].id}, headers=h).json()["items"]
    assert {i["task_id"] for i in r} == {world["sh2"].id, world["pct"].id}
    r2 = client.get(LOOK, params={"q": "comp", "project_id": world["pa"].id}, headers=h).json()["items"]
    assert [i["task_id"] for i in r2] == [world["sh1"].id]
    projs = client.get(PROJ, headers=h).json()["items"]
    assert {p["project_id"] for p in projs} == {world["pa"].id, world["pb"].id}
    assert {"project_id", "project_name"} == set(projs[0])


def test_t5b_projects_only_with_thread(client, db, world):
    pc = models.Project(name="Gamma empty")
    db.add(pc)
    db.commit()
    db.refresh(pc)
    db.add(models.Task(name="x", project_id=pc.id))
    db.commit()
    projs = client.get(PROJ, headers=_h(world["admin"])).json()["items"]
    assert pc.id not in {p["project_id"] for p in projs}


def test_t6_like_wildcards_escaped(client, db, world):
    h = _h(world["admin"])
    for q, expect in (("%", {world["pct"].id, world["sh2"].id}),
                      ("_", {world["pct"].id, world["sh2"].id}),
                      ("0%_", {world["pct"].id, world["sh2"].id}),
                      ("%%%", set()), ("a_b", set())):
        items = client.get(LOOK, params={"q": q}, headers=h).json()["items"]
        assert {i["task_id"] for i in items} == expect, q
    total = len(client.get(LOOK, params={"q": ""}, headers=h).json()["items"])
    assert len(client.get(LOOK, params={"q": "%"}, headers=h).json()["items"]) < total


def test_t7_task_without_thread_is_null(client, db, world):
    items = client.get(LOOK, params={"q": "nothread"}, headers=_h(world["admin"])).json()["items"]
    assert len(items) == 1
    assert items[0]["thread_id"] is None and items[0]["shared_task_count"] == 0


def test_t8_limit_cap(client, db, world):
    h = _h(world["admin"])
    db.add_all([models.Task(name=f"bulk{i}", project_id=world["pa"].id) for i in range(120)])
    db.commit()
    assert len(client.get(LOOK, headers=h).json()["items"]) == 30
    assert len(client.get(LOOK, params={"limit": 100}, headers=h).json()["items"]) == 100
    assert len(client.get(LOOK, params={"limit": 5}, headers=h).json()["items"]) == 5
    assert client.get(LOOK, params={"limit": 101}, headers=h).status_code == 422


# ---- subtask_738c: 旧共用スレッドの来歴 former_tasks (F1〜F8) ----
T_OLD = 10000201         # 移行済み本番の旧共用スレッド(今は誰も指さぬ)
T_NEW_A = 10000202       # タスクAの専用スレッド(写し行を持つ)
OLD_SECRET = "OLD_SECRET_BODY_738C"


@pytest.fixture
def former(db: Session, world):
    w = world
    pa = w["pa"]
    ta = models.Task(name="Mig A", project_id=pa.id, thread_id=T_NEW_A)   # ①で出る
    tb = models.Task(name="Ref B", project_id=pa.id)                     # ②のみで出る
    tc = models.Task(name="Both C", project_id=pa.id)                    # ①∪②で重複する
    ts = models.Task(name="Still S", project_id=pa.id, thread_id=T_OLD)  # 今も属する=除外
    db.add_all([ta, tb, tc, ts])
    db.commit()
    for t in (ta, tb, tc, ts):
        db.refresh(t)
    db.add(models.TaskDmThread(task_id=ta.id, thread_id=T_NEW_A))
    tc_new = 10000203
    tc.thread_id = tc_new
    db.add(models.TaskDmThread(task_id=tc.id, thread_id=tc_new))

    def dm(tid, body, ctx=None):
        db.add(models.DirectMessage(thread_id=tid, sender_id=w["admin"].id,
                                    recipient_id=w["user"].id, body=body, context_json=ctx))

    # 旧スレッド本文: B は retake_view、C と S と実在せぬ id は task_id= / task:
    dm(T_OLD, f"{OLD_SECRET} https://x/retake_view/1/{tb.id}")
    dm(T_OLD, f"{OLD_SECRET} https://x/a?task_id={tc.id}&b=1")
    dm(T_OLD, f"{OLD_SECRET} task: {ts.id}")
    dm(T_OLD, f"{OLD_SECRET} task: 999999")
    # 写し行: A と C の専用スレッドに migrated_from.thread_id=T_OLD
    dm(T_NEW_A, "copied A", {"migrated_from": {"message_id": 1, "thread_id": T_OLD},
                             "task_id": ta.id, "by": "cmd_737"})
    dm(tc_new, "copied C", {"migrated_from": {"message_id": 2, "thread_id": T_OLD},
                            "task_id": tc.id, "by": "cmd_737"})
    # 実在せぬ task を指す写し行
    dm(T_NEW_A, "copied ghost", {"migrated_from": {"message_id": 3, "thread_id": T_OLD},
                                 "task_id": 888888, "by": "cmd_737"})
    db.commit()
    return dict(w, ta=ta, tb=tb, tc=tc, ts=ts)


def _former_ids(client, f, thread_id):
    by = _items_by_thread(client, f)
    return [t["task_id"] for t in by[thread_id]["former_tasks"]]


def test_f1_migrated_rows_give_former_tasks(client, db, former):
    by = _items_by_thread(client, former)
    assert former["ta"].id in _former_ids(client, former, T_OLD)
    assert set(by[T_OLD]["former_tasks"][0]) == {"task_id", "task_name", "project_id", "project_name", "shot_code"}


def test_f2_body_reference_only(client, db, former):
    assert former["tb"].id in _former_ids(client, former, T_OLD)


def test_f3_union_sorted_no_duplicates(client, db, former):
    ids = _former_ids(client, former, T_OLD)
    assert ids == sorted({former["ta"].id, former["tb"].id, former["tc"].id})
    assert len(ids) == len(set(ids))


def test_f4_current_tasks_not_in_former(client, db, former):
    by = _items_by_thread(client, former)
    assert [t["task_id"] for t in by[T_OLD]["tasks"]] == [former["ts"].id]
    assert former["ts"].id not in _former_ids(client, former, T_OLD)


def test_f5_no_body_leak(client, db, former):
    r = client.get(LIST, headers=_h(former["admin"]))
    assert OLD_SECRET not in r.text and "copied A" not in r.text


def test_f6_general_dm_empty(client, db, former):
    by = _items_by_thread(client, former)
    assert by[T_GENERAL]["former_tasks"] == []
    assert by[T_SHARED]["former_tasks"] == []


def test_f7_nonexistent_task_excluded(client, db, former):
    ids = _former_ids(client, former, T_OLD)
    assert 999999 not in ids and 888888 not in ids


def test_f8_dedicated_thread_has_no_former(client, db, former):
    by = _items_by_thread(client, former)
    assert by[T_NEW_A]["former_tasks"] == []
    assert [t["task_id"] for t in by[T_NEW_A]["tasks"]] == [former["ta"].id]
