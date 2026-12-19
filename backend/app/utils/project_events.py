"""cmd_820 (d)/§15: 案件新設の webhook(旗 PROJECT_CREATED_WEBHOOK・既定 off=何も飛ばさぬ)。
既存の webhook_sender(CALENDAR_WEBHOOK_URL/SECRET・HMAC 署名・5xx のみ再送・例外は伝えぬ)をそのまま使う。
payload は ID・名・client_ref+最小限のみ(description・予算・日付・色・作成者名は載せぬ)。例外は呼び手へ伝えぬ。"""
import os
from typing import Iterable


def _on() -> bool:
    return (os.getenv("PROJECT_CREATED_WEBHOOK") or "").strip().lower() in ("1", "true", "on", "yes")


def _val(x):
    return x.value if hasattr(x, "value") else x


def project_created_payload(project, source: str) -> dict:
    return {
        "project_id": project.id, "name": project.name, "client_ref": project.client_ref,
        "display_status": _val(project.display_status), "status": _val(project.status), "phase": project.phase,
        "source": source, "created_at": project.created_at.isoformat() if project.created_at else None,
    }


def notify_project_created(project, source: str = "api") -> None:
    """新設が確定(commit 済み)した案件 1 件を知らせる。旗 off は即 return。"""
    if not _on():
        return
    try:
        from .webhook_sender import send_webhook_in_thread
        send_webhook_in_thread("project.created", project_created_payload(project, source))
    except Exception:
        pass


def notify_projects_created(projects: Iterable, source: str) -> None:
    for p in projects:
        notify_project_created(p, source)
