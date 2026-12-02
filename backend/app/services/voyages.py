"""船舶轨迹航次记录：把整模块 JSON 迁出为可逐航次更新的表，并保留迁移/回退历史。

存量 ``modules.vessel`` 仍然保存整份 JSON，是旧页面和回退入口的事实来源。
迁移只是把每条记录复制成 ``__voyage_catalog`` 中的一行，并按 ``voyage_id`` 逐次
追加 ``__voyage_revisions``。更正先写当前 JSON（旧入口立即可见），再写当前航次
，两者在同一 SQLite 事务里提交，因此不存在只更新一半的状态。

迁移校验凭据（``航次迁移校验``）只由航次身份派生，不随内容更正变化：
它既能指向被迁出的历史航次，也能在回退后从归档里重新找到同一航次。
"""

from __future__ import annotations

from contextlib import closing
from contextvars import ContextVar
from datetime import datetime
import hashlib
import json
import re
import sqlite3
from typing import Any

from app.store import store

MODULE = "vessel"

UNAVAILABLE = "回退状态下航次独立记录已归档，更正写入旧入口，迁移时再补齐修订"

_active: ContextVar[str | None] = ContextVar("vessel_journal", default=None)


def begin_journal() -> ContextVar:
    """标注“当前正在船舶轨迹写事务内”，返回 token 供调用方 finally 复位。"""
    return _active.set(MODULE)


def end_journal(token: ContextVar) -> None:
    _active.reset(token)


def module_rows(module: str) -> list[dict[str, Any]]:
    """取可写的模块记录视图。

    在船舶轨迹的 ``edit_db`` 事务里，``store.rows`` 会把其它模块的记录读进
    当前事务并在提交时一起写回，所以航次落账可以和旧 JSON 同事务、无锁等待。
    """
    if _active.get() != MODULE:
        raise RuntimeError("航次记账必须在船舶轨迹写事务内执行")
    return store.rows(module)

# 业务字段 -> 航次表列名。列名直接使用中文，查询和导出不需要再做翻译。
FIELD_COLUMNS = [
    ("船舶名称", "船舶名称"),
    ("轨迹时间", "轨迹时间"),
    ("途经航段", "途经航段"),
    ("航速节数", "航速节数"),
    ("登记编号", "航次登记编号"),
    ("负责人", "负责人"),
    ("附注", "附注"),
    ("status", "办理状态"),
    ("pending", "待处理"),
    ("abnormal", "异常"),
]

VALUE_COLUMNS = [column for _, column in FIELD_COLUMNS]
EXTRA_COLUMNS = [
    "voyage_id",
    "航次编号",
    "航次迁移校验",
    "迁出批次",
    "迁出时间",
    "首次收录时间",
    "收录时间",
    "修订序号",
    "修订时间",
    "变更来源",
]
ALL_COLUMNS = ["voyage_id"] + EXTRA_COLUMNS[1:] + VALUE_COLUMNS

COLUMN_TYPES = {
    "voyage_id": "TEXT PRIMARY KEY",
    "航次编号": "TEXT NOT NULL DEFAULT ''",
    "航次迁移校验": "TEXT NOT NULL DEFAULT ''",
    "迁出批次": "TEXT NOT NULL DEFAULT ''",
    "迁出时间": "TEXT NOT NULL DEFAULT ''",
    "首次收录时间": "TEXT NOT NULL DEFAULT ''",
    "收录时间": "TEXT NOT NULL DEFAULT ''",
    "修订序号": "INTEGER NOT NULL DEFAULT 1",
    "修订时间": "TEXT NOT NULL DEFAULT ''",
    "变更来源": "TEXT NOT NULL DEFAULT ''",
    "办理状态": "TEXT NOT NULL DEFAULT ''",
    "待处理": "INTEGER NOT NULL DEFAULT 0",
    "异常": "INTEGER NOT NULL DEFAULT 0",
}

CATALOG = "__voyage_catalog"
REVISIONS = "__voyage_revisions"
ARCHIVE = "__vessel_voyage_archive"
META = "__workbench_meta"


def _text(value: Any) -> str:
    return "" if value is None else str(value)


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _require_transaction(db: sqlite3.Connection | None) -> sqlite3.Connection:
    if db is None or _active.get() != MODULE:
        raise RuntimeError("航次记账必须在船舶轨迹写事务内执行")
    return db


def _revision_number(row: dict[str, Any]) -> int:
    return _int(row.get("revision")) or _int(row.get("修订序号")) or 1


def _now() -> str:
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")


def _flag(value: Any) -> int:
    return 1 if value else 0


def _quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _column_sql(primary: bool = False) -> str:
    parts = []
    for name in ALL_COLUMNS:
        kind = COLUMN_TYPES.get(name, "TEXT NOT NULL DEFAULT ''")
        if primary and name == "voyage_id":
            kind = "TEXT NOT NULL"
        parts.append(f"{_quote(name)} {kind}")
    return ", ".join(parts)


def ensure_schema(db: sqlite3.Connection) -> None:
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {META} (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    db.execute(f"CREATE TABLE IF NOT EXISTS {CATALOG} ({_column_sql()})")
    db.execute(
        f"CREATE TABLE IF NOT EXISTS {REVISIONS} ("
        + _column_sql(primary=True)
        + ', revision INTEGER NOT NULL DEFAULT 1,'
        + ' PRIMARY KEY (voyage_id, revision))'
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS voyage_credential "
        f"ON {CATALOG} (航次迁移校验)"
    )
    db.execute(
        f"CREATE INDEX IF NOT EXISTS revision_credential "
        f"ON {REVISIONS} (航次迁移校验)"
    )


def _tables_exist(db: sqlite3.Connection, names: list[str]) -> bool:
    for name in names:
        row = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        if row is None:
            return False
    return True


def _catalog_rows(db: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _tables_exist(db, [CATALOG]):
        return []
    cursor = db.execute(f"SELECT * FROM {CATALOG}")
    return [dict(zip((c[0] for c in cursor.description), row)) for row in cursor.fetchall()]


def _meta_get(db: sqlite3.Connection, key: str) -> Any:
    row = db.execute(f"SELECT value FROM {META} WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, ValueError):
        return row[0]


def _meta_set(db: sqlite3.Connection, key: str, value: Any) -> None:
    db.execute(
        f"INSERT INTO {META} VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, json.dumps(value, ensure_ascii=False)),
    )


def voyage_key(entry: dict[str, Any], generated_id: int | None = None) -> str:
    """航次身份：优先沿用旧记录的航次编号/登记编号，新建记录才生成编号。"""
    for field in ("航次编号", "登记编号"):
        value = _text(entry.get(field)).strip()
        if value:
            return value
    if generated_id is not None:
        return f"V-{generated_id:04d}"
    return f"V-{_text(entry.get('id')).strip() or 'UNKNOWN'}"


def credential_for(voyage_id: str) -> str:
    """迁移校验凭据：仅由航次身份派生，内容更正不会改变它。"""
    digest = hashlib.sha256(f"VMP|{voyage_id}".encode("utf-8")).hexdigest()
    return f"VMP-{digest[:16]}"


def segments(text: Any) -> list[str]:
    return [part for part in re.split(r"[,，、;；/|\s]+", _text(text)) if part]


def uses_x6(text: Any) -> bool:
    """巡检路线是否经过 X6 航段（按完整航段编号比较，避免 X60 误命中）。"""
    return any(part.casefold() == "x6" for part in segments(text))


def _base_values(entry: dict[str, Any], generated_id: int | None = None) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for field, column in FIELD_COLUMNS:
        values[column] = (
            _flag(entry.get(field)) if column in ("待处理", "异常") else _text(entry.get(field))
        )
    voyage_id = voyage_key(entry, generated_id)
    values["voyage_id"] = voyage_id
    values["航次编号"] = _text(entry.get("航次编号")) or voyage_id
    values["航次迁移校验"] = _text(entry.get("航次迁移校验")) or credential_for(voyage_id)
    return values


def _revision_values(row: dict[str, Any], revision: int, source: str) -> dict[str, Any]:
    values = {name: row.get(name, "") for name in ALL_COLUMNS}
    values["voyage_id"] = row["voyage_id"]
    values["航次编号"] = row.get("航次编号") or row["voyage_id"]
    values["航次迁移校验"] = row.get("航次迁移校验") or credential_for(row["voyage_id"])
    values["修订序号"] = revision
    values["修订时间"] = row.get("修订时间") or _now()
    values["变更来源"] = source
    if not values.get("收录时间"):
        values["收录时间"] = _now()
    for name in ("待处理", "异常"):
        values[name] = _int(values.get(name))
    return values


def _current_row(db: sqlite3.Connection, voyage_id: str) -> dict[str, Any] | None:
    cursor = db.execute(f"SELECT * FROM {CATALOG} WHERE voyage_id=?", (voyage_id,))
    record = cursor.fetchone()
    if record is None:
        return None
    return dict(zip((column[0] for column in cursor.description), record))


def _upsert_catalog(
    db: sqlite3.Connection,
    values: dict[str, Any],
    *,
    stamp_migration: bool = False,
) -> dict[str, Any]:
    """写入航次当前行并返回落库结果。

    迁移批次/时间是“首次迁出”的凭据，已有航次一律保留（即使回退后重新迁移
    也沿用第一次的批次）；``stamp_migration=True`` 表示这次由迁移写入。
    其它字段只接受比目录更新的修订，避免把较旧的快照盖到已受理的更正上。
    """
    voyage_id = values["voyage_id"]
    current = _current_row(db, voyage_id)
    merged = dict(values)
    if current is None:
        for name in ("首次收录时间", "收录时间"):
            merged[name] = merged.get(name) or _now()
    else:
        for name in ("首次收录时间", "迁出批次", "迁出时间"):
            # 迁移批次/时间是首次迁出的凭据，一旦落库不再改；回退重迁也沿用。
            merged[name] = current.get(name) or merged.get(name) or ""
        if not _int(merged.get("修订序号")) or _int(merged.get("修订序号")) <= _int(
            current.get("修订序号")
        ):
            # 快照不新：沿用目录里的办理结果（以已提交的受理为准）。
            for name in VALUE_COLUMNS:
                merged[name] = current.get(name)
            merged["办理状态"] = current.get("办理状态")
            merged["修订序号"] = current.get("修订序号")
            merged["修订时间"] = current.get("修订时间")
            merged["变更来源"] = current.get("变更来源")
        if stamp_migration and not merged.get("迁出批次"):
            merged["迁出批次"] = values.get("迁出批次") or ""
            merged["迁出时间"] = values.get("迁出时间") or ""
    columns = ALL_COLUMNS
    placeholders = ",".join("?" for _ in columns)
    db.execute(
        f"INSERT INTO {CATALOG} ({','.join(_quote(c) for c in columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT(voyage_id) DO UPDATE SET "
        + ",".join(f"{_quote(c)}=excluded.{_quote(c)}" for c in columns if c != "voyage_id"),
        [merged.get(name) for name in columns],
    )
    return merged


def _insert_revision(
    db: sqlite3.Connection,
    row: dict[str, Any],
    revision: int,
    source: str,
) -> None:
    values = _revision_values(row, revision, source)
    columns = ALL_COLUMNS + ["revision"]
    placeholders = ",".join("?" for _ in columns)
    db.execute(
        f"INSERT INTO {REVISIONS} ({','.join(_quote(c) for c in columns)}) "
        f"VALUES ({placeholders}) ON CONFLICT(voyage_id, revision) DO NOTHING",
        [values.get(name) for name in ALL_COLUMNS] + [revision],
    )


def _next_revision(db: sqlite3.Connection, voyage_id: str) -> int:
    row = db.execute(
        f"SELECT COALESCE(MAX(revision), 0) FROM {REVISIONS} WHERE voyage_id=?",
        (voyage_id,),
    ).fetchone()
    return int(row[0] or 0) + 1


def _row_for_entry(db: sqlite3.Connection, entry: dict[str, Any], generated_id: int | None = None) -> dict[str, Any]:
    """以目录中最新的航次记录为准；目录尚未迁移时，用传入的旧记录构行。"""
    voyage_id = voyage_key(entry, generated_id)
    if _tables_exist(db, [CATALOG]):
        cursor = db.execute(f"SELECT * FROM {CATALOG} WHERE voyage_id=?", (voyage_id,))
        record = cursor.fetchone()
        if record is not None:
            return dict(zip((c[0] for c in cursor.description), record))
    row = _base_values(entry, generated_id)
    row["迁出批次"] = ""
    row["迁出时间"] = ""
    row["首次收录时间"] = _now()
    row["收录时间"] = _now()
    row["修订序号"] = 1
    row["修订时间"] = _now()
    row["变更来源"] = "旧库原文"
    return row


def _task_fields() -> list[str]:
    return [
        "航次编号", "航次登记编号", "船舶名称", "轨迹时间", "途经航段",
        "审核开始时间", "审核通过时间", "实际采用航次", "采用路线",
        "航次迁移校验", "迁移批次", "迁移时间", "办理状态", "审核来源",
    ]


def _route_task_row(route: list[dict[str, Any]], voyage_id: str) -> dict[str, Any] | None:
    """找同一航次的迁移待办。

    只认“审核来源=航次迁移”的记录：老库中人工登记的普通路线即使登记编号
    与航次号相同，也不会被迁移改写。
    """
    for row in route:
        if row.get("航次编号") == voyage_id and row.get("审核来源") == "航次迁移":
            return row
    return None


def _task_fields_for(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "航次编号": _text(row.get("voyage_id")),
        "航次登记编号": _text(row.get("航次登记编号")),
        "船舶名称": _text(row.get("船舶名称")),
        "轨迹时间": _text(row.get("轨迹时间")),
        "途经航段": _text(row.get("途经航段")),
        "审核开始时间": _text(row.get("轨迹时间")),
        "审核通过时间": _text(row.get("轨迹时间")),
        "实际采用航次": _text(row.get("voyage_id")),
        "采用路线": _text(row.get("途经航段")),
        "航次迁移校验": _text(row.get("航次迁移校验")) or credential_for(_text(row.get("voyage_id"))),
        "迁移批次": _text(row.get("迁出批次")),
        "迁移时间": _text(row.get("迁出时间")),
        "办理状态": _text(row.get("办理状态")),
        "审核来源": "航次迁移",
    }


def _save_task(fields: dict[str, Any], *, create: bool) -> dict[str, Any] | None:
    """维护航次审核待办；``create=False`` 时只更新已有待办，绝不新增。"""
    segments_text = _text(fields.get("途经航段"))
    if not uses_x6(segments_text):
        return None
    voyage_id = _text(fields["航次编号"])
    credential = _text(fields.get("航次迁移校验")) or credential_for(voyage_id)
    base = module_rows("route")
    existing = _route_task_row(base, voyage_id)
    legacy_match = None
    if existing is None:
        legacy_match = next(
            (
                row for row in base
                if _text(row.get("航次编号")) == voyage_id
                and row.get("审核来源") != "航次迁移"
            ),
            None,
        )
    if existing is None and not create:
        # 受理/更正只沿既有待办续办；待办被回退环境接管时不补建，避免冒出第二笔。
        return None
    if existing is None and legacy_match is not None:
        # 旧库若已有同名船的审核待办，就地补全航次字段，不产生第二个航次/第二条路线。
        existing = legacy_match
    if existing is None:
        task_id = max((_int(row.get("id")) for row in base), default=0) + 1
        task = {
            "id": task_id,
            "status": "待审核",
            "pending": True,
            "abnormal": False,
            "路线名称": f"待审核航次 {voyage_id} 途经航段",
            "包含航段": segments_text,
            "巡检周期": "随航次",
            "优先级": "高",
            "登记编号": f"ROUTE-{voyage_id}",
            "负责人": "路线审核台",
            "附注": "由船舶轨迹航次迁移同步",
            "审核来源": "航次迁移",
        }
        task.update({key: fields.get(key, "") for key in _task_fields()})
        task["审核结论"] = ""
        task["审核通过时间"] = task["审核通过时间"] or task["轨迹时间"]
        base.append(task)
        return task
    existing.update({key: fields.get(key, "") for key in _task_fields()})
    existing.setdefault("路线名称", f"待审核航次 {voyage_id} 途经航段")
    existing["包含航段"] = segments_text
    existing["优先级"] = "高"
    existing["审核来源"] = "航次迁移"
    return existing


def _resolve_voyage(db: sqlite3.Connection, credential: str, requested: str = "") -> tuple[dict[str, Any] | None, str]:
    """按迁移校验凭据（必要时再用审核员指定的航次编号）找到实际采用的历史航次。"""
    credential = credential.strip()
    requested = requested.strip()
    found: list[dict[str, Any]] = []
    if _tables_exist(db, [CATALOG]):
        cursor = db.execute(f"SELECT * FROM {CATALOG}")
        found = [dict(zip((c[0] for c in cursor.description), r)) for r in cursor.fetchall()]
    if not found and _tables_exist(db, [ARCHIVE]):
        cursor = db.execute(
            f"SELECT row_json FROM {ARCHIVE} ORDER BY id DESC"
        )
        for encoded in cursor.fetchall():
            try:
                found.append(json.loads(encoded[0]))
            except (TypeError, ValueError):
                continue
    if not found:
        with closing(store.connect()) as legacy_db:
            found = [dict(row) for row in store.read(legacy_db, MODULE)]
    # 凭据优先：回退后记录里可能不再有航次编号，但凭据始终由航次身份派生。
    if credential:
        matches = [row for row in found if _text(row.get("航次迁移校验")) == credential]
        if not matches:
            return None, "迁移校验凭据未命中，请核对凭据或手动指定实际采用航次"
    else:
        matches = found
    if requested:
        matches = [
            row for row in matches
            if _text(row.get("voyage_id") or row.get("航次编号")) == requested
        ]
        if not matches:
            return None, f"凭据与航次 {requested} 不匹配"
    latest = max(matches, key=_revision_number)
    return latest, ""


def lookup_for_display(task: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """只读凭据解析：列表/详情展示最新办理结果，不开启写事务。"""
    args = (
        _text(task.get("航次迁移校验")),
        _text(task.get("实际采用航次") or task.get("航次编号")),
    )
    with closing(store.connect()) as db:
        return _resolve_voyage(db, *args)


def resolve_route_task(task: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    """供路线审核动作调用：按凭据定位实际采用的历史航次。

    若调用方已经持有 route 的写事务，就复用同一连接，保证凭据解析和审核受理
    看到的是同一份已提交状态；SQLite 的写锁也保证期间不会有更正插进来。
    """
    db = store.transaction_db()
    args = (
        _text(task.get("航次迁移校验")),
        _text(task.get("实际采用航次") or task.get("航次编号")),
    )
    if db is not None:
        return _resolve_voyage(db, *args)
    with closing(store.connect()) as fresh_db:
        return _resolve_voyage(fresh_db, *args)


def sync_correction(
    db: sqlite3.Connection,
    entry: dict[str, Any],
    *,
    source: str,
) -> dict[str, Any]:
    """在当前事务内写航次当前行和一条修订；调用方负责同时写入旧 JSON。

    回退后（独立航次表已被撤掉）更正仍写入旧 JSON，但不再私自建表，状态
    保持 ``legacy``，等下一次迁移时再由旧记录重新迁出。
    """
    _require_transaction(db)
    if not _tables_exist(db, [CATALOG]):
        return {"state": "legacy", "message": UNAVAILABLE}
    ensure_schema(db)
    voyage_id = voyage_key(entry)
    fresh = _row_for_entry(db, entry)
    fresh.update(_base_values(entry))
    fresh["voyage_id"] = voyage_id
    fresh["航次编号"] = _text(entry.get("航次编号")) or voyage_id
    fresh["航次迁移校验"] = _text(fresh.get("航次迁移校验")) or credential_for(voyage_id)
    fresh["修订时间"] = _now()
    fresh["收录时间"] = _now()
    fresh["变更来源"] = source
    revision = _next_revision(db, voyage_id)
    fresh["修订序号"] = revision
    _upsert_catalog(db, fresh)
    _insert_revision(db, fresh, revision, source)
    _save_task(_task_fields_for(fresh), create=False)
    return fresh


def journal_create(db: sqlite3.Connection, entry: dict[str, Any]) -> dict[str, Any]:
    """登记新航次：第一条修订，同时把迁移校验凭据写回旧记录。"""
    _require_transaction(db)
    entry_id = _int(entry.get("id"))
    voyage_id = voyage_key(entry, entry_id)
    entry["航次编号"] = entry.get("航次编号") or voyage_id
    entry["航次迁移校验"] = credential_for(voyage_id)
    if not _tables_exist(db, [CATALOG]):
        return {"state": "legacy", "message": UNAVAILABLE}
    row = _base_values(entry, entry_id)
    row["迁出批次"] = ""
    row["迁出时间"] = ""
    row["首次收录时间"] = _now()
    row["收录时间"] = _now()
    row["修订序号"] = 1
    row["修订时间"] = _now()
    row["变更来源"] = "航次登记"
    _upsert_catalog(db, row, stamp_migration=True)
    _insert_revision(db, row, 1, "航次登记")
    _save_task(_task_fields_for(row), create=True)
    return row


def journal_action(db: sqlite3.Connection, entry: dict[str, Any]) -> dict[str, Any]:
    return sync_correction(db, entry, source="航次办理")


def migrate() -> dict[str, Any]:
    """把旧库中每条航次复制成独立记录；逐行短事务，允许期间受理更正。"""
    token = begin_journal()
    try:
        return _migrate()
    finally:
        end_journal(token)


def _migrate() -> dict[str, Any]:
    started = _now()
    batch = f"MB-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    with store.write() as db:
        ensure_schema(db)
    legacy = [dict(row) for row in store.rows(MODULE)]
    migrated = 0
    skipped = 0
    tasks = 0
    failures: list[dict[str, Any]] = []
    for snapshot in legacy:
        entry_id = _int(snapshot.get("id"))
        voyage_id = voyage_key(snapshot, entry_id)
        try:
            with store.edit_db(MODULE) as (db, records):
                ensure_schema(db)
                live = next((row for row in records if _int(row.get("id")) == entry_id), None)
                if live is None:
                    skipped += 1
                    continue
                existing = db.execute(
                    f"SELECT 1 FROM {CATALOG} WHERE voyage_id=?", (voyage_id,)
                ).fetchone()
                credential = credential_for(voyage_id)
                if existing:
                    # 重复迁移：不新增航次、不覆盖更晚的修订，只补回滚时丢失的批次凭据。
                    skipped += 1
                    catalog = _row_for_entry(db, live, entry_id)
                    _upsert_catalog(
                        db,
                        {
                            **_base_values(live, entry_id),
                            "办理状态": catalog.get("办理状态"),
                            "航次迁移校验": catalog.get("航次迁移校验") or credential,
                            "迁出批次": batch,
                            "迁出时间": started,
                            "首次收录时间": _now(),
                            "收录时间": _now(),
                            "修订序号": _int(
                                db.execute(
                                    f"SELECT COALESCE(MAX(revision),1) FROM {REVISIONS} "
                                    f"WHERE voyage_id=?",
                                    (voyage_id,),
                                ).fetchone()[0]
                            ),
                            "修订时间": _now(),
                            "变更来源": "航次迁移",
                        },
                    )
                else:
                    live["航次编号"] = live.get("航次编号") or voyage_id
                    live["航次迁移校验"] = credential
                    row = _row_for_entry(db, live, entry_id)
                    row.update(_base_values(live, entry_id))
                    row["迁出批次"] = batch
                    row["迁出时间"] = started
                    row["首次收录时间"] = _now()
                    row["收录时间"] = _now()
                    row["修订序号"] = 1
                    row["修订时间"] = _now()
                    row["变更来源"] = "航次迁移"
                    _upsert_catalog(db, row, stamp_migration=True)
                    _insert_revision(db, row, 1, "航次迁移")
                    migrated += 1
                current = _row_for_entry(db, live, entry_id)
                if existing:
                    # 重复迁移：只补齐批次凭据，待办沿用回退时保留的对照字段。
                    _stamp_route_task(current["voyage_id"], batch, started)
                elif live.get("审核来源") == "航次迁移":
                    # 旧库里已标记为迁移待办的路线顺势接管，不重复建待办。
                    _stamp_route_task(current["voyage_id"], batch, started)
                elif _save_task(_task_fields_for(current), create=True) is not None:
                    tasks += 1
        except sqlite3.IntegrityError as error:
            failures.append({"id": entry_id, "voyage": voyage_id, "error": str(error)})
    finished = _now()
    summary = {
        "state": "migrated",
        "batch": batch,
        "started": started,
        "finished": finished,
        "migrated": migrated,
        "kept": skipped,
        "review_tasks": tasks,
        "failures": failures,
    }
    with store.write() as db:
        ensure_schema(db)
        _meta_set(db, "last_voyage_migration", summary)
    return summary


def rollback() -> dict[str, Any]:
    """撤掉独立航次表，恢复旧整表入口；归档保留已受理的切换期更正。"""
    token = begin_journal()
    try:
        return _rollback()
    finally:
        end_journal(token)


def _rollback() -> dict[str, Any]:
    # 用 edit_db 而不是裸写事务：回退时要一并把路线待办的只读对照字段写回。
    with store.edit_db(MODULE) as (db, _records):
        ensure_schema(db)
        archived = 0
        voyages = len(_catalog_rows(db))
        if _tables_exist(db, [ARCHIVE]):
            archived_before = _int(
                db.execute(f"SELECT COUNT(*) FROM {ARCHIVE}").fetchone()[0]
            )
        else:
            archived_before = 0
        db.execute(
            f"CREATE TABLE IF NOT EXISTS {ARCHIVE} ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "archived_at TEXT NOT NULL,"
            "reason TEXT NOT NULL,"
            "table_name TEXT NOT NULL,"
            "row_json TEXT NOT NULL)"
        )
        stamp = _now()
        pre_drop = _catalog_rows(db) if _tables_exist(db, [CATALOG]) else []
        for table in (CATALOG, REVISIONS):
            if not _tables_exist(db, [table]):
                continue
            cursor = db.execute(f"SELECT * FROM {table}")
            headers = [column[0] for column in cursor.description]
            for record in cursor.fetchall():
                row = dict(zip(headers, record))
                cursor2 = db.execute(
                    f"SELECT 1 FROM {ARCHIVE} WHERE table_name=? AND row_json=?",
                    (table, json.dumps(row, ensure_ascii=False, default=str)),
                )
                if cursor2.fetchone() is not None:
                    continue          # 重复迁移/回退：同一条历史不重复归档
                db.execute(
                    f"INSERT INTO {ARCHIVE} (archived_at, reason, table_name, row_json) "
                    "VALUES (?,?,?,?)",
                    (
                        stamp,
                        "重复迁移回退" if archived_before else "迁移回退",
                        table,
                        json.dumps(row, ensure_ascii=False, default=str),
                    ),
                )
                archived += 1
            db.execute(f"DROP TABLE {table}")
        _reset_route_snapshots(db, pre_drop, stamp)
        summary = {
            "state": "legacy",
            "rolled_back_at": stamp,
            "voyages_withdrawn": voyages,
            "rows_archived": archived,
            "archive_rows_before": archived_before,
            "batch": (_meta_get(db, "last_voyage_migration") or {}).get("batch"),
        }
        _meta_set(db, "last_voyage_rollback", summary)
    return summary


def _stamp_route_task(voyage_id: str, batch: str, stamp: str) -> bool:
    for task in module_rows("route"):
        if task.get("航次编号") == voyage_id and task.get("审核来源") == "航次迁移":
            task["迁移批次"] = batch
            task["迁移时间"] = stamp
            return True
    return False


def _reset_route_snapshots(
    db: sqlite3.Connection, catalog: list[dict[str, Any]], stamp: str
) -> None:
    """回退后把路线审核待办上的只读对照字段恢复为回退前（迁移中）的值。

    审核员已作出的状态和结论保持不动，只把“实际采用航次/办理状态/通过时间”
    这类对照字段恢复原样，旧页面因此看到的仍是切换期间受理的结果。
    """
    by_voyage = {row.get("voyage_id"): row for row in catalog}
    changed = False
    for task in module_rows("route"):
        if task.get("审核来源") != "航次迁移":
            continue
        row = by_voyage.get(task.get("航次编号"))
        if row is None:
            continue
        for field, source in (
            ("实际采用航次", "voyage_id"),
            ("航次迁移校验", "航次迁移校验"),
            ("办理状态", "办理状态"),
            ("采用路线", "途经航段"),
            ("船舶名称", "船舶名称"),
            ("轨迹时间", "轨迹时间"),
        ):
            task[field] = _text(row.get(source))
        task["回退核对时间"] = stamp
        changed = True
    return changed


def _archive_rows(db: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _tables_exist(db, [ARCHIVE]):
        return []
    cursor = db.execute(
        f"SELECT row_json, archived_at, reason, table_name FROM {ARCHIVE} ORDER BY id"
    )
    rows = []
    for encoded, archived_at, reason, table_name in cursor.fetchall():
        try:
            row = json.loads(encoded)
        except (TypeError, ValueError):
            continue
        row["归档时间"] = archived_at
        row["归档原因"] = reason
        row["归档表"] = table_name
        rows.append(row)
    return rows


def status() -> dict[str, Any]:
    with closing(store.connect()) as db:
        existing = [name for name in (CATALOG, META, ARCHIVE) if _tables_exist(db, [name])]
        migrated = CATALOG in existing
        if migrated:
            ensure_schema(db)
        rows = _catalog_rows(db) if migrated else []
        revisions = 0
        if _tables_exist(db, [REVISIONS]):
            revisions = _int(db.execute(f"SELECT COUNT(*) FROM {REVISIONS}").fetchone()[0])
        records = []
        for row in rows:
            records.append(
                {
                    "voyage_id": row.get("voyage_id"),
                    "航次编号": row.get("航次编号"),
                    "航次迁移校验": row.get("航次迁移校验")
                    or credential_for(_text(row.get("voyage_id"))),
                    "登记编号": row.get("航次登记编号"),
                    "船舶名称": row.get("船舶名称"),
                    "轨迹时间": row.get("轨迹时间"),
                    "途经航段": row.get("途经航段"),
                    "办理状态": row.get("办理状态"),
                    "status": row.get("办理状态"),
                    "修订序号": row.get("修订序号"),
                    "迁出批次": row.get("迁出批次"),
                    "迁出时间": row.get("迁出时间"),
                }
            )
        latest = _meta_get(db, "last_voyage_migration") if META in existing else None
        rollback_info = _meta_get(db, "last_voyage_rollback") if META in existing else None
        archive = _archive_rows(db) if ARCHIVE in existing else []
    return {
        "module": MODULE,
        "state": "migrated" if migrated else "legacy",
        "voyages": len(records),
        "revisions": revisions,
        "review_tasks": sum(1 for row in rows if uses_x6(row.get("途经航段"))),
        "records": records,
        "last_migration": latest,
        "last_rollback": rollback_info,
        "archive": archive,
        "journal": modality(),
    }


def modality() -> dict[str, str]:
    return {
        "records": CATALOG,
        "revisions": REVISIONS,
        "archive": ARCHIVE,
        "legacy": "modules.vessel",
        "credential_field": "航次迁移校验",
    }


def credentials_index() -> dict[str, dict[str, Any]]:
    """轻量读航次目录，供轨迹列表补充航次编号与校验凭据。"""
    with closing(store.connect()) as db:
        if not _tables_exist(db, [CATALOG]):
            return {}
        return {row["voyage_id"]: row for row in _catalog_rows(db)}


def credential_lookup(credential: str, requested: str = "") -> tuple[dict[str, Any] | None, str]:
    """只读查询：回退后不会再顺手重建空的航次表。"""
    with closing(store.connect()) as db:
        return _resolve_voyage(db, credential, requested)


def entry_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """把旧记录与目录里的最新航次修订合并，回退后仍可核对当前办理结果。"""
    voyage_id = voyage_key(entry)
    view = dict(entry)
    view.setdefault("航次编号", entry.get("航次编号") or voyage_id)
    view.setdefault("航次迁移校验", entry.get("航次迁移校验") or credential_for(voyage_id))
    with closing(store.connect()) as db:
        row = None
        if _tables_exist(db, [CATALOG]):
            cursor = db.execute(f"SELECT * FROM {CATALOG} WHERE voyage_id=?", (voyage_id,))
            record = cursor.fetchone()
            if record is not None:
                row = dict(zip((c[0] for c in cursor.description), record))
        if row is None and _tables_exist(db, [ARCHIVE]):
            row = _latest_archived(db, voyage_id)
    if row is not None:
        view["最新修订序号"] = row.get("修订序号")
        view["迁移批次"] = row.get("迁出批次")
        view["迁移时间"] = row.get("迁出时间")
        view["最新办理时间"] = row.get("修订时间")
        view["最新办理结果"] = row.get("办理状态")
        view["航次迁移校验"] = row.get("航次迁移校验") or view["航次迁移校验"]
    return view


def _latest_archived(db: sqlite3.Connection, voyage_id: str) -> dict[str, Any] | None:
    """回退后没有目录表时，从归档里取这条航次修订号最大的一行。"""
    if not _tables_exist(db, [ARCHIVE]):
        return None
    best: dict[str, Any] | None = None
    for encoded in db.execute(f"SELECT row_json FROM {ARCHIVE} ORDER BY id DESC").fetchall():
        try:
            row = json.loads(encoded[0])
        except (TypeError, ValueError):
            continue
        if _text(row.get("voyage_id")) != voyage_id:
            continue
        if best is None or _revision_number(row) > _revision_number(best):
            best = row
    return best
