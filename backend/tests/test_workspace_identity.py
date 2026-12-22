"""Tests for workspace identity resolution."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from claude_hub.models import ExecutionTarget
from claude_hub.services.workspace_identity import (
    DuplicateWorkspaceError,
    canonical_workspace_path,
    git_repo_identity,
    local_repo_key,
    same_local_repo,
    workspace_identity_for_fields,
)


def test_git_repo_identity_main_and_worktree_share_common_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e.com",
        },
    )
    wt = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "feat/wt"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    main_id = git_repo_identity(repo)
    wt_id = git_repo_identity(wt)
    assert main_id.is_git and wt_id.is_git
    assert main_id.common_dir == wt_id.common_dir
    assert same_local_repo(repo, wt)
    assert canonical_workspace_path(str(wt)) == str(repo.resolve())
    assert canonical_workspace_path(str(repo)) == str(repo.resolve())


def test_symlink_resolves_to_same_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    link = tmp_path / "link"
    link.symlink_to(repo, target_is_directory=True)
    assert same_local_repo(repo, link)


def test_remote_identity_distinguishes_profiles() -> None:
    a = workspace_identity_for_fields(
        path="/Users/me/proj",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="profile-a",
        remote_cwd=None,
    )
    b = workspace_identity_for_fields(
        path="/Users/me/proj",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="profile-b",
        remote_cwd=None,
    )
    assert a.key != b.key


def test_remote_identity_distinguishes_remote_cwd() -> None:
    h20 = workspace_identity_for_fields(
        path="/Users/me/codex_workspace",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="h20",
        remote_cwd="~/evals",
    )
    ff45d = workspace_identity_for_fields(
        path="/Users/me/codex_workspace",
        target=ExecutionTarget.REMOTE,
        remote_profile_id="h20",
        remote_cwd="~/ff45d",
    )
    assert h20.key != ff45d.key


def test_normalize_remote_cwd_posix() -> None:
    from claude_hub.services.workspace_identity import normalize_remote_cwd

    assert normalize_remote_cwd(None) == "~"
    assert normalize_remote_cwd("~/foo/../bar") == "~/bar"
    assert normalize_remote_cwd("/var/tmp//x/./y") == "/var/tmp/x/y"
    assert normalize_remote_cwd("  /a/b/  ") == "/a/b"
    assert normalize_remote_cwd("~/evals/") == "~/evals"
    assert normalize_remote_cwd("~//evals//ff45d/") == "~/evals/ff45d"
    assert normalize_remote_cwd("/a/b") == normalize_remote_cwd("/a/b/")
    assert normalize_remote_cwd("~h20") == "~h20"
    assert normalize_remote_cwd("~h20/evals") == "~h20/evals"
    assert normalize_remote_cwd("~h20/..") == "~h20/.."
    assert normalize_remote_cwd("~other") == "~other"
    assert normalize_remote_cwd("~h20/ff45d") != "~"
    # Preserve leading .. that escape ~ / ~user (distinct remote targets).
    assert normalize_remote_cwd("~/../other") == "~/../other"
    assert normalize_remote_cwd("~/a/../../other") == "~/../other"
    assert normalize_remote_cwd("~alice/../other") == "~alice/../other"


def test_effective_local_agent_cwd_distinguishes_linked_worktree(
    tmp_path: Path,
) -> None:
    from claude_hub.services.workspace_identity import effective_local_agent_cwd

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e.com",
        },
    )
    wt = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "feat/wt"],
        cwd=repo,
        check=True,
        capture_output=True,
    )

    assert same_local_repo(repo, wt)
    assert canonical_workspace_path(str(wt)) == canonical_workspace_path(str(repo))
    assert effective_local_agent_cwd(repo) != effective_local_agent_cwd(wt)


def test_non_git_path_uses_absolute_path(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    key = local_repo_key(plain)
    assert key == str(plain.resolve())


def test_validate_local_agent_cwd_git_repo_rules(tmp_path: Path) -> None:
    from claude_hub.services.workspace_identity import (
        InvalidLocalAgentCwdError,
        validate_local_agent_cwd_for_workspace,
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e.com",
        },
    )
    wt = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", str(wt), "-b", "feat/wt"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    repo_b = tmp_path / "repo-b"
    repo_b.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_b, check=True, capture_output=True)
    (repo_b / "README.md").write_text("other\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo_b, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo_b,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@e.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@e.com",
        },
    )

    assert validate_local_agent_cwd_for_workspace(repo, wt) == str(wt.resolve())
    with pytest.raises(InvalidLocalAgentCwdError, match="different Git repository"):
        validate_local_agent_cwd_for_workspace(repo, repo_b)


def test_validate_local_agent_cwd_non_git_descendant(tmp_path: Path) -> None:
    from claude_hub.services.workspace_identity import (
        InvalidLocalAgentCwdError,
        validate_local_agent_cwd_for_workspace,
    )

    plain = tmp_path / "plain"
    plain.mkdir()
    sub = plain / "sub"
    sub.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    assert validate_local_agent_cwd_for_workspace(plain, plain) == str(plain.resolve())
    assert validate_local_agent_cwd_for_workspace(plain, sub) == str(sub.resolve())
    with pytest.raises(InvalidLocalAgentCwdError, match="subdirectory"):
        validate_local_agent_cwd_for_workspace(plain, outside)


def _git_env() -> dict[str, str]:
    import os

    return {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e.com",
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
    }


def test_find_workspace_for_local_path_matches_repo_and_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import WorkspaceCreate
    from claude_hub.services.workspace_manager import workspace_manager

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        env=_git_env(),
    )
    linked = tmp_path / "linked"
    subprocess.run(
        ["git", "worktree", "add", str(linked), "-b", "feat/wt"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    other = tmp_path / "other"
    other.mkdir()

    saved = dict(workspace_manager.workspaces)
    workspace_manager.workspaces.clear()
    monkeypatch.setattr(workspace_manager, "_save_state", lambda: None)
    try:
        ws = workspace_manager.create_workspace(
            WorkspaceCreate(name="Repo", path=str(repo), target=ExecutionTarget.LOCAL)
        )
        # Main checkout and linked worktree resolve to the same workspace.
        assert workspace_manager.find_workspace_for_local_path(str(repo)) is ws
        subdir = repo / "sub"
        subdir.mkdir()
        assert workspace_manager.find_workspace_for_local_path(str(subdir)) is ws
        assert workspace_manager.find_workspace_for_local_path(str(linked)) is ws
        # Unrelated dirs / missing paths do not match and never create one.
        assert workspace_manager.find_workspace_for_local_path(str(other)) is None
        assert workspace_manager.find_workspace_for_local_path(str(tmp_path / "missing")) is None
        assert len(workspace_manager.workspaces) == 1
    finally:
        workspace_manager.workspaces.clear()
        workspace_manager.workspaces.update(saved)


def test_pure_fs_git_identity_and_attribution_index_zero_subprocesses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from claude_hub.models import Workspace
    from claude_hub.services import workspace_identity as wi

    # 1) Create a non-git parent workspace with repos/* member git repo + linked worktree
    #    plus an unrelated nested git repo (rank 4) and a primary git workspace.
    umbrella = tmp_path / "umbrella_ws"
    (umbrella / "repos").mkdir(parents=True)
    member_repo = umbrella / "repos" / "member_a"

    def _init_repo(repo_dir: Path) -> None:
        subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
        (repo_dir / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "README.md"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "init"],
            cwd=repo_dir,
            check=True,
            capture_output=True,
            env=_git_env(),
        )

    member_repo.mkdir()
    _init_repo(member_repo)
    member_wt = tmp_path / "member_a_wt"
    subprocess.run(
        ["git", "worktree", "add", str(member_wt), "-b", "feat/member-wt"],
        cwd=member_repo,
        check=True,
        capture_output=True,
    )

    nested_unrelated = umbrella / "scratch" / "nested_git"
    nested_unrelated.mkdir(parents=True)
    _init_repo(nested_unrelated)

    primary_repo = tmp_path / "primary_ws"
    primary_repo.mkdir()
    _init_repo(primary_repo)
    primary_wt = tmp_path / "primary_wt"
    subprocess.run(
        ["git", "worktree", "add", str(primary_wt), "-b", "feat/primary-wt"],
        cwd=primary_repo,
        check=True,
        capture_output=True,
    )

    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    ws_umbrella = Workspace(
        id="ws-umbrella",
        name="Umbrella",
        path=str(umbrella),
        target=ExecutionTarget.LOCAL,
        default_branch="main",
        session_prefix="ws_umbrella",
        created_at=now,
        updated_at=now,
    )
    ws_primary = Workspace(
        id="ws-primary",
        name="Primary",
        path=str(primary_repo),
        target=ExecutionTarget.LOCAL,
        default_branch="main",
        session_prefix="ws_primary",
        created_at=now,
        updated_at=now,
    )
    workspaces = [ws_umbrella, ws_primary]

    wi.clear_workspace_identity_caches()

    def _forbid_git_subprocess(*args: object, **kwargs: object) -> object:
        raise AssertionError(f"Unexpected git subprocess invocation: {args}")

    monkeypatch.setattr(wi.subprocess, "run", _forbid_git_subprocess)

    # Primary repo and its linked worktree resolve with 0 git subprocesses.
    id_primary = wi.git_repo_identity(primary_repo)
    id_primary_wt = wi.git_repo_identity(primary_wt)
    assert id_primary.is_git is True
    assert id_primary_wt.is_git is True
    assert id_primary.common_dir == id_primary_wt.common_dir
    assert Path(id_primary_wt.primary_worktree) == primary_repo.resolve()

    # Deleted child directory inside a linked worktree still resolves to the worktree's repo.
    deleted_child = primary_wt / "deleted_sub" / "deep"
    assert wi.local_path_match_rank(primary_repo, deleted_child) == (
        0,
        -len(primary_repo.resolve().parts),
    )

    # Member repo and its linked worktree resolve to rank (2, -depth) on umbrella workspace.
    assert wi.local_path_match_rank(umbrella, member_wt) == (
        2,
        -len(member_repo.resolve().parts),
    )
    # Unrelated nested git repo inside non-git umbrella workspace gets fallback rank (4, -depth).
    assert wi.local_path_match_rank(umbrella, nested_unrelated) == (
        4,
        -len(umbrella.resolve().parts),
    )

    # Index-backed lookup across all paths spawns 0 git subprocesses and matches expected winners.
    assert wi.find_best_workspace_for_local_path(workspaces, primary_wt) == ws_primary
    assert wi.find_best_workspace_for_local_path(workspaces, member_wt) == ws_umbrella
    assert wi.find_best_workspace_for_local_path(workspaces, nested_unrelated) == ws_umbrella
    assert wi.find_best_workspace_for_local_path(workspaces, tmp_path) is None

    # Non-routing Workspace updates (e.g. default_branch, resident_agent_*, session pointers)
    # do not change the index cache key, yet find_best_workspace_for_local_path must return
    # the live Workspace instance from the caller's iterable rather than a stale cached object.
    ws_primary_updated = ws_primary.model_copy(
        update={
            "default_branch": "develop",
            "resident_agent_enabled": True,
            "resident_agent_session_id": "sess-live-123",
        }
    )
    updated_workspaces = [ws_umbrella, ws_primary_updated]
    matched_live = wi.find_best_workspace_for_local_path(updated_workspaces, primary_wt)
    assert matched_live is ws_primary_updated
    assert matched_live is not None
    assert matched_live.default_branch == "develop"
    assert matched_live.resident_agent_session_id == "sess-live-123"
