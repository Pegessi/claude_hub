"""Offline helper for evo_workspace topic discovery and Turn-1 snapshot injection.

All subprocess invocations are strictly bounded to ``<= 1.5s`` and fail silent
when ``evo_topic.py`` is absent, times out, or returns invalid output. Every
text field leaving this module is passed through ``mask_secrets``.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .agent_stream.redaction import mask_secrets
from .workspace_identity import (
    discover_workspace_member_paths,
    git_repo_identity,
    resolve_path,
)

logger = logging.getLogger(__name__)

EVO_WORKSPACE_ROOT_ENV = "CLAUDE_HUB_EVO_WORKSPACE_ROOT"
EVO_TOPIC_SCRIPT_ENV = "CLAUDE_HUB_EVO_TOPIC_SCRIPT"
DEFAULT_EVO_TOPIC_TIMEOUT_SECONDS = 1.5
MAX_EVO_TOPIC_TIMEOUT_SECONDS = 1.5
DEFAULT_EVO_TOPIC_SNAPSHOT_MAX_CHARS = 2200
EVO_TOPIC_SNAPSHOT_MARKER = "[Evo topic snapshot (Turn 1, read-only context)]"


def resolve_evo_workspace_root() -> Path:
    """Resolve the local ``evo_workspace`` root directory."""
    raw = (os.environ.get(EVO_WORKSPACE_ROOT_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / "evo_workspace"


def resolve_evo_topic_script(*, evo_root: Path | None = None) -> Path:
    """Resolve ``evo_topic.py`` (env override first, then ``<evo_workspace>/tools/evo_topic.py``)."""
    raw = (os.environ.get(EVO_TOPIC_SCRIPT_ENV) or "").strip()
    if raw:
        return Path(raw).expanduser()
    root = evo_root if evo_root is not None else resolve_evo_workspace_root()
    return root / "tools" / "evo_topic.py"


def _python_bin() -> str:
    return shutil.which("python3") or sys.executable


def _bounded_timeout(timeout_seconds: float) -> float:
    return min(max(float(timeout_seconds), 0.05), MAX_EVO_TOPIC_TIMEOUT_SECONDS)


def _clip(text: str, limit: int) -> str:
    cleaned = " ".join(str(text).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(limit - 1, 1)].rstrip() + "…"


def _extract_dirty_branches(raw: Mapping[str, Any]) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(val: Any) -> None:
        text = mask_secrets(str(val or "").strip())
        if text and text not in seen:
            seen.add(text)
            found.append(_clip(text, 80))

    for key in ("dirty_branches", "dirty_repos", "dirty_worktrees"):
        items = raw.get(key)
        if isinstance(items, list):
            for entry in items:
                if isinstance(entry, str):
                    _add(entry)
                elif isinstance(entry, Mapping):
                    repo = str(entry.get("repo") or entry.get("name") or "").strip()
                    branch = str(entry.get("branch") or "").strip()
                    if repo and branch:
                        _add(f"{repo}:{branch}")
                    elif branch or repo:
                        _add(branch or repo)
        elif (
            key == "dirty_worktrees"
            and isinstance(items, int)
            and not isinstance(items, bool)
            and items > 0
        ):
            _add(f"{items} dirty worktree(s)")
    if raw.get("dirty") is True:
        branch = str(raw.get("branch") or raw.get("git_branch") or "").strip()
        repo = str(raw.get("repo") or "").strip()
        if repo and branch:
            _add(f"{repo}:{branch}")
        elif branch:
            _add(branch)
        elif repo:
            _add(f"{repo} (dirty)")
        else:
            _add("dirty")
    return found[:6]


def _normalize_topic_entry(raw: Mapping[str, Any], index: int) -> dict[str, Any] | None:
    project = str(raw.get("project") or "").strip()
    topic_slug = str(raw.get("topic") or "").strip()
    if project and topic_slug:
        raw_id = f"{project}/{topic_slug}"
    else:
        raw_id = str(
            raw.get("id")
            or raw.get("topic_id")
            or raw.get("slug")
            or topic_slug
            or f"topic-{index}"
        ).strip()
    topic_id = mask_secrets(raw_id)
    title = mask_secrets(str(raw.get("title") or raw.get("name") or topic_slug or topic_id).strip())
    if not title:
        return None
    status = mask_secrets(str(raw.get("status") or raw.get("phase") or "active").strip())
    summary = mask_secrets(
        str(
            raw.get("summary")
            or raw.get("next_step")
            or raw.get("next_action")
            or raw.get("progress")
            or ""
        ).strip()
    )
    if not summary:
        stat_bits: list[str] = []
        wt_count = raw.get("worktree_count")
        mr_count = raw.get("mr_count")
        running_runs = raw.get("running_runs")
        total_runs = raw.get("total_runs")
        if isinstance(wt_count, int) and not isinstance(wt_count, bool):
            stat_bits.append(f"wt={wt_count}")
        if isinstance(mr_count, int) and not isinstance(mr_count, bool) and mr_count > 0:
            stat_bits.append(f"mrs={mr_count}")
        if isinstance(total_runs, int) and not isinstance(total_runs, bool) and total_runs > 0:
            run_s = (
                f"{running_runs}/{total_runs} running"
                if isinstance(running_runs, int)
                and not isinstance(running_runs, bool)
                and running_runs > 0
                else f"{total_runs} runs"
            )
            stat_bits.append(f"runs={run_s}")
        if stat_bits:
            summary = ", ".join(stat_bits)
    cwd = mask_secrets(str(raw.get("cwd") or raw.get("path") or "").strip())
    dirty_wt_raw = raw.get("dirty_worktrees")
    dirty_worktrees_count = (
        dirty_wt_raw if isinstance(dirty_wt_raw, int) and not isinstance(dirty_wt_raw, bool) else 0
    )
    return {
        "id": _clip(topic_id, 64),
        "project": _clip(mask_secrets(project), 48) if project else "",
        "title": _clip(title, 100),
        "status": _clip(status, 32),
        "summary": _clip(summary, 160) if summary else "",
        "dirty_branches": _extract_dirty_branches(raw),
        "dirty_worktrees": max(0, dirty_worktrees_count),
        "cwd": cwd,
    }


def list_active_topics(
    *,
    timeout_seconds: float = DEFAULT_EVO_TOPIC_TIMEOUT_SECONDS,
    script_path: Path | None = None,
    evo_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Query active research topics from ``evo_topic.py list-active --offline --json``.

    Returns an empty list silently when the script is missing, times out, fails,
    or emits invalid JSON. All string fields are passed through ``mask_secrets``.
    """
    script = script_path if script_path is not None else resolve_evo_topic_script(evo_root=evo_root)
    try:
        if not script.is_file():
            return []
    except OSError:
        return []

    try:
        proc = subprocess.run(
            [_python_bin(), str(script), "list-active", "--offline", "--json"],
            capture_output=True,
            text=True,
            timeout=_bounded_timeout(timeout_seconds),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("evo_topic list-active timed out or could not launch", exc_info=True)
        return []

    if proc.returncode != 0 or not proc.stdout.strip():
        return []

    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return []

    raw_items: Any
    if isinstance(parsed, list):
        raw_items = parsed
    elif isinstance(parsed, Mapping):
        raw_items = (
            parsed.get("topics")
            if isinstance(parsed.get("topics"), list)
            else (
                parsed.get("active_topics")
                if isinstance(parsed.get("active_topics"), list)
                else (parsed.get("items") if isinstance(parsed.get("items"), list) else [])
            )
        )
    else:
        return []

    topics: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, Mapping):
            continue
        normalized = _normalize_topic_entry(entry, idx)
        if normalized is not None:
            topics.append(normalized)
    return topics[:12]


def _resolved_path_safe(path: str | Path) -> Path:
    raw = Path(path).expanduser()
    try:
        return raw.resolve(strict=False)
    except OSError:
        return raw.absolute()


def _is_under_root(candidate: Path, root: Path) -> bool:
    return candidate == root or root in candidate.parents


def _collect_evo_member_roots(
    root: Path,
    *,
    workspace: Any = None,
    workspaces: Mapping[str, Any] | None = None,
) -> list[Path]:
    """Collect resolved roots belonging to ``evo_workspace`` purely via filesystem paths (0 git calls)."""
    roots: list[Path] = [root]
    seen: set[Path] = {root}

    def _add(cand: Path) -> None:
        resolved = _resolved_path_safe(cand)
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)

    def _workspace_is_evo(ws: Any) -> bool:
        ws_raw = getattr(ws, "path", None)
        if not isinstance(ws_raw, str) or not ws_raw.strip():
            return False
        ws_resolved = _resolved_path_safe(ws_raw)
        if _is_under_root(ws_resolved, root):
            return True
        for member in getattr(ws, "member_paths", ()) or ():
            if isinstance(member, str) and member.strip():
                if _is_under_root(_resolved_path_safe(member), root):
                    return True
        return False

    def _add_workspace_roots(ws: Any) -> None:
        if not _workspace_is_evo(ws):
            return
        ws_raw = getattr(ws, "path", None)
        if isinstance(ws_raw, str) and ws_raw.strip():
            ws_path = _resolved_path_safe(ws_raw)
            _add(ws_path)
            for member in discover_workspace_member_paths(
                ws_path, tuple(getattr(ws, "member_paths", ()) or ())
            ):
                _add(member)

    if root.is_dir():
        for member in discover_workspace_member_paths(root):
            _add(member)

    if workspace is not None:
        _add_workspace_roots(workspace)

    ws_map = workspaces
    if ws_map is None:
        try:
            from . import workspace_manager

            ws_map = getattr(workspace_manager, "workspaces", None)
        except Exception:
            ws_map = None

    if isinstance(ws_map, Mapping):
        for ws in ws_map.values():
            _add_workspace_roots(ws)

    return roots


def path_belongs_to_evo_workspace(
    cwd: str | Path,
    *,
    workspace: Any = None,
    workspaces: Mapping[str, Any] | None = None,
    evo_root: Path | None = None,
) -> bool:
    """True when ``cwd`` belongs to ``evo_workspace`` (primary path, member_paths, sub-repos, or worktrees).

    Uses pure path/symlink resolution first and at most one ``git_repo_identity(target)``
    probe on ``cwd`` to match linked Git worktrees without spawning per-subrepo git forks.
    """
    if not cwd:
        return False
    root = _resolved_path_safe(evo_root if evo_root is not None else resolve_evo_workspace_root())
    target = _resolved_path_safe(cwd)

    if _is_under_root(target, root):
        return True

    evo_roots = _collect_evo_member_roots(root, workspace=workspace, workspaces=workspaces)
    if any(_is_under_root(target, cand) for cand in evo_roots):
        return True

    # Linked Git worktree check: inspect target's primary worktree at most once.
    probe = target
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.exists():
        return False
    try:
        identity = git_repo_identity(probe)
    except Exception:
        return False
    if not identity.is_git:
        return False
    primary = _resolved_path_safe(identity.primary_worktree)
    return any(_is_under_root(primary, cand) for cand in evo_roots)


def fetch_evo_topic_snapshot(
    cwd: str | Path | None,
    *,
    max_chars: int = DEFAULT_EVO_TOPIC_SNAPSHOT_MAX_CHARS,
    timeout_seconds: float = DEFAULT_EVO_TOPIC_TIMEOUT_SECONDS,
    workspace: Any = None,
    workspaces: Mapping[str, Any] | None = None,
    evo_root: Path | None = None,
    script_path: Path | None = None,
) -> str:
    """Fetch a compact, masked Turn-1 topic snapshot for an ``evo_workspace`` cwd.

    Zero-overhead silent skip (returns ``""``) when ``evo_topic.py`` is missing,
    ``cwd`` does not belong to ``evo_workspace``, no topic matches, or the call
    exceeds the ``<= 1.5s`` timeout.
    """
    if not cwd:
        return ""
    script = script_path if script_path is not None else resolve_evo_topic_script(evo_root=evo_root)
    try:
        if not script.is_file():
            return ""
    except OSError:
        return ""

    effective_root = evo_root if evo_root is not None else resolve_evo_workspace_root()
    if not path_belongs_to_evo_workspace(
        cwd,
        workspace=workspace,
        workspaces=workspaces,
        evo_root=effective_root,
    ):
        return ""

    resolved_cwd = str(resolve_path(cwd))
    bounded_chars = max(200, int(max_chars))
    try:
        proc = subprocess.run(
            [
                _python_bin(),
                str(script),
                "snapshot",
                "--cwd",
                resolved_cwd,
                "--max-chars",
                str(bounded_chars),
                "--offline",
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=_bounded_timeout(timeout_seconds),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        logger.debug("evo_topic snapshot timed out or failed for cwd=%s", resolved_cwd)
        return ""

    if proc.returncode != 0 or not proc.stdout.strip():
        return ""

    try:
        parsed = json.loads(proc.stdout)
    except ValueError:
        return ""

    if not isinstance(parsed, Mapping) or parsed.get("matched") is not True:
        return ""

    raw_markdown = parsed.get("markdown")
    if not isinstance(raw_markdown, str) or not raw_markdown.strip():
        return ""

    masked = mask_secrets(raw_markdown.strip())
    if len(masked) > bounded_chars:
        masked = masked[: max(bounded_chars - 1, 1)].rstrip() + "…"
    return f"{EVO_TOPIC_SNAPSHOT_MARKER}\n{masked}"
