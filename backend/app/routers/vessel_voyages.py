"""航次迁移/回退入口：只负责 HTTP 契约，业务判断留在船舶轨迹领域服务。"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException

from app.schemas import ActionResult
from app.services import service_for

router = APIRouter(prefix="/api/vessel", tags=["航次迁移"])


def _vessel():
    service = service_for("vessel")
    if service is None:
        raise HTTPException(status_code=404, detail="未知业务模块：vessel")
    return service


@router.get("/voyages/status")
def voyage_status() -> dict:
    """航次记录、修订、待办与最近一次迁移/回退凭据。"""
    return _vessel().voyage_status()


@router.post("/voyages/migrate")
def migrate_voyages() -> ActionResult:
    """把旧整表记录迁成可独立更新的航次记录（可重复执行）。"""
    summary = _vessel().migrate_voyages()
    return ActionResult(ok=True, message=f"航次迁移完成：{summary['migrated']} 条新增，{summary['kept']} 条已有", entry=summary)


@router.get("/voyages/credential")
def credential_lookup(credential: str, voyage: str = "") -> dict:
    """按迁移校验凭据找回实际采用的历史航次；可再指定航次编号加以区分。"""
    row, reason = _vessel().lookup_credential(credential, voyage)
    if row is None:
        raise HTTPException(status_code=404, detail=reason)
    return {
        "voyage_id": row.get("voyage_id"),
        "航次编号": row.get("航次编号"),
        "航次迁移校验": row.get("航次迁移校验"),
        "修订序号": row.get("修订序号"),
        "船舶名称": row.get("船舶名称"),
        "轨迹时间": row.get("轨迹时间"),
        "途经航段": row.get("途经航段"),
        "办理状态": row.get("办理状态"),
        "迁出批次": row.get("迁出批次"),
        "迁出时间": row.get("迁出时间"),
        "档案来源": row.get("归档原因") or "航次记录",
    }


@router.post("/voyages/rollback")
def rollback_voyages() -> ActionResult:
    """撤掉独立航次表并归档，保留旧入口与切换期已受理的更正。"""
    summary = _vessel().rollback_voyages()
    return ActionResult(ok=True, message=f"已回退到旧整表入口：{summary['rows_archived']} 行归档", entry=summary)
