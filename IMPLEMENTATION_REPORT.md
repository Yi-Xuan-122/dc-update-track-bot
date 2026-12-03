# I-01 ~ I-04 业务场景整改实施报告

## 1. 整改范围与结论

本轮只处理 A、B、C、D 四组共 11 项明确整改问题。E 组暂缓事项与 F 组已接受行为未扩大设计范围。

| 编号 | 结论 | 主要落点 |
| --- | --- | --- |
| SCENE-01 | 已整改 | `src/chat/chat_src.py` |
| SCENE-03 | 已整改 | `src/summary/summary_command.py` |
| SCENE-04 | 已整改 | `src/summary/summary_aux.py`、`summary_command.py` |
| SCENE-05 | 已整改 | `src/chat/chat_src.py` |
| IMG-01 | 基线已实现，本轮复核 | `src/agent/service.py` |
| IMG-02 | 已整改 | `src/llm/types.py`、`src/tools/models.py`、`src/tools/runtime.py`、`src/agent/service.py`、`DiscordTool.py` |
| P2-09 | 基线已实现，本轮复核 | `src/agent/service.py` |
| SCENE-08 | 已整改 | `src/chat/chat_src.py`、`src/config.py` |
| SCENE-10 | 已整改 | `src/summary/summary_command.py` |
| SCENE-11 | 已整改 | `src/summary/summary_command.py` |
| SCENE-12 | 已整改 | `src/discord_output.py` |

## 2. 实际修改的文件与函数

### 2.1 Chat 业务

文件：`src/chat/chat_src.py`

- 新增 `load_chat_prompts(chat, mode)`：Native 与 Disabled 模式只读取 System Prompt；Custom 模式才读取 Custom Prompt 1/2。
- 新增 `_merge_trigger_message(messages, trigger_message, limit)`：按 Message ID 去重，按雪花 ID 恢复时间顺序，保留最近 `limit` 条。
- `LLM_Chat.__init__`：改用 `load_chat_prompts`，不再无条件读取 Custom Prompt 文件。
- `LLM_Chat.update_config`：L1 更新同样按当前工具模式加载提示词；切换到 Native/Disabled 时清空旧 Custom Prompt。
- `LLM_Chat._fetch_anchored_history`：默认使用 `self.config.chat.history_limit`，不再硬编码 `100`；历史结果经过触发消息补偿。
- `LLM_Chat.on_message`：调用历史获取时不再传入固定 `limit`。

### 2.2 Summary 业务

文件：`src/summary/summary_aux.py`

- `parse_user_ids`：`None` 表示未提供 members，返回空集合；提供了参数但没有有效 Mention 时抛出 `ValueError`。

文件：`src/summary/summary_command.py`

- 新增 `summary_completion_issue(finish_reason)`：区分正常完成、输出截断、响应拦截、停止序列、工具调用与继续生成要求。
- 新增 `SummaryDelivery` 与 `deliver_summary(...)`：按顺序发送报告分段，返回成功段数、总段数与错误原因；不更新私密确认消息。
- `summary` 命令：
  - defer 后先解析成员 Mention，非法参数明确拒绝。
  - 校验 `message_length > 0` 且不超过 `SUMMARY_HISTORY_MAX`。
  - 检查 `response.finish_reason`；仅 `COMPLETED` 作为完整报告，`MAX_TOKENS` 保留结果但标记不完整，其余异常结束明确失败。
  - 所有分段发送成功后才声明完整交付；中途失败报告已发送段数与原因。

### 2.3 图片用途与拒绝原因

文件：`src/llm/types.py`

- `ImagePart` 增加 `label` 字段，长度上限 64，用于稳定标识图片用途。

文件：`src/tools/models.py`

- 新增 `image_label(image, index)`：优先使用用途标签，没有标签时使用 `image[index]`。
- `ToolResultRecord.to_llm_result`：附加图片描述用途标签、MIME 类型与字节数。

文件：`src/llm/service.py`

- `_resolve_images`：URL 图片解析为二进制时保留 `label`，避免协议解析阶段丢失用途标签。

文件：`src/tools/runtime.py`

- `_render_image_markers(content, rejected)`：只替换本阶段被拒绝图片的占位标记；已通过单图准入的标记保留到 Agent 累计预算检查之后。
- `_admit_images`：首次准入时为无标签图片固化默认标签，返回 `dict[label, reason]`，拒绝原因包括 `missing_data` 与 `invalid_image`。
- `ToolRuntime.execute`：先完成图片准入与标记渲染，再截断正文，最后追加明确的拒绝记录。

文件：`src/agent/service.py`

- 新增 `_render_admitted_image_markers(content, images, rejected)`：在累计预算检查后把占位标记渲染为 `attached` 或 `not provided (reason)`。
- `_admit_batch_images`：在累计预算裁剪前为无标签图片固化默认标签，按标签记录拒绝原因，更新正文描述，并裁剪 `record.images`。
- `_resolve_initial_images`：URL 图片解析为二进制时保留 `label`。
- `_execute_tool_batch`：串行与并行结果变量分别命名，消除同名重定义。

文件：`src/chat/tool_src/custom_tool/DiscordTool.py`

- `_fetch_image(url, label)`：返回 `ImagePart` 与失败原因。
- `_handle_get_profile`：全局头像、Banner、服务器头像分别使用 `global_avatar`、`banner`、`server_avatar` 标签；下载失败时正文直接写 `not provided (原因)`，不再写 `attached`。

### 2.4 配置校验

文件：`src/config.py`

- `_validate_enabled`：Chat 启用时，System Prompt 仍为必需；只有 `TOOL_CALL_MODE=custom` 才校验 Custom Prompt 1/2 与 Custom Tool 模板文件。

### 2.5 分块稳定性

文件：`src/discord_output.py`

- `smart_split_message`：`max_length <= 0` 时直接返回原文，避免无进展循环。
- 新增 `_split_plain_text` 与 `_close_code_block`。
- 重写 `_split_large_code_block`：代码块头部与尾部无法容纳至少一个字符时，降级为普通文本分块；所有循环均保证正向进展。

## 3. 修复前后的业务行为差异

| 编号 | 修复前 | 修复后 |
| --- | --- | --- |
| SCENE-01 | Chat 始终请求 100 条历史 | 使用 `CHAT_HISTORY_LIMIT`，分页机制不变 |
| SCENE-03 | 任意 `message_length` 都可进入 HistoryService | 超过 `SUMMARY_HISTORY_MAX` 明确拒绝，不静默缩减 |
| SCENE-04 | 无效 members 被当作全部成员 | 未提供 members 总结全部；提供但无效时明确报错 |
| SCENE-05 | 历史 API 缺少触发消息时模型看不到当前问题 | 使用 Gateway 消息补偿，按 ID 去重并保持顺序与数量上限 |
| IMG-02 | 图片被拒绝后正文仍可能写 `attached` | 正文按标签写 `attached` 或 `not provided (原因)` |
| SCENE-08 | Native/Disabled 初始化依赖 Custom Prompt 文件 | 只有 Custom 模式读取并校验这些文件 |
| SCENE-10 | 截断响应被当作完整总结 | 截断标记为不完整；其他异常结束明确失败 |
| SCENE-11 | 发送前声明“结果已发送” | 全部分段成功后才声明；中途失败报告部分交付 |
| SCENE-12 | 超长代码块头可能导致死循环 | 降级为普通文本分块，所有分块循环正常终止 |

IMG-01 与 P2-09 在基线代码中已经具备：Custom 模式把 `record.images` 加入下一轮 User Message；并发协程在返回前完成图片准入。本轮仅复核并用现有测试确认，不重复修改业务逻辑。

## 4. 对应架构约束

- R-02、R-03：配置值必须作用于实际调用链；业务上限不能被通用上限替代。
- R-06、R-07：异常输入必须明确拒绝；结果状态与实际交付一致。
- LA-06、LA-07：Native 与 Custom 模式的工具结果语义一致。
- LA-12：LLM 结束原因必须参与业务成功判定。
- LA-21、TM-22、TM-23：图片准入、预算与用途描述保持一致。
- LA-22：保留旧版 Chat 触发消息补偿语义。
- TM-26：并发任务不得长期持有已被拒绝的图片引用。
- 未引入通用 FSM、事务框架、多媒体框架或精确内存管理系统。
- 未修改 Lottery、Track、MCP SDK 接收阶段限制与 `AGENT_AUTHORITY` 语义。

## 5. 回归测试

新增文件：`tests/test_business_alignment.py`，覆盖：

- T-01 `test_chat_history_request_uses_configured_limit`
- T-02 `test_summary_rejects_count_over_history_max`
- T-03 `test_member_filter_distinguishes_absent_and_invalid`
- T-04 `test_chat_context_compensates_missing_trigger_message`、`test_chat_context_does_not_duplicate_trigger_message`、`test_merge_trigger_message_keeps_newest_first_order`
- T-06 `test_image_budget_keeps_label_correspondence`、`test_image_marker_rendering_reports_rejection`
- T-08 `test_native_chat_initializes_without_custom_prompt_files`、`test_disabled_chat_initializes_without_custom_prompt_files`、`test_custom_chat_requires_custom_prompt_files`
- T-09 `test_summary_completion_classification`
- T-10 `test_summary_delivery_reports_partial_delivery`、`test_summary_delivery_marks_incomplete_report`
- T-11 `test_code_block_with_oversized_header_terminates`、`test_normal_code_block_split_respects_limit`
- SCENE-05 调用链 `test_chat_history_chain_orders_prompt_oldest_to_newest`、`test_chat_history_chain_matches_when_trigger_present`、`test_chat_history_chain_keeps_trigger_after_truncation`
- IMG-02 `test_unlabeled_image_identity_survives_first_admission_rejection`、`test_agent_budget_rejection_keeps_unlabeled_identity`

复用并确认的基线测试：

- T-05 `tests/test_agent_logic.py::test_custom_mode_applies_total_image_budget`
- T-07 `tests/test_agent_logic.py::test_concurrent_tool_results_are_admitted_as_completed`

## 6. 实际执行的验证命令与结果

```text
python -m pip check
No broken requirements found.

python -m compileall -q main.py src tests
exit code 0

python -m ruff check main.py src tests
All checks passed!

pyright
0 errors, 0 warnings, 0 informations

python -m pytest -q
151 passed, 1 warning
```

唯一警告为第三方 `discord/player.py` 的 `audioop` 弃用提示，与本次整改无关。

## 7. 暂缓事项与已接受的设计例外

暂缓，未在本轮实施：

- SCENE-07：Chat 热更新期间可能混用配置快照。保留现有安全授权与权限撤销机制。
- SCENE-09：原生高级模型配置传递不完整。等待三套 Provider 协议专项验收。
- IMG-03：历史图片失败导致整个请求失败。等待设计者确认业务策略。
- IMG-04：公共图片格式与模型实际能力尚未完整适配。等待原生协议与模型能力验收。
- P2-08：MCP SDK 接收阶段限制保持 FIXED / ACCEPTED EXCEPTION。

已接受的设计例外，本轮未扩大约束：

- SCENE-02：Summary 跨频道公开交付，由用户承担主动公开内容的行为责任。
- SCENE-06：热更新期间极少量旧业务请求可能提前退役。

## 8. 尚未完成的问题及原因

- 未执行真实 Discord、LLM、MCP、MySQL 集成测试。按本轮要求，仅执行纯逻辑与 Mock 测试。
- 未执行三套 Provider 专项协议 Fixture 测试。等待协议专项验收阶段。
- 未执行压力测试与完整故障注入。
- 未执行生产数据库迁移。

上述未完成项不影响本轮 A、B、C、D 组业务调用链整改的交付。

## 9. 定向复审剩余两项补充

### SCENE-05

- `_merge_trigger_message` 的输入与输出统一为 Newest -> Oldest。
- 触发消息已存在时返回 `messages[:limit]`；缺失时补入后按消息 ID 降序排列，返回 `merged[:limit]`。
- 触发消息是当前最新消息，降序截断会优先保留它，不会因数量限制丢弃当前问题。
- FakeHistory 测试改为遵循 HistoryService 的 Oldest -> Newest 返回契约。
- 新增 HistoryService 返回、触发消息补偿、ChatHistoryTemplate、最终 Prompt 的调用链测试，覆盖触发消息存在、缺失与数量截断。
- 未修改 HistoryService 的现有排序契约。

### IMG-02

- `ToolRuntime._admit_images` 在首次准入时为无标签图片写入稳定的默认 `label`，拒绝原因使用原始索引。
- `AgentService._admit_batch_images` 在累计预算裁剪前为尚未标记的图片固化默认标签，后续不再按筛选后的列表位置重新编号。
- DiscordTool 的显式用途标签保持不变。
- `structured_content` 未改动。当前模型回填使用 `content`，本轮不扩大结构化结果系统的设计范围。
