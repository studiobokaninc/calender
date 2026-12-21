"""cmd_817 ⑥: 案件ごとの時系列(読取専用・DB に書かぬ・新表なし)。

今ある表を時刻順に束ねるだけ(写しを持たぬ=真実源は各表のまま)。載る物と載らぬ物は TIMELINE_TYPES / NOT_IN_TIMELINE を参照。
並びは (at, type, id) の複合鍵で全順序: 同刻でも安定し、cursor はこの鍵(不透明な文字列)。
"""
import base64
import binascii
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from . import models

# 各源の一行説明(type → 出所)
TIMELINE_TYPES: Dict[str, str] = {
    "task_created": "tasks.created_at(task が案件に入った時)",
    "task_status": "task_status_history(状態の変更・誰が・経路)",
    "task_due_change": "task_due_date_history(期日の変更 旧→新)",
    "task_assignee_change": "task_assignee_history(cmd_820: 担当の変更 旧→新・id のみ。履歴は表ができて以後の変更のみ=それ以前は task_created の担当の一点)",
    "meeting": "meetings.date(議事録・案件の欄あり)",
    "decision": "decisions.date(決定事項。案件は project_id→無ければ会議・task・shot の順で補う)",
    "retake_created": "retakes.created_at(shot 経由で案件へ)",
    "retake_acknowledged": "retakes.acknowledged_at(作業側の受領)",
    "retake_closed": "retakes.closed_at(閉じた時・理由 ap/successor/client_ap/manual)",
    "consensus": "consensus_record_history(合意の打診・返事・承認・確定・直し。記録に案件の欄がある物)",
    "asset": "assets.created_at(版の登録・shot 経由)",
    "delivery": "deliveries.created_at(納品・task 経由)",
    "change_request": "change_requests.created_at(期限延長等の依頼・shot/task 経由)",
    "trouble": "troubles.created_at(トラブル・shot 経由)",
    "note": "notes.created_at(案件のノート。題のみ・本文は載せぬ)",
    "project_post": "project_posts.created_at(cmd_818: 案件単位の人の投稿・shot に紐付かぬ FB。閲覧は合意記録と同じ絞り・題=本文の先頭120字)",
    "task_dm": "direct_messages(cmd_818 ④: task 専用 DM スレッドの発言。旗 TIMELINE_TASK_DM=1 の時のみ・既定 off。見えるのは当該スレッドの当事者のみ・task の印つき)",
    "event": "events.start_time(予定。既定では未来の予定は除く=include_future)",
}

# 載らぬ物: 理由と、足すなら何が要るか
NOT_IN_TIMELINE: List[Dict[str, str]] = [
    {"what": "task の DM スレッドの発言(DirectMessage / TaskDmThread)", "why": "私的な会話ゆえ既定では載せぬ(旗 TIMELINE_TASK_DM=1 で type=task_dm として載る・見えるのは当該スレッドの当事者のみ・切り替え時刻 TIMELINE_TASK_DM_SINCE 以降のみ)",
     "to_add": "旗を立てる裁定(殿・陣をまたぐ)。過去分は TIMELINE_TASK_DM_SINCE を空にして全期間にもできる"},
    {"what": "shot 単位のチャット(UserMessage)", "why": "shot 止まりで案件へは shot 経由。channel_id のみの発言は案件に届かぬ。本文の取り扱いが未裁定",
     "to_add": "channel と案件の対応、本文を載せるかの裁定"},
    {"what": "Score 側の作業・Casper の承認カード・朝のまとめ", "why": "Calendar の外(他陣の記録)", "to_add": "先方が Calendar の受け口(リテイク・合意記録等)へ書く"},
    {"what": "X ドライブの FB 表", "why": "Calendar の外。リテイクの受け口へ入れれば載る(ONP はリテイク 0 件の報)", "to_add": "FB 表→リテイク受け口(source=client_fb)への取り込み"},
    {"what": "口頭・Discord 上の判断(誰にも記録されぬ事)", "why": "どの表にも書かれていない", "to_add": "人が書くスレッド(置き場の裁定待ち)。合意記録の source_ref に発言 id を残す口は既にある"},
    {"what": "状態履歴の欠け(履歴の行が無い task)", "why": "履歴は状態変更の時に刻まれる。無い task は task_created の一点のみ(先の 42% は未完了 task での数・案件別は未算)", "to_add": "履歴の遡及補完は不可(事実が無い)。今後の欠けは書き込み側の確認"},
    {"what": "案件・task の説明文や項目の編集履歴", "why": "更新の履歴表が無い(updated_at のみ)", "to_add": "変更履歴表(新表・db_auto_migrate)"},
    {"what": "担当(assigned_to)の変更履歴(履歴表ができる前の分)", "why": "履歴は task_assignee_history の最初の行の時刻より後のみ(それ以前は task_created の担当の一点・遡及は不可=事実が無い)。以後の変更は type=task_assignee_change で載る",
     "to_add": "(解消済・以前の分は補えぬ)。最初の履歴の時刻は legend=true の assignee_history_since"},
    {"what": "案件のフェーズ(phase)・状態の変更履歴", "why": "projects は現在値のみ", "to_add": "案件の変更履歴表"},
    {"what": "監査ログ(audit_logs)・通知(notifications)", "why": "操作の副産物で件数が多く、案件の欄が無い/導出物。時系列の主役でない", "to_add": "案件別に絞れる欄と、載せる level の裁定"},
    {"what": "会議の本文(文字起こし・要点)", "why": "容量が大きく本文は載せぬ(題・日付・状態のみ)", "to_add": "別の読取口(既存 /meetings/{id})で引く"},
    {"what": "リテイクの状態の中間遷移(open→in_progress 等)", "why": "リテイクは現在状態と created/ack/closed の時刻のみで遷移履歴表が無い", "to_add": "リテイク状態履歴表"},
]

_CLIP_TITLE, _CLIP_SUMMARY = 120, 240
MAX_SCAN = 20000   # 源ごとの走査の上限(超えたら truncated_sources に名を出す)


STRICT_FB_TITLE = "(題なし・先方FB)"


def post_title_mode() -> str:
    """旗 PROJECT_POST_TITLE_FIELD: 未設定/off=今の挙動(題=本文の先頭)・on=題の欄があれば題・strict=題が無い先方FBは固定語(本文先頭を晒さぬ)。"""
    import os
    v = os.getenv("PROJECT_POST_TITLE_FIELD", "").strip().lower()
    return v if v in ("on", "strict") else "off"


def post_item_title(p) -> Optional[str]:
    mode = post_title_mode()
    if mode == "off":
        return p.body
    if p.title:
        return p.title
    if mode == "strict" and (p.source == "client_fb"):
        return STRICT_FB_TITLE
    return p.body


def task_dm_enabled() -> bool:
    """旗 TIMELINE_TASK_DM(既定 off)。"""
    import os
    return os.getenv("TIMELINE_TASK_DM", "").strip().lower() in ("1", "true", "on", "yes")


def task_dm_since() -> Optional[datetime]:
    """切り替え時刻 TIMELINE_TASK_DM_SINCE(ISO8601・空=全期間)。不正値は全期間でなく安全側(何も載せぬ)へ倒すため例外にせず遠い未来を返す。"""
    import os
    raw = os.getenv("TIMELINE_TASK_DM_SINCE", "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw).replace(tzinfo=None)
    except ValueError:
        return datetime(9999, 12, 31)


def task_dm_wide_view_enabled() -> bool:
    """旗 TIMELINE_TASK_DM_WIDE_VIEW(既定 off)。on の時のみ admin と当該案件の PM 以上にも task DM の行が見える(TIMELINE_TASK_DM が on の時に限る)。"""
    import os
    return os.getenv("TIMELINE_TASK_DM_WIDE_VIEW", "").strip().lower() in ("1", "true", "on", "yes")


def task_dm_clause(viewer, db=None, project_id=None):
    """DM の閲覧の絞り。既定は当事者のみ(admin でも当事者でなければ見えぬ)。1:1 は sender/recipient、3人以上は dm_thread_participants。
    旗 TIMELINE_TASK_DM_WIDE_VIEW が on で、見る人が admin または『この案件』の PM 以上なら絞らぬ(true・対象 task は呼び手が案件で限る)。他案件の PM は広げぬ。"""
    from sqlalchemy import select, true
    if db is not None and project_id is not None and task_dm_wide_view_enabled():
        if getattr(viewer, "role", None) == "admin":
            return true()
        from .routers.consensus import _is_pm_or_above   # 既存の役職判定(score_user_roles・案件PM判定)に揃える
        if _is_pm_or_above(db, viewer.id, project_id):
            return true()
    D, P = models.DirectMessage, models.DmThreadParticipant
    return or_(D.sender_id == viewer.id, D.recipient_id == viewer.id,
               D.thread_id.in_(select(P.thread_id).where(P.user_id == viewer.id)))


def _clip(s: Any, n: int) -> Optional[str]:
    if s is None:
        return None
    s = str(s).replace("\n", " ").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _val(x: Any) -> Any:
    return x.value if hasattr(x, "value") else x


# ---- cursor(複合鍵 at|type|id) ----
def encode_cursor(key: Tuple[str, str, int]) -> str:
    return base64.urlsafe_b64encode(("v1|%s|%s|%d" % key).encode("utf-8")).decode("ascii")


def decode_cursor(cursor: str) -> Tuple[str, str, int]:
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        v, at, typ, i = raw.split("|")
        if v != "v1":
            raise ValueError
        if at != "":   # 空=時刻不明の行(include_undated)の位置。最も古い側
            datetime.fromisoformat(at)
        return at, typ, int(i)
    except (ValueError, UnicodeError, binascii.Error):
        raise HTTPException(status_code=400, detail="cursor が不正です。next_cursor の値をそのまま指定してください。")


def _undated_task_item(t) -> Dict[str, Any]:
    """作成時刻が空の task の task_created(include_undated 時のみ)。at=null・time_unknown=true。時刻を推して埋めぬ。"""
    return {"at": None, "type": "task_created", "source_id": t.id, "actor_user_id": None, "title": _clip(t.name, _CLIP_TITLE),
            "summary": _clip(f"状態={_val(t.status)} 担当={t.assigned_to}", _CLIP_SUMMARY), "task_id": t.id, "shot_id": t.shot_id,
            "ref": {"assigned_to": t.assigned_to}, "time_unknown": True}


def _item(at, typ, sid, *, actor=None, title=None, summary=None, task_id=None, shot_id=None, ref=None) -> Optional[Dict[str, Any]]:
    if at is None:
        return None
    return {"at": at.isoformat(timespec="microseconds"), "type": typ, "source_id": sid, "actor_user_id": actor,
            "title": _clip(title, _CLIP_TITLE), "summary": _clip(summary, _CLIP_SUMMARY),
            "task_id": task_id, "shot_id": shot_id, "ref": ref or {}}


def _rng(col, since, until, include_future, now):
    cs = [col.isnot(None)]
    if since is not None:
        cs.append(col >= since)
    if until is not None:
        cs.append(col < until)
    if not include_future:
        cs.append(col <= now)
    return cs


def collect_items(db: Session, project_id: int, types: Optional[Iterable[str]], since: Optional[datetime],
                  until: Optional[datetime], include_future: bool, now: datetime,
                  consensus_filter=None, post_filter=None, dm_filter=None, dm_since: Optional[datetime] = None,
                  include_undated: bool = False) -> Tuple[List[Dict[str, Any]], List[str]]:
    """案件の時系列の全行(未整列)と、走査上限に達した源の名を返す。読むだけ。
    consensus_filter: 合意記録の閲覧の絞り(SQL 条件)があれば渡す(CONSENSUS_VIEW_PARTIES_ONLY 等に追従)。
    post_filter: 案件単位の投稿(project_post)の閲覧の絞り(同じ仕組み・SQL 条件)。
    include_undated: True の時だけ、作成時刻が空の task を at=null の task_created として足す(since/until 指定時は足さぬ=範囲に入るか決められぬ)。
    dm_filter: task の DM(task_dm)の閲覧の絞り(SQL 条件=当事者のみ)。None=載せぬ(旗 off・識別の無い読み手)。dm_since=切り替え時刻(これ以後のみ)。"""
    # types=None のみ「全種」。空の並び(名指しが全て外された時など)は空の結果(空を全種と取り違えて合意の行を漏らさぬ)
    want = set(TIMELINE_TYPES) if types is None else set(types)
    out: List[Dict[str, Any]] = []
    trunc: List[str] = []
    M = models

    task_rows = db.query(M.Task.id, M.Task.shot_id).filter(M.Task.project_id == project_id).all()
    task_ids = [t[0] for t in task_rows]
    shot_ids = [r[0] for r in db.query(M.Shot.id).filter(M.Shot.project_id == project_id).all()]
    shot_ids_all = set(shot_ids) | {t[1] for t in task_rows if t[1]}
    shot_ids = sorted(shot_ids_all)
    task_shot = {t[0]: t[1] for t in task_rows}

    def run(name, q, fn):
        rows = q.limit(MAX_SCAN + 1).all()
        if len(rows) > MAX_SCAN:
            trunc.append(name)
            rows = rows[:MAX_SCAN]
        for r in rows:
            it = fn(r)
            if it is not None:
                out.append(it)

    def in_(col, ids):
        # SQLite の変数上限を避けて分割
        return or_(*[col.in_(ids[i:i + 500]) for i in range(0, len(ids), 500)]) if ids else None

    if "task_created" in want:
        q = db.query(M.Task).filter(M.Task.project_id == project_id, *_rng(M.Task.created_at, since, until, include_future, now))
        run("task_created", q, lambda t: _item(t.created_at, "task_created", t.id, title=t.name, summary=f"状態={_val(t.status)} 担当={t.assigned_to}",
                                                task_id=t.id, shot_id=t.shot_id, ref={"assigned_to": t.assigned_to}))
    if include_undated and "task_created" in want and since is None and until is None:
        q = db.query(M.Task).filter(M.Task.project_id == project_id, M.Task.created_at.is_(None))
        run("task_created_undated", q, _undated_task_item)
    if "task_status" in want and task_ids:
        q = db.query(M.TaskStatusHistory, M.Task.name).join(M.Task, M.Task.id == M.TaskStatusHistory.task_id).filter(
            M.Task.project_id == project_id, *_rng(M.TaskStatusHistory.changed_at, since, until, include_future, now))
        run("task_status", q, lambda r: _item(r[0].changed_at, "task_status", r[0].id, actor=r[0].changed_by, title=r[1],
                                               summary=f"状態→{_val(r[0].status)}", task_id=r[0].task_id, shot_id=task_shot.get(r[0].task_id),
                                               ref={"status": _val(r[0].status), "change_source": _val(r[0].change_source)}))
    if "task_due_change" in want and task_ids:
        q = db.query(M.TaskDueDateHistory, M.Task.name).join(M.Task, M.Task.id == M.TaskDueDateHistory.task_id).filter(
            M.Task.project_id == project_id, *_rng(M.TaskDueDateHistory.changed_at, since, until, include_future, now))
        def f(r):
            h = r[0]
            o = h.old_due_date.isoformat() if h.old_due_date else None
            n = h.new_due_date.isoformat() if h.new_due_date else None
            return _item(h.changed_at, "task_due_change", h.id, actor=h.changed_by, title=r[1], summary=f"期日 {o}→{n}",
                         task_id=h.task_id, shot_id=task_shot.get(h.task_id), ref={"old": o, "new": n, "change_source": _val(h.change_source)})
        run("task_due_change", q, f)
    if "task_assignee_change" in want and task_ids:
        A = M.TaskAssigneeHistory
        q = db.query(A, M.Task.name).join(M.Task, M.Task.id == A.task_id).filter(
            M.Task.project_id == project_id, *_rng(A.changed_at, since, until, include_future, now))
        run("task_assignee_change", q, lambda r: _item(r[0].changed_at, "task_assignee_change", r[0].id, actor=r[0].changed_by, title=r[1],
                                                        summary=f"担当 {r[0].old_assigned_to}→{r[0].new_assigned_to}", task_id=r[0].task_id,
                                                        shot_id=task_shot.get(r[0].task_id),
                                                        ref={"old": r[0].old_assigned_to, "new": r[0].new_assigned_to, "change_source": r[0].change_source, "ref": r[0].ref}))
    if "meeting" in want:
        q = db.query(M.Meeting).filter(M.Meeting.project_id == project_id, *_rng(M.Meeting.date, since, until, include_future, now))
        run("meeting", q, lambda m: _item(m.date, "meeting", m.id, title=m.title, summary=f"議事録 状態={m.status}", ref={"status": m.status, "event_id": m.event_id}))
    if "decision" in want:
        mids = [r[0] for r in db.query(M.Meeting.id).filter(M.Meeting.project_id == project_id).all()]
        conds = [M.Decision.project_id == project_id]
        for c in (in_(M.Decision.meeting_id, mids), in_(M.Decision.task_id, task_ids), in_(M.Decision.shot_id, shot_ids)):
            if c is not None:
                conds.append(c)
        q = db.query(M.Decision).filter(or_(*conds), *_rng(M.Decision.date, since, until, include_future, now))
        run("decision", q, lambda d: _item(d.date, "decision", d.id, title=d.content, task_id=d.task_id, shot_id=d.shot_id,
                                            ref={"meeting_id": d.meeting_id, "superseded": bool(d.superseded), "source": d.source, "source_ref": d.source_ref}))
    if shot_ids and want & {"retake_created", "retake_acknowledged", "retake_closed"}:
        sc = in_(M.Retake.shot_id, shot_ids)
        def rk(col, typ, who, extra):
            q = db.query(M.Retake).filter(sc, *_rng(col, since, until, include_future, now))
            def f(r):
                at = getattr(r, col.key)
                return _item(at, typ, r.id, actor=getattr(r, who) if who else None, title=r.overall_comment, summary=f"リテイク 状態={r.status} 由来={r.source}",
                             task_id=r.task_id, shot_id=r.shot_id, ref=dict({"status": r.status, "source": r.source}, **extra(r)))
            run(typ, q, f)
        if "retake_created" in want:
            rk(M.Retake.created_at, "retake_created", "created_by", lambda r: {"client_fb_ref": r.client_fb_ref})
        if "retake_acknowledged" in want:
            rk(M.Retake.acknowledged_at, "retake_acknowledged", "acknowledged_by", lambda r: {})
        if "retake_closed" in want:
            rk(M.Retake.closed_at, "retake_closed", "closed_by", lambda r: {"closed_reason": r.closed_reason})
    if "consensus" in want:
        H, R = M.ConsensusRecordHistory, M.ConsensusRecord
        q = db.query(H, R).join(R, R.id == H.record_id).filter(R.project_id == project_id, *_rng(H.changed_at, since, until, include_future, now))
        if consensus_filter is not None:
            q = q.filter(consensus_filter)
        def f(r):
            h, rec = r
            return _item(h.changed_at, "consensus", h.id, actor=h.changed_by, title=rec.subject,
                         summary=(f"{h.from_status or '(新規)'}→{h.to_status}" + (f" 条件: {h.condition_text}" if h.condition_text else "") + (f" / {h.note}" if h.note else "")),
                         task_id=rec.task_id, ref={"record_id": rec.id, "from_status": h.from_status, "to_status": h.to_status, "kind": rec.kind,
                                                   "from_user_id": rec.from_user_id, "to_user_id": rec.to_user_id, "source_ref": rec.source_ref})
        run("consensus", q, f)
    if "asset" in want and shot_ids:
        q = db.query(M.Asset).filter(in_(M.Asset.shot_id, shot_ids), *_rng(M.Asset.created_at, since, until, include_future, now))
        run("asset", q, lambda a: _item(a.created_at, "asset", a.id, actor=a.created_by, title=f"版 {a.version}", task_id=a.task_id, shot_id=a.shot_id, ref={"version": a.version}))
    if "delivery" in want and task_ids:
        q = db.query(M.Delivery).filter(in_(M.Delivery.task_id, task_ids), *_rng(M.Delivery.created_at, since, until, include_future, now))
        run("delivery", q, lambda d: _item(d.created_at, "delivery", d.id, actor=d.created_by, title=f"納品 {d.status}", summary=f"QC={d.qc_status} {d.memo or ''}",
                                            task_id=d.task_id, shot_id=task_shot.get(d.task_id), ref={"status": d.status, "qc_status": d.qc_status}))
    if "change_request" in want and (task_ids or shot_ids):
        cond = [c for c in (in_(M.ChangeRequest.task_id, task_ids), in_(M.ChangeRequest.shot_id, shot_ids)) if c is not None]
        q = db.query(M.ChangeRequest).filter(or_(*cond), *_rng(M.ChangeRequest.created_at, since, until, include_future, now))
        run("change_request", q, lambda c: _item(c.created_at, "change_request", c.id, actor=c.created_by, title=f"{c.type} {c.proposed_value or ''}", summary=c.reason,
                                                  task_id=c.task_id, shot_id=c.shot_id, ref={"status": c.status, "type": c.type}))
    if "trouble" in want and shot_ids:
        q = db.query(M.Trouble).filter(in_(M.Trouble.shot_id, shot_ids), *_rng(M.Trouble.created_at, since, until, include_future, now))
        run("trouble", q, lambda t: _item(t.created_at, "trouble", t.id, actor=t.created_by, title=f"{t.category}: {t.description}", shot_id=t.shot_id,
                                           ref={"severity": t.severity, "status": t.status}))
    if "note" in want:
        q = db.query(M.Note).filter(M.Note.project_id == project_id, *_rng(M.Note.created_at, since, until, include_future, now))
        run("note", q, lambda n: _item(n.created_at, "note", n.id, actor=n.created_by, title=n.title or "(無題のノート)"))
    if "project_post" in want:
        P = M.ProjectPost
        q = db.query(P).filter(P.project_id == project_id, *_rng(P.created_at, since, until, include_future, now))
        if post_filter is not None:
            q = q.filter(post_filter)
        run("project_post", q, lambda p: _item(p.created_at, "project_post", p.id, actor=p.posted_by, title=post_item_title(p), summary=f"種別={p.kind}" + (f" 名義={p.from_label}" if p.from_label else ""),
                                                task_id=p.task_id, shot_id=p.shot_id,
                                                ref={"kind": p.kind, "from_label": p.from_label, "parent_id": p.parent_id, "to_user_id": p.to_user_id,
                                                     "client_fb_ref": p.client_fb_ref, "source": p.source}))
    if "task_dm" in want and dm_filter is not None and task_ids:
        D, T = M.DirectMessage, M.TaskDmThread
        extra = [D.created_at >= dm_since] if dm_since is not None else []
        q = db.query(D, T.task_id).join(T, T.thread_id == D.thread_id).filter(
            in_(T.task_id, task_ids), dm_filter, *extra, *_rng(D.created_at, since, until, include_future, now))
        run("task_dm", q, lambda r: _item(r[0].created_at, "task_dm", r[0].id, actor=r[0].sender_id, title=r[0].body,
                                           summary=f"task DM thread={r[0].thread_id}", task_id=r[1], shot_id=task_shot.get(r[1]),
                                           ref={"thread_id": r[0].thread_id, "recipient_id": r[0].recipient_id}))
    if "event" in want:
        q = db.query(M.Event).filter(M.Event.project_id == project_id, *_rng(M.Event.start_time, since, until, include_future, now))
        run("event", q, lambda e: _item(e.start_time, "event", e.id, title=e.title, summary=f"予定 種別={_val(e.type)} 場所={e.location or ''}",
                                         ref={"end_time": e.end_time.isoformat() if e.end_time else None, "type": _val(e.type), "minutes_id": e.minutes_id}))
    return out, trunc


def build_timeline(items: List[Dict[str, Any]], truncated_sources: List[str], order: str, limit: int, cursor: Optional[str]) -> Dict[str, Any]:
    """整列・頁送り。順は (at, type, source_id) の全順序(order=desc が既定=新しい順)。"""
    desc = order == "desc"
    key = lambda x: (x["at"] or "", x["type"], x["source_id"])   # 時刻不明(at=null)は "" =どの時刻より古い側
    items.sort(key=key, reverse=desc)
    counts: Dict[str, int] = {}
    for x in items:
        counts[x["type"]] = counts.get(x["type"], 0) + 1
    total = len(items)
    if cursor:
        at, typ, sid = decode_cursor(cursor)
        ck = (at, typ, sid)
        items = [x for x in items if (key(x) < ck if desc else key(x) > ck)]
    page = items[:limit]
    nxt = encode_cursor(key(page[-1])) if len(items) > limit and page else None
    return {"total": total, "counts_by_type": counts, "order": order, "limit": limit, "next_cursor": nxt,
            "truncated_sources": truncated_sources, "items": page}


# ---- cmd_820 (e)/§20: fields=extended の時だけ返す新欄(導出のみ・新表なし・既定の応答は不変) ----
EXTENDED_FIELDS = {
    "origin": "{kind, place, ref}: kind=行の source(casper/client_fb/manual 等)か calendar(Calendar 自身の表)・place=型ごとの固定語・ref=出典 source_ref(自由記述)",
    "role": "声の主体: internal(社内)|external(社外=先方の声)。誰が書いたか(機械)は via_machine と別軸",
    "via_machine": "機械(Casper/MCP/システム)が書いた/動いたか",
    "has_attachment": "添付の有無(真偽のみ・パス/URL は返さぬ)",
    "version": "asset=版・meeting=version_group・他は null(投稿・決定の編集版は Calendar に無い=返せぬ)",
}
_PLACE = {"task_created": "task", "task_status": "task", "task_due_change": "task", "task_assignee_change": "task", "meeting": "minutes",
          "decision": "decision", "retake_created": "retake", "retake_acknowledged": "retake", "retake_closed": "retake", "consensus": "consensus",
          "asset": "asset", "delivery": "delivery", "change_request": "change_request", "trouble": "trouble", "note": "note",
          "project_post": "project_post", "task_dm": "task_dm", "event": "event"}
_MACHINE_SOURCES = ("mcp", "system", "casper")


def _has_json_list(v) -> bool:
    if not v:
        return False
    try:
        import json
        x = json.loads(v) if isinstance(v, str) else v
        return bool(x)
    except ValueError:
        return True


def _blank_ext(typ: str) -> Dict[str, Any]:
    return {"origin": {"kind": "calendar", "place": _PLACE.get(typ, typ), "ref": None}, "role": "internal", "via_machine": False,
            "has_attachment": False, "version": None}


def add_extended_fields(db: Session, items: List[Dict[str, Any]]) -> None:
    """ページ内の行へ新欄を足す(行の可視性は collect_items で決済み=見えぬ行の欄は出ぬ)。ref の change_source・各表の列から導出する。"""
    M = models
    by: Dict[str, List[int]] = {}
    for it in items:
        by.setdefault(it["type"], []).append(it["source_id"])
    rows: Dict[Tuple[str, int], Any] = {}

    def load(typ, model, ids):
        for r in db.query(model).filter(model.id.in_(ids)).all():
            rows[(typ, r.id)] = r
    if by.get("project_post"):
        load("project_post", M.ProjectPost, by["project_post"])
    for t in ("retake_created", "retake_acknowledged", "retake_closed"):
        if by.get(t):
            load(t, M.Retake, by[t])
    # 注釈画像(paint_image)は Retake でなく RetakeTimecode の列。本体(大きい)は読まず、在る行の retake_id だけ引く
    painted: set = set()
    rk_ids = [i for t in ("retake_created", "retake_acknowledged", "retake_closed") for i in by.get(t, [])]
    if rk_ids:
        TC = M.RetakeTimecode
        painted = {r[0] for r in db.query(TC.retake_id).filter(TC.retake_id.in_(set(rk_ids)), TC.paint_image.isnot(None), TC.paint_image != "").distinct().all()}
    if by.get("decision"):
        load("decision", M.Decision, by["decision"])
    if by.get("asset"):
        load("asset", M.Asset, by["asset"])
    if by.get("meeting"):
        load("meeting", M.Meeting, by["meeting"])
    if by.get("consensus"):
        for h, rec in db.query(M.ConsensusRecordHistory, M.ConsensusRecord).join(M.ConsensusRecord, M.ConsensusRecord.id == M.ConsensusRecordHistory.record_id).filter(
                M.ConsensusRecordHistory.id.in_(by["consensus"])).all():
            rows[("consensus", h.id)] = rec
    for it in items:
        typ, sid = it["type"], it["source_id"]
        x = _blank_ext(typ)
        r = rows.get((typ, sid))
        if typ in ("task_status", "task_due_change", "task_assignee_change"):
            cs = (it.get("ref") or {}).get("change_source")
            x["via_machine"] = cs in _MACHINE_SOURCES
        elif typ == "project_post" and r is not None:
            src = r.source or "manual"
            x["origin"] = {"kind": src, "place": "project_post", "ref": r.source_ref}
            x["role"] = "external" if (src == "client_fb" or r.kind == "fb") else "internal"
            x["via_machine"] = src == "casper"
            x["has_attachment"] = bool(_has_json_list(r.attachments) or r.video_url or r.reference_url or r.thumbnail_url)
        elif typ.startswith("retake") and r is not None:
            ext = r.source == "client_fb"
            x["origin"] = {"kind": "client_fb" if ext else "calendar", "place": "retake", "ref": r.client_fb_ref}
            x["role"] = "external" if ext else "internal"
            x["has_attachment"] = bool(_has_json_list(r.attachments) or r.video_url or r.id in painted)
        elif typ == "consensus" and r is not None:
            src = r.source or "manual"
            x["origin"] = {"kind": src, "place": "consensus", "ref": r.source_ref}
            x["via_machine"] = src == "casper"
        elif typ == "decision" and r is not None:
            src = getattr(r, "source", None)
            x["origin"] = {"kind": src or "calendar", "place": "decision", "ref": getattr(r, "source_ref", None)}
            x["via_machine"] = src == "casper"
        elif typ == "asset" and r is not None:
            x["has_attachment"] = True
            x["version"] = str(r.version) if r.version is not None else None
        elif typ == "meeting" and r is not None:
            x["version"] = r.version_group
        it.update(x)
