"""
backfill_task_thread_assignee.py -- cmd_774 タスク専用スレッドに現担当者が抜けている件を埋める一回きりスクリプト

【用途】
  task_dm_threads にスレッドを持つタスクで、tasks.assigned_to が dm_thread_participants に
  入っていないものを列挙し、--apply で参加者を足す。
  (担当者がタスクスレッドを開くと GET /api/dm/threads/{id}/messages が 403 になる件の既存分の穴埋め)

【触らぬ物】
  ・参加者の削除・既存行の更新は一切しない(INSERT のみ)。冪等=二度流しても増えぬ。
  ・1対1符号化スレッド(thread_id < 10000000)は対象外。
  ・users に実在せぬ担当者 id は足さぬ。表・列の追加なし(SQLite のまま・db_auto_migrate 不要)。

【引数】
  --db PATH       対象 SQLite ファイル(必須。暗黙に本番を掴まぬ)
  --apply         実際に書く(既定は乾式=読取専用接続で一覧を表示するだけ)
  --backup-dir D  --apply 前のバックアップ先(既定 backend/backups/)

【殿の手順(短縮版)】
  1) (推奨) BE を止める。止めぬ場合も INSERT のみゆえ競合は軽微だが、バックアップ時点が前後する。
  2) 乾式: python scripts/backfill_task_thread_assignee.py --db app/project_management.db
  3) 適用: 上に --apply を付ける(自動で backups/pre_cmd774_*.db を取ってから書く)
  4) もう一度乾式 → 「対象 0 件」を確認
"""

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

_BACKEND_DIR = Path(__file__).resolve().parent.parent

THREAD_MIN = 10000000

MISSING_SQL = """
SELECT t.id AS task_id, d.thread_id AS thread_id, t.assigned_to AS user_id
FROM tasks t
JOIN task_dm_threads d ON d.task_id = t.id
JOIN users u ON u.id = t.assigned_to
WHERE t.assigned_to IS NOT NULL
  AND d.thread_id >= :tmin
  AND NOT EXISTS (
      SELECT 1 FROM dm_thread_participants p
      WHERE p.thread_id = d.thread_id AND p.user_id = t.assigned_to
  )
ORDER BY t.id
"""


def find_missing(conn: sqlite3.Connection) -> List[Tuple[int, int, int]]:
    """(task_id, thread_id, user_id) の一覧。読取のみ。"""
    return [tuple(r) for r in conn.execute(MISSING_SQL.replace(":tmin", str(THREAD_MIN))).fetchall()]


def apply_missing(conn: sqlite3.Connection, rows) -> int:
    """INSERT OR IGNORE で足す(冪等)。足した行数を返す。"""
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    added = 0
    for _task_id, thread_id, user_id in rows:
        cur = conn.execute(
            "INSERT OR IGNORE INTO dm_thread_participants (thread_id, user_id, created_at) VALUES (?, ?, ?)",
            (thread_id, user_id, now),
        )
        added += cur.rowcount
    conn.commit()
    return added


def backup_db(db_path: Path, backup_dir: Path) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"pre_cmd774_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{db_path.name}"
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            ok = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    if ok != "ok":
        raise RuntimeError(f"バックアップの integrity_check が ok でない: {ok}")
    return dest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="backfill_task_thread_assignee.py",
        description="タスク専用スレッドに現担当者が抜けている件を埋める (cmd_774)。既定は乾式。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--db", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--backup-dir", default=str(_BACKEND_DIR / "backups"))
    args = ap.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[ABORT] DB が見つかりません: {db_path}")
        return 1

    ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        rows = find_missing(ro)
    finally:
        ro.close()

    print(f"[対象] 担当者が専用スレッドの参加者に入っていないタスク: {len(rows)} 件")
    for task_id, thread_id, user_id in rows:
        print(f"  task {task_id:>6}  thread {thread_id}  足す uid {user_id}")

    if not args.apply:
        print("\n[DRY-RUN] 何も書いていません。適用するには --apply を付けてください。")
        return 0
    if not rows:
        print("\n[APPLY] 対象 0 件。何もしません。")
        return 0

    backup = backup_db(db_path, Path(args.backup_dir))
    print(f"\n[BACKUP] {backup} (integrity_check ok)")
    rw = sqlite3.connect(str(db_path))
    try:
        rows = find_missing(rw)  # 書く直前に取り直す
        added = apply_missing(rw, rows)
        remaining = len(find_missing(rw))
    finally:
        rw.close()
    print(f"[APPLY] 追加 {added} 行 / 残り {remaining} 件")
    return 0 if remaining == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
