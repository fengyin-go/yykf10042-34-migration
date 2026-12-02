"""航次迁移/回退的正反例回归：直接对着旧库文件验证领域服务的行为。

运行：cd backend && .venv/bin/python tests/test_voyage_migration.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("WORKBENCH_DB", str(Path(tempfile.mkdtemp()) / "voyages.sqlite3"))

from app.seed import SEED_ROWS  # noqa: E402
from app.services import service_for  # noqa: E402

V28 = {
    "id": 1, "status": "待确认", "pending": True, "abnormal": False,
    "船舶名称": "海巡89", "轨迹时间": "2026-12-01T09:10", "途经航段": "X6",
    "航速节数": "12", "登记编号": "V28", "负责人": "甲", "附注": "旧库原文",
}
V29 = {
    "id": 2, "status": "草稿", "pending": True, "abnormal": False,
    "船舶名称": "海巡89", "轨迹时间": "2026-12-01T11:10", "途经航段": "X7",
    "航速节数": "14", "登记编号": "V29", "负责人": "乙", "附注": "旧库原文",
}


def fresh_db() -> None:
    """每个用例从同一份旧库结构重建；服务持有的是同一个 store 单例。"""
    from app.store import store

    with sqlite3.connect(store.path) as db:
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall():
            db.execute(f'DROP TABLE "{name}"')
        db.execute("CREATE TABLE modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)")
        for module, rows in SEED_ROWS.items():
            db.execute(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                (module, json.dumps(rows, ensure_ascii=False)),
            )
        db.execute(
            "INSERT OR REPLACE INTO modules VALUES ('vessel',?)",
            (json.dumps([V28, V29], ensure_ascii=False),),
        )
        db.execute(
            "INSERT OR REPLACE INTO modules VALUES ('route',?)",
            (json.dumps([], ensure_ascii=False),),
        )


def identities(service) -> dict:
    """旧航次的原编号与时间；迁移不得改写它们。"""
    return {
        row["id"]: (row["登记编号"], row["轨迹时间"])
        for row in service.list_entries(size=50)[0]
    }


def test_upgrade_two_same_name_voyages() -> None:
    fresh_db()
    vessel, route = service_for("vessel"), service_for("route")
    before = identities(vessel)
    summary = vessel.migrate_voyages()
    assert summary["migrated"] == 2 and not summary["failures"]

    status = vessel.voyage_status()
    records = {row["航次编号"]: row for row in status["records"]}
    assert records["V28"]["轨迹时间"] == "2026-12-01T09:10"
    assert records["V29"]["轨迹时间"] == "2026-12-01T11:10"
    assert records["V28"]["办理状态"] == "待确认"
    assert records["V29"]["办理状态"] == "草稿"
    assert records["V28"]["航次迁移校验"] != records["V29"]["航次迁移校验"]

    # 经过 X6 的航次同步成路线审核待办，并带上可回退凭据与原通过时间。
    tasks = [row for row in route.list_entries(size=99)[0] if row.get("审核来源") == "航次迁移"]
    assert len(tasks) == 1
    task = tasks[0]
    assert task["航次编号"] == "V28"
    assert task["航次迁移校验"] == records["V28"]["航次迁移校验"]
    assert task["审核通过时间"] == "2026-12-01T09:10"

    # 编号、时间与办理状态都不因迁移改变。
    assert identities(vessel) == before


def test_interleaved_correction_then_audit() -> None:
    fresh_db()
    vessel, route = service_for("vessel"), service_for("route")
    vessel.migrate_voyages()
    task = [row for row in route.list_entries(size=99)[0] if row.get("审核来源") == "航次迁移"][0]

    observations = []

    def correct() -> None:
        for action in ("提交确认", "确认轨迹"):
            vessel.run_action(1, action)
            time.sleep(0.01)

    def audit_watch() -> None:
        for _ in range(6):
            row = [r for r in route.list_entries(size=99)[0] if r["id"] == task["id"]][0]
            observations.append((row["办理状态"], row["最新修订序号"]))
            time.sleep(0.01)

    threads = [threading.Thread(target=correct), threading.Thread(target=audit_watch)]
    [thread.start() for thread in threads]
    [thread.join() for thread in threads]

    assert observations[-1][0] == "已确认"
    entry = vessel.get_entry(1)
    assert entry["status"] == "已确认" and entry["最新办理结果"] == "已确认"
    assert entry["登记编号"] == "V28" and entry["轨迹时间"] == "2026-12-01T09:10"

    # 审核按凭据找到实际采用的历史航次，并沿用原通过时间继续办理。
    result = route.run_action(task["id"], "确认路线")
    assert result[1] == "巡检路线已确认路线"
    reviewed = [r for r in route.list_entries(size=99)[0] if r["id"] == task["id"]][0]
    assert reviewed["status"] == "已确认" and reviewed["审核结论"] == "通过"
    assert reviewed["审核通过时间"] == "2026-12-01T09:10"
    assert reviewed["实际采用航次"] == "V28"

    # 已成功受理的更正没有变成第二个航次。
    status = vessel.voyage_status()
    assert status["voyages"] == 2
    assert [row["航次编号"] for row in status["records"]] == ["V28", "V29"]


def test_repeat_migrate_and_rollback_keeps_correction() -> None:
    fresh_db()
    vessel, route = service_for("vessel"), service_for("route")
    before = identities(vessel)
    vessel.migrate_voyages()
    route.run_action(
        [row for row in route.list_entries(size=99)[0] if row.get("审核来源") == "航次迁移"][0]["id"],
        "确认路线",
    )
    assert vessel.run_action(2, "提交确认")[0] is not None

    assert vessel.migrate_voyages()["migrated"] == 0        # 重复迁移：无新增航次
    assert vessel.rollback_voyages()["state"] == "legacy"
    assert identities(vessel) == before                      # 旧编号/时间不变
    # 切换期间受理的更正仍在旧入口可查（状态是更正后的结果）。
    view = vessel.get_entry(2)
    assert view["status"] == "待确认" and view["最新办理结果"] == "待确认"
    assert view["航次迁移校验"] == "VMP-07c2c4e97d58734d"

    summary = vessel.migrate_voyages()
    assert summary["migrated"] == 2                           # 回退后再迁仍是同一批航次
    vessel.rollback_voyages()
    status = vessel.voyage_status()
    assert status["state"] == "legacy"
    assert identities(vessel) == before
    assert all(row["航次编号"] not in (None, "") for row in vessel.list_entries(size=50)[0])


def test_credential_survives_rollback() -> None:
    fresh_db()
    vessel = service_for("vessel")
    vessel.migrate_voyages()
    v29 = next(row for row in vessel.voyage_status()["records"] if row["航次编号"] == "V29")
    credential = v29["航次迁移校验"]
    assert vessel.lookup_credential(credential, "V29")[0]["轨迹时间"] == "2026-12-01T11:10"

    vessel.rollback_voyages()
    assert vessel.voyage_status()["state"] == "legacy"
    found, reason = vessel.lookup_credential(credential, "V29")
    assert found is not None, reason
    assert found["航次编号"] == "V29" and found["航次迁移校验"] == credential
    assert found["办理状态"] == "草稿"


if __name__ == "__main__":
    for name, case in sorted(globals().items()):
        if name.startswith("test_") and callable(case):
            case()
            print(f"ok  {name}")
