"""巡检路线领域服务：迁移同步来的待办按航次迁移校验凭据定位实际航次后继续审核。

审核员看到的路线内容来自待办记录；真正受理的对象是待办上登记的“实际采用航次”。
凭据只由航次身份派生，回退后归档里仍能用同一凭据找回这条航次。
"""

from __future__ import annotations

from typing import Any

from app.services import voyages
from app.services.base import BaseModuleService
from app.store import store


class RouteService(BaseModuleService):
    MODULE = "route"
    ENTITY = "巡检路线"
    OPERATION_TERM = "确认路线"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "路线名称", "包含航段", "巡检周期", "优先级", "登记编号", "负责人", "附注",
        "航次编号", "实际采用航次", "航次迁移校验", "办理状态", "审核通过时间",
    ]
    REQUIRED_FIELDS = ["路线名称", "包含航段", "巡检周期"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认路线": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def list_entries(self, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        items, total = super().list_entries(**kwargs)
        pending = [
            item for item in items
            if item.get("审核来源") == "航次迁移" and item.get("航次迁移校验")
        ]
        # 审核员看到的“办理状态”按凭据取航次最新修订，而不是迁移时的快照；
        # 审核员自己的 status / 审核结论不被覆盖。
        for item in pending:
            row, _reason = voyages.lookup_for_display(item)
            if row is not None:
                item["办理状态"] = row.get("办理状态")
                item["最新办理时间"] = row.get("修订时间")
                item["最新修订序号"] = _revision(row)
            item["审核凭据核对"] = "可回退" if row is not None else "凭据未命中"
            item["办理续接"] = item.get("审核通过时间") or item.get("轨迹时间")
        return items, total

    def _run_action(self, entry_id: int, action: str, rows=None) -> tuple[dict[str, Any] | None, str]:
        current = store.rows(self.MODULE) if rows is None else rows
        task = next((row for row in current if row.get("id") == entry_id), None)
        if task is None:
            return super()._run_action(entry_id, action, rows)
        is_migrated = task.get("审核来源") == "航次迁移"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        voyage = None
        if is_migrated and action in ("确认路线", "提交确认"):
            # 受理对象是凭据指向的实际采用航次；找不到就明确拒绝，避免审错航次。
            voyage, reason = voyages.resolve_route_task(task)
            if voyage is None:
                return None, reason

        entry, message = super()._run_action(entry_id, action, rows)
        if entry is None:
            return None, message
        if is_migrated:
            # 受理结果回写到待办：凭据、实际航次、原通过时间保持可追溯。
            entry["实际采用航次"] = task.get("实际采用航次") or task.get("航次编号")
            entry["航次迁移校验"] = task.get("航次迁移校验")
            entry["审核通过时间"] = (
                _text(task.get("审核通过时间")) or _text(task.get("轨迹时间"))
            )
            entry["审核决定时间"] = voyages._now()
            if action == "确认路线":
                entry["审核结论"] = "通过"
                entry["审核续接"] = f"沿用原通过时间 {entry['审核通过时间']}"
            elif action == "撤回记录":
                entry["审核结论"] = "撤回"
            else:
                entry["审核结论"] = "待审核"
        return entry, message


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _revision(row: dict[str, Any]) -> Any:
    return row.get("revision") or row.get("修订序号")
