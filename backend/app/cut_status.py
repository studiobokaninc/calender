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
                    reply_status_times: List[datetime], now: Optional[datetime] = None) -> dict:
    """task 1 本ぶんの『返答待ち』。
    deliveries: その task の Delivery(新しい順でなくてよい)。open_cards: [{kind:'retake'|'post', id, ball}](開いている札)。
    client_fb_times: その task の先方FBの届いた時刻(COALESCE(received_at, created_at))。reply_status_times: client_ap/completed になった時刻。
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
