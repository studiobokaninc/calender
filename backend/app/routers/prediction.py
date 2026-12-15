"""
カレンダーAI予測・提案ルーター (cmd_568 / MVP)

エンドポイント:
  GET  /api/ai/stats   — タスク集計統計
  （/api/ai/insights と /api/ai/suggest は LLM サーバーを使わない方針のため削除した）
"""
from typing import Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from .. import models
from ..database import get_db
from ..security import get_current_user
from ..services.prediction_service import get_task_completion_stats

router = APIRouter(prefix="/ai", tags=["ai_prediction"])


@router.get("/stats")
def task_stats(
    project_id: Optional[int] = Query(None, description="プロジェクトID絞り込み"),
    task_type: Optional[str] = Query(None, description="タスク種別絞り込み"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(get_current_user),
):
    """タスク集計統計を返す（担当者別・種別別・優先度別）。"""
    return get_task_completion_stats(db, project_id=project_id, task_type=task_type)
