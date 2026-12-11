"""Markdown renderers for the forensic efficiency report.

Split from :mod:`session_timing_stats` so the statistics module stays under the repository line
ceiling; the report renderer there imports these helpers. Each helper only formats already-computed
report fields, so the numbers it prints always come from the single analysis pass.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone, tzinfo
from typing import List
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models.schema_domains import session_timing as _st
from .session_timing_diagnosis import format_duration_ms

#: Fixed-offset labels a client may pass as its timezone, e.g. ``UTC+08:00`` or ``+0530``.
_FIXED_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


def _report_tz(tz_name: str) -> tzinfo:
    """Resolve a report timezone label, including fixed ``UTC+08:00`` offsets.

    ``ZoneInfo`` only resolves IANA names, so a fixed-offset label used to raise
    ``ZoneInfoNotFoundError`` and silently render every stamp in UTC, eight hours off for a
    ``UTC+08:00`` client.
    """
    match = _FIXED_OFFSET_RE.match(str(tz_name or "").strip())
    if match:
        sign = match.group(1)
        delta = timedelta(hours=int(match.group(2)), minutes=int(match.group(3) or 0))
        return timezone(-delta if sign == "-" else delta)
    try:
        return ZoneInfo(str(tz_name or "UTC"))
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _render_provider_split(pb: "_st.ActionablePlaybookItem") -> str:
    """Render ``provider: hits (24h)`` so a per-provider regression cannot hide in the total."""
    if not pb.provider_occurrences:
        return ""
    parts = []
    for prov, hits in sorted(pb.provider_occurrences.items(), key=lambda kv: -kv[1]):
        active = pb.active_24h_by_provider.get(prov, 0)
        parts.append(
            f"{prov}: {hits} ({active} in 24h)" if pb.active_24h_occurrences else f"{prov}: {hits}"
        )
    return " · ".join(parts)


def _render_recency_markdown(report: "_st.TimingInsightsReport") -> List[str]:
    """Recency header: what is still firing in the last 24h of the window."""
    rec = report.recency
    k = report.kpis
    rows = [
        ("Active turns (24h)", str(rec.active_24h_turns)),
        ("Active errors (24h)", str(rec.active_24h_errors)),
        ("Sunk time still active (24h)", format_duration_ms(k.active_24h_sunk_ms)),
        ("Serial single-tool steps (24h)", str(k.active_24h_single_steps)),
        ("Latest issue seen", rec.latest_issue_at or "—"),
        ("Playbooks still active", str(len(rec.active_playbooks))),
        ("Playbooks already stale", str(len(rec.stale_playbooks))),
    ]
    lines = [
        "## Recent Activity (last 24h of the window)",
        "",
        f"Active window: `{rec.active_24h_start or '—'}` .. `{rec.window_end or '—'}`",
        "",
        "| Recency signal | Value |",
        "| --- | ---: |",
    ]
    for label, value in rows:
        lines.append(f"| {label} | {value} |")
    if rec.active_playbooks:
        lines.append("")
        lines.append("**Still active**: " + ", ".join(f"`{x}`" for x in rec.active_playbooks))
    if rec.stale_playbooks:
        lines.append("")
        lines.append("**No hit in 24h**: " + ", ".join(f"`{x}`" for x in rec.stale_playbooks))
    lines.append("")
    return lines


def _stamp_cell(value: object, tz_name: str = "UTC") -> str:
    """Render one ISO instant as `MM-DD HH:MM:SS` in the report timezone."""
    text = str(value or "")
    if len(text) < 16:
        return "—"
    try:
        at = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return "—"
    at = at.astimezone(_report_tz(tz_name))
    return at.strftime("%m-%d %H:%M:%S")


def _window_cell(started_at: object, last_at: object, tz_name: str = "UTC") -> str:
    """Render one record's observation window as `MM-DD HH:MM -> HH:MM` in the report timezone."""

    def _fmt(value: object, *, with_date: bool) -> str:
        text = str(value or "")
        if len(text) < 16:
            return "—"
        try:
            at = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return "—"
        at = at.astimezone(_report_tz(tz_name))
        return at.strftime("%m-%d %H:%M") if with_date else at.strftime("%H:%M")

    start = _fmt(started_at, with_date=True)
    end = _fmt(last_at, with_date=False)
    if start == "—" and end == "—":
        return "—"
    return f"{start} -> {end}"


def _render_forensic_kpi_markdown(report: "_st.TimingInsightsReport") -> List[str]:
    k = report.kpis
    rows = [
        ("MASO exec calls", k.maso_exec_calls, "calls"),
        ("MASO single-call exec steps", k.maso_exec_single_call_steps, "steps"),
        ("MASO unbatched inner calls", k.maso_exec_unbatched_inner_calls, "calls"),
        ("MASO exec polling", k.maso_exec_polling_calls, "calls"),
        ("MASO exec polling time", k.maso_exec_polling_ms, "ms"),
        ("MASO exec payload errors", k.maso_exec_payload_errors, "errors"),
        ("Serial single-tool steps", k.serial_single_steps, "steps"),
        ("Serial single-tool steps (Code Mode)", k.serial_code_mode_steps, "steps"),
        ("Serial residual steps (playbook basis)", k.serial_residual_steps, "steps"),
        ("Serial inter-step wait", k.serial_inter_step_wait_ms, "ms"),
        ("Serial residual inter-step wait", k.serial_residual_inter_step_wait_ms, "ms"),
        ("Interrupted (system-caused) turns", k.interrupted_turn_count, "turns"),
        ("Interrupted turn sunk time", k.interrupted_turn_sunk_ms, "ms"),
        ("Non-completed turn sunk time", k.noncompleted_turn_sunk_ms, "ms"),
        ("Provider retry stall", k.provider_retry_stall_ms, "ms"),
        ("Inbox head-of-line fences", k.queue_stall_count, "messages"),
        ("Inbox head-of-line fence time", k.queue_stall_ms, "ms"),
        ("Inbox parked (non-blocking) fences", k.queue_waiting_count, "messages"),
        ("Inbox parked fence time", k.queue_waiting_ms, "ms"),
        ("liveness_attention events", k.liveness_attention_events, "events"),
        ("Sessions with measured fixed injection", k.first_turn_sessions, "sessions"),
        ("Fixed injection p90", k.first_turn_prompt_chars_p90, "chars"),
        ("Fixed injection max", k.first_turn_prompt_chars_max, "chars"),
        ("Sessions with Turn-1 token footprint", k.first_turn_token_sessions, "sessions"),
        ("Turn-1 uncached input per step (max)", k.first_turn_uncached_per_step_max, "tokens"),
        ("Context condensing events", k.context_condensing_events, "events"),
        ("Turns re-sending over 2M input tokens", k.context_bloat_turns, "turns"),
    ]
    lines = ["## Forensic KPI Snapshot", "", "| KPI | Value |", "| --- | ---: |"]
    for label, value, unit in rows:
        rendered = format_duration_ms(value) if unit == "ms" else f"{value:,} {unit}"
        lines.append(f"| {label} | {rendered} |")
    lines.append("")
    return lines


def _render_evidence_section(
    title: str, header: List[str], rows: List[List[str]], empty_note: str
) -> List[str]:
    lines = [f"## {title}", ""]
    if not rows:
        lines.extend([empty_note, ""])
        return lines
    lines.append("| " + " | ".join(header) + " |")
    lines.append("| " + " | ".join("---" for _ in header) + " |")
    for row in rows:
        lines.append("| " + " | ".join(row) + " |")
    lines.append("")
    return lines


def _render_detail_sections(report: "_st.TimingInsightsReport") -> List[str]:
    lines: List[str] = []
    lines += _render_evidence_section(
        "MASO Code Mode exec patterns",
        ["Session", "Provider", "Exec calls", "Single-call", "Serial inner", "Polling", "Sample"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                str(r.exec_calls),
                str(r.single_call_exec),
                str(r.serial_inner_calls),
                str(r.polling_exec),
                f"`{r.sample[:60]}`",
            ]
            for r in report.maso_exec_patterns[:10]
        ],
        "No single-call or serialized MASO `exec` batches in this window.",
    )
    lines += _render_evidence_section(
        "Blocking polling inside exec / wait",
        ["Session", "Provider", "Pattern", "Duration", "Timed out", "Command"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                r.pattern,
                format_duration_ms(r.duration_ms),
                "yes" if r.timed_out else "no",
                f"`{r.cmd[:60]}`",
            ]
            for r in report.exec_polling[:10]
        ],
        "No blocking poll detected inside `exec`/`wait`.",
    )
    lines += _render_evidence_section(
        "Interrupted / never-closed turns",
        ["Session", "Provider", "Status", "Sunk", "Window", "System-caused", "Cause"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                r.status,
                format_duration_ms(r.sunk_ms),
                _window_cell(r.started_at, r.last_at, report.timezone),
                "yes" if r.system_caused else "no",
                f"{r.cause[:70]}",
            ]
            for r in report.interrupted_turns[:10]
        ],
        "No system-caused interrupted turn in this window.",
    )
    lines += _render_evidence_section(
        "Provider retry stalls",
        ["Session", "Provider", "Stall", "Retries", "Window", "Last text"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                format_duration_ms(r.stall_ms),
                str(r.retries),
                _window_cell(r.started_at, r.last_at, report.timezone),
                f"`{r.last_text[:70]}`",
            ]
            for r in report.turn_retry_stalls[:10]
        ],
        "No silent provider retry stall above one minute.",
    )
    lines += _render_evidence_section(
        "Inbox head-of-line fences",
        ["Tab", "State", "Blocks queue", "Reason", "Fence", "Detail"],
        [
            [
                f"`{r.tab_id[:8]}`",
                r.state,
                "yes" if r.blocks_queue else "no (parked)",
                r.waiting_reason or "—",
                format_duration_ms(r.stall_ms),
                f"`{r.detail[:60]}`",
            ]
            for r in report.queue_stalls[:10]
        ],
        "No `uncertain`/`waiting` inbox message held the queue in this window.",
    )
    lines += _render_evidence_section(
        "Liveness attention (task stall alerts)",
        ["At", "Kind", "Task", "Detail"],
        [
            [
                _stamp_cell(r.at, report.timezone),
                r.kind,
                f"`{r.task_id[:8]}`" if r.task_id else "—",
                f"{r.detail[:70]}",
            ]
            for r in report.liveness_attention[:10]
        ],
        "No liveness attention notification in this window.",
    )
    lines += _render_evidence_section(
        "Fixed injection per session",
        ["Session", "Provider", "Chars", "Origin", "Detail"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                f"{r.prompt_chars:,}",
                r.origin,
                f"`{r.detail[:70]}`",
            ]
            for r in report.first_turn_injection[:10]
        ],
        "No session injected an oversized fixed prompt.",
    )
    lines += _render_evidence_section(
        "Context pressure",
        ["Session", "Provider", "Condensed", "Prompt tokens", "Detail"],
        [
            [
                f"`{r.tab_id[:8]}` {r.session_title[:24]}",
                r.provider,
                str(r.condense_events),
                f"{r.prompt_tokens:,}",
                f"`{r.detail[:70]}`",
            ]
            for r in report.context_pressure[:10]
        ],
        "No context condensing or oversized prompt in this window.",
    )
    return lines
