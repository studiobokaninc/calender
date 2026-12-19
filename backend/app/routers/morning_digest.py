"""cmd_816 R47: 始業時まとめの読み出し口(読取専用・追加のみ)。GET /api/morning-digest

認証は既存の閲覧口と同じ JWT。閲覧権は R21 の流儀: 環境変数 VIEW_MEMBERSHIP_ENFORCE=1 の時だけ、admin 以外は
所属する案件の分だけ返し、所属外の案件を名指しすれば 403(既定 off=今の閲覧口と同じ=認証のみ)。
"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from sqlalchemy.orm import Session

from .. import models, morning_digest, casper_read
from ..database import get_db
from ..security import verify_token
from ..timezone import now_jst_naive
from .score import _member_project_ids, _view_membership_enforced

router = APIRouter(prefix="/api/morning-digest", tags=["morning-digest"])


async def _digest_viewer(
    authorization: Optional[str] = Header(None),
    x_casper_read_token: Optional[str] = Header(None),
    x_actor_user_id: Optional[int] = Header(None),
    db: Session = Depends(get_db),
) -> Optional[models.User]:
    """見る人。通常は従前どおり JWT(get_current_user と同じ解決・同じ 401)。cmd_817 ⑧: CASPER_READ_ENABLED=1 かつ
    CASPER_READ_TOKEN と一致する時だけ機械の読取の道(絞りが on なら X-Actor-User-Id 必須)。既定 off は今の挙動のまま。"""
    if casper_read.is_casper_read_request(authorization, x_casper_read_token):
        return casper_read.resolve_machine_viewer(db, x_actor_user_id, casper_read.membership_enforced())
    bearer = casper_read.bearer_of(authorization)
    if not bearer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated", headers={"WWW-Authenticate": "Bearer"})
    return await verify_token(bearer, db, x_actor_user_id)


@router.get("")
def get_morning_digest(
    project_id: Optional[int] = Query(None, description="この案件だけ"),
    assigned_to: Optional[int] = Query(None, description="この担当者の task(・リテイク)だけ"),
    due_within_days: int = Query(7, ge=1, le=60, description="今日を含む N 日間(7=今日〜+6日 / 8=今日〜+7日)"),
    stagnant_days: int = Query(14, ge=1, le=3650, description="状態が動かず この日数を超えた物"),
    postponed_min: int = Query(2, ge=1, le=100, description="期日を後ろへ動かした回数がこれ以上"),
    retake_open_days: int = Query(14, ge=1, le=3650, description="open のリテイクが受領後この日数を超えた物"),
    item_limit: int = Query(500, ge=1, le=5000, description="各一覧の最大件数(count は常に全数)"),
    as_of: Optional[date] = Query(None, description="基準日(既定は今日・JST)。試験・再現用"),
    db: Session = Depends(get_db),
    current_user: Optional[models.User] = Depends(_digest_viewer),
):
    visible = None
    if _view_membership_enforced() and current_user is not None:
        visible = _member_project_ids(db, current_user)  # admin は None=全件
        if visible is not None and project_id is not None and project_id not in visible:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="この案件の閲覧権がありません(案件に所属していません)")
    return morning_digest.load_digest(
        db, as_of or now_jst_naive().date(),
        params={"due_within_days": due_within_days, "stagnant_days": stagnant_days, "postponed_min": postponed_min,
                "retake_open_days": retake_open_days, "item_limit": item_limit},
        visible_project_ids=visible, project_id=project_id, assigned_to=assigned_to,
    )
