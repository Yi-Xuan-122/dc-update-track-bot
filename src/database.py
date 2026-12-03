"""数据库连接池与事务边界。

连接池由组合根创建并持有；业务 Repository 通过明确的池引用执行 SQL。
本模块不拼接业务 SQL，也不在事务内等待网络操作。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import aiomysql

from src.config import DatabaseSettings
from src.core.errors import StartupError

log = logging.getLogger(__name__)


class Database:
    def __init__(self, settings: DatabaseSettings) -> None:
        self.settings = settings
        self.pool: aiomysql.Pool | None = None
        self._started = False

    @property
    def available(self) -> bool:
        return self._started and self.pool is not None

    def require_pool(self) -> aiomysql.Pool:
        if not self.available or self.pool is None:
            raise StartupError("数据库连接池不可用", code="db_unavailable")
        return self.pool

    async def start(self) -> None:
        """按有界退避创建连接池。失败抛出 StartupError。"""

        if self._started:
            return
        delay = self.settings.retry_initial
        last_error: BaseException | None = None
        for attempt in range(1, self.settings.startup_attempts + 1):
            pool: aiomysql.Pool | None = None
            try:
                # connect_timeout 必须覆盖建池与首次健康检查，避免
                # 单次尝试无限阻塞。
                async with asyncio.timeout(self.settings.connect_timeout):
                    pool = await aiomysql.create_pool(
                        host=self.settings.host,
                        port=self.settings.port,
                        user=self.settings.user,
                        password=self.settings.password,
                        db=self.settings.database,
                        minsize=1,
                        maxsize=self.settings.pool_size,
                        pool_recycle=self.settings.pool_recycle,
                        autocommit=False,
                        connect_timeout=self.settings.connect_timeout,
                        charset="utf8mb4",
                    )
                    if pool is None:
                        raise RuntimeError("候选连接池创建失败")
                    async with pool.acquire() as conn:
                        async with conn.cursor() as cursor:
                            await cursor.execute("SELECT 1")
                            await cursor.fetchone()
                self.pool = pool
                self._started = True
                log.info(
                    "数据库连接池已创建",
                    extra={"event": "db_pool_ready", "category": "runtime"},
                )
                return
            except asyncio.CancelledError:
                # CancelledError 不属于普通 Exception；外部取消时仍须
                # 停止候选池并尽量回收连接。
                if pool is not None:
                    try:
                        pool.close()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(
                            pool.wait_closed(), timeout=1.0
                        )
                    except (Exception, asyncio.CancelledError):
                        log.warning(
                            "取消时候选连接池未能完成关闭",
                            extra={
                                "event": "db_candidate_cancel_close_incomplete",
                                "category": "runtime",
                            },
                        )
                raise
            except Exception as exc:  # 连接失败需要重试并保留最后一次原因
                last_error = exc
                if pool is not None:
                    await _close_candidate_pool(pool)
                log.warning(
                    "数据库连接失败 attempt=%s/%s error=%s",
                    attempt,
                    self.settings.startup_attempts,
                    type(exc).__name__,
                    extra={"event": "db_connect_failed", "category": "runtime"},
                )
                if attempt >= self.settings.startup_attempts:
                    break
                await asyncio.sleep(delay)
                delay = min(delay * 2, self.settings.retry_max)
        raise StartupError(
            "数据库连接失败，已达到最大尝试次数",
            code="db_start_failed",
        ) from last_error

    @asynccontextmanager
    async def transaction(
        self, dict_cursor: bool = False
    ) -> AsyncIterator[Any]:
        """显式事务。

        提交失败时先回滚再抛出；调用方不得把异常吞掉后返回成功。
        本方法不设置任意 SQL 语句的执行期限；实际时限仅来自连接池获取
        超时、网络超时及数据库服务端配置。
        """

        pool = self.require_pool()
        async with pool.acquire() as conn:
            committed = False
            try:
                await conn.begin()
                cursor_class = (
                    aiomysql.DictCursor if dict_cursor else aiomysql.Cursor
                )
                async with conn.cursor(cursor_class) as cursor:
                    yield cursor
                await conn.commit()
                committed = True
            finally:
                if not committed:
                    try:
                        await conn.rollback()
                    except Exception:
                        log.exception(
                            "事务回滚失败",
                            extra={"event": "db_rollback_failed", "category": "runtime"},
                        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "host": self.settings.host,
            "port": self.settings.port,
            "database": self.settings.database,
            "pool_size": self.settings.pool_size,
        }

    async def close(self) -> None:
        if self.pool is None:
            self._started = False
            return
        pool = self.pool
        self.pool = None
        self._started = False
        pool.close()
        await pool.wait_closed()
        log.info(
            "数据库连接池已关闭",
            extra={"event": "db_pool_closed", "category": "runtime"},
        )


async def _close_candidate_pool(pool: aiomysql.Pool) -> None:
    """回收初始化失败时创建的候选连接池。"""

    try:
        pool.close()
    except Exception:
        log.warning(
            "候选连接池 close 失败",
            extra={"event": "db_candidate_close_failed", "category": "runtime"},
        )
    try:
        await asyncio.wait_for(pool.wait_closed(), timeout=5.0)
    except Exception:
        log.warning(
            "候选连接池等待关闭失败 size=%s freesize=%s",
            getattr(pool, "size", "?"),
            getattr(pool, "freesize", "?"),
            extra={"event": "db_candidate_wait_failed", "category": "runtime"},
        )
