"""不可变配置快照。

本模块只定义类型、默认值与访问器，不在导入阶段读取环境变量。
配置加载、校验与热更分类由后续函数完成；业务模块必须在运行时
通过 get_config() 读取，禁止在导入时绑定具体值。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass, field
from typing import Any, Mapping

from src.core.errors import ConfigError
from src.core.logging import LoggingConfig

UTC_PLUS_8 = datetime.timezone(datetime.timedelta(hours=8), name="UTC+08:00")


def get_utc8_now_str() -> str:
    """返回 UTC+8 的展示时间字符串，仅用于面向用户的文本。"""

    return datetime.datetime.now(UTC_PLUS_8).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class BotSettings:
    token: str = ""
    admin_ids: frozenset[int] = frozenset()
    target_guild_ids: tuple[int, ...] = ()
    allowed_channels: frozenset[int] = frozenset()


@dataclass(frozen=True)
class TrackSettings:
    embed_title: str = "更新推流Bot"
    embed_text: str = "按底下的按钮更改你的订阅"
    embed_error: str = "索引创建失败..."
    update_title: str = "【更新】"
    update_text: str = (
        "您关注的帖子发布了一个更新:\n{{author}}->{{text}}\n"
        "你可以在这里查看: {{url}}"
    )
    update_error: str = "未知错误: 更新失败，请联系开发者"
    dm_panel_title: str = "订阅管理中心"
    dm_panel_text: str = (
        "你好，{{user}}！\n\n"
        "- 你有 **{{thread_update_number}}** 个订阅的帖子有新动态。\n"
        "- 你关注的作者发布了 **{{author_update_number}}** 条新动态。"
    )
    view_updates_title: str = ""
    view_updates_text: str = ""
    manage_subs_title: str = "📄 我订阅的帖子"
    manage_authors_title: str = "👤 我关注的作者"
    new_thread_embed_title: str = "更新推流Bot"
    new_thread_embed_text: str = (
        "{{author}}，您好。\n你可以直接在这里为{{thread_url}}创建更新推流"
    )
    mention_max: int = 50
    mention_delay_ms: int = 1000
    updates_per_page: int = 5
    new_thread_from_allowed_channels: bool = True
    new_thread_queue_size: int = 256


@dataclass(frozen=True)
class DatabaseSettings:
    host: str = "db"
    port: int = 3306
    user: str = ""
    password: str = ""
    database: str = ""
    pool_size: int = 10
    pool_recycle: int = 600
    connect_timeout: float = 5.0
    startup_attempts: int = 10
    retry_initial: float = 1.0
    retry_max: float = 30.0


@dataclass(frozen=True)
class LLMSettings:
    format: str = "openai"
    base_url: str = ""
    model: str = ""
    endpoint: str = ""
    stream: bool = False
    tool_call_mode: str = "native"
    gemini_search: bool = False
    api_key: str = ""
    additional_header: str = ""
    body_argument: str = ""
    allow_channels: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ChatSettings:
    enabled: bool = False
    prompt_file: str = "config/chat_prompt.txt"
    custom_tool_prompt_file: str = "config/custom_tool_prompt.txt"
    custom_prompt_1_file: str = "config/chat_custom_1.txt"
    custom_prompt_2_file: str = "config/chat_custom_2.txt"
    image_view: bool = False
    history_limit: int = 100
    history_timeout: float = 60.0
    max_tool_rounds: int = 16
    enable_custom_tools: bool = True
    searxng_url: str = ""


@dataclass(frozen=True)
class SummarySettings:
    enabled: bool = False
    prompt_file: str = "config/summary_prompt.txt"
    history_max: int = 5000
    history_timeout: float = 600.0
    utc_zone: int = 0


@dataclass(frozen=True)
class LotterySettings:
    enabled: bool = False
    default_role_id: int | None = None
    preview_limit: int = 10
    preview_ttl: float = 3600.0
    draw_attempts: int = 5
    draw_concurrency: int = 2
    # 单次开奖尝试总预算；真随机等待会为本地回退与提交预留时间。
    draw_timeout: float = 120.0
    delivery_attempts: int = 5
    delivery_concurrency: int = 8
    delivery_send_timeout: float = 60.0
    retry_initial: float = 5.0
    retry_max: float = 300.0
    query_batch: int = 100
    idle_interval: float = 300.0


@dataclass(frozen=True)
class MCPSettings:
    enabled: bool = False
    config_file: str = "config/mcp.json"
    max_servers: int = 32
    max_tools_per_server: int = 128
    server_concurrency: int = 8
    response_max_bytes: int = 16 * 1024 * 1024
    backoff_initial: float = 1.0
    backoff_max: float = 300.0
    discovery_interval: float = 300.0
    connect_timeout: float = 30.0
    call_timeout: float = 60.0


@dataclass(frozen=True)
class LoggingSettings:
    level: str = "INFO"
    format: str = "text"
    stdout_enabled: bool = True
    file_enabled: bool = False
    file_path: str = "/var/log/dcbot/bot.log"
    file_max_mib: int = 32
    backup_count: int = 5
    queue_capacity: int = 4096
    critical_queue_capacity: int = 256
    record_max_bytes: int = 16 * 1024
    flush_timeout: float = 5.0
    aggregation_interval: float = 60.0
    aggregation_max_keys: int = 4096

    def to_runtime(self) -> LoggingConfig:
        return LoggingConfig(
            level=self.level,
            format=self.format,
            stdout_enabled=self.stdout_enabled,
            file_enabled=self.file_enabled,
            file_path=self.file_path,
            file_max_bytes=self.file_max_mib * 1024 * 1024,
            file_backup_count=self.backup_count,
            queue_capacity=self.queue_capacity,
            critical_queue_capacity=self.critical_queue_capacity,
            record_max_bytes=self.record_max_bytes,
            flush_timeout=self.flush_timeout,
            aggregation_interval=self.aggregation_interval,
            aggregation_max_keys=self.aggregation_max_keys,
        )


@dataclass(frozen=True)
class HealthSettings:
    file_path: str = "/tmp/dcbot-health.json"
    interval: float = 10.0
    alert_channel_id: int | None = None


@dataclass(frozen=True)
class SchedulerSettings:
    history_max_inflight: int = 128
    history_max_per_user: int = 8
    history_max_per_channel: int = 32
    history_workers: int = 4
    history_page_size: int = 100
    channel_rate: int = 50
    channel_window: float = 60.0
    page_attempts: int = 3
    total_extra_retries: int = 10
    backoff_initial: float = 1.0
    backoff_max: float = 30.0
    page_timeout: float = 30.0
    eta_samples: int = 100
    checkpoint_ttl: float = 300.0
    checkpoint_max_items: int = 64
    checkpoint_max_messages: int = 100_000
    global_held_messages: int = 500_000


@dataclass(frozen=True)
class MediaSettings:
    max_image_bytes: int = 10 * 1024 * 1024
    max_agent_bytes: int = 32 * 1024 * 1024
    cache_bytes: int = 128 * 1024 * 1024
    cache_items: int = 256
    ttl: float = 600.0
    concurrency: int = 8
    timeout: float = 30.0


@dataclass(frozen=True)
class ToolSettings:
    global_concurrency: int = 32
    agent_concurrency: int = 4
    timeout: float = 60.0
    argument_max_bytes: int = 256 * 1024
    text_result_max_bytes: int = 256 * 1024
    schema_max_bytes: int = 128 * 1024
    schema_max_depth: int = 32
    pending_tasks: int = 128


@dataclass(frozen=True)
class AgentSettings:
    max_global_agents: int = 32
    max_user_agents: int = 4
    max_tool_rounds: int = 16
    max_tool_calls: int = 64
    request_timeout: float = 300.0
    total_timeout: float = 900.0
    attempts: int = 3
    extra_retries: int = 6
    max_visible_tools: int = 128


@dataclass(frozen=True)
class AppConfig:
    bot: BotSettings = field(default_factory=BotSettings)
    track: TrackSettings = field(default_factory=TrackSettings)
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    chat: ChatSettings = field(default_factory=ChatSettings)
    summary: SummarySettings = field(default_factory=SummarySettings)
    lottery: LotterySettings = field(default_factory=LotterySettings)
    mcp: MCPSettings = field(default_factory=MCPSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    health: HealthSettings = field(default_factory=HealthSettings)
    scheduler: SchedulerSettings = field(default_factory=SchedulerSettings)
    media: MediaSettings = field(default_factory=MediaSettings)
    tools: ToolSettings = field(default_factory=ToolSettings)
    agent: AgentSettings = field(default_factory=AgentSettings)
    origins: tuple[tuple[str, str], ...] = ()

    def origin_map(self) -> dict[str, str]:
        return dict(self.origins)

    def flattened(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for name in (
            "bot",
            "track",
            "database",
            "llm",
            "chat",
            "summary",
            "lottery",
            "mcp",
            "logging",
            "health",
            "scheduler",
            "media",
            "tools",
            "agent",
        ):
            section = getattr(self, name)
            for key, value in section.__dict__.items():
                result[f"{name}.{key}"] = value
        return result



_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
_LLM_FORMATS = frozenset({"openai", "gemini", "anthropic"})
_TOOL_MODES = frozenset({"native", "custom", "disabled"})

_L3_KEYS = frozenset(
    {
        "DISCORD_TOKEN",
        "BOT_TOKEN",
        "MYSQL_HOST",
        "MYSQL_PORT",
        "MYSQL_USER",
        "MYSQL_PASSWORD",
        "MYSQL_DATABASE",
        "POOL_SIZE",
        "TARGET_GUILD_ID",
        "TARGET_GUILD_IDS",
        "LOTTERY_SETUP",
        "LOTTERY_PREVIEW_LIMIT",
        "LOTTERY_PREVIEW_TTL",
        "LOTTERY_DRAW_ATTEMPTS",
        "LOTTERY_DRAW_CONCURRENCY",
        "LOTTERY_DRAW_TIMEOUT",
        "LOTTERY_DELIVERY_ATTEMPTS",
        "LOTTERY_DELIVERY_CONCURRENCY",
        "LOTTERY_DELIVERY_SEND_TIMEOUT",
        "LOTTERY_RETRY_INITIAL",
        "LOTTERY_RETRY_MAX",
        "LOTTERY_QUERY_BATCH",
        "LOTTERY_IDLE_INTERVAL",
    }
)

_KNOWN_KEYS = frozenset(
    {
        "DISCORD_TOKEN", "BOT_TOKEN", "TARGET_GUILD_ID", "TARGET_GUILD_IDS",
        "ADMIN_IDS", "ALLOWED_CHANNELS", "LLM_ALLOW_CHANNELS",
        "EMBED_TITLE", "EMBED_TEXT", "EMBED_ERROR",
        "UPDATE_TITLE", "UPDATE_TEXT", "UPDATE_ERROR",
        "DM_PANEL_TITLE", "DM_PANEL_TEXT",
        "VIEW_UPDATES_TITLE", "VIEW_UPDATES_TEXT",
        "MANAGE_SUBS_TITLE", "MANAGE_AUTHORS_TITLE",
        "TRACK_NEW_THREAD_EMBED_TITLE", "TRACK_NEW_THREAD_EMBED_TEXT",
        "TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS", "TRACK_NEW_THREAD_QUEUE_SIZE",
        "UPDATE_MENTION_MAX_NUMBER", "UPDATE_MENTION_DELAY", "UPDATES_PER_PAGE",
        "MYSQL_HOST", "MYSQL_PORT", "MYSQL_USER", "MYSQL_PASSWORD",
        "MYSQL_DATABASE", "MYSQL_ROOT_PASSWORD", "POOL_SIZE",
        "BASE_URL", "MODEL", "LLM_FORMAT", "LLM_ENDPOINT", "LLM_STREAM",
        "LLM_API_KEY", "TOOL_CALL_MODE", "GEMINI_TOOL_CALL", "GEMINI_SEARCH",
        "ADDITIONAL_HEADER", "BODY_ARGUMENT",
        "SUMMARY_SETUP", "SUMMARY_PROMPT_FILE", "SUMMARY_HISTORY_MAX",
        "SUMMARY_HISTORY_TIMEOUT",
        "LLM_CHAT_SETUP", "CHAT_PROMPT_FILE", "CUSTOM_TOOL_PROMPT_FILE",
        "CHAT_HISTORY_LIMIT", "CHAT_HISTORY_TIMEOUT", "CHAT_MAX_TOOL_ROUNDS",
        "CHAT_CUSTOM_1_FILE", "CHAT_CUSTOM_2_FILE",
        "ENABLE_CUSTOM_TOOLS", "SEARXNG_URL", "IMG_VIEW", "UTC_ZONE",
        "LOTTERY_SETUP", "LOTTERY_DEFAULT_ROLE_ID",
        "LOTTERY_PREVIEW_LIMIT", "LOTTERY_PREVIEW_TTL",
        "LOTTERY_DRAW_ATTEMPTS", "LOTTERY_DRAW_CONCURRENCY",
        "LOTTERY_DRAW_TIMEOUT",
        "LOTTERY_DELIVERY_ATTEMPTS", "LOTTERY_DELIVERY_CONCURRENCY",
        "LOTTERY_DELIVERY_SEND_TIMEOUT", "LOTTERY_RETRY_INITIAL",
        "LOTTERY_RETRY_MAX", "LOTTERY_QUERY_BATCH", "LOTTERY_IDLE_INTERVAL",
        "MCP_ENABLED", "MCP_CONFIG_FILE", "MCP_MAX_SERVERS",
        "MCP_MAX_TOOLS_PER_SERVER", "MCP_SERVER_CONCURRENCY",
        "MCP_RESPONSE_MAX_BYTES", "MCP_BACKOFF_INITIAL", "MCP_BACKOFF_MAX",
        "MCP_DISCOVERY_INTERVAL", "MCP_CONNECT_TIMEOUT", "MCP_CALL_TIMEOUT",
        "AGENT_MAX_GLOBAL", "AGENT_MAX_PER_USER", "AGENT_MAX_TOOL_ROUNDS",
        "AGENT_MAX_TOOL_CALLS", "AGENT_REQUEST_TIMEOUT", "AGENT_TOTAL_TIMEOUT",
        "AGENT_ATTEMPTS", "AGENT_EXTRA_RETRIES", "AGENT_MAX_VISIBLE_TOOLS",
        "LOG_LEVEL", "LOG_FORMAT", "LOG_STDOUT_ENABLED", "LOG_FILE_ENABLED",
        "LOG_FILE_PATH", "LOG_FILE_MAX_MIB", "LOG_BACKUP_COUNT",
        "LOG_QUEUE_CAPACITY", "LOG_CRITICAL_QUEUE_CAPACITY",
        "LOG_RECORD_MAX_BYTES", "LOG_FLUSH_TIMEOUT",
        "LOG_AGGREGATION_INTERVAL", "LOG_AGGREGATION_MAX_KEYS",
        "HEALTH_FILE_PATH", "HEALTH_INTERVAL", "ALERT_CHANNEL_ID",
        "HISTORY_MAX_INFLIGHT", "HISTORY_MAX_PER_USER", "HISTORY_MAX_PER_CHANNEL",
        "HISTORY_WORKERS", "HISTORY_PAGE_SIZE", "HISTORY_CHANNEL_RATE",
        "HISTORY_CHANNEL_WINDOW", "HISTORY_PAGE_ATTEMPTS",
        "HISTORY_TOTAL_EXTRA_RETRIES", "HISTORY_BACKOFF_INITIAL",
        "HISTORY_BACKOFF_MAX", "HISTORY_PAGE_TIMEOUT", "HISTORY_ETA_SAMPLE_COUNT",
        "CHECKPOINT_TTL", "CHECKPOINT_MAX_ITEMS", "CHECKPOINT_MAX_MESSAGES",
        "HISTORY_GLOBAL_HELD_MESSAGES",
        "MEDIA_MAX_IMAGE_BYTES", "MEDIA_MAX_AGENT_BYTES", "MEDIA_CACHE_BYTES",
        "MEDIA_CACHE_ITEMS", "MEDIA_TTL", "MEDIA_CONCURRENCY", "MEDIA_TIMEOUT",
        "TOOL_GLOBAL_CONCURRENCY", "TOOL_AGENT_CONCURRENCY", "TOOL_TIMEOUT",
        "TOOL_ARGUMENT_MAX_BYTES", "TOOL_TEXT_RESULT_MAX_BYTES",
        "TOOL_SCHEMA_MAX_BYTES", "TOOL_SCHEMA_MAX_DEPTH", "TOOL_PENDING_TASKS",
    }
)


def _get(raw: Mapping[str, str], key: str, default: str = "") -> str:
    value = raw.get(key)
    return default if value is None else value


def _clean_text(raw: str) -> str:
    text = raw.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1]
    return text


def _parse_bool(raw: str, key: str, default: bool = False) -> bool:
    text = _clean_text(raw).lower()
    if not text:
        return default
    if text in _TRUE_VALUES:
        return True
    if text in _FALSE_VALUES:
        return False
    raise ConfigError(f"{key} 必须是 0/1 或 true/false")


def _parse_int(
    raw: str,
    key: str,
    default: int,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    text = _clean_text(raw)
    if not text:
        value = default
    else:
        try:
            value = int(text)
        except ValueError as exc:
            raise ConfigError(f"{key} 必须是整数") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{key} 不能大于 {maximum}")
    return value


def _parse_float(
    raw: str,
    key: str,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
) -> float:
    text = _clean_text(raw)
    if not text:
        value = default
    else:
        try:
            value = float(text)
        except ValueError as exc:
            raise ConfigError(f"{key} 必须是数字") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{key} 不能大于 {maximum}")
    return value


def _parse_id_set(raw: str, key: str) -> frozenset[int]:
    text = _clean_text(raw)
    if not text:
        return frozenset()
    result: set[int] = set()
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if not item.isdigit():
            raise ConfigError(f"{key} 包含非法 ID: {item}")
        result.add(int(item))
    return frozenset(result)


def _parse_id_tuple(raw: str, key: str) -> tuple[int, ...]:
    return tuple(sorted(_parse_id_set(raw, key)))


def _parse_optional_int(raw: str, key: str) -> int | None:
    text = _clean_text(raw)
    if not text:
        return None
    try:
        return int(text)
    except ValueError as exc:
        raise ConfigError(f"{key} 必须是整数") from exc


def _read_dotenv(path: str | None) -> dict[str, str]:
    if not path:
        return {}
    import os

    if not os.path.isfile(path):
        return {}
    from dotenv import dotenv_values

    values = dotenv_values(path, encoding="utf-8")
    return {key: value for key, value in values.items() if value is not None}


def _load_values(
    env: Mapping[str, str] | None,
    runtime_file: str | None,
) -> tuple[dict[str, str], dict[str, str]]:
    import os

    if env is None:
        base = _read_dotenv(".env")
        base.update(os.environ)
    else:
        base = dict(env)
    origins = {key: "env" for key in base if key in _KNOWN_KEYS}
    for key, value in _read_dotenv(runtime_file).items():
        if key in _L3_KEYS:
            raise ConfigError(f"不可热更键不能出现在 runtime 文件: {key}")
        if key not in _KNOWN_KEYS:
            raise ConfigError(f"未知核心配置键: {key}")
        base[key] = value
        origins[key] = "runtime"
    return base, origins


def _resolve_token(raw: Mapping[str, str], require_secrets: bool) -> str:
    token = _clean_text(_get(raw, "DISCORD_TOKEN"))
    legacy = _clean_text(_get(raw, "BOT_TOKEN"))
    if token and legacy and token != legacy:
        raise ConfigError("DISCORD_TOKEN 与 BOT_TOKEN 同时存在且不一致")
    result = token or legacy
    if require_secrets and not result:
        raise ConfigError("缺少 DISCORD_TOKEN")
    return result


def _build_bot(raw: Mapping[str, str], require_secrets: bool) -> BotSettings:
    guilds_raw = _get(raw, "TARGET_GUILD_IDS")
    legacy_guild = _get(raw, "TARGET_GUILD_ID")
    guilds = set(_parse_id_set(guilds_raw, "TARGET_GUILD_IDS"))
    guilds.update(_parse_id_set(legacy_guild, "TARGET_GUILD_ID"))
    if require_secrets and not guilds:
        raise ConfigError("缺少 TARGET_GUILD_ID 或 TARGET_GUILD_IDS")
    return BotSettings(
        token=_resolve_token(raw, require_secrets),
        admin_ids=_parse_id_set(_get(raw, "ADMIN_IDS"), "ADMIN_IDS"),
        target_guild_ids=tuple(sorted(guilds)),
        allowed_channels=_parse_id_set(
            _get(raw, "ALLOWED_CHANNELS"), "ALLOWED_CHANNELS"
        ),
    )


def _build_track(raw: Mapping[str, str]) -> TrackSettings:
    return TrackSettings(
        embed_title=_clean_text(_get(raw, "EMBED_TITLE", "更新推流Bot")),
        embed_text=_clean_text(_get(raw, "EMBED_TEXT", "按底下的按钮更改你的订阅")),
        embed_error=_clean_text(_get(raw, "EMBED_ERROR", "索引创建失败...")),
        update_title=_clean_text(_get(raw, "UPDATE_TITLE", "【更新】")),
        update_text=_clean_text(_get(raw, "UPDATE_TEXT", TrackSettings.update_text)),
        update_error=_clean_text(
            _get(raw, "UPDATE_ERROR", "未知错误: 更新失败，请联系开发者")
        ),
        dm_panel_title=_clean_text(_get(raw, "DM_PANEL_TITLE", "订阅管理中心")),
        dm_panel_text=_clean_text(_get(raw, "DM_PANEL_TEXT", TrackSettings.dm_panel_text)),
        view_updates_title=_clean_text(_get(raw, "VIEW_UPDATES_TITLE")),
        view_updates_text=_clean_text(_get(raw, "VIEW_UPDATES_TEXT")),
        manage_subs_title=_clean_text(_get(raw, "MANAGE_SUBS_TITLE", "📄 我订阅的帖子")),
        manage_authors_title=_clean_text(
            _get(raw, "MANAGE_AUTHORS_TITLE", "👤 我关注的作者")
        ),
        new_thread_embed_title=_clean_text(
            _get(raw, "TRACK_NEW_THREAD_EMBED_TITLE", "更新推流Bot")
        ),
        new_thread_embed_text=_clean_text(
            _get(raw, "TRACK_NEW_THREAD_EMBED_TEXT", TrackSettings.new_thread_embed_text)
        ),
        mention_max=_parse_int(
            _get(raw, "UPDATE_MENTION_MAX_NUMBER"),
            "UPDATE_MENTION_MAX_NUMBER",
            50,
            1,
            90,
        ),
        mention_delay_ms=_parse_int(
            _get(raw, "UPDATE_MENTION_DELAY"), "UPDATE_MENTION_DELAY", 1000, 0, 60000
        ),
        updates_per_page=_parse_int(
            _get(raw, "UPDATES_PER_PAGE"), "UPDATES_PER_PAGE", 5, 1, 25
        ),
        new_thread_from_allowed_channels=_parse_bool(
            _get(raw, "TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS"),
            "TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS",
            True,
        ),
        new_thread_queue_size=_parse_int(
            _get(raw, "TRACK_NEW_THREAD_QUEUE_SIZE"),
            "TRACK_NEW_THREAD_QUEUE_SIZE",
            256,
            16,
            4096,
        ),
    )


def _build_database(raw: Mapping[str, str], require_secrets: bool) -> DatabaseSettings:
    user = _clean_text(_get(raw, "MYSQL_USER"))
    database = _clean_text(_get(raw, "MYSQL_DATABASE"))
    if require_secrets and not user:
        raise ConfigError("缺少 MYSQL_USER")
    if require_secrets and not database:
        raise ConfigError("缺少 MYSQL_DATABASE")
    return DatabaseSettings(
        host=_clean_text(_get(raw, "MYSQL_HOST", "db")),
        port=_parse_int(_get(raw, "MYSQL_PORT"), "MYSQL_PORT", 3306, 1, 65535),
        user=user,
        password=_clean_text(_get(raw, "MYSQL_PASSWORD")),
        database=database,
        pool_size=_parse_int(_get(raw, "POOL_SIZE"), "POOL_SIZE", 10, 1, 64),
    )


def _build_llm(
    raw: Mapping[str, str],
    allow_channels: frozenset[int],
) -> LLMSettings:
    format_raw = _clean_text(_get(raw, "LLM_FORMAT", "openai")).lower()
    llm_format = "anthropic" if format_raw == "messages" else format_raw
    if llm_format not in _LLM_FORMATS:
        raise ConfigError("LLM_FORMAT 只能是 openai/gemini/anthropic")
    mode_raw = _clean_text(_get(raw, "TOOL_CALL_MODE")).lower()
    legacy_mode = _clean_text(_get(raw, "GEMINI_TOOL_CALL")).lower()
    legacy_map = {"gemini": "native", "custom": "custom"}
    if mode_raw:
        mode = "native" if mode_raw == "gemini" else mode_raw
        if legacy_mode and legacy_map.get(legacy_mode) not in (None, mode):
            raise ConfigError("TOOL_CALL_MODE 与 GEMINI_TOOL_CALL 冲突")
    elif legacy_mode:
        if legacy_mode not in legacy_map:
            raise ConfigError("GEMINI_TOOL_CALL 只能是 gemini 或 custom")
        mode = legacy_map[legacy_mode]
    else:
        mode = "native"
    if mode not in _TOOL_MODES:
        raise ConfigError("TOOL_CALL_MODE 只能是 native/custom/disabled")
    return LLMSettings(
        format=llm_format,
        base_url=_clean_text(_get(raw, "BASE_URL")),
        model=_clean_text(_get(raw, "MODEL")),
        endpoint=_clean_text(_get(raw, "LLM_ENDPOINT")),
        stream=_parse_bool(_get(raw, "LLM_STREAM"), "LLM_STREAM"),
        tool_call_mode=mode,
        gemini_search=_parse_bool(_get(raw, "GEMINI_SEARCH"), "GEMINI_SEARCH"),
        api_key=_clean_text(_get(raw, "LLM_API_KEY")),
        additional_header=_get(raw, "ADDITIONAL_HEADER"),
        body_argument=_get(raw, "BODY_ARGUMENT"),
        allow_channels=allow_channels,
    )


def _build_chat(raw: Mapping[str, str]) -> ChatSettings:
    return ChatSettings(
        enabled=_parse_bool(_get(raw, "LLM_CHAT_SETUP"), "LLM_CHAT_SETUP"),
        prompt_file=_clean_text(
            _get(raw, "CHAT_PROMPT_FILE", "config/chat_prompt.txt")
        ),
        custom_tool_prompt_file=_clean_text(
            _get(raw, "CUSTOM_TOOL_PROMPT_FILE", "config/custom_tool_prompt.txt")
        ),
        custom_prompt_1_file=_clean_text(
            _get(raw, "CHAT_CUSTOM_1_FILE", "config/chat_custom_1.txt")
        ),
        custom_prompt_2_file=_clean_text(
            _get(raw, "CHAT_CUSTOM_2_FILE", "config/chat_custom_2.txt")
        ),
        image_view=_parse_bool(_get(raw, "IMG_VIEW"), "IMG_VIEW"),
        history_limit=_parse_int(
            _get(raw, "CHAT_HISTORY_LIMIT"), "CHAT_HISTORY_LIMIT", 100, 1, 500
        ),
        history_timeout=_parse_float(
            _get(raw, "CHAT_HISTORY_TIMEOUT"), "CHAT_HISTORY_TIMEOUT", 60.0, 1.0, 3600.0
        ),
        max_tool_rounds=_parse_int(
            _get(raw, "CHAT_MAX_TOOL_ROUNDS"), "CHAT_MAX_TOOL_ROUNDS", 16, 1, 64
        ),
        enable_custom_tools=_parse_bool(
            _get(raw, "ENABLE_CUSTOM_TOOLS"), "ENABLE_CUSTOM_TOOLS", True
        ),
        searxng_url=_clean_text(_get(raw, "SEARXNG_URL")),
    )


def _build_summary(raw: Mapping[str, str]) -> SummarySettings:
    return SummarySettings(
        enabled=_parse_bool(_get(raw, "SUMMARY_SETUP"), "SUMMARY_SETUP"),
        prompt_file=_clean_text(
            _get(raw, "SUMMARY_PROMPT_FILE", "config/summary_prompt.txt")
        ),
        history_max=_parse_int(
            _get(raw, "SUMMARY_HISTORY_MAX"), "SUMMARY_HISTORY_MAX", 5000, 1, 100_000
        ),
        history_timeout=_parse_float(
            _get(raw, "SUMMARY_HISTORY_TIMEOUT"),
            "SUMMARY_HISTORY_TIMEOUT",
            600.0,
            1.0,
            3600.0,
        ),
        utc_zone=_parse_int(_get(raw, "UTC_ZONE"), "UTC_ZONE", 0, -12, 12),
    )


def _build_lottery(raw: Mapping[str, str]) -> LotterySettings:
    preview_limit = _parse_int(
        _get(raw, "LOTTERY_PREVIEW_LIMIT"), "LOTTERY_PREVIEW_LIMIT", 10, 1, 100
    )
    preview_ttl = _parse_float(
        _get(raw, "LOTTERY_PREVIEW_TTL"),
        "LOTTERY_PREVIEW_TTL",
        3600.0,
        60.0,
        86400.0,
    )
    draw_attempts = _parse_int(
        _get(raw, "LOTTERY_DRAW_ATTEMPTS"), "LOTTERY_DRAW_ATTEMPTS", 5, 1, 20
    )
    draw_concurrency = _parse_int(
        _get(raw, "LOTTERY_DRAW_CONCURRENCY"),
        "LOTTERY_DRAW_CONCURRENCY",
        2,
        1,
        16,
    )
    draw_timeout = _parse_float(
        _get(raw, "LOTTERY_DRAW_TIMEOUT"),
        "LOTTERY_DRAW_TIMEOUT",
        120.0,
        10.0,
        3600.0,
    )
    delivery_attempts = _parse_int(
        _get(raw, "LOTTERY_DELIVERY_ATTEMPTS"),
        "LOTTERY_DELIVERY_ATTEMPTS",
        5,
        1,
        20,
    )
    delivery_concurrency = _parse_int(
        _get(raw, "LOTTERY_DELIVERY_CONCURRENCY"),
        "LOTTERY_DELIVERY_CONCURRENCY",
        8,
        1,
        64,
    )
    delivery_send_timeout = _parse_float(
        _get(raw, "LOTTERY_DELIVERY_SEND_TIMEOUT"),
        "LOTTERY_DELIVERY_SEND_TIMEOUT",
        60.0,
        1.0,
        600.0,
    )
    retry_initial = _parse_float(
        _get(raw, "LOTTERY_RETRY_INITIAL"),
        "LOTTERY_RETRY_INITIAL",
        5.0,
        0.1,
        300.0,
    )
    retry_max = _parse_float(
        _get(raw, "LOTTERY_RETRY_MAX"),
        "LOTTERY_RETRY_MAX",
        300.0,
        1.0,
        3600.0,
    )
    if retry_max < retry_initial:
        raise ConfigError("LOTTERY_RETRY_MAX 不能小于 LOTTERY_RETRY_INITIAL")
    return LotterySettings(
        enabled=_parse_bool(_get(raw, "LOTTERY_SETUP"), "LOTTERY_SETUP"),
        default_role_id=_parse_optional_int(
            _get(raw, "LOTTERY_DEFAULT_ROLE_ID"), "LOTTERY_DEFAULT_ROLE_ID"
        ),
        preview_limit=preview_limit,
        preview_ttl=preview_ttl,
        draw_attempts=draw_attempts,
        draw_concurrency=draw_concurrency,
        draw_timeout=draw_timeout,
        delivery_attempts=delivery_attempts,
        delivery_concurrency=delivery_concurrency,
        delivery_send_timeout=delivery_send_timeout,
        retry_initial=retry_initial,
        retry_max=retry_max,
        query_batch=_parse_int(
            _get(raw, "LOTTERY_QUERY_BATCH"),
            "LOTTERY_QUERY_BATCH",
            100,
            1,
            500,
        ),
        idle_interval=_parse_float(
            _get(raw, "LOTTERY_IDLE_INTERVAL"),
            "LOTTERY_IDLE_INTERVAL",
            300.0,
            1.0,
            3600.0,
        ),
    )


def _build_mcp(raw: Mapping[str, str]) -> MCPSettings:
    return MCPSettings(
        enabled=_parse_bool(_get(raw, "MCP_ENABLED"), "MCP_ENABLED"),
        config_file=_clean_text(_get(raw, "MCP_CONFIG_FILE", "config/mcp.json")),
        max_servers=_parse_int(
            _get(raw, "MCP_MAX_SERVERS"), "MCP_MAX_SERVERS", 32, 1, 128
        ),
        max_tools_per_server=_parse_int(
            _get(raw, "MCP_MAX_TOOLS_PER_SERVER"),
            "MCP_MAX_TOOLS_PER_SERVER",
            128,
            1,
            1024,
        ),
        server_concurrency=_parse_int(
            _get(raw, "MCP_SERVER_CONCURRENCY"),
            "MCP_SERVER_CONCURRENCY",
            8,
            1,
            64,
        ),
        response_max_bytes=_parse_int(
            _get(raw, "MCP_RESPONSE_MAX_BYTES"),
            "MCP_RESPONSE_MAX_BYTES",
            16 * 1024 * 1024,
            1024,
            128 * 1024 * 1024,
        ),
        backoff_initial=_parse_float(
            _get(raw, "MCP_BACKOFF_INITIAL"),
            "MCP_BACKOFF_INITIAL",
            1.0,
            0.1,
            60.0,
        ),
        backoff_max=_parse_float(
            _get(raw, "MCP_BACKOFF_MAX"),
            "MCP_BACKOFF_MAX",
            300.0,
            1.0,
            3600.0,
 ),
        discovery_interval=_parse_float(
            _get(raw, "MCP_DISCOVERY_INTERVAL"),
            "MCP_DISCOVERY_INTERVAL",
            300.0,
            30.0,
            3600.0,
        ),
        connect_timeout=_parse_float(
            _get(raw, "MCP_CONNECT_TIMEOUT"),
            "MCP_CONNECT_TIMEOUT",
            30.0,
            1.0,
            300.0,
        ),
        call_timeout=_parse_float(
            _get(raw, "MCP_CALL_TIMEOUT"),
            "MCP_CALL_TIMEOUT",
            60.0,
            1.0,
            600.0,
        ),
    )


def _build_logging(raw: Mapping[str, str]) -> LoggingSettings:
    level = _clean_text(_get(raw, "LOG_LEVEL", "INFO")).upper()
    if level not in _LOG_LEVELS:
        raise ConfigError("LOG_LEVEL 不是合法级别")
    log_format = _clean_text(_get(raw, "LOG_FORMAT", "text")).lower()
    if log_format not in {"text", "json"}:
        raise ConfigError("LOG_FORMAT 只能是 text 或 json")
    return LoggingSettings(
        level=level,
        format=log_format,
        stdout_enabled=_parse_bool(
            _get(raw, "LOG_STDOUT_ENABLED"), "LOG_STDOUT_ENABLED", True
        ),
        file_enabled=_parse_bool(
            _get(raw, "LOG_FILE_ENABLED"), "LOG_FILE_ENABLED", False
        ),
        file_path=_clean_text(
            _get(raw, "LOG_FILE_PATH", "/var/log/dcbot/bot.log")
        ),
        file_max_mib=_parse_int(
            _get(raw, "LOG_FILE_MAX_MIB"), "LOG_FILE_MAX_MIB", 32, 1, 1024
        ),
        backup_count=_parse_int(
            _get(raw, "LOG_BACKUP_COUNT"), "LOG_BACKUP_COUNT", 5, 0, 50
        ),
        queue_capacity=_parse_int(
            _get(raw, "LOG_QUEUE_CAPACITY"), "LOG_QUEUE_CAPACITY", 4096, 128, 65536
        ),
        critical_queue_capacity=_parse_int(
            _get(raw, "LOG_CRITICAL_QUEUE_CAPACITY"),
            "LOG_CRITICAL_QUEUE_CAPACITY",
            256,
            16,
            4096,
        ),
        record_max_bytes=_parse_int(
            _get(raw, "LOG_RECORD_MAX_BYTES"),
            "LOG_RECORD_MAX_BYTES",
            16 * 1024,
            1024,
            1024 * 1024,
        ),
        flush_timeout=_parse_float(
            _get(raw, "LOG_FLUSH_TIMEOUT"), "LOG_FLUSH_TIMEOUT", 5.0, 0.5, 60.0
        ),
        aggregation_interval=_parse_float(
            _get(raw, "LOG_AGGREGATION_INTERVAL"),
            "LOG_AGGREGATION_INTERVAL",
            60.0,
            1.0,
            3600.0,
        ),
        aggregation_max_keys=_parse_int(
            _get(raw, "LOG_AGGREGATION_MAX_KEYS"),
            "LOG_AGGREGATION_MAX_KEYS",
            4096,
            64,
            65536,
        ),
    )


def _build_health(raw: Mapping[str, str]) -> HealthSettings:
    return HealthSettings(
        file_path=_clean_text(_get(raw, "HEALTH_FILE_PATH", "/tmp/dcbot-health.json")),
        interval=_parse_float(
            _get(raw, "HEALTH_INTERVAL"), "HEALTH_INTERVAL", 10.0, 1.0, 300.0
        ),
        alert_channel_id=_parse_optional_int(
            _get(raw, "ALERT_CHANNEL_ID"), "ALERT_CHANNEL_ID"
        ),
    )


def _build_scheduler(raw: Mapping[str, str]) -> SchedulerSettings:
    return SchedulerSettings(
        history_max_inflight=_parse_int(
            _get(raw, "HISTORY_MAX_INFLIGHT"), "HISTORY_MAX_INFLIGHT", 128, 1, 4096
        ),
        history_max_per_user=_parse_int(
            _get(raw, "HISTORY_MAX_PER_USER"), "HISTORY_MAX_PER_USER", 8, 1, 256
        ),
        history_max_per_channel=_parse_int(
            _get(raw, "HISTORY_MAX_PER_CHANNEL"),
            "HISTORY_MAX_PER_CHANNEL",
            32,
            1,
            1024,
        ),
        history_workers=_parse_int(
            _get(raw, "HISTORY_WORKERS"), "HISTORY_WORKERS", 4, 1, 32
        ),
        history_page_size=_parse_int(
            _get(raw, "HISTORY_PAGE_SIZE"), "HISTORY_PAGE_SIZE", 100, 1, 100
        ),
        channel_rate=_parse_int(
            _get(raw, "HISTORY_CHANNEL_RATE"), "HISTORY_CHANNEL_RATE", 50, 1, 1000
        ),
        channel_window=_parse_float(
            _get(raw, "HISTORY_CHANNEL_WINDOW"),
            "HISTORY_CHANNEL_WINDOW",
            60.0,
            1.0,
            3600.0,
        ),
        page_attempts=_parse_int(
            _get(raw, "HISTORY_PAGE_ATTEMPTS"), "HISTORY_PAGE_ATTEMPTS", 3, 1, 10
        ),
        total_extra_retries=_parse_int(
            _get(raw, "HISTORY_TOTAL_EXTRA_RETRIES"),
            "HISTORY_TOTAL_EXTRA_RETRIES",
            10,
            0,
            100,
        ),
        backoff_initial=_parse_float(
            _get(raw, "HISTORY_BACKOFF_INITIAL"),
            "HISTORY_BACKOFF_INITIAL",
            1.0,
            0.1,
            60.0,
        ),
        backoff_max=_parse_float(
            _get(raw, "HISTORY_BACKOFF_MAX"), "HISTORY_BACKOFF_MAX", 30.0, 1.0, 600.0
        ),
        page_timeout=_parse_float(
            _get(raw, "HISTORY_PAGE_TIMEOUT"), "HISTORY_PAGE_TIMEOUT", 30.0, 1.0, 300.0
        ),
        eta_samples=_parse_int(
            _get(raw, "HISTORY_ETA_SAMPLE_COUNT"),
            "HISTORY_ETA_SAMPLE_COUNT",
            100,
            1,
            1000,
        ),
        checkpoint_ttl=_parse_float(
            _get(raw, "CHECKPOINT_TTL"), "CHECKPOINT_TTL", 300.0, 1.0, 86400.0
        ),
        checkpoint_max_items=_parse_int(
            _get(raw, "CHECKPOINT_MAX_ITEMS"), "CHECKPOINT_MAX_ITEMS", 64, 1, 4096
        ),
        checkpoint_max_messages=_parse_int(
            _get(raw, "CHECKPOINT_MAX_MESSAGES"),
            "CHECKPOINT_MAX_MESSAGES",
            100_000,
            1,
            10_000_000,
        ),
        global_held_messages=_parse_int(
            _get(raw, "HISTORY_GLOBAL_HELD_MESSAGES"),
            "HISTORY_GLOBAL_HELD_MESSAGES",
            500_000,
            1,
            10_000_000,
        ),
    )


def _build_media(raw: Mapping[str, str]) -> MediaSettings:
    return MediaSettings(
        max_image_bytes=_parse_int(
            _get(raw, "MEDIA_MAX_IMAGE_BYTES"),
            "MEDIA_MAX_IMAGE_BYTES",
            10 * 1024 * 1024,
            1024,
            512 * 1024 * 1024,
        ),
        max_agent_bytes=_parse_int(
            _get(raw, "MEDIA_MAX_AGENT_BYTES"),
            "MEDIA_MAX_AGENT_BYTES",
            32 * 1024 * 1024,
            1024,
            1024 * 1024 * 1024,
        ),
        cache_bytes=_parse_int(
            _get(raw, "MEDIA_CACHE_BYTES"),
            "MEDIA_CACHE_BYTES",
            128 * 1024 * 1024,
            1024,
            4 * 1024 * 1024 * 1024,
        ),
        cache_items=_parse_int(
            _get(raw, "MEDIA_CACHE_ITEMS"), "MEDIA_CACHE_ITEMS", 256, 1, 4096
        ),
        ttl=_parse_float(_get(raw, "MEDIA_TTL"), "MEDIA_TTL", 600.0, 1.0, 86400.0),
        concurrency=_parse_int(
            _get(raw, "MEDIA_CONCURRENCY"), "MEDIA_CONCURRENCY", 8, 1, 64
        ),
        timeout=_parse_float(
            _get(raw, "MEDIA_TIMEOUT"), "MEDIA_TIMEOUT", 30.0, 1.0, 300.0
        ),
    )


def _build_tools(raw: Mapping[str, str]) -> ToolSettings:
    return ToolSettings(
        global_concurrency=_parse_int(
            _get(raw, "TOOL_GLOBAL_CONCURRENCY"),
            "TOOL_GLOBAL_CONCURRENCY",
            32,
            1,
            512,
        ),
        agent_concurrency=_parse_int(
            _get(raw, "TOOL_AGENT_CONCURRENCY"), "TOOL_AGENT_CONCURRENCY", 4, 1, 64
        ),
        timeout=_parse_float(
            _get(raw, "TOOL_TIMEOUT"), "TOOL_TIMEOUT", 60.0, 1.0, 600.0
        ),
        argument_max_bytes=_parse_int(
            _get(raw, "TOOL_ARGUMENT_MAX_BYTES"),
            "TOOL_ARGUMENT_MAX_BYTES",
            256 * 1024,
            1024,
            16 * 1024 * 1024,
        ),
        text_result_max_bytes=_parse_int(
            _get(raw, "TOOL_TEXT_RESULT_MAX_BYTES"),
            "TOOL_TEXT_RESULT_MAX_BYTES",
            256 * 1024,
            1024,
            16 * 1024 * 1024,
        ),
        schema_max_bytes=_parse_int(
            _get(raw, "TOOL_SCHEMA_MAX_BYTES"),
            "TOOL_SCHEMA_MAX_BYTES",
            128 * 1024,
            1024,
            1024 * 1024,
        ),
        schema_max_depth=_parse_int(
            _get(raw, "TOOL_SCHEMA_MAX_DEPTH"), "TOOL_SCHEMA_MAX_DEPTH", 32, 1, 128
        ),
        pending_tasks=_parse_int(
            _get(raw, "TOOL_PENDING_TASKS"), "TOOL_PENDING_TASKS", 128, 1, 4096
        ),
    )


def _build_agent(raw: Mapping[str, str]) -> AgentSettings:
    return AgentSettings(
        max_global_agents=_parse_int(
            _get(raw, "AGENT_MAX_GLOBAL"), "AGENT_MAX_GLOBAL", 32, 1, 256
        ),
        max_user_agents=_parse_int(
            _get(raw, "AGENT_MAX_PER_USER"), "AGENT_MAX_PER_USER", 4, 1, 32
        ),
        max_tool_rounds=_parse_int(
            _get(raw, "AGENT_MAX_TOOL_ROUNDS"), "AGENT_MAX_TOOL_ROUNDS", 16, 1, 64
        ),
        max_tool_calls=_parse_int(
            _get(raw, "AGENT_MAX_TOOL_CALLS"), "AGENT_MAX_TOOL_CALLS", 64, 1, 256
        ),
        request_timeout=_parse_float(
            _get(raw, "AGENT_REQUEST_TIMEOUT"),
            "AGENT_REQUEST_TIMEOUT",
            300.0,
            1.0,
            3600.0,
        ),
        total_timeout=_parse_float(
            _get(raw, "AGENT_TOTAL_TIMEOUT"),
            "AGENT_TOTAL_TIMEOUT",
            900.0,
            1.0,
            7200.0,
        ),
        attempts=_parse_int(
            _get(raw, "AGENT_ATTEMPTS"), "AGENT_ATTEMPTS", 3, 1, 10
        ),
        extra_retries=_parse_int(
            _get(raw, "AGENT_EXTRA_RETRIES"), "AGENT_EXTRA_RETRIES", 6, 0, 32
        ),
        max_visible_tools=_parse_int(
            _get(raw, "AGENT_MAX_VISIBLE_TOOLS"),
            "AGENT_MAX_VISIBLE_TOOLS",
            128,
            1,
            1024,
        ),
    )


def _validate_enabled(config: AppConfig, require_secrets: bool) -> None:
    if not require_secrets:
        return
    import os

    if config.chat.enabled:
        if not os.path.isfile(config.chat.prompt_file):
            raise ConfigError(f"聊天提示词文件不存在: {config.chat.prompt_file}")
        if config.llm.tool_call_mode == "custom":
            custom_files = (
                config.chat.custom_prompt_1_file,
                config.chat.custom_prompt_2_file,
                config.chat.custom_tool_prompt_file,
            )
            for path in custom_files:
                if not os.path.isfile(path):
                    raise ConfigError(f"Custom 提示词文件不存在: {path}")
    if config.summary.enabled and not os.path.isfile(config.summary.prompt_file):
        raise ConfigError(f"总结提示词文件不存在: {config.summary.prompt_file}")
    if config.mcp.enabled and not os.path.isfile(config.mcp.config_file):
        raise ConfigError(f"MCP 配置文件不存在: {config.mcp.config_file}")
    needs_llm = config.chat.enabled or config.summary.enabled or config.lottery.enabled
    if needs_llm:
        if not (config.llm.base_url or config.llm.endpoint):
            raise ConfigError("LLM 已启用但缺少 BASE_URL 或 LLM_ENDPOINT")
        if not config.llm.model:
            raise ConfigError("LLM 已启用但缺少 MODEL")


def load_config(
    env: Mapping[str, str] | None = None,
    runtime_file: str | None = "config/runtime.env",
    require_secrets: bool = True,
) -> AppConfig:
    """读取并校验配置，不修改当前全局快照。"""

    raw, origins = _load_values(env, runtime_file)
    allow_channels = _parse_id_set(
        _get(raw, "LLM_ALLOW_CHANNELS"), "LLM_ALLOW_CHANNELS"
    )
    result = AppConfig(
        bot=_build_bot(raw, require_secrets),
        track=_build_track(raw),
        database=_build_database(raw, require_secrets),
        llm=_build_llm(raw, allow_channels),
        chat=_build_chat(raw),
        summary=_build_summary(raw),
        lottery=_build_lottery(raw),
        mcp=_build_mcp(raw),
        logging=_build_logging(raw),
        health=_build_health(raw),
        scheduler=_build_scheduler(raw),
        media=_build_media(raw),
        tools=_build_tools(raw),
        agent=_build_agent(raw),
        origins=tuple(sorted(origins.items())),
    )
    _validate_enabled(result, require_secrets)
    return result


_current: AppConfig | None = None


def get_config() -> AppConfig:
    """返回当前进程使用的配置快照。"""

    if _current is None:
        raise ConfigError("配置尚未初始化")
    return _current


def set_config(config: AppConfig) -> None:
    """发布新的配置快照。仅组合根与配置热更流程可调用。"""

    global _current
    if not isinstance(config, AppConfig):
        raise ConfigError("set_config 只接受 AppConfig")
    _current = config


def read_text(path: str) -> str:
    """读取外部文本配置。路径不存在或不可读时显式失败。"""

    import os

    if not os.path.isfile(path):
        raise ConfigError(f"配置文本不存在: {path}")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise ConfigError(f"配置文本读取失败: {path}") from exc

