"""配置热更分类与候选发布。

热更分为三级：L1 快照更新、L2 局部服务切换、L3 重启。
本模块只负责读取候选、比较与分类，不在校验失败时修改当前快照。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Mapping

from src.config import AppConfig, ConfigError, load_config, set_config

ReloadLevel = Literal["L1", "L2", "L3"]

_L3_EXACT = frozenset(
    {
        "bot.token",
        "bot.target_guild_ids",
        "lottery.enabled",
        "lottery.preview_limit",
        "lottery.preview_ttl",
        "lottery.draw_attempts",
        "lottery.draw_concurrency",
        "lottery.delivery_attempts",
        "lottery.delivery_concurrency",
        "lottery.delivery_send_timeout",
        "lottery.retry_initial",
        "lottery.retry_max",
        "lottery.query_batch",
        "lottery.idle_interval",
        # 以下参数在服务构造时固定（Worker 数量、Semaphore、缓存容量、
        # deque(maxlen)、Schema 限制等），仅发布快照不会真正生效。
        "scheduler.history_workers",
        "scheduler.eta_samples",
        "scheduler.checkpoint_ttl",
        "scheduler.checkpoint_max_items",
        "scheduler.checkpoint_max_messages",
        "scheduler.global_held_messages",
        "tools.global_concurrency",
        "tools.pending_tasks",
        "tools.schema_max_bytes",
        "tools.schema_max_depth",
        # 新帖通知队列在 MyBot 构造时固定 maxsize。
        "track.new_thread_queue_size",
    }
)
_L2_EXACT = frozenset({"chat.enabled", "summary.enabled"})


def classify_key(key: str) -> ReloadLevel:
    # 权限白名单必须即时生效，不属于 LLM 服务代际。
    if key == "llm.allow_channels":
        return "L1"
    if key in _L3_EXACT or key.startswith("database."):
        return "L3"
    # MediaService 的缓存、Semaphore 与 Settings 在构造时固定。
    if key.startswith("media."):
        return "L3"
    # 日志 handler、队列和聚合容量在 LoggingRuntime 构造时固定。
    if key.startswith("logging."):
        return "L1" if key == "logging.level" else "L3"
    if (
        key in _L2_EXACT
        or key.startswith("llm.")
        or key.startswith("mcp.")
        or key.startswith("agent.")
    ):
        return "L2"
    return "L1"


@dataclass(frozen=True)
class ConfigDiff:
    changed_keys: tuple[str, ...]
    l1_keys: tuple[str, ...]
    l2_keys: tuple[str, ...]
    l3_keys: tuple[str, ...]

    @property
    def requires_restart(self) -> bool:
        return bool(self.l3_keys)

    @property
    def requires_service_switch(self) -> bool:
        return bool(self.l2_keys)


def diff_config(current: AppConfig, candidate: AppConfig) -> ConfigDiff:
    """比较两份快照，只返回键名。

    值不进入结果，避免密钥或私人文本被日志、Discord 消息带出。
    """

    before = current.flattened()
    after = candidate.flattened()
    changed = tuple(
        key
        for key in sorted(set(before) | set(after))
        if before.get(key) != after.get(key)
    )
    l1: list[str] = []
    l2: list[str] = []
    l3: list[str] = []
    for key in changed:
        level = classify_key(key)
        if level == "L3":
            l3.append(key)
        elif level == "L2":
            l2.append(key)
        else:
            l1.append(key)
    return ConfigDiff(
        changed_keys=changed,
        l1_keys=tuple(l1),
        l2_keys=tuple(l2),
        l3_keys=tuple(l3),
    )


@dataclass(frozen=True)
class ReloadCandidate:
    candidate: AppConfig
    diff: ConfigDiff


def prepare_reload(
    current: AppConfig,
    env: Mapping[str, str] | None = None,
    runtime_file: str | None = "config/runtime.env",
    require_secrets: bool = True,
) -> ReloadCandidate:
    """读取并校验候选配置，不发布。

    L3 变更直接拒绝整次热更；L2 变更由调用方在服务层准备完成后发布。
    """

    candidate = load_config(
        env=env,
        runtime_file=runtime_file,
        require_secrets=require_secrets,
    )
    diff = diff_config(current, candidate)
    if diff.l3_keys:
        raise ConfigError(
            "以下配置需要重启: " + ", ".join(diff.l3_keys)
        )
    return ReloadCandidate(candidate=candidate, diff=diff)


def publish(candidate: ReloadCandidate) -> None:
    """发布已准备的候选快照。调用方必须先完成 L2 服务切换。"""

    set_config(candidate.candidate)
