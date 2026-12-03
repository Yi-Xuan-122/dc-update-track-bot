from __future__ import annotations

import datetime
from typing import Any, Sequence

from src.lottery.db import migration_steps, setup_lottery_tables


class AsyncWrapper:
    def __init__(self, value: Any) -> None:
        self.value = value

    async def __aenter__(self) -> Any:
        return self.value

    async def __aexit__(self, *_args: Any) -> bool:
        return False


class MigrationCursor:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple[Any, ...]]] = []
        self.rowcount = 0
        self._one: Any = None
        self._all: Sequence[Any] = ()

    async def execute(
        self, sql: str, params: Sequence[Any] | None = None
    ) -> None:
        normalized = " ".join(str(sql).split())
        self.executed.append((normalized, tuple(params or ())))
        upper = normalized.upper()
        self.rowcount = 1 if upper.startswith(
            ("UPDATE", "INSERT", "DELETE", "ALTER")
        ) else 0
        low = normalized.lower()
        if "from schema_migrations" in low:
            self._one = None
            self._all = ()
        elif "information_schema.columns" in low:
            self._one = (1,)
            self._all = ()
        elif "information_schema.statistics" in low:
            self._one = (1,)
            self._all = ()
        elif "from information_schema.key_column_usage" in low:
            self._one = (1,)
            self._all = ()
        elif "select lottery_id, prize_id, count" in low:
            self._one = None
            self._all = ()
        elif "left join lottery_prizes" in low:
            self._one = None
            self._all = ()
        elif "select count(*) from lottery_events" in low:
            self._one = (1,)
            self._all = ()
        elif "from lottery_events e" in low:
            self._one = None
            self._all = [
                (
                    1,
                    30,
                    "preview",
                    datetime.datetime(2020, 1, 1),
                    datetime.datetime(2020, 1, 1),
                    0,
                )
            ]
        else:
            self._one = (1,)
            self._all = ()

    async def fetchone(self) -> Any:
        return self._one

    async def fetchall(self) -> Sequence[Any]:
        return self._all


class MigrationConnection:
    def __init__(self, cursor: MigrationCursor) -> None:
        self._cursor = cursor
        self.committed = False

    def cursor(self) -> AsyncWrapper:
        return AsyncWrapper(self._cursor)

    async def commit(self) -> None:
        self.committed = True


class MigrationPool:
    def __init__(self, connection: MigrationConnection) -> None:
        self._connection = connection

    def acquire(self) -> AsyncWrapper:
        return AsyncWrapper(self._connection)


async def test_history_table_created_before_legacy_migration() -> None:
    cursor = MigrationCursor()
    connection = MigrationConnection(cursor)
    pool = MigrationPool(connection)

    await setup_lottery_tables(pool)  # type: ignore[arg-type]

    statements = [sql for sql, _params in cursor.executed]
    create_history = next(
        index
        for index, sql in enumerate(statements)
        if "CREATE TABLE IF NOT EXISTS lottery_state_history" in sql
    )
    migrate_history = next(
        index
        for index, sql in enumerate(statements)
        if "INSERT INTO lottery_state_history" in sql
    )
    assert create_history < migrate_history
    assert connection.committed is True


def test_migration_steps_put_table_creation_first() -> None:
    steps = list(migration_steps())
    assert steps.index("create_lottery_state_history") < steps.index(
        "migrate_legacy_events"
    )
    assert steps.index("create_lottery_deliveries") < steps.index(
        "migrate_legacy_events"
    )
