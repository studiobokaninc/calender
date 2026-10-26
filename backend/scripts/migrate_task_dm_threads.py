"""
migrate_task_dm_threads.py -- cmd_737 既存タスクを専用DMスレッドへ寄せる移行スクリプト

【用途】
  tasks.thread_id が共用スレッド/1対1符号など旧方式を指しているタスク全てに、
  タスク専用スレッド(>=10000000, task_dm_threads 対応表で管理)を持たせる。
  旧スレッドとそのメッセージは一切変更しない(DM一覧から引き続き読める)。
  本文から属するタスクが機械的に定まるメッセージだけを新スレッドへ「写す」(元は残す)。

【対象 (d1)】
  tasks.thread_id IS NOT NULL かつ、task_dm_threads に対応が無い、または
  対応の thread_id と tasks.thread_id が食い違うタスク。
  (後者を含めるのは、途中で止まった適用を再実行で拾うため)

【新スレッドの参加者 (d2)】
  元スレッドの参加者(参加者型=dm_thread_participants / 1対1符号=min,max の2名)
  ∪ 現担当者 tasks.assigned_to ∪ --add-participant の指定。いずれも users 実在者のみ。
  2人未満になる場合は uid28 を補う(既存 _auto_create_task_dm_thread と同じ規則)。
  それでも2人に満たなければそのタスクは移行せず「スキップ」として報告する。

【写すメッセージ (d3)】
  本文から task_id を拾う: [?&]task_id=(\\d+) / /retake_view/\\d+/(\\d+) / \\btask:\\s*(\\d+)
  拾えた task_id がちょうど1種で、かつ当該タスク自身である時だけ写す。
  システム文(Thread started. / Task message thread initialized.)・参照無し・他タスク参照・
  複数参照は写さず旧スレッドに残す。
  sender_id/recipient_id/body/created_at/read_at は元のまま。
  context_json = {"migrated_from": {"message_id": 元id, "thread_id": 元thread},
                  "task_id": X, "by": "cmd_737"}。冪等の鍵は migrated_from.message_id。
  read_at は元の値をそのまま写す(偽の未読洪水も見落としも作らぬ)。
  各新スレッドに初期メッセージ「Task message thread initialized.」を1通(既読)入れる
  (無いと /me/dm/threads の一覧に出ぬため)。
  webhook(dm_thread.new_message)は飛ばさない(直に INSERT する=通知洪水の防止)。

【触らぬ物】
  旧スレッドの direct_messages / dm_thread_participants は UPDATE/DELETE しない。
  表・列の追加は無い(db_auto_migrate も alembic も不要)。

【★運用上の注意 (R5)】
  --apply の間は BE(バックエンド)を止めて流すこと。適用中に新しい書込みが入るのを防ぎ、
  バックアップの時点を確定させるため。止められぬ場合、バックアップ後に入った書込みは
  戻す時に失われる。

【引数】
  --db PATH               対象 SQLite ファイル(必須。暗黙に本番を掴まぬ)
  --apply                 実際に書く(既定は乾式=読取専用接続で計画を表示するだけ)
  --add-participant T:U   タスク T の新スレッドへ uid U を加える(繰返し可。例: 3672:29)
  --backup-dir DIR        バックアップ先(既定 backend/backups/)
  --csv PATH              乾式の一覧を CSV へ書き出す

【殿の手順(短縮版)】
  1) BE を止める
  2) 乾式: python scripts/migrate_task_dm_threads.py --db app/project_management.db \\
           --add-participant 3672:29 --csv backups/cmd737_plan.csv
  3) 適用: 上の命令に --apply を付ける(自動で backups/pre_cmd737_*.db を取ってから書く)
  4) もう一度乾式 → 「対象タスク 0 / 写し残り 0」を確認
  5) BE を起動(735d のコード反映のため再起動は要る)
  戻す時: BE を止め、backups/pre_cmd737_*.db を project_management.db へ戻す
          (-wal と -shm は消してから)。
"""

import argparse
import csv
import json
import re
import sqlite3
import sys
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

_BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from sqlalchemy import create_engine, inspect, text  # noqa: E402
from sqlalchemy.orm import Session, sessionmaker  # noqa: E402

from app import models  # noqa: E402
from app.crud.tasks import _resolve_task_dm_thread_id  # noqa: E402
from app.timezone import now_jst_naive  # noqa: E402

INIT_BODY = "Task message thread initialized."
SYSTEM_BODIES = {"Thread started.", INIT_BODY}
FALLBACK_UID = 28
MIGRATED_BY = "cmd_737"

TASK_REF_PATTERNS = [
    re.compile(r"[?&]task_id=(\d+)"),
    re.compile(r"/retake_view/\d+/(\d+)"),
    re.compile(r"\btask:\s*(\d+)"),
]


@dataclass
class TaskPlan:
    task_id: int
    old_thread_id: int
    mapped_thread_id: Optional[int]          # 対応表に既にある新スレッド(途中再開時)
    participants: List[int] = field(default_factory=list)
    added_participants: List[int] = field(default_factory=list)  # 現担当者/--add-participant/uid28 由来
    filled_fallback: bool = False
    copy_total: int = 0                      # 写す条件に合うメッセージ数
    copy_msg_ids: List[int] = field(default_factory=list)  # うち未コピー(今回写す)
    skip_reason: Optional[str] = None


@dataclass
class Plan:
    tasks: List[TaskPlan] = field(default_factory=list)
    ignored_extra: List[str] = field(default_factory=list)

    @property
    def active(self) -> List[TaskPlan]:
        return [t for t in self.tasks if t.skip_reason is None]

    @property
    def skipped(self) -> List[TaskPlan]:
        return [t for t in self.tasks if t.skip_reason is not None]

    @property
    def pending_copies(self) -> int:
        return sum(len(t.copy_msg_ids) for t in self.active)


def extract_task_ids(body: str) -> set:
    found = set()
    for pat in TASK_REF_PATTERNS:
        for m in pat.finditer(body or ""):
            found.add(int(m.group(1)))
    return found


def _old_thread_participants(db: Session, thread_id: int) -> List[int]:
    if thread_id >= 10000000:
        return [r[0] for r in db.query(models.DmThreadParticipant.user_id)
                .filter(models.DmThreadParticipant.thread_id == thread_id).all()]
    p1, p2 = thread_id // 10000, thread_id % 10000
    return [p for p in (p1, p2) if p > 0]


def build_plan(db: Session, extra: Optional[Dict[int, List[int]]] = None) -> Plan:
    """読取専用。対象タスクごとの新スレッド・参加者・写すメッセージを計画する。"""
    extra = extra or {}
    plan = Plan()
    existing_users = {r[0] for r in db.query(models.User.id).all()}
    mapping = {r.task_id: r.thread_id for r in db.query(models.TaskDmThread).all()}

    for task_id, uids in sorted(extra.items()):
        for uid in uids:
            if uid not in existing_users:
                plan.ignored_extra.append(f"{task_id}:{uid}(users に実在せぬため無視)")

    tasks = db.query(models.Task).filter(models.Task.thread_id.isnot(None)).order_by(models.Task.id).all()
    for t in tasks:
        mapped = mapping.get(t.id)
        if mapped is not None and mapped == t.thread_id:
            continue  # 既に専用スレッドを指している

        old_tid = t.thread_id
        parts = [u for u in _old_thread_participants(db, old_tid) if u in existing_users]
        added: List[int] = []
        wanted_extra = []
        if t.assigned_to:
            wanted_extra.append(t.assigned_to)
        wanted_extra.extend(extra.get(t.id, []))
        for u in wanted_extra:
            if u in existing_users and u not in parts:
                parts.append(u)
                added.append(u)
        parts = sorted(set(parts))
        filled = False
        skip = None
        if len(parts) < 2:
            if FALLBACK_UID not in parts and FALLBACK_UID in existing_users:
                parts = sorted(parts + [FALLBACK_UID])
                added.append(FALLBACK_UID)
                filled = True
            if len(parts) < 2:
                skip = "参加者が2人未満(uid28 でも補えず)"

        # 写すメッセージ
        copy_ids: List[int] = []
        total = 0
        if skip is None:
            done_keys = set()
            if mapped is not None:
                rows = db.execute(
                    text("SELECT json_extract(context_json, '$.migrated_from.message_id') "
                         "FROM direct_messages WHERE thread_id = :tid "
                         "AND context_json IS NOT NULL"),
                    {"tid": mapped},
                ).fetchall()
                done_keys = {r[0] for r in rows if r[0] is not None}
            msgs = db.query(models.DirectMessage).filter(models.DirectMessage.thread_id == old_tid)\
                .order_by(models.DirectMessage.created_at.asc(), models.DirectMessage.id.asc()).all()
            for m in msgs:
                if m.body in SYSTEM_BODIES:
                    continue
                if extract_task_ids(m.body) != {t.id}:
                    continue
                total += 1
                if m.id not in done_keys:
                    copy_ids.append(m.id)

        plan.tasks.append(TaskPlan(
            task_id=t.id, old_thread_id=old_tid, mapped_thread_id=mapped,
            participants=parts, added_participants=sorted(set(added)),
            filled_fallback=filled, copy_total=total, copy_msg_ids=copy_ids,
            skip_reason=skip,
        ))
    return plan


def apply_plan(db: Session, plan: Plan) -> Dict[str, int]:
    """タスクごとに commit しながら適用する。冪等(二度流しても増えぬ)。webhook は飛ばさぬ。"""
    stats = Counter()
    for tp in plan.active:
        new_tid = _resolve_task_dm_thread_id(db, tp.participants, tp.task_id)
        if tp.mapped_thread_id is None:
            stats["threads_created"] += 1

        have = {r[0] for r in db.query(models.DmThreadParticipant.user_id)
                .filter(models.DmThreadParticipant.thread_id == new_tid).all()}
        now = now_jst_naive()
        for uid in tp.participants:
            if uid not in have:
                db.add(models.DmThreadParticipant(thread_id=new_tid, user_id=uid, created_at=now))
                stats["participants_added"] += 1

        msgs = []
        if tp.copy_msg_ids:
            msgs = db.query(models.DirectMessage).filter(models.DirectMessage.id.in_(tp.copy_msg_ids))\
                .order_by(models.DirectMessage.created_at.asc(), models.DirectMessage.id.asc()).all()

        has_init = db.query(models.DirectMessage).filter(
            models.DirectMessage.thread_id == new_tid,
            models.DirectMessage.body == INIT_BODY).first() is not None
        if not has_init:
            sender = FALLBACK_UID if FALLBACK_UID in tp.participants else tp.participants[0]
            recipient = next(p for p in tp.participants if p != sender)
            first = msgs[0].created_at if msgs else None
            init_at = (first - timedelta(seconds=1)) if first else now
            db.add(models.DirectMessage(
                thread_id=new_tid, sender_id=sender, recipient_id=recipient,
                body=INIT_BODY, created_at=init_at, read_at=now))
            stats["initial_messages"] += 1

        for m in msgs:
            db.add(models.DirectMessage(
                thread_id=new_tid, sender_id=m.sender_id, recipient_id=m.recipient_id,
                body=m.body, created_at=m.created_at, read_at=m.read_at,
                context_json={"migrated_from": {"message_id": m.id, "thread_id": m.thread_id},
                              "task_id": tp.task_id, "by": MIGRATED_BY}))
            stats["messages_copied"] += 1

        db.execute(text("UPDATE tasks SET thread_id = :new WHERE id = :tid"),
                   {"new": new_tid, "tid": tp.task_id})
        db.commit()
        stats["tasks_migrated"] += 1
    return dict(stats)


def check_prerequisites(db: Session) -> List[str]:
    """不足があれば説明文のリストを返す(空=OK)。"""
    insp = inspect(db.get_bind())
    problems = []
    for tbl in ("tasks", "users", "direct_messages", "task_dm_threads", "dm_thread_participants"):
        if not insp.has_table(tbl):
            problems.append(f"表 {tbl} が無い")
    if not problems:
        cols = {c["name"] for c in insp.get_columns("direct_messages")}
        if "context_json" not in cols:
            problems.append("direct_messages.context_json 列が無い")
    return problems


def backup_db(db_path, backup_dir) -> Path:
    """sqlite3 Connection.backup() でバックアップし、integrity_check が ok でなければ例外。"""
    db_path = Path(db_path)
    backup_dir = Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"pre_cmd737_{stamp}_{db_path.name}"
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    chk = sqlite3.connect(str(dest))
    try:
        result = chk.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        chk.close()
    if result != "ok":
        raise RuntimeError(f"バックアップの integrity_check が ok でない: {result} ({dest})")
    return dest


def _ro_session(db_path: Path) -> Session:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    engine = create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    return sessionmaker(bind=engine)()


def _rw_session(db_path: Path) -> Session:
    engine = create_engine(f"sqlite:///{db_path.resolve().as_posix()}")
    return sessionmaker(bind=engine)()


def print_plan(plan: Plan, out=None) -> None:
    out = out or sys.stdout
    p = lambda s="": print(s, file=out)
    p("=" * 72)
    p("[計画] タスクごとの新スレッド")
    p("=" * 72)
    for t in plan.tasks:
        if t.skip_reason:
            p(f"  task {t.task_id:>5} 元{t.old_thread_id}  ★スキップ: {t.skip_reason}")
            continue
        new = f"既存{t.mapped_thread_id}" if t.mapped_thread_id else "新規採番"
        extra = f" 追加={t.added_participants}" if t.added_participants else ""
        fb = " (uid28補完)" if t.filled_fallback else ""
        p(f"  task {t.task_id:>5} 元{t.old_thread_id} -> {new} 参加者={t.participants}{extra}{fb}"
          f" 写す={len(t.copy_msg_ids)}通 {t.copy_msg_ids}")
    p()
    by_old = Counter(t.old_thread_id for t in plan.active)
    p("[元スレッド別の内訳] (元スレッド: タスク数 / 写す通数)")
    for old, n in sorted(by_old.items(), key=lambda kv: (-kv[1], kv[0])):
        copies = sum(len(t.copy_msg_ids) for t in plan.active if t.old_thread_id == old)
        p(f"  {old}: {n}タスク / {copies}通")
    p()
    p(f"[合計] 対象タスク {len(plan.active)} / 元スレッド {len(by_old)}本 / 写す通数 {plan.pending_copies}"
      f" / uid28補完 {sum(1 for t in plan.active if t.filled_fallback)}"
      f" / スキップ {len(plan.skipped)}")
    for s in plan.ignored_extra:
        p(f"  ★--add-participant 無視: {s}")


def write_csv(plan: Plan, path) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["task_id", "old_thread_id", "mapped_thread_id", "participants",
                    "added_participants", "filled_uid28", "copy_count", "copy_msg_ids", "skip_reason"])
        for t in plan.tasks:
            w.writerow([t.task_id, t.old_thread_id, t.mapped_thread_id or "",
                        " ".join(map(str, t.participants)), " ".join(map(str, t.added_participants)),
                        int(t.filled_fallback), len(t.copy_msg_ids),
                        " ".join(map(str, t.copy_msg_ids)), t.skip_reason or ""])


def parse_add_participant(spec: str):
    try:
        task_s, uid_s = spec.split(":", 1)
        return int(task_s), int(uid_s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"--add-participant は TASK:UID 形式(例: 3672:29): {spec!r}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="migrate_task_dm_threads.py",
        description="既存タスクを専用DMスレッドへ寄せる (cmd_737)。既定は乾式。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument("--db", required=True, help="対象 SQLite ファイル")
    parser.add_argument("--apply", action="store_true", help="実際に書く (既定は乾式)")
    parser.add_argument("--add-participant", action="append", default=[], type=parse_add_participant,
                        metavar="TASK:UID", help="タスクの新スレッドへ参加者を加える (繰返し可)")
    parser.add_argument("--backup-dir", default=str(_BACKEND_DIR / "backups"))
    parser.add_argument("--csv", default=None, help="計画の一覧を CSV へ書き出す")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"[ABORT] DB が見つかりません: {db_path}")
        return 1
    extra: Dict[int, List[int]] = {}
    for tid, uid in args.add_participant:
        extra.setdefault(tid, []).append(uid)

    ro = _ro_session(db_path)
    try:
        problems = check_prerequisites(ro)
        if problems:
            print("[ABORT] 前提を満たさない: " + " / ".join(problems))
            return 1
        plan = build_plan(ro, extra)
    finally:
        ro.close()

    print_plan(plan)
    if args.csv:
        write_csv(plan, args.csv)
        print(f"[CSV] {args.csv}")

    if not args.apply:
        print("\n[DRY-RUN] 何も書いていません。適用するには --apply を付けてください。")
        return 0

    print("\n[注意] --apply 中は BE を止めておくこと。")
    backup = backup_db(db_path, args.backup_dir)
    print(f"[BACKUP] {backup} (integrity_check ok)")

    rw = _rw_session(db_path)
    try:
        plan = build_plan(rw, extra)
        stats = apply_plan(rw, plan)
        print(f"[APPLY] {stats}")
        after = build_plan(rw, extra)
    finally:
        rw.close()
    print(f"[再計画] 対象タスク {len(after.active)} / 写し残り {after.pending_copies}"
          f" / スキップ {len(after.skipped)}")
    return 0 if not after.active and after.pending_copies == 0 else 2


if __name__ == "__main__":
    sys.exit(main())
