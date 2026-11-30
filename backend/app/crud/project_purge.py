"""プロジェクトの完全削除（廃棄）。

プロジェクトにぶら下がるデータを関連テーブルまで含めて DB から消す。
SQLite の PRAGMA foreign_keys は有効化していないため、DB 側の ON DELETE CASCADE には頼らず、
すべて明示的に削除する。モデルを持たない旧テーブル（trouble_events, tasks_backup 等）も扱うため
生 SQL で書き、存在しないテーブルは読み飛ばす。

削除対象（プロジェクト P について）:
  tasks / events / meetings / shots / notes / knowledge_items / decisions / troubles / notifications
  と、それらに紐づく履歴・同期行・リテイク・アセット・配信・タスク専用DMスレッド等。
他プロジェクトのデータが P のタスク・ショット・イベント・議事録を参照している場合は、
その参照列だけ NULL にして行は残す。

ファイル（議事録音声・資料ファイル）と RAG インデックスはこのモジュールでは消さない。
purge_project() が返す audio_files / knowledge_items を使って呼び出し側で後始末する。
"""
import logging
from typing import Dict, Iterable, List, Optional

from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from .. import models

logger = logging.getLogger(__name__)

# 廃棄できるのは終了したプロジェクトだけ（誤操作防止）
PURGEABLE_STATUSES = (models.ProjectStatus.COMPLETED, models.ProjectStatus.CANCELLED)

# タスク専用DMスレッドの採番下限（crud/tasks.py _resolve_task_dm_thread_id と同じ）。
# これ未満の thread_id は個人間DMなので消さない。
TASK_DM_THREAD_MIN_ID = 10000000

_CHUNK = 500


def is_purgeable(project: models.Project) -> bool:
    return project is not None and project.status in PURGEABLE_STATUSES


class _Ctx:
    def __init__(self, db: Session):
        self.db = db
        self._tables: Optional[set] = None
        self._cols: Dict[str, set] = {}

    def has_table(self, table: str) -> bool:
        if self._tables is None:
            rows = self.db.execute(text("SELECT name FROM sqlite_master WHERE type='table'")).fetchall()
            self._tables = {r[0] for r in rows}
        return table in self._tables

    def has_column(self, table: str, column: str) -> bool:
        if not self.has_table(table):
            return False
        if table not in self._cols:
            rows = self.db.execute(text(f'PRAGMA table_info("{table}")')).fetchall()
            self._cols[table] = {r[1] for r in rows}
        return column in self._cols[table]

    def ids(self, table: str, column: str, values: Iterable[int], select: str = "id") -> List[int]:
        """table から column IN values の行の select 列を集める。"""
        vals = list(dict.fromkeys(v for v in values if v is not None))
        if not vals or not self.has_column(table, column) or not self.has_column(table, select):
            return []
        out: List[int] = []
        stmt = text(f'SELECT "{select}" FROM "{table}" WHERE "{column}" IN :vals').bindparams(
            bindparam("vals", expanding=True))
        for i in range(0, len(vals), _CHUNK):
            out.extend(r[0] for r in self.db.execute(stmt, {"vals": vals[i:i + _CHUNK]}).fetchall())
        return list(dict.fromkeys(x for x in out if x is not None))

    def count(self, table: str, column: str, values: Iterable[int]) -> int:
        vals = list(dict.fromkeys(v for v in values if v is not None))
        if not vals or not self.has_column(table, column):
            return 0
        stmt = text(f'SELECT COUNT(*) FROM "{table}" WHERE "{column}" IN :vals').bindparams(
            bindparam("vals", expanding=True))
        return sum(self.db.execute(stmt, {"vals": vals[i:i + _CHUNK]}).scalar() or 0
                   for i in range(0, len(vals), _CHUNK))

    def delete(self, table: str, column: str, values: Iterable[int]) -> int:
        vals = list(dict.fromkeys(v for v in values if v is not None))
        if not vals or not self.has_column(table, column):
            return 0
        stmt = text(f'DELETE FROM "{table}" WHERE "{column}" IN :vals').bindparams(
            bindparam("vals", expanding=True))
        n = 0
        for i in range(0, len(vals), _CHUNK):
            n += self.db.execute(stmt, {"vals": vals[i:i + _CHUNK]}).rowcount or 0
        return n

    def nullify(self, table: str, column: str, values: Iterable[int]) -> int:
        vals = list(dict.fromkeys(v for v in values if v is not None))
        if not vals or not self.has_column(table, column):
            return 0
        stmt = text(f'UPDATE "{table}" SET "{column}" = NULL WHERE "{column}" IN :vals').bindparams(
            bindparam("vals", expanding=True))
        n = 0
        for i in range(0, len(vals), _CHUNK):
            n += self.db.execute(stmt, {"vals": vals[i:i + _CHUNK]}).rowcount or 0
        return n


def _scope(ctx: _Ctx, project_id: int) -> Dict[str, List[int]]:
    """プロジェクト P に属する（＝一緒に消す）行の ID を集める。"""
    p = [project_id]
    task_ids = ctx.ids("tasks", "project_id", p)
    shot_ids = ctx.ids("shots", "project_id", p)
    event_ids = ctx.ids("events", "project_id", p)
    meeting_ids = ctx.ids("meetings", "project_id", p)
    knowledge_ids = ctx.ids("knowledge_items", "project_id", p)
    retake_ids = ctx.ids("retakes", "shot_id", shot_ids)
    trouble_ids = list(dict.fromkeys(ctx.ids("troubles", "project_id", p) + ctx.ids("troubles", "shot_id", shot_ids)))
    thread_ids = list(dict.fromkeys(ctx.ids("threads", "task_id", task_ids) + ctx.ids("threads", "shot_id", shot_ids)))
    task_dm_thread_ids = [t for t in ctx.ids("task_dm_threads", "task_id", task_ids, select="thread_id")
                          if t >= TASK_DM_THREAD_MIN_ID]
    return {
        "tasks": task_ids,
        "shots": shot_ids,
        "events": event_ids,
        "meetings": meeting_ids,
        "knowledge_items": knowledge_ids,
        "retakes": retake_ids,
        "troubles": trouble_ids,
        "threads": thread_ids,
        "task_dm_threads": task_dm_thread_ids,
    }


def count_project_dependents(db: Session, project_id: int) -> Dict[str, int]:
    """廃棄前の確認用に、主なデータの件数を返す（読み取りのみ）。"""
    ctx = _Ctx(db)
    s = _scope(ctx, project_id)
    p = [project_id]
    return {
        "tasks": len(s["tasks"]),
        "events": len(s["events"]),
        "meetings": len(s["meetings"]),
        "shots": len(s["shots"]),
        "decisions": len(set(ctx.ids("decisions", "project_id", p) + ctx.ids("decisions", "meeting_id", s["meetings"]))),
        "notes": ctx.count("notes", "project_id", p),
        "knowledge_items": len(s["knowledge_items"]),
        "troubles": len(s["troubles"]),
        "task_dm_messages": ctx.count("direct_messages", "thread_id", s["task_dm_threads"]),
    }


def purge_project(db: Session, project_id: int) -> Optional[Dict]:
    """プロジェクトを関連データごと削除して commit する。

    戻り値: 見つからなければ None。成功時は
      {"deleted": {テーブル名: 件数}, "audio_files": [(uuid, audio_url)], "knowledge_items": [(id, file_path)]}
    失敗時はロールバックして例外を送出する。
    """
    project = db.query(models.Project).filter(models.Project.id == project_id).first()
    if not project:
        return None

    ctx = _Ctx(db)
    try:
        s = _scope(ctx, project_id)
        p = [project_id]
        T, S, E, M = s["tasks"], s["shots"], s["events"], s["meetings"]
        K, R, TR, TH, DM = s["knowledge_items"], s["retakes"], s["troubles"], s["threads"], s["task_dm_threads"]

        # 後始末（ファイル・RAG）用の情報は削除前に控える
        audio_files = []
        if M:
            for m in db.query(models.Meeting.uuid, models.Meeting.audio_url).filter(models.Meeting.id.in_(M)).all():
                if m.audio_url or m.uuid:
                    audio_files.append((m.uuid, m.audio_url))
        knowledge_items = []
        if K:
            knowledge_items = [(k.id, k.file_path) for k in
                               db.query(models.KnowledgeItem.id, models.KnowledgeItem.file_path)
                               .filter(models.KnowledgeItem.id.in_(K)).all()]

        d: Dict[str, int] = {}

        def rm(table: str, column: str, values) -> None:
            n = ctx.delete(table, column, values)
            if n:
                d[table] = d.get(table, 0) + n

        # --- 他プロジェクトの行から P への参照を外す（行自体は残す） ---
        ctx.nullify("tasks", "shot_id", S)            # 他プロジェクトのタスクが P のショットを指している場合
        ctx.nullify("events", "minutes_id", M)        # 他プロジェクトの予定が P の議事録を指している場合
        ctx.nullify("meetings", "event_id", E)        # 他プロジェクトの議事録が P の予定を指している場合
        for col, vals in (("task_id", T), ("shot_id", S)):
            ctx.nullify("decisions", col, vals)
        for col, vals in (("related_task_id", T), ("related_shot_id", S)):
            ctx.nullify("troubles", col, vals)

        # --- タスク配下 ---
        rm("task_status_history", "task_id", T)
        rm("task_due_date_history", "task_id", T)
        rm("task_google_sync", "task_id", T)
        rm("deliveries", "task_id", T)
        rm("meeting_tasks", "task_id", T)
        rm("change_requests", "task_id", T)
        rm("assets", "task_id", T)
        rm("reference_materials", "task_id", T)
        rm("notifications", "related_task_id", T)
        # タスク専用DMスレッド（個人間DMは thread_id < TASK_DM_THREAD_MIN_ID なので対象外）
        rm("direct_messages", "thread_id", DM)
        rm("dm_thread_participants", "thread_id", DM)
        rm("task_dm_threads", "task_id", T)
        # 旧スレッド機能（現在は未使用だがテーブルは残っている）
        rm("thread_messages", "thread_id", TH)
        rm("threads", "id", TH)

        # --- ショット配下 ---
        rm("retake_timecodes", "retake_id", R)
        rm("retakes", "id", R)
        rm("change_requests", "shot_id", S)
        rm("user_messages", "shot_id", S)
        rm("assets", "shot_id", S)
        rm("reference_materials", "shot_id", S)
        rm("notifications", "related_shot_id", S)

        # --- トラブル ---
        rm("trouble_events", "trouble_id", TR)
        rm("troubles", "id", TR)

        # --- 議事録・決定事項 ---
        rm("meeting_tasks", "meeting_id", M)
        rm("decisions", "meeting_id", M)
        rm("decisions", "project_id", p)
        rm("meetings", "id", M)

        # --- 予定 ---
        rm("event_google_sync", "event_id", E)
        rm("events", "id", E)

        # --- 資料 ---
        rm("knowledge_tags", "knowledge_item_id", K)
        rm("knowledge_items", "id", K)

        # --- プロジェクト直下 ---
        rm("notifications", "project_id", p)
        rm("notes", "project_id", p)
        rm("tasks", "id", T)
        rm("tasks_backup", "project_id", p)
        rm("tasks_new", "project_id", p)
        rm("shots", "id", S)
        rm("project_google_sync", "project_id", p)
        rm("project_column_settings", "project_id", p)
        rm("score_user_roles", "project_id", p)
        rm("projects", "id", p)

        db.commit()
        db.expire_all()  # 生SQLで消した行がセッションに古いまま残らないように
        return {"deleted": d, "audio_files": audio_files, "knowledge_items": knowledge_items}
    except Exception:
        db.rollback()
        logger.exception("Error purging project %d", project_id)
        raise
