# 依赖审计与锁定

## 1. 文件职责

| 文件 | 职责 |
| --- | --- |
| `requirements.txt` | 生产直接依赖声明，供人工审阅与重新锁定 |
| `requirements.lock` | 生产依赖闭包的精确版本，镜像安装使用 |
| `requirements-dev.txt` | 开发工具，通过 `-r requirements.lock` 复用生产版本 |
| `pyproject.toml` | 项目元数据、开发依赖声明与检查工具配置 |
| `scripts/check_dependencies.py` | 校验清单、锁定文件与源码 import |
| `scripts/lock_requirements.py` | 生成或校验 `requirements.lock` |

## 2. 生产直接依赖

| 发行包 | 声明 | 用途 |
| --- | --- | --- |
| `discord.py` | `>=2.6.4` | Discord 网关、Cog、指令与组件 |
| `python-dotenv` | `>=1.0.0` | 读取 `.env` 与 `config/runtime.env` |
| `aiomysql` | `>=0.3.2` | MySQL 异步连接池与事务 |
| `httpx` | `>=0.28.1` | LLM、工具 HTTP 与图片下载 |
| `httpx2` | `>=2.17.1` | MCP SDK 传输层与 `src/mcp/client.py` |
| `psutil` | `>=7.2.2` | `/bot 运行状态` 的 CPU 与内存查询 |
| `trafilatura` | `>=2.0.0` | 网页正文抽取 |
| `mcp` | `==2.3.0` | MCP 客户端 SDK |
| `jsonschema` | `==4.26.0` | 工具参数 JSON Schema 校验 |
| `Pillow` | `>=11.0.0` | 图片格式、尺寸与解码校验 |

直接依赖共 10 项。`mcp` 与 `jsonschema` 使用精确版本，避免协议与
Schema 行为漂移；其余依赖允许补丁与次版本更新，由锁定文件固定实际
安装版本。

## 3. 生产锁定集合

`requirements.lock` 由 `scripts/lock_requirements.py` 生成，包含 56 个
发行包的精确版本。生成过程：

1. 读取 `requirements.txt` 的直接依赖。
2. 从当前已安装环境递归解析 `importlib.metadata.requires`，跳过仅对
   extra 生效的依赖。
3. 规范化发行包名称，按名称排序，写入 `name==version`。

校验过程比较两组集合：

- 生产闭包存在但锁定文件缺失的包。
- 锁定文件存在但生产闭包不再需要的包。
- 两边都存在但版本不一致的包。

任一问题都会返回非零退出码。当前环境的生产闭包与锁定文件完全一致。

## 4. 开发依赖

`requirements-dev.txt` 共 7 项固定版本：

| 发行包 | 版本 | 用途 |
| --- | --- | --- |
| `ruff` | `0.17.6` | 静态检查 |
| `pyright` | `1.1.414` | 类型检查 |
| `pytest` | `9.2.0` | 测试运行 |
| `pytest-asyncio` | `1.5.0` | 异步测试 |
| `pip-audit` | `2.10.1` | 依赖漏洞审计 |
| `vulture` | `2.16` | 未使用代码扫描 |
| `packaging` | `26.4` | 依赖版本与标记解析 |

开发依赖不进入生产镜像。`Dockerfile` 只复制并安装
`requirements.lock`。

## 5. 校验命令与当前结果

```text
python scripts/check_dependencies.py
依赖声明、锁定文件与 import 审计一致。

python scripts/lock_requirements.py --check
requirements.lock 与当前环境一致。
```

`check_dependencies.py` 同时校验源码中的第三方顶层导入。当前映射为：

| 导入名 | 发行包 |
| --- | --- |
| `PIL` | `pillow` |
| `aiomysql` | `aiomysql` |
| `discord` | `discord-py` |
| `dotenv` | `python-dotenv` |
| `httpx` | `httpx` |
| `httpx2` | `httpx2` |
| `jsonschema` | `jsonschema` |
| `mcp` | `mcp` |
| `psutil` | `psutil` |
| `trafilatura` | `trafilatura` |

出现未登记的第三方导入时，脚本会失败并给出文件路径与模块名。

## 6. 已知限制

- 锁定的版本取自当前开发环境。升级依赖后必须重新执行
  `python scripts/lock_requirements.py`，并运行完整测试与类型检查。
- 生产镜像基于 `python:3.11-alpine`。部分依赖没有 musllinux wheel 时
  在构建阶段编译，构建主机需要 `build-base` 与 `linux-headers`。
- `pip-audit` 依赖外部漏洞数据库，离线环境无法执行。
- 未在本轮执行真实镜像构建与容器内依赖安装验证。
