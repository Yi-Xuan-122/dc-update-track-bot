# 配置与提示词文件

本文说明程序读取的外部配置文件、读取位置、生效时机与最小集合。
示例位于 `config/examples/`，真实文件位于 `config/` 与仓库根目录，
均不进入版本控制。

## 1. 外部配置文件总览

| 文件 | 配置键 | 读取位置 | 何时需要 |
| --- | --- | --- | --- |
| `.env` | 全部已知键 | `src/config.py::_load_values` | 启动时 |
| `config/runtime.env` | 可热更键 | `src/config.py::_load_values` | 可选 |
| `config/chat_prompt.txt` | `CHAT_PROMPT_FILE` | `src/chat/chat_src.py::load_chat_prompts` | `LLM_CHAT_SETUP=1` |
| `config/chat_prefix_prompt.txt` | `CHAT_PREFIX_PROMPT_FILE` | 同上 | Chat 启用且 `TOOL_CALL_MODE=custom` |
| `config/chat_tool_retry_prefix_prompt.txt` | `CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE` | 同上 | 同上 |
| `config/custom_tool_prompt.txt` | `CUSTOM_TOOL_PROMPT_FILE` | `src/tools/runtime.py::custom_tools_prompt` | 同上，且存在可见工具 |
| `config/summary_prompt.txt` | `SUMMARY_PROMPT_FILE` | `src/summary/summary_command.py` | `SUMMARY_SETUP=1` |
| `config/mcp.json` | `MCP_CONFIG_FILE` | `src/mcp/config.py::load_mcp_config` | `MCP_ENABLED=1` |

相对路径以进程工作目录为基准。容器内工作目录为 `/app`。

启动校验由 `src/config.py::_validate_enabled` 执行，只在对应功能启用时
检查文件是否存在。Chat 启用时校验 `chat_prompt.txt`；仅在
`TOOL_CALL_MODE=custom` 时额外校验两个 Prefix Prompt 与
`custom_tool_prompt.txt`；Summary 启用时校验 `summary_prompt.txt`；
MCP 启用时校验 `mcp.json`。

启用任一 LLM 功能（Chat、Summary、Lottery）时，还会执行 Provider 静态
预检：校验 `MODEL`（含尾部 `#` 归一化后）、端点 URL（scheme、主机、
显式端口范围、控制字符、`{model}` 替换与 `BASE_URL` 拼接结果）、
`ADDITIONAL_HEADER` 与 `BODY_ARGUMENT` 格式、Header 大小写归一化后的
重复、Header 值的控制字符与编码、受保护 Header/Body 冲突，以及
`LLM_API_KEY` 与认证 Header 的一致性。流式与非流式请求都会实际发生，
两种模式下均不得出现固定 Header 冲突。预检不发起网络请求，也不限制
localhost、私有网络、IPv6 或 Docker 内部服务地址；规则直接复用各
Provider 的类属性、认证头静态方法与运行时 Header 合并逻辑。

## 2. 加载顺序与优先级

1. 进程环境变量与 `.env` 合并，进程环境变量优先。
2. `config/runtime.env` 覆盖前两者的同名键，来源标记为 `runtime`。
3. `runtime.env` 出现不可热更键或未知键时启动失败，错误信息包含键名。

`config/examples/runtime.env.example` 默认只启用 `LOG_LEVEL`。
`ADMIN_IDS`、`ALLOWED_CHANNELS`、`LLM_ALLOW_CHANNELS` 以注释形式给出，
复制示例不会清空 `.env` 中已有的管理员与频道白名单。需要覆盖时取消
注释并填写；显式留空（`KEY=`）才会把对应列表置空。

### 2.1 容器与配置来源

- 开发栈 `docker-compose.yml` 不使用 `env_file` 注入应用容器；容器通过
  `.:/workspace` 挂载直接读取 `/workspace/.env`。Compose 的变量插值仍使用
  项目根目录 `.env`，但不会把其他变量注入数据库容器。
- 生产栈 `docker-compose.prod.yml` 的 app 仍通过 `env_file: .env` 获取完整
  配置与凭据；`config/` 以只读方式挂载。生产数据库容器只接收
  `MYSQL_DATABASE`、`MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_ROOT_PASSWORD`。
- `MYSQL_PORT` 是应用连接数据库的目标端口，默认 3306。
  `MYSQL_HOST_PORT` 只用于开发 Compose 把 MySQL 发布到宿主机，默认 3307，
  不属于应用运行时配置，也不参与热更新。
- 修改 `.env` 后，L1/L2 热更只重新读取配置快照；端口、数据库与容器级参数
  按 L3 处理，需要重启进程或重建容器。

不可热更键（`_L3_KEYS`）为：`DISCORD_TOKEN`、`BOT_TOKEN`、`MYSQL_*`、
`POOL_SIZE`、`TARGET_GUILD_ID`、`TARGET_GUILD_IDS`、`LOTTERY_SETUP`、
`LOTTERY_PREVIEW_*`、`LOTTERY_DRAW_*`、`LOTTERY_DELIVERY_*`、
`LOTTERY_RETRY_*`、`LOTTERY_QUERY_BATCH`、`LOTTERY_IDLE_INTERVAL`。

热更等级由 `src/config_reload.py::classify_key` 决定：

- L1：发布新快照并调用 `update_config`，提示词文件会重新读取。
- L2：切换 LLM、MCP、Agent 等服务代际，包含 `chat.enabled`、
  `summary.enabled`、`llm.*`、`mcp.*`、`agent.*`。
- L3：必须重启进程。

## 3. 工具模式与文件的对应关系

| 模式 | Chat Prompt | Prefix Prompt | Custom Tool Prompt | 说明 |
| --- | --- | --- | --- | --- |
| `native` | 必需 | 不使用 | 不使用 | 使用 provider 原生工具协议 |
| `custom` | 必需 | 必需 | 必需 | 使用文本标记触发工具 |
| `disabled` | 必需 | 不使用 | 不使用 | 不提供任何工具 |

`native` 与 `disabled` 模式不会读取 Prefix 相关文件，也允许这些路径
不存在。`custom` 模式下，`custom_tool_prompt.txt` 只在存在可见工具且
`custom_tools_prompt` 被调用时读取。

Custom 模式还受以下键影响：

- `ENABLE_CUSTOM_TOOLS`：为 0 时不注册本地 Custom 工具，Custom 模式下
  可能没有任何可见工具，`custom_tool_prompt.txt` 也不会被读取。
- `SEARXNG_URL`：搜索工具的目标地址；空时搜索工具返回未配置错误。
- `CHAT_MAX_TOOL_ROUNDS`：Chat 侧单次请求的最大工具轮数；实际轮数
  还会被 `AGENT_MAX_TOOL_ROUNDS` 限制。

`.env.example` 默认只启用 `TOOL_CALL_MODE=native`。`GEMINI_TOOL_CALL`
作为旧版兼容键以注释形式保留，不同时启用；仅在未设置 `TOOL_CALL_MODE`
时生效，`gemini` 映射为 `native`，`custom` 映射为 `custom`。

## 4. 各 Prompt 的作用与使用时机

### 4.1 `chat_prompt.txt`

作为 Chat 请求的 system 消息正文。程序会在其后自动追加
`[System Seed : <随机数>]。` 与当前模式说明：`custom` 模式追加
`<custom_tool_call>` 与 `<||reply_end||>` 的使用要求，`native` 模式要求
按原生协议结束，`disabled` 模式要求直接回复。

读取时机：Chat Cog 构造时与 L1 热更时。

### 4.2 `chat_prefix_prompt.txt`

仅 `custom` 模式读取，作为 Assistant Prefix Prompt 使用。内容会作为
assistant 消息插入两处：

1. 请求开始时，追加在历史记录之后，给出思维链或输出格式的起始骨架。
2. 每次工具执行完成后，追加在工具结果之后，把对话引导回调用格式。
   工具实际执行结果为失败时也按同样位置追加。

读取时机：Chat Cog 构造时与 L1 热更时。

### 4.3 `chat_tool_retry_prefix_prompt.txt`

仅 `custom` 模式读取，作为 Tool Retry Prefix Prompt 使用。当模型输出的
`<custom_tool_call>` 内容无法被 `src/tools/custom_parser.py` 解析时，
程序先追加一条解析错误提示，再追加本文件内容作为 assistant 消息，
用于后续输出。工具执行失败与普通轮次不使用本文件。

读取时机：Chat Cog 构造时与 L1 热更时。

### 4.4 `custom_tool_prompt.txt`

仅 `custom` 模式读取。`ToolRuntime.custom_tools_prompt` 先生成
`<custom_tool_list>` 与当前可见工具的 JSON Schema，再拼接本文件内容，
最后把整段文本追加到 system 消息末尾。本文件只说明调用格式，不提供
工具清单。

读取时机：每次构造 system 消息且存在可见工具时。

### 4.5 `summary_prompt.txt`

作为 Summary 请求的 system 消息正文。读取时机：Summary Cog 构造时与
L1 热更时。

### 4.6 消息角色汇总

| 文件 | 进入模型上下文的角色 | 注入位置 |
| --- | --- | --- |
| `chat_prompt.txt` | system | 请求的 system 字段 |
| `chat_prefix_prompt.txt` | assistant | 初始消息末尾与工具结果之后 |
| `chat_tool_retry_prefix_prompt.txt` | assistant | 工具调用解析失败提示之后 |
| `custom_tool_prompt.txt` | system | 工具 Schema 之后的 system 末尾 |
| `summary_prompt.txt` | system | Summary 请求的 system 字段 |

除 system 消息外，两个 Prefix Prompt 都以 assistant 消息插入，不是
system 消息。它们会整段进入模型上下文，因此不能写入 `#` 注释行。

## 5. Custom 工具调用标记

新版实现只识别以下标记：

| 标记 | 作用 | 实现位置 |
| --- | --- | --- |
| `<custom_tool_call>` | 调用开始 | `src/tools/custom_parser.py` |
| `</custom_tool_call>` | 调用结束 | 同上 |
| `<||tool_end||>` | 停止生成工具的序列 | `src/chat/chat_src.py` |
| `<||reply_end||>` | 停止生成普通回复的序列 | 同上 |

调用体格式由 `src/chat/tool_src/tool_base.py` 的 `ToolLexer` 与
`ToolParser` 约束：必须以 `name="工具名"` 开头，后续参数写作
`"参数名"=值`；值可以是双引号字符串、整数、浮点数、`true`/`false`
或方括号数组；参数之间可以用逗号分隔。

`config/examples/custom_tool_prompt.txt.example` 中的示例与本解析器一致。
解析器不要求整段模型输出以 `<custom_tool_call>` 开头：它允许思维链文本
出现在标记之前，但标记内部必须是合法调用体。

## 6. 可选扩展请求配置

`ADDITIONAL_HEADER` 与 `BODY_ARGUMENT` 使用同一套 YAML 标量映射格式：
每行 `- 键 : 标量`，只接受字符串、整数、浮点数与布尔值。

`LLM_STREAM` 控制是否使用流式请求，默认关闭。流式开关由请求构建层
处理，不得写入 `BODY_ARGUMENT`。

`BODY_ARGUMENT` 不能覆盖 Adapter 生成的字段。受保护键为：`model`、
`messages`、`contents`、`tools`、`stream`、`system`、`systemInstruction`、
`generationConfig`、`temperature`、`max_tokens`、`stop`、
`stop_sequences`、`tool_choice`。不同 Provider 的可追加字段不同：

- openai：可追加 `top_p`、`frequency_penalty`、`presence_penalty`、
  `seed` 等。
- anthropic：可追加 `top_p`、`top_k`、`metadata` 等。
- gemini：`generationConfig` 受保护，不能通过本项设置温度或采样参数。

`ADDITIONAL_HEADER` 不能覆盖 `content-type`、`accept`、`authorization`、
`x-api-key`、`x-goog-api-key`、`anthropic-version` 等认证头。`accept`
在流式与非流式请求中的固定值不同，因此自定义值无法同时匹配两种模式，
预检会拒绝这类配置。示例默认留空，避免与 `LLM_API_KEY` 自动生成的头冲突。

## 7. 从示例复制为实际运行配置

```bash
mkdir -p config
cp config/examples/chat_prompt.txt.example config/chat_prompt.txt
cp config/examples/summary_prompt.txt.example config/summary_prompt.txt
cp config/examples/mcp.json.example config/mcp.json
cp config/examples/runtime.env.example config/runtime.env

# 仅 TOOL_CALL_MODE=custom 时需要
cp config/examples/chat_prefix_prompt.txt.example config/chat_prefix_prompt.txt
cp config/examples/chat_tool_retry_prefix_prompt.txt.example config/chat_tool_retry_prefix_prompt.txt
cp config/examples/custom_tool_prompt.txt.example config/custom_tool_prompt.txt
```

复制后按实际需求修改 `config/chat_prompt.txt` 与
`config/summary_prompt.txt`。这两个文件会被整段作为 system 消息发送，
不要写入 `#` 注释行或非 Prompt 的说明文字。

`chat_prefix_prompt.txt.example` 与 `chat_tool_retry_prefix_prompt.txt.example`
只保留旧版公开示例中的空白骨架；使用者应把它们改成自己的会话引导文本。
仓库不包含任何私人 Prompt。

## 8. 离线一致性检查

以下命令不连接 Discord、LLM、MCP 或 MySQL：

```bash
python -m pytest -q tests/test_config_examples.py tests/test_config_migration.py
python scripts/check_dependencies.py
python scripts/lock_requirements.py --check
```

`tests/test_config_examples.py` 检查示例文件存在且非空、示例内容可被
Custom 解析器解析、`mcp.json.example` 可被 `load_mcp_config` 解析、
`runtime.env.example` 只包含可热更键且不会清空权限，以及
`load_config` 在 Native、Custom、Disabled 三种模式下的必需性判断。

`tests/test_config_migration.py` 在临时目录构造虚构旧版配置，调用真实的
`scripts/migrate_config.py` 与新版 `load_config`，核对 Prefix 内容、新路径、
默认值补全与 Schema 拒绝。

## 9. 旧版示例的迁移说明

`src/chat/chat_env.py.example` 与 `src/summary/summary_env.py.example`
是旧版模块式配置的公开示例。程序不再导入 `src/chat/chat_env.py` 或
`src/summary/summary_env.py`，两者已被 `.gitignore` 与 `.dockerignore`
排除。迁移时注意：

1. 旧示例中的 `FINAL_PROMPT` 与 `final_prompt` 没有对应实现。新版由
   `chat_src._build_system_prompt` 自动追加 System Seed 与模式说明。
2. 旧示例中的 `<||command||>` 与 `<|no-trans|>` 不是新版标记。新版使用
   `<||tool_end||>` 与 `<||reply_end||>`，其他控制字符会被当作普通文本。
3. `src/chat/chat_env.py.example` 中 `FINAL_PROMPT` 的三引号与后续
   `CUSTOM_PROMPT_1` 定义错位，该文件不是合法 Python。可完整提取的
   Prompt 为 `SYSTEM_PROMPT` 与 `CUSTOM_TOOL_PROMPT`。
4. `GEMINI_TOOL_CALL` 是兼容键，仅在未设置 `TOOL_CALL_MODE` 时生效。
5. `mcp.json` 中的 `${NAME}` 在解析阶段无条件展开，即使该 Server 的
   `enabled` 为 `false`。未准备对应环境变量时必须删除该占位符。
6. 旧示例用 `\n` 字面转义表示换行。转换到 `config/examples/*.txt.example`
   时已还原为真实换行，段落结构不变。

### 9.1 命名映射

| 旧名称 | 新名称 |
| --- | --- |
| `CUSTOM_PROMPT_1`、`custom_prompt_1` | `PREFIX_PROMPT`、`prefix_prompt` |
| `CHAT_CUSTOM_1_FILE`、`chat_custom_1.txt` | `CHAT_PREFIX_PROMPT_FILE`、`chat_prefix_prompt.txt` |
| `CUSTOM_PROMPT_2`、`custom_prompt_2` | `TOOL_RETRY_PREFIX_PROMPT`、`tool_retry_prefix_prompt` |
| `CHAT_CUSTOM_2_FILE`、`chat_custom_2.txt` | `CHAT_TOOL_RETRY_PREFIX_PROMPT_FILE`、`chat_tool_retry_prefix_prompt.txt` |

`CUSTOM_TOOL_PROMPT`、`CUSTOM_TOOL_PROMPT_FILE` 与 `custom_tool_prompt.txt`
不参与本次重命名。`ChatSettings` 字段为 `prefix_prompt_file` 与
`tool_retry_prefix_prompt_file`。

### 9.2 迁移脚本

`scripts/migrate_config.py` 在本机离线运行：

```bash
python scripts/migrate_config.py --source /path/to/old --output /path/to/new
```

- `--source`：旧仓库目录。脚本只读取 `.env`、`src/chat/chat_env.py` 与
  `src/summary/summary_env.py`；Python 配置用 AST 静态解析，不执行旧代码。
- `--output`：新目录，必须不存在。脚本不覆盖旧配置，不修改数据库，
  不连接任何服务。
- 旧 `CUSTOM_PROMPT_1` 写入 `config/chat_prefix_prompt.txt`，旧
  `CUSTOM_PROMPT_2` 写入 `config/chat_tool_retry_prefix_prompt.txt`。
- 新版缺失的配置项按 `load_config` 的实际默认值补全，并在
  `migration-report.md` 中列出；报告不包含凭据与提示词正文。
- 目标仓库的配置键集合与脚本映射不一致时，脚本直接拒绝运行。

## 10. 安全约束

- `.env`、`config/*`、`src/chat/chat_env.py`、`src/summary/summary_env.py`
  均已被忽略，不得提交。
- `config/examples/` 是唯一允许提交的配置示例目录。
- 生产 compose 以只读方式挂载 `./config` 到 `/app/config`。
- 示例文件中不得出现真实 Token、API Key、私有服务器 ID 或私人 Prompt。
