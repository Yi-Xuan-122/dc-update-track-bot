# 死代码审查记录

## 1. 范围与方法

本记录汇总 I-06 已确认的清理结果，并说明本轮配置示例复审中的复核范围。
判断依据为模块导入、属性访问、函数调用点与测试引用；框架动态调用的
入口不按静态调用图删除。

未在本轮重新执行完整 `vulture` 扫描，也未据低置信度提示删除代码。
本文件不声称覆盖全仓库的所有未使用符号。

## 2. 已删除清单

以下项目在 I-06 中核实并删除：

| 位置 | 内容 | 核实依据 |
| --- | --- | --- |
| `src/track/track_ui.py` | `_channel_id` | 仅有定义，无调用 |
| `src/track/track_ui.py` | `UserPanel._get_update_counts` | 唯一调用点已改为服务层函数 |
| `src/track/service.py` | 重复的 release/test UPDATE 语句 | 两条语句完全一致 |
| `src/bot_app.py` | `TARGET_GUILD_ID`、`TARGET_GUILD_IDS` 兼容属性 | `setup_hook` 直接读取配置快照 |
| `src/bot_app.py` | `LLM_ALLOW_CHANNELS` 兼容属性 | 业务代码读取 `config.llm.allow_channels` |
| `src/bot_app.py` | `TRACK_NEW_THREAD_EMBED_TITLE`、`TEXT` 兼容属性 | 通知代码直接读取 `config.track` |
| `src/bot_app.py` | `TRACK_NEW_THREAD_FROM_ALLOWED_CHANNELS` 兼容属性 | 事件处理读取 `config.track` |
| `src/bot_app.py` | `LOTTERY_SETUP`、`SUMMARY_SETUP`、`LLM_CHAT_SETUP` 兼容属性 | 功能开关由配置快照与 Cog 生命周期使用 |
| `src/track/track_command.py` | 控制面板内联计数 SQL | 已由 `count_update_notifications` 替代 |
| `src/track/db.py` | 模块级未使用 `log` | 无引用 |

## 3. 保留并说明

- `TrackSettings.embed_error`、`update_error`、`view_updates_title`、
  `view_updates_text` 在 I-06 中接入实际错误与更新面板展示，已有读取点，
  不属于死配置。
- `src/chat/chat_env.py`、`src/summary/summary_env.py` 是被 `.gitignore`
  排除的本地私有提示词文件，无模块导入。删除会破坏用户本地内容，按
  本地数据保留，不计入仓库死代码。
- `ConfigDiff.requires_restart`、`l1_keys` 等由测试与调用方使用，静态
  分析的低置信度提示不构成死代码。
- Discord 事件处理器、指令回调、按钮与 DynamicItem 由框架动态调用，
  不按静态调用图删除。

## 4. 本轮复核

配置示例复审涉及以下文件：

- `config/examples/` 下的提示词与配置示例由配置加载器、测试与文档引用，
  不属于死文件。
- `docs/` 下的文档由 `readme.md` 与 `docs/deployment.md` 引用。
- `scripts/check_dependencies.py` 与 `scripts/lock_requirements.py` 由
  `tests/test_dependency_manifest.py`、`requirements*.txt` 与部署文档引用。

上述文件曾被删除，当前已恢复。它们没有被业务代码导入，但被测试、文档
或运维流程引用，不属于死代码。

## 5. 结论

- 已确认的删除项均有调用点或定义核实依据。
- 未发现需要在本轮新增删除的配置项或脚本。
- 未执行全仓库静态扫描，未对动态调用入口作删除判断。
