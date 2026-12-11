"""Playbook construction and active-first ranking for the forensic efficiency report.

The playbook chain is a long, mostly declarative set of threshold checks. It lives in its own
module so :mod:`session_timing_forensics` stays under the repository line ceiling and the
detector maths there is readable on its own. Inputs are passed explicitly through
:class:`PlaybookInputs`; nothing here mutates analyzer state except the ranking fields on the
returned playbooks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..models.schema_domains import session_timing as _st
from .session_timing_detectors import (
    _CONTEXT_RERUN_TOKENS,
    _CONTEXT_TOKENS_WARN,
    _FIRST_TURN_CHARS_HIGH,
    _FIRST_TURN_CHARS_WARN,
    _FIRST_TURN_UNCACHED_PER_STEP_WARN,
    MASO_EXEC_ROUND_TRIP_MS,
    _Activity,
    _sort_key_for_playbook,
)
from .session_timing_diagnosis import format_duration_ms


@dataclass
class PlaybookInputs:
    """Everything the playbook chain reads, captured from one analysis pass."""

    cancel_turns: List[_st.CancelAutopsyTurnRecord] = field(default_factory=list)
    condense_events: int = 0
    context_bloat_turns: int = 0
    context_pressure: List[_st.ContextPressureRecord] = field(default_factory=list)
    deliv_err: Optional[Dict[str, Any]] = None
    drop_err: Optional[Dict[str, Any]] = None
    env_err_cnt: int = 0
    env_err_ms: int = 0
    exec_payload_err_cnt: int = 0
    exec_payload_examples: List[Any] = field(default_factory=list)
    exec_polling: List[_st.ExecPollingRecord] = field(default_factory=list)
    fail_clusters: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    first_turn_injection: List[_st.FirstTurnInjectionRecord] = field(default_factory=list)
    first_turn_max: int = 0
    first_turn_p90: int = 0
    interrupted_count: int = 0
    interrupted_sunk_ms: int = 0
    interrupted_turns: List[_st.InterruptedTurnRecord] = field(default_factory=list)
    liveness_count: int = 0
    long_tasks: List[Dict[str, Any]] = field(default_factory=list)
    maso_exec_calls: int = 0
    maso_exec_patterns: List[_st.MasoExecPatternRecord] = field(default_factory=list)
    maso_exec_polling_calls: int = 0
    maso_exec_polling_ms: int = 0
    maso_exec_single_call_steps: int = 0
    maso_exec_unbatched_inner: int = 0
    maso_js_cnt: int = 0
    noncompleted_sunk_ms: int = 0
    path_cl: Optional[Dict[str, Any]] = None
    poll_calls: int = 0
    poll_ms: int = 0
    py_cl: Optional[Dict[str, Any]] = None
    queue_stall_count: int = 0
    queue_stall_ms: int = 0
    # Head-of-line exposure capped at 1h per envelope; see _QUEUE_ACTIONABLE_CAP_MS.
    queue_actionable_ms: int = 0
    queue_stalls: List[_st.QueueStallRecord] = field(default_factory=list)
    queue_waiting_count: int = 0
    queue_waiting_ms: int = 0
    rel_cnt: int = 0
    retry_stall_ms: int = 0
    retry_stalls: List[_st.TurnRetryStallRecord] = field(default_factory=list)
    search_timeout_cnt: int = 0
    serial_by_provider: Dict[str, Dict[str, int]] = field(default_factory=dict)
    serial_turns: List[_st.SerialChainTurnRecord] = field(default_factory=list)
    serial_code_mode_steps: int = 0
    serial_single_steps_total: int = 0
    serial_inter_wait_total: int = 0
    serial_residual_steps: int = 0
    serial_residual_wait_ms: int = 0
    slow_calls: List[_st.SlowCommandRecord] = field(default_factory=list)
    st_cl: Optional[Dict[str, Any]] = None
    task_sunk_ms: int = 0
    turn_retry_stall_by_provider: Dict[str, int] = field(default_factory=dict)


def build_playbooks(inp: PlaybookInputs) -> List[_st.ActionablePlaybookItem]:
    """Turn detected evidence into actionable, evidence-backed playbooks."""
    # Local aliases keep the threshold maths below readable; every name is an input field.
    cancel_turns = inp.cancel_turns
    condense_events = inp.condense_events
    context_bloat_turns = inp.context_bloat_turns
    context_pressure = inp.context_pressure
    deliv_err = inp.deliv_err
    drop_err = inp.drop_err
    env_err_cnt = inp.env_err_cnt
    env_err_ms = inp.env_err_ms
    exec_payload_err_cnt = inp.exec_payload_err_cnt
    exec_payload_examples = inp.exec_payload_examples
    exec_polling = inp.exec_polling
    fail_clusters = inp.fail_clusters
    first_turn_injection = inp.first_turn_injection
    first_turn_max = inp.first_turn_max
    first_turn_p90 = inp.first_turn_p90
    interrupted_count = inp.interrupted_count
    interrupted_sunk_ms = inp.interrupted_sunk_ms
    interrupted_turns = inp.interrupted_turns
    liveness_count = inp.liveness_count
    long_tasks = inp.long_tasks
    maso_exec_calls = inp.maso_exec_calls
    maso_exec_patterns = inp.maso_exec_patterns
    maso_exec_polling_calls = inp.maso_exec_polling_calls
    maso_exec_polling_ms = inp.maso_exec_polling_ms
    maso_exec_single_call_steps = inp.maso_exec_single_call_steps
    maso_exec_unbatched_inner = inp.maso_exec_unbatched_inner
    maso_js_cnt = inp.maso_js_cnt
    noncompleted_sunk_ms = inp.noncompleted_sunk_ms
    path_cl = inp.path_cl
    poll_calls = inp.poll_calls
    poll_ms = inp.poll_ms
    py_cl = inp.py_cl
    queue_stall_count = inp.queue_stall_count
    queue_stall_ms = inp.queue_stall_ms
    queue_actionable_ms = inp.queue_actionable_ms or queue_stall_ms
    queue_stalls = inp.queue_stalls
    queue_waiting_count = inp.queue_waiting_count
    queue_waiting_ms = inp.queue_waiting_ms
    rel_cnt = inp.rel_cnt
    retry_stall_ms = inp.retry_stall_ms
    retry_stalls = inp.retry_stalls
    search_timeout_cnt = inp.search_timeout_cnt
    serial_by_provider = inp.serial_by_provider
    serial_turns = inp.serial_turns
    serial_code_mode_steps = inp.serial_code_mode_steps
    serial_single_steps_total = inp.serial_single_steps_total
    serial_inter_wait_total = inp.serial_inter_wait_total
    serial_residual_steps = inp.serial_residual_steps
    serial_residual_wait_ms = inp.serial_residual_wait_ms
    slow_calls = inp.slow_calls
    st_cl = inp.st_cl
    task_sunk_ms = inp.task_sunk_ms

    turn_retry_stall_by_provider = inp.turn_retry_stall_by_provider

    playbooks: List[_st.ActionablePlaybookItem] = []

    if serial_residual_wait_ms >= 300000:
        # MASO single-call `exec` steps are the same LLM round-trips the Code Mode playbook prices,
        # so this entry is fed only the residual (non-Code-Mode) steps and their share of the
        # inter-step wait. Pricing the full chain here double-booked that saving and let a
        # pure-Code-Mode window emit a 0-hit entry at the top of the ranking.
        prov_summary = ", ".join(
            f"{p}: {v['single_steps']}单步 ({v['inter_step_wait_ms'] / 3600000:.1f}h)"
            for p, v in sorted(
                serial_by_provider.items(), key=lambda kv: -kv[1]["inter_step_wait_ms"]
            )
        )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="batch-serial-tool-steps",
                priority="high" if serial_residual_wait_ms >= 3600000 else "medium",
                category="Prompt 与 Skill 约束",
                title="合并串行单工具调用，压减 LLM 往返等待次数",
                impact_ms=serial_residual_wait_ms,
                estimated_save_ms=int(serial_residual_wait_ms * 0.35),
                occurrence_count=serial_residual_steps,
                why=(
                    f"窗口内共有 {len(serial_turns)} 轮出现连续单工具串行（累计 "
                    f"{serial_single_steps_total} 步，其中 {serial_code_mode_steps} 步是 MASO "
                    f"单调用 exec，已计入 Code Mode 单调用条目），非 Code Mode 的 "
                    f"{serial_residual_steps} 步消耗步间等待 "
                    f"{format_duration_ms(serial_residual_wait_ms)}（{prov_summary}）。"
                ),
                concrete_fix=(
                    "1) 在高频仓库 AGENTS.md / Cursor Rules / Skill 中约束：探索期并行发起独立 Read/Grep，"
                    "多个只读检查或构建+测试合并为单条脚本一次执行。\n"
                    "2) MASO Code Mode 下在单次 exec 中用 Promise.all 并行读文件并顺序执行验证。"
                ),
                verification=(
                    f"当前基线：{len(serial_turns)} 轮串行链 / 非 Code Mode "
                    f"{serial_residual_steps} 单步（另有 {serial_code_mode_steps} 步 Code Mode "
                    "单调用）；目标：Tools/LLM Step >= 1.8，步间等待下降 >= 30%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=(
                            f"{x.residual_steps}/{x.total_steps} 非 Code Mode 单步 · "
                            f"步间等 {format_duration_ms(x.residual_wait_ms)}"
                        ),
                        snippet="高频串行工具: "
                        + ", ".join(f"{t.tool}×{t.count}" for t in x.top_tools),
                    )
                    for x in serial_turns[:6]
                ],
            )
        )

    if poll_ms >= 300000:
        poll_samples = [x for x in slow_calls if x.category == "polling / sleep / wait"][:6]
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="replace-sync-polling-with-async",
                priority="high" if poll_ms >= 1800000 else "medium",
                category="编排模式改造",
                title="用后台异步/定时唤醒替代同步 sleep / while / wait 阻塞轮询",
                impact_ms=poll_ms,
                estimated_save_ms=int(poll_ms * 0.70),
                occurrence_count=poll_calls,
                why=(
                    f"共 {poll_calls} 次同步命令耗在 sleep/while 轮询或长 wait 上，"
                    f"累计阻塞 {format_duration_ms(poll_ms)}。"
                ),
                concrete_fix=(
                    "1) 远程任务/评测/镜像轮询：改用 "
                    '`claude-hub schedule create --kind chat_turn --tab-id "$CLAUDE_HUB_TAB_ID" --delay 5m`。\n'
                    "2) 等待子 Agent：改用 `claude-hub agent run --background`，完成后由 Hub 自动回调唤醒。"
                ),
                verification=(
                    f"当前基线：{poll_calls} 次同步轮询 / {format_duration_ms(poll_ms)}；"
                    "目标：同步轮询耗时下降 >= 70%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{format_duration_ms(x.duration_ms)} ({x.tool})",
                        snippet=x.cmd,
                    )
                    for x in poll_samples
                ],
            )
        )

    if task_sunk_ms >= 600000 or len(long_tasks) >= 3:
        task_ev: List[_st.ForensicEvidenceItem] = []
        for c in [x for x in cancel_turns if "Subagent Task" in x.bucket][:4]:
            task_ev.append(
                _st.ForensicEvidenceItem(
                    tab_id=c.tab_id,
                    session_title=c.session_title,
                    provider=c.provider,
                    turn_id=c.turn_id,
                    metric=f"{format_duration_ms(c.sunk_ms)} ({c.status})",
                    snippet=c.detail,
                )
            )
        for lt in long_tasks[:3]:
            if len(task_ev) < 6:
                task_ev.append(
                    _st.ForensicEvidenceItem(
                        tab_id=str(lt["tab_id"]),
                        session_title=str(lt["session_title"]),
                        provider=str(lt["provider"]),
                        turn_id=str(lt["turn_id"]),
                        metric=(
                            f"{format_duration_ms(int(lt['duration_ms']))} "
                            f"{'FAIL' if lt['failed'] else 'OK'}"
                        ),
                        snippet=str(lt["error"] or lt["cmd"])[:160],
                    )
                )
        eff_task_ms = task_sunk_ms or sum(int(x["duration_ms"]) for x in long_tasks)
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="split-monolithic-subagent-tasks",
                priority="high" if task_sunk_ms >= 3600000 else "medium",
                category="编排模式改造",
                title="拆分超长单体 Cursor Task，改用可落盘的 Hub 后台子任务",
                impact_ms=eff_task_ms,
                estimated_save_ms=int(eff_task_ms * 0.65),
                occurrence_count=len(long_tasks)
                + sum(1 for c in cancel_turns if "Subagent Task" in c.bucket),
                why=(
                    f"超长同步 Subagent Task 沉没 {format_duration_ms(eff_task_ms)}，"
                    "易因 HTTP/2 keepalive 超时或 resource_exhausted 导致整段工作归零。"
                ),
                concrete_fix=(
                    "1) 预计 >15m 的子任务改用 `claude-hub agent run --background` 或 `task run`。\n"
                    "2) 要求阶段产物/结论先落盘到工作目录，支持断点续跑。"
                ),
                verification=(
                    f"当前基线：Task 中断/失败沉没 {format_duration_ms(task_sunk_ms)}；"
                    "目标：消除 >30m 单体 Task 断连归零。"
                ),
                evidence=task_ev,
            )
        )

    provider_fail_ms = sum(x.sunk_ms for x in cancel_turns if "Provider 报错" in x.bucket)
    if rel_cnt >= 5 or provider_fail_ms >= 900000:
        rel_evs: List[_st.ForensicEvidenceItem] = []
        for ex in (
            (deliv_err["examples"][:3] if deliv_err else [])
            + (drop_err["examples"][:3] if drop_err else [])
        )[:5]:
            rel_evs.append(
                _st.ForensicEvidenceItem(
                    tab_id=str(ex.get("tab_id", "")),
                    session_title=str(ex.get("session_title", "")),
                    provider=str(ex.get("provider", "unknown")),
                    turn_id=str(ex.get("turn_id", "")),
                    metric=str(ex.get("provider", "unknown")),
                    snippet=str(ex.get("error", "")),
                )
            )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="harden-provider-delivery-and-watchdog",
                priority="high" if (rel_cnt >= 20 or provider_fail_ms >= 3600000) else "medium",
                category="Hub 与 Provider 稳定性",
                title="排查 Hub→MASO 投递失败与静默中断，补齐透传错误原因、退避重试与告警",
                impact_ms=provider_fail_ms,
                estimated_save_ms=int(provider_fail_ms * 0.60),
                occurrence_count=rel_cnt,
                why=(
                    f"共捕获 {rel_cnt} 次投递/Runtime 中断事件，Provider 报错导致沉没 "
                    f"{format_duration_ms(provider_fail_ms)}；且 runtime/input.py 当前吞掉了底层异常类型。"
                ),
                concrete_fix=(
                    "1) 在 `runtime/input.py` 投递失败 ERROR 事件中透传脱敏后的 `error_class` / `error_detail`。\n"
                    "2) 在 `maso_http.py` 针对幂等 GET/health 探针与可安全重试的瞬态连接错增加有界退避重试；"
                    "对连续失败的 scheduled/Dot wake 触发早退与告警。"
                ),
                verification=(
                    f"当前基线：{rel_cnt} 次投递/中断错，沉没 {format_duration_ms(provider_fail_ms)}；"
                    "目标：投递失败率与静默沉没减半。"
                ),
                evidence=rel_evs,
            )
        )

    if search_timeout_cnt >= 3 and st_cl is not None:
        st_ms = int(st_cl["total_ms"])
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="add-rgignore-cursorignore",
                priority="high" if search_timeout_cnt >= 10 else "medium",
                category="环境与忽略配置",
                title="配置 .cursorignore / .rgignore 屏蔽 outputs 与大产物目录，根治 25s 搜索超时",
                impact_ms=st_ms,
                estimated_save_ms=int(st_ms * 0.95),
                occurrence_count=search_timeout_cnt,
                why=(
                    f"Glob/Grep 触发 {search_timeout_cnt} 次 25s 硬超时（直接浪费 "
                    f"{format_duration_ms(st_ms)}），源于跨 HDFS 符号链接与 outputs/ 大目录扫描。"
                ),
                concrete_fix=(
                    "在工作区根目录配置 `.rgignore` 与 `.cursorignore` 屏蔽 `outputs/`、`artifacts/`、"
                    "`build/`、`.venv/`、HDFS 符号链接及 `*.pt/*.bin/*.cubin/*.log/*.jsonl`。"
                ),
                verification=f"当前基线：{search_timeout_cnt} 次 25s 超时；目标：0 次。",
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric=f"{format_duration_ms(ex.duration_ms)} ({ex.tool})",
                        snippet=f"target={ex.cmd} -> {ex.error}",
                    )
                    for ex in st_cl["examples"][:6]
                ],
            )
        )

    if env_err_cnt >= 15:
        env_exs = (
            (py_cl["examples"][:3] if py_cl else []) + (path_cl["examples"][:3] if path_cl else [])
        )[:6]
        env_total_ms = env_err_ms + env_err_cnt * 10000
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="preflight-venv-and-cwd",
                priority="medium",
                category="环境与忽略配置",
                title="固化仓库 Python 解释器路径与工作目录检查，减少盲试脚本报错",
                impact_ms=env_total_ms,
                estimated_save_ms=int(env_total_ms * 0.55),
                occurrence_count=env_err_cnt,
                why=(
                    f"累计 {env_err_cnt} 次调用因 Python 缺模块/Traceback 或错误 cwd/路径失败，"
                    f"直接耗时 {format_duration_ms(env_err_ms)} 并引发修复重试。"
                ),
                concrete_fix=(
                    "在项目 AGENTS.md 顶部固化 `.venv/bin/python` 路径与仓库根目录检查，"
                    "复杂数据脚本先打印输入 schema 再写处理逻辑。"
                ),
                verification=f"当前基线：{env_err_cnt} 次环境/路径错；目标下降 >= 50%。",
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric=f"{format_duration_ms(ex.duration_ms)} ({ex.provider}/{ex.tool})",
                        snippet=f"{ex.error} | cmd={ex.cmd[:90]}",
                    )
                    for ex in env_exs
                ],
            )
        )

    if exec_payload_err_cnt >= 5:
        est_js_ms = exec_payload_err_cnt * 15000 + sum(
            int(fail_clusters[cid]["total_ms"])
            for cid in ("maso_js_syntax", "maso_exec_data_schema", "maso_exec_embedded_python")
            if cid in fail_clusters
        )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="fix-maso-exec-data-payloads",
                priority="medium",
                category="Prompt 与 Skill 约束",
                title="MASO Code Mode 含反引号/多行文本一律走 data 数组，消除 JS 语法重试",
                impact_ms=est_js_ms,
                estimated_save_ms=int(est_js_ms * 0.90),
                occurrence_count=exec_payload_err_cnt,
                why=(
                    f"MASO `exec` 出现 {exec_payload_err_cnt} 次载荷类报错（JS SyntaxError "
                    f"{maso_js_cnt} 次、data 数组 schema 漂移、内嵌 python -c 引号错误），"
                    f"每次迫使模型多走 1 轮 LLM 往返（估算浪费 ~{format_duration_ms(est_js_ms)}）。"
                ),
                concrete_fix=(
                    "在 MASO 系统指令与高频 Skill 中强制：含反引号/多行脚本的文本一律放入 "
                    "`exec({code, data: [{key, value}]})` 并通过 `DATA[key]` 引用；"
                    "混用 `{name, content}` 会报 each data entry must have a non-empty string "
                    "key and string value。"
                ),
                verification=(
                    f"当前基线：{exec_payload_err_cnt} 次 exec 载荷报错（其中 JS SyntaxError "
                    f"{maso_js_cnt} 次）；目标：< 5 次/7d。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=ex.tab_id,
                        session_title=ex.session_title,
                        provider=ex.provider,
                        turn_id=ex.turn_id,
                        metric="SyntaxError (+1 LLM step)",
                        snippet=f"{ex.error} | {ex.cmd[:90]}",
                    )
                    for ex in exec_payload_examples
                ],
            )
        )

    # ---- New detectors: MASO Code Mode internals, sunk interrupted turns, retry stalls,
    # ---- inbox head-of-line blocking, first-turn injection and context pressure.
    if maso_exec_single_call_steps >= 20:
        exec_step_ms = int(maso_exec_single_call_steps * MASO_EXEC_ROUND_TRIP_MS)
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="batch-maso-exec-single-calls",
                priority="high" if maso_exec_single_call_steps >= 200 else "medium",
                category="编排模式改造",
                title="MASO Code Mode：把多次单调用 exec 合并为一次 Promise.all 批量 exec",
                impact_ms=exec_step_ms,
                estimated_save_ms=int(exec_step_ms * 0.45),
                occurrence_count=maso_exec_single_call_steps,
                why=(
                    f"窗口内 {maso_exec_calls} 次 MASO `exec` 中，有 {maso_exec_single_call_steps} 次只调用"
                    f" 1 个内部工具且未使用 Promise.all，等于每个工具都单独占用一轮 LLM 往返；"
                    f"另有 {maso_exec_unbatched_inner} 个内部调用虽然写在同一个 exec 里却顺序串联执行。"
                    f"按每轮 {MASO_EXEC_ROUND_TRIP_MS // 1000}s 估算，可省约 {format_duration_ms(int(exec_step_ms * 0.45))}。"
                ),
                concrete_fix=(
                    "1) 同一轮内 >= 2 个互不依赖的工具调用，改为 "
                    "`const [a, b] = await Promise.all([tools.a(...), tools.b(...)]);`。\n"
                    "2) 独立读文件/独立 grep 一律并行；仅在有数据依赖时才保留顺序 await。\n"
                    "3) 在 Skill 与系统指令中写明：单调用 exec 视为一次往返，应避免。"
                ),
                verification=(
                    f"当前基线：单调用 exec {maso_exec_single_call_steps} 次、顺序内部调用 "
                    f"{maso_exec_unbatched_inner} 个；目标：单调用 exec 占比下降 >= 45%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=(
                            f"{x.single_call_exec}/{x.exec_calls} single-call exec, "
                            f"{x.serial_inner_calls} serial inner"
                        ),
                        snippet=x.sample,
                    )
                    for x in sorted(maso_exec_patterns, key=lambda r: -r.single_call_exec)[:5]
                ],
            )
        )

    if maso_exec_polling_ms >= 60000 or maso_exec_polling_calls >= 5:
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="replace-maso-exec-polling",
                priority="high" if maso_exec_polling_ms >= 1800000 else "medium",
                category="编排模式改造",
                title="MASO exec 内部禁止 sleep/while 轮询，改用 Hub schedule 唤醒",
                impact_ms=maso_exec_polling_ms,
                estimated_save_ms=int(maso_exec_polling_ms * 0.85),
                occurrence_count=maso_exec_polling_calls,
                why=(
                    f"{maso_exec_polling_calls} 次 `exec` / `wait` 在脚本内部用 sleep、setTimeout 或 "
                    f"while 轮询阻塞，累计 {format_duration_ms(maso_exec_polling_ms)}。"
                ),
                concrete_fix=(
                    "在 `exec` 中只发起任务并立即返回句柄；等待改用 "
                    '`claude-hub schedule create --kind chat_turn --tab-id "$CLAUDE_HUB_TAB_ID" --delay 5m`。'
                ),
                verification=(
                    f"当前基线：exec 内轮询 {maso_exec_polling_calls} 次 / "
                    f"{format_duration_ms(maso_exec_polling_ms)}；目标：下降 >= 85%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{format_duration_ms(x.duration_ms)} ({x.pattern})",
                        snippet=x.cmd,
                    )
                    for x in exec_polling[:5]
                ],
            )
        )

    if interrupted_count >= 3 or interrupted_sunk_ms >= 1800000:
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="recover-interrupted-turns",
                priority="high" if interrupted_sunk_ms >= 3600000 else "medium",
                category="Hub 与 Provider 稳定性",
                title="补上被中断 Turn 的自动接管与沉没耗时可见性（跨 Provider）",
                impact_ms=interrupted_sunk_ms,
                estimated_save_ms=int(interrupted_sunk_ms * 0.50),
                occurrence_count=interrupted_count,
                why=(
                    f"因 Provider runtime 消失、流静默、投递失败或限流而中断且未正常闭合的 Turn 共 "
                    f"{interrupted_count} 个，沉没 {format_duration_ms(interrupted_sunk_ms)}；"
                    f"另有 {format_duration_ms(max(0, noncompleted_sunk_ms - interrupted_sunk_ms))}"
                    f" 属于其他未完成 / 人工取消的 Turn。"
                ),
                concrete_fix=(
                    "1) 中断后自动续跑：由 Hub 记录 `interrupted_turn_id` 并按 `restart_id` 恢复上下文。\n"
                    "2) 对 `runtime was no longer available` / `went silent` 增加 1 次自动重投。\n"
                    "3) 面板把中断沉没耗时单列，避免被已完成 Turn 的平均值掩盖。"
                ),
                verification=(
                    f"当前基线：中断 Turn {interrupted_count} 个 / "
                    f"{format_duration_ms(interrupted_sunk_ms)}；目标：自动恢复率 >= 50%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{format_duration_ms(x.sunk_ms)} ({x.status})",
                        snippet=(x.cause or "")[:160],
                    )
                    for x in interrupted_turns[:5]
                ],
            )
        )

    if retry_stall_ms >= 300000:
        retry_prov = ", ".join(
            f"{p}: {format_duration_ms(v)}"
            for p, v in sorted(turn_retry_stall_by_provider.items(), key=lambda kv: -kv[1])
        )
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="surface-provider-retry-stalls",
                priority="high" if retry_stall_ms >= 3600000 else "medium",
                category="Hub 与 Provider 稳定性",
                title="把 Provider 自动重试的静默等待显式化并加退避上限",
                impact_ms=retry_stall_ms,
                estimated_save_ms=int(retry_stall_ms * 0.30),
                occurrence_count=len(retry_stalls),
                why=(
                    f"Turn 内出现 `retrying` 状态的自動重试累计静默 {format_duration_ms(retry_stall_ms)}"
                    f"（{retry_prov}），期间界面无进度、用户无法判断是否卡死。"
                ),
                concrete_fix=(
                    "1) 重试超过 3 次或累计 > 2m 时在会话内显示明确的等待原因与预计时间。\n"
                    "2) 指数退避并设置总上限，超限后转为可恢复错误交给 Hub 重投。"
                ),
                verification=(
                    f"当前基线：重试静默 {format_duration_ms(retry_stall_ms)}；目标：单 Turn 重试 < 2m。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{format_duration_ms(x.stall_ms)} / {x.retries} retries",
                        snippet=x.last_text,
                    )
                    for x in retry_stalls[:5]
                ],
            )
        )

    if queue_stall_count or queue_waiting_count or liveness_count:
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="unblock-inbox-head-of-line",
                priority=("high" if queue_stall_ms >= 600000 or liveness_count >= 3 else "medium"),
                category="Hub 与 Provider 稳定性",
                title="清理收件箱队头阻塞：无人认领的 uncertain 消息需要自动对账",
                # Fence age beyond a day is a stale record to release, not latency to recover.
                impact_ms=queue_actionable_ms,
                estimated_save_ms=int(queue_actionable_ms * 0.80),
                occurrence_count=queue_stall_count + queue_waiting_count + liveness_count,
                why=(
                    f"收件箱有 {queue_stall_count} 条 `uncertain` 消息无人认领，挡住后续投递 "
                    f"{format_duration_ms(queue_stall_ms)}；另有 {queue_waiting_count} 条 `waiting`"
                    f" 消息（多为目标会话已归档/正忙）累计等待 {format_duration_ms(queue_waiting_ms)}；"
                    f"（单条按上限 1h 计入可回收时长，更久的视为待人工释放的陈旧拦截）；"
                    f"窗口内还出现 {liveness_count} 次 `liveness_attention` 停摆告警"
                    "（`hub_events.kind=task_stalled`，该事件没有时长字段，只能计次不能计时）。"
                ),
                concrete_fix=(
                    "1) 对 `uncertain` 消息增加自动回执核对（查询 provider 是否已收到同 `call_id`）。\n"
                    "2) `waiting_reason` 为目标 Chat 已归档时自动转移到活跃会话并通知发起者。\n"
                    "3) 队头 > 10m 自动告警，避免长时间无人认领。"
                ),
                verification=(
                    f"当前基线：uncertain 队头 {queue_stall_count} 条 / "
                    f"{format_duration_ms(queue_stall_ms)}，waiting {queue_waiting_count} 条，"
                    f"停摆告警 {liveness_count} 次；目标：uncertain 与停摆告警清零。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=str(x.waiting_reason or x.state),
                        provider="hub",
                        turn_id=x.state,
                        metric=format_duration_ms(x.stall_ms),
                        snippet=(x.detail or x.waiting_reason or "")[:160],
                    )
                    for x in queue_stalls[:5]
                ],
            )
        )

    if first_turn_injection:
        inj_chars = sum(x.prompt_chars for x in first_turn_injection)
        # ~4 chars/token at ~40 tokens/s; milliseconds, not seconds.
        inj_ms = int(inj_chars / 4 / 40 * 1000)
        # Human Chats carry no repeated prompt, so their fixed preamble is only visible as
        # uncached provider input on Turn 1. Uncached tokens are prefill work: at the documented
        # 1 token/ms estimate the token count is the wall-clock estimate in milliseconds.
        inj_tokens = sum(
            x.uncached_input_tokens
            for x in first_turn_injection
            if x.uncached_per_step >= _FIRST_TURN_UNCACHED_PER_STEP_WARN
        )
        inj_ms = max(inj_ms, int(inj_tokens))
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="trim-first-turn-injection",
                priority="high" if first_turn_max >= _FIRST_TURN_CHARS_HIGH else "medium",
                category="Prompt 与 Skill 约束",
                title="压缩首轮固定注入：把超长开场上下文按需加载",
                impact_ms=inj_ms,
                estimated_save_ms=int(inj_ms * 0.60),
                occurrence_count=len(first_turn_injection),
                why=(
                    f"{len(first_turn_injection)} 个会话首轮就注入超大开场（p90 "
                    f"{first_turn_p90:,} 字符、最大 {first_turn_max:,} 字符；另有 "
                    f"{sum(1 for x in first_turn_injection if x.uncached_per_step >= _FIRST_TURN_UNCACHED_PER_STEP_WARN)}"
                    f" 个会话每步未命中缓存输入超过 "
                    f"{_FIRST_TURN_UNCACHED_PER_STEP_WARN:,} tokens），"
                    "这部分在每一轮对话里都会被重新预填充。"
                ),
                concrete_fix=(
                    "1) 把 AGENTS.md / Skill 的长参考段落到需要时再 `Read`，首轮只保留硬边界。\n"
                    f"2) 首轮注入超过 {_FIRST_TURN_CHARS_WARN:,} 字符时给出提示。\n"
                    "3) 大块数据改用文件路径 + 按需读取，不直接塞进首轮 prompt。"
                ),
                verification=(
                    f"当前基线：首轮 p90 {first_turn_p90:,} 字符、最大 {first_turn_max:,}；"
                    f"目标：p90 < {_FIRST_TURN_CHARS_WARN:,}。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id="turn-1",
                        metric=(
                            f"{x.prompt_chars:,} chars"
                            + (
                                f" / {x.uncached_per_step:,} uncached tokens per step"
                                if x.uncached_per_step
                                else ""
                            )
                        ),
                        snippet=x.detail,
                    )
                    for x in first_turn_injection[:5]
                ],
            )
        )

    if condense_events or context_bloat_turns:
        ctx_ms = condense_events * 20000 + context_bloat_turns * 5000
        playbooks.append(
            _st.ActionablePlaybookItem(
                id="control-context-growth",
                priority="high" if condense_events >= 20 else "medium",
                category="上下文管理",
                title="控制上下文膨胀：及时收敛长会话并减少重复预填充",
                impact_ms=ctx_ms,
                estimated_save_ms=int(ctx_ms * 0.50),
                occurrence_count=condense_events + context_bloat_turns,
                why=(
                    f"窗口内发生 {condense_events} 次上下文压缩、{context_bloat_turns} 轮累计重新发送超过 "
                    f"{_CONTEXT_RERUN_TOKENS:,} input tokens（={_CONTEXT_RERUN_TOKENS // _CONTEXT_TOKENS_WARN}x "
                    f"上下文窗口）；压缩本身要重跑一轮，且压缩后信息丢失会引发返工。"
                ),
                concrete_fix=(
                    "1) 长任务拆成多个会话/子 Agent，避免单会话无限增长。\n"
                    "2) 阶段性结论落盘为文件，压缩后按需重读，而不是依赖对话历史。"
                ),
                verification=(
                    f"当前基线：压缩 {condense_events} 次、累计重发超 {_CONTEXT_RERUN_TOKENS:,} tokens "
                    f"的 Turn {context_bloat_turns} 轮；"
                    "目标：压缩次数下降 >= 50%。"
                ),
                evidence=[
                    _st.ForensicEvidenceItem(
                        tab_id=x.tab_id,
                        session_title=x.session_title,
                        provider=x.provider,
                        turn_id=x.turn_id,
                        metric=f"{x.condense_events}x condensed / {x.prompt_tokens:,} tok",
                        snippet=x.detail,
                    )
                    for x in context_pressure[:5]
                ],
            )
        )
    return playbooks


def rank_playbooks(
    playbooks: List[_st.ActionablePlaybookItem],
    activities: Dict[str, _Activity],
) -> List[_st.ActionablePlaybookItem]:
    """Attach recency accounting, then rank active-first so old debt cannot bury a new failure."""
    for pb in playbooks:
        activity = activities.get(pb.id)
        if activity is not None:
            activity.impact_ms = max(activity.impact_ms, pb.impact_ms)
            activity.apply(pb)
    playbooks.sort(key=lambda x: _sort_key_for_playbook(x, activities))
    for idx, pb in enumerate(playbooks, start=1):
        pb.rank = idx
    return playbooks
