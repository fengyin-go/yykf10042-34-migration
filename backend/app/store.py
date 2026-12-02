"""Durable module records; a write transaction holds its snapshot through validation.

The legacy layout keeps a whole module as one JSON document.  ``edit_db``
additionally hands the open SQLite transaction to domain code so that the new
per-voyage tables can be updated atomically with the legacy mirror.
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        # 同一写事务里被顺带修改的其它模块：模块名 -> 记录列表。
        self.spliced: ContextVar[dict | None] = ContextVar(
            "workbench_spliced", default=None
        )
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.execute("PRAGMA busy_timeout=30000")
        return db

    @contextmanager
    def write(self):
        """Open a short write transaction for tables that are not JSON mirrors."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @contextmanager
    def edit_db(self, module):
        """Like :meth:`edit`, but yields ``(db, records)``.

        The transaction stays open for the caller, which may update auxiliary
        tables before commit.  The JSON mirror is written last, in the same
        transaction, so a correction can never be visible in one store only.
        """
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, module)
            token = self.active.set((db, module, records))
            extra: dict[str, list[dict]] = {}
            extra_token = self.spliced.set(extra)
            try:
                yield db, records
                db.execute(
                    "UPDATE modules SET records=? WHERE name=?",
                    (json.dumps(records, ensure_ascii=False), module),
                )
                for name, pending in extra.items():
                    if name == module:
                        continue
                    db.execute(
                        "UPDATE modules SET records=? WHERE name=?",
                        (json.dumps(pending, ensure_ascii=False), name),
                    )
            finally:
                self.spliced.reset(extra_token)
                self.active.reset(token)

    @contextmanager
    def edit(self, module):
        with self.edit_db(module) as (_, records):
            yield records

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def transaction_db(self) -> sqlite3.Connection | None:
        """当前线程/协程正在写的事务连接；没有事务时返回 ``None``。"""
        active = self.active.get()
        return active[0] if active else None

    def rows(self, module):
        spliced = self.spliced.get()
        if spliced is not None and module in spliced:
            return spliced[module]
        active = self.active.get()
        if active:
            db, current, records = active
            if module == current:
                return records
            records = self.read(db, module)
            if spliced is not None:
                spliced[module] = records
            return records
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
