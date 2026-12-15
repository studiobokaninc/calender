"""停止されないままブラウザが閉じられた録音の復旧テスト。"""
import os
import shutil
import subprocess
import time
import uuid
from datetime import timedelta

import pytest

from app import models
from app.routers import meetings as meetings_router
from app.security import get_current_user
from app.services import recording_recovery
from app.timezone import now_jst_naive

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg が必要")

HOUR = 3600


# process_concat_and_analyze が SessionLocal を直接開くため、HTTP層も同じDBに揃える
# （test_minutes_agent.py と同じ理由）
@pytest.fixture
def db():
    from app.database import SessionLocal
    session = SessionLocal()
    session.query(models.Meeting).delete()
    session.commit()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@pytest.fixture
def client(db):
    from fastapi.testclient import TestClient
    from app.main import app
    user = models.User(id=1, username="u", email="u@example.com", role="admin", is_active=True)
    app.dependency_overrides[get_current_user] = lambda: user
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path, client):
    """音声の保存先を隔離し、AI解析は呼び出しの記録と完了扱いだけにする。"""
    monkeypatch.setattr(recording_recovery, "TEMP_AUDIO_DIR", tmp_path / "temp_audio")
    audio_dir = tmp_path / "audio"
    monkeypatch.setattr(meetings_router, "AUDIO_DIR", audio_dir)
    calls = []

    async def fake_analyze(meeting_id, audio_path, **kwargs):
        from app.database import SessionLocal
        calls.append({"id": meeting_id, "path": audio_path, **kwargs})
        with SessionLocal() as s:
            s.get(models.Meeting, meeting_id).status = "completed"
            s.commit()

    monkeypatch.setattr("app.services.minutes_agent.analyze", fake_analyze)
    monkeypatch.setattr("app.services.minutes_agent.is_enabled", lambda: True)
    return calls


@pytest.fixture(scope="session")
def chunk_bytes(tmp_path_factory):
    path = tmp_path_factory.mktemp("audio") / "c.webm"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "libopus", str(path)],
        check=True,
    )
    return path.read_bytes()


def _recording(db, chunks, idle=0.0, status="recording"):
    """chunks: {番号: bytes}。idle 秒前に最後のチャンクが届いた録音を作る。"""
    project = models.Project(name=f"p-{uuid.uuid4()}")
    db.add(project)
    db.commit()
    started = now_jst_naive() - timedelta(seconds=idle)
    m = models.Meeting(project_id=project.id, title="録音", date=started, status=status,
                       uuid=str(uuid.uuid4()), created_at=started, updated_at=started)
    db.add(m)
    db.commit()
    directory = recording_recovery.chunk_dir(m.uuid)
    directory.mkdir(parents=True)
    for i, data in chunks.items():
        path = directory / f"chunk_{i}"
        path.write_bytes(data)
        os.utime(path, (time.time() - idle,) * 2)
    return m


def _duration(path):
    err = subprocess.run(["ffmpeg", "-i", str(path), "-f", "null", "-"], capture_output=True, text=True).stderr
    h, mnt, s = err.rsplit("time=", 1)[1].split(" ")[0].split(":")
    return int(h) * 3600 + int(mnt) * 60 + float(s)


def _status(db, m):
    db.expire_all()
    return db.get(models.Meeting, m.id).status


@pytest.mark.anyio
async def test_abandoned_recording_is_finalized_automatically(db, isolated, chunk_bytes):
    m = _recording(db, {i: chunk_bytes for i in range(12)}, idle=94 * HOUR)
    assert await recording_recovery.finalize_abandoned_recordings() == [m.id]
    assert _status(db, m) == "completed"
    assert _duration(isolated[0]["path"]) == pytest.approx(24, abs=1)
    assert isolated[0]["transcript_prefix"] == ""
    # 元データは残す
    assert len(recording_recovery.list_chunks(recording_recovery.chunk_dir(m.uuid))) == 12


@pytest.mark.anyio
async def test_live_and_paused_recordings_are_untouched(db, isolated, chunk_bytes):
    live = _recording(db, {0: chunk_bytes}, idle=60)
    paused = _recording(db, {0: chunk_bytes}, idle=5 * HOUR)
    recording_recovery.touch_heartbeat(paused.uuid)
    assert await recording_recovery.finalize_abandoned_recordings() == []
    assert _status(db, live) == _status(db, paused) == "recording"


@pytest.mark.anyio
async def test_abandoned_recording_without_audio_becomes_failed(db, isolated):
    m = _recording(db, {}, idle=94 * HOUR)
    assert await recording_recovery.finalize_abandoned_recordings() == []
    assert _status(db, m) == "failed"


@pytest.mark.parametrize("broken", [b"", b"\x00garbage" * 200])
def test_broken_chunk_does_not_drop_the_rest(client, db, isolated, chunk_bytes, broken):
    m = _recording(db, {0: chunk_bytes, 1: broken, 2: chunk_bytes, 3: chunk_bytes})
    res = client.post(f"/api/meetings/{m.id}/record/complete", data={"total_chunks": 4, "force": "true"})
    assert res.json()["status"] == "processing"
    assert _duration(isolated[0]["path"]) == pytest.approx(6, abs=0.5)
    assert "第2セグメント" in isolated[0]["transcript_prefix"]
    assert recording_recovery.chunk_dir(m.uuid).exists()


def test_normal_stop_still_cleans_up_chunks(client, db, isolated, chunk_bytes):
    m = _recording(db, {0: chunk_bytes, 1: chunk_bytes})
    client.post(f"/api/meetings/{m.id}/record/complete", data={"total_chunks": 2, "force": "true"})
    assert _status(db, m) == "completed"
    assert not recording_recovery.chunk_dir(m.uuid).exists()


def test_manual_finalize_refuses_active_recording_unless_forced(client, db, isolated, chunk_bytes):
    m = _recording(db, {0: chunk_bytes}, idle=30)
    assert client.post(f"/api/meetings/{m.id}/record/finalize").status_code == 409
    assert _status(db, m) == "recording"
    res = client.post(f"/api/meetings/{m.id}/record/finalize", data={"force": "true"})
    assert res.json()["status"] == "processing"
    assert _status(db, m) == "completed"


def test_late_chunk_from_returning_browser_is_merged(client, db, isolated, chunk_bytes):
    m = _recording(db, {0: chunk_bytes}, idle=HOUR)
    url = f"/api/meetings/{m.id}/record"
    assert client.post(f"{url}/finalize").json()["status"] == "processing"
    assert client.post(f"{url}/finalize").json()["status"] == "already_finalized"
    assert len(isolated) == 1

    time.sleep(0.05)
    res = client.post(f"{url}/chunk", data={"chunk_index": 1}, files={"file": ("c", chunk_bytes)})
    assert res.status_code == 200
    assert client.post(f"{url}/finalize", data={"force": "true"}).json()["status"] == "processing"
    assert _duration(isolated[1]["path"]) == pytest.approx(4, abs=0.5)


def test_active_status_reports_idle_recording(client, db, isolated, chunk_bytes):
    m = _recording(db, {0: chunk_bytes, 1: chunk_bytes}, idle=HOUR)
    item = client.get("/api/meetings/active-status").json()["meetings"][0]
    assert (item["id"], item["chunk_count"], item["interrupted"]) == (m.id, 2, True)
    assert client.post(f"/api/meetings/{m.id}/record/heartbeat").json()["status"] == "recording"
    assert client.get("/api/meetings/active-status").json()["meetings"][0]["interrupted"] is False


def test_resume_continues_the_same_meeting(client, db, isolated, chunk_bytes):
    m = _recording(db, {0: chunk_bytes, 1: chunk_bytes}, idle=10 * 60)
    url = f"/api/meetings/{m.id}/record"
    assert client.post(f"{url}/resume").json() == {"meeting_id": m.id, "next_chunk_index": 2}
    client.post(f"{url}/chunk", data={"chunk_index": 2}, files={"file": ("c", chunk_bytes)})
    client.post(f"{url}/complete", data={"total_chunks": 3, "force": "true"})
    assert _duration(isolated[0]["path"]) == pytest.approx(6, abs=0.5)
    assert client.post(f"{url}/resume").status_code == 409


def test_start_is_blocked_only_by_a_live_recording(client, db, isolated, chunk_bytes):
    live = _recording(db, {0: chunk_bytes}, idle=30)
    url = f"/api/projects/{live.project_id}/meetings/record/start"
    assert client.post(url, data={"title": "x"}).status_code == 409

    stuck = _recording(db, {0: chunk_bytes}, idle=10 * 60)
    res = client.post(f"/api/projects/{stuck.project_id}/meetings/record/start", data={"title": "続き"})
    assert res.status_code == 200
    # 途切れた方はここまでの音声で確定され、新しい録音が始まる
    assert _status(db, stuck) == "completed"
    assert [c["id"] for c in isolated] == [stuck.id]
    assert db.get(models.Meeting, res.json()["meeting_id"]).status == "recording"


def test_startup_cleanup_keeps_recordings_that_have_audio(client, db, isolated, chunk_bytes):
    from app.main import cleanup_orphaned_meetings
    with_audio = _recording(db, {0: chunk_bytes}, idle=94 * HOUR)
    without_audio = _recording(db, {}, idle=94 * HOUR)
    cleanup_orphaned_meetings()
    assert _status(db, with_audio) == "recording"
    assert _status(db, without_audio) == "failed"
