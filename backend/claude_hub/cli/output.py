"""Output rendering helpers for the CLI.

Dependency-free: human output is a simple aligned table (lists of dicts) or
``key: value`` lines (single dict). ``--json`` emits indented JSON.

Human text output over :data:`DEFAULT_MAX_TEXT_CHARS` (8 KiB) is bounded to
head + tail by default, with the complete payload saved to a private
(``0o600``) file under ``/tmp`` and an inline pointer showing ``rg``/``sed``
slicing commands. Pass ``--full`` or ``--json`` to bypass truncation.
"""

from __future__ import annotations

import json
import os
import re
import time
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, List, Mapping, Optional, Sequence

MAX_CELL_WIDTH = 60
DEFAULT_MAX_TEXT_CHARS = 8192
DEFAULT_HEAD_CHARS = 4096
DEFAULT_TAIL_CHARS = 4096

# Match ANSI escape sequences (CSI/SGR etc.) so they can be stripped from cells.
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# Match any run of whitespace (incl. tab/newline) plus C0/C1 control chars.
_WS_AND_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")

_FULL_OUTPUT: ContextVar[bool] = ContextVar("claude_hub_cli_full_output", default=False)


def set_full_output(enabled: bool) -> Token[bool]:
    """Set whether human text output bypasses the default 8KB head/tail cap."""
    return _FULL_OUTPUT.set(bool(enabled))


def reset_full_output(token: Token[bool]) -> None:
    """Restore the prior ``--full`` context value."""
    _FULL_OUTPUT.reset(token)


def is_full_output() -> bool:
    """Return whether ``--full`` is active for the current CLI invocation."""
    return _FULL_OUTPUT.get()


def _write_spill_file(text: str, *, output_dir: Optional[Path] = None) -> Optional[Path]:
    """Atomically write ``text`` to a private (0o600) file under ``/tmp``."""
    base_dir = output_dir if output_dir is not None else Path("/tmp")
    stamp = time.strftime("%Y%m%d_%H%M%S")
    pid = os.getpid()
    encoded = text.encode("utf-8", errors="replace")
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    for attempt in range(64):
        suffix = f"_{attempt}" if attempt else ""
        candidate = base_dir / f"claude_hub_cli_out_{stamp}_{pid}{suffix}.txt"
        try:
            fd = os.open(
                str(candidate),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            continue
        except OSError:
            return None
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            with os.fdopen(fd, "wb") as stream:
                stream.write(encoded)
        except OSError:
            try:
                candidate.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        return candidate
    return None


def bound_text_output(
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_TEXT_CHARS,
    head_chars: int = DEFAULT_HEAD_CHARS,
    tail_chars: int = DEFAULT_TAIL_CHARS,
    full: Optional[bool] = None,
    output_dir: Optional[Path] = None,
) -> str:
    """Keep human text output within ``max_chars`` by spilling full content to disk."""
    effective_full = is_full_output() if full is None else full
    if effective_full or len(text) <= max_chars:
        return text

    effective_head = min(head_chars, max_chars)
    effective_tail = min(tail_chars, max(0, max_chars - effective_head))
    omitted = max(0, len(text) - effective_head - effective_tail)
    spill_path = _write_spill_file(text, output_dir=output_dir)
    if spill_path is not None:
        notice = (
            f"\n... [Truncated {omitted} chars ({len(text)} total); "
            f"full output saved to {spill_path} — "
            f"search with `rg -n '<pattern>' {spill_path}` or slice with "
            f"`sed -n '1,120p' {spill_path}`, or re-run with `claude-hub --full ...`] ...\n"
        )
    else:
        notice = (
            f"\n... [Truncated {omitted} chars ({len(text)} total); "
            "re-run with `claude-hub --full ...` for complete output] ...\n"
        )
    head = text[:effective_head]
    tail = text[-effective_tail:] if effective_tail > 0 else ""
    return f"{head}{notice}{tail}"


def echo_text(text: str, *, full: Optional[bool] = None) -> None:
    """Emit human-readable text with default 8KB head+tail bounding."""
    import click

    click.echo(bound_text_output(text, full=full))


def truncate(value: Any, width: int = MAX_CELL_WIDTH) -> str:
    """Stringify ``value``, neutralize control chars, and truncate to ``width``.

    Cells must stay single-line so table columns stay aligned: ANSI escape
    sequences are removed and every run of whitespace/control characters
    (newlines, tabs, other C0/C1 controls) is collapsed to a single space.
    Normal CJK/unicode text is preserved unchanged.
    """
    text = "" if value is None else str(value)
    text = _ANSI_RE.sub("", text)
    text = _WS_AND_CONTROL_RE.sub(" ", text).strip()
    if len(text) > width:
        return text[: width - 1] + "…"
    return text


def _row_cells(row: Any, columns: List[str]) -> List[str]:
    """Return one rendered cell per column for ``row``.

    Rows are normally dicts. To avoid crashing on malformed server responses
    that contain non-dict elements, a non-dict row is coerced into a single
    cell (its stringified value under the first column) with the remaining
    columns left blank, so the table still renders cleanly.
    """
    if isinstance(row, Mapping):
        return [truncate(row.get(col, "")) for col in columns]
    first = truncate(row)
    return [first] + ["" for _ in columns[1:]]


def render_table(rows: Sequence[Any], columns: List[str]) -> str:
    """Render ``rows`` as an aligned text table over ``columns``."""
    header = columns
    cells: List[List[str]] = [_row_cells(row, columns) for row in rows]
    widths = [len(col) for col in header]
    for line in cells:
        for i, cell in enumerate(line):
            widths[i] = max(widths[i], len(cell))

    def fmt(values: Sequence[str]) -> str:
        return "  ".join(val.ljust(widths[i]) for i, val in enumerate(values))

    out = [fmt(header), fmt(["-" * w for w in widths])]
    out.extend(fmt(line) for line in cells)
    return "\n".join(out)


def print_rows(rows: Sequence[Any], columns: List[str], *, full: Optional[bool] = None) -> None:
    """Print a table of ``rows``, or a friendly message when empty."""
    import click

    if not rows:
        click.echo("(none)")
        return
    echo_text(render_table(rows, columns), full=full)


def _print_single(data: dict, *, full: Optional[bool] = None) -> None:
    import click

    if not data:
        click.echo("(empty)")
        return
    width = max(len(str(k)) for k in data)
    lines: List[str] = []
    for key, value in data.items():
        if isinstance(value, (dict, list)):
            rendered = json.dumps(value, default=str, ensure_ascii=False)
        else:
            rendered = "" if value is None else str(value)
        lines.append(f"{str(key).ljust(width)} : {rendered}")
    echo_text("\n".join(lines), full=full)


def emit(data: Any, as_json: bool, *, full: Optional[bool] = None) -> None:
    """Emit ``data`` as JSON or human-readable text."""
    import click

    if as_json:
        click.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))
        return

    if isinstance(data, list):
        if data and all(isinstance(item, dict) for item in data):
            keys: List[str] = []
            for item in data:
                for k in item:
                    if k not in keys:
                        keys.append(k)
            print_rows(data, keys, full=full)
        elif not data:
            click.echo("(none)")
        else:
            echo_text("\n".join(str(item) for item in data), full=full)
    elif isinstance(data, dict):
        _print_single(data, full=full)
    elif data is None:
        click.echo("(none)")
    else:
        echo_text(str(data), full=full)
