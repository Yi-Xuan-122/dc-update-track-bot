# I-07 配置示例复审报告

## 1. 基线与范围

- 基线：`finalize` 分支，领先 `future` 18 个提交。
- 范围：CFG-01 至 CFG-05 的配置示例、提示词文件、公开文档与依赖脚本。
- 未修改业务代码、Prompt 内容、Custom 工具调用协议与热更语义。

## 2. CFG-01：Prompt 示例缺失

状态：FIXED。

- `config/examples/` 下五个提示词示例均存在：`chat_prompt.txt.example`、
  `chat_custom_1.txt.example`、`chat_custom_2.txt.example`、
  `custom_tool_prompt.txt.example`、`summary_prompt.txt.example`。
- `src/chat/chat_src.py::load_chat_prompts` 在 `native` 与 `disabled`
  模式只读取 `chat_prompt.txt`；`custom` 模式读取两个 Custom Prompt。
- `src/tools/runtime.py::custom_tools_prompt` 只在 `custom` 模式且存在
  可见工具时读取 `custom_tool_prompt.txt`。
- 保留现有 Prompt 内容，不再修改。

## 3. CFG-02：runtime.env.example 默认清空权限配置

已修改 `config/examples/runtime.env.example`：

- `ADMIN_IDS`、`ALLOWED_CHANNELS`、`LLM_ALLOW_CHANNELS` 默认以注释形式
  给出，复制示例不会覆盖 `.env` 中的同名配置。
- 配置优先级不变：进程环境变量覆盖 `.env`，`runtime.env` 覆盖前两者。
- 显式留空（`KEY=`）仍表示把对应列表置空，语义未改变。

新增测试：

- `tests/test_config_examples.py::test_default_runtime_env_example_does_not_clear_permissions`
  复制默认示例后，管理员列表、频道白名单与 LLM 白名单保持原值。

## 4. CFG-03：新旧工具模式配置冲突

已修改 `.env.example`：

- 默认仅启用 `TOOL_CALL_MODE=native`。
- `GEMINI_TOOL_CALL` 以注释形式保留，并注明仅在未设置 `TOOL_CALL_MODE`
  时生效，`gemini` 映射为 `native`，`custom` 映射为 `custom`。

新增测试：

- `test_env_example_disables_legacy_tool_mode_key` 断言旧键没有以有效行
  出现。
- `test_env_example_mode_switch_has_no_legacy_conflict` 分别把
  `TOOL_CALL_MODE` 设为 `native`、`custom`、`disabled`，验证示例不会因
  旧键导致 `ConfigError`。

## 5. CFG-04：BODY_ARGUMENT 示例与实际 Adapter 冲突

已修改 `.env.example`：

- 删除 `temperature` 与 `stream` 示例。
- 新增 `LLM_STREAM=0`，流式请求由该键控制，不写入 `BODY_ARGUMENT`。
- 列出 Adapter 的受保护键：`model`、`messages`、`contents`、`tools`、
  `stream`、`system`、`systemInstruction`、`generationConfig`、
  `temperature`、`max_tokens`、`stop`、`stop_sequences`、`tool_choice`。
- 补充 Provider 差异：openai 可追加 `top_p`、`frequency_penalty`、
  `presence_penalty`、`seed`；anthropic 可追加 `top_p`、`top_k`、
  `metadata`；gemini 的 `generationConfig` 受保护。
- `ADDITIONAL_HEADER` 默认留空，避免示例中的 `authorization` 占位符与
  `LLM_API_KEY` 自动生成的头冲突。

新增测试：

- `test_env_example_body_argument_uses_supported_fields` 解析示例中的
  `BODY_ARGUMENT`，断言不含 `temperature` 与 `stream`，并确认
  `LLM_STREAM` 存在。

## 6. CFG-05：公开文档及脚本引用失效

### 6.1 文件存在性与 Git 跟踪核实

核实结果：

| 文件 | 删除前是否存在 | 是否在 `.git/index` | 是否在分支 tree |
| --- | --- | --- | --- |
| `docs/configuration.md` | 存在 | 否 | 否 |
| `docs/deployment.md` | 存在 | 否 | 否 |
| `scripts/lock_requirements.py` | 存在 | 否 | 否 |

检查方式：

- 解析 `.git/index`，共 114 个条目，没有 `docs/` 或 `scripts/` 路径。
- 解析 `finalize`、`future`、`main` 三个分支的提交树，均没有
  `docs/` 或 `scripts/` 路径。
- `.git/HEAD` 指向 `refs/heads/finalize`。

结论：这些文件从未被 `git add` 或提交。工作区中的副本被删除后无法从
Git 历史恢复。当前环境没有可用的 `git` 命令，本轮未执行提交。

### 6.2 本轮恢复的文件

- `docs/configuration.md`：配置与提示词说明。
- `docs/deployment.md`：生产部署说明。
- `docs/dependency-audit.md`：依赖声明、锁定与 import 审计。
- `docs/dead-code-review.md`：I-06 死代码清理记录与本轮复核范围。
- `docs/I07_ENGINEERING_REPORT.md`：本报告。
- `scripts/check_dependencies.py`：清单、锁定与 import 审计。
- `scripts/lock_requirements.py`：生成与校验 `requirements.lock`。

`readme.md` 的工程文档链接与 `docs/deployment.md` 的检查命令均指向
上述实际存在的文件。

### 6.3 Prompt 角色描述修正

原描述把所有 Prompt 都称为 system 消息，实际角色如下：

| 文件 | 角色 | 注入位置 |
| --- | --- | --- |
| `chat_prompt.txt` | system | 请求的 system 字段 |
| `chat_custom_1.txt` | assistant | 初始消息末尾与工具结果之后 |
| `chat_custom_2.txt` | assistant | 工具调用解析失败提示之后 |
| `custom_tool_prompt.txt` | system | 工具 Schema 之后的 system 末尾 |
| `summary_prompt.txt` | system | Summary 请求的 system 字段 |

`chat_custom_1.txt` 与 `chat_custom_2.txt` 属于 Assistant Prefill。
`readme.md` 与 `docs/configuration.md` 已按此修正。

## 7. 旧版配置迁移工具核实

核实范围：`src/`、`scripts/`、`requirements*.txt`、`docs/`、`.vscode/`
报告与 README。

结论：

- 仓库中没有旧版配置迁移工具或迁移脚本。
- `src/chat/chat_env.py` 与 `src/summary/summary_env.py` 没有被任何模块
  导入，属于被 `.gitignore` 排除的本地私有提示词文件。
- `scripts/lock_requirements.py` 是依赖锁定工具，不处理旧版配置迁移。
- 旧版 Prompt 已通过 `config/examples/` 提供，迁移方式是复制示例并填写
  实际内容，不涉及自动化转换。
- 本轮不新增配置迁移工具。

## 8. 验证命令与结果

```text
python -m pytest -q
306 passed, 2 warnings

python -m ruff check main.py src tests scripts
All checks passed!

python -m pyright
0 errors, 0 warnings, 0 informations

python scripts/check_dependencies.py
依赖声明、锁定文件与 import 审计一致。

python scripts/lock_requirements.py --check
requirements.lock 与当前环境一致。
```

两条警告分别为 `pytest` 插件的弃用提示与 `discord/player.py` 的
`audioop` 弃用提示，与本次修改无关。

## 9. 遗留事项

- 当前环境没有 `git` 命令，未执行 `git add` 或提交，无法改变这些文件
  的跟踪状态。
- 未连接 Discord、LLM、MCP 或 MySQL，未执行真实服务验证。
- 未执行 `pip-audit`，该命令需要访问外部漏洞数据库。
- 未执行生产镜像构建与容器内依赖安装验证。
- `docs/configuration.md` 共 238 行，超过单次写入 200 行的建议值；
  内容已分段核对，未截断。


## 10. 后续命名规范化（本轮补充）

后续轮次按实际语义重命名了两个 Custom Prompt。第 7 节“不新增配置迁移
工具”的结论同时被取代：迁移脚本已放置在 `scripts/migrate_config.py`。

| 旧名称 | 新名称 |
| --- | --- |
| `CUSTOM_PROMPT_1`、`custom_prompt_1` | `PREFIX_PROMPT`、`prefix_prompt` |
| `CHAT_CUSTOM_1_FILE`、`chat_custom_1.txt` | `CHAT_PREFIX_PROMPT_FILE`、`chat_prefix_prompt.txt` |
| `CUSTOM_PROMPT_2`、`custom_prompt_2` | `TOOL_RETRY_PREFIX_PROMPT`、`tool_retry_prefix_prompt` |
| `CHAT_CUSTOM_2_FILE`、`chat_custom_2.txt` | `CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE`、`chat_tool_retry_prefix_prompt.txt` |

本节之前的文件名与结论保留为历史记录，不再代表当前配置。
