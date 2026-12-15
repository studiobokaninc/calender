"""グループ削除 API のテスト（画面の「削除」ボタンが呼ぶ DELETE /api/groups/{id}）。"""
import pytest

from app import models
from app.security import get_current_user


@pytest.fixture
def db():
    from app.database import SessionLocal
    session = SessionLocal()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def _client(role):
    from fastapi.testclient import TestClient
    from app.main import app
    user = models.User(id=1, username="u", email="u@example.com", role=role, is_active=True)
    app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app)


def _make_group(db, name="削除テスト"):
    group = models.Group(name=name)
    db.add(group)
    db.commit()
    db.refresh(group)
    return group


def test_admin_can_delete_group_and_memberships(db):
    gid = _make_group(db).id
    oid = _make_group(db, "残すグループ").id
    db.add_all([
        models.UserGroup(user_id=1, group_id=gid),
        models.UserGroup(user_id=1, group_id=oid),
    ])
    db.commit()

    res = _client("admin").delete(f"/api/groups/{gid}")
    assert res.status_code == 204

    db.expire_all()
    assert db.query(models.Group).filter_by(id=gid).count() == 0
    assert db.query(models.UserGroup).filter_by(group_id=gid).count() == 0
    # 他のグループと、その割り当ては消えない
    assert db.query(models.Group).filter_by(id=oid).count() == 1
    assert db.query(models.UserGroup).filter_by(group_id=oid).count() == 1


def test_delete_missing_group_returns_404():
    assert _client("admin").delete("/api/groups/999999").status_code == 404


def test_non_admin_cannot_delete_group(db):
    gid = _make_group(db).id
    res = _client("user").delete(f"/api/groups/{gid}")
    assert res.status_code == 403
    db.expire_all()
    assert db.query(models.Group).filter_by(id=gid).count() == 1
