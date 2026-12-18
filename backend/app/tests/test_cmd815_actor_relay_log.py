"""cmd_815 G1(殿命・最終形): ACTOR relay 専用ロガー(calender.actor_relay)は INFO 固定。
本番の main.py は root=WARNING + FileHandler(app.log) ゆえ、通常の logger.info は残らぬ。
このロガーだけは propagate で root のハンドラへ届き、環境フラグ無しで必ず app.log に残る。"""
import logging
from jose import jwt
from app import models
from app.security import SECRET_KEY, ALGORITHM, get_password_hash
from app.routers import score

FMT = '%(asctime)s - %(name)s - %(levelname)s - %(message)s'


def H(email, actor=None):
    h = {"Authorization": "Bearer " + jwt.encode({"sub": email}, SECRET_KEY, algorithm=ALGORITHM)}
    if actor is not None:
        h["X-Actor-User-Id"] = str(actor)
    return h


def _prod_like_root(tmp_path):
    """main.py の basicConfig 相当: root=WARNING + ファイルハンドラ(水準無し)。戻り値で後始末。"""
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, list(root.handlers)
    for h in saved_handlers:
        root.removeHandler(h)
    path = tmp_path / "app.log"
    fh = logging.FileHandler(path, encoding="utf-8")
    fh.setFormatter(logging.Formatter(FMT))
    root.addHandler(fh)
    root.setLevel(logging.WARNING)

    def restore():
        fh.close()
        root.removeHandler(fh)
        for h in saved_handlers:
            root.addHandler(h)
        root.setLevel(saved_level)
    return path, fh, restore


def test_logger_name_and_level_fixed():
    assert score.actor_relay_logger.name == "calender.actor_relay"
    assert score.actor_relay_logger.level == logging.INFO
    assert score.actor_relay_logger.propagate is True
    assert not hasattr(score, "_actor_relay_log_level")  # フラグ廃止


def test_relay_line_reaches_file_under_root_warning(tmp_path):
    path, fh, restore = _prod_like_root(tmp_path)
    try:
        score._log_actor_relay(1, 7)
        logging.getLogger("app.routers.score").info("other info must NOT appear")
        logging.getLogger("calender.other").info("other info 2 must NOT appear")
        logging.getLogger("app.routers.score").warning("warning still appears")
        fh.flush()
    finally:
        restore()
    text = path.read_text(encoding="utf-8")
    assert "calender.actor_relay - INFO - ACTOR relay: principal admin user_id=1 acting as actor_id=7" in text
    assert "must NOT appear" not in text
    assert "warning still appears" in text


def test_root_level_untouched(tmp_path):
    path, fh, restore = _prod_like_root(tmp_path)
    try:
        score._log_actor_relay(1, 7)
        assert logging.getLogger().level == logging.WARNING
    finally:
        restore()


def test_endpoint_writes_relay_line_without_secrets(client, db, monkeypatch, tmp_path):
    monkeypatch.setenv("TASK_TRANSITION_ENFORCE", "on")
    adm = models.User(username="adm", email="adm@example.com", hashed_password=get_password_hash("p"), role="admin", is_active=True)
    mem = models.User(username="mem", email="mem@example.com", hashed_password=get_password_hash("p"), role="user", is_active=True)
    db.add_all([adm, mem]); db.commit()
    p = models.Project(name="P1", display_status="online"); db.add(p); db.commit()
    s = models.Shot(project_id=p.id, seq_code="s", shot_code="s001"); db.add(s); db.commit()
    body = {"shot_id": s.id, "overall_comment": "x"}
    headers = H(adm.email, actor=mem.id)
    token = headers["Authorization"].split(" ", 1)[1]
    path, fh, restore = _prod_like_root(tmp_path)
    try:
        assert client.post("/api/retakes", json=body, headers=headers).json()["created_by"] == mem.id
        fh.flush()
    finally:
        restore()
    text = path.read_text(encoding="utf-8")
    lines = [l for l in text.splitlines() if "ACTOR relay" in l]
    assert lines and all(f"user_id={adm.id} acting as actor_id={mem.id}" in l for l in lines)
    for secret in (token, "Bearer", "hashed_password", "adm@example.com", get_password_hash("p")[:10]):
        assert secret not in text
