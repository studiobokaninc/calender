"""ブラウザ録音の「停止し忘れ・ブラウザ終了」による取り残しを救済するサービス。

録音はブラウザ主導で、停止ボタン(record/complete)が押されない限り Meeting.status は
'recording' のまま残る。ブラウザが閉じられると誰も完了を呼べなくなるため、
チャンク/ハートビートが途絶えた録音をサーバー側で確定(結合＋解析)する。

チャンクは backend/temp_audio/temp_{uuid}/chunk_{index} に約60秒ごとに保存されている。
"""
import asyncio
import logging
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List, Optional, Tuple

from .. import models
from ..timezone import now_jst_naive

logger = logging.getLogger(__name__)

TEMP_AUDIO_DIR = Path(__file__).resolve().parent.parent.parent / "temp_audio"

# 録音中のブラウザが生きていることを示すファイル（一時停止中はチャンクが来ないため必要）
HEARTBEAT_NAME = "heartbeat"
# ブラウザの停止操作なしに確定した印。これがある間はチャンクを消さず、
# 後から戻ってきたブラウザの未送信チャンクを受け付けて再結合できるようにする。
MARKER_NAME = "finalized_without_browser"

# この秒数だけ無通信なら「録音が途切れた」とみなす（画面で警告し、確定や録り直しを許可する）。
# ハートビートは15秒間隔だが、最小化中のブラウザはタイマーを1分間隔まで間引くため余裕を持たせる。
INTERRUPTED_IDLE_SEC = 2 * 60
WATCH_INTERVAL_SEC = 5 * 60


def auto_finalize_idle_sec() -> int:
    """この秒数だけ無通信なら自動確定する（既定2時間）。"""
    try:
        return max(INTERRUPTED_IDLE_SEC, int(os.getenv("RECORDING_AUTO_FINALIZE_IDLE_SEC", "7200")))
    except ValueError:
        return 7200


def chunk_dir(meeting_uuid: str) -> Path:
    return TEMP_AUDIO_DIR / f"temp_{meeting_uuid}"


def chunk_index(path: Path) -> int:
    return int(path.name.split("_")[1])


def list_chunks(directory: Path) -> List[Path]:
    """番号順のチャンク一覧。"""
    if not directory.exists():
        return []
    return sorted(
        (p for p in directory.iterdir() if re.fullmatch(r"chunk_\d+", p.name)),
        key=chunk_index,
    )


def touch_heartbeat(meeting_uuid: str) -> None:
    directory = chunk_dir(meeting_uuid)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / HEARTBEAT_NAME).touch()


def is_retained(meeting_uuid: Optional[str]) -> bool:
    return bool(meeting_uuid) and (chunk_dir(meeting_uuid) / MARKER_NAME).exists()


def mark_retained(meeting_uuid: str) -> None:
    (chunk_dir(meeting_uuid) / MARKER_NAME).touch()


def has_chunks_after_finalize(meeting_uuid: str) -> bool:
    """確定した後に届いたチャンクがあるか（＝再結合する意味があるか）。"""
    directory = chunk_dir(meeting_uuid)
    marker = directory / MARKER_NAME
    if not marker.exists():
        return False
    finalized_at = marker.stat().st_mtime
    return any(p.stat().st_mtime > finalized_at for p in list_chunks(directory))


def recording_activity(meeting: models.Meeting) -> Tuple[float, int]:
    """(最後にブラウザから通信があってからの秒数, 受信済みチャンク数) を返す。"""
    chunks = list_chunks(chunk_dir(meeting.uuid)) if meeting.uuid else []
    times = [p.stat().st_mtime for p in chunks]
    if meeting.uuid:
        heartbeat = chunk_dir(meeting.uuid) / HEARTBEAT_NAME
        if heartbeat.exists():
            times.append(heartbeat.stat().st_mtime)
    if times:
        idle = time.time() - max(times)
    elif meeting.created_at:
        idle = (now_jst_naive() - meeting.created_at).total_seconds()
    else:
        idle = float("inf")
    return max(0.0, idle), len(chunks)


def next_chunk_index(meeting_uuid: str) -> int:
    chunks = list_chunks(chunk_dir(meeting_uuid))
    return chunk_index(chunks[-1]) + 1 if chunks else 0


def claim_for_processing(db, meeting_id: int, from_statuses: List[str]) -> bool:
    """status を processing に変更する。同時実行時に成功するのは1つだけ。"""
    updated = (
        db.query(models.Meeting)
        .filter(models.Meeting.id == meeting_id, models.Meeting.status.in_(from_statuses))
        .update({"status": "processing", "updated_at": now_jst_naive()}, synchronize_session=False)
    )
    db.commit()
    return updated == 1


def split_playable_chunks(ffmpeg_exe: str, chunks: List[Path]) -> Tuple[List[Path], List[Path]]:
    """ffmpeg で開けるチャンクと開けないチャンクに分ける。

    concat は途中に開けないファイルがあると「以降を全て捨てて終了コード0」で終わるため、
    事前に取り除かないと残りの録音を無言で失う。
    """
    def playable(path: Path) -> bool:
        if path.stat().st_size == 0:
            return False
        proc = subprocess.run(
            [ffmpeg_exe, "-v", "error", "-i", str(path), "-t", "0.1", "-f", "null", "-"],
            capture_output=True, stdin=subprocess.DEVNULL, timeout=60,
        )
        return proc.returncode == 0

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(playable, chunks))
    good = [p for p, ok in zip(chunks, results) if ok]
    bad = [p for p, ok in zip(chunks, results) if not ok]
    return good, bad


async def finalize_abandoned_recordings() -> List[int]:
    """無通信が続いている録音を確定する。処理した会議IDを返す。"""
    from ..database import SessionLocal
    from ..routers.meetings import process_concat_and_analyze

    jobs = []
    with SessionLocal() as db:
        for m in db.query(models.Meeting).filter(models.Meeting.status == "recording").all():
            meeting_id, meeting_uuid = m.id, m.uuid
            idle, count = recording_activity(m)
            if idle < auto_finalize_idle_sec():
                continue
            if count == 0:
                m.status = "failed"
                db.commit()
                logger.warning(f"Recording {meeting_id} abandoned without any audio; marked as failed")
                continue
            mark_retained(meeting_uuid)
            if claim_for_processing(db, meeting_id, ["recording"]):
                total = next_chunk_index(meeting_uuid)
                jobs.append((meeting_id, meeting_uuid, total))
                logger.warning(
                    f"Recording {meeting_id} abandoned (idle {idle / 3600:.1f}h, {count} chunks); finalizing automatically"
                )

    for meeting_id, meeting_uuid, total in jobs:
        await process_concat_and_analyze(
            meeting_id=meeting_id,
            temp_dir_path=str(chunk_dir(meeting_uuid)),
            total_chunks=total,
            force=True,
        )
    return [job[0] for job in jobs]


async def abandoned_recording_loop() -> None:
    while True:
        # 先に待つ: サーバー停止中も録音を続けていたブラウザが、再起動後に通信を再開する猶予
        await asyncio.sleep(WATCH_INTERVAL_SEC)
        try:
            await finalize_abandoned_recordings()
        except Exception:
            logger.exception("Failed to finalize abandoned recordings")
