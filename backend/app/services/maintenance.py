"""维修记录领域服务：确认维修消耗备件后更新备件现有数量，关联故障上报。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class MaintenanceService(BaseModuleService):
    MODULE = "maintenance"
    ENTITY = "维修记录"
    OPERATION_TERM = "确认维修"
    LIST_FIELDS = ["维修日期", "维修内容", "更换部件", "维修人员", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["维修日期", "维修内容", "更换部件"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认维修": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def consume_spare(self, part_name: str) -> bool:
        """维修更换部件后扣减备件存量。"""
        spare_rows = store.rows("sparepart")
        for s in spare_rows:
            if s.get("备件名称") == part_name and s.get("status") == "已确认":
                qty = int(s.get("现有数量", 0))
                if qty > 0:
                    s["现有数量"] = str(qty - 1)
                    return True
        return False

    def _run_action(
        self, entry_id: int, action: str, rows=None
    ) -> tuple[dict[str, Any] | None, str]:
        current = store.rows(self.MODULE) if rows is None else rows
        entry = next((row for row in current if row.get("id") == entry_id), None)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if target == "已确认":
            part = str(entry.get("更换部件", ""))
            if part:
                consumed = self.consume_spare(part)
                if not consumed:
                    entry["abnormal"] = True
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        return entry, f"{self.ENTITY}已{action}"
