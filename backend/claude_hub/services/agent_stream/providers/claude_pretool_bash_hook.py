"""Claude Code ``PreToolUse`` Bash hook for tiered synchronous ``sleep`` interception.

Reads Claude Code's standard PreToolUse JSON payload from ``stdin``::

    {"tool_name": "Bash", "tool_input": {"command": "sleep 120 && ..."}}

Behavior:
* ``sleep <= 15s`` (and any ``sleep < 60s``): exits ``0`` silently.
* Background daemons (``nohup ... &``, ``sleep 60 &``, ``(sleep 120) &``): exits ``0`` silently.
* Standalone synchronous ``sleep >= 60s``: prints an actionable ``claude-hub wait-for``
  replacement to ``stderr`` and exits ``2`` (Claude Code PreToolUse block-and-feedback).
* Malformed/non-Bash inputs or ``CLAUDE_HUB_DISABLE_SLEEP_GUARD=1``: fails open (exit ``0``).
"""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, TextIO

if __name__ == "__main__":
    # Drop the providers/ script directory from sys.path so sibling modules
    # (e.g. providers/cursor_sdk.py) cannot shadow installed third-party packages.
    _script_dir = str(Path(__file__).resolve().parent)
    sys.path = [p for p in sys.path if os.path.realpath(p or ".") != _script_dir]
    _backend_root = str(Path(__file__).resolve().parents[4])
    if _backend_root not in sys.path:
        sys.path.insert(0, _backend_root)

from claude_hub.services.agent_stream.providers.shell_signal_guard import (
    SLEEP_HINT_MIN_SECONDS,
    detect_sync_long_sleep,
    sleep_guard_disabled,
)

HOOK_EXIT_BLOCK = 2


def build_pretool_bash_hook_settings(python_executable: Optional[str] = None) -> Dict[str, Any]:
    """Return a Claude Code ``settings.json`` hooks fragment registering this guard."""
    py = python_executable or sys.executable or "python3"
    script_path = str(Path(__file__).resolve())
    cmd = f"{shlex.quote(py)} {shlex.quote(script_path)}"
    return {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": cmd,
                        }
                    ],
                }
            ]
        }
    }


def evaluate_pretool_payload(
    payload: Any,
    *,
    environ: Optional[Mapping[str, str]] = None,
    min_seconds: float = SLEEP_HINT_MIN_SECONDS,
) -> tuple[int, str]:
    """Inspect one PreToolUse payload and return ``(exit_code, stderr_message)``."""
    if sleep_guard_disabled(environ):
        return 0, ""
    if not isinstance(payload, dict):
        return 0, ""
    tool_name = payload.get("tool_name")
    if not isinstance(tool_name, str) or tool_name.lower() != "bash":
        return 0, ""
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return 0, ""
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return 0, ""

    match = detect_sync_long_sleep(command, min_seconds=min_seconds)
    if match is None:
        return 0, ""

    seconds_label = int(match.seconds) if match.seconds.is_integer() else round(match.seconds, 1)
    suggested_cmd = match.suggested_check_cmd or "<shell condition command>"
    message = (
        f"[Blocked by Claude Hub PreToolUse Hook] Synchronous `sleep {seconds_label}s` "
        "(>= 60s) blocks the active turn and wastes tokens/wall-clock time.\n"
        "Use native zero-token async wait instead:\n"
        f"  claude-hub wait-for --cmd {suggested_cmd!r} --every 30s --timeout 2h "
        "--message '<what to do once the condition is met>'\n"
        "(Short delays <= 15s and background `nohup ... &` daemons pass through unaffected; "
        "set CLAUDE_HUB_DISABLE_SLEEP_GUARD=1 only if an explicit long sync sleep is unavoidable.)"
    )
    return HOOK_EXIT_BLOCK, message


def main(
    *,
    stdin: Optional[TextIO] = None,
    stderr: Optional[TextIO] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> int:
    """CLI entrypoint for Claude Code ``PreToolUse`` Bash hook."""
    in_stream = sys.stdin if stdin is None else stdin
    err_stream = sys.stderr if stderr is None else stderr
    env = os.environ if environ is None else environ
    if sleep_guard_disabled(env):
        return 0
    try:
        raw = in_stream.read()
    except OSError:
        return 0
    if not raw or not raw.strip():
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0
    code, message = evaluate_pretool_payload(payload, environ=env)
    if message:
        print(message, file=err_stream)
    return code


if __name__ == "__main__":
    sys.exit(main())
