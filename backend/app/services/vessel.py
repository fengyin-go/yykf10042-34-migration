"""船舶轨迹领域服务：旧 JSON 仍可读写，每次受理都同步落一条独立航次修订。

迁移/回退入口在这里以领域动作暴露，路由层不做业务判断。旧编号、轨迹时间和
办理状态永不因迁移改写；更正只追加修订，航次身份（``voyage_id``）保持不变。
"""

from __future__ import annotations

from typing import Any

from app.services import voyages
from app.services.base import BaseModuleService
from app.store import store


class VesselService(BaseModuleService):
    MODULE = "vessel"
    ENTITY = "船舶轨迹"
    OPERATION_TERM = "确认轨迹"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "船舶名称", "轨迹时间", "途经航段", "航速节数", "登记编号", "负责人", "附注",
        "航次编号",
    ]
    REQUIRED_FIELDS = ["船舶名称", "轨迹时间", "途经航段"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认轨迹": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(**kwargs)
        if items:
            index = voyages.credentials_index()
            for item in items:
                row = index.get(voyages.voyage_key(item))
                if row is None:
                    continue
                item["航次编号"] = row.get("航次编号")
                item["航次迁移校验"] = row.get("航次迁移校验")
                item["迁移批次"] = row.get("迁出批次")
                item["迁移时间"] = row.get("迁出时间")
                item["最新修订序号"] = row.get("修订序号")
                item["最新办理时间"] = row.get("修订时间")
        return items, total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        return voyages.entry_fields(entry) if entry is not None else None

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        token = voyages.begin_journal()
        try:
            with store.edit(self.MODULE) as rows:
                entry, missing = super()._create_entry(values, rows)
                if entry is not None:
                    voyages.journal_create(store.transaction_db(), entry)
        finally:
            voyages.end_journal(token)
        return entry, missing

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        token = voyages.begin_journal()
        try:
            with store.edit(self.MODULE) as rows:
                entry, message = super()._run_action(entry_id, action, rows)
                if entry is not None:
                    voyages.journal_action(store.transaction_db(), entry)
        finally:
            voyages.end_journal(token)
        return entry, message

    def migrate_voyages(self) -> dict[str, Any]:
        return voyages.migrate()

    def rollback_voyages(self) -> dict[str, Any]:
        return voyages.rollback()

    def voyage_status(self) -> dict[str, Any]:
        return voyages.status()

    def lookup_credential(self, credential: str, requested: str = "") -> tuple[dict[str, Any] | None, str]:
        return voyages.credential_lookup(credential, requested)
