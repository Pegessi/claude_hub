"""Out-of-process, single-flight, kill-on-cancel worker for heavy analytics endpoints.

Executes ``/api/timing/*`` and ``/api/token-usage`` computations in a lazily spawned,
``nice -n 19`` child Python daemon speaking length-prefixed frames over a dedicated
file descriptor (with ``fd 1`` redirected to ``stderr`` and ``stderr`` drained
continuously):
- **0.00% GIL sharing** with ``uvicorn``'s ``MainThread``.
- **Zero idle startup cost**: spawns lazily on first analytics request and exits
  automatically on parent ``stdin`` EOF or after ``_MAX_WORKER_JOBS`` jobs.
- **Owner-scoped ``proc.kill()``**: cancelling a queued job aborts its semaphore wait
  without disturbing the active owner's subprocess; cancelling the active job's last
  waiter kills and reaps ``proc`` inside ``self._sem`` before the next job runs.
"""

from __future__ import annotations

import asyncio
import atexit
import json
import os
import shutil
import sqlite3
import struct
import sys
import weakref
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional

from .runtime_isolation import resolve_runtime_home, resolve_state_root

STATUS_OK = 0
STATUS_BAD_REQUEST = 40
STATUS_NOT_FOUND = 44
STATUS_INTERNAL_ERROR = 50
_VALID_STATUS_TAGS = frozenset(
    {STATUS_OK, STATUS_BAD_REQUEST, STATUS_NOT_FOUND, STATUS_INTERNAL_ERROR}
)
_MAX_WORKER_JOBS = 64
_MAX_FRAME_BYTES = 128 * 1024 * 1024  # 128 MiB hard frame ceiling
_STDERR_TAIL_MAX = 4096

_NICE_BIN = shutil.which("nice")


class IsolatedWorkerError(Exception):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class _InflightJob:
    key: str
    task: asyncio.Task[bytes]
    waiters: int = 0
    cancelled: bool = False
    pool: Optional["_DomainWorkerPool"] = field(default=None, repr=False)

    @property
    def proc(self) -> Optional[asyncio.subprocess.Process]:
        return self.pool.proc if self.pool is not None else None


def _worker_command() -> List[str]:
    cmd: List[str] = []
    if _NICE_BIN:
        cmd.extend([_NICE_BIN, "-n", "19"])
    cmd.extend([sys.executable, "-m", "claude_hub.services.session_timing_worker"])
    return cmd


async def _drain_stderr_stream(stream: Optional[asyncio.StreamReader], tail_buf: bytearray) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = await stream.read(4096)
            if not chunk:
                break
            tail_buf.extend(chunk)
            if len(tail_buf) > _STDERR_TAIL_MAX:
                del tail_buf[: len(tail_buf) - _STDERR_TAIL_MAX]
    except Exception:
        pass


async def _kill_process_safely(
    proc: Optional[asyncio.subprocess.Process],
    stderr_task: Optional[asyncio.Task[None]] = None,
) -> None:
    if proc is not None:
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except Exception:
                pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except Exception:
                pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            pass
    if stderr_task is not None:
        if not stderr_task.done():
            stderr_task.cancel()
        try:
            await stderr_task
        except BaseException:
            pass


class _DomainWorkerPool:
    """Serializes jobs onto at most 1 ``nice -n 19`` persistent child process per domain."""

    def __init__(self, domain: str) -> None:
        self.domain = domain
        self._sem = asyncio.Semaphore(1)
        self.proc: Optional[asyncio.subprocess.Process] = None
        self._stderr_task: Optional[asyncio.Task[None]] = None
        self._stderr_tail = bytearray()
        self._jobs_served = 0

    async def _ensure_proc(self) -> asyncio.subprocess.Process:
        if (
            self.proc is not None
            and self.proc.returncode is None
            and self._jobs_served < _MAX_WORKER_JOBS
        ):
            return self.proc
        await self.kill_active()
        env = dict(os.environ)
        pkg_root = str(Path(__file__).resolve().parents[2])
        prev_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_root}:{prev_pp}" if prev_pp else pkg_root
        self._stderr_tail.clear()
        self.proc = await asyncio.create_subprocess_exec(
            *_worker_command(),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        self._stderr_task = asyncio.create_task(
            _drain_stderr_stream(self.proc.stderr, self._stderr_tail)
        )
        self._jobs_served = 0
        return self.proc

    async def kill_active(self) -> None:
        proc = self.proc
        stask = self._stderr_task
        self.proc = None
        self._stderr_task = None
        self._jobs_served = 0
        await _kill_process_safely(proc, stask)

    async def execute(self, payload_bytes: bytes, timeout_s: float, op: str) -> bytes:
        ephemeral_test = bool(os.environ.get("PYTEST_CURRENT_TEST")) and (
            os.environ.get("CLAUDE_HUB_KEEP_WORKER_POOL") != "1"
        )
        async with self._sem:
            proc = await self._ensure_proc()
            assert proc.stdin is not None and proc.stdout is not None
            frame = struct.pack(">I", len(payload_bytes)) + payload_bytes
            try:
                proc.stdin.write(frame)
                await asyncio.wait_for(proc.stdin.drain(), timeout=timeout_s)
                hdr = await asyncio.wait_for(proc.stdout.readexactly(5), timeout=timeout_s)
                status_tag, body_len = struct.unpack(">BI", hdr)
                if status_tag not in _VALID_STATUS_TAGS or body_len > _MAX_FRAME_BYTES:
                    await self.kill_active()
                    raise IsolatedWorkerError(
                        500,
                        f"Analytics worker protocol violation (tag={status_tag}, len={body_len})",
                    )
                body = (
                    await asyncio.wait_for(proc.stdout.readexactly(body_len), timeout=timeout_s)
                    if body_len > 0
                    else b""
                )
            except asyncio.TimeoutError as exc:
                await self.kill_active()
                raise IsolatedWorkerError(
                    504, f"Analytics worker timed out after {timeout_s:.0f}s ({op})"
                ) from exc
            except asyncio.CancelledError:
                await self.kill_active()
                raise
            except IsolatedWorkerError:
                raise
            except (asyncio.IncompleteReadError, BrokenPipeError, ConnectionResetError) as exc:
                # Allow stderr drain task a brief tick to capture crash traceback
                await asyncio.sleep(0.02)
                err_str = bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()
                await self.kill_active()
                detail = err_str or str(exc) or type(exc).__name__
                raise IsolatedWorkerError(500, detail.splitlines()[-1]) from exc
            finally:
                if ephemeral_test:
                    await self.kill_active()

            self._jobs_served += 1
            if status_tag == STATUS_OK:
                return body
            msg = body.decode("utf-8", errors="replace").strip() or f"Worker error ({status_tag})"
            last_line = msg.splitlines()[-1]
            if status_tag == STATUS_NOT_FOUND:
                raise IsolatedWorkerError(404, last_line)
            if status_tag == STATUS_BAD_REQUEST:
                raise IsolatedWorkerError(400, last_line)
            raise IsolatedWorkerError(500, last_line)


@dataclass
class _LoopState:
    pools: Dict[str, _DomainWorkerPool] = field(default_factory=dict)
    inflight: Dict[str, _InflightJob] = field(default_factory=dict)


_LOOP_STATES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopState]" = (
    weakref.WeakKeyDictionary()
)


def _current_loop_state() -> _LoopState:
    loop = asyncio.get_running_loop()
    st = _LOOP_STATES.get(loop)
    if st is None:
        st = _LoopState()
        _LOOP_STATES[loop] = st
    return st


def get_inflight_jobs() -> Dict[str, _InflightJob]:
    return _current_loop_state().inflight


def _consume_task_exception(task: asyncio.Task[bytes]) -> None:
    if task.cancelled():
        return
    try:
        _ = task.exception()
    except BaseException:
        pass


async def shutdown_analytics_workers() -> None:
    """Cleanly terminate any live background worker processes on the current event loop."""
    st = _LOOP_STATES.get(asyncio.get_running_loop())
    if st is None:
        return
    for job in list(st.inflight.values()):
        job.cancelled = True
        if not job.task.done():
            job.task.cancel()
    st.inflight.clear()
    for pool in list(st.pools.values()):
        await pool.kill_active()
    st.pools.clear()


async def run_isolated_analytics_job(
    op: str,
    params: Dict[str, Any],
    *,
    domain: str = "timing",
    coalesce: bool = True,
    timeout_s: float = 60.0,
) -> bytes:
    """Execute analytics job in a low-priority subprocess with single-flight coalescing."""
    st = _current_loop_state()
    pool = st.pools.get(domain)
    if pool is None:
        pool = _DomainWorkerPool(domain)
        st.pools[domain] = pool

    req_obj = {
        "op": op,
        "home": str(resolve_runtime_home()),
        "state": str(resolve_state_root()),
        "params": params,
    }
    scope_key = json.dumps(req_obj, sort_keys=True, ensure_ascii=False)

    job = st.inflight.get(scope_key) if coalesce else None
    if job is None or job.cancelled or job.task.done() or job.task.cancelling():
        req_bytes = scope_key.encode("utf-8")
        task = asyncio.create_task(pool.execute(req_bytes, timeout_s, op))
        task.add_done_callback(_consume_task_exception)
        job = _InflightJob(key=scope_key, task=task, waiters=0, pool=pool)
        if coalesce:
            st.inflight[scope_key] = job

    job.waiters += 1
    try:
        res = await asyncio.shield(job.task)
    except asyncio.CancelledError:
        job.waiters -= 1
        if job.waiters <= 0 and not job.cancelled:
            job.cancelled = True
            if st.inflight.get(scope_key) is job:
                st.inflight.pop(scope_key, None)
            if not job.task.done():
                job.task.cancel()
                try:
                    await job.task
                except BaseException:
                    pass
        raise
    except BaseException:
        job.waiters -= 1
        if st.inflight.get(scope_key) is job and (job.waiters <= 0 or job.task.done()):
            st.inflight.pop(scope_key, None)
        raise
    else:
        job.waiters -= 1
        if st.inflight.get(scope_key) is job and (job.waiters <= 0 or job.task.done()):
            st.inflight.pop(scope_key, None)
        return res


def _dispatch_one_request(req: Dict[str, Any]) -> tuple[int, bytes]:
    os.environ["CLAUDE_HUB_HOME"] = str(req["home"])
    os.environ["CLAUDE_HUB_STATE_ROOT"] = str(req["state"])
    op = str(req["op"])
    p: Dict[str, Any] = dict(req.get("params") or {})
    out_fmt = str(p.pop("output_format", "json"))

    try:
        if op == "timing_overview":
            from .session_timing import analyze_timing_overview_sync
            from .session_timing_diagnosis import render_overview_markdown

            rep = analyze_timing_overview_sync(**p)
            out = (
                render_overview_markdown(rep).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep.model_dump_json()).encode("utf-8")
            )
        elif op == "timing_session":
            from .session_timing import analyze_session_timing_sync
            from .session_timing_diagnosis import render_session_markdown

            sid = str(p.pop("session_or_tab_id"))
            rep_s = analyze_session_timing_sync(sid, **p)
            out = (
                render_session_markdown(rep_s).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep_s.model_dump_json()).encode("utf-8")
            )
        elif op == "timing_task":
            from .session_timing import analyze_task_timing_sync
            from .session_timing_diagnosis import render_task_markdown

            tid = str(p.pop("task_id"))
            rep_t = analyze_task_timing_sync(tid, **p)
            out = (
                render_task_markdown(rep_t).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep_t.model_dump_json()).encode("utf-8")
            )
        elif op == "timing_insights":
            from .session_timing_forensics import (
                analyze_forensic_insights_sync,
                render_insights_markdown,
            )

            rep_i = analyze_forensic_insights_sync(**p)
            out = (
                render_insights_markdown(rep_i).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep_i.model_dump_json()).encode("utf-8")
            )
        elif op == "timing_compare":
            from .session_timing_forensics import (
                compare_timing_windows_sync,
                render_comparison_markdown,
            )

            rep_c = compare_timing_windows_sync(**p)
            out = (
                render_comparison_markdown(rep_c).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep_c.model_dump_json()).encode("utf-8")
            )
        elif op == "timing_bundle":
            from .session_timing_bundle import (
                analyze_timing_bundle_sync,
                render_bundle_markdown,
            )

            rep_b = analyze_timing_bundle_sync(**p)
            out = (
                render_bundle_markdown(rep_b).encode("utf-8")
                if out_fmt == "markdown"
                else str(rep_b.model_dump_json()).encode("utf-8")
            )
        elif op == "token_usage":
            from .token_usage import read_token_usage

            rep_u = asyncio.run(read_token_usage(**p))
            cached_b = getattr(rep_u, "_serialized_json_bytes", None)
            out = (
                cached_b
                if isinstance(cached_b, bytes)
                else str(rep_u.model_dump_json()).encode("utf-8")
            )
        elif op == "_test_noisy_worker":
            # Diagnostic op used by unit tests to verify stdout fd redirection + >64 KiB stderr drain
            sleep_s = float(p.get("sleep_s", 0.0))
            if p.get("emit_stdout_noise"):
                print("STRAY_STDOUT_NOISE_THAT_MUST_NOT_CORRUPT_PROTOCOL", flush=True)
                os.write(1, b"RAW_FD1_NOISE\n")
            stderr_kb = int(p.get("stderr_kb", 0))
            if stderr_kb > 0:
                chunk = b"E" * 1024
                for _ in range(stderr_kb):
                    sys.stderr.buffer.write(chunk)
                sys.stderr.buffer.flush()
            if sleep_s > 0:
                import time as _t

                _t.sleep(sleep_s)
            out = json.dumps({"ok": True, "marker": p.get("marker", "")}).encode("utf-8")
        else:
            return STATUS_BAD_REQUEST, f"Unknown worker operation: {op}".encode("utf-8")
    except KeyError as exc:
        msg = str(exc.args[0]) if exc.args else str(exc)
        return STATUS_NOT_FOUND, msg.encode("utf-8")
    except (ValueError, sqlite3.Error, FileNotFoundError) as exc:
        return STATUS_BAD_REQUEST, str(exc).encode("utf-8")
    except Exception as exc:
        return STATUS_INTERNAL_ERROR, f"{type(exc).__name__}: {exc}".encode("utf-8")

    if len(out) > _MAX_FRAME_BYTES:
        return (
            STATUS_INTERNAL_ERROR,
            f"Analytics response exceeded {_MAX_FRAME_BYTES} byte limit".encode("utf-8"),
        )
    return STATUS_OK, out


def _run_daemon_loop() -> int:
    # Reserve original fd 1 exclusively for binary protocol frames and redirect fd 1 -> stderr (fd 2)
    proto_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    proto_out: BinaryIO = os.fdopen(proto_fd, "wb", buffering=0)
    stdin_buf = sys.stdin.buffer

    try:
        while True:
            len_hdr = stdin_buf.read(4)
            if not len_hdr or len(len_hdr) < 4:
                return 0
            (req_len,) = struct.unpack(">I", len_hdr)
            if req_len > _MAX_FRAME_BYTES:
                return 1
            req_bytes = stdin_buf.read(req_len)
            if len(req_bytes) < req_len:
                return 0
            req = json.loads(req_bytes.decode("utf-8"))
            status_tag, body = _dispatch_one_request(req)
            proto_out.write(struct.pack(">BI", status_tag, len(body)))
            if body:
                proto_out.write(body)
    finally:
        try:
            proto_out.close()
        except Exception:
            pass


def _atexit_reap_workers() -> None:
    for st in list(_LOOP_STATES.values()):
        for pool in list(st.pools.values()):
            proc = pool.proc
            if proc is not None and proc.returncode is None:
                try:
                    proc.kill()
                except Exception:
                    pass


atexit.register(_atexit_reap_workers)


if __name__ == "__main__":
    raise SystemExit(_run_daemon_loop())
