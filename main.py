"""进程入口。

导入阶段只加载标准库与纯类型；服务创建、数据库连接与网络客户端
全部在 main() 内完成。
"""

from __future__ import annotations

import logging
import sys


def _bootstrap_log(message: str) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="[%(asctime)s] [%(levelname)s] %(name)s: %(message)s",
    )
    logging.getLogger("bootstrap").info(message)


def main() -> int:
    from src.config import ConfigError, load_config, set_config
    from src.core.logging import LoggingRuntime

    runtime: LoggingRuntime | None = None
    try:
        # load_config 只构造并校验快照，不发布全局配置。组合根必须在
        # 任何服务构造之前显式发布，供运行期的 get_config() 读取。
        config = load_config()
        set_config(config)
    except ConfigError as exc:
        _bootstrap_log(f"配置无效: {exc}")
        return 2

    runtime = LoggingRuntime(config.logging.to_runtime())
    try:
        runtime.start()
    except Exception:
        _bootstrap_log("日志运行时初始化失败")
        return 1
    log = logging.getLogger("main")
    try:
        from src.bot_app import MyBot

        bot = MyBot(config)
        try:
            bot.run(config.bot.token, log_handler=None)
        except KeyboardInterrupt:
            log.info("收到中断信号", extra={"event": "interrupted"})
            return 0
        except Exception:
            log.critical(
                "启动失败",
                extra={"event": "startup_failed", "category": "startup"},
                exc_info=True,
            )
            return 1
        return 0
    finally:
        # 日志运行时内部使用有界关闭；仍可能阻塞的 OS I/O 由容器
        # 的 stop_grace_period 兜底，不在此处强制终止进程。
        runtime.shutdown()


if __name__ == "__main__":
    sys.exit(main())
