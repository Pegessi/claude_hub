"""Zero-token pre-probe execution and evaluation for scheduled tasks."""

from __future__ import annotations

import asyncio
import hashlib
import os
import signal
import time
from dataclasses import dataclass
from typing import Optional, Tuple

from claude_hub.models.schema_domains.schedules import ProbeTriggerOn, ScheduledTask
from claude_hub.services.agent_stream.redaction import mask_secrets

PROBE_OUTPUT_MAX_CHARS = 4096
PROBE_PIPE_CAPTURE_BYTES = 65536
PROBE_CHUNK_BYTES = 4096
PROBE_FATAL_EXIT_CODES = frozenset({126, 127})
PROBE_CONSECUTIVE_ERROR_THRESHOLD = 3


@dataclass(frozen=True)
class ProbeResult:
    """Outcome of one isolated zero-token probe command execution."""

    exit_code: Optional[int]
    stdout: str
    stderr: str
    stdout_hash: str
    timed_out: bool
    elapsed_ms: int
    spawn_error: Optional[str] = None


@dataclass(frozen=True)
class ProbeEvaluation:
    """Decision derived from a :class:`ProbeResult` and task state."""

    should_trigger: bool
    malfunction_reason: Optional[str]
    next_stdout_hash: Optional[str]
    next_consecutive_errors: int


async def _read_bounded_stream(
    stream: Optional[asyncio.StreamReader],
    *,
    max_capture_bytes: int = PROBE_PIPE_CAPTURE_BYTES,
    compute_sha256: bool = False,
) -> Tuple[str, str]:
    """Drain ``stream`` without deadlocking while capping buffered memory."""
    if stream is None:
        digest = hashlib.sha256(b"").hexdigest() if compute_sha256 else ""
        return "", digest

    hasher = hashlib.sha256() if compute_sha256 else None
    chunks: list[bytes] = []
    captured = 0
    truncated = False
    while True:
        chunk = await stream.read(PROBE_CHUNK_BYTES)
        if not chunk:
            break
        if hasher is not None:
            hasher.update(chunk)
        remaining = max_capture_bytes - captured
        if remaining > 0:
            take = chunk[:remaining]
            chunks.append(take)
            captured += len(take)
            if len(take) < len(chunk):
                truncated = True
        else:
            truncated = True
    text = b"".join(chunks).decode("utf-8", errors="replace")
    if truncated:
        text = text.rstrip("\n") + "\n...[probe output truncated at capture limit]"
    return text, (hasher.hexdigest() if hasher is not None else "")


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Send SIGKILL to ``proc``'s process group (best-effort, zombie-safe)."""
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
        try:
            os.killpg(pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


async def execute_probe(
    cmd: str,
    *,
    cwd: Optional[str],
    timeout_seconds: int,
) -> ProbeResult:
    """Execute ``cmd`` in an isolated process group with strict timeout cleanup."""
    started = time.monotonic()
    resolved_cwd: Optional[str] = None
    if cwd:
        expanded = os.path.expanduser(cwd)
        if os.path.isdir(expanded):
            resolved_cwd = expanded
        else:
            elapsed_ms = int((time.monotonic() - started) * 1000)
            err = f"probe_cwd does not exist or is not a directory: {cwd}"
            return ProbeResult(
                exit_code=127,
                stdout="",
                stderr=err,
                stdout_hash=hashlib.sha256(b"").hexdigest(),
                timed_out=False,
                elapsed_ms=elapsed_ms,
                spawn_error=err,
            )

    try:
        proc = await asyncio.create_subprocess_exec(
            "/bin/bash",
            "-lc",
            cmd,
            cwd=resolved_cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ProbeResult(
            exit_code=127,
            stdout="",
            stderr=str(exc),
            stdout_hash=hashlib.sha256(b"").hexdigest(),
            timed_out=False,
            elapsed_ms=elapsed_ms,
            spawn_error=str(exc),
        )

    stdout_task = asyncio.create_task(_read_bounded_stream(proc.stdout, compute_sha256=True))
    stderr_task = asyncio.create_task(_read_bounded_stream(proc.stderr, compute_sha256=False))
    try:
        await asyncio.wait_for(
            asyncio.gather(stdout_task, stderr_task, proc.wait()),
            timeout=float(timeout_seconds),
        )
    except asyncio.TimeoutError:
        _kill_process_group(proc)
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (asyncio.TimeoutError, OSError):
            pass
        for task in (stdout_task, stderr_task):
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return ProbeResult(
            exit_code=None,
            stdout="",
            stderr=f"probe command timed out after {timeout_seconds}s (process group SIGKILLed)",
            stdout_hash=hashlib.sha256(b"").hexdigest(),
            timed_out=True,
            elapsed_ms=elapsed_ms,
        )
    except BaseException:
        _kill_process_group(proc)
        for task in (stdout_task, stderr_task):
            if not task.done():
                task.cancel()
        try:
            await proc.wait()
        except OSError:
            pass
        raise

    stdout_text, stdout_hash = stdout_task.result()
    stderr_text, _ = stderr_task.result()
    elapsed_ms = int((time.monotonic() - started) * 1000)
    return ProbeResult(
        exit_code=proc.returncode,
        stdout=stdout_text,
        stderr=stderr_text,
        stdout_hash=stdout_hash,
        timed_out=False,
        elapsed_ms=elapsed_ms,
    )


def evaluate_probe(
    result: ProbeResult,
    *,
    trigger_on: ProbeTriggerOn,
    previous_stdout_hash: Optional[str],
    consecutive_errors: int,
) -> ProbeEvaluation:
    """Decide whether a probe result should wake the scheduled action."""
    if result.spawn_error:
        next_err = consecutive_errors + 1
        return ProbeEvaluation(
            should_trigger=True,
            malfunction_reason=f"probe failed to start: {result.spawn_error}",
            next_stdout_hash=previous_stdout_hash,
            next_consecutive_errors=next_err,
        )

    if result.timed_out:
        next_err = consecutive_errors + 1
        if trigger_on == "nonzero":
            return ProbeEvaluation(
                should_trigger=True,
                malfunction_reason="probe timed out",
                next_stdout_hash=previous_stdout_hash,
                next_consecutive_errors=next_err,
            )
        if next_err >= PROBE_CONSECUTIVE_ERROR_THRESHOLD:
            return ProbeEvaluation(
                should_trigger=True,
                malfunction_reason=f"probe timed out {next_err} consecutive times",
                next_stdout_hash=previous_stdout_hash,
                next_consecutive_errors=next_err,
            )
        return ProbeEvaluation(
            should_trigger=False,
            malfunction_reason=None,
            next_stdout_hash=previous_stdout_hash,
            next_consecutive_errors=next_err,
        )

    if result.exit_code in PROBE_FATAL_EXIT_CODES:
        next_err = consecutive_errors + 1
        return ProbeEvaluation(
            should_trigger=True,
            malfunction_reason=f"probe command exited with {result.exit_code} (not found or not executable)",
            next_stdout_hash=previous_stdout_hash,
            next_consecutive_errors=next_err,
        )

    if trigger_on == "zero":
        return ProbeEvaluation(
            should_trigger=(result.exit_code == 0),
            malfunction_reason=None,
            next_stdout_hash=result.stdout_hash,
            next_consecutive_errors=0,
        )
    if trigger_on == "nonzero":
        return ProbeEvaluation(
            should_trigger=(result.exit_code != 0),
            malfunction_reason=None,
            next_stdout_hash=result.stdout_hash,
            next_consecutive_errors=0,
        )
    if trigger_on == "stdout_nonempty":
        return ProbeEvaluation(
            should_trigger=bool(result.stdout.strip()),
            malfunction_reason=None,
            next_stdout_hash=result.stdout_hash,
            next_consecutive_errors=0,
        )
    # trigger_on == "stdout_changed"
    if result.exit_code != 0:
        next_err = consecutive_errors + 1
        if next_err >= PROBE_CONSECUTIVE_ERROR_THRESHOLD:
            return ProbeEvaluation(
                should_trigger=True,
                malfunction_reason=(
                    f"probe exited nonzero ({result.exit_code}) {next_err} consecutive times"
                ),
                next_stdout_hash=previous_stdout_hash,
                next_consecutive_errors=next_err,
            )
        return ProbeEvaluation(
            should_trigger=False,
            malfunction_reason=None,
            next_stdout_hash=previous_stdout_hash,
            next_consecutive_errors=next_err,
        )
    if previous_stdout_hash is None:
        # Establish baseline on the first successful tick without waking the LLM.
        return ProbeEvaluation(
            should_trigger=False,
            malfunction_reason=None,
            next_stdout_hash=result.stdout_hash,
            next_consecutive_errors=0,
        )
    changed = result.stdout_hash != previous_stdout_hash
    return ProbeEvaluation(
        should_trigger=changed,
        malfunction_reason=None,
        next_stdout_hash=result.stdout_hash,
        next_consecutive_errors=0,
    )


def _bound_and_mask_output(
    stdout: str, stderr: str, *, max_chars: int = PROBE_OUTPUT_MAX_CHARS
) -> str:
    """Combine, secret-mask, and bound probe stdout/stderr to ``<= max_chars``."""
    parts: list[str] = []
    if stdout.strip():
        parts.append(f"stdout:\n{stdout.rstrip()}")
    if stderr.strip():
        parts.append(f"stderr:\n{stderr.rstrip()}")
    combined = "\n".join(parts) if parts else "(no output)"
    masked = mask_secrets(combined)
    if len(masked) <= max_chars:
        return masked
    marker = "\n...[probe output truncated]...\n"
    budget = max(0, max_chars - len(marker))
    head_len = min(1024, budget // 3)
    tail_len = budget - head_len
    return masked[:head_len] + marker + (masked[-tail_len:] if tail_len > 0 else "")


def format_probe_triggered_prefix(
    task: ScheduledTask,
    result: ProbeResult,
    *,
    malfunction_reason: Optional[str] = None,
) -> str:
    """Build the ``[Probe Triggered]`` header prepended to the wake message."""
    exit_label = "timeout" if result.timed_out else str(result.exit_code)
    masked_cmd = mask_secrets(task.probe_cmd or "")
    lines = [
        "[Probe Triggered]",
        f"cmd: {masked_cmd}",
        f"trigger_on: {task.probe_trigger_on} | exit_code: {exit_label} | elapsed_ms: {result.elapsed_ms}",
    ]
    if malfunction_reason:
        lines.append(f"warning: {mask_secrets(malfunction_reason)}")
    body = _bound_and_mask_output(result.stdout, result.stderr, max_chars=PROBE_OUTPUT_MAX_CHARS)
    lines.append(body)
    lines.append("---")
    return "\n".join(lines) + "\n"


def format_wait_for_timeout_message(task: ScheduledTask) -> str:
    """Build the single timeout notification delivered when ``expires_at`` elapses."""
    expires_label = task.expires_at.isoformat(timespec="seconds") if task.expires_at else "now"
    masked_cmd = mask_secrets(task.probe_cmd) if task.probe_cmd else "(none)"
    lines = [
        "[Wait-For Timeout]",
        f"schedule: {task.name} ({task.id})",
        f"cmd: {masked_cmd}",
        (
            f"Wait condition did not trigger before {expires_label} "
            f"(checked {task.probe_skip_count} time(s)); this one-shot watch has been cleaned up."
        ),
        "---",
        task.message or "",
    ]
    return "\n".join(lines)
