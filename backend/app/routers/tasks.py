import logging
from typing import List, Optional

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, status, Query, BackgroundTasks, Response
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from .. import crud, models, schemas, security, status_transitions
from ..crud import tasks as crud_tasks
from ..database import get_db
from ..services.audit_service import record_event
from .consensus import get_consensus_actor


def _raise_transition_error(exc: status_transitions.TransitionError, db: Optional[Session] = None, route: str = "tasks_api"):
    if db is not None:
        crud_tasks.audit_transition_rejected(db, exc, route)  # cmd_809 R16
    body = dict(exc.body)
    http_status_code = body.pop("http_status", 409)
    raise HTTPException(status_code=http_status_code, detail=body)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/tasks", tags=["Tasks"])

@router.get("/{task_id}", response_model=schemas.TaskResponse)
def get_task_endpoint(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    """1件のタスクを取得"""
    db_task = crud.get_task(db=db, task_id=task_id)
    if db_task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="タスクが見つかりません")
    return db_task


@router.get("/{task_id}/status-history", response_model=List[schemas.StatusHistoryResponse])
def get_task_status_history_endpoint(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    """特定のタスクのステータス変更履歴を取得"""
    db_task = crud.get_task(db=db, task_id=task_id)
    if db_task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="タスクが見つかりません")
    
    history = crud.get_task_status_history(db=db, task_id=task_id)
    return history


@router.get("/{task_id}/due-date-history", response_model=List[schemas.TaskDueDateHistoryResponse])
def get_task_due_date_history_endpoint(
    task_id: int,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    """特定のタスクの期日変更履歴を取得（閲覧権限必須、件数制限付き）"""
    db_task = crud.get_task(db=db, task_id=task_id)
    if db_task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="タスクが見つかりません")
    
    # 閲覧認可のチェック
    if not crud.check_task_view_permission(db, db_task, current_user):
         raise HTTPException(
             status_code=status.HTTP_403_FORBIDDEN, 
             detail="このタスクの情報を閲覧する権限がありません。"
         )

    history = crud.get_task_due_date_history(db=db, task_id=task_id, limit=limit, offset=offset)
    return history





@router.get("", response_model=List[schemas.TaskResponse])
def get_tasks_endpoint(
    project_id: Optional[int] = None,
    skip: int = 0,
    limit: int = 10000,
    display_status_in: Optional[List[str]] = Query(None),
    project_display_status: Optional[str] = Query(None, description="プロジェクトの表示ステータスでフィルタ"),
    include_history: bool = True,
    due_date_from: Optional[str] = Query(None, description="due_date/start_date の下限 ISO8601 (例: 2026-06-01T00:00:00)"),
    due_date_to: Optional[str] = Query(None, description="due_date/start_date の上限 ISO8601 (例: 2026-07-31T23:59:59)"),
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user)
):
    """タスクリストを取得"""
    try:
        tasks = crud.get_tasks(
            db=db,
            project_id=project_id,
            skip=skip,
            limit=limit,
            display_status_in=display_status_in,
            include_history=include_history,
            due_date_from=due_date_from,
            due_date_to=due_date_to,
            project_display_status=project_display_status,
        )
        
        # 依存関係解決のバッチ処理
        all_depends_on_ids = set()
        for task in tasks:
            task['dependsOnTasks'] = []
            depends_on = task.get('dependsOn')
            if depends_on and isinstance(depends_on, list):
                for dep_id in depends_on:
                    try:
                        all_depends_on_ids.add(int(dep_id))
                    except (ValueError, TypeError):
                        continue
        
        if all_depends_on_ids:
            depends_on_tasks_list = db.query(models.Task).filter(
                models.Task.id.in_(list(all_depends_on_ids))
            ).all()
            tasks_map = {t.id: {'id': t.id, 'name': t.name, 'status': t.status} for t in depends_on_tasks_list}
            
            for task in tasks:
                depends_on = task.get('dependsOn')
                if depends_on and isinstance(depends_on, list):
                    valid_deps = []
                    for did in depends_on:
                        try:
                            did_int = int(did)
                            if did_int in tasks_map:
                                valid_deps.append(tasks_map[did_int])
                        except (ValueError, TypeError):
                            continue
                    task['dependsOnTasks'] = valid_deps
        
        return tasks

    except Exception:
        logger.exception("タスクの取得に失敗しました")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="タスクの取得に失敗しました。")


@router.post("", response_model=schemas.TaskResponse, status_code=status.HTTP_201_CREATED)
async def create_task_endpoint(
    task_data: schemas.TaskCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user)
):
    """新規タスクを作成"""
    if task_data.project_id is not None:
        project = crud.get_project(db, project_id=task_data.project_id)
        if project is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="指定されたプロジェクトが見つかりません")
            
    created_task = crud.create_task(db=db, task=task_data)
    record_event(db, "task.create", actor_uid=current_user.id,
                 target_type="task", target_id=created_task.id,
                 detail={"project_id": task_data.project_id})

    from app.services.google_sync import auto_sync_task_bg
    background_tasks.add_task(auto_sync_task_bg, created_task.id)

    return created_task


@router.put("/{task_id}", response_model=schemas.TaskResponse)
async def update_task_endpoint(
    task_id: int,
    task_data: schemas.TaskUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user)
):
    """タスク情報を更新"""
    db_task = crud.get_task(db=db, task_id=task_id)
    if db_task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="タスクが見つかりません")
        
    # 管理者以外は表示ステータスを変更不可
    if task_data.display_status is not None and db_task.display_status != task_data.display_status:
        if current_user.role != 'admin':
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="タスクの表示ステータスを変更する権限がありません")

    try:
        updated_task = crud.update_task(db=db, db_task=db_task, task_in=task_data, actor_id=current_user.id)
    except status_transitions.TransitionError as exc:
        _raise_transition_error(exc, db, "tasks_update")
    record_event(db, "task.update", actor_uid=current_user.id,
                 target_type="task", target_id=task_id)

    from app.services.google_sync import auto_sync_task_bg
    background_tasks.add_task(auto_sync_task_bg, updated_task.id)

    return updated_task


@router.post("/bulk-update")
async def bulk_update_tasks_endpoint(
    payload: schemas.TaskBulkUpdateRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user),
):
    """複数タスクを一括更新"""
    if not payload.task_ids:
        return {"updated": 0, "message": "対象タスクが指定されていません"}
    
    updates = {}
    for attr in ["status", "assigned_to", "due_date", "priority", "description", "start_date", "cost", "type", "deliverables", "check_items", "seqID", "seq_id"]:
        val = getattr(payload, attr, None)
        if val is not None:
            updates[attr] = val
            
    if not updates:
        return {"updated": 0, "message": "更新項目が指定されていません"}
        
    try:
        updated = crud.bulk_update_tasks(db=db, task_ids=payload.task_ids, updates=updates, actor_id=current_user.id)
    except status_transitions.TransitionError as exc:
        _raise_transition_error(exc, db, "tasks_bulk_update")
    
    from app.services.google_sync import auto_sync_task_bg
    for tid in payload.task_ids:
        background_tasks.add_task(auto_sync_task_bg, tid)
        
    return {"updated": updated, "message": f"{updated}件のタスクを更新しました"}


class DependsOnPair(BaseModel):
    task_id: int
    depends_on_id: int


class DependsOnBulkRequest(BaseModel):
    pairs: List[DependsOnPair]
    allow_cross_shot: bool = False


@router.post("/depends-on/bulk")
async def depends_on_bulk_endpoint(
    body: DependsOnBulkRequest,
    dry_run: bool = Query(False, description="1=書かずに組ごとの結果だけ返す"),
    db: Session = Depends(get_db),
    actor=Depends(get_consensus_actor),
):
    """cmd_827 R104: dependsOn だけを書く一括登録口(他の欄には触れぬ・足すのみ・全か無か・冪等)。
    書けるのは admin か、対象 task の案件の PM・Lead 以上。dry_run=1 は書かずに結果だけ(権限は同じく検める)。"""
    from .. import task_depends_on as tdo
    from . import cut_status as _cs
    if not body.pairs:
        raise HTTPException(status_code=422, detail="pairs が空です")
    if len(body.pairs) > tdo.MAX_PAIRS:
        raise HTTPException(status_code=422, detail=f"pairs は {tdo.MAX_PAIRS} 組までです(分けて送ってください)")
    pairs = [(p.task_id, p.depends_on_id) for p in body.pairs]
    # 権限: 書かれる側(task_id)の案件ごとに admin か PM・Lead 以上。1 つでも足りねば全体を 403(存在せぬ id は結果側で報告)
    pids = {r[0] for r in db.query(models.Task.project_id).filter(models.Task.id.in_({t for t, _ in pairs})).all()}
    for pid in pids:
        if not _cs._may_write(db, actor, pid):
            raise HTTPException(status_code=403, detail="dependsOn を書けるのは、案件の PM・Lead 以上か管理者のみです")
    results, graph = tdo.evaluate(db, pairs, allow_cross_shot=body.allow_cross_shot)
    rejected = [r for r in results if r["result"] == "rejected"]
    summary = {"ok": sum(r["result"] == "ok" for r in results), "already": sum(r["result"] == "already" for r in results),
               "rejected": len(rejected)}
    out = {"dry_run": dry_run, "all_ok": not rejected, "written": False, "summary": summary, "results": results}
    if dry_run:
        return out
    if rejected:      # 全か無か: 何も書かぬ
        return JSONResponse(status_code=422, content={"detail": "拒む組があるため何も書いていません", **out})
    if graph.overlay:
        tdo.apply_writes(graph)
        db.commit()
        out["written"] = True
        record_event(db, "task.depends_on_bulk", actor_uid=actor.user_id, target_type="task", target_id=None,
                     detail={"tasks": len(graph.overlay), "edges": summary["ok"]})
    return out


@router.post("/depends-on/bulk-remove")
async def depends_on_bulk_remove_endpoint(
    body: DependsOnBulkRequest,
    dry_run: bool = Query(False, description="1=書かずに組ごとの結果だけ返す"),
    db: Session = Depends(get_db),
    actor=Depends(get_consensus_actor),
):
    """cmd_829: dependsOn から依存を外す一括口(追加の /depends-on/bulk と別経路・同じ pairs の形=『task_id は depends_on_id に依存する』辺を外す)。
    他の欄・他の依存・並びは不変。外す辺が無い組は already_absent(書かぬ・冪等)。全か無か・dry_run・権限は追加と同じ(admin か案件の PM・Lead 以上)。"""
    from .. import task_depends_on as tdo
    from . import cut_status as _cs
    if not body.pairs:
        raise HTTPException(status_code=422, detail="pairs が空です")
    if len(body.pairs) > tdo.MAX_PAIRS:
        raise HTTPException(status_code=422, detail=f"pairs は {tdo.MAX_PAIRS} 組までです(分けて送ってください)")
    pairs = [(p.task_id, p.depends_on_id) for p in body.pairs]
    pids = {r[0] for r in db.query(models.Task.project_id).filter(models.Task.id.in_({t for t, _ in pairs})).all()}
    for pid in pids:
        if not _cs._may_write(db, actor, pid):
            raise HTTPException(status_code=403, detail="dependsOn を書けるのは、案件の PM・Lead 以上か管理者のみです")
    results, removals, graph = tdo.evaluate_remove(db, pairs)
    rejected = [r for r in results if r["result"] == "rejected"]
    summary = {"removed": sum(r["result"] == "removed" for r in results),
               "already_absent": sum(r["result"] == "already_absent" for r in results), "rejected": len(rejected)}
    out = {"dry_run": dry_run, "all_ok": not rejected, "written": False, "summary": summary, "results": results}
    if dry_run:
        return out
    if rejected:      # 全か無か: 何も書かぬ
        return JSONResponse(status_code=422, content={"detail": "拒む組があるため何も書いていません", **out})
    if removals:
        tdo.apply_removals(graph, removals)
        db.commit()
        out["written"] = True
        record_event(db, "task.depends_on_remove", actor_uid=actor.user_id, target_type="task", target_id=None,
                     detail={"tasks": len(removals), "edges": summary["removed"]})
    return out


@router.delete("/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task_endpoint(
    task_id: int,
    db: Session = Depends(get_db),
    current_user: models.User = Depends(security.get_current_user)
):
    """タスクを削除"""
    db_task = crud.get_task(db=db, task_id=task_id)
    if db_task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="タスクが見つかりません")
        
    from .. import google_calendar as google_cal
    if google_cal.is_google_configured():
        from app.services.google_sync import delete_task_syncs
        delete_task_syncs(db, task_id)

    crud.delete_task(db=db, db_task=db_task)
    record_event(db, "task.delete", actor_uid=current_user.id,
                 target_type="task", target_id=task_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
