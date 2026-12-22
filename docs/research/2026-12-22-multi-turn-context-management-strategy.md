# 原生 Provider CLI / Harness 多轮上下文管理机制深度调研与 Claude Hub 311K 告警治理方案

- **调研日期**：2026-12-22（本机 SQLite 全量快照采集时间：`2026-12-22 16:38:55+08:00`）
- **代码基线**：`claude_hub` 隔离 worktree（`feat/agent-provider-cli-harness-claud-0f49b378` @ `e79a53d7a0f1974ecf4001462ecf6e0f77540091`）
- **证据范围**：
  - 本机 `~/.claude_hub/storage.sqlite3` 全量只读实测（`mode=ro`；覆盖 3,967 个 Tab、1,679 个含已完成轮次的非子 Agent 主窗口、5 家 Provider 原始本地日志）；
  - 本机已安装原生 CLI 二进制/脚本实测（`claude` `v2.1.304`、`codex-cli` `v0.177.4`、`maso` `v0.9.3`、`agy` `v1.6.0`、`cursor-agent` `2026.11.11-043ef28`）；
  - 各家官方 API / CLI 技术文档交叉核验，以及 2 名独立只读复核子 Agent（`V1`、`V2`）的逐条交叉审计。
- **严谨性约定**：第二部分涉及外部 CLI 与 API 机制处均明确标注 **`[已验证：本地二进制/配置]`**、**`[已验证：官方文档]`** 或 **`[推断]`**；本次仅做只读调研与方案交付，不修改任何业务代码，不泄露任何凭据。

---

## 执行摘要（直接回答三个核心问题）

### 问题 1：为什么在 Claude Hub 里经常看到 300K+ 告警？是计量口径问题，还是 Hub 注入或历史 `thinking`/`tool` 太多？

实证结论是**「两类不同性质的原因叠加」**，必须把**实时流路径（Live）**与**页面重开/空闲回收后的水合路径（Hydrated）**拆开看：

1. **不是 Claude Hub 拼接历史，也不是 Hub 自身注入或历史 `thinking` 膨胀**：
   - 正常多轮会话中，Claude Hub 对 `claude`、`codex`、`maso`、`antigravity`、`cursor` **全部把会话历史交由各原生 CLI / 服务端维护**，每轮只发送当前用户消息。
   - 普通对话首轮 Hub 注入（`<claude_hub_instructions>` + `[Startup environment snapshot]`）实测仅 **`4,767–4,970 bytes`（约 `1.2–1.3K tokens`）**，仅占 311K 上下文的 **`0.4%`**，且固定在 Turn 1、后续轮次不再修改，**不破坏前缀缓存（KV Cache）**。
   - 真实高上下文会话中，真正占满窗口的是**历史工具返回输出（`read_file`、`run_command` 终端日志、后台任务回注，占商用模型记录字节的 `58%–84%`）**以及**工具调用参数（`5%–20%`）**；历史 `thinking` 在 `antigravity` / `maso` 中仅占 **`2%–5%`**。
2. **截图会话 `d8727d0c`（`130b master可行性 (续)`，其 Turn 2 派发了 `Eng MR1: MIX Remote/Colocated Omni` 子 Agent）的真实情况**：
   - **`311K` 是真实单次上下文，而非 `agy` 双倍计入**：经对本机 `/home/tiger/.local/bin/agy` 反汇编（`ccpa.mapMasterUsageMetadata` / `genaisdk.mapUsageMetadata`）及该会话原始 `transcript_full.jsonl` 逐步骤递推核验，`agy` CLI 在输出 `step_update.usage.input_tokens` 前**已主动减去了 `cachedContentTokenCount`**。因此 Hub 计算 `inp + cached = 8,684 + 302,167 = 310,851`（`311K`）精确还原了真实上下文占用，且其缓存命中率高达 **`97.2%`**（后续轮次涨至 `506K` 时缓存命中率仍为 **`99.3%`**）。
   - **但 `12s/步` 与高危告警存在明显误判**：我们在 `d8727d0c` Turn 2（`seq=604`）精确复现了实时跟踪器给出的 `12,335 ms`（`12s/步`），实际由最近 6 步 `[8.63s, 57.60s, 0.05s, 0.11s, 0.06s, 7.57s]` 的算术均值构成——**单次 `57.6s` 复杂规划步拉偏了整组均值（中位数仅 `3.84s`，约 `4s`）**；同时 `LiveEfficiencyTracker.observe_event` 忽略了 `THINKING_DELTA`，将推理模型的整段思考生成耗时误算为「等待 LLM 响应耗时」，并对 1M 窗口的 Gemini 模型套用了一刀切的 `140K` / `180K` 阈值。
3. **全量主窗口层面存在严重的水合计量放大 Bug，导致用户日常高频看到失真的大数字告警**：
   - `GET /api/tabs/{tab_id}/efficiency`（`backend/claude_hub/api/tabs.py:704`）在 tailer 被空闲回收或重开页面时调用 `store.read_conversation_tail(..., limit=250, compact=True)`。底层 `ConversationHistoryIndex._conversation_slice`（`history.py:269-445`）按 `conversation_event_visible`（`history.py:182-206`）**剥离了全部常规工具调用事件**（`Read`/`Edit`/`Write`/`Bash`/`run_command` 等，仅保留子 Agent 委派工具及其配对完成事件），导致 `hydrate_snapshot_from_events` 严重低估单轮 LLM 步数 `turn_llm_steps`（无子 Agent 委派时恒为 `1`）。对于缺乏 `usage.last_call_input_tokens` 的轮次，直接执行 `cumulative_turn_input // turn_llm_steps`，将**整轮多步累计输入**当成单次上下文，同时把最旧一轮的**整轮端到端墙钟耗时**永久冻结为「单步等待耗时」。
   - **本机全库生产复现影响面（`2026-12-22 16:38:55+08:00` 快照，剔除全部 `parent_tab_id` / `subagent_id` 子窗口后）**：在 `1,679` 个含已完成轮次的真实主窗口中，生产水合路径共触发 **`628` 个提示条（`37.4%`）**；在 `84` 个未归档活跃主窗口中高达 **`68 / 84`（`81.0%`）**。这 `628` 个触发告警的主窗口中，**`564` 个（`89.8%`）单次上下文被放大 `>=2×`**，**`244` 个（`38.9%`）显示超过 `1,000K`（>1M）的物理不可能数值**，**`313 / 591`（`53.0%`）的冷缓存告警实为真实单步 `<100K` 的误报**。

### 问题 2：各家原生 Provider CLI / Harness 如何处理多轮上下文？

五家主流 Harness 已形成高度收敛的四层工程范式，而非在每轮修改历史消息：
- **源头控流（工具输出落盘或头尾截断 + 批处理）**：Claude Code（`20K–50K` 字符分工具上限 + `200K` 单轮总预算，超出落盘并保留 `2,000` 字符 `<persisted-output>` 预览）、MASO（`ToolOutputGuardPlugin` 默认 `30,000` 字符落盘到 `/tmp/maso-tool-output-*` 且 `guard_unknown_tools=True` 默认覆盖全工具 + V8 Code Mode `exec` 折叠多步调用）、Codex（`10,000 tokens` 内存头尾截断）、`agy`（`read_file` `800 行 / 46,080 B`，`run_command` 约 `10 KB` 头尾截断，实测保留 `9,892 B` 预览）、Cursor（`Grep` `2,000/10,000` 行 + 服务端动态文件卸载）。
- **推理块策略以保护前缀缓存为先**：Claude Code `v2.1.304` 主动发送 `clear_thinking_20251015(keep="all")` 避免逐轮剥离历史 thinking 破坏前缀缓存；Codex 在同轮工具循环内成对保留加密推理项（`rs_...`），跨用户轮次按模型支持在 `current_turn` 与 `all_turns` 间选择。
- **冷缓存感知的轻量清理（Microcompaction）**：Claude Code 仅在空闲超过 `65 分钟`（严格大于 1 小时缓存 TTL）时才触发服务端 `clear_tool_uses_20250919` 清理旧工具结果（保留最近 12 次），MASO 的 `ToolResultCleanerPlugin` 同样在空闲超过 `3,600 秒` 后才清理（保留最近 5 次），避免在热缓存期内破坏 KV Cache。
- **离散阈值压缩 + 结构化状态恢复**：Claude Code 在 `effectiveWindow - 13,000`（200K 模型约 `167K`）发起缓存共享 fork 生成 9 段摘要并自动恢复最近 5 个文件与计划；Codex 15 个内置模型中 11 个默认将 `context_window` 设为 `272,000`（卡在 OpenAI `272K` 2× 价格阶梯之下，90% 自动压缩阈值约 `244.8K`）并调用 `/responses/compact`；MASO 在窗口 `80%`（上限 `500K`）预压缩并归档旧轨迹至 `archive.<seq>.json`；`agy` 面向 1M 窗口由服务端 `CheckpointHandler` 控制（支持 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 覆盖）。

### 问题 3：科学的多轮上下文管理策略与 Claude Hub 改造路线是什么？

- **第一性原理**：在前缀缓存命中率 `90%–99%`、缓存读单价仅为原价 `0.05×–0.25×` 且免除 Prefill 重算的条件下，**「每轮滑动窗口删旧消息」是高代价反模式**——定量测算显示，在一个 `160K→200K` 上下文、20 步工具循环的任务中，每轮删旧导致前缀失效会使输入成本反升 **`6.36×–7.73×`**、Prefill 计算量反升 **`62.5×`**。
- **科学策略**：**热缓存期内严格只追加（Append-Only） + 源头控流（工具输出落盘/截断、Code Mode 批处理、Subagent 隔离） + 仅在离散边界（缓存已冷过 TTL、触及 200K/272K 阶梯价、逼近窗口压缩上限、跨主题切换）执行压缩或干净开新窗接力**。
- **Claude Hub 三阶段改造**：
  - **P0（计量与水合修复）**：停用剥离工具调用的 `read_conversation_tail` 水合，改用 `stream_kind` 索引的分类型 `UNION ALL` 投影与单步水位/TTFT 落盘，修正 MASO / Cursor / Codex / `normalize_provider_usage`（严格防 Antigravity 2× 与 Cursor 重归一化回退）及中位 TTFT 延迟口径；
  - **P1（升级告警判据）**：按模型注册表引入窗口上限、价格阶梯（200K / 272K）与缓存 TTL，区分「高缓存命中健康大上下文」与「真慢 / 跨阶梯 / 缓存已冷」，补齐前端空闲定时器与按 `(tabId, turnCount)` 分原因 `Set` 关闭逻辑；
  - **P2（协同控流与无损接力）**：修复 MASO Dot 每轮重复 184 B header，精简 Goal 重复注入（同时保留显式协议触发防静默压缩漏包），在修复 `agy` 压缩可见性后开放 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 可选配置，清晰划分「原地原生压缩」与「带 `claude-hub tab history` 深链开新窗接力」的触发边界。

---

## 第一部分：本机真实数据与 Claude Hub 链路实证解剖

### 1.1 五家 Provider 多轮上下文传输层审计

对 `backend/claude_hub/services/agent_stream/` 全量源码审计确认：**在正常多轮交互（Turn 2..N）中，Claude Hub 从不自行拼接历史 `thinking`、`tool_use`、`tool_result` 或助手回复**，每轮仅向原生 Provider 传输当轮用户输入（及可选的 Dot / Goal 包装），完整上下文由各 Provider 自身会话机制持久化与回放。

| Provider | 进程与传输模型 | 原生多轮状态维护与恢复机制 | 每轮 Hub 实际发送负载 | 原地插话（Steer） |
| :--- | :--- | :--- | :--- | :--- |
| **Claude** | 常驻双向 `claude --print --verbose --input-format stream-json --output-format stream-json --include-partial-messages`（`providers/claude.py:538-558, 654-694`，空闲 240s 回收 `claude.py:25`） | 首轮传 `--session-id <sid>`，热会话直接复用 stdin（`claude.py:715-719`）；进程回收/重启后传 `--resume <sid>`（`claude.py:585-594`） | 单条 `SDKUserMessage` JSONL，仅含当轮文本与暂存 base64 图片（`claude.py:596-639`） | 支持（向常驻 stdin 写入新 `SDKUserMessage`，`claude.py:761-862`） |
| **Codex** | 常驻 JSON-RPC stdio `codex app-server --stdio`（`providers/codex.py:156-157, 304-312`） | 已有 `_conversation_id` 时调用 `thread/resume`，否则 `thread/start`（`codex.py:314-346`） | `turn/start` RPC，仅含 `threadId` 与当轮 `input` 文本/本地图片路径（`codex_rpc.py:206-237`） | 支持（`turn/steer` RPC，`codex_rpc.py:336-407`） |
| **MASO** | HTTP REST + 常驻 SSE `GET /api/sessions/{id}/stream`（`maso_stream.py:639-641`） | 服务端创建并持有会话（`POST /api/sessions`，显式关闭 `inject_memory: False` 与 `cron.enabled: False`，`maso_http.py:656-670`）；恢复走 `GET /api/sessions/{id}/status`（`maso_http.py:811-822`） | `POST /api/sessions/{id}/messages`，仅含当轮 `content`、`message_id`、`send_timing: "next_turn"`（`maso_http.py:1173-1181`） | 支持（`send_timing: "next_turn"`，`maso_http.py:1094-1210`） |
| **Antigravity (`agy`)** | 常驻 NDJSON `agyx --input-format stream-json --output-format stream-json`（`providers/antigravity.py:647-670`） | 热会话保持 stdin 打开跨轮复用（`antigravity.py:692-726`）；重启或瞬断恢复传 `--conversation <id>`（`antigravity.py:497-505`） | 单行 NDJSON `{"event":"user","message":{"content": text}}`（`antigravity.py:672-673`） | 不支持（`providers/spec.py:478-524`） |
| **Cursor** | 常驻 JSON-RPC stdio `agent --trust [--model ...] [--yolo] acp`（`providers/cursor.py:161-171, 426-437`） | 已有验证会话 ID 时调用 `session/load`（必要时迁移旧版 CLI `store.db`，`cursor_helpers.py:292-389`），否则 `session/new`（`cursor.py:546-613`） | `session/prompt` RPC，仅含 `sessionId` 与当轮 `prompt`（`cursor.py:815-828`） | 不支持（`providers/spec.py:439-477`） |

**仅在以下 7 类显式生命周期/异常恢复路径中，Hub 会重建并注入「纯文本」历史（均故意剥离 `thinking`、`tool_use` 与 `tool_result` 原文）**：

1. **Tab 分叉种子（Fork Seed）**：5 家 Provider 均启用 `fork_seed_via_prompt=True`（`providers/spec.py:254`）；`fork_seed.py:95-139` 仅拼接 `User` / `Assistant` 文本，在分叉后首轮前缀注入一次 `<<<FORK_SEED_HISTORY_V1>>>`（`session.py:650-652`），发送成功后即删除 sidecar（`session.py:904-924`）。
2. **Cursor ACP `session/load` 失败回退**：重建 `session/new` 并从 SQLite 恢复纯文本 Q/A 种子注入下一轮（`providers/cursor.py:630-648`）。
3. **MASO 提交结果不确定后的会话轮换**：`_delivery_uncertain and not _post_acknowledged` 时新建 MASO 会话并生成纯文本 fork seed（`maso_http.py:444-458, 884-910`）。
4. **未被 Provider 持久化的取消/中断轮次恢复**：最多保留 5 轮未落盘的中断轮次（含用户文本、最多 8 条 `<=140` 字符工具摘要、不含 Read 正文、`<=500` 字符截断回复），以 `<<<INTERRUPTED_TURN_CONTEXT_V1>>>` 注入下一轮（`interrupted_turn.py:189-258, 302-452`）。
5. **编辑重发（Edit-Resend）**：仅 `claude` 与 `codex` 支持（`spec.py:365, 406`），直接截断 Provider 本地 JSONL 轨迹文件后重新 resume，**不做文本回注**（`transcript_fork.py:278-398`）。
6. **开新窗接力（`POST /api/tabs/{id}/handoff-new-tab`）**：零 LLM 调用（`<0.2s`），生成上限 `12 KiB`（`HANDOFF_MAX_BYTES = 12 * 1024`，`context_handoff.py:56`）的可编辑草稿预填至新 Tab 输入框，包含 `claude-hub tab history <id>` 深链、首轮目标、最近 3 轮问答摘录与当前 `git diff --stat`。
7. **Dot 会话轮换**：轮换后首轮在 `<claude_hub_instructions>` 中附带近期对话摘要（`dot/context.py:900-904`）。

### 1.2 Claude Hub 注入体积全量实测与前缀缓存影响

逐项核对代码常量及动态上下文构造逻辑，实测所有 Hub 注入项的精确体积、触发频率与缓存影响如下（英文为主按 `4 chars/token` 估算，中英混排按 `1.5–2.5 bytes/token` 区间估算）：

| 注入项 | 代码位置 | 通道与频率 | 实测体积（字符 / 字节 / 估算 Token） | 对前缀缓存的影响 |
| :--- | :--- | :--- | :--- | :--- |
| **普通 Chat 首轮 `<claude_hub_instructions>`**（含 `EXECUTION_POLICY` `1,462 B`） | `guidance.py:88-136`, `agent_execution_policy.py:11-43`, `session.py:655-669` | 仅 **Turn 1** 拼在用户消息前缀（由 `_hub_runtime_guidance_injected` 锁存一次） | 正文 `4,438 chars / 4,444 B`；含标签 **`4,493 chars / 4,499 B`（`~1,123 tok`）** | **缓存安全**：首轮锁定，Turn 2..N 不变更。 |
| **Subagent 首轮 `<claude_hub_instructions>`**（含 `SUBAGENT_EXECUTION_POLICY` `1,212 B`） | `guidance.py:129-139`, `agent_execution_policy.py:11-43`, `session.py:663-667` | 仅 **Subagent Turn 1** 注入一次 | 含标签 **`4,150 chars / 4,158 B`（`~1,038 tok`）** | **缓存安全**。 |
| **Startup Environment Snapshot** | `guidance.py:217-338`, `session.py:657, 674-693` | 仅 **Turn 1** 置于 `<claude_hub_instructions>` 尾部（仅本地/回环目标） | 当前 worktree 实测 `469 B`（`~117 tok`）；硬上限 **`1,024 B`（`~256 tok`）** | **缓存安全**：确定性只读事实、无时间戳。与上面合并后普通 Chat 首轮总注入 **`4,767–4,970 B`（`~1.2–1.24K tok`）**。 |
| **Claude `QUESTION_PROTOCOL_GUIDANCE`** | `guidance.py:32-43`, `providers/claude.py:552-557` | 仅 Claude 通过 `--append-system-prompt` 传入 | **`911 chars / 915 B`（`~228 tok`）** | **缓存安全**：整个进程生命周期不可变。 |
| **Evo Topic Snapshot** | `evo_topic.py:358-434`, `session.py:658, 695-732` | 仅 `cwd` 位于 `~/evo_workspace` 时 **Turn 1** 注入一次 | 动态上限 **`2,200 chars`（`~550–800 tok`）** | **缓存安全**。 |
| **MASO Tab-ID Header** | `maso_http.py:641-654` | 仅 MASO；当 `_with_first_turn_prefixes` 改动 prompt 时前置 | **`184 chars / 184 B`（`~46 tok`）**（`148 B` 固定文本 + 36 字符 UUID `tab_id`） | **轻微缺陷**：Dot 会话每轮注入 `TurnPack` 导致 `prompt != text` 恒真，**每轮重复发送 184 B**（追加在当轮用户消息，不破坏旧前缀缓存，但有冗余）。 |
| **Subagent `<claude_hub_subagent>` + 偏好** | `subagents.py:112-126, 897-914`, `dot/context.py:1033-1148` | 仅 Subagent Turn 1 注入一次 | 固定包装 `355 B` + 可选偏好上限 `1,900 B`（合计 `~540–740 tok`） | **缓存安全**。 |
| **Dot `SessionPack`（系统包）** | `dot/context.py:38-39`, `dot/runtime/session.py:610-616` | 每 Dot 会话冻结一次（Claude `--append-system-prompt` / Codex `developer_instructions` / 其余放 Turn 1） | 基础模板 `4,937 B`（拼装后）；含记忆与身份上限 **`12,000 B`（`~3–4K tok`）** | **缓存安全**（已冻结至 `state.json`；若中途人工刷新会触发 Claude 指纹变更并重启 `--resume` 破坏缓存，`claude.py:171`）。 |
| **Dot `TurnPack`（轮次动态包）** | `dot/context.py:744-1030`, `session.py:660, 670-671` | **每轮 Dot 用户消息**前置（含时间戳、增量事件、召回） | Turn 1 上限 `5,500 B`；后续增量通常 `620–900 B`（`~160–250 tok`） | 追加至新用户轮次，**不破坏历史前缀缓存**，按轮线性累加。 |
| **Goal 续跑 / 计划协议模板** | `goal_run/prompts.py:14-266` | **每轮 Goal 续跑**作为新用户提示发送 | `build_continuation_prompt` 纯静态样板 **`2,935 B`**（`strict_review=False`）至 **`3,938 B`**（`strict_review=True`）+ objective/checkpoint JSON；`build_plan_prompt` 静态样板 `2,221 B` | **中度冗余**：虽不破坏已有历史前缀缓存，但每轮重复发送 `~735–1,000+ tok` 固定协议样板。 |
| **运行中效率软提醒（Efficiency Soft Nudge）** | `efficiency_tracker.py:810-818, 1049-1057, 1105-1114`, `native_consumer.py:797-809` | 仅 Claude/Codex/MASO 轮中 steer；每类每轮最多 1 次，冷却 60s | `154–177 B`（`~38–44 tok`） | 轮中追加（`skip_prefixes=True`），**不破坏前缀缓存**。 |
| **子 Agent 完成汇总回注（Parent Wakeup）** | `subagent_parent_notify.py:253-284, 342-488` | 异步子 Agent 完工后作为新轮次投递给父窗口 | 单子 Agent 上限 `1,600 chars`；合并上限 `4,800 chars`；封包硬上限 **`16,000 B`** | 追加至新轮次，不破坏前缀缓存。 |

**小节结论**：在普通研发对话中，Claude Hub 自身的全部固定注入合计约 **`1.2–1.5K tokens`**，严格锁定在 Turn 1 且确定性无时间戳，**既不是 300K+ 上下文膨胀的主因，也不会破坏 KV Cache**。值得优化的仅是 Goal 每轮重复 `~2.9–3.9 KB` 样板、MASO Dot 每轮重复 `184 B` tab-id 头，以及 Claude 若中途变更系统包时的重启缓存失效风险。

---

### 1.3 `311K · 12s/步` 告警溯源与全库 5 家 Provider 计量审计

#### 1.3.1 精准复现截图会话：`d8727d0c`（`130b master可行性 (续)`）

检索本机 `~/.claude_hub/storage.sqlite3` 中全部包含 `MIX` 或 `Omni` 的 Tab（区分大小写 `39` 个，忽略大小写 `144` 个）后，锁定真实对应链路：
- 主窗口：`d8727d0c-3229-48f3-8e33-a712550c788b`（标题 `130b master可行性 (续)`，`agent_type = antigravity`，`model = gemini-4-neon-xhigh`，`agent_session_id = e19c74f6-a605-44df-a6f2-d2f4804ed60a`）。
- 子窗口：`6b6b4dd9-2d65-4aa4-a213-4f2d927f11d1`（标题 `Eng MR1: MIX Remote/Colocated Omni`，`agent_type = maso`，由 `d8727d0c` 在 Turn 2 派发；该子窗口本身触发过 1 次 MASO 压缩，结束后单次上下文仅 `75,959`）。用户截图时位于主窗口 `d8727d0c` Turn 2 完成节点（`seq=604`），界面上方可见刚派出的 `Eng MR1` 卡片，底部提示条正是 `单次上下文已达 311K，近期单步平均等待 12s [311K · 12s/步]`。

**关键核验 A：`311K` 是不是 `agy` 缓存双倍计入？—— 不是！**

读取 `e19c74f6-a605-44df-a6f2-d2f4804ed60a` 的原始 `agy` 轨迹文件（`~/.gemini/antigravity-cli/brain/e19c74f6-a605-44df-a6f2-d2f4804ed60a/.system_generated/logs/transcript_full.jsonl`，289 行，1,399,225 B），前 5 个 `PLANNER_RESPONSE` 步骤的 `input_tokens` 与 `cache_read_tokens` 满足精确的**逐步递推恒等式**：

| 轮次 / 步骤 | `raw input_tokens` | `cache_read_tokens` | 两者之和 (`sum`) | 与上一步 `sum` 对照 | 缓存命中率 |
| :--- | ---: | ---: | ---: | :--- | ---: |
| T01 step 1 | `15,603` | `0` | `15,603` | 首步冷启 | `0.0%` |
| T01 step 7 | `10,802` | `15,604` | `26,406` | `cache_read ≈ 上步 sum (15,603)` | `59.1%` |
| T01 step 13 | `9,689` | `26,404` | `36,093` | `cache_read ≈ 上步 sum (26,406)` | `73.2%` |
| T01 step 19 | `13,832` | `36,091` | `49,923` | `cache_read ≈ 上步 sum (36,093)` | `72.3%` |
| T01 step 25 | `20,513` | `49,921` | `70,434` | `cache_read ≈ 上步 sum (49,923)` | `70.9%` |
| **T01 末尾 (step 86)** | **`5,029`** | **`200,877`** | **`205,906`** | 累计 57 次工具调用 | **`97.6%`** |
| **T02 末尾 (step 131 / Hub seq 604)** | **`8,684`** | **`302,167`** | **`310,851` (311K)** | **截图精确位置** | **`97.2%`** |
| **T14 末尾 (step 288 / Hub seq 1330)** | **`3,592`** | **`502,790`** | **`506,382` (506K)** | 全程 0 次压缩 | **`99.3%`** |

同时对本机 `/home/tiger/.local/bin/agy` 反汇编（详见第 2.4 节）证实：`agy` 在 `ccpa.mapMasterUsageMetadata`（`0xbbca816: sub %edi, %esi`）与 `genaisdk.mapUsageMetadata` 中**已主动从 Gemini API 的 `promptTokenCount` 中减去了 `cachedContentTokenCount`**。因此 `efficiency_tracker.py:435` 与 `antigravity_events.py:1199` 的 `inp + cached` **没有双倍计入**，`310,851`（`311K`）乃至最终的 `506,382`（`506K`）均为真实单次上下文占用。

**关键核验 B：为什么显示 `12s/步` 且触发高危告警？—— 3 个叠加缺陷导致误报**

重放 `d8727d0c` 在 `seq=1..604` 的实时事件时间戳，精确复现了 `LiveEfficiencyTracker` 在 `seq=604` 的计算结果：`baseline_4 = 2,851.6 ms`，`avg_recent_6 = 12,335.4 ms`（四舍五入即 **`12s/步`**）。拆解这最近 6 个计入均值的步长（`seq=569..579`）：

| 结束事件 `seq` | 事件类型 | 计入的步耗时 | 真实含义 |
| :--- | :--- | ---: | :--- |
| `seq=569` | `tool_call_started` (`run_command`) | `8,625.0 ms` | 含完整思考 + 工具参数生成 |
| **`seq=571`** | `tool_call_started` (`update_steps`) | **`57,595.4 ms`** | **单次复杂规划/并行子 Agent 设计推理步（离群值）** |
| `seq=573` | `tool_call_started` (`run_command`) | `52.3 ms` | 同批次并行工具调用间隙（并非独立 LLM 请求） |
| `seq=575` | `tool_call_started` (`run_command`) | `109.8 ms` | 同批次并行工具调用间隙 |
| `seq=577` | `tool_call_started` (`run_command`) | `57.8 ms` | 同批次并行工具调用间隙 |
| `seq=579` | `text_delta`（最终汇报） | `7,571.7 ms` | 最终总结回复首字延迟 |

由此暴露出实时延迟判据的三重失真：
1. **单点离群值显著拉偏 6 步算术均值**：上述 6 步的中位数仅 **`3,840.8 ms`（约 `4s`）**，仅因 `seq=571` 单次长规划步达到 `57.6s`，算术均值被拉高至 `12.3s`；同时 `seq=573/575/577` 属于 `agy` 同批工具连续派发时的毫秒间隙，被误记为 3 个独立 LLM 步骤。
2. **忽略 `THINKING_DELTA`，把推理生成时间误判为上下文卡顿**：`efficiency_tracker.py:974-986` 仅在收到 `TEXT_DELTA` 或 `TOOL_CALL_STARTED` 时停止计时，对 `THINKING_DELTA` 完全无视。对 `gemini-4-neon-xhigh` 等高推理强度模型，即便缓存命中 `97.2%–99.5%`、Prefill TTFT 仅需数秒，较长的思考链也会被整体计为「响应变慢」。这在 MASO 原始日志中得到直接旁证：例如 `7098611e-c62` 在 `247,204` prompt tokens（`98.5%` 缓存命中）下，真实 `ttft_ms` 仅 `7.9s`，但完整 `latency_ms` 达 `31.3s`（因生成了 `2,137` 输出 token，其中 `1,190` 为推理 token）。
3. **固定基线偏低 + 阈值模型无关**：`baseline_step_llm_ms` 永久锁定在首轮前 4 步（简单只读探测步，仅 `2.85s`），后续任意均值 `>= 10s` 即超过 `2.0 × 2.85s`，再叠加一刀切的 `BANNER_HEAVY_CONTEXT_TOKENS = 140_000`（未区分 200K 模型与 1M 模型，也未考虑 `97.2%` 缓存命中），触发了 `severity = high` 的告警。

#### 1.3.2 全库 3,967 Tab / 1,679 真实主窗口实测：水合路径的大面积计量失真

在 `2026-12-22 16:38:55+08:00` 对本机 `storage.sqlite3` 全部 `3,967` 个 Tab（`maso: 2,052`、`cursor: 960`、`codex: 498`、`antigravity: 378`、`claude: 79`）做只读扫描，严格剔除全部子 Agent Tab（`not parent_tab_id and not subagent_id`，排除 260+ 个独立归档子 Agent）得到 **`1,679` 个真实非子 Agent 主窗口**，并直接调用生产代码 **`ConversationHistoryIndex.conversation_tail_page(limit=250)` + `compact_history_events`**（精确复现 `GET /api/tabs/{tab_id}/efficiency`）：

| Provider | 含完成轮次的真实主窗口数 | 生产水合触发提示条数 | 其中被放大 `>=2×` 数（占比） | 显示 `>1,000K`（>1M）物理不可能值数 | `idle_cache_cold` 实为 `<100K` 误报数 | 显式落盘 `last_call_input_tokens` 覆盖率（全 Tab 含子 Agent） |
| :--- | ---: | ---: | ---: | ---: | ---: | :--- |
| **MASO** | 1,174 | 313（冷缓存 281 / 压缩 31 / 慢 1） | **269 (`85.9%`)** | **160** | **99 / 281 (`35.2%`)** | `39 / 1,182` (`3.3%`) |
| **Antigravity** | 74 | 72（冷缓存 69 / 压缩 2 / 慢 1） | **64 (`88.9%`)** | **49** | **15 / 69 (`21.7%`)** | `25 / 310` (`8.1%`) |
| **Codex** | 267 | 202（冷缓存 201 / 慢 1） | **192 (`95.0%`)** | **22** | **165 / 201 (`82.1%`)** | `7 / 455` (`1.5%`) |
| **Claude** | 43 | 8（冷缓存 7 / 压缩 1） | **7 (`87.5%`)** | **2** | **4 / 7 (`57.1%`)** | `0 / 51` (`0.0%`) |
| **Cursor** | 121 | 33（冷缓存 33） | **32 (`97.0%`)** | **11** | **30 / 33 (`90.9%`)** | `0 / 31` (`0.0%`) |
| **合计（所有真实主窗口）** | **1,679** | **628 (`37.4%`)** | **564 (`89.8%`)** | **244 (`38.9%`)** | **313 / 591 (`53.0%`)** | **`71 / 2,029` (`3.5%`)** |
| **合计（84 个活跃未归档主窗口）** | **84** | **68 (`81.0%`)** | **48 (`70.6%`)** | — | **21 (`30.9%`)** | — |

> 注：上表中单步均值的真值参照严格按**主线程自身工具步数**计算（过滤 `payload.subagent_thread`），避免混入子 Agent 工具调用。即使在近期刚具备 `last_call_input_tokens` 的新会话上，一旦 tailer 被空闲回收或服务端重启，调用 `read_conversation_tail` 仍会触发严重的**延迟冻结**（例如 `d8727d0c` 在 `seq=604` 经生产 `conversation_tail_page` 水合后，`avg_recent_step_llm_ms` 从 `12s/步` 跳变为 **`267.7s` / `268s/步`**——永久冻结为 Turn 1 整轮耗时）。

**各 Provider 实测 Top 典型高上下文 / 异常水合案例对比（只读抽样核验原始日志与生产 `conversation_tail_page`）**：

| Tab ID | Provider | 真实类型 | 生产 `conversation_tail_page` 水合显示值 | 真实单次上下文 / 主线程单步估算（原始日志核验） | 失真倍数与直接根因 |
| :--- | :--- | :--- | ---: | :--- | :--- |
| `25c453c8` | `maso` | 活跃主窗口 | **`104,505K`** (`104.5M`) | 主线程 `usage.main.input = 104.5M`、主线程 `360` 次工具（`361` 步；另含子 Agent 3,506 次），主线程单步均值约 **`289K`** | **`361×`**：缺 `last_call_input_tokens` + 尾部无可见工具导致 `turn_llm_steps = 1` |
| `77b8e39d` | `maso` | 活跃主窗口 | **`8,495K`**（全量流 tail-250 为 `14,866K`） | 单轮 `59.47M` 累计输入，主线程 `256` 步（307 次工具），单步均值约 **`232K`** | **`~37×`**：生产切片仅保留 `6` 个可见 `Bash` 委派调用（`turn_llm_steps = 7`），剥离其余 301 次普通工具 |
| `c1855fff` | `maso` | 子窗口（有显式字段） | `247K` · **`压缩 4 次`** | 真实单次 **`247,204`**；真实压缩 **`0 次`** | **伪压缩 4 次**：`~/.maso/sessions/7098611e-c62/` 无任何 `archive.*.json`，前 3 次 `context_condensing -> context_condensed` 耗时约 `180s`（`179.95s/179.97s/180.28s`）、第 4 次耗时 `139.3s`，均无 `error` 字段但未生效 |
| `d8727d0c` | `antigravity` | 截图主窗口（有显式字段） | 实时 `311K · 12s/步`；水合 `311K · 268s/步` | Turn 2 真实 **`310,851`**（`97.2%` 缓存命中）；Turn 14 **`506,382`**（`99.3%`） | 上下文真实；实时 `12s/步` 被单次 `57.6s` 推理步拉偏；水合 `268s/步` 被剥离工具后冻结为 Turn 1 总时长 |
| `c77b31ee` | `antigravity` | 子窗口（有显式字段） | `342K` | 真实 **`341,948`**（`99.3%` 缓存命中，50 步 `read_file` 占 536 KB） | 真实高上下文（大文件连续 `read_file` 累积） |
| `b29572a5` | `codex` | 活跃主窗口 | **`6,432K`**（全量流 tail-250 为 `5,718K`） | 单轮 `102.9M` 累计输入，主线程 `480` 次工具分 `96` 批并行执行 | 生产切片仅保留 `16` 个可见 `exec_command` 委派调用（`turn_llm_steps = 17`），剥离其余 464 次普通工具导致严重虚高 |
| `0bbf9bfd` | `codex` | 子窗口（有显式字段） | `140K` | 原始 `rollout-*.jsonl` 核验 **`139,564`**（`99.5%` 缓存命中，窗口 `258,400`） | 实时口径精确（`cached_input_tokens <= input_tokens` 51/51 成立） |
| `58f993a5` | `claude` | 主窗口 | **`1,035K`**（全量流 tail-250 为 `5,177K`） | 单轮 `5.18M` 累计输入，主线程 `45` 次工具 / `33` 步（另含 167 次子 Agent 工具），单步均值约 **`157K`** | **`~6.6×`**：生产切片仅保留 `4` 个可见委派工具（`turn_llm_steps = 5`），剥离其余 41 次普通工具 |
| `63c1616f` | `claude` | 主窗口 | `519K` | 原始 `a4cfcb96.jsonl` 核验 `820 + 518,134 = 518,954`（`99.84%` 缓存命中） | 真实高上下文（`evo_server` 长上下文模型无自动压缩） |
| `e6299cac` | `cursor` | 主窗口 | `1,510K`（全量流 tail-250 为 `252K` + 伪压缩） | 4 轮累计 `1,366K -> 1,451K -> 1,488K -> 1,510K`（末轮增量仅 **`22.6K`**） | 旧 Cursor 轨迹 `input` 为**跨轮全会话累计**而非单轮累计，除以变动工具数产生假波动并误判压缩 |

#### 1.3.3 五家 Provider 计量链路逐一核查与 10 项代码级缺陷清单

先汇总五家 Provider 在**原始输出 → `normalize_provider_usage` → `_extract_single_call_usage` → `TURN_COMPLETED` 落盘 → `hydrate_snapshot_from_events`** 全链路的口径对齐情况：

| Provider | 原始 CLI 单步 `input_tokens` 语义 | 原始实时流事件（单步 vs 累计） | Hub 实时 `_extract_single_call_usage` 是否准确 | 发现的主要计量/状态缺陷 |
| :--- | :--- | :--- | :--- | :--- |
| **MASO** | `prompt_tokens` **已含** `cached_tokens`（经反编译 `maso_core/llm/providers/anthropic.pyc` 证实：连调 Claude 时 MASO 内部也已求和进 `prompt_tokens`） | `post_llm_response` 为单步；`v0.9.3` 的 `turn_end`/`agent_end` 不带 usage | 正常流准确（实测与 `index.json` 逐 token 一致），但缺少 `kind` 与 `dropped` 防护 | **Bug 2**（未限定 `kind in {"post_llm_response","turn_end"}` 且未过滤 `dropped=True`）；**Bug 10**（失败/未生效无归档的 `context_condensed` 仍累加 `compaction_count`） |
| **Antigravity (`agy`)** | 经 `agy` codec 扣减后为**纯未命中输入**（不含 `cache_read_tokens`） | `step_update.usage` 为单步；`result.usage` 为**全会话累计** | **`inp + cached` 精确还原单步总上下文**，无双倍计入 | **Bug 7d**（未计 `cache_creation_tokens`、未过滤进行中的 `ACTIVE` 部分更新、无显式压缩事件检测）；**Bug 6**（`THINKING_DELTA` 被忽略导致延迟虚高） |
| **Codex** | `input_tokens` **已含** `cached_input_tokens` | `thread/tokenUsage/updated` 同时提供 `last`（单步）与 `total`（累计） | App-Server 实时流准确（强约束仅取 `last`） | **Bug 7b**（JSONL 回放 `event_msg.payload.type == "token_count"` 键层级不匹配）；**Bug 6c**（`request_user_input` 无 `TOOL_CALL_COMPLETED` 导致 `_open_calls` 永久卡死）；**Bug 7c**（`thread/compacted` / 新版 `contextCompaction` 未持久化 `STATUS`，水合丢失压缩次数） |
| **Claude** | `input_tokens` 为**纯未命中输入**（不含 `cache_read` 与 `cache_creation`） | `stream_event(message_start)` 与 `assistant.message.usage` 为单步；`result` 为轮次累计 | 实时流准确（`normalize_provider_usage` 对 `source=="claude"` 做三项相加） | **Bug 7c**（`system/compact_boundary` 未持久化 `STATUS`，水合不可见）；历史旧记录（如 `933e5702`，2026-11-28 及之前）未合并缓存导致 `cached > input` 比率锁死 `1.0` |
| **Cursor** | CLI `--print` 经 `$(e)` 扣减后为**纯未命中输入**（camelCase） | `stream-json` 单步在 `{type:"usage", subtype:"model_call"}`，轮累计在 `result`；**`agent acp` 与 JSONL `turn_ended` 无任何 usage** | **完全失效**：仅检查 `type in {"assistant","message"}`（从不带 usage） | **Bug 3**（ACP 与 `stream-json` 均无法在实时流提取单步 usage，退化为 `None` 或永久锁死在 Turn 1）；**Bug 7a**（`source=="cursor"` 缓存命中 `<=50%` 时 `normalize_provider_usage` 少算且二次扣减缓存）；旧版轨迹 `input` 为全会话累计导致水合伪压缩 |

**完整 10 项代码级缺陷清单（全部经源码行号双人复核）**：

1. **[P0 · Bug 1] `api/tabs.py:704` 向 `hydrate_snapshot_from_events` 传入已剥离普通工具调用的 `read_conversation_tail`**：`history.py:182-206, 269-445`（`_conversation_slice`）按 `conversation_event_visible` 仅保留子 Agent 委派工具及其配对完成事件，丢弃全部常规工具调用；导致 `efficiency_tracker.py:1321-1363` 严重低估 `turn_llm_steps`（缺显式字段时把多步累计放大数十至数百倍），且 `1346-1349` 把最旧一轮的整轮墙钟耗时永久冻结为 `avg_recent_step_llm_ms`。
2. **[P0 · Bug 2] MASO `_extract_single_call_usage` 缺少事件类型与 `dropped` 过滤**：`efficiency_tracker.py:355-367` 对任意含 `"usage"` 的顶层记录取值，未限定 `kind in {"post_llm_response", "turn_end"}` 也未排除 `data.get("dropped") is True`（对照 `maso_events.py:299`），一旦自定义/兼容服务在 `agent_end` / `hub_tree_settled` 带轮次汇总即覆盖单步水位。
3. **[P0 · Bug 3] Cursor 实时提取与 ACP 协议不匹配**：`efficiency_tracker.py:439-443` 仅匹配 `type in {"assistant", "message"}`，忽略 `stream-json` 的 `{type:"usage", subtype:"model_call"}` 与合成 `result`（`providers/cursor.py:916-928`），在 `1142-1145` 下要么常驻 `None`，要么永久冻结为 Turn 1 累计值。
4. **[P0 · Bug 4] `last_call_input_tokens` 落盘缺口**：`native_consumer.py:884-886` 仅在 `payload["usage"]` 已为 `dict` 时写入（若适配器未生成 `usage` dict 则整块丢弃）；`watchdog.py:259-262, 368-371` 与 `retirement.py:236-243, 695-698` 四处合成 `TURN_COMPLETED` 均未写入该字段。
5. **[P0 · Bug 10] MASO 失败/未生效压缩导致 `compaction_count` 虚增**：`c1855fff` 实证显示，MASO 连续 4 次发出 `context_condensing -> context_condensed`（前 3 次耗时约 `180s`、第 4 次 `139.3s`）且未带 `error` 字段，但实际无任何归档文件且 token 持续上升至 `247,204`；`efficiency_tracker.py:364, 966-969, 1323-1327` 未校验上下文是否实际回落即盲目累加 `compaction_count`（4 次伪压缩直接触发高危 `compaction_drift`）。
6. **[P1 · Bug 5] `observe_event(TURN_COMPLETED)` 的 `<= 1` 工具调用回退把 2 步当 1 步**：`efficiency_tracker.py:1142-1145` 在 `tool_calls_total == 1`（实际发生调用前+调用后 **2 次** LLM 请求）时直接把整轮累计 `usage["input"]` 记为单步，造成约 `2×` 虚高；且当 `main_usage is None` 时 `models/agent_stream.py:328` 顶层 `input` 实为子 Agent 之和。
7. **[P1 · Bug 6] 步级耗时指标的四重污染**：
   - `efficiency_tracker.py:974-986` 忽略 `THINKING_DELTA`，把整段推理生成时间算作等待；
   - 6 步算术均值易被单个长规划步拉偏（如 `d8727d0c` `seq=571` 的 `57.6s`），且同批并行工具的 `50–100ms` 间隙污染步数与基线；
   - `session.py:267, 512-530` 在子进程拉起与首轮前缀 I/O 前就启动计时，污染 Turn 1 与 `baseline_step_llm_ms`；
   - Codex `request_user_input`（`codex_items.py:319-337`）无 `TOOL_CALL_COMPLETED`，`LiveEfficiencyTracker` 不处理 `APPROVAL_RESOLVED`，导致 `_open_calls` 在该轮剩余时间永久非空、延迟统计停摆；同时水合路径（`1322-1336`）未清除排队/重试/人工审批等待。
8. **[P1 · Bug 7] `normalize_provider_usage` 对 Cursor 低缓存命中率少算与压缩事件水合盲区**：`models/agent_stream.py:163-170` 仅对 `source == "claude"` 在 `cached_tokens <= raw_input` 时执行 `raw_input + cached + cache_write`，导致 `source == "cursor"`（经 CLI `$(e)` 扣减为纯未命中输入）在缓存命中率 `<=50%` 时少算总输入且二次扣减缓存（实测输入 `{"inputTokens":700,"cacheReadTokens":300,"outputTokens":100}` 返回 `input=700, total=500` 而非 `input=1000, total=800`）；`efficiency_tracker.py:398` 未解包 Codex JSONL 的 `event_msg.payload`；Claude `compact_boundary` 与 Codex `thread/compacted`/`contextCompaction` 未持久化到水合可读状态；Antigravity 缺少显式压缩信号与 `ACTIVE` 过滤。
9. **[P1 · Bug 8] 重建 tailer 后丢失历史 `compaction_count`**：`api/tabs.py:697-713` 在 `turn_in_flight=True` 或首条新 usage 到达后即永久跳过水合，重启/回收前的历史压缩次数全部清零。
10. **[P2 · Bug 9] 前端提示条刷新与关闭契约缺陷**：`ChatEfficiencyBanner.vue:80, 104-107, 130-171` 缺少空闲定时器（聚焦停留 20 分钟不会自动弹出冷缓存提示），且关闭键仅按 `${tabId}:${turnCount}` 忽略 `reason`/`severity`（关掉 `warning` 后会屏蔽后续更高危的 `idle_cache_cold`）；`efficiency_tracker.py:1375-1390` 在水合路径用累计 `cached / input`（轮均值而非末步），若 `input` 缺失更会饱和至 `1.0`。

---

### 1.4 真实 150K–506K 大上下文会话的精确内容构成解剖

为彻底回答「真正涨到 150K–506K 的会话里究竟装着什么」，我们对 4 家有完整本地轨迹的 Provider 的代表性高上下文会话做了原始字节构成统计（全部直接读取本地原始对话消息，严格排除本地遥测记录与 Hub UI 裁剪；字节均采用十进制 `KB = 1,000 B`）：

| 会话与阶段（真实末步上下文） | Provider / 模型 | 工具返回输出 (`tool_result`) | 工具调用参数 (`tool_use_args`) | 后台系统通知 / 图片附件 | 历史推理 (`thinking` / `reasoning`) | 系统 / 开发者提示 + Hub 首轮注入 | 用户与助手正文 |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| **`d8727d0c` Turn 2 末 (`310,851 tok`)**<br>记录载荷 `759.5 KB` | `antigravity`<br>`gemini-4-neon-xhigh` | **`69.1%`** (`524.6 KB`)<br>其中 `read_file` 55.8%, `run_command` 42.6% | **`12.4%`** (`94.0 KB`) | **`12.1%`** (`92.0 KB`, `SYSTEM_MESSAGE` 异步任务回注，单条最高 25.2 KB) | `2.8%` (`21.0 KB`) | Hub 注入仅 **`0.6%`** (`4.8 KB`)；Step 1 全冷启基线（含系统+工具定义+Skills）共 `15.6K tok` (`5.0%` of 311K) | `3.0%` (`23.1 KB`) |
| **`d8727d0c` Turn 14 末 (`506,382 tok`)**<br>记录载荷 `1,321.9 KB` | `antigravity`<br>`gemini-4-neon-xhigh` | **`61.0%`** (`806.1 KB`)<br>`run_command` 51.2%, `read_file` 47.4% | **`16.7%`** (`220.6 KB`) | **`13.5%`** (`178.4 KB`, `SYSTEM_MESSAGE`) | `2.9%` (`38.1 KB`) | Hub 注入仅 **`0.4%`** (`4.8 KB`) | `5.6%` (`74.0 KB`) |
| **`c77b31ee` Turn 1 末 (`341,948 tok`)**<br>记录载荷 `888.2 KB` | `antigravity`<br>`gemini-4-neon-xhigh` | **`83.6%`** (`742.7 KB`)<br>`read_file` **72.2%** (`535.9 KB`, 多条 30–40 KB) | `8.6%` (`76.1 KB`) | `1.0%` (`8.6 KB`) | `3.6%` (`32.1 KB`) | Hub 注入 **`0.5%`** (`4.5 KB`)；Step 1 基线 `24.4K tok` | `2.8%` (`24.2 KB`) |
| **`c1855fff` (`247,204 tok`)**<br>`index.json` 载荷 `610.7 KB` | `maso`<br>`gemini-4-argon` | **`79.5%`** (`485.7 KB`, 含 9 次 `<persisted-output>` 落盘后仍占大头) | **`14.0%`** (`85.4 KB`) | `0.0%` | `4.9%` (`29.9 KB`) | Hub 注入 **`0.7%`** (`4.5 KB`)；首步基线 `13.5K tok` | `0.8%` (`5.1 KB`) |
| **`6b6b4dd9` (`Eng MR1`) 压缩前 (`151,794 tok`)**<br>`archive.0.json` 载荷 `530.6 KB` | `maso`<br>`gemini-4-argon` | **`75.1%`** (`398.2 KB`, 13 次 `<persisted-output>` 落盘) | **`20.4%`** (`108.3 KB`) | `0.0%` | `2.4%` (`12.9 KB`) | Hub 注入 **`0.8%`** (`4.5 KB`)；首步基线 `18.0K tok` | `1.3%` (`6.7 KB`) |
| **`45d61777` (`137,323 tok`, 压缩 3 次快照)**<br>`index.json` 载荷 `873.6 KB` | `maso`<br>`gemini-4-carbon` | `20.1%` (`175.3 KB`) | `17.7%` (`154.7 KB`) | **`55.1%` (`481.4 KB` 用户截图 base64)** | `1.7%` (`14.8 KB`) | 首步基线 `13.6K tok` | `5.4%` (`47.4 KB`) |
| **`0bbf9bfd` (`139,564 tok`)**<br>`rollout.jsonl` `771.1 KB` | `codex`<br>`gpt-6.3-astra` | **`58.0%`** (`447.1 KB`, 单条最高 18.5 KB) | `5.8%` (`44.4 KB`) | `0.0%` | `23.4%` 密文块 (`180.3 KB` `encrypted_content`，跨用户轮不计入有效输入)；可见摘要 `0.0%` | `developer` + `tools`: `7.9%` (`60.4 KB`)；首步基线 `20.2K tok` | `5.0%` (`38.7 KB`) |
| **`63c1616f` (`518,954 tok`)**<br>`a4cfcb96.jsonl` 对话消息 `1,650.8 KB` | `claude`<br>`evo_server/20b` | **`30.5%`** (`502.9 KB`) | `14.0%` (`231.1 KB`) | **`24.3%`** (`401.6 KB` 用户图片附件) | **`26.9%`** (`443.9 KB`, 该内部网关模型未剥离历史 thinking) | 首步基线 `16.6K tok` | `4.3%` (`71.2 KB`) |

**解剖结论非常清晰**：
1. **工具返回结果是跨 Provider 绝对第一膨胀源（纯文本编码会话中占 `58%–84%`）**，尤以连续读取整文件片段（`read_file` 单次 30–40 KB）、未过滤的长命令输出（`run_command` / `Bash`）和异步任务大块回注（`SYSTEM_MESSAGE` 单条 20–25 KB）最为显著。
2. **多模态历史截图在视觉调试会话中占比极高（`45d61777` 占 `55.1%`，`63c1616f` 占 `24.3%`）**，即使经过多轮压缩若未剥离旧图仍持续占用输入预算。
3. **历史 `thinking` 在原生商用模型上并非主要原因（`2%–5%`）**，但在不执行跨轮思维剥离的内部推理网关模型上可占至 `26.9%`。
4. **System Prompt + Skills + 工具定义 + Hub 注入整体仅占 `13.5K–24.4K tokens`（在 311K 中仅 `~5%–8%`，其中 Hub 注入不到 `0.8%`）**，属于一次性静态前缀，几乎全部命中缓存。

---

## 第二部分：主流原生 Provider CLI / Harness 多轮上下文管理机制深度对比

### 2.0 五家原生 Harness 横向机制全景对比

| 维度 | Claude Code CLI (`v2.1.304`) + Anthropic Messages API | OpenAI Codex CLI (`v0.177.4`) + Responses API | MASO Cowork / Code Mode (`v0.9.3`) | Gemini CLI & Antigravity (`agy v1.6.0`) | Cursor Agent CLI (`2026.11.11`) |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **多轮状态模型** | 无状态全量消息回放（`POST /v1/messages`） | 双模式：HTTPS 无状态全量回放（`store: false` + 加密推理项）或 WebSocket 增量（`previous_response_id`） | 服务端持久化消息历史 + 按压缩轮次归档 `archive.<seq>.json` | 本地轨迹数据库 + `--conversation` 续接；`agy` 同步镜像 `transcript.jsonl` | 本地 SQLite 内容寻址 blob 存储（`ConversationStateStructure`）+ JSONL 镜像 |
| **跨轮 `thinking`/推理块处理** | 旧模型 API 自动剥离跨轮 thinking；Opus 4.5+/Sonnet 4.6+ 默认保留；**CLI 显式传 `clear_thinking_20251015(keep="all")` 保缓存** | 同轮工具循环内强制成对回放 `rs_...` + `fc_...`；经典模型跨用户轮丢弃（`current_turn`），GPT-5.6+ 支持 `all_turns` | 按上游 Provider 协议透传；`post_llm_response` 单独计量 `reasoning_tokens` | Gemini CLI 压缩时剥离膨胀的历史 `thoughtSignature`；`agy` `output_tokens` 包含 `thinking_tokens` | 服务端网关管理；`agent acp` 通过 `agent_thought_chunk` 流式输出 |
| **大工具输出控流** | **落盘 + 头部预览**：分工具阈值（Bash `30K` / Grep `20K` / 默认 `50K`，Read 免除）+ 单轮总预算 **`200K` chars**；落盘上限 `1 GiB`，内联 **`2,000` chars** `<persisted-output>` | **内存头尾截断（Middle-Out）**：全系 15 个内置模型默认 `10,000 tokens`（`~40 KB`），保留头尾并插入 `…N tokens truncated…` 与原行数头 | **`ToolOutputGuardPlugin` 默认 `30,000` chars**（非 12KB，`guard_unknown_tools=True` 覆盖全工具）落盘至 `/tmp/maso-tool-output-*`，保留 `2,000` chars `<persisted-output>`；Code Mode `HeadTailBuffer` 默认 `10K tokens`（上限 1 MiB） | **Gemini CLI**：`40,000` chars 头尾截断 + 落盘 `~/.gemini/tmp/`；**`agy`**：`read_file` **`800 行 / 46,080 B`**，`run_command` 约 **`10 KB`** 头尾截断（实测保留 `9,892 B` 预览） | `Grep` `2,000` 客户端 / `10,000` 硬限行；`Read` 区间切片 + `readTerminalFile`；ACP 资源上限 `20,000` chars；长 Shell 输出服务端动态落盘 |
| **多步批处理 / 折叠** | 并行工具调用 + 独立 Subagent | 并行工具调用 + Code Mode 宿主截断 | **嵌入式 V8 (`mini_racer`) `exec` 沙箱**：`max_pending_tasks=32` / `max_cells=8` / 并发编排上限 8，子调用不进对话历史，单次折叠 $N$ 步往返 | 并行工具调用 + `invoke_subagent` 独立上下文 | 并行工具调用 + 独立子 Agent 状态 |
| **冷缓存轻量清理（Microcompaction）** | 双路：(1) 空闲 **`>65 分钟`**（>1h TTL）才发服务端 `clear_tool_uses_20250919`（保留最近 12 次工具）；(2) 被服务端 `context_hint` 拒绝时客户端保留最近 5 次并落盘旧输出 | 无独立客户端 microcompaction；靠 `10K` 强截断 + 轮前/轮后/异步压缩 | **`ToolResultCleanerPlugin`**：空闲 **`>3,600 秒`**（1h）后清理旧工具结果，保留最近 **`5`** 次 | 无独立冷缓存微清理；靠 `read_file`/`run_command` 单步上限与检查点压缩 | 服务端动态上下文管理 + 按需文件回读 |
| **全量自动压缩阈值与机制** | `effectiveWindow - 13,000`（200K 模型约 **`167K` / 92.8%**，1M 模型 `967K`）；`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 只可提前；共享前缀缓存 fork 生成 9 段 `<summary>` + 恢复 5 个文件/计划/技能 | 默认 `context_window` 的 **`90%`**（272K 模型约 **`244.8K`**）；主路径调用 `/responses/compact` 生成不透明加密 `compaction` 项，回退本地交接摘要 | 默认窗口 **`80%`**（上限 **`500K`**）；达到阈值 `80%` 时**后台预压缩**；尝试复用末次前缀缓存做摘要；`LongRunningCondenser` 溢出缩容 `20%`（LLM/Adaptive 缩容 `10%`）+ 退避冷却 | **Gemini CLI**：**`50%–70%`** 触发，保留最新 **`30%`** 原始历史；**`agy`**：`CheckpointHandler` 服务端配置，支持 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 与 `/compact` | 服务端自动压缩 + `/summarize`（`/compact`）；触发 `preCompact` 钩子、归档 `summaryArchives[]` 并**从 0 行重写 JSONL** |
| **Prompt Caching 经济学与长上下文阶梯价** | 显式 `cache_control`（Tools→System→Messages）；写 `1.25×`(5m) / `2.0×`(1h)，读 **`0.1×`**（部分 5.5 达 `0.05×`）；Claude **4.6+/4.7/5.x** 取消 `>200K` 加价（历史 Sonnet 4/4.5 `>200K` 2×/1.5×） | 自动匹配 `>=1,024 tok`（128 步进）+ `prompt_cache_key`；读折扣 `50%–90%`；**`>272,000` 触发整请求 `2×` 输入 / `1.5×` 输出阶梯价**（15 个内置模型中 11 个默认 `context_window=272K`） | 随底层模型；Condenser 显式复用缓存前缀降低摘要成本 | Gemini 2.5/3/4 默认隐式缓存（免费存储，4K 起步，读折扣 **`75%→90%→95%`**）；**`>200,000` 触发整请求 `2×` 输入与缓存读 / `1.5×` 输出阶梯价** | 服务端 `api2.cursor.sh` 托管缓存 |
| **单步 `input_tokens` 原始计量语义** | **仅未命中部分**（不含 `cache_read` / `cache_creation`） | **已含 `cached_tokens`**；同时报 `last`（单步）与 `total`（累计） | `prompt_tokens` **已含 `cached_tokens`**，由 `post_llm_response` 单步上报 | Gemini API 原生**已含**；**`agy` CLI 内部 codec 已减除**，输出仅未命中部分；`result.usage` 为全会话累计 | 后端 protobuf 已含；**CLI stdout 经 `$(e)` 减除**为纯未命中；`acp` 无 usage |

---

### 2.1 Claude Code CLI (`v2.1.304`) + Anthropic Messages API

1. **跨轮 `thinking` 块策略与缓存断点博弈**：
   - **同轮工具循环强制原样回放**：启用扩展思考（`enabled` 或 `adaptive`）并伴随工具调用时，客户端必须在同轮的后续工具返回请求中逐字节原样回传 `thinking`（含加密 `signature`）和 `redacted_thinking`，否则返回 `400 Bad Request` `[已验证：官方文档 (https://platform.claude.com/docs/en/build-with-claude/extended-thinking)]`。
   - **跨用户轮次的代际演变与缓存权衡**：早期 Claude 3.7 / 4 / Sonnet 4.5 / Haiku 4.5 在跨用户轮次时由 API 自动剥离历史 thinking 块；**Opus 4.5+ 与 Sonnet 4.6+ 起默认跨轮保留** `[已验证：官方文档 (https://platform.claude.com/docs/en/build-with-claude/extended-thinking)]`（本地二进制亦含新版 5.x 型号配置 `[已验证：本地二进制]`）。Anthropic 缓存按严格前缀层级 `Tools → System → Messages` 匹配，一旦剥离早期某轮的 `thinking`，其后的所有缓存断点都会失效 `[已验证：官方文档 (https://platform.claude.com/docs/en/build-with-claude/prompt-caching)]`。
   - **Claude Code `v2.1.304` 的工程选择**：本地二进制函数 `d4t()` 在开启思考时主动随请求发送 `context_management.edits: [{ type: "clear_thinking_20251015", keep: "all" }]` `[已验证：本地二进制]`——宁可以 `0.1×` 缓存读单价保留历史 thinking 块，也不轻易改动历史前缀破坏整条 KV Cache `[推断]`。
   - **长上下文阶梯价变化**：历史上 Sonnet 4 / 4.5 超过 `200K` 输入触发 `2×` 输入 / `1.5×` 输出加价；自 **Claude 4.6 / 4.7 / 5.x** 起 1M 窗口取消 `>200K` 加价、按统一标准费率计费 `[已验证：官方文档 (https://platform.claude.com/docs/en/pricing)]`。
2. **大工具输出落盘（`<persisted-output>`）**：
   - 本机 `v2.1.304` 验证：按工具声明 `maxResultSizeChars`（`Bash`: **`30,000`**、`Grep`: **`20,000`**、`WebFetch`/`Glob`/`Edit`/`Write`/`Agent`/MCP 经 `oae()` 封顶至默认上限 **`50,000`**、`Read`: `Infinity` 因其自身限行限 token）外加单轮所有非豁免工具结果总预算 **`200,000` 字符**（超限时按体积从大到小逐个落盘） `[已验证：本地二进制]`。
   - 超限输出以防符号链接独占写存入 `tool-results/<tool_use_id>.{txt|json}`（单文件持久化硬上限 `1 GiB`），对话中仅保留前 **`2,000` 字符**（尽量回退至后半段换行符处避免断行）与文件路径指引 `[已验证：本地二进制]`。
3. **缓存友好的 Microcompaction 与全量 Auto-Compact**：
   - **冷缓存感知微清理（`clear_tool_uses_20250919`）**：仅当距离上一条助手消息空闲超过 **`3,900 秒`（65 分钟，严格晚于 1 小时缓存 TTL）**、可清理工具调用 `>= 27` 且至少可释放 `20,000 tokens` 时才在服务端清理旧工具结果（保留最近 **`12`** 次，白名单含 `Read`/`Bash`/`Grep`/`Glob`/`WebFetch`/`Edit`/`Write` 等） `[已验证：本地二进制]` + `[已验证：官方文档 (https://platform.claude.com/docs/en/build-with-claude/context-editing)]`。
   - **热缓存期的被动兜底**：正常热缓存轮次不动历史前缀；仅在服务端返回 `context_hint` 拒绝（`422`/`424`）时，客户端才保留最近 `5` 次工具结果并将其余旧结果落盘或替换为 `"[Old tool result content cleared]"` `[已验证：本地二进制]`。
   - **全量自动压缩公式**：$\text{effectiveWindow} = \text{resolvedWindow} - \min(\text{maxOutputTokens}, 20{,}000)$，默认在 $\text{effectiveWindow} - 13{,}000$ 触发（200K 模型为 **`167,000` tokens**，即有效窗口 `92.8%`；1M 模型为 **`967,000`**）；`CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` 经 `Math.min` 约束只能提前不能推迟 `[已验证：本地二进制]` + `[已验证：官方文档 (https://code.claude.com/docs/en/settings)]`。
   - **压缩执行与结构化恢复**：采用共享父前缀缓存的单轮 fork（`skipCacheWrite: true`）生成 9 段结构化 `<summary>`（含原始意图、文件代码段、错误与用户纠正、全部原始用户消息、待办与下一步原文引用），随后自动重注最近读取的 **`5` 个文件**（单文件 `<=5K tok`，总计 `<=50K tok`）、当前 Plan 文件、已加载技能（总计 `<=25K tok`）及后台任务状态 `[已验证：本地二进制]`。连续 3 次压缩后 3 轮内再度打满触发防抖动熔断提示用户分片或 `/clear` `[已验证：本地二进制]`。
4. **前缀稳定工程与分场景 TTL**：
   - 主会话默认 `--system-prompt-snapshot on`（首轮冻结系统提示直到压缩）及 `1h` 缓存 TTL（订阅额度内，避免人类思考超过 5 分钟导致缓存冷化），子 Agent/后台助手则默认 `5m` TTL 以免支付 `2.0×` 的 1h 缓存写溢价 `[已验证：本地二进制]`。

### 2.2 OpenAI Codex CLI (`v0.177.4`) + Responses API

1. **双模式状态传递与推理项生命周期**：
   - Responses API 同时支持服务端有状态（`store: true` + `previous_response_id`）与零数据留存无状态回放（`store: false` + `include: ["reasoning.encrypted_content"]`） `[已验证：官方文档 (https://developers.openai.com/api/docs/guides/reasoning)]`。本机 `codex-cli v0.177.4` 实现了 HTTPS 无状态加密回放与 Responses WebSocket 增量模式（`OpenAI-Beta: responses_websockets=2026-02-06`，带粘性路由头 `x-codex-turn-state`，前缀不一致时自动降级全量回放） `[已验证：本地二进制]`。
   - 同轮工具循环内，推理项（`rs_...`）与函数调用（`fc_...`）必须成对回放否则报 `400`；跨用户轮次上，经典推理模型默认 `current_turn`（新用户轮次后不计入有效输入上下文），GPT-5.6+ 协议新增 `reasoning.context: "all_turns" | "sequential_cutoff"` `[已验证：本地二进制]` + `[已验证：官方文档 (https://developers.openai.com/api/docs/guides/reasoning)]`。
   - `ThreadTokenUsage` 同时上报 `last`（单次 API 调用真实窗口占用）与 `total`（线程全生命周期累计），且 `input_tokens` **已包含 `cached_input_tokens`** `[已验证：本地二进制]` + `[已验证：官方文档 (https://developers.openai.com/api/docs/guides/prompt-caching)]`。
2. **内存头尾截断（Middle-Out Truncation）**：
   - `codex debug models --bundled` 验证全部 15 个内置模型统一配置 `truncation_policy = { mode: "tokens", limit: 10000 }`（按 `4 bytes/token` 约 `40 KB`，可通过 `tool_output_token_limit` 覆盖） `[已验证：本地二进制]`。截断保留头部与尾部，中间插入 `…N tokens truncated…` 并在顶部附带原 token 数与总行数 `[已验证：本地二进制]`。
3. **272K 价格阶梯与自动压缩工程权衡**：
   - OpenAI 对长上下文（400K / 872K / 1.05M 窗口模型）在 **`272,000` 输入 tokens（含缓存命中）**处设有硬价格阶梯：一旦单次请求超过 `272K`，**整次请求的全部 token** 立即按 `2×` 输入（含缓存读）与 `1.5×` 输出计费 `[已验证：官方文档 (https://platform.openai.com/docs/pricing)]`。
   - 在 `codex v0.177.4` 内置的 15 个模型目录中，**11 个模型**（包括主流的 `gpt-6-astra`、`gpt-6.3-astra`、`gpt-5.6-*` 等即便 `max_context_window = 872,000`）默认将 `context_window` 设为 **`272,000`**（配合 `effective_context_window_percent = 95` 即 `258,400`，以及 90% 自动压缩阈值 **`244,800` tokens**），仅 3 个 `872K` 型号（`gpt-6.2-sol`/`gpt-6.1-sol`/`gpt-6.1-terra`）默认 `500,000`、1 个型号默认 `372,000` `[已验证：本地二进制]`——从架构上防止绝大多数默认编码会话跨过 `272K` 阶梯阈值 `[推断]`。
   - 压缩优先调用服务端 `POST /v1/responses/compact`，保留原始用户消息并将历史压缩为不透明的加密 `compaction` 项（协议中 `thread/compacted` 已标弃用，迁移为 `ThreadItem` 变体 `contextCompaction`）；第三方/非 OpenAI 后端降级为本地 `CONTEXT CHECKPOINT COMPACTION` 交接摘要 `[已验证：本地二进制]` + `[已验证：官方文档 (https://developers.openai.com/api/docs/guides/compaction)]`。
4. **Prompt Caching 演进**：
   - `>=1,024` tokens 自动开启，按 `128`-token 块增量匹配，通过线程 ID 填充 `prompt_cache_key` 提高副本亲和；读折扣 `50%`（4o）→ `75%`（4.1/o 系列）→ **`90%`**（GPT-5 系列） `[已验证：官方文档 (https://developers.openai.com/api/docs/guides/prompt-caching)]`。本地 `v0.177.4` 二进制同时显示 GPT-5.6+ 正在从 `prompt_cache_retention`（`in_memory` 5–10m / `24h`）迁移至 `prompt_cache_options.ttl`（如 `"30m"`）并新增 `cacheWriteInputTokens` 字段 `[已验证：本地二进制]`。

### 2.3 MASO Cowork / Code Mode Harness (`v0.9.3`)

对本机 PEX 包（`/home/tiger/.maso/binaries/v0.9.3/maso-linux-x86_64`）与 `docs/MASO.md`、`maso_events.py` 直接校验得到 4 项关键事实（含对传统 `12KB` 印象的纠偏）：

1. **V8 Code Mode 批处理（从源头削减前缀重读次数）**：
   - 基于嵌入式 `mini_racer-0.14.1`（V8 隔离实例，`max_heap_bytes = 128 MiB`、`max_pending_tasks = 32`、`max_cells = 8`、`max_tool_calls = 128`，宿主编排 `ToolOrchestratorDeps` 并发上限 `8`），单次 `exec` 可在 JS 沙箱中串联「搜索→过滤切片→编辑→验证」并用 `Promise.all` 并行执行 `[已验证：本地二进制]`。
   - 沙箱内子工具调用标记为 **non-history**，不会写入模型对话轨迹，仅将最终筛选输出作为单条工具结果返回，直接省去 $N-1$ 次整段上下文前缀重读与往返延迟 `[已验证：本地二进制]`。
2. **大工具输出落盘阈值纠偏（实为 `30,000` 字符，非 `12 KB`）**：
   - `ToolOutputGuardConfig` 在 `v0.9.3` 中默认 `max_output_chars = 30,000`、`preview_chars = 2,000` 且 **`guard_unknown_tools = True`**（另含专门的 `_guard_read` 守护 `Read`），因此默认对全部工具生效（`12,000` 仅用于 `WebFetch` 与压缩器预算）；超限后落盘至 mode-700 的 `/tmp/maso-tool-output-*/<16-hex>.txt` 并替换为 `<persisted-output>` 2,000 字符预览 `[已验证：本地二进制]`。
   - Code Mode `exec` 另配 `HeadTailBuffer`（默认 `10,000 tokens`，底层缓冲 `1 MiB`），采用头尾保留、中间省略策略；同时内建 **`ToolResultCleanerPlugin`**，仅在距离上次助手回复空闲 **`> 3,600 秒`（1 小时缓存已冷）**时清理旧工具结果并保留最近 **`5`** 次 `[已验证：本地二进制]`。
3. **后台预压缩与前缀缓存复用（`CondenserPlugin`）**：
   - 默认策略 `long_running`（`LongRunningCondenser`），阈值默认窗口 **`80%`**（硬封顶 **`500,000` tokens**），并以实际返回 `prompt_tokens` 校准估算比例；达到压缩阈值的 **`80%`**（即总窗口 ~64%）时即启动**后台预压缩**，并在缓存 TTL 内尝试复用主对话最后一次前缀缓存来生成摘要，旧轨迹归档至 `~/.maso/sessions/<id>/archive.<seq>.json` `[已验证：本地二进制]`。
   - 异常保护：摘要调用自身溢出时，默认 `LongRunningCondenser` 缩减 **`20%`**（`0.8` 系数）预算重试（`LLMCondenser`/`AdaptiveCondenser` 缩减 `10%`）；无效压缩（压缩后仍 `>=80%` 阈值）或失败触发 `1→2→4` 轮退避冷却；但需注意 SSE `context_condensed` 事件可能在失败/未落盘或实际替换完成前发出（本机 `c1855fff` 实证了 4 次无归档空转） `[已验证：本地二进制 + 本地实测]`。
   - 子 Agent 隔离：`Task` 启动干净独立上下文（默认隔离 worktree），`Fork` 复制父对话上下文用于并行探索 `[已验证：本地二进制]`。
4. **SSE Usage 精确口径**：
   - `v0.9.3` 中唯一携带 `usage` 的 SSE 事件是 **`post_llm_response`**（单次 LLM 调用粒度，`prompt_tokens` 已含 `cached_tokens`——经 `maso_core/llm/providers/anthropic.pyc` 证实连 Anthropic 路由也已求和进 `prompt_tokens`——且自带 `ttft_ms`、`latency_ms`、`overall_tps`）；`turn_end` 与 `agent_end` 不带 `usage` `[已验证：本地二进制]`。

### 2.4 Gemini CLI & Antigravity (`agy` `v1.6.0`)

1. **1M 窗口缓存经济学与 `200K` 价格/延迟阶梯**：
   - Gemini 2.5 Pro / 3.1 Pro / 4 提供 `1M` 上下文，默认开启**隐式前缀缓存**（免每小时存储费，Pro/3/4 门槛 `4,096` tokens，2.5 Flash `1,024` tokens，缓存读折扣从 `75%` 提升至 **`90%–95%`**），同时支持显式 `cachedContents`（默认 1h TTL，存储费如 `$4.50 / 1M token-hours`） `[已验证：官方文档 (https://ai.google.dev/gemini-api/docs/caching, https://ai.google.dev/gemini-api/docs/pricing)]`。
   - **关键价格阶梯在 `200,000` tokens**（旧版 1.5 Pro 为 `128K`）：以 Gemini 2.5 Pro 为例，`<=200K` 输入 `$1.25/1M`、缓存读 `$0.125/1M`、输出 `$10/1M`；**一旦单次请求总 `promptTokenCount > 200K`，输入翻倍至 `$2.50/1M`（`2×`）、缓存读翻倍至 `$0.25/1M`（`2×`）、输出/思考涨至 `$15/1M`（`1.5×`）**（Gemini 3.1 Pro Preview 同比例由 `$2/$12` 翻至 `$4/$18`） `[已验证：官方文档 (https://ai.google.dev/gemini-api/docs/pricing)]`。
   - 这直接解释了 `d8727d0c`（311K→506K）的真实经济代价：**即使缓存命中 `99.3%`，越过 `200K` 后每一步的缓存读与输出/思考单价已全面进入 `2× / 1.5×` 高价档**。
2. **Token 计数语义核实（核实是否重复计入）**：
   - 原始 Gemini API `usageMetadata.promptTokenCount` **确实包含** `cachedContentTokenCount` `[已验证：官方文档 (https://ai.google.dev/api/generate-content#UsageMetadata)]`。
   - 但本机 `/home/tiger/.local/bin/agy`（`v1.6.0`）反汇编证实：`ccpa.mapMasterUsageMetadata`（`0xbbca816: sub %edi, %esi` + `cmovl` 下限钳制 `0`）与 `genaisdk.mapUsageMetadata` 在转为内部 `ModelUsageStats` 时**已执行 `max(0, promptTokenCount - cachedContentTokenCount)`**，且 `output_tokens = thoughtsTokenCount + candidatesTokenCount`，`total_tokens = input_tokens + output_tokens`（不含 `cache_read_tokens`） `[已验证：本地二进制]`。
   - 同时 `steps.BuildJSONOutput` 产出的 `result.usage` 是**整条历史轨迹所有步骤的累加**（含 `--conversation` 载入的旧轮次），绝不能当单步或单轮口径；仅 `step_update.usage` 为单步真实值 `[已验证：本地二进制]`。
3. **多轮裁剪与检查点压缩机制**：
   - **Gemini CLI (`google-gemini/gemini-cli`)**：`ChatCompressionService` 默认在 **`50%`**（早期版本为 `70%`）窗口触发压缩，保留最新 **`30%`** 原始历史并在用户轮次边界切分以防孤儿工具调用；工具输出默认 **`40,000` 字符**头尾截断并落盘 `~/.gemini/tmp/` `[已验证：官方文档 (https://github.com/google-gemini/gemini-cli)]`。
   - **Antigravity (`agy v1.6.0`)**：内置 `checkpoint.CheckpointHandler`（含 `token_threshold`、`moving_window_size`、`step_compaction_config`、`</COMPACTED_HISTORY>`），支持通过环境变量 **`AGY_CLI_AUTO_COMPACT_OVERRIDE`**（如 `200K` 或 `50%`）或 `/compact` 覆盖服务端默认阈值；单步工具上限为 `read_file` **`800 行 / 46,080 B`**，`run_command` 约 **`10,000 B`** 头尾截断（本机实测 `9,547 B` 原样返回，`10,547 B` 触发 `<truncated 655 of 10547 bytes from the middle of the output>` 并保留 `9,892 B` 预览与完整落盘路径；二进制中的 `8KB` 仅属浏览器快照截断）；`invoke_subagent` 提供干净独立上下文 `[已验证：本地二进制与实测]` + `[已验证：官方文档 (https://antigravity.google/docs/cli/reference.md)]`。但由于默认服务端压缩阈值面向 1M 窗口设置极高，未设置 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 时，高频 `read_file` 会话极易在 0 次压缩下直奔 `300K–500K+`（正是 `d8727d0c`、`feb732cc`、`c77b31ee` 实测现象）。

### 2.5 Cursor Agent CLI (`2026.11.11-043ef28`)

1. **状态管理、压缩与输出控流**：
   - 本地内容寻址 SQLite KV 存储 `ConversationStateStructure`（含 `turns[]`、`summary`、`summaryArchives[]`、`subagentStates`），`agent acp` 模式复用常驻进程保持服务与连接池预热 `[已验证：本地二进制 (`index.js`, `6136.index.js`)]`。
   - 缓存与自动压缩均由服务端 `api2.cursor.sh` 编排，压缩前在 **`connect-pool-worker.js`** 中回调客户端 `preCompact` 钩子（携带 `context_usage_percent`、`context_tokens`、`context_window_size`），支持 `/summarize`（`/compact`）；一旦新增归档，`CliTranscriptWriter` 会从第 0 行**全量重写** `<session-id>.jsonl` `[已验证：本地二进制 (`connect-pool-worker.js`, `1212.index.js`, `1623.index.js`)]`。
   - 工具限流：`Grep` 客户端限 `2,000` 行 / 硬限 `10,000` 行；`Read` 切片并支持 `readTerminalFile` 读取动态落盘的终端日志；ACP 资源上限 `20,000` 字符 `[已验证：本地二进制]` + `[已验证：官方文档 (https://cursor.com/docs)]`。
2. **Usage 计量语义与 ACP 缺失根因**：
   - Cursor 后端 protobuf 的 `inputTokens` 原本包含缓存，但 CLI 在 `--print` stdout 输出前经 `$(e)` 执行 `max(inputTokens - cacheReadTokens - cacheWriteTokens, 0)`，因此 stdout 的 camelCase `inputTokens` 为**纯未命中输入** `[已验证：本地二进制 (`1212.index.js`)]`。
   - `--print --output-format stream-json` 在 `{type: "usage", subtype: "model_call"}` 上报单步用量，在 `result` 上报轮累计用量，`assistant` 不含 usage；而在 Claude Hub 当前主用的 **`agent acp` 模式下，`./src/acp/session-update-presenter.ts`（打包在 `6136.index.js`）静默丢弃了 `modelCallCompleted` 和 `turnEnded`，ACP 协议完全不吐 token usage** `[已验证：本地二进制 (`6136.index.js`)]`。

---

## 第三部分：科学的多轮上下文管理第一性原理与 Claude Hub 治理方案

### 3.1 第一性原理：为什么「每轮滑动窗口删旧消息」是高代价反模式？

许多团队在看到上下文涨到 200K–300K 时，第一反应是在应用层「每轮丢弃最早的几条消息或旧工具输出（滑动窗口）」。在现代具备 Prefix KV Caching 的推理架构下，这是一个**在成本和延迟上双输的反模式**。

#### 定量算账（以典型 20 步编码/排查轮次为例）

假设某会话起点为 `160K` tokens（已处于热前缀缓存），随后连续执行 `20` 步工具调用，每步新增 `2K` tokens（第 1 步 `162K` … 第 20 步 `200K`，单步精确均值 **`181K`**，20 步累计输入 `3,620K`）。按当前主流定价模型对比两种策略（缓存读 `0.1×`、热缓存追加写 `1.0×` [OpenAI/Gemini 隐式] 或 `1.25×` [Anthropic 5m 写]，全量失效重算按 `1.0×` 或 `1.25×`）：

| 指标（20 步工具循环累计） | 策略 A：热缓存期严格只追加（Append-Only） | 策略 B：每步滑动窗口裁剪头部（维持恒定 `140K`） | 策略 B 相对策略 A 的代价倍率 |
| :--- | ---: | ---: | ---: |
| 累计缓存命中读取 tokens | `3,580K`（平均命中 **`98.9%`**） | **`300K`（仅保留 `15K` 静态系统前缀，命中 `10.7%`**） | 缓存几乎全失效 |
| 累计未命中需重算 Prefill tokens | **`40K`**（仅 20 步增量） | **`2,500K`**（每步重算 `125K` 变动对话前缀） | **Prefill 计算量暴增 `62.5×`** |
| 等效输入计费（隐式缓存 `0.1×` 读 / `1.0×` 未命中） | `3,580K×0.1 + 40K×1.0` = **`398K` 等效输入** | `300K×0.1 + 2,500K×1.0` = **`2,530K` 等效输入** | **成本反升 `6.36×`** |
| 等效输入计费（Anthropic 5m 写 `1.25×` / 读 `0.1×`） | `3,580K×0.1 + 40K×1.25` = **`408K` 等效输入** | `300K×0.1 + 2,500K×1.25` = **`3,155K` 等效输入** | **成本反升 `7.73×`** |
| 单步平均 TTFT 影响 | 每步仅 Prefill `2K` 增量（亚秒级） | 每步重算 `125K` Prefill（增加 `3–10s+` 硬等待） | **延迟显著恶化** |

再看 **Gemini `200K` / Codex `272K` 的 `2×` 阶梯价场景**：若上下文从 `202K` 起步再连续追加 20 步（每步 `+2K`，增长至 `242K`，在 `2×` 档位下缓存读等效 `0.2×`、未命中 `2.0×`），20 步缓存读取之和为 $\sum_{k=0}^{19}(202 + 2k) = 4{,}420\text{K}$，总输入等效 **`4,420K×0.2 + 40K×2.0 = 964K`**，依然远低于每轮破坏缓存的 `2,530K`；但如果在跨过 `200K` 阶梯前执行**一次离散式干净开新窗接力**（例如重置为 `40K` 干净上下文：第 1 步冷启 Prefill `40K–42K` 按 `1.0×`，后续 19 步从 `42K→78K` 命中热缓存 `0.1×` + 每步 `2K` 未命中 `1.0×`），20 步总输入等效为 **`~188K–194K`**（较停留在 `200K+` 高价档再省 **`~80%`**；若改用原地 LLM 压缩则还需额外加一次约 `20K+` 等效输入与摘要输出费用）。

#### 四条科学工程原则

1. **热缓存期内严格 Append-Only**：绝不在缓存仍热（空闲 `< TTL`）时每轮改写或删减历史前缀、系统提示、工具定义或推理块（与 Claude Code `clear_thinking_20251015(keep="all")` 与 `--system-prompt-snapshot on` 一脉相承）。
2. **源头控流优先于事后压缩**：最廉价的 token 是从未进入上下文的 token。通过工具输出落盘/头尾截断（`20K–30K` 字符上限）、Code Mode 批处理折叠多步只读探测、以及 Subagent 干净上下文隔离，将主会话增速压低 `3×–5×`。
3. **仅在四类离散边界执行清理或接力**：
   - **边界 1（缓存已冷）**：空闲超过模型真实缓存 TTL（如 5m / 30m / 60m）时，下一轮本就需全价重算，此时做工具结果清理（Microcompaction）或「开新窗接力」**零缓存损失、收益最大**；
   - **边界 2（价格/延迟阶梯）**：单步上下文逼近硬计价阶梯（Gemini `200K`、OpenAI `272K`）且仍需多步迭代时，优先触发一次离散压缩或干净接力；
   - **边界 3（窗口上限/质量衰减）**：逼近窗口有效容量（`80%–92%`）或发生多次有效压缩导致早期约束衰减时，切新窗接力；
   - **边界 4（子任务/主题切换）**：当前目标已闭环、进入无关新任务时，直接开干净新窗。
4. **压缩/接力必须保留「可回查锚点」**：丢弃冗长过程日志的同时，必须确定性保留用户原始约束、改动文件清单、当前 git 状态以及按需检索入口（如 Claude Hub 的 `claude-hub tab history <id> --turn/--search` 与落盘输出路径），实现「上下文轻量化 + 细节零丢失」。

---

### 3.2 Claude Hub 分层落地改造清单（P0 / P1 / P2）

#### P0：计量、水合与步级延迟纠偏（消除 89.8% 误放大与 12s/步误归因）

| 编号 | 改造项 | 涉及模块与精确位置 | 设计契约与修改要点 | 验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| **P0-1** | **修复水合数据源契约与 SQLite 查询性能** | `backend/claude_hub/api/tabs.py:697-713`<br>`backend/claude_hub/services/agent_stream/store.py`<br>`backend/claude_hub/services/efficiency_tracker.py:1286-1408` | 严禁把剥离常规工具的 `read_conversation_tail` 传给 `hydrate_snapshot_from_events`。新增 `store.read_efficiency_projection()`，并严格利用 `local_storage.py:187` 现有索引 **`stream_kind(name, kind, sequence)`**：<br>1. 通过**分 `kind` 的 `UNION ALL`** 查询（`turn_started`、`turn_completed` 各取末尾 10 条，`status` 单独按索引读取并检查 `context_condensed`）替代宽 `sequence>=? AND kind IN (...)` 全表扫描（本机 `25c453c8` 22 万行流实测查询耗时由 `95.8 ms` 降至 `25.4 ms`）；<br>2. **绝不跨 10 轮解压全部 `tool_call_completed` 大载荷**（避免单次请求解压 `19.7 MB` JSON 耗时 `320–700 ms`）：仅读取末轮尾部最近 30–50 条工具事件用于延迟回退；若遇历史旧轮缺失 `last_call_input_tokens`，用纯索引 `SELECT count(*) FROM stream_events WHERE name=? AND kind='tool_call_started' AND turn_id=?` 估算步数（不解压 `body`）；<br>3. 历史有效压缩数优先读取末条 `turn_completed` 落盘的 `effective_compaction_count`（P0-2），缺失时再走 `stream_kind` 扫描 `status`（`0.41 ms`）并结合水位回落校验。 | 本机 `1,679` 真实主窗口重跑后，`>1M` 物理不可能值从 `244` 降至 **`0`**；22 万行超大流单次 `/efficiency` 水合耗时 `<50 ms`。 |
| **P0-2** | **全路径持久化单步水位、缓存率、压缩数与 TTFT** | `backend/claude_hub/services/agent_stream/runtime/native_consumer.py:797-886`<br>`runtime/watchdog.py:259-262, 368-371`<br>`runtime/retirement.py:236-243, 695-698` | (1) **保持 `observe_efficiency_event(TURN_COMPLETED)` 在落盘之前执行**（防止 0 工具轮次中提前读取 Turn $N-1$ 的陈旧 `last_call_input_tokens` 覆盖 Turn $N$），并在 tracker 内记录 `_saw_single_call_this_turn` 标志避免陈旧值误标；<br>(2) 抽统一 helper `_stamp_turn_efficiency_usage(event, transport)`：当 tracker 持有本轮或有效会话水位时，即使 `event.payload["usage"]` 原为 `None` 也创建 `dict`，统一写入 `last_call_input_tokens`、`last_call_cache_hit_ratio`、`effective_compaction_count` 以及 **`recent_step_ttft_ms` / `baseline_step_ttft_ms`**（消除 P0-1 水合与 P0-4 实时 TTFT 的指标割裂！）；<br>(3) 接入 `watchdog.py` 与 `retirement.py` 全部 4 个合成 `TURN_COMPLETED` 路径；重建 tailer 时用 `read_efficiency_projection` 预热新 `LiveEfficiencyTracker`（修复 Bug 8）。 | 所有新完成轮次（含异常收敛/Goal 合成）均持久化精确单步水位与 TTFT；重启或空闲回收后实时值与水合值无缝一致，`compaction_count` 零丢失。 |
| **P0-3** | **逐 Provider 修复实时提取与归一化边界（防 Antigravity 2× 与重归一化回退）** | `backend/claude_hub/services/efficiency_tracker.py:340-455, 759-770, 966-969, 1142-1145`<br>`backend/claude_hub/models/agent_stream.py:154-173`<br>`backend/claude_hub/services/agent_stream/antigravity_events.py:1194-1206`<br>`backend/claude_hub/services/agent_stream/claude_jsonl.py`<br>`backend/claude_hub/services/agent_stream/transcripts/codex.py` | (1) **防 2× 回归的严格归一化契约**：将 `antigravity_events.py:1200` 改为传 `"cached_tokens"`（而非 `"cache_read_input_tokens"`，避免与预加好的 `"input_tokens"` 冲突）；`models/agent_stream.py:163-170` 仅对 **`source in {"claude", "cursor"}` 且 `"input" not in candidate`**（保证 `session_timing_parser.py:599-601` 幂等重归一化不双倍累加！）执行 `raw_input + cached_tokens + cache_write_tokens`；<br>(2) **MASO**：`_extract_single_call_usage` 仅接受 `kind in {"post_llm_response", "turn_end"}` 且 `not data.get("dropped")`；将 `context_condensed` 记为待确认压缩，仅当下一单步 `input_tokens` 相对压缩前同时满足 **下降 `>=15%` AND `>=15K`** 才递增 `effective_compaction_count`（并同步更新 `test_live_efficiency_and_handoff.py:509-516, 1512-1527, 1734-1743` 断言，跨轮或双路事件到期自动清零待确认锁存）；<br>(3) **Cursor**：支持 `type == "usage" and subtype == "model_call"` 单步提取；对无 usage 的 `agent acp` 保持 `last_call_input_tokens = None` 并标 `metering_unavailable`，禁止用历史跨轮累计做除法估算；<br>(4) **Codex / Claude / Antigravity**：Codex 兼容 `event_msg.payload.type == "token_count"` 与新版 `contextCompaction` item；Claude `compact_boundary` 与 Codex 压缩事件统一落盘轻量 `STATUS` 供水合读取；Antigravity 过滤进行中的 `ACTIVE` 部分更新并计入 `cache_creation_tokens`；<br>(5) 收紧 `efficiency_tracker.py:1142` 的回退条件：仅在 **`tool_calls_total == 0`** 时才回退 `usage["input"]`，杜绝 1 工具调用 2× 虚高。 | 补齐 5 家 Provider 单测矩阵（含 Antigravity `TURN_COMPLETED` 非双倍回归、Cursor `session_timing_parser` 幂等重归一化、Cursor 30% 缓存命中、MASO 假压缩与真压缩 `AND` 判定、Codex `event_msg`/`contextCompaction`、1 工具调用不回退）。 |
| **P0-4** | **重构步级响应延迟与基线度量** | `backend/claude_hub/services/efficiency_tracker.py:587-596, 783-797, 974-1127`<br>`backend/claude_hub/services/agent_stream/providers/session.py:267, 512-530` | (1) **`THINKING_DELTA` 视为模型已开始响应**：在 `observe_event` 中收到 `THINKING_DELTA`、`TEXT_DELTA` 或 `TOOL_CALL_STARTED` 任一事件即停止首响等待计时（测量真实 **TTFT / 首响应等待**；MASO 直接优先采信 `post_llm_response` 原生 `ttft_ms`）；<br>(2) **按步骤归组 + 稳健统计量**：优先按 provider `message_id`/`step_id`（而非裸 `<150ms` 硬阈值，防止误伤极速缓存步或单测）合并同批并行工具调用；窗口内有 `>=3` 个有效样本时取**中位数（median）**，仅有 `1–2` 个样本的低工具轮次保留中位/单点观测但要求连续 2 轮超标或满足硬阈值才触发慢告警（既防离群值拉偏，也不致盲低工具慢会话）；<br>(3) **排除启动与等待污染**：`SessionCore` 在完成前缀构建与子进程就绪、真正发出用户消息后再开启首步计时；`observe_event` 处理 `APPROVAL_REQUIRED`（清除 `_llm_wait_started_at`）与 `APPROVAL_RESOLVED`（从 `_open_calls` 清理对应 `call_id`，修复 Codex 卡死）；水合路径同步忽略排队/重试/审批时段。 | 重放 `d8727d0c` Turn 2 `seq=604` 时，步级响应中位数稳定落在真实区间（`<8s`），不再被单次 `57.6s` 推理规划步显著拉偏至 `12s/步`，也不再因水合冻结为 `268s/步`。 |

#### P1：模型与缓存感知的分层告警模型升级

| 编号 | 改造项 | 涉及模块与精确位置 | 设计契约与修改要点 | 验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| **P1-1** | **引入模型上下文窗口、价格阶梯与缓存 TTL 注册表** | 新增 `backend/claude_hub/services/model_context_profiles.py`（`efficiency_tracker.py` 与 `api/tabs.py` 调用，保留 `profile=None` 向后兼容签名） | 定义 `ModelContextProfile(context_window, price_cliff_tokens, cache_ttl_seconds, auto_compact_approx_ratio)`：<br>- **Claude**：动态检测 `cache_creation.ephemeral_1h_input_tokens > 0` 自动切换 `ttl=3600s`（未见 1h 写标记时回退保守 `1200s`，避免对 1h 订阅用户 5 分钟误报）；4.6+/4.7/5.x 1M 窗口 `cliff=None`，老 4/4.5 型号 `cliff=200K`；<br>- **OpenAI / Codex**：优先采用 `model_context_window`（默认 `272K` / 部分 `sol` 型号 `500K`），`cliff=272K`，`ttl=600s`（GPT-5.6+ `1800s`）；<br>- **Gemini 2.5 / 3 / 4**（Antigravity / MASO 对应 endpoint）：`window=1M, cliff=200K`，保守冷化提醒 `1200s`；<br>- 未知模型回退保守默认（`window=200K, cliff=None, ttl=1200s`）。 | `evaluate_main_chat_banner(snap, profile=...)` 保持向后兼容，彻底告别 140K 一刀切。 |
| **P1-2** | **升级 `evaluate_main_chat_banner` 为四态分流判据** | `backend/claude_hub/services/efficiency_tracker.py:72-80, 466-488, 514-543, 1209-1284`<br>`frontend/src/features/chat/presentation/chatEfficiency.ts`<br>`frontend/src/features/chat/components/ChatEfficiencyBanner.vue` | 用精确分级替代单一 `context_heavy_slow`：<br>1. **`idle_cache_cold`（高危）**：`not turn_in_flight` 且 `idle_seconds >= profile.cache_ttl_seconds` 且 `tokens >= min(100K, 0.5 * effective_cap)`；文案标明冷启重算体积与缓存状态；<br>2. **`compaction_drift`（中/高危）**：**有效**压缩次数 `>= 2`（排除未降 token 的失败压缩）；<br>3. **`price_cliff_crossed`（中危 / 可选提示）**：单步上下文超过 `profile.price_cliff_tokens`（如 Gemini `>200K`、Codex `>272K`）且缓存命中仍健康（`>=85%`），明确告知「已跨过 200K 阶梯计价线（缓存命中 97% · 首响正常），若后续轮次较多建议适时开新窗省费」，**不再误报「响应变慢」**；<br>4. **`context_heavy_slow`（真慢告警）**：同时满足 `(tokens >= max(140K, 0.65 * min(window, cliff or window)))` **AND** `(median_ttft_ms >= 15s OR (median_ttft_ms >= 10s AND median_ttft_ms >= 2.0 * baseline_ttft_ms) OR cache_hit_ratio < 0.60)`；<br>5. `EfficiencySnapshot.to_dict()` 新增序列化 **`last_activity_wall_at`** 与 **`cache_ttl_seconds`** 供前端使用；胶囊徽章升级展示缓存命中（如 `311K · 97% 缓存 · 4s 首响`），并同步更新 `frontend/tests/chatEfficiencyBanner.test.mjs:66-88`。 | `d8727d0c` Turn 2（311K、97.2% 缓存、中位首响正常）展示准确的「越过 200K 阶梯价」温和提示而非「响应变慢」高危误报；真慢或缓存失效率高时准确报警。 |
| **P1-3** | **修复前端空闲刷新与分级关闭** | `frontend/src/features/chat/components/ChatEfficiencyBanner.vue:80-171`<br>`frontend/src/features/chat/presentation/chatEfficiency.ts:56-88` | (1) 去除 `chatEfficiency.ts:79` 硬编码的 `20 * 60`，改用后端返回的 `cache_ttl_seconds` 与 `last_activity_wall_at`，仅在 `props.active && !props.turnInFlight && tokens >= 80K` 时安排单次定时触发（到期后再 fetch，零无谓轮询）；<br>(2) 将单值 `dismissedTurnKey: string | null` 改为按 `(tabId, turnCount)` 作用域管理的 **`Set<string>`**（成员为 `${reason}:${severity}`），既防止关掉低级提示后吞掉后续高危 `idle_cache_cold`，也防止同一轮内 `reason` 切回后重复弹窗。 | 聚焦停留超过真实 TTL 后自动出现冷缓存条；关闭 `warning` 后仍能收到后续 `high` 提醒，同轮不重复打扰。 |

#### P2：Harness 协同控流与无损接力体系

| 编号 | 改造项 | 涉及模块与精确位置 | 设计契约与修改要点 | 验收标准 |
| :--- | :--- | :--- | :--- | :--- |
| **P2-1** | **消除 Hub 侧冗余重复注入（保持 Goal 协议安全）** | `backend/claude_hub/services/agent_stream/maso_http.py:641-654`<br>`backend/claude_hub/services/goal_run/prompts.py:14-266`<br>`backend/claude_hub/services/agent_stream/providers/guidance.py` | (1) MASO Tab-ID Header（`184 B`）仅在首轮注入（随 `_hub_runtime_guidance_injected` 锁存），修复 Dot 每轮重复问题；<br>(2) Goal 续跑将 `~2.9–3.9 KB` 详细规则拆分为「首轮完整协议 + 后续轮次紧凑增量指令（`~400–600 B`）」，但**必须保留显式的 `<goal-checkpoint>` / `<goal-status>` 输出格式触发句**，并同步调整 `<claude_hub_instructions>` 与 `goal_run/prompts.py:60-61` 措辞，确保即使 `antigravity`/`cursor` 发生静默压缩也不会丢失 Goal 状态包。 | Dot MASO 单轮冗余降为 0；20 轮 Goal 累计节省 `~12K–16K` 重复输入且 Goal 状态包解析率不降级。 |
| **P2-2** | **Antigravity 原生压缩可配与大读控流引导** | `backend/claude_hub/services/agent_stream/providers/antigravity.py`<br>`backend/claude_hub/services/agent_stream/providers/guidance.py` | (1) 在完成 **P0-3**（补齐 `agy` 压缩可见性与水位回落校验）之后，在 Hub 设置或环境预设中支持透传 `AGY_CLI_AUTO_COMPACT_OVERRIDE`（如可选 `200K` 或 `300K`，避免 `agy` 默认 0 压缩一路涨到 500K+）；<br>(2) 针对 `antigravity` 实测中 `read_file` 占 `56%–72%` 且单次 30–40 KB 的特点，扩展 `LiveEfficiencyTracker` 对连续整文件大段读取的观测（支持 steer 的 Provider 发出分段读取/先 `rg` 定位软提示；不支持 steer 的 `antigravity` 在 UI 详情浮层展示主要占用来源）。 | 可配置防止 `agy` 长会话无节制越过 200K/300K，且压缩状态对 Hub 完全可见；大文件连续读取可观测。 |
| **P2-3** | **明确「原地原生压缩」与「开新窗接力」的分层协作规范** | `backend/claude_hub/services/context_handoff.py`<br>`docs/AGENT_WORKFLOW.md` | 固化决策树并在 UI 提示条副标题中清晰引导：<br>- **仍处热缓存且未跨任务边界、有效压缩 `<2` 次**：继续原地工作，依赖 Provider 原生源头控流与首次自动压缩（保住 `95%+` 缓存命中）；<br>- **已空闲过期（冷缓存）、连续 `>=2` 次有效压缩、越过 `200K/272K` 阶梯且后续仍有长任务、或切换新需求**：点击「开新窗接力」，通过 `<0.2s` 零 LLM 交接草稿 + `claude-hub tab history <id> --turn/--search` 按需回查，立刻回到 `<20K` 干净窗口。 | 用户与 Agent 在不同阶段有统一、可量化的切换标准，避免过早重开浪费缓存或过晚重开引发成本与质量滑坡。 |

---

### 3.3 推荐实施顺序与回归验证计划

1. **第一批次（计量与水合修复 · P0-1 + P0-2 + P0-3 + P0-4）**：
   - 落地 `stream_kind` 索引水合投影、单步水位与 TTFT 落盘、安全版 `normalize_provider_usage`（无 Antigravity 2× / Cursor 重归一化回退）与中位 TTFT 延迟口径；
   - 使用本机只读抽样（`d8727d0c`、`c1855fff`、`25c453c8`、`0bbf9bfd`、`e6299cac`、`63c1616f` 脱敏 fixture）补充单元测试至 `backend/tests/test_live_efficiency_and_handoff.py`；
   - 运行 `./scripts/verify.sh backend-types` 全绿后合入。
2. **第二批次（告警策略升级 · P1-1 + P1-2 + P1-3）**：
   - 上线 `ModelContextProfile` 注册表、四态提示条（含 200K/272K 阶梯价提示与缓存命中率胶囊）及前端空闲定时器/分级 `Set` 关闭；
   - 同步更新 `frontend/tests/chatEfficiencyBanner.test.mjs` 并跑通 `./scripts/verify.sh all`。
3. **第三批次（协同控流 · P2-1 + P2-2 + P2-3）**：
   - 修复 MASO Dot 重复 header、安全精简 Goal 续跑样板、在 `agy` 压缩可见性就绪后开放 `AGY_CLI_AUTO_COMPACT_OVERRIDE` 选项，并接入每周固定注入 token 预算与告警误报率巡检。

---

## 附录：多 Agent 独立交叉复核记录

本文档初稿完成后，派出 2 名独立只读复核子 Agent 对全文开展对抗式核验，所有发现缺陷均已在终稿修正：

1. **复核子 Agent `V1`（`sa-d2d9f33e9e14`，本机实测数字、源码行号与定量数学核验）**：
   - 复核通过全部 45+ 处核心源码引用、`d8727d0c` 实时与水合精确重放、20 步对比表全部 12 个单元格以及 6 份原始轨迹剖析；
   - 检出并促成修正 11 项细节偏差：将主窗口总体统计口径从 `not parent_tab_id` + 裸 `visible=1` 升级为严格剔除 `subagent_id` 的真实主窗口 + 生产 `ConversationHistoryIndex.conversation_tail_page`（`1,679` 主窗口 / `628` 触发 / `564` 放大 `>=2×` / `244` 超过 1M）；修正 `25c453c8`/`77b8e39d`/`b29572a5`/`58f993a5` 主线程工具步数与生产切片值；修正 `c1855fff` 第 4 次压缩耗时 `139.3s`；修正 `63c1616f` 剔除 `api-request-blob` 遥测并还原 `401.6 KB` 图片（总 `1,650.8 KB`）；修正 MASO Tab-ID Header 为 `184 B`、Goal 纯静态样板为 `2,935 B / 3,938 B`；修正第 3.1 节 `200K` 阶梯测算（`964K` vs 重置含首步冷启 `~188K–194K`，节省 `~80%`）与执行摘要倍率对齐 `6.36×–7.73×`。
2. **复核子 Agent `V2`（`sa-e5d5f50aa840`，外部 CLI 机制与 P0/P1/P2 架构红队核验）**：
   - 复核通过 Claude Code `v2.1.304`、Codex `v0.177.4`、MASO `v0.9.3`、Antigravity `v1.6.0`、Cursor `2026.11.11` 的核心二进制机制，且确认 0 凭据泄露、完整覆盖验收标准；
   - 拦截并促成修正 1 项阻塞级架构设计缺陷（P0-3 原宽泛 `source != "codex"` 规则会导致 `antigravity_events.py:1199-1200` 出现 2× 重复计入以及 `session_timing_parser.py:601` 重归一化双计），以及 P0-1 SQLite 索引/19.7 MB 解压性能、P0-1/P0-4 实时与水合 TTFT 一致性、P0-2 0 工具轮次陈旧值竞态、P0-3 MASO `AND` 判定与既有单测迁移、P1 Claude 1h TTL 与前端 `Set` 关闭、P2 Goal 协议触发句保护；同时通过实测纠正了 `agy` `run_command` 截断上限（实为 `~10 KB` / `9,892 B` 预览而非 `8,192 B`）、反编译证伪了 MASO `v0.9.3` `Bug 7a`、补充了 Codex 3 个 `500K` 型号与 Cursor `connect-pool-worker.js` 引用，并打磨了平实工程措辞。
