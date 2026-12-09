#!/usr/bin/env python3
"""Stage-1 Frozen Sandbox Paired Replay Runner & Pareto Scorer for Harness Efficiency.

Implements the high-confidence offline verification funnel:
1. `validate-suite`: validates all 20 golden suite entries and (with `--verify-oracle`)
   checks out clean detached worktrees at `base_commit` and `oracle_commit`, links the
   locked Python 3.11 dev `.venv`, applies oracle test files cleanly, and proves
   `FAIL_TO_PASS` (base != 0, oracle == 0) in a hermetic environment.
2. `run-paired`: runs Baseline vs Candidate commands on identical pinned worktrees
   (K repeats/task, alternating A/B order per trial to cancel API time-of-day drift),
   scores deterministically across pytest, lint/type gates, and read-only JSON RCA
   ground-truth assertions, cleans up temp worktrees, and emits Pareto verdicts via
   `session_timing_stats.evaluate_paired_replay`.
3. `score`: re-evaluates any saved paired trial JSON deterministically offline.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REPO_BACKEND = Path(__file__).resolve().parents[1]
if str(REPO_BACKEND) not in sys.path:
    sys.path.insert(0, str(REPO_BACKEND))

from claude_hub.services.session_timing_stats import (  # noqa: E402
    PairedTaskTrials,
    TrialOutcome,
    evaluate_paired_replay,
)

_STRIP_ENV_PREFIXES = ("CLAUDE_HUB_", "MASO_", "FEISHU_", "GIT_")


def _hermetic_env(tmp_root: Path, venv_dir: Optional[Path]) -> Dict[str, str]:
    """Build an isolated subprocess env that never touches ~/.claude_hub or live Hub."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(k.startswith(pref) for pref in _STRIP_ENV_PREFIXES)
    }
    home_dir = tmp_root / "home"
    hub_dir = tmp_root / "hub_home"
    home_dir.mkdir(parents=True, exist_ok=True)
    hub_dir.mkdir(parents=True, exist_ok=True)
    env["HOME"] = str(home_dir)
    env["TMPDIR"] = str(tmp_root)
    env["CLAUDE_HUB_HOME"] = str(hub_dir)
    env["CLAUDE_HUB_STATE_ROOT"] = str(hub_dir / "workspaces")
    env["CLAUDE_HUB_TMUX_SOCKET"] = f"harness-eval-{tmp_root.name[-8:]}"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["UV_NO_SYNC"] = "1"
    if venv_dir is not None and (venv_dir / "bin").is_dir():
        env["PATH"] = f"{venv_dir / 'bin'}:{env.get('PATH', '')}"
    return env


def _run_shell(
    cmd: str,
    cwd: Path,
    timeout_s: int,
    *,
    env: Optional[Dict[str, str]] = None,
) -> tuple[int, int, str]:
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            ["bash", "-lc", cmd],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        out = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode, elapsed_ms, out[-2000:]
    except subprocess.TimeoutExpired as exc:
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return -1, elapsed_ms, f"TIMEOUT after {timeout_s}s: {exc}"


def _allocate_worktree_path(repo: Path, tmp_dir: Path, commit: str, *, role: str = "trial") -> Path:
    """Place claude_hub linked worktrees under ~/claude_hub_worktree per AGENTS.md."""
    if repo.name == "claude_hub" or (repo / "backend" / "claude_hub").is_dir():
        hub_wt_root = Path.home() / "claude_hub_worktree"
        hub_wt_root.mkdir(parents=True, exist_ok=True)
        return hub_wt_root / f"paired-eval-{role}-{tmp_dir.name[-10:]}-{commit[:8]}"
    return tmp_dir / f"wt-{role}-{commit[:10]}"


def _setup_worktree(repo: Path, commit: str, wt: Path, venv_dir: Optional[Path]) -> Path:
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "--detach", "--quiet", str(wt), commit],
        check=True,
        capture_output=True,
        text=True,
    )
    # Link the locked Python 3.11 dev venv into backend/.venv so repo commands work offline
    if venv_dir is not None and venv_dir.is_dir():
        target_venv = wt / "backend" / ".venv"
        if not target_venv.exists() and (wt / "backend").is_dir():
            target_venv.symlink_to(venv_dir)
    return wt


def _cleanup_worktree(repo: Path, wt: Path) -> None:
    target_venv = wt / "backend" / ".venv"
    if target_venv.is_symlink():
        target_venv.unlink(missing_ok=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt)],
        check=False,
        capture_output=True,
    )
    if wt.exists():
        shutil.rmtree(wt, ignore_errors=True)
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "prune"],
        check=False,
        capture_output=True,
    )


def _apply_verifier_files(repo: Path, oracle_commit: str, paths: List[str], wt: Path) -> None:
    """Checkout test/verifier files from oracle_commit into worktree for FAIL_TO_PASS check."""
    for rel in paths:
        blob = subprocess.run(
            ["git", "-C", str(repo), "show", f"{oracle_commit}:{rel}"],
            check=True,
            capture_output=True,
        ).stdout
        dst = wt / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(blob)


def _get_verifier_spec(task: Dict[str, Any]) -> Dict[str, Any]:
    spec = task.get("verifier_spec") or task.get("verifier") or {}
    return spec if isinstance(spec, dict) else {}


def _verifier_commands(spec: Dict[str, Any]) -> List[str]:
    gates = spec.get("gates")
    if isinstance(gates, list) and gates:
        return [str(g) for g in gates if str(g).strip()]
    cmd = str(spec.get("command") or "").strip()
    return [cmd] if cmd else []


def _normalize_cmd_for_cwd(cmd: str, wt: Path, rel_cwd: str) -> tuple[str, Path]:
    """Resolve command working directory cleanly (handles backend/.venv paths)."""
    run_cwd = (wt / rel_cwd) if rel_cwd else wt
    # Commands in manifest often write `backend/.venv/bin/python` while setting `cwd: "backend"`
    if rel_cwd == "backend" and "backend/.venv/bin/python" in cmd:
        cmd = cmd.replace("backend/.venv/bin/python", ".venv/bin/python")
    return cmd, run_cwd


def _verify_readonly_json(spec: Dict[str, Any], wt: Path) -> tuple[int, str]:
    """Deterministically verify read-only RCA JSON output against ground_truth."""
    if spec.get("require_clean_git_worktree", True):
        st = subprocess.run(
            ["git", "-C", str(wt), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
        dirty = [ln for ln in st.stdout.splitlines() if "backend/.venv" not in ln]
        if dirty:
            return 1, f"worktree mutated during read-only task: {dirty[:3]}"
    out_path = Path(str(spec.get("output_path") or ""))
    if not out_path.is_file():
        return 1, f"missing expected JSON output: {out_path}"
    try:
        actual = json.loads(out_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return 1, f"invalid JSON at {out_path}: {exc}"
    gt = spec.get("ground_truth") or {}
    if not isinstance(actual, dict) or not isinstance(gt, dict):
        return 1, "expected JSON object matching ground_truth dict"
    mismatches: List[str] = []
    for k, expected in gt.items():
        if actual.get(k) != expected:
            mismatches.append(f"{k}: got={actual.get(k)!r} expected={expected!r}")
    if mismatches:
        return 1, "ground_truth mismatches: " + "; ".join(mismatches[:5])
    return 0, f"OK ({len(gt)} ground_truth keys matched)"


def _run_verifier(
    spec: Dict[str, Any],
    wt: Path,
    timeout_s: int,
    env: Dict[str, str],
) -> tuple[int, int, str]:
    vtype = str(spec.get("type") or "")
    if vtype == "readonly_json_assertions":
        t0 = time.monotonic()
        rc, msg = _verify_readonly_json(spec, wt)
        return rc, int((time.monotonic() - t0) * 1000), msg

    cmds = _verifier_commands(spec)
    rel_cwd = str(spec.get("cwd") or "")
    total_ms = 0
    last_out = ""
    for raw_cmd in cmds:
        cmd, run_cwd = _normalize_cmd_for_cwd(raw_cmd, wt, rel_cwd)
        rc, ms, out = _run_shell(cmd, run_cwd, timeout_s, env=env)
        total_ms += ms
        last_out = out
        if rc != 0:
            return rc, total_ms, f"FAILED gate `{raw_cmd}`: {out[-500:]}"
    return 0, total_ms, last_out[-500:]


def _default_venv_dir(explicit: Optional[str]) -> Optional[Path]:
    if explicit:
        p = Path(explicit).expanduser().resolve()
        return p if p.is_dir() else None
    local = REPO_BACKEND / ".venv"
    return local if local.is_dir() else None


def cmd_validate_suite(args: argparse.Namespace) -> int:
    suite = json.loads(Path(args.suite).read_text(encoding="utf-8"))
    raw_tasks = suite.get("tasks") if isinstance(suite, dict) else suite
    tasks: List[Dict[str, Any]] = raw_tasks if isinstance(raw_tasks, list) else []
    if not tasks:
        print("ERROR: suite manifest must contain a non-empty 'tasks' list", file=sys.stderr)
        return 2

    only_ids = set(args.task) if args.task else None
    venv_dir = _default_venv_dir(args.venv)
    results: List[Dict[str, Any]] = []
    failures = 0

    for task in tasks:
        tid = str(task.get("id", ""))
        if only_ids and tid not in only_ids:
            continue
        repo = Path(task["repo"]).expanduser()
        base_sha = task.get("base_commit")
        oracle_sha = task.get("oracle_commit")
        spec = _get_verifier_spec(task)
        vtype = str(spec.get("type") or "")
        test_files = list(spec.get("test_files") or spec.get("oracle_test_files") or [])
        timeout_s = int(task.get("timeout_s") or 180)
        has_verifier = bool(_verifier_commands(spec) or spec.get("ground_truth"))

        entry: Dict[str, Any] = {
            "id": tid,
            "category": task.get("category", "unknown"),
            "verifier_type": vtype,
            "schema_ok": bool(tid and repo.exists() and base_sha and has_verifier),
        }
        if not entry["schema_ok"]:
            entry["error"] = "missing required fields or repo path"
            failures += 1
            results.append(entry)
            continue

        is_git_f2p = vtype.startswith(("git_test_patch_", "fail_to_pass_"))
        if args.verify_oracle and oracle_sha and is_git_f2p:
            tmp_root = Path(tempfile.mkdtemp(prefix=f"harness-oracle-{tid[:12]}-"))
            wt_base = _allocate_worktree_path(repo, tmp_root, str(base_sha), role="base")
            wt_oracle = _allocate_worktree_path(repo, tmp_root, str(oracle_sha), role="oracle")
            try:
                env = _hermetic_env(tmp_root, venv_dir)
                _setup_worktree(repo, str(base_sha), wt_base, venv_dir)
                if test_files:
                    _apply_verifier_files(repo, str(oracle_sha), test_files, wt_base)
                rc_base, ms_base, out_base = _run_verifier(spec, wt_base, timeout_s, env)
                entry["base_exit"] = rc_base
                entry["base_ms"] = ms_base

                _setup_worktree(repo, str(oracle_sha), wt_oracle, venv_dir)
                rc_orc, ms_orc, out_orc = _run_verifier(spec, wt_oracle, timeout_s, env)
                entry["oracle_exit"] = rc_orc
                entry["oracle_ms"] = ms_orc

                entry["oracle_verified"] = (rc_base != 0) and (rc_orc == 0)
                if not entry["oracle_verified"]:
                    failures += 1
                    entry["base_tail"] = out_base[-400:]
                    entry["oracle_tail"] = out_orc[-400:]
            except Exception as exc:
                entry["oracle_verified"] = False
                entry["error"] = str(exc)
                failures += 1
            finally:
                _cleanup_worktree(repo, wt_base)
                _cleanup_worktree(repo, wt_oracle)
                shutil.rmtree(tmp_root, ignore_errors=True)

        results.append(entry)

    print(json.dumps({"validated": len(results), "failures": failures, "tasks": results}, indent=2))
    return 1 if failures else 0


def _render_scorecard(summary: Dict[str, Any]) -> str:
    q = summary.get("quality") or {}
    e = summary.get("efficiency") or {}
    lines = [
        "# Stage-1 Paired Replay Pareto Scorecard",
        "",
        f"- **Verdict**: **{str(summary.get('verdict', 'unknown')).upper()}** — {summary.get('summary', '')}",
        f"- **Tasks Evaluated**: {summary.get('tasks_evaluated', 0)} (consistency k={summary.get('k_consistency', 1)}, non-inferiority margin `-{summary.get('non_inferiority_margin', 0.03) * 100:.1f}pp`)",
        "",
        "| Dimension | Metric | Baseline | Candidate | 95% CI / Stat |",
        "| --- | --- | ---: | ---: | --- |",
        f"| Quality | `pass^1` | {q.get('baseline_pass_1', 0) * 100:.1f}% | {q.get('candidate_pass_1', 0) * 100:.1f}% | CI {q.get('delta_pass_1_ci95')} · McNemar p={q.get('mcnemar_exact_p')} |",
        f"| Consistency | `pass^{summary.get('k_consistency', 1)}` | {q.get('baseline_pass_pow_k', 0) * 100:.1f}% | {q.get('candidate_pass_pow_k', 0) * 100:.1f}% | CI {q.get('delta_pass_pow_k_ci95')} |",
        f"| Efficiency | Paired Duration (HL) | - | {e.get('hodges_lehmann_duration_pct', 0) * 100:+.1f}% | CI {e.get('paired_duration_pct_ci95')} · Wilcoxon p={e.get('wilcoxon_p')} |",
    ]
    tps_pct = e.get("time_per_success_pct")
    if isinstance(tps_pct, (int, float)):
        lines.append(
            f"| Pareto | Time / Success | {e.get('baseline_time_per_success_ms')}ms | {e.get('candidate_time_per_success_ms')}ms | {tps_pct * 100:+.1f}% CI {e.get('time_per_success_pct_ci95')} |"
        )
    return "\n".join(lines)


def _run_one_arm(
    *,
    arm_cmd_template: str,
    task: Dict[str, Any],
    repo: Path,
    base_sha: str,
    oracle_sha: Optional[str],
    spec: Dict[str, Any],
    venv_dir: Optional[Path],
    timeout_s: int,
) -> Dict[str, Any]:
    tmp_root = Path(tempfile.mkdtemp(prefix=f"harness-run-{str(task['id'])[:12]}-"))
    wt = _allocate_worktree_path(repo, tmp_root, base_sha)
    trial_spec = dict(spec)
    prompt_text = str(task.get("prompt", ""))
    isolated_out: Optional[Path] = None
    orig_out_str = str(trial_spec.get("output_path") or "").strip()
    if orig_out_str:
        isolated_out = tmp_root / Path(orig_out_str).name
        isolated_out.unlink(missing_ok=True)
        trial_spec["output_path"] = str(isolated_out)
        prompt_text = prompt_text.replace(orig_out_str, str(isolated_out))
    try:
        env = _hermetic_env(tmp_root, venv_dir)
        _setup_worktree(repo, base_sha, wt, venv_dir)
        prompt_file = tmp_root / "prompt.txt"
        prompt_file.write_text(prompt_text, encoding="utf-8")
        metrics_file = tmp_root / "metrics.json"
        cmd = arm_cmd_template.format(
            workdir=shlex.quote(str(wt)),
            prompt_file=shlex.quote(str(prompt_file)),
            metrics_file=shlex.quote(str(metrics_file)),
            task_id=shlex.quote(str(task["id"])),
        )
        rc_agent, dur_ms, agent_out = _run_shell(cmd, wt, timeout_s, env=env)
        vtype = str(trial_spec.get("type") or "")
        test_files = list(trial_spec.get("test_files") or trial_spec.get("oracle_test_files") or [])
        if test_files and oracle_sha and vtype.startswith(("git_test_patch_", "fail_to_pass_")):
            _apply_verifier_files(repo, oracle_sha, test_files, wt)
        rc_ver, ver_ms, ver_out = _run_verifier(trial_spec, wt, min(timeout_s, 180), env)
        extra: Dict[str, Any] = {}
        if metrics_file.is_file():
            try:
                extra = json.loads(metrics_file.read_text(encoding="utf-8"))
            except Exception:
                extra = {}
        return {
            "passed": rc_agent == 0 and rc_ver == 0,
            "duration_ms": int(extra.get("duration_ms") or dur_ms),
            "cost_usd": float(extra.get("cost_usd") or 0.0),
            "input_tokens": int(extra.get("input_tokens") or 0),
            "cached_tokens": int(extra.get("cached_tokens") or 0),
            "output_tokens": int(extra.get("output_tokens") or 0),
            "llm_steps": int(extra.get("llm_steps") or 0),
            "tool_calls": int(extra.get("tool_calls") or 0),
            "tool_failed_calls": int(extra.get("tool_failed_calls") or 0),
            "agent_exit": rc_agent,
            "verifier_exit": rc_ver,
            "verifier_ms": ver_ms,
            "tail": (ver_out or agent_out)[-300:],
        }
    finally:
        if isolated_out is not None:
            isolated_out.unlink(missing_ok=True)
        _cleanup_worktree(repo, wt)
        shutil.rmtree(tmp_root, ignore_errors=True)


def cmd_run_paired(args: argparse.Namespace) -> int:
    suite = json.loads(Path(args.suite).read_text(encoding="utf-8"))
    raw_tasks = suite.get("tasks") if isinstance(suite, dict) else suite
    tasks: List[Dict[str, Any]] = raw_tasks if isinstance(raw_tasks, list) else []
    only_ids = set(args.task) if args.task else None
    venv_dir = _default_venv_dir(args.venv)
    raw_results: List[Dict[str, Any]] = []
    paired_objs: List[PairedTaskTrials] = []

    for task in tasks:
        tid = str(task["id"])
        if only_ids and tid not in only_ids:
            continue
        repo = Path(task["repo"]).expanduser()
        base_sha = task["base_commit"]
        oracle_sha = task.get("oracle_commit")
        spec = _get_verifier_spec(task)
        timeout_s = int(task.get("timeout_s") or 300)

        b_trials: List[Dict[str, Any]] = []
        c_trials: List[Dict[str, Any]] = []
        for rep_idx in range(args.repeats):
            order = ("baseline", "candidate") if rep_idx % 2 == 0 else ("candidate", "baseline")
            for arm in order:
                tmpl = args.baseline_cmd if arm == "baseline" else args.candidate_cmd
                outcome = _run_one_arm(
                    arm_cmd_template=tmpl,
                    task=task,
                    repo=repo,
                    base_sha=base_sha,
                    oracle_sha=oracle_sha,
                    spec=spec,
                    venv_dir=venv_dir,
                    timeout_s=timeout_s,
                )
                if arm == "baseline":
                    b_trials.append(outcome)
                else:
                    c_trials.append(outcome)

        raw_results.append(
            {
                "task_id": tid,
                "category": task.get("category", "unknown"),
                "baseline": b_trials,
                "candidate": c_trials,
            }
        )
        paired_objs.append(
            PairedTaskTrials(
                task_id=tid,
                category=task.get("category", "unknown"),
                baseline=[
                    TrialOutcome(**{k: x[k] for k in TrialOutcome.__dataclass_fields__})
                    for x in b_trials
                ],
                candidate=[
                    TrialOutcome(**{k: x[k] for k in TrialOutcome.__dataclass_fields__})
                    for x in c_trials
                ],
            )
        )

    evaluation = evaluate_paired_replay(
        paired_objs,
        k_consistency=args.repeats,
        non_inferiority_margin=args.non_inferiority_margin,
        min_tasks=args.min_tasks,
    )
    payload = {"evaluation": evaluation, "tasks": raw_results}
    if args.out:
        Path(args.out).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(
        _render_scorecard(evaluation)
        if args.markdown
        else json.dumps(evaluation, ensure_ascii=False, indent=2)
    )
    return 0


def cmd_score(args: argparse.Namespace) -> int:
    data = json.loads(Path(args.results).read_text(encoding="utf-8"))
    raw_items = data.get("tasks") if isinstance(data, dict) else data
    items: List[Dict[str, Any]] = raw_items if isinstance(raw_items, list) else []
    paired_objs = [
        PairedTaskTrials(
            task_id=str(item["task_id"]),
            category=str(item.get("category", "unknown")),
            baseline=[
                TrialOutcome(
                    **{
                        k: x.get(k, 0 if k != "passed" else False)
                        for k in TrialOutcome.__dataclass_fields__
                    }
                )
                for x in item["baseline"]
            ],
            candidate=[
                TrialOutcome(
                    **{
                        k: x.get(k, 0 if k != "passed" else False)
                        for k in TrialOutcome.__dataclass_fields__
                    }
                )
                for x in item["candidate"]
            ],
        )
        for item in items
    ]
    evaluation = evaluate_paired_replay(
        paired_objs,
        k_consistency=args.k_consistency,
        non_inferiority_margin=args.non_inferiority_margin,
        min_tasks=args.min_tasks,
    )
    print(
        _render_scorecard(evaluation)
        if args.markdown
        else json.dumps(evaluation, ensure_ascii=False, indent=2)
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_val = sub.add_parser(
        "validate-suite", help="Validate suite schema & optional FAIL_TO_PASS oracles"
    )
    p_val.add_argument("suite", help="Path to golden suite JSON")
    p_val.add_argument(
        "--verify-oracle",
        action="store_true",
        help="Checkout base/oracle commits and prove FAIL->PASS",
    )
    p_val.add_argument(
        "--venv", help="Locked Python 3.11 dev venv path to link into temp worktrees"
    )
    p_val.add_argument("--task", action="append", help="Filter specific task IDs")
    p_val.set_defaults(func=cmd_validate_suite)

    p_run = sub.add_parser(
        "run-paired",
        help="Run paired baseline vs candidate trials in isolated worktrees",
    )
    p_run.add_argument("suite", help="Path to golden suite JSON")
    p_run.add_argument(
        "--baseline-cmd",
        required=True,
        help="Shell template with {workdir} {prompt_file} {metrics_file} {task_id}",
    )
    p_run.add_argument(
        "--candidate-cmd",
        required=True,
        help="Shell template with {workdir} {prompt_file} {metrics_file} {task_id}",
    )
    p_run.add_argument(
        "--venv", help="Locked Python 3.11 dev venv path to link into temp worktrees"
    )
    p_run.add_argument("-k", "--repeats", type=int, default=3)
    p_run.add_argument("--min-tasks", type=int, default=6)
    p_run.add_argument("--non-inferiority-margin", type=float, default=0.03)
    p_run.add_argument("--task", action="append")
    p_run.add_argument("--out", help="Output JSON path")
    p_run.add_argument("--markdown", action="store_true")
    p_run.set_defaults(func=cmd_run_paired)

    p_sc = sub.add_parser("score", help="Score saved paired trial JSON offline")
    p_sc.add_argument("results", help="Path to saved paired results JSON")
    p_sc.add_argument("-k", "--k-consistency", type=int, default=3)
    p_sc.add_argument("--min-tasks", type=int, default=6)
    p_sc.add_argument("--non-inferiority-margin", type=float, default=0.03)
    p_sc.add_argument("--markdown", action="store_true")
    p_sc.set_defaults(func=cmd_score)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    raise SystemExit(main())
