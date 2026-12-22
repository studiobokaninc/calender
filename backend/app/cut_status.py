"""cmd_822 ①③: 球の所在の語彙と『返答待ち』『次の版/前回出荷』の導出(読む時に導く・列に持たぬ・DB に書かぬ)。

★推して埋めぬ: 球が NULL(未記入)は『不明』のまま。次の版は数字形で素直に導ける時のみ候補・導けねば null+理由。
前回出荷の版・日付は Delivery.version / shipped_at が書かれた分だけ答える(Asset の最新を出荷扱いにせぬ)。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Dict, Iterable, List, Optional

from sqlalchemy.orm import Session

from . import models
from .timezone import now_jst_naive

BALL_WORKER = "worker"
BALL_INTERNAL = "internal_review"
BALL_CLIENT = "client"
BALLS = (BALL_WORKER, BALL_INTERNAL, BALL_CLIENT)
BALL_LABELS = {BALL_WORKER: "作業側", BALL_INTERNAL: "社内確認", BALL_CLIENT: "先方"}
BALL_UNKNOWN_LABEL = "不明"
OPEN_STATUSES = ("open", "in_progress")


def write_flag_on() -> bool:
    import os
    return os.getenv("CUT_STATUS_WRITE_ENABLED", "").strip().lower() in ("1", "true", "on", "yes")


def write_enabled_for(project_id: Optional[int]) -> bool:
    """書込の旗が『その案件で』on か。CUT_STATUS_WRITE_ENABLED が on、かつ CUT_STATUS_WRITE_PROJECT_IDS が空(=全案件)か
    その案件 id を含む時のみ True。案件が解けぬ(None)時は、絞りが空の時のみ True。不正な値(数字以外)は無視せず安全側(その項は無効)。"""
    import os
    if not write_flag_on():
        return False
    raw = os.getenv("CUT_STATUS_WRITE_PROJECT_IDS", "").strip()
    if not raw:
        return True
    if project_id is None:
        return False
    ids = {int(x) for x in re.split(r"[,\s;]+", raw) if x.strip().isdigit()}
    return project_id in ids


def any_retake_ends_wait_on(project_id: Optional[int]) -> bool:
    """cmd_828(R95 の暫定): 旗 CUT_STATUS_ANY_RETAKE_ENDS_WAIT(既定 off)が on、かつ書込の旗がその案件で on の時のみ True。
    対象外の案件・書込旗が off の案件・案件が解けぬ時(絞り有り)は常に False=従来の判定のまま。"""
    import os
    if os.getenv("CUT_STATUS_ANY_RETAKE_ENDS_WAIT", "").strip().lower() not in ("1", "true", "on", "yes"):
        return False
    return write_enabled_for(project_id)


def auto_worker_ball(row, user_id: int, now: datetime, project_id: Optional[int]) -> None:
    """先方FBの登録(リテイク/kind=fb の案件投稿の起票)時に球を作業側へ。書込の旗が其の案件で on の時のみ(off なら何もせぬ)。"""
    if write_enabled_for(project_id):
        row.ball, row.ball_by, row.ball_at = BALL_WORKER, user_id, now


def ball_label(ball: Optional[str]) -> str:
    return BALL_LABELS.get(ball, BALL_UNKNOWN_LABEL) if ball else BALL_UNKNOWN_LABEL


def ball_fields(obj) -> dict:
    """カード/提出 1 件の球の欄(NULL は NULL=不明のまま)。"""
    b = getattr(obj, "ball", None)
    return {"ball": b, "ball_label": ball_label(b), "ball_by": getattr(obj, "ball_by", None), "ball_at": getattr(obj, "ball_at", None)}


def card_awaiting_reply(status: Optional[str], ball: Optional[str]) -> Optional[bool]:
    """カード単位: open/in_progress で ball=='client' → True。ball NULL は None(不明・false にせぬ)。closed は False。"""
    if status == "closed":
        return False
    if ball is None:
        return None
    return bool(ball == BALL_CLIENT and (status is None or status in OPEN_STATUSES))


def card_fields_retake(r) -> dict:
    d = ball_fields(r)
    d["awaiting_reply"] = card_awaiting_reply(r.status, r.ball)
    return d


def card_fields_post(p) -> dict:
    d = ball_fields(p)
    d["awaiting_reply"] = card_awaiting_reply(None, p.ball)   # 投稿は状態を持たぬ
    return d


# ---- ① カット×task の『返答待ち』 ----------------------------------------------------------------------------------

def _days_between(a: Optional[datetime], b: datetime) -> Optional[int]:
    if a is None:
        return None
    return max(0, (b - a).days)


def derive_awaiting(deliveries: List, open_cards: List[dict], client_fb_times: List[Optional[datetime]],
                    reply_status_times: List[datetime], now: Optional[datetime] = None,
                    retake_times: Optional[List[Optional[datetime]]] = None, any_retake_ends_wait: bool = False) -> dict:
    """task 1 本ぶんの『返答待ち』。
    deliveries: その task の Delivery(新しい順でなくてよい)。open_cards: [{kind:'retake'|'post', id, ball}](開いている札)。
    client_fb_times: その task の先方FBの届いた時刻(COALESCE(received_at, created_at))。reply_status_times: client_ap/completed になった時刻。
    retake_times/any_retake_ends_wait(cmd_828・既定 off): 旗 on の時のみ、その task へ起票された全リテイク(source 不問)の起票時刻 retake_times が
    最新提出の球=先方の基準時刻 ref より後なら返答済み(basis=reply_seen:any_retake_after_client)。提出より前(<=ref)のリテイクは数えぬ。
    別 task のリテイクは数えぬ(呼び出し側がその task のものだけ渡す)。off の時は retake_times を見ぬ=従来と同一。
    返す: {awaiting_reply: True|False|None, since, days_waiting, reply_seen, basis:[…]}。"""
    now = now or now_jst_naive()
    basis: List[str] = []
    states: List[Optional[bool]] = []
    since: Optional[datetime] = None

    latest = max(deliveries, key=lambda d: (d.created_at or datetime.min, d.id)) if deliveries else None
    reply_seen = False
    if latest is not None:
        if latest.ball is None:
            states.append(None)
        elif latest.ball != BALL_CLIENT:
            states.append(False)
            basis.append(f"delivery_ball:{latest.ball}")
        else:
            # 球を『先方』に置いた時刻(無ければ提出の記録時刻)より後に返答の印が在れば返答済み
            ref = max(t for t in (latest.created_at, latest.ball_at) if t is not None) if (latest.created_at or latest.ball_at) else None
            seen_by = None
            if ref is not None:
                if any(t is not None and t > ref for t in client_fb_times):
                    seen_by = "client_fb"
                elif any(t > ref for t in reply_status_times):
                    seen_by = "task_status"
                elif any_retake_ends_wait and any(t is not None and t > ref for t in (retake_times or [])):
                    seen_by = "any_retake_after_client"
            if seen_by:
                reply_seen = True
                states.append(False)
                basis.append(f"reply_seen:{seen_by}")
            else:
                states.append(True)
                basis.append(f"delivery_ball:client#{latest.id}")
                since = latest.ball_at or latest.created_at
    for c in open_cards:
        if c.get("ball") is None:
            states.append(None)
        elif c["ball"] == BALL_CLIENT:
            states.append(True)
            basis.append(f"card_ball:{c['kind']}#{c['id']}")
        else:
            states.append(False)
    if any(s is True for s in states):
        awaiting: Optional[bool] = True
    elif any(s is False for s in states):
        awaiting = False
    else:
        awaiting = None
        basis.append("no_ball_recorded")
    return {
        "awaiting_reply": awaiting,
        "since": since if awaiting else None,
        "days_waiting": _days_between(since, now) if awaiting else None,
        "reply_seen": reply_seen,
        "basis": basis,
    }


# ---- ③ 次の版番号 -------------------------------------------------------------------------------------------------

_VER_RE = re.compile(r"^(v?)(0*)(\d+)$", re.IGNORECASE)


def _norm_version(v) -> str:
    """score._normalize_asset_version と同じ規則(循環 import を避け小さく複製): v1 / V01 / ' 1 ' → '1'。数字に直せぬ物は小文字・trim のみ。"""
    s = str(v if v is not None else "").strip().lower()
    m = re.match(r"^v?0*(\d+)$", s)
    return m.group(1) if m else s


def normalize_version(v) -> str:
    return _norm_version(v)


def next_version_candidate(assets: List) -> tuple:
    """登録済み Asset(同 shot・同 task)の版から次の版の候補。(候補|None, 理由|None)。
    候補は『数字形の最新の登録が最大で、1 つの連なりをなす』時のみ。表記は最新の版の形(接頭 v・ゼロ埋め桁)に揃える。"""
    if not assets:
        return None, "no_asset_registered"
    latest = max(assets, key=lambda a: (a.created_at or datetime.min, a.id))
    nums = []
    for a in assets:
        n = _norm_version(a.version)
        if n.isdigit():
            nums.append(int(n))
    if not nums:
        return None, "no_numeric_version"
    ln = _norm_version(latest.version)
    if not ln.isdigit():
        return None, "latest_registered_not_numeric"
    mx = max(nums)
    if int(ln) != mx:
        return None, "latest_registered_is_not_highest"
    uniq = sorted(set(nums))
    if uniq != list(range(uniq[0], uniq[-1] + 1)):
        return None, "version_sequence_has_gap"
    raw = str(latest.version).strip()
    m = _VER_RE.match(raw)
    prefix = m.group(1) if m else ""
    digits = (m.group(2) + m.group(3)) if m else str(mx)
    nxt = str(mx + 1)
    width = len(digits) if digits.startswith("0") else 0
    return f"{prefix}{nxt.zfill(width) if width else nxt}", None


def version_section(assets: List, deliveries: List) -> dict:
    """③ の version 節。assets=同 shot・同 task の Asset、deliveries=その task の Delivery。"""
    reasons: List[str] = []
    basis: List[str] = []
    as_of: List[datetime] = []
    latest_ver = latest_at = None
    if assets:
        latest = max(assets, key=lambda a: (a.created_at or datetime.min, a.id))
        latest_ver, latest_at = latest.version, latest.created_at
        basis.append("asset_registry")
        if latest_at:
            as_of.append(latest_at)
    cand, why = next_version_candidate(assets)
    if why:
        reasons.append(f"next_version_candidate:{why}")
    recorded = [d for d in deliveries if d.version]
    shipped_version = shipped_at = None
    if recorded:
        # 出荷日の申告が在る物を優先し、同順なら新しい記録
        d = max(recorded, key=lambda x: (x.shipped_at or datetime.min, x.created_at or datetime.min, x.id))
        shipped_version, shipped_at = d.version, d.shipped_at
        basis.append("delivery_recorded")
        if shipped_at is None:
            reasons.append("shipped_at:not_recorded")
        for t in (d.shipped_at, d.created_at):
            if t:
                as_of.append(t)
    else:
        reasons.append("shipped:no_delivery_version_recorded")
    return {
        "latest_registered_version": latest_ver,
        "latest_registered_at": latest_at,
        "next_version_candidate": cand,
        "shipped_version": shipped_version,
        "shipped_at": shipped_at,
        "basis": basis,
        "as_of": max(as_of) if as_of else None,
        "unknown_reason": reasons or None,
    }


# ---- cmd_826: カット単位の集約(group=shot)------------------------------------------------------------------------------
# 純関数(DB に触れぬ)。task ごとの値は既存 _build_rows の出力をそのまま運び、カット側は『選び方』と前後関係の導出だけを足す。
# ★推して埋めぬ: 導けぬ所は null+理由。前後関係は dependsOn を正、辺が 1 本も取れぬ(または閉路の)カットのみ type の並び順の表で補う。

import json
import logging
import os

_log = logging.getLogger(__name__)

DEFAULT_TYPE_ORDER = "asset,layout,animation,fx,lighting,comp"
DEFAULT_TYPE_ALIASES = "compositing=comp,anim=animation,aseet=asset"

PHASE_WORKING = "作業中"
PHASE_INTERNAL = "社内確認"
PHASE_REWORK = "差し戻し"          # 軍師注記: qc_fb と『ap+球=作業側』を『社内確認』と混ぜぬ(追加の語・既存の語は不変)
PHASE_SUBMITTED = "先方へ提出済"
PHASE_CLIENT_OK = "先方承認以降"
PHASE_UNKNOWN = "不明"

_NOT_STARTED = frozenset({"mk", "wt", "omit"})
_STATUS_PRIORITY = {"completed": 6, "deliver": 5, "client_ap": 4, "ap": 3, "qc": 2, "qc_fb": 1, "wip": 0}


def type_order_table() -> Dict[str, int]:
    """type → 位(小さいほど上流・同位は同じ数)。環境変数 CUT_STATUS_TYPE_ORDER(`a,b,c`・`|` で同位)・CUT_STATUS_TYPE_ALIASES(`x=y,…`)。
    不正な値は無視して既定へ戻す(警告ログ)。比較は strip().lower()。"""
    def _parse_order(raw: str) -> Optional[Dict[str, int]]:
        table: Dict[str, int] = {}
        groups = [g for g in (x.strip() for x in raw.split(",")) if g]
        if not groups:
            return None
        for pos, g in enumerate(groups):
            members = [m.strip().lower() for m in g.split("|")]
            if any(not m for m in members):
                return None
            for m in members:
                if m in table:
                    return None
                table[m] = pos
        return table

    raw = os.getenv("CUT_STATUS_TYPE_ORDER", "").strip()
    table = _parse_order(raw) if raw else None
    if raw and table is None:
        _log.warning("CUT_STATUS_TYPE_ORDER が不正のため既定を使う: %r", raw)
    if table is None:
        table = _parse_order(DEFAULT_TYPE_ORDER) or {}
    return table


def type_alias_table() -> Dict[str, str]:
    def _parse(raw: str) -> Optional[Dict[str, str]]:
        out: Dict[str, str] = {}
        for piece in (p.strip() for p in raw.split(",")):
            if not piece:
                continue
            if "=" not in piece:
                return None
            k, v = (s.strip().lower() for s in piece.split("=", 1))
            if not k or not v:
                return None
            out[k] = v
        return out

    raw = os.getenv("CUT_STATUS_TYPE_ALIASES", "").strip()
    out = _parse(raw) if raw else None
    if raw and out is None:
        _log.warning("CUT_STATUS_TYPE_ALIASES が不正のため既定を使う: %r", raw)
    if out is None:
        out = _parse(DEFAULT_TYPE_ALIASES) or {}
    return out


def type_rank(task_type, table: Optional[Dict[str, int]] = None, aliases: Optional[Dict[str, str]] = None) -> Optional[int]:
    """type の位。引けぬ(NULL・空・未知・other 等)は None=位無し。"""
    if task_type is None:
        return None
    t = str(task_type).strip().lower()
    if not t:
        return None
    table = type_order_table() if table is None else table
    aliases = type_alias_table() if aliases is None else aliases
    t = aliases.get(t, t)
    return table.get(t)


def dep_name_candidates(depends_on) -> List[str]:
    """dependsOn のうち id に直せず、名前で引く必要のある生の値(strip 済)。"""
    return [raw for kind, raw in _iter_deps(depends_on) if kind == "name"]


def _iter_deps(depends_on):
    """('id', int) / ('name', str) を順に。壊れた値は黙って捨てる(推さぬ)。"""
    v = depends_on
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except (ValueError, TypeError):
            return
    if not isinstance(v, (list, tuple)):
        return
    for e in v:
        if isinstance(e, bool):
            continue
        if isinstance(e, int):
            yield "id", e
        elif isinstance(e, str):
            s = e.strip()
            if not s:
                continue
            if s.isdigit():
                yield "id", int(s)
            elif s.lower().startswith("task-") and s[5:].strip().isdigit():
                yield "id", int(s[5:].strip())
            else:
                yield "name", s


def _resolve_edges(tasks: List[dict], name_index: Dict[str, List[int]], notes: List[str]) -> Dict[int, List[int]]:
    """同 shot 内の辺 {task_id: [依存元 task_id…]}(依存元→この task)。同 shot 外・自己参照・解けぬ名は捨てて注記。"""
    in_shot = {t["id"] for t in tasks}
    edges: Dict[int, List[int]] = {t["id"]: [] for t in tasks}
    cross = 0
    for t in tasks:
        for kind, val in _iter_deps(t.get("dependsOn")):
            if kind == "id":
                dep = val
            else:
                ids = name_index.get(val, [])
                if len(ids) != 1:
                    notes.append(f"dep_unresolved:{val}")
                    continue
                dep = ids[0]
            if dep == t["id"]:
                continue
            if dep not in in_shot:
                cross += 1
                continue
            if dep not in edges[t["id"]]:
                edges[t["id"]].append(dep)
    if cross:
        notes.append(f"dep_cross_shot:{cross}")
    return edges


def _longest_path_orders(ids: List[int], edges: Dict[int, List[int]]):
    """Kahn 法。閉路なら (None, 閉路に残った id)。順は依存元の最大 order+1 の最長路。"""
    indeg = {i: len(edges[i]) for i in ids}
    down: Dict[int, List[int]] = {i: [] for i in ids}
    for i in ids:
        for d in edges[i]:
            down[d].append(i)
    order = {i: 0 for i in ids}
    queue = sorted(i for i in ids if indeg[i] == 0)
    seen = 0
    while queue:
        n = queue.pop(0)
        seen += 1
        for m in sorted(down[n]):
            order[m] = max(order[m], order[n] + 1)
            indeg[m] -= 1
            if indeg[m] == 0:
                queue.append(m)
    if seen != len(ids):
        return None, sorted(i for i in ids if indeg[i] > 0)
    return order, []


def _canon_status(s) -> Optional[str]:
    from .status_meta import _canonicalize
    return _canonicalize(s)


def downstream_phase(frontmost: Optional[dict], final_ball: Optional[str]):
    """frontmost の status と最終の球から固定表で段階語を付ける。(語, 根拠)。"""
    if not frontmost:
        return PHASE_UNKNOWN, "no_frontmost"
    st = _canon_status(frontmost.get("task_status"))
    if st in ("completed", "deliver", "client_ap"):
        return PHASE_CLIENT_OK, f"status:{st}"
    if st == "ap":
        if final_ball == BALL_CLIENT:
            return PHASE_SUBMITTED, "status:ap+ball:client"
        if final_ball == BALL_INTERNAL:
            return PHASE_INTERNAL, "status:ap+ball:internal_review"
        if final_ball == BALL_WORKER:
            return PHASE_REWORK, "status:ap+ball:worker"
        return PHASE_UNKNOWN, "status:ap+ball:null"
    if st == "qc":
        return PHASE_INTERNAL, "status:qc"
    if st == "qc_fb":
        return PHASE_REWORK, "status:qc_fb"
    if st == "wip":
        return PHASE_WORKING, "status:wip"
    return PHASE_UNKNOWN, f"status:{st}"


def cut_rollup(shot: dict, tasks: List[dict], rows: List[dict], deliveries_by_task: Dict[int, list],
               name_index: Optional[Dict[str, List[int]]] = None) -> dict:
    """1 カット 1 行。shot={id,shot_code,seq_code}・tasks=[{id,dependsOn}]・rows=_build_rows の task 行(同順でなくてよい・task_id で引く)・
    deliveries_by_task=その task の Delivery(models 行)・name_index={名: [task_id…]}(同案件内・strip 済み)。"""
    name_index = name_index or {}
    notes: List[str] = []
    by_id = {r["task_id"]: r for r in rows}
    ids = sorted(by_id)
    tasks = [t for t in tasks if t["id"] in by_id]

    # 1) 辺
    edges = _resolve_edges(tasks, name_index, notes)
    orders: Dict[int, Optional[int]] = {i: None for i in ids}
    basis = "unknown"
    linked = {i for i in ids if edges[i]} | {d for i in ids for d in edges[i]}
    use_edges = False
    if linked:
        sub_ids = sorted(linked)
        o, cyc = _longest_path_orders(sub_ids, {i: edges[i] for i in sub_ids})
        if o is None:
            notes.append("cycle_detected:" + ",".join(str(c) for c in cyc))
            edges = {i: [] for i in ids}
        else:
            use_edges = True
            orders.update(o)
    # 2) 辺が取れぬ(閉路を含む)カットは type 表。辺が一部のみのカットは辺の無い task を位置不定で末尾に(割り込ませぬ)
    if use_edges:
        basis = "dependsOn" if len(linked) == len(ids) else "mixed"
        if basis == "mixed":
            table, aliases = type_order_table(), type_alias_table()
            for i in ids:
                if i not in linked:
                    notes.append(f"order_unplaced:{i}")
        tail_key = lambda i: (type_rank(by_id[i]["task_type"], table, aliases) if basis == "mixed" else None, i)
    else:
        table, aliases = type_order_table(), type_alias_table()
        ranks = {i: type_rank(by_id[i]["task_type"], table, aliases) for i in ids}
        known = sorted({r for r in ranks.values() if r is not None})
        dense = {r: n for n, r in enumerate(known)}
        for i in ids:
            if ranks[i] is None:
                notes.append(f"type_unranked:{i}")
            else:
                orders[i] = dense[ranks[i]]
        basis = "type_table" if known else "unknown"
        tail_key = lambda i: (None, i)

    downstream: Dict[int, List[int]] = {i: [] for i in ids}
    for i in ids:
        for d in edges[i]:
            downstream[d].append(i)

    def _sort_key(i):
        o = orders[i]
        if o is not None:
            return (0, o, 0, i)
        r = tail_key(i)[0]
        return (1, 0, r if r is not None else 10 ** 6, i)

    stages = []
    for i in sorted(ids, key=_sort_key):
        r = by_id[i]
        st = {
            "task_id": i, "task_name": r["task_name"], "task_type": r["task_type"], "task_status": r["task_status"],
            "order": orders[i],
            "depends_on": sorted(edges[i]), "downstream_task_ids": sorted(downstream[i]),
            "ball": r["ball"],
            "awaiting_reply": r["awaiting_reply"], "since": r["since"], "days_waiting": r["days_waiting"],
            "reply_seen": r["reply_seen"], "awaiting_basis": r["basis"],
            "version": r["version"], "open_cards": r["open_cards"],
        }
        if "attachments_summary" in r:
            st["attachments_summary"] = r["attachments_summary"]
        stages.append(st)

    # 3) 下流で最も進んだ工程
    started = [s for s in stages if (_canon_status(s["task_status"]) or "") not in _NOT_STARTED and _canon_status(s["task_status"])]
    placed = [s for s in started if s["order"] is not None]
    frontmost = None
    frontmost_reason = None
    if placed:
        best = max(placed, key=lambda s: (s["order"], _STATUS_PRIORITY.get(_canon_status(s["task_status"]), -1), -s["task_id"]))
        frontmost = {k: best[k] for k in ("task_id", "task_name", "task_type", "task_status", "order")}
        frontmost["reached_basis"] = "status"
    elif started:
        frontmost_reason = "order_unknown"
    else:
        frontmost_reason = "no_task_started"

    # 4) 最新の出荷版・最終の球(提出は Delivery の列だけ。Asset の最新を出荷扱いにせぬ)
    all_d = [(tid, d) for tid in ids for d in deliveries_by_task.get(tid, [])]
    shipped = [(tid, d) for tid, d in all_d if d.version]
    latest_shipment = None
    ship_reason = None
    if shipped:
        tid, d = max(shipped, key=lambda x: (x[1].shipped_at or datetime.min, x[1].created_at or datetime.min, x[1].id))
        latest_shipment = {
            "task_id": tid, "task_name": by_id[tid]["task_name"], "version": d.version, "asset_id": d.asset_id,
            "shipped_at": d.shipped_at, "delivery_id": d.id, "basis": "delivery_recorded",
            "unknown_reason": None if d.shipped_at else ["shipped_at:not_recorded"],
        }
    else:
        ship_reason = "no_delivery_version_recorded"
    if all_d:
        tid, d = max(all_d, key=lambda x: (x[1].created_at or datetime.min, x[1].id))
        ball = {**ball_fields(d), "task_id": tid, "delivery_id": d.id}
    else:
        ball = {"ball": None, "ball_label": BALL_UNKNOWN_LABEL, "ball_by": None, "ball_at": None, "task_id": None, "delivery_id": None}

    # 5) 返答待ち(カット単位)
    states = [by_id[i]["awaiting_reply"] for i in ids]
    awaiting_tasks = [i for i in ids if by_id[i]["awaiting_reply"] is True]
    if any(s is True for s in states):
        awaiting: Optional[bool] = True
    elif states and all(s is False for s in states):
        awaiting = False
    else:
        awaiting = None

    phase, phase_basis = downstream_phase(frontmost, ball["ball"])
    return {
        "shot_id": shot["id"], "shot_code": shot["shot_code"], "seq_code": shot["seq_code"],
        "stages": stages,
        "order_basis": basis, "order_notes": notes,
        "frontmost": frontmost, "frontmost_unknown_reason": frontmost_reason,
        "latest_shipment": latest_shipment, "latest_shipment_unknown_reason": ship_reason,
        "ball": ball,
        "awaiting_reply": awaiting, "awaiting_tasks": awaiting_tasks,
        "open_cards": sum(by_id[i]["open_cards"] for i in ids),
        "downstream_phase": phase, "downstream_phase_basis": phase_basis,
    }
