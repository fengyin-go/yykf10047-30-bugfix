"""Durable module records; a write transaction holds its snapshot through validation.

一次登记/动作可能同时改动多个模块（例如废液登记自动生成偏差、偏差确认把处置结果
回写废液清单）。事务内按模块缓存记录，提交时把所有触碰过的模块一起落库，保证
跨模块联动要么全部生效、要么全部回滚，不会再出现“主单已写、关联偏差丢失”。
"""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.seed import SEED_ROWS


class WriteTxn:
    """单个 ``BEGIN IMMEDIATE`` 写事务内的多模块记录缓存。"""

    def __init__(self, db: sqlite3.Connection):
        self.db = db
        self._cache: dict[str, list[dict]] = {}

    def rows(self, module: str) -> list[dict]:
        if module not in self._cache:
            self._cache[module] = Store.read(self.db, module)
        return self._cache[module]

    def insert(self, module: str, row: dict) -> dict:
        self.rows(module).append(row)
        return row

    def commit(self) -> None:
        for module, records in self._cache.items():
            self.db.execute(
                "UPDATE modules SET records=? WHERE name=?",
                (json.dumps(records, ensure_ascii=False), module),
            )


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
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
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, module):
        """开启写事务并缓存 ``module`` 的记录；事务内可读写任意模块。

        退出时把事务内触碰过的全部模块一次性 UPDATE 落库；异常则整体回滚。
        """
        db = self.connect()
        token = None
        try:
            db.execute("BEGIN IMMEDIATE")
            txn = WriteTxn(db)
            txn.rows(module)
            token = self.active.set(txn)
            yield txn
            txn.commit()
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            if token is not None:
                self.active.reset(token)
            db.close()

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active is not None:
            return active.rows(module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def insert_row(self, module: str, row: dict) -> dict:
        """在当前事务内追加一行；没有活动事务时自行开事务持久化。"""
        active = self.active.get()
        if active is not None:
            return active.insert(module, row)
        with self.edit(module) as txn:
            return txn.insert(module, row)

    def next_id(self, module: str) -> int:
        return max((int(row.get("id", 0)) for row in self.rows(module)), default=0) + 1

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
