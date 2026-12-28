"""
align_task_scene_codes.py -- cmd_831 seqID が sq01 のまま残る task を、紐づくカットの seq_code へ揃える

【対象】
  tasks.seqID が 'sq01' で、紐づくカット(tasks.shot_id → shots)の seq_code がそれと異なるもの。
  直すのは tasks.seqID と tasks.updated_at のみ。shots・shot_id・shotID は触らない。

【直さず一覧に出すもの】
  ・shot_id が空、または指す先のカットが無い
  ・task の shotID がカットの shot_code と食い違う
  ・カットが別案件、削除済み、または seq_code が空
  ・除外指定の task (#4390 は高井PM・Elvis殿の確認待ちのため常に除外)

【引数】
  --db PATH       対象 SQLite ファイル(必須。暗黙に本番を掴まない)
  --apply         実際に書く(既定は試走=読取専用接続で一覧を表示するだけ)
  --exclude ID    除外する task id を足す(複数指定可: --exclude 1 2 / --exclude 1,2)
  --backup-dir D  --apply 時の控えの置き場所(既定 backend/scratch/backups/・git 追跡外)

【手順】
  1) 試走: python scripts/align_task_scene_codes.py --db app/project_management.db
  2) 一覧を確かめる。「同番号が他の場面にも在る」印の付いた task は、紐づけ先が正しいか確認し、
     怪しければ --exclude へ足す
  3) 適用: 上に --apply を付ける
  4) もう一度試走して「揃える対象: 0 件」を確認

【控え】
  書く前に task の旧値(seqID・updated_at ほか)を JSON で保存する。戻す時はその値を書き戻す。
  DB へ直接書くため、webhook・通知は飛ばない。
"""

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

_BACKEND_DIR = Path(__file__).resolve().parent.parent

OLD_SEQ = "sq01"
DEFAULT_EXCLUDE = frozenset({4390})

SELECT_SQL = """
SELECT t.id AS task_id, t.project_id, t.shot_id, t.shotID AS task_shot_code,
       t.seqID AS old_seq, t.updated_at AS old_updated_at,
       s.id AS found_shot_id, s.project_id AS shot_project_id,
       s.seq_code AS new_seq, s.shot_code, s.is_deleted,
       (SELECT COUNT(*) FROM shots o
         WHERE o.project_id = s.project_id AND o.shot_code = s.shot_code
           AND o.id != s.id AND COALESCE(o.is_deleted, 0) = 0) AS same_code_others
FROM tasks t
LEFT JOIN shots s ON s.id = t.shot_id
WHERE t.seqID = ?
ORDER BY t.id
"""


def _skip_reason(row, exclude):
    """直さない理由。直してよければ None。"""
    if row["task_id"] in exclude:
        return "除外指定"
    if row["shot_id"] is None:
        return "shot_id が空"
    if row["found_shot_id"] is None:
        return "shot_id の指すカットが無い"
    if row["shot_project_id"] != row["project_id"]:
        return "カットが別案件"
    if row["is_deleted"]:
        return "カットが削除済み"
    if row["task_shot_code"] != row["shot_code"]:
        return "shotID がカットの shot_code と食い違う"
    if not (row["new_seq"] or "").strip():
        return "カットの seq_code が空"
    return None


def build_plan(conn, exclude):
    """(揃える行, 直さない行) を返す。読取のみ。カット側も sq01 の task は食い違いが無いので含めない。"""
    conn.row_factory = sqlite3.Row
    targets, skipped = [], []
    for r in conn.execute(SELECT_SQL, (OLD_SEQ,)):
        row = dict(r)
        reason = _skip_reason(row, exclude)
        # 除外指定でも、もう食い違っていなければ出さない
        consistent = row["found_shot_id"] is not None and row["new_seq"] == OLD_SEQ
        if reason is None:
            if not consistent:
                targets.append(row)
        elif not (consistent and row["task_shot_code"] == row["shot_code"]):
            row["reason"] = reason
            skipped.append(row)
    return targets, skipped


def write_backup(backup_dir: Path, db_path: Path, rows) -> Path:
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = backup_dir / f"pre_cmd831_scene_codes_{datetime.now():%Y%m%d_%H%M%S_%f}.json"
    keys = ("task_id", "project_id", "shot_id", "task_shot_code", "old_seq", "new_seq", "old_updated_at")
    data = {"db": str(db_path.resolve()), "tasks": [{k: r[k] for k in keys} for r in rows]}
    with open(dest, "x", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return dest


def apply_plan(db_path: Path, exclude, backup_dir: Path):
    """書込ロックを取って対象を取り直し、控えを書いてから更新する。(更新件数, 控えのパス or None)"""
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=30.0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            targets, _ = build_plan(conn, exclude)
            if not targets:
                conn.execute("ROLLBACK")
                return 0, None
            backup = write_backup(backup_dir, db_path, targets)
            # updated_at も進める(差分取得する側が変更を拾えるように)。形式は SQLAlchemy の保存形と同じ。
            now = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M:%S.%f")
            changed = 0
            for r in targets:
                changed += conn.execute(
                    "UPDATE tasks SET seqID = ?, updated_at = ? WHERE id = ? AND seqID = ? AND shot_id = ?",
                    (r["new_seq"], now, r["task_id"], OLD_SEQ, r["shot_id"]),
                ).rowcount
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return changed, backup


def _print_plan(targets, skipped):
    print(f"[揃える対象] {len(targets)} 件")
    for r in targets:
        note = f"  ※同番号が他の場面にも在る({r['same_code_others']}件)" if r["same_code_others"] else ""
        print(f"  task {r['task_id']:>6}  project {r['project_id']}  shot {r['shot_id']}  "
              f"{r['shot_code']}: {r['old_seq']} -> {r['new_seq']}{note}")
    print(f"[直さない] {len(skipped)} 件")
    for r in skipped:
        print(f"  task {r['task_id']:>6}  project {r['project_id']}  shot {r['shot_id']}  "
              f"shotID={r['task_shot_code']!r} カット={r['new_seq']}/{r['shot_code']}  理由: {r['reason']}")


def _parse_ids(values):
    return {int(v) for chunk in values for v in chunk.split(",") if v.strip()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="align_task_scene_codes.py",
        description="seqID が sq01 のまま残る task をカット側の場面へ揃える (cmd_831)。既定は試走。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("--db", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--exclude", nargs="+", action="extend", default=[], metavar="ID")
    ap.add_argument("--backup-dir", default=str(_BACKEND_DIR / "scratch" / "backups"))
    args = ap.parse_args(argv)

    try:
        exclude = DEFAULT_EXCLUDE | _parse_ids(args.exclude)
    except ValueError:
        ap.error("--exclude には task id(整数)を指定してください")

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[ABORT] DB が見つかりません: {db_path}")
        return 1

    ro = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        targets, skipped = build_plan(ro, exclude)
    finally:
        ro.close()
    _print_plan(targets, skipped)

    if not args.apply:
        print("\n[DRY-RUN] 何も書いていません。適用するには --apply を付けてください。")
        return 0
    if not targets:
        print("\n[APPLY] 対象 0 件。何もしません。")
        return 0

    changed, backup = apply_plan(db_path, exclude, Path(args.backup_dir))
    print(f"\n[BACKUP] {backup}")
    print(f"[APPLY] 更新 {changed} 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
