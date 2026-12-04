# 生产部署说明

## 1. 部署文件

| 文件 | 用途 |
| --- | --- |
| `Dockerfile` | 生产镜像，只安装 `requirements.lock`，以非 root 用户运行 |
| `docker-compose.prod.yml` | 生产栈，包含 app 与 MySQL 8.0 |
| `.dockerignore` | 排除密钥、本地配置、缓存与运行数据 |
| `requirements.lock` | 56 个发行包的精确版本 |
| `requirements-dev.txt` | 开发依赖，通过 `-r requirements.lock` 复用生产版本 |
| `.devcontainer/Dockerfile` | 开发镜像，安装 `requirements-dev.txt` |

开发用的 `docker-compose.yml` 保留源码挂载，用于本地编辑。
生产栈与开发栈相互独立，避免开发覆盖项进入生产。

## 2. 先决条件

- Docker Engine 与 Docker Compose v2（`docker compose` 子命令）。
- 可访问 Discord、LLM 服务与镜像仓库的网络。
- Discord Bot Token、目标 Guild ID、论坛频道 ID 与管理员用户 ID。
- 一个可用的 MySQL 8.0 实例；生产栈默认使用 compose 内的 `db` 服务。

## 3. 配置准备

1. 复制 `.env.example` 为 `.env`，填写必填项：

   - `DISCORD_TOKEN`
   - `TARGET_GUILD_ID` 或 `TARGET_GUILD_IDS`
   - `ADMIN_IDS`
   - `ALLOWED_CHANNELS`
   - `MYSQL_USER`、`MYSQL_PASSWORD`、`MYSQL_DATABASE`、`MYSQL_ROOT_PASSWORD`

2. 准备 `config/` 下的私有文件：

   - `chat_prompt.txt`：Chat 启用时必需，Native 与 Disabled 模式同样需要。
   - `chat_prefix_prompt.txt`、`chat_tool_retry_prefix_prompt.txt`、
     `custom_tool_prompt.txt`：仅 `TOOL_CALL_MODE=custom` 时必需。
   - `summary_prompt.txt`：Summary 启用时必需。
   - `mcp.json`：`MCP_ENABLED=1` 时必需。
   - `runtime.env`：可选，用于热更；不可热更键不得写入。

   从示例复制并填入实际内容：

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

   `runtime.env.example` 中的 `ADMIN_IDS`、`ALLOWED_CHANNELS` 与
   `LLM_ALLOW_CHANNELS` 默认注释，复制后不会清空 `.env` 中已有的权限。
   需要覆盖时取消注释并填写；显式留空才会把列表置空。

   `config/*` 不进入仓库，也不进入生产镜像；生产 compose 以只读方式挂载
   `./config` 到 `/app/config`。示例文件位于 `config/examples/`。
   各提示词的作用、消息角色与工具模式对应关系见
   [配置与提示词文件](configuration.md)。

   从旧版仓库升级时，先在旧仓库之外运行
   `python scripts/migrate_config.py --source <旧仓库> --output <新目录>`。
   脚本只静态解析旧 `.env` 与旧提示词模块，不执行旧代码，不覆盖旧配置，
   不修改数据库。迁移产物位于 `--output` 指定的新目录；核对
   `migration-report.md` 后，将 `output/.env` 与 `output/config/` 复制到
   实际运行目录（开发为仓库根目录与 `config/`，生产为部署目录及只读挂载的
   `config/`）。替换前先备份现有 `.env` 与 `config/`；迁移脚本不会覆盖
   已存在的输出目录。容器部署需要重新创建 app 容器
   （`docker compose -f docker-compose.prod.yml up -d --build`）以读取新配置；
   仅 L1/L2 键可使用热更新，数据库端口等 L3 键必须重启。
   旧版 `BODY_ARGUMENT` 中的 `stream` 会被迁移脚本识别；如果手工修改配置，
   应删除该字段并改用 `LLM_STREAM`。预检会以
   `BODY_ARGUMENT 不能覆盖 stream` 明确拒绝启动。

3. 不要提交 `.env`、`config/`、`src/chat/chat_env.py` 与
   `src/summary/summary_env.py`。这些路径已被 `.gitignore` 与
   `.dockerignore` 排除。

## 4. 启动与停止

```bash
# 构建并启动
docker compose -f docker-compose.prod.yml up -d --build

# 查看状态
docker compose -f docker-compose.prod.yml ps

# 查看日志
docker compose -f docker-compose.prod.yml logs -f app

# 停止
docker compose -f docker-compose.prod.yml down

# 停止并删除数据库数据卷（不可恢复）
docker compose -f docker-compose.prod.yml down -v
```

生产栈不向宿主机发布 MySQL 端口。需要在宿主机执行数据库操作时，
使用 `docker compose exec db mysql ...`。

## 5. 数据与日志

- `db_data`：MySQL 数据目录，命名卷持久化。
- `bot_logs`：挂载到 `/var/log/dcbot`，供 `LOG_FILE_ENABLED=1` 时写入。
- 默认 `LOG_FILE_ENABLED=0`，日志输出到标准输出，由容器日志驱动收集。
  停止时应用先执行有界关闭；仍阻塞的日志 I/O 由
  `stop_grace_period: 30s` 兜底。

## 6. 数据库初始化与迁移

`MyBot.setup_hook` 在启动时执行：

1. 创建连接池并执行 `SELECT 1` 健康检查。
2. 执行 `src/track/db.py::setup_database`，创建 Track 表并应用
   `managed_threads_last_update_at_v1` 迁移。
3. `LOTTERY_SETUP=1` 时执行 `src/lottery/db.py::setup_lottery_tables`，
   按固定顺序应用建表、索引与旧数据迁移。

DDL 使用 `IF NOT EXISTS` 与列检查，重复执行不会删除业务记录。
升级前仍应先备份数据库：

```bash
docker compose -f docker-compose.prod.yml exec -T db \
  mysqldump -u root -p"$MYSQL_ROOT_PASSWORD" "$MYSQL_DATABASE" > backup.sql
```

## 7. 升级与回滚

升级：

```bash
git pull
docker compose -f docker-compose.prod.yml build --pull
docker compose -f docker-compose.prod.yml up -d
docker compose -f docker-compose.prod.yml logs -f app
```

回滚：

1. 切回上一个已验收的提交或标签。
2. 重新构建并启动。
3. 数据库迁移是增量且可重复执行的；如新版本已写入新列或新表，
   回滚旧版本不会删除这些结构。涉及数据语义的回滚必须先恢复备份。

## 8. 启动失败排查

- 退出码 2：配置无效。`main.py` 在加载配置阶段失败，日志会给出字段名。
- 退出码 1：日志运行时初始化失败或 Bot 启动失败。
- 常见原因：`TARGET_GUILD_IDS` 为空、Prompt 文件缺失、数据库不可达、
  Token 无效、Bot 缺少论坛频道权限。
- 数据库未就绪时，生产栈通过 `db` 的 healthcheck 等待后再启动 app。
- 运行状态可通过 `/bot 运行状态` 查询；该命令只对 `ADMIN_IDS` 开放。

## 9. 部署前检查

```bash
python -m pip install -r requirements-dev.txt
python scripts/check_dependencies.py
python scripts/lock_requirements.py --check
python -m compileall -q main.py src scripts tests
python -m ruff check main.py src tests scripts
pyright
python -m pytest -q
python -m pip_audit -r requirements.lock
```

`pip-audit` 需要访问漏洞数据库；离线环境可跳过，其余检查均为本地执行。

## 10. 安全与限制

- 生产镜像使用 `appuser` 运行，不使用 root。
- 生产 app 容器通过 `env_file: .env` 获取配置；开发 app 容器不使用
  `env_file`，通过挂载读取 `/workspace/.env`。两者都不会把 `.env` 写入镜像。
- 数据库容器只接收 MySQL 初始化变量，不注入 Discord Token 或 LLM Key。
- `config/` 以只读方式挂载。
- MySQL 端口不发布到宿主机。
- 生产 compose 固定 `mysql:8.0` 并使用 `mysql_native_password`。
  改用 MySQL 8.4 及以上版本或 caching_sha2 认证前，必须加入
  `cryptography` 并重新执行完整检查。
- 镜像基础标签为 `python:3.11-alpine`。正式发布建议改用镜像摘要固定，
  避免基础镜像漂移。
- 没有 HTTP 健康检查端点。健康状态由进程内 `HealthRegistry`、
  容器重启策略、日志与 `/bot 运行状态` 共同观察。
