"""cmd_817 ⑧: Casper(機械)の読取の道。既定 off の追加のみ・読取専用。

有効化は環境変数 2 つ(どちらも既定は未設定=無効=今の挙動):
  CASPER_READ_ENABLED=1   この道を有効にする
  CASPER_READ_TOKEN=<値>  機械用の読取トークン(値は env から・コードに持たぬ)。★書込専用の CASPER_WRITE_TOKEN とは別物で流用せぬ。
使える口: GET /api/morning-digest・GET /api/readonly/projects/{id}/timeline・合意記録の読取(GET /api/consensus-records と /summary と /{id})・案件の部屋の読取(GET /api/readonly/projects/{id}/rooms と /api/readonly/project-rooms)のみ。
  合意記録への「書込」はこの道ではなく従来の CASPER_WRITE_TOKEN + X-Actor-User-Id(書込専用・別物)。他の口は従前どおり。
トークンは Authorization: Bearer か X-Casper-Read-Token ヘッダーで送る。
閲覧の絞りの対象: その口の絞りが効いている時、この道は X-Actor-User-Id(誰の代わりに読むか)を必須とし、その利用者として絞る。
  絞りが効いていない口(例: 絞り旗が無い morning-digest)は識別なしでも読める(人の閲覧口と同じ)。
  絞りは口ごとに判定する(require_actor を呼び手が渡す): digest・時系列=VIEW_MEMBERSHIP_ENFORCE / 合意記録=合意の絞り(既定 on)。
"""
import hmac
import os
from typing import Optional, Tuple

from fastapi import Header, HTTPException, status
from sqlalchemy.orm import Session

from . import models

ENV_FLAG = "CASPER_READ_ENABLED"
ENV_TOKEN = "CASPER_READ_TOKEN"


def _env_on(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in ("1", "true", "on", "yes")


def casper_read_on() -> bool:
    return _env_on(ENV_FLAG) and bool(os.getenv(ENV_TOKEN, "").strip())


def bearer_of(authorization: Optional[str]) -> Optional[str]:
    if authorization and authorization.startswith("Bearer "):
        return authorization.split("Bearer ", 1)[1].strip() or None
    return None


def is_casper_read_request(authorization: Optional[str], x_casper_read_token: Optional[str]) -> bool:
    """有効で、送られたトークンが CASPER_READ_TOKEN と一致する時だけ True(定数時間比較)。無効なら常に False。"""
    if not casper_read_on():
        return False
    want = os.getenv(ENV_TOKEN, "").strip().encode()
    for cand in (x_casper_read_token, bearer_of(authorization)):
        if cand and hmac.compare_digest(cand.strip().encode(), want):
            return True
    return False


def membership_enforced() -> bool:
    return _env_on("VIEW_MEMBERSHIP_ENFORCE")


def resolve_machine_viewer(db: Session, x_actor_user_id: Optional[int], require_actor: bool) -> Optional[models.User]:
    """機械の道の『見る人』。その口の絞りが効く時(require_actor)は X-Actor-User-Id 必須(その人として絞る)。効かぬなら識別なし(None)も可。"""
    if x_actor_user_id is None:
        if require_actor:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="閲覧の絞りが有効です。X-Actor-User-Id(誰の代わりに読むか)が必要です。")
        return None
    u = db.query(models.User).filter(models.User.id == x_actor_user_id).first()
    if u is None or not u.is_active:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="X-Actor-User-Id の利用者が存在しないか無効です")
    return u
