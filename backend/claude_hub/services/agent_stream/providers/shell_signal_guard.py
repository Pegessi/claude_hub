"""Signal isolation for the shell a provider CLI runs tool commands in.

A provider CLI (measured for the Antigravity ``agy`` CLI) runs a tool command as
``bash -c '<command>'`` in a *direct child* of itself. A ``bash -c`` whose body
is a single command is tail-call ``exec``-ed into that command, so the provider
ends up as the command's *parent*. A command that signals its parent process --
for example a training-service test worker that calls
``psutil.Process().parent().send_signal(SIGTERM)`` when a worker thread raises --
then signals the provider, which exits with ``interrupted`` and drops the turn.

Interposing a process between the provider and that shell would let the shell
absorb the upward signal, but the provider chooses the shell path itself and
offers no override:

* ``agy`` spawns ``["bash", "-c", command]`` with a rewritten ``PATH``; both an
  inherited ``$SHELL`` and a wrapper earlier on ``PATH`` are ignored (measured,
  see the working log), and ``--settings shellPath`` is rejected.
* ``SIG_IGN`` is not immunity either: the Go runtime installs its own
  ``SIGTERM`` handler even when the signal was inherited ignored, so a
  ``trap '' TERM; exec provider`` shield still dies (measured).
* Signal *direction* cannot be judged inside the provider: signal dispositions
  are reset by ``exec``, so only a live supervisor that inspects ``siginfo``
  can tell a downward cancellation from an upward misfire.

What the provider does inherit is ``BASH_ENV``: bash expands that value and
sources it in every non-interactive shell before running the ``-c`` command. Hub
therefore points ``BASH_ENV`` at a generated hook, and the hook ``exec``s this
module in place of the tool shell (same pid, same file descriptors). The guard
runs the real command as its own child in a fresh process group and:

* **absorbs upward signals.** ``SIGTERM``/``SIGINT``/``SIGHUP``/``SIGQUIT``
  whose ``siginfo.si_pid`` is not an authority (parent, kernel, Hub) came from
  inside the command's own tree; the guard logs it and keeps running, so the
  provider survives and the command still reports its output and exit status.
* **forwards downward cancellation.** A signal from the parent provider, the
  kernel, or Hub is relayed to the command's process group, its descendants are
  drained (grace, then ``SIGKILL``) so a ``TERM``-trapping grandchild cannot
  outlive the leader, and the guard dies *by that signal* so the provider sees
  exactly what an unguarded ``bash -c`` would have reported.
* **tears the tree down when the provider dies.** The provider starts its tool
  shell in a *new session*, so Hub's process-group teardown cannot reach it;
  when the guard sees its parent disappear (a Stop, or a dying turn) it drains
  the command's group instead of leaving the command orphaned.

Shell fidelity is deliberate: the command runs in the same working directory
with the same environment and descriptors, keeps the ``-c`` command string
verbatim (so a ``bash -c`` that tail-call ``exec``s still does), keeps the
``-e``/``-u``/``-x``/``pipefail`` options the provider passed, keeps ``$0`` equal
to the shell's name, and no output is redirected or buffered by the guard.

Two environment details are load-bearing and measured:

* bash prefers ``~/.bashrc`` over ``BASH_ENV`` when it concludes a remote shell
  daemon started it, which it decides from ``SSH_CLIENT``/``SSH2_CLIENT``. Those
  informational markers are therefore dropped from a guarded provider
  environment (:data:`REMOTE_SHELL_ENV`); ``SSH_CONNECTION``/``SSH_TTY`` do not
  trigger the branch and are left alone.
* bash *does* expand ``~`` in ``BASH_ENV``, and the CLI sets it to
  ``~/.bashrc`` only when the variable is unset. A guarded environment keeps
  that value in :data:`OUTER_BASH_ENV` so the user's startup file still applies
  to the command (``DEFAULT_BASH_ENV``).

The mechanism is enabled per provider only where it was measured to work, and
``CLAUDE_HUB_DISABLE_SHELL_SIGNAL_GUARD=1`` turns it off everywhere.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import shlex
import shutil
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, NoReturn, Optional, Sequence, Set, Tuple

# Hub sets the enable flag and the absolute paths; the hook refuses to run
# without them, so a stray ``BASH_ENV`` can never hijack a shell.
ENABLE_ENV = "CLAUDE_HUB_SHELL_SIGNAL_GUARD"
DISABLE_ENV = "CLAUDE_HUB_DISABLE_SHELL_SIGNAL_GUARD"
ACTIVE_ENV = "CLAUDE_HUB_SHELL_GUARD_ACTIVE"
PYTHON_ENV = "CLAUDE_HUB_SHELL_GUARD_PYTHON"
ENTRY_ENV = "CLAUDE_HUB_SHELL_GUARD_ENTRY"
OUTER_BASH_ENV = "CLAUDE_HUB_SHELL_GUARD_OUTER_BASH_ENV"
DEFAULT_OUTER_ENV = "CLAUDE_HUB_SHELL_GUARD_DEFAULT_BASH_ENV"
HUB_PID_ENV = "CLAUDE_HUB_SHELL_GUARD_HUB_PID"
LOG_ENV = "CLAUDE_HUB_SHELL_GUARD_LOG"

# Tiered synchronous `sleep` guard thresholds (cross-provider BASH_ENV + Claude PreToolUse).
DISABLE_SLEEP_GUARD_ENV = "CLAUDE_HUB_DISABLE_SLEEP_GUARD"
SLEEP_PASS_MAX_SECONDS = 15.0
SLEEP_HINT_MIN_SECONDS = 60.0
SLEEP_HARD_CAP_SECONDS = 300.0
SLEEP_FUNC_ENV = "BASH_FUNC_sleep%%"
SLEEP_GUARD_PPID_ENV = "CLAUDE_HUB_SLEEP_GUARD_PPID"

_SLEEP_DURATION_RE = re.compile(r"^((?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?)([smhdSMHD]?)$")
_SLEEP_UNIT_MULT: Dict[str, float] = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_SHELL_PREFIX_WORDS: frozenset[str] = frozenset(
    {"do", "then", "else", "elif", "!", "time", "command", "builtin", "exec", "nohup", "env"}
)
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")
_HEREDOC_DELIM_RE = re.compile(r"^<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z0-9_.-]+))")

# Exported bash function injected into guarded tool shells (only when the sleep
# guard is enabled). Scoped to the directly guarded tool shell via
# CLAUDE_HUB_SLEEP_GUARD_PPID + BASHPID == $$ so background subshells and
# spawned child daemons/scripts (e.g. `nohup ./daemon.sh &`, `nohup bash -c ... &`)
# are unaffected. Turns off -x/-a for its own internals to preserve bash -x / -a
# fidelity, accumulates milliseconds so `300.5` and `30.5 29.5` are exact,
# prints a one-line [Efficiency Hint] to stderr for 60..300s, and rejects >300s.
_SLEEP_WRAPPER_BODY = """\
() {
  { local _s_xt= _s_ae=;
    case "$-" in *x*) _s_xt=1 ;; esac
    case "$-" in *a*) _s_ae=1 ;; esac
    set +x; set +a; export -n _s_xt _s_ae 2>/dev/null || :; } 2>/dev/null
  local _s_dis="${CLAUDE_HUB_DISABLE_SLEEP_GUARD:-}"
  _s_dis="${_s_dis//[[:space:]]/}"
  local _s_ppid="${CLAUDE_HUB_SLEEP_GUARD_PPID:-}"
  if [ "$_s_dis" = "1" ] || [ "${BASHPID:-$$}" != "$$" ] \\
    || { [ -n "$_s_ppid" ] && [ "${PPID:-}" != "$_s_ppid" ]; }; then
    if [ -n "$_s_ae" ]; then set -a; fi
    { if [ -n "$_s_xt" ]; then set -x; fi; } 2>/dev/null
    command sleep "$@"
    return $?
  fi
  local _s_total_ms=0 _s_arg _s_num _s_mult _s_int _s_frac _s_ok=1 _s_lc
  for _s_arg in "$@"; do
    _s_lc="${_s_arg,,}"
    case "$_s_lc" in
      --) continue ;;
      -*) _s_ok=0; break ;;
      inf|infinity) _s_total_ms=999999000; continue ;;
      *s) _s_num="${_s_lc%s}"; _s_mult=1 ;;
      *m) _s_num="${_s_lc%m}"; _s_mult=60 ;;
      *h) _s_num="${_s_lc%h}"; _s_mult=3600 ;;
      *d) _s_num="${_s_lc%d}"; _s_mult=86400 ;;
      *) _s_num="$_s_lc"; _s_mult=1 ;;
    esac
    case "$_s_num" in
      ""|"."|*[!0-9.]*|*.*.*) _s_ok=0; break ;;
    esac
    case "$_s_num" in
      *.*)
        _s_int="${_s_num%%.*}"
        _s_frac="${_s_num#*.}"
        _s_frac="${_s_frac:0:3}"
        while [ "${#_s_frac}" -lt 3 ]; do _s_frac="${_s_frac}0"; done
        if [ -z "$_s_int" ]; then _s_int=0; fi
        _s_total_ms=$(( _s_total_ms + (10#$_s_int * 1000 + 10#$_s_frac) * _s_mult ))
        ;;
      *)
        _s_total_ms=$(( _s_total_ms + 10#$_s_num * 1000 * _s_mult ))
        ;;
    esac
  done
  if [ "$_s_ok" = "1" ] && [ "$_s_total_ms" -gt 300000 ]; then
    local _s_sec=$(( _s_total_ms / 1000 ))
    printf "%s\\n" "[Efficiency Hint] 避免在对话轮次内长 sleep（${_s_sec}s > 300s）阻塞计费，已拦截；建议改用: claude-hub wait-for --cmd '<检查命令>' --every 30s --timeout 2h --message '<满足后继续做的事>'" >&2
    if [ -n "$_s_ae" ]; then set -a; fi
    { if [ -n "$_s_xt" ]; then set -x; fi; } 2>/dev/null
    return 2
  fi
  if [ "$_s_ok" = "1" ] && [ "$_s_total_ms" -ge 60000 ]; then
    printf "%s\\n" "[Efficiency Hint] 避免在对话轮次内长 sleep 阻塞计费，建议改用: claude-hub wait-for --cmd '...' --every 30s" >&2
  fi
  if [ -n "$_s_ae" ]; then set -a; fi
  { if [ -n "$_s_xt" ]; then set -x; fi; } 2>/dev/null
  command sleep "$@"
}"""


@dataclass(frozen=True)
class SyncSleepMatch:
    """Detected synchronous long ``sleep`` inside a shell command string."""

    seconds: float
    raw_args: Tuple[str, ...]
    suggested_check_cmd: Optional[str] = None


def sleep_guard_disabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """Whether the explicit escape hatch disabled the tiered sleep guard."""
    source = os.environ if environ is None else environ
    return source.get(DISABLE_SLEEP_GUARD_ENV, "").strip() == "1"


def sleep_wrapper_body() -> str:
    """Return the bash exported-function payload for ``BASH_FUNC_sleep%%``."""
    return _SLEEP_WRAPPER_BODY


def parse_sleep_duration_seconds(args: Sequence[str]) -> Optional[float]:
    """Parse GNU/POSIX ``sleep`` arguments into total seconds, or ``None`` if non-numeric."""
    total = 0.0
    found = False
    for raw in args:
        if raw == "--":
            continue
        if raw.startswith("-"):
            return None
        lowered = raw.lower()
        if lowered in ("inf", "infinity"):
            return float("inf")
        match = _SLEEP_DURATION_RE.match(raw)
        if not match:
            return None
        amount = float(match.group(1))
        unit = match.group(2).lower()
        total += amount * _SLEEP_UNIT_MULT[unit]
        found = True
    return total if found else None


def _find_unquoted_heredoc_delimiter(line: str) -> Optional[str]:
    """Return the heredoc delimiter on ``line`` if an unquoted ``<<`` operator exists."""
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\":
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#":
            break
        if ch == "<" and i + 1 < n and line[i + 1] == "<":
            # Skip here-strings (`<<<`).
            if i + 2 < n and line[i + 2] == "<":
                i += 3
                continue
            match = _HEREDOC_DELIM_RE.match(line[i:])
            if match:
                return match.group(1) or match.group(2) or match.group(3)
        i += 1
    return None


def _strip_heredocs(command: str) -> str:
    """Remove heredoc bodies so embedded script text is not mistaken for live commands."""
    lines = command.splitlines()
    out: List[str] = []
    idx = 0
    while idx < len(lines):
        line = lines[idx]
        out.append(line)
        delimiter = _find_unquoted_heredoc_delimiter(line)
        if delimiter is not None:
            idx += 1
            while idx < len(lines) and lines[idx].strip() != delimiter:
                idx += 1
            idx += 1
            continue
        idx += 1
    return "\n".join(out)


def _scan_group_trailing_bg(cleaned: str, pos: int) -> Tuple[bool, int]:
    """Scan past trailing redirections after ``)`` or ``}`` to detect a trailing ``&``.

    Returns ``(is_background, next_index)``. When ``is_background`` is ``True``,
    ``next_index`` points right after the terminating ``&``.
    """
    n = len(cleaned)
    j = pos
    in_single = False
    in_double = False
    escaped = False
    while j < n:
        ch = cleaned[j]
        if escaped:
            escaped = False
            j += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            j += 1
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            j += 1
            continue
        if ch == "\\":
            escaped = True
            j += 1
            continue
        if ch == "'":
            in_single = True
            j += 1
            continue
        if ch == '"':
            in_double = True
            j += 1
            continue
        if ch in (";", "\n", "|", ")", "}", "#"):
            return False, pos
        if ch == "&":
            prev = cleaned[j - 1] if j > 0 else ""
            nxt = cleaned[j + 1] if j + 1 < n else ""
            if prev == ">" or nxt == ">":
                # Redirection (`2>&1`, `&>/dev/null`), keep scanning.
                j += 1
                continue
            if nxt == "&":
                return False, pos
            return True, j + 1
        j += 1
    return False, pos


def _split_shell_segments(command: str) -> List[Tuple[List[str], bool]]:
    """Split a shell command into ``(tokens, is_background)`` segments.

    Handles single/double quotes, backslash escapes, ``#`` comments, compound
    separators (``;``, ``&&``, ``||``, ``|``, ``&``, newlines), and background
    subshells/brace groups with redirections (``( ... ) >/dev/null 2>&1 &``,
    ``{ ...; } &``).
    """
    cleaned = _strip_heredocs(command)
    segments: List[Tuple[List[str], bool]] = []
    tokens: List[str] = []
    buf: List[str] = []
    in_single = False
    in_double = False
    escaped = False
    group_start_idx: List[int] = []
    i = 0
    n = len(cleaned)

    def flush_token() -> None:
        if buf:
            tokens.append("".join(buf))
            buf.clear()

    def flush_segment(is_bg: bool) -> None:
        flush_token()
        if tokens:
            segments.append((list(tokens), is_bg))
            tokens.clear()

    while i < n:
        ch = cleaned[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            else:
                buf.append(ch)
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n and cleaned[i + 1] in ('"', "\\", "$", "`"):
                escaped = True
            elif ch == '"':
                in_double = False
            else:
                buf.append(ch)
            i += 1
            continue

        if ch == "\\":
            escaped = True
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch == "#" and not buf:
            while i < n and cleaned[i] != "\n":
                i += 1
            continue
        if ch in (" ", "\t", "\r"):
            flush_token()
            i += 1
            continue
        if ch == "\n" or ch == ";":
            flush_segment(False)
            i += 1
            continue
        if ch == "(" or (ch == "{" and not buf and not tokens):
            flush_segment(False)
            group_start_idx.append(len(segments))
            i += 1
            continue
        if ch == ")" or (ch == "}" and not buf and group_start_idx):
            flush_segment(False)
            start_idx = group_start_idx.pop() if group_start_idx else len(segments)
            is_bg, next_i = _scan_group_trailing_bg(cleaned, i + 1)
            if is_bg:
                for k in range(start_idx, len(segments)):
                    seg_tokens, _ = segments[k]
                    segments[k] = (seg_tokens, True)
                i = next_i
                continue
            i += 1
            continue
        if ch == "&":
            # Redirects like `2>&1`, `>&2`, `&>` are not background operators.
            prev = cleaned[i - 1] if i > 0 else ""
            nxt = cleaned[i + 1] if i + 1 < n else ""
            if prev == ">" or nxt == ">":
                buf.append(ch)
                i += 1
                continue
            if nxt == "&":
                flush_segment(False)
                i += 2
                continue
            flush_segment(True)
            i += 1
            continue
        if ch == "|":
            nxt = cleaned[i + 1] if i + 1 < n else ""
            flush_segment(False)
            i += 2 if nxt == "|" else 1
            continue
        buf.append(ch)
        i += 1

    flush_segment(False)
    return segments


def _extract_command_and_args(tokens: Sequence[str]) -> Tuple[str, List[str], bool]:
    """Skip leading keywords/env assignments and return ``(cmd, args, has_nohup)``."""
    idx = 0
    has_nohup = False
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "nohup":
            has_nohup = True
            idx += 1
            continue
        if tok in _SHELL_PREFIX_WORDS or _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return "", [], has_nohup
    cmd = tokens[idx]
    args: List[str] = []
    for arg in tokens[idx + 1 :]:
        if arg.startswith((">", "<", "1>", "2>", "&>")):
            break
        args.append(arg)
    return cmd, args, has_nohup


def detect_sync_long_sleep(
    command: str,
    *,
    min_seconds: float = SLEEP_HINT_MIN_SECONDS,
) -> Optional[SyncSleepMatch]:
    """Detect the longest synchronous ``sleep >= min_seconds`` in ``command``.

    Returns ``None`` for short delays (``< min_seconds``, including ``<= 15s``),
    backgrounded daemons (``nohup ... &``, ``sleep 60 &``, ``(sleep 60) &``),
    quoted strings, comments, and heredoc bodies.
    """
    if not command or "sleep" not in command:
        return None
    segments = _split_shell_segments(command)
    best: Optional[SyncSleepMatch] = None
    non_sleep_candidate: Optional[str] = None
    for tokens, is_bg in segments:
        cmd, args, _has_nohup = _extract_command_and_args(tokens)
        if not cmd:
            continue
        base = os.path.basename(cmd)
        if base == "sleep":
            if is_bg:
                continue
            seconds = parse_sleep_duration_seconds(args)
            if seconds is not None and seconds >= min_seconds:
                if best is None or seconds > best.seconds:
                    best = SyncSleepMatch(seconds=seconds, raw_args=tuple(args))
        elif non_sleep_candidate is None:
            cand_tokens = list(tokens)
            while cand_tokens and cand_tokens[0] in (
                "while",
                "until",
                "if",
                "elif",
                "do",
                "then",
                "else",
                "!",
            ):
                cand_tokens.pop(0)
            if cand_tokens and cand_tokens[0] not in ("for", "done", "fi", "true", "false", ":"):
                snippet = " ".join(cand_tokens).strip()
                if snippet:
                    non_sleep_candidate = snippet[:120]
    if best is None:
        return None
    return SyncSleepMatch(
        seconds=best.seconds,
        raw_args=best.raw_args,
        suggested_check_cmd=non_sleep_candidate,
    )


# Every variable the overlay owns. ``apply`` scrubs them when it declines, so an
# ambient guarded environment cannot leave a hook active for a provider that
# was never verified (or that the escape hatch just turned off).
GUARD_ENV_NAMES: tuple[str, ...] = (
    ENABLE_ENV,
    PYTHON_ENV,
    ENTRY_ENV,
    OUTER_BASH_ENV,
    DEFAULT_OUTER_ENV,
    HUB_PID_ENV,
    LOG_ENV,
)

# Providers whose tool shell was measured to source an inherited ``BASH_ENV``
# and to be a direct child of the provider process. ``claude`` / ``codex`` /
# ``cursor`` / ``traex`` are deliberately absent: their shell entry point was not
# measured here, and enabling the guard where the hook never fires would only
# suggest protection that does not exist. ``maso`` never applies -- Hub talks to
# it over HTTP/SSE and spawns no CLI whose tool shell could be guarded.
SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"antigravity"})

# ``BASH_ENV`` the provider itself installs when the variable is unset; kept as
# the outer startup file for the guarded command so the user's shell
# configuration still applies exactly as before.
DEFAULT_BASH_ENV: Dict[str, str] = {"antigravity": "~/.bashrc"}

# bash reads ``$BASH_ENV`` for non-interactive shells *unless* it concludes it
# was started by a remote shell daemon, in which case it reads ``~/.bashrc`` and
# ignores ``BASH_ENV`` entirely (measured: with either marker present the hook
# never ran). Hub itself is usually started over ssh, so those informational
# markers are dropped from a guarded provider's environment: the guard must not
# silently depend on the shape of the ambient environment.
REMOTE_SHELL_ENV: tuple[str, ...] = ("SSH_CLIENT", "SSH2_CLIENT")

# Signals a tool command may send upward as well as receive from a real
# cancellation. ``SIGQUIT`` is included because its default action also kills
# the provider.
GUARDED_SIGNALS: tuple[int, ...] = (
    signal.SIGTERM,
    signal.SIGINT,
    signal.SIGHUP,
    signal.SIGQUIT,
)

# How long a forwarded cancellation or a parent-death teardown may take before
# the guarded group is killed.
FORWARD_GRACE_SECONDS = 2.0
# Loop pacing. Exit and signal delivery wake the loop immediately (``SIGCHLD``
# and the guarded signals are blocked and read synchronously), so this only
# paces the parent-liveness probe.
POLL_SECONDS = 0.05
# Cap for the diagnostic log so a long-lived provider cannot fill the disk.
LOG_MAX_BYTES = 256 * 1024

# Python ignores these for itself at startup; a shell must not inherit that.
_RESET_SIGNALS: tuple[int, ...] = GUARDED_SIGNALS + (signal.SIGPIPE, signal.SIGXFSZ)

_HOOK_HEADER = "# Generated by claude_hub.services.agent_stream.providers.shell_signal_guard."

_HOOK_TEMPLATE = """\
%(header)s
# Sourced through BASH_ENV by the provider's tool shells; do not edit.
#
# This file runs inside the tool shell's own process, so it must leave no trace
# of its own: the command must not see hook variables in its environment
# (``bash -a``), its stderr must not carry hook internals (``bash -x``), and the
# values it rewrites must be exactly the ones the unguarded shell would have.
# ``-x`` would trace the hook into the caller's stderr and ``-a`` would export
# every hook variable into the command's environment, so both are turned off for
# the hook's own work here -- and back on for anything the caller keeps running
# (the command, or the rest of a launcher script). ``-c`` tool shells get them
# reapplied through ``--flags``.
{ _guard_xtrace=; _guard_allexport=; _guard_flags=;
  case "$-" in *x*) _guard_xtrace=1 ;; esac
  case "$-" in *a*) _guard_allexport=1 ;; esac
  set +x; set +a; } 2>/dev/null
if [ -n "${%(active)s:-}" ]; then
  # Nested shell: the outer hook already did the work, but this shell still has
  # to keep the options it was started with. The assignments above ran while
  # ``-a`` was still on, so they have to be un-exported first.
  { export -n _guard_xtrace _guard_allexport _guard_flags 2>/dev/null || :
    if [ -n "$_guard_allexport" ]; then set -a; fi
    if [ -n "$_guard_xtrace" ]; then set -x; fi
    return 0; } 2>/dev/null
fi
_guard_outer="${%(outer)s:-}"
_guard_default="${%(default)s:-}"
_guard_disable="${%(disable)s:-}"
# ``disabled()`` strips whitespace, so ``" 1 "`` must open the escape hatch here
# too.
_guard_disable="${_guard_disable//[[:space:]]/}"
# A generated hook must never source another generated hook. An inherited
# BASH_ENV can name a hook left by an earlier release, and sourcing it would let
# it source itself through OUTER_BASH_ENV until bash overflows its stack. The
# name alone is no proof -- a user file may live in a directory with that name --
# so the first line has to carry the generator's marker too.
case "$_guard_outer" in
  */shell_signal_guard/hook-*)
    _guard_head=
    if [ -f "$_guard_outer" ]; then
      IFS= read -r _guard_head < "$_guard_outer" 2>/dev/null || :
    fi
    case "$_guard_head" in
      "%(header)s"*) _guard_outer= ;;
    esac
    ;;
esac
# ``~`` is expanded with bash's own rules -- ``$HOME``, or the password database
# when HOME is unset -- in a subshell, so the value exported to the command stays
# literal while the file the hook sources is the one bash itself would have read
# (``${HOME:-}/x`` would silently become ``/x`` and skip the file).
_guard_outer_file="$_guard_outer"
case "$_guard_outer_file" in
  "~/"*) _guard_outer_file="$(exec 2>/dev/null; printf '%%s' ~/"${_guard_outer_file:2}")" ;;
esac
_guard_command="${BASH_EXECUTION_STRING:-}"
if [ -z "$_guard_command" ]; then
  # Not a `-c` command: behave like the provider's own startup file and stay
  # inert. Only an explicitly inherited BASH_ENV is applied here; the
  # provider's implicit default belongs to *tool shells*, and sourcing it in a
  # launcher script would re-run the user's interactive shell setup on every
  # launch (this host's ~/.bashrc rewrites PATH and the proxy variables, which
  # would clobber the environment Hub set for the session). BASH_ENV is
  # deliberately left pointing at this hook: a launcher script execs the
  # provider CLI, and replacing it here would carry the replaced value into
  # every tool shell and silently disable the guard.
  # These three were assigned while ``-a`` was still on, so they are exported:
  # un-export them *before* the startup file runs, or subprocesses it starts
  # would inherit hook internals.
  export -n _guard_xtrace _guard_allexport _guard_flags 2>/dev/null || :
  if [ -n "$_guard_allexport" ]; then set -a; fi
  if [ -n "$_guard_outer_file" ] && [ -f "$_guard_outer_file" ]; then . "$_guard_outer_file"; fi
  export -n _guard_outer _guard_default _guard_disable _guard_head \\
    _guard_outer_file _guard_command 2>/dev/null || :
  # Give the script back the shell options it started with. The group's stderr is
  # discarded so re-enabling ``-x`` cannot trace this restore (or the ``return``
  # that follows it) into the script's own stderr.
  { if [ -n "$_guard_xtrace" ]; then set -x; fi; return 0; } 2>/dev/null
fi
# ``_guard_startup_value`` is what the unguarded shell would have exported (the
# literal, ``~`` included); ``_guard_startup`` is the same file for ``[ -f ]``.
_guard_startup="$_guard_outer_file"
_guard_startup_value="$_guard_outer"
if [ -z "$_guard_startup" ]; then
  _guard_startup="$_guard_default"
  _guard_startup_value="$_guard_default"
  case "$_guard_startup" in
    "~/"*) _guard_startup="$(exec 2>/dev/null; printf '%%s' ~/"${_guard_startup:2}")" ;;
  esac
fi
if [ -n "$_guard_startup" ] && [ "$_guard_startup" = "${BASH_SOURCE[0]}" ]; then
  _guard_startup=; _guard_startup_value=
fi
if [ "$_guard_disable" = "1" ] || [ "${%(enable)s:-}" != "1" ] \\
  || [ ! -x "${%(python)s:-}" ] || [ ! -f "${%(entry)s:-}" ]; then
  # Fail open exactly as the provider behaved before the hook existed: put the
  # provider's own BASH_ENV back *before* sourcing it (the startup file must see
  # the value it would have seen), let the file keep a BASH_ENV it exports
  # itself, then run the command directly.
  if [ -n "$_guard_startup_value" ]; then export BASH_ENV="$_guard_startup_value"; else unset BASH_ENV; fi
  export -n _guard_xtrace _guard_allexport _guard_flags 2>/dev/null || :
  if [ -n "$_guard_allexport" ]; then set -a; fi
  if [ -n "$_guard_startup" ] && [ -f "$_guard_startup" ]; then . "$_guard_startup"; fi
  export -n _guard_outer _guard_default _guard_disable _guard_head \\
    _guard_outer_file _guard_command _guard_startup _guard_startup_value 2>/dev/null || :
  2>/dev/null || :
  { if [ -n "$_guard_xtrace" ]; then set -x; fi; return 0; } 2>/dev/null
fi
if [ -n "$_guard_allexport" ]; then _guard_flags="$_guard_flags -a"; fi
for _guard_flag in e u f C; do
  case "$-" in *"$_guard_flag"*) _guard_flags="$_guard_flags -$_guard_flag" ;; esac
done
if [ -n "$_guard_xtrace" ]; then _guard_flags="$_guard_flags -x"; fi
if shopt -q -o pipefail 2>/dev/null; then _guard_flags="$_guard_flags -o pipefail"; fi
export %(active)s=1
if [ -n "$_guard_startup_value" ]; then export BASH_ENV="$_guard_startup_value"; else unset BASH_ENV; fi
# ``$0`` and ``$@`` are already the shell's own positional parameters here, so
# pass them through: a ``bash -c`` invoked with extra arguments must see them
# exactly as it would without the guard.
  export -n _guard_xtrace _guard_allexport _guard_flags _guard_outer _guard_default _guard_disable \\
    _guard_head _guard_outer_file _guard_command _guard_startup _guard_startup_value _guard_flag 2>/dev/null || :
exec "${%(python)s}" -I -S "${%(entry)s}" --shell "${BASH:-/bin/bash}" \\
  --flags "${_guard_flags}" --arg0 "$0" --command "$_guard_command" -- "$@"
"""


class _Forwarding:
    """The single cancellation the guard may have to escalate."""

    __slots__ = ("signal", "deadline", "killed")

    def __init__(self) -> None:
        self.signal = 0
        self.deadline = 0.0
        self.killed = False


def supported(agent_type: str) -> bool:
    """Whether the guard should be enabled for ``agent_type``.

    Only providers whose tool shell was measured to honor an inherited
    ``BASH_ENV`` are listed; see :data:`SUPPORTED_PROVIDERS`.
    """

    return agent_type in SUPPORTED_PROVIDERS


def disabled(environ: Mapping[str, str]) -> bool:
    """Whether the explicit escape hatch turned the guard off."""

    return environ.get(DISABLE_ENV, "").strip() == "1"


def available() -> bool:
    """Whether this interpreter and platform can run the guard.

    ``signal.sigtimedwait`` supplies the sender pid that distinguishes an
    upward misfire from a real cancellation, and ``os.posix_spawn`` sets the
    child's process group and signal mask without running Python between
    ``fork`` and ``exec``.
    """

    if os.name != "posix":
        return False
    return hasattr(signal, "sigtimedwait") and hasattr(os, "posix_spawn")


def entry_path() -> str:
    """Absolute path of this module, for the hook to execute."""

    return os.path.abspath(__file__)


def hook_text() -> str:
    """Bash hook source, parameterized only by the environment variable names."""

    return _HOOK_TEMPLATE % {
        "header": _HOOK_HEADER,
        "active": ACTIVE_ENV,
        "disable": DISABLE_ENV,
        "enable": ENABLE_ENV,
        "python": PYTHON_ENV,
        "entry": ENTRY_ENV,
        "outer": OUTER_BASH_ENV,
        "default": DEFAULT_OUTER_ENV,
    }


def hook_name(text: Optional[str] = None) -> str:
    """Content-addressed file name of the generated hook."""

    payload = hook_text() if text is None else text
    return f"hook-{hashlib.sha256(payload.encode('utf-8')).hexdigest()[:12]}.sh"


def is_guard_hook(path: str) -> bool:
    """Whether ``path`` names a hook this module generates.

    Used for two safety properties: an inherited ``BASH_ENV`` that already
    points at a hook must be unwrapped (never chained onto itself, which would
    make bash source it recursively), and a declined overlay must not leave such
    a path behind in a provider's environment.

    A user file that merely happens to be called ``hook-something.sh`` below a
    ``shell_signal_guard`` directory must not be mistaken for ours, so the name
    has to be content-addressed (``hook-<12 hex>.sh``) *and* either be the
    current build's name or start with the generated header. A hook file that
    cannot be read is not treated as one: it cannot be sourced either.
    """

    if not path:
        return False
    normalized = path.rstrip("/")
    name = os.path.basename(normalized)
    if not (name.startswith("hook-") and name.endswith(".sh")):
        return False
    digest = name[len("hook-") : -len(".sh")]
    if len(digest) != 12 or any(char not in "0123456789abcdef" for char in digest):
        return False
    if name == hook_name():
        return True
    try:
        if not os.path.isfile(normalized):
            # Missing, a directory, or a FIFO/device: never open those from a
            # spawn path (``open`` on a FIFO blocks until a writer appears).
            return False
        with open(normalized, encoding="utf-8", errors="replace") as handle:
            return handle.readline(len(_HOOK_HEADER) + 1).startswith(_HOOK_HEADER)
    except OSError:
        return False


def _hook_dir(environ: Mapping[str, str], runtime_home: Optional[Path]) -> Path:
    """Runtime directory for the generated hook.

    The caller's runtime home wins (so a linked-worktree backend keeps its own
    state), then ``CLAUDE_HUB_HOME``, then the live home. Nothing here touches
    the workspace state tree.
    """

    if runtime_home is not None:
        base = Path(runtime_home)
    else:
        home = environ.get("CLAUDE_HUB_HOME", "").strip()
        base = Path(home).expanduser() if home else Path.home() / ".claude_hub"
    # ``BASH_ENV`` must be absolute: a provider may run a tool shell from any
    # working directory, and a relative hook path would silently stop resolving.
    return Path(os.path.abspath(base)) / "runtime" / "shell_signal_guard"


def hook_path(
    environ: Optional[Mapping[str, str]] = None,
    runtime_home: Optional[Path] = None,
) -> Optional[str]:
    """Write the hook (content-addressed) and return its path.

    Returns ``None`` when the hook cannot be written, so the caller leaves the
    provider's environment untouched instead of pointing ``BASH_ENV`` at a
    missing file.
    """

    source_env = os.environ if environ is None else environ
    text = hook_text()
    name = hook_name(text)
    directory = _hook_dir(source_env, runtime_home)
    path = directory / name
    try:
        if not path.exists():
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            staging = directory / f".{name}.{os.getpid()}.tmp"
            handle = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o700)
            try:
                os.write(handle, text.encode("utf-8"))
            finally:
                os.close(handle)
            os.replace(staging, path)
    except OSError:
        return None
    return str(path)


def guard_env(
    agent_type: str,
    environ: Optional[Mapping[str, str]] = None,
    *,
    hub_pid: Optional[int] = None,
    runtime_home: Optional[Path] = None,
) -> Dict[str, str]:
    """Environment overlay that installs the guard for ``agent_type``.

    Returns an empty mapping when the guard is disabled, the provider was not
    verified, the platform lacks the required primitives, or the hook cannot be
    written. Callers apply the result through :func:`apply`.
    """

    source_env = os.environ if environ is None else environ
    if disabled(source_env) or not supported(agent_type) or not available():
        return {}
    if not sys.executable:
        return {}
    hook = hook_path(source_env, runtime_home)
    if hook is None:
        return {}
    overlay = {
        ENABLE_ENV: "1",
        "BASH_ENV": hook,
        PYTHON_ENV: sys.executable,
        ENTRY_ENV: entry_path(),
        HUB_PID_ENV: str(os.getpid() if hub_pid is None else hub_pid),
    }
    # Two different startup files, deliberately kept apart. ``outer`` is what
    # the environment already asked for and must keep applying to *every* shell
    # the provider starts. ``default`` is the provider's own implicit
    # ``~/.bashrc``: it belongs to ``-c`` tool shells only, because sourcing it
    # inside a launcher script would re-run the user's interactive shell setup
    # and clobber the environment Hub set for the session.
    outer = source_env.get("BASH_ENV", "").strip()
    if is_guard_hook(outer):
        # A hook left by an earlier version: inherit what it wrapped instead of
        # chaining onto it (a hook that sources a hook can recurse forever).
        outer = source_env.get(OUTER_BASH_ENV, "").strip()
        if is_guard_hook(outer):
            outer = ""
    if outer == hook:
        outer = ""
    if outer:
        overlay[OUTER_BASH_ENV] = outer
    default = DEFAULT_BASH_ENV.get(agent_type, "")
    if default and default != outer:
        overlay[DEFAULT_OUTER_ENV] = default
    # Absorbed and forwarded signals must be observable in production, not only
    # in a hand-run experiment: the guard has no other channel back to Hub.
    if not source_env.get(LOG_ENV, "").strip():
        overlay[LOG_ENV] = str(Path(hook).parent.parent.parent / "logs" / "shell-signal-guard.log")
    return overlay


def _scrub(env: Dict[str, str]) -> None:
    """Remove every trace of the guard from ``env``.

    Called when :func:`apply` declines, so a provider that was never verified
    (or that the escape hatch just disabled) cannot inherit a live hook from an
    ambient guarded environment and run it while Hub reports the guard off.
    """

    hooked = is_guard_hook(env.get("BASH_ENV", ""))
    wrapped = env.get(OUTER_BASH_ENV, "").strip()
    for name in GUARD_ENV_NAMES:
        env.pop(name, None)
    env.pop(ACTIVE_ENV, None)
    if env.get(SLEEP_FUNC_ENV) == _SLEEP_WRAPPER_BODY:
        env.pop(SLEEP_FUNC_ENV, None)
    env.pop(SLEEP_GUARD_PPID_ENV, None)
    if hooked:
        # The hook was wrapping the provider's own startup file. Restore that
        # file instead of dropping it: declining the overlay must not change how
        # the provider's shells start, it must only stop the guard.
        if wrapped and not is_guard_hook(wrapped):
            env["BASH_ENV"] = wrapped
        else:
            env.pop("BASH_ENV", None)


def apply(
    env: Dict[str, str],
    agent_type: str,
    environ: Optional[Mapping[str, str]] = None,
    *,
    hub_pid: Optional[int] = None,
    runtime_home: Optional[Path] = None,
) -> bool:
    """Install the guard into a provider's spawn environment.

    Drops :data:`REMOTE_SHELL_ENV` first so bash cannot divert its startup file
    from ``BASH_ENV`` to ``~/.bashrc`` and quietly skip the hook, and clears a
    stale :data:`ACTIVE_ENV` that would otherwise disable the hook inside a
    provider started from an already-guarded shell. Returns ``True`` when the
    guard was installed.
    """

    source_env = env if environ is None else environ
    overlay = guard_env(agent_type, source_env, hub_pid=hub_pid, runtime_home=runtime_home)
    if not overlay:
        _scrub(env)
        return False
    for name in REMOTE_SHELL_ENV:
        env.pop(name, None)
    env.pop(ACTIVE_ENV, None)
    env.pop(OUTER_BASH_ENV, None)
    env.pop(DEFAULT_OUTER_ENV, None)
    env.update(overlay)
    return True


def _log(message: str) -> None:
    """Append one bounded diagnostic line to the guard log, if configured."""

    path = os.environ.get(LOG_ENV, "").strip()
    if not path:
        return
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} pid={os.getpid()} {message}\n"
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        if os.path.exists(path) and os.path.getsize(path) > LOG_MAX_BYTES:
            os.replace(path, f"{path}.1")
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass


def _killpg(pgid: int, signum: int) -> bool:
    """Signal a process group, tolerating an already-empty group."""

    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, signum)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    return True


def _group_alive(pgid: int) -> bool:
    """Whether any process is still in ``pgid`` (signal 0 probe)."""

    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _authority_pids(parent_pid: int) -> Set[int]:
    """Senders whose signal is a legitimate cancellation, not a misfire.

    ``0`` is the kernel (``si_pid`` is unset for kernel-generated signals), the
    parent is the provider that spawned the tool shell, and Hub is the process
    that signals the provider. Anything else is treated as an upward misfire:
    dropping an unexpected cancellation is recoverable (the command keeps
    running and the user can stop again), whereas honoring a misfire is the bug
    this guard exists to prevent.
    """

    authorities = {0, parent_pid}
    raw = os.environ.get(HUB_PID_ENV, "").strip()
    if raw.isdigit():
        authorities.add(int(raw))
    return authorities


def _spawn(
    shell: str,
    command: str,
    flags: Sequence[str],
    restore_mask: Iterable[int],
    arg0: Optional[str] = None,
    extra: Sequence[str] = (),
) -> int:
    """Start the guarded command in its own process group.

    ``setsigmask`` restores the mask the tool shell had before the guard blocked
    its own signals, ``setsigdef`` resets the guarded signals (and Python's
    ignored ``SIGPIPE``) so no inherited disposition leaks into the command,
    ``setpgroup=0`` makes the child its own group leader so a forwarded
    cancellation reaches every descendant, and ``arg0``/``extra`` keep ``$0`` and
    ``$1..$n`` identical to an unguarded ``bash -c``.

    ``bash -c`` takes ``$0`` from the argv element *after* the command string,
    not from ``argv[0]``, so ``arg0`` is appended as that name slot and
    ``argv[0]`` stays the shell path. The hook always supplies it (it is the
    tool shell's own ``$0``), which reproduces both shapes: with a name
    (``bash -c cmd name a``) and without one (``bash -c cmd``, where ``$0`` is
    the invocation name). A direct caller that passes ``extra`` without ``arg0``
    gets the shell path as the name slot, so ``extra[0]`` is ``$1`` and not
    ``$0``.
    """

    name_slot = arg0 if arg0 is not None else (shell if extra else None)
    argv = [shell, *flags, "-c", command]
    if name_slot is not None:
        argv.append(name_slot)
    argv.extend(extra)
    child_env = dict(os.environ)
    if not sleep_guard_disabled(child_env) and os.path.basename(shell) == "bash":
        child_env[SLEEP_FUNC_ENV] = _SLEEP_WRAPPER_BODY
        child_env[SLEEP_GUARD_PPID_ENV] = str(os.getpid())
    return os.posix_spawn(
        shell,
        argv,
        child_env,
        setsigdef=list(_RESET_SIGNALS),
        setsigmask=list(restore_mask),
        setpgroup=0,
    )


def _take_foreground(child: int) -> Optional[int]:
    """Hand the controlling terminal to the guarded group, if we own it.

    Returns the process group to restore afterwards, or ``None`` when there is
    no terminal to hand over. ``tcsetpgrp`` from a *background* process group
    raises ``SIGTTOU``, whose default action stops the caller for good, so the
    terminal is only reassigned when this process is already the foreground
    group; ``SIGTTOU`` is blocked around the call and the previous group is
    restored by :func:`_restore_foreground` when the command finishes.
    """

    try:
        if not os.isatty(0):
            return None
        previous = os.tcgetpgrp(0)
        if previous != os.getpgrp():
            # Background group: the terminal is not ours to reassign.
            return None
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
        try:
            os.tcsetpgrp(0, child)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    except (OSError, AttributeError):
        return None
    return previous


def _restore_foreground(previous: Optional[int]) -> None:
    """Give the controlling terminal back to ``previous``; never raise."""

    if previous is None:
        return
    try:
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTTOU})
        try:
            os.tcsetpgrp(0, previous)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
    except (OSError, AttributeError):
        return


def _await_child(child: int, deadline: float) -> Optional[int]:
    """Reap ``child`` before ``deadline``; ``None`` when it is still running."""

    while True:
        done, status = os.waitpid(child, os.WNOHANG)
        if done == child:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_SECONDS)


def _drain_group(child: int, signum: int, deadline: Optional[float] = None) -> Optional[int]:
    """Terminate the guarded group and reap the leader.

    The leader is signalled first; descendants that trap or ignore the signal
    would otherwise outlive it, so the group is polled to empty and then
    ``SIGKILL``ed, mirroring what ``ProcessSession`` does for a provider group.

    The whole group shares one ``FORWARD_GRACE_SECONDS`` budget. Waiting only on
    the leader would cut that budget short: for a multi-command tool call
    (``worker.py; echo AFTER``) the shell leader dies on ``SIGTERM`` within
    milliseconds while a grandchild is still running its own cleanup handler.
    ``deadline`` carries a budget that is already running (a cancellation that
    was forwarded before the provider died), so the two never stack.
    """

    if deadline is None:
        deadline = time.monotonic() + FORWARD_GRACE_SECONDS
    _killpg(child, signum)
    status = _await_child(child, deadline)
    if status is None:
        _killpg(child, signal.SIGKILL)
        _, status = os.waitpid(child, 0)
    while time.monotonic() < deadline and _group_alive(child):
        time.sleep(POLL_SECONDS)
    if _group_alive(child):
        _log(f"group {child} survived {signum}; SIGKILL")
        _killpg(child, signal.SIGKILL)
        kill_deadline = time.monotonic() + FORWARD_GRACE_SECONDS
        while time.monotonic() < kill_deadline and _group_alive(child):
            time.sleep(POLL_SECONDS)
    return status


def _die_by_signal(signum: int) -> None:
    """Finish the way an unguarded ``bash -c`` would: killed by ``signum``.

    ``signal.signal`` rejects the uncatchable signals (``SIGKILL`` raises
    ``EINVAL``), so the disposition change is best-effort and the self-signal is
    always attempted; otherwise a ``SIGKILL``ed command would be reported as an
    exit status of ``137`` instead of a signalled death.

    The order matters: the default disposition has to be in place *before* the
    signal is unblocked. Unblocking first delivers a pending ``SIGINT`` to
    Python's ``KeyboardInterrupt`` handler and prints a traceback into the tool
    command's stderr instead of dying quietly by the signal.
    """

    try:
        signal.signal(signum, signal.SIG_DFL)
    except (OSError, ValueError):
        pass
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signum})
    except (OSError, ValueError):
        pass
    try:
        os.kill(os.getpid(), signum)
    except OSError:
        return
    # A default-ignored signal would return here; give the default action time
    # to land so the caller-visible status stays a signalled death.
    time.sleep(POLL_SECONDS)


def _exec_unwrapped(
    shell: str,
    command: str,
    flags: Sequence[str] = (),
    restore_mask: Optional[Iterable[int]] = None,
    arg0: Optional[str] = None,
    extra: Sequence[str] = (),
) -> NoReturn:
    """Fall back to the pre-guard behavior: run the command directly.

    Python's own dispositions (ignored ``SIGPIPE``, ignored ``SIGXFSZ``) and the
    guard's blocked signals must not leak into the command, so the dispositions
    are reset and the signal mask is put back to what the caller had before the
    guard blocked anything (``restore_mask``, not an empty set: a signal the
    caller had deliberately blocked stays blocked). ``None`` leaves the mask
    untouched, for callers that never blocked anything.
    """

    for signum in _RESET_SIGNALS:
        try:
            signal.signal(signum, signal.SIG_DFL)
        except (OSError, ValueError):
            pass
    if restore_mask is not None:
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, list(restore_mask))
        except (OSError, ValueError):
            pass
    name_slot = arg0 if arg0 is not None else (shell if extra else None)
    argv = [shell, *flags, "-c", command]
    if name_slot is not None:
        argv.append(name_slot)
    argv.extend(extra)
    dash_argv = ["/bin/sh", "-c", command]
    if name_slot is not None:
        dash_argv.append(name_slot)
    dash_argv.extend(extra)
    try:
        os.execv(shell, argv)
    except OSError:
        # ``/bin/sh`` is dash on most Linux hosts and rejects bash-only options
        # such as ``-o pipefail`` (exit 2), so the fallback carries only what
        # POSIX guarantees: the command and its positional parameters.
        os.execv("/bin/sh", dash_argv)
    raise AssertionError("unreachable")


def run(
    shell: str,
    command: str,
    flags: Sequence[str] = (),
    arg0: Optional[str] = None,
    extra: Sequence[str] = (),
) -> int:
    """Guard ``command`` run by ``shell``; return the status Hub should report."""

    mask = set(GUARDED_SIGNALS) | {signal.SIGCHLD}
    previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, mask)
    try:
        return _run_blocked(shell, command, flags, mask, previous_mask, arg0, extra)
    finally:
        # Every child inherits this mask, so it must not outlive the guard in a
        # process that keeps running (the status-reporting exit paths above).
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        except (OSError, ValueError):  # pragma: no cover - defensive
            pass


def _run_blocked(
    shell: str,
    command: str,
    flags: Sequence[str],
    mask: Set[int],
    previous_mask: Iterable[int],
    arg0: Optional[str] = None,
    extra: Sequence[str] = (),
) -> int:
    parent_pid = os.getppid()
    if parent_pid <= 1:
        # The provider died before the guard started, which means the turn was
        # cancelled during guard startup. Running the command anyway would
        # execute a cancelled tool call as an orphan that nothing can supervise,
        # so report a cancelled status (as ``bash -c`` would for a signalled
        # child) and exit.
        _log("provider already gone before startup; command not run")
        return 128 + signal.SIGTERM
    authorities = _authority_pids(parent_pid)
    try:
        child = _spawn(shell, command, flags, previous_mask, arg0, extra)
    except OSError as exc:
        _log(f"spawn failed ({exc!r}); running the command without the guard")
        _exec_unwrapped(shell, command, flags, previous_mask, arg0, extra)
    previous_foreground = _take_foreground(child)
    _log(f"guarded child={child} shell={shell} parent={parent_pid} flags={list(flags)}")
    forwarding = _Forwarding()
    status: Optional[int] = None
    torn_down = False
    try:
        while True:
            done, wait_status = os.waitpid(child, os.WNOHANG)
            if done == child:
                status = wait_status
                break
            current_parent = os.getppid()
            if current_parent != parent_pid:
                # The provider is gone (Stop, restart, or an unrelated exit). Its
                # tool session outlives it by design, so drain the group here
                # instead of orphaning the command.
                _log(f"parent {parent_pid} -> {current_parent}; draining group {child}")
                status = _drain_group(
                    child,
                    signal.SIGTERM,
                    forwarding.deadline if forwarding.signal else None,
                )
                torn_down = True
                break
            if forwarding.signal and not forwarding.killed:
                if time.monotonic() >= forwarding.deadline:
                    _log(f"forwarded {forwarding.signal} grace expired; SIGKILL group {child}")
                    _killpg(child, signal.SIGKILL)
                    forwarding.killed = True
            try:
                info = signal.sigtimedwait(mask, POLL_SECONDS)
            except OSError as exc:
                if exc.errno in (errno.EAGAIN, errno.EINTR):
                    continue
                raise
            if info is None:
                # ``sigtimedwait`` returns ``None`` when the timeout expires.
                continue
            signum = info.si_signo
            if signum == signal.SIGCHLD:
                # A child state change: the next iteration reaps it.
                continue
            sender = info.si_pid or 0
            if sender in authorities:
                _log(f"downward signal {signum} from {sender}; forwarding to group {child}")
                _killpg(child, signum)
                if not forwarding.signal:
                    forwarding.signal = signum
                    forwarding.deadline = time.monotonic() + FORWARD_GRACE_SECONDS
            else:
                _log(f"upward signal {signum} from {sender} absorbed; command keeps running")
        if status is None:  # pragma: no cover - every break path sets it
            return 1
        if forwarding.signal and _group_alive(child):
            # The leader exited on the forwarded signal while a descendant ignored
            # it; a cancelled command must not keep running, but it gets the same
            # grace budget the leader did before ``SIGKILL``.
            while time.monotonic() < forwarding.deadline and _group_alive(child):
                time.sleep(POLL_SECONDS)
            if _group_alive(child):
                _log(f"group {child} survived forwarded {forwarding.signal}; SIGKILL")
                _killpg(child, signal.SIGKILL)
                deadline = time.monotonic() + FORWARD_GRACE_SECONDS
                while time.monotonic() < deadline and _group_alive(child):
                    time.sleep(POLL_SECONDS)
        code = os.waitstatus_to_exitcode(status)
        if code < 0 and not torn_down:
            # Hand the terminal back *before* dying: ``_die_by_signal`` never
            # returns, so the ``finally`` below would leave the controlling
            # terminal pointing at the dead child's process group.
            _restore_foreground(previous_foreground)
            previous_foreground = None
            _die_by_signal(-code)
        if code < 0:
            return 128 - code
        return code
    finally:
        _restore_foreground(previous_foreground)


def main(argv: Optional[Iterable[str]] = None) -> int:
    """Entry point used by the generated ``BASH_ENV`` hook.

    Fails open: unless the guard is enabled and a ``-c`` command is present, the
    shell runs the command directly, so a misconfigured hook degrades to
    pre-guard behavior instead of breaking the tool shell.
    """

    arguments = list(sys.argv[1:] if argv is None else argv)
    shell = "/bin/sh"
    command = ""
    arg0: Optional[str] = None
    flags: list[str] = []
    extra: list[str] = []
    index = 0
    while index < len(arguments):
        key = arguments[index]
        if key == "--":
            # Everything after ``--`` is the shell's own ``$1..$n``.
            extra = arguments[index + 1 :]
            break
        if index + 1 >= len(arguments):
            break
        value = arguments[index + 1]
        if key == "--shell":
            shell = value
        elif key == "--command":
            command = value
        elif key == "--flags":
            flags = shlex.split(value)
        elif key == "--arg0":
            arg0 = value
        index += 2
    if not command:
        return 0
    if os.environ.get(ENABLE_ENV, "").strip() != "1" or disabled(os.environ):
        _exec_unwrapped(shell, command, flags, None, arg0, extra)
    resolved = shell if os.path.exists(shell) else shutil.which(shell)
    if resolved is None:
        # The requested shell is gone. ``/bin/sh`` may be dash, which rejects the
        # bash-only options the hook passes, so the command runs there with no
        # options at all; nothing has been blocked yet, so the caller's signal
        # mask is left alone.
        _exec_unwrapped("/bin/sh", command, (), None, arg0, extra)
    return run(resolved, command, flags, arg0, extra)


if __name__ == "__main__":
    sys.exit(main())
