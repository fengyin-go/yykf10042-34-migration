"""巡检报告领域服务：确认后异常项数>0自动触发故障上报检查，关联巡检路线和航标。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class InspectionService(BaseModuleService):
    MODULE = "inspection"
    ENTITY = "巡检报告"
    OPERATION_TERM = "确认报告"
    LIST_FIELDS = ["报告日期", "巡检路线", "巡检结果", "异常项数", "登记编号", "负责人", "附注"]
    REQUIRED_FIELDS = ["报告日期", "巡检路线", "巡检结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认报告": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def linked_beacon_count(self, route_name: str) -> int:
        """通过巡检路线→航段→航标链，返回该路线下航标数量。"""
        route_rows = store.rows("route")
        waterway_names = []
        for r in route_rows:
            if r.get("路线名称") == route_name:
                segments = str(r.get("包含航段", ""))
                waterway_names = [s.strip() for s in segments.split(",") if s.strip()]
                break
        if not waterway_names:
            return 0
        beacon_rows = store.rows("beacon")
        return sum(1 for b in beacon_rows
                   if b.get("所属航道") in waterway_names and b.get("status") == "已确认")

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
            count = self.linked_beacon_count(str(entry.get("巡检路线", "")))
            entry["异常项数"] = int(entry.get("异常项数") or 0)
            entry["abnormal"] = entry["异常项数"] > 0
        entry["status"] = target
        entry["pending"] = target not in ("已确认", self.STATUS_ORDER[-1])
        return entry, f"{self.ENTITY}已{action}"
