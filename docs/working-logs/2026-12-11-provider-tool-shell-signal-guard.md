# Provider tool-shell signal guard: stop a failing command from killing the resident CLI

Date: 2026-12-11
Task: 28337ef4-5808-4ec4-8a85-35debb96f892

## Problem

An Antigravity Chat ran a `python -m pytest` suite through the CLI's Bash tool.
The suite fails inside a worker thread, and the service's own exception helper
prints the traceback and then runs:

```python
psutil.Process().parent().send_signal(signal.SIGTERM)
```

The parent of that Python process was not a throwaway shell: it was the `agy`
CLI process itself. `agy` exited with `Got signal terminated` / `error:
interrupted`, the turn was lost, and the test's traceback never reached the
agent. Reproduced on this machine (base `526177cd3`, `agy` from
`~/.local/bin/agy` through the local `agyx` proxy):

```
$ agyx -p 'Run exactly: cd <repo> && python3 -m pytest <failing-suite> -x -s -q'
error: interrupted
{"status":"ERROR","response":"","error":"interrupted","duration_seconds":8.07,...}   # exit 1
```

## Measurements

Every claim below was measured on this host, not inferred from provider docs.

### How the CLI runs a tool command

`agy` runs `bash -c '<command>'` in a **direct child** of itself, in a **new
session of its own**:

```
$ agyx -p 'Run: p=$$; ps -o pid=,ppid=,pgid=,sid=,comm= -p $p; ...'
 643174  642242  643174  643174 bash     # shell: ppid == agy 642242, own session/pgid
```

A `bash -c` whose body is a single command is tail-call `exec`-ed into that
command, so the command's parent *is* `agy`. That is the whole bug: signalling
"my parent" signals the CLI.

### The CLI offers no shell hook

| Probe | Result |
| --- | --- |
| `SHELL=/tmp/probe/fake-shell agyx -p '…'` | fake shell never ran; no `$SHELL` string in the binary |
| `/tmp/probe/bin` or `$HOME/probe/bin` prepended to `PATH` | wrapper `bash` never ran, and the directory was **dropped** from the child's `PATH` (the CLI rewrites it) |
| `--settings '{"shellPath": "/tmp/probe/fake-shell"}'` | `Error: --settings: unknown setting "shellPath"` |
| `trap '' TERM; exec agyx -p 'kill -TERM $PPID; …'` | **still** `error: interrupted` — Go installs its own SIGTERM handler even when the signal was inherited ignored, so an ignore-based shield does not work |

Two more structural facts rule out the obvious alternatives:

* **Signal direction cannot be judged inside the CLI.** Signal dispositions are
  reset by `exec`, so a process that is `exec`'d into the CLI cannot carry a
  filtering handler. Only a live supervisor that reads `siginfo` can tell a
  downward cancel from an upward misfire.
* **The tool shell leaves the CLI's process group.** Because the CLI calls
  `setsid` for each tool shell, the process-group teardown Hub already performs
  (`ProcessSession._terminate_subprocess`, `killpg(provider_pgid, …)`) cannot
  reach a running tool command. That is why a Stop can leave the command
  running.

### The one hook it does inherit: `BASH_ENV`

bash sources `$BASH_ENV` in every non-interactive shell before running a `-c`
command, and the CLI passes its environment through to the tool shell. A probe
hook logged:

```
BASH_ENV_HOOK pid=673576 ppid=669078 exec_string=echo BASHENV_PROBE   # 669078 == agy
```

One trap was found the hard way, while the tests were first run under the
verification harness: **bash prefers `~/.bashrc` over `BASH_ENV` when it thinks
a remote shell daemon started it**, and it decides that from the environment.
With either marker present the hook never ran:

```
$ env -i PATH=/usr/bin:/bin SSH_CLIENT='203.0.113.9 5555 22' BASH_ENV=hook.sh bash -c true   # hook not sourced
$ env -i PATH=/usr/bin:/bin SSH_CLIENT=… SSH2_CLIENT=… BASH_ENV=hook.sh bash -c true         # hook not sourced
$ env -i PATH=/usr/bin:/bin BASH_ENV=hook.sh bash -c true                                    # hook sourced
```

`SSH_CONNECTION` and `SSH_TTY` do **not** trigger it; `SSH_CLIENT` and
`SSH2_CLIENT` do. Hub itself is normally started over ssh, so its environment
carries them, which would have made the guard silently inert. A guarded
provider environment therefore drops exactly those two informational markers
(`shell_signal_guard.REMOTE_SHELL_ENV`) before `BASH_ENV` is set; the test suite
starts every guarded environment in a login-like shape so this cannot regress
silently.

## Design

`shell_signal_guard` (new module) is a small stdlib-only supervisor:

1. Hub adds `BASH_ENV=<generated hook>` plus the guard's absolute interpreter
   and entry paths to the provider's **spawn** environment, for providers where
   the hook was measured to fire (`SUPPORTED_PROVIDERS = {"antigravity"}`).
2. The hook sources in the tool shell and takes the command from
   `BASH_EXECUTION_STRING`; when that is empty the shell is not a `-c` command
   and the hook stays inert. It sets an `ACTIVE` marker so nested shells are
   left alone, restores the provider's own startup file as `BASH_ENV`, and
   `exec`s the guard **in the same pid with the same file descriptors**. Two
   startup files are kept apart: an explicitly inherited `BASH_ENV` applies to
   every shell the provider starts, while the CLI's implicit `~/.bashrc` applies
   only to `-c` tool shells. A launcher script such as `agyx` therefore sources
   only the explicit one and leaves `BASH_ENV` pointing at the hook — a script
   `exec`s the CLI and would otherwise carry its own replaced value into every
   tool shell, and re-running the user's interactive `~/.bashrc` on every launch
   would print over the launcher's output and clobber the session environment.
   A hook left in the environment by an earlier Hub version is never chained:
   `guard_env` treats it as a hook and inherits what it wrapped, and the hook
   itself refuses to source a path under `shell_signal_guard/hook-`.
3. The guard starts `bash -c '<command>'` as its own child in a **fresh process
   group** and blocks `SIGTERM`/`SIGINT`/`SIGHUP`/`SIGQUIT`.
4. It reads each signal with `signal.sigtimedwait`, which reports
   `siginfo.si_pid`:
   * sender is the kernel (`0`), the provider (`getppid()`) or Hub → **a real
     cancellation**: forward it to the command's group, escalate to `SIGKILL`
     after a 2 s grace, and then die by that same signal (step 6 explains why
     that is what an unguarded `bash -c` reports for a signalled child);
   * anything else is an **upward misfire** from inside the command's own tree:
     absorb it, log it, keep the command running.
5. When the guard's parent disappears (Hub Stop, a dying turn, a CLI crash) it
   drains the command's group itself, escalating to `SIGKILL` if a descendant
   traps `SIGTERM`. This is the missing cleanup for the `setsid` tool shells
   described above, and it is also applied when a forwarded cancel leaves a
   trapping descendant behind.
6. The exit status is the command's own; a command killed by a signal is
   reported the way an unguarded `bash -c` reports it, because the guard dies by
   that same signal (including `SIGKILL`, where `signal.signal` raises `EINVAL`
   and the self-kill is still performed). There is no redirection, no extra
   buffering, no `setsid`, and no change to cwd, environment, or file
   descriptors. `$0` and `$1..$n` are carried across as the `-c` *name slot* —
   `bash -c` takes `$0` from the argv element after the command string, not
   from `argv[0]` — together with `-e`, `-u`, `-x`, `-f`, `-C`, `-a` and
   `pipefail`, and the command still runs with the exact `-c` string so a
   tail-call `exec` inside it is unchanged.

Hub-side, `ProcessSession._spawn_environment` installs the overlay on a **copy**
of the spawn environment, at the single spawn seam. That matters twice: the
guard and Hub's pid never enter `_configuration_fingerprint` (which hashes the
provider env, so a backend restart would otherwise look like a launch-setting
change), and a subclass that overrides `_build_provider_env` cannot drop the
guard. `CLAUDE_HUB_DISABLE_SHELL_SIGNAL_GUARD=1` turns it off everywhere.

### Applicability across provider CLIs

| Provider | Shell entry | Status |
| --- | --- | --- |
| `antigravity` (`agy`) | `bash -c` in a direct child of the CLI, own session, `BASH_ENV` passed through | **Fully measured** (this document) and enabled |
| `claude` (2.1.304) | self-contained binary (`~/.local/share/claude/versions/2.1.304`) that does honor an environment shell: it contains `process.env.SHELL` (2 occurrences), `shellPath` (15), `/bin/bash` (7) and `bash -c` (6), plus `BASH_ENV` (9) | **Shell entry measured statically; hook not driven.** The CLI on this host answers `Not logged in`, so no tool command ever ran through it. Left disabled |
| `codex` | shape depends on `PATH` order: `~/.local/bin/codex` is a bash launcher ending in `exec .../node_modules/@openai/codex/bin/codex.js "$@"`, while the `nvm` install (`~/.nvm/versions/node/<v>/bin/codex`) is a `node` symlink to the same `codex.js`, so no bash is involved at all | **Shell entry measured statically; hook not driven** (needs provider auth). The bash-launcher shape is exactly the case that broke this guard once (`agyx`), so it must be re-measured before enabling |
| `cursor-agent` | a bash launcher script, `~/.local/bin/cursor-agent`, ending in `exec -a "$0" "$SCRIPT_DIR/node" ... index.js "$@"` | **Shell entry measured statically; hook not driven**, same note as `codex` |
| `traex` | `~/.local/bin/traex` is installed on this host (an ELF symlink into `~/.local/share/traex/current/`), but its tool-shell entry point was **not** measured | Left disabled because it was not measured, not because it is absent; the module comment names it explicitly so it is not mistaken for "supported by accident" |
| `maso` | no CLI at all: `services/agent_stream/maso_http.py` talks to the model over HTTP/SSE, and no provider process is spawned | Never applies |

The static measurements above (`strings` occurrence counts, launcher `exec` lines)
say only *where* each CLI's shell comes from. They deliberately do not claim the
hook fires: for `claude`/`codex`/`cursor-agent` that requires a logged-in turn in
which a command signals its parent, which was not available on this host.

Enabling a new provider therefore requires repeating the measurements in this
document: a tool command that signals its parent must reproduce the kill, the
hook must be observed firing in that provider's `-c` tool shell (a launcher
script must not consume it), and its cancel path must still work.

### Deliberately rejected alternatives

| Option | Why not |
| --- | --- |
| `trap '' TERM` + `exec` shield | measured: Go overrides the inherited ignore for `SIGTERM`, the CLI still died |
| `setsid` + ignore | same, plus it would hide the command from the provider's own cancel path |
| `LD_PRELOAD` shim in the CLI | Go installs its handlers after C constructors, so the shim's handler is replaced; and a preload would also land in every command in the tree |
| blocked `SIGTERM` mask across `exec` | direction-blind and inherited by every command, so `timeout`, `kill` and daemon shutdown inside the user's commands would silently stop working |
| PID-namespace init | the kernel only protects a namespace init that has **not** installed a handler; the CLI installs one, so `SIGTERM` is still delivered |
| `ptrace` supervisor filtering signal delivery | direction-selective and provider-agnostic, but it stops every signal the Go runtime raises (including its high-frequency preemption signal), and a supervisor bug freezes or kills the CLI. Too much risk for a resident service |
| genericity by default | the hook only helps where the provider passes `BASH_ENV` through to a `bash -c` tool shell. Enabling it for `claude`/`codex`/`cursor`/`maso` without measuring their shell entry point would claim protection that does not exist, so they are explicitly excluded and the extension procedure is "measure first, then add to `SUPPORTED_PROVIDERS`" |

## Hub-side visibility

`ProcessSession._terminate_process(reason=…)` now records why a provider was
torn down (`stop`, `turn-cancel`, `turn-rollover`, `spawn-admission-abort`,
`start-relaunch`, `conversation-rotation`, `turn-recovery-abort`,
`turn-recovery-rollover`) and logs pid/pgid/returncode with it;
`_last_teardown_reason` is cleared on every spawn. A provider that exits from a
signal while no teardown was requested is therefore provably not a Hub-requested
stop: `_describe_returncode` names the signal (`provider was killed by SIGTERM`
instead of `exited with code -15`), and the Antigravity transport logs a warning
and annotates the turn failure with a *likely* origin, in the direction the
guard makes plausible: for `SIGTERM`/`SIGINT`/`SIGHUP`/`SIGQUIT` it names a
command that bypassed the guard (another shell, a service the CLI started, a
direct pid target) or an external sender as the likelier origin when the guard
was installed for that spawn -- the guard absorbs the tool shell's own upward
signal -- and a command the CLI started, tool shell included, as plausible when
it was not; for signals the guard cannot intercept (`SIGKILL`/`SIGSEGV`/
`SIGABRT`) it names a direct target of the CLI, an external kill, the OOM killer
and a crash without asserting which. Hub sees an exit status, not a sender, so
nothing is stated as fact.

What this cannot see: `agy` handles `SIGTERM` in Go and exits `1` with
`error: interrupted`. A non-zero exit is indistinguishable from an ordinary
failure at the transport, so that path gets no annotation at all — the
end-to-end evidence for it is the guard log, not the exit status.

## Independent review and what it changed

Two independent adversarial reviews were run through the shared primary
sub-agent tier (`claude-hub agent run --tier primary`, no explicit
provider/model): one on normal-task side effects (Stop/cancel, orphans, `nohup`,
exit codes, stdin/TTY, shell semantics, robustness, tests) and one on the
generic-vs-provider-only boundary (authority model, fail-open paths,
observability, where to wire the mechanism). Both returned `BLOCK` on the first
revision. What they found, and what happened to each finding:

| Finding | Outcome |
| --- | --- |
| Guard was dead code for Antigravity: `AntigravitySession._build_provider_env` overrides the base builder and never installed the overlay | **Fixed, and moved.** Installation moved to `ProcessSession._spawn_environment` (spawn seam). The override is back to `_build_env()`, because installing it there also polluted `_configuration_fingerprint` with Hub's pid |
| `$PYTHONHOME`/`$PYTHONPATH`/`sitecustomize` could corrupt or break every tool command | **Fixed:** the hook runs `python -I -S` |
| A `TERM`-trapping descendant could outlive the leader on a Stop or a cancel | **Fixed:** both the parent-death and forwarded-cancel paths drain the process group and escalate to `SIGKILL`; covered by a test that traps `TERM` |
| `_exec_unwrapped` leaked Python's ignored `SIGPIPE`/`SIGXFSZ` and a blocked signal mask into the command | **Fixed:** dispositions reset and mask cleared before `exec` |
| Provider `SIGKILL` of the tool-shell pid orphans the command | **Accepted limitation, documented, claim corrected.** `SIGKILL` cannot be intercepted by any supervisor. Because the command runs in its own group, a `killpg` aimed at the guard's group does *not* reach it (measured: `guard_pgid=711403` vs `child_pgid=711415`), so this is *not* identical to unguarded `bash -c`; Hub's own Stop does not rely on it, because the provider's death is detected and drained |
| `agy`'s own `BASH_ENV=~/.bashrc` was dropped, and non-`-c` shells lost their startup file | **Fixed:** the provider's default startup file is chained (`DEFAULT_BASH_ENV`), verified by a test that exports a value from a fake `~/.bashrc`; bash does expand `~` in `BASH_ENV` (measured) |
| bash CLI options (`-e`, `-u`, `-x`, `pipefail`) and `$0` were lost across the extra shell level | **Fixed:** the hook passes `$-`-derived flags and the guard keeps `argv[0]` as the shell name |
| A stale `CLAUDE_HUB_SHELL_GUARD_ACTIVE=1` in the ambient environment silently disabled the hook | **Fixed:** `apply()` clears it |
| The user-facing "signal came from the tool shell" text was wrong for `SIGKILL`/`SIGSEGV`/external kills, and claimed `guard=enabled` from the environment rather than from what was installed | **Fixed:** only `SIGTERM`/`SIGINT`/`SIGHUP`/`SIGQUIT` get the tool-shell explanation, and the guard state is the per-spawn boolean |
| Downward cancel / escalation was untested; the downgrade path was vacuous | **Fixed:** a dedicated test drives the guard directly, sends it `SIGTERM`, and asserts the forwarded log line, the killed command and the signalled exit status |
| `HUB_PID_ENV` staleness, `parent_pid == 1` startup race | `parent_pid <= 1` now runs the command unguarded instead of holding an unkillable orphan; the authority set stays as a fail-safe (Hub's own Stop arrives as parent death, not as a direct signal to the guard) |
| Dropping `SSH_CLIENT` but not `SSH_CONNECTION`/`SSH_TTY` is inconsistent | **Rejected with measurement:** only `SSH_CLIENT`/`SSH2_CLIENT` make bash prefer `~/.bashrc` over `BASH_ENV`; the other two are untouched |
| Guard log is never enabled in production, so absorbed signals are invisible | **Fixed:** the overlay sets a default log path (`<runtime home>/logs/shell-signal-guard.log`), created on demand and rotated at 256 KiB |
| `maso` listed as an inapplicable provider | **Clarified:** Hub talks to `maso` over HTTP/SSE and spawns no CLI shell, so the guard can never apply |

One regression was found by re-running the real provider end to end rather than
by review: restoring `BASH_ENV` for a non-`-c` shell let the `agyx` launcher
script propagate its replaced value into the CLI, so every tool shell silently
stopped sourcing the hook (`error: interrupted` came back). The hook now leaves
`BASH_ENV` alone for non-`-c` shells and sources the explicit startup file
itself. A test reproduces the launcher-script shape.

A second defect was found by a test written for the second review round rather
than by review itself: `run()` blocks its guarded signals, and the early
`parent_pid <= 1` return path left that mask blocked in the calling process.
Every later child inherits the mask, so `SIGTERM` became silently undeliverable
for anything spawned afterwards. `run()` now restores the caller's mask on every
return path (the normal paths end in `exec` or a signalled death, so this only
matters where the guard returns a status), and a regression test asserts the
mask is handed back unchanged.

### Second review round

The first revision was fixed, re-measured end to end (the guarded run above) and
reviewed again by two fresh independent primary-tier agents, one on normal-task
side effects and one on the generic-vs-provider boundary. Both returned `BLOCK`
again; every actionable finding and its outcome:

| Finding (perspective) | Outcome |
| --- | --- |
| `_take_foreground` called `tcsetpgrp` from a background process group, so the guard took `SIGTTOU` and stopped (`state=T`), and it never restored the terminal (A) | **Fixed:** the terminal is only reassigned when this process already owns the foreground group (`os.tcgetpgrp(0) == os.getpgrp()`), `SIGTTOU` is blocked around the call, and `run()` restores the previous group in a `finally`. Deterministic test covers both branches |
| A `SIGKILL`ed command was reported as exit `137` instead of a signalled death, because `signal.signal(SIGKILL, SIG_DFL)` raises `EINVAL` before the self-kill (A) | **Fixed:** each call is isolated and the self-kill is always attempted; the escalation test asserts the guard dies by `SIGKILL` |
| A forwarded cancel only waited for the leader, so a descendant that traps `SIGTERM` outlived a leader that died in ~60 ms (A) | **Fixed:** `_drain_group` shares one grace budget across the leader reap and the group poll before `SIGKILL` on the parent-death path, and `_run_blocked` keeps polling the group against the same deadline after a forwarded cancel. `test_forwarded_cancel_drains_a_trapping_grandchild` covers the forwarded path; the earlier grandchild test only covered provider death |
| The hook dropped `$0`, `$@` and the non-`-e`/`-u` flags; the advertised `/proc/$$/cmdline` fallback was unreachable; `bash -u` without `HOME` aborted the hook; `-x` leaked the guard's own trace (A) | **Fixed:** `$0`/`$@` are passed as the `-c` name slot, `-e`/`-u`/`-x`/`-f`/`-C`/`-a`/`pipefail` are re-applied, the dead fallback is removed (and the CHANGELOG claim with it), `~` is expanded with bash's own rules in a subshell (so the exported value stays literal while the file that gets sourced is the one bash would read, with or without `HOME`), and `-x` is turned off before the hook touches anything and restored for the command |
| Five tests were vacuous: the downward-cancel test never exercised forwarding, the `nohup` test never asserted the daemon survived, the direct-guard test spawned nested guards, and the grandchild trap test trapped in the leader (A) | **Fixed:** a provider double that actually forwards, an aliveness assertion for the daemon, guard-start from the real hook (one guard, this process as the authority), and a grandchild that outlives the leader |
| A cancel that landed before the guard started ran the command unguarded as an unkillable orphan (A) | **Fixed:** it now returns `128 + SIGTERM` and does not run the command; tested by forcing `getppid() == 1` |
| A stale hook digest in the ambient `BASH_ENV` made hook B source hook A, which sourced itself until bash died with `SIGSEGV` (B) | **Fixed twice:** `guard_env` recognizes any generated hook and inherits what it wrapped, and the hook refuses to source a path under `shell_signal_guard/hook-`. Test starts a launcher with a stale hook in `BASH_ENV` and a stale `OUTER` value |
| The CLI's implicit `~/.bashrc` was sourced inside `agyx`, so the user's rc printed over the launcher and clobbered `session.env` (B) | **Fixed:** explicit vs default startup files are separate variables; only `-c` tool shells apply the default. Test asserts a launcher sees a clean environment and no rc output |
| A declining `apply()` left the ambient hook, `BASH_ENV` and guard variables in the environment of an unsupported or disabled provider (B) | **Fixed:** `_scrub` removes every guard variable and the hook it was handed; two tests cover the unsupported and escape-hatch paths |
| The signal-death annotation asserted an origin as fact and its `returncode < 0` gate never fires for `agy`'s Go handler, which exits `1` (B) | **Partly fixed, honestly bounded:** the text is hedged and conditioned on the per-spawn guard flag, and names `SIGKILL`/`SIGSEGV`/`SIGABRT` as external/OOM/crash. A non-zero exit from the CLI's own handler is indistinguishable from a normal failure, so it cannot be annotated; that limit is now stated here instead of implied |
| Worklog errors: `20` vs 33 tests, the `killpg` claim above, `traex` missing, `codex` described only as a launcher (B) | **Fixed** in this document; the test count is now 43 |
| 17 sibling `_terminate_process()` call sites in `claude`/`codex`/`cursor` still log `reason=unspecified`, and two hardcode "exited with code" text; `_shell_signal_guard_active` stayed `True` after a teardown or a failed spawn (B) | **Flag reset fixed** (cleared in `_terminate_process` and when `create_subprocess_exec` raises). The sibling reason tags and the two hardcoded strings are left as-is: they were outside this task's measured scope, no behaviour depends on them, and touching three more transports would widen the diff without changing what the guard does. Recorded as follow-up work |

Two design trade-offs the reviewers raised are deliberately not implemented:

* **Authority by allowlist** (kernel, provider, Hub) absorbs a human
  `kill -TERM <guard_pid>`, which needs `kill -9` and therefore orphans the
  command. Filtering provable descendants instead would honour an operator's
  kill, but every extra rule is a way to let a misfire through, and a dropped
  cancel is recoverable while a killed resident CLI is not.
* **A capability contract on `ProviderSpec`** (an executable probe that proves a
  provider's shell entry, launcher shape and cancel path) would make enabling a
  new provider mechanical instead of a checklist. It is the right next step if a
  second provider is enabled, and it is not needed for one measured provider.

### Third review round

The second fix commit was reviewed again by two fresh independent primary-tier
agents (side effects/correctness, and the generic-vs-provider boundary). Both
returned `BLOCK`; both found that several second-round fixes were incomplete and
that two of them had introduced regressions. Every finding and its outcome:

| Finding (perspective) | Outcome |
| --- | --- |
| `_die_by_signal` unblocked the signal *before* installing `SIG_DFL`, so a second `Ctrl-C` arrived as Python's `KeyboardInterrupt` and printed a traceback into the tool command's stderr instead of dying by the signal (A, B) | **Fixed:** the default disposition is installed first, then the signal is unblocked, then the self-kill; `test_die_by_signal_delivers_a_pending_signal_without_a_traceback` makes the signal pending deterministically and asserts `-SIGINT` with empty stderr |
| A signalled command never restored the controlling terminal, because `_die_by_signal` was called inside the `try` so `finally: _restore_foreground` never ran; the existing terminal test had no controlling terminal at all (`ENOTTY`) (A, B) | **Fixed:** the foreground group is handed back immediately before dying; `test_a_signalled_command_hands_the_terminal_back_before_dying` runs the guard under a real PTY with `TIOCSCTTY` for both a normal and a `kill -TERM $$` exit |
| `bash -x` leaked 19 lines of hook internals (including the command text) and `bash -a` exported seven `_guard_*` variables into the command's environment (A, B) | **Fixed:** the hook's first statement turns `-x` off (inside a stderr-discarded group, so not even that line is traced) and `-a` off, both restored for the command/script; every hook variable is `export -n`'d before `exec`/`return`. `test_hook_hides_its_own_setup_from_bash_xtrace`, `test_bash_xtrace_still_applies_to_a_launcher_script` and `test_hook_does_not_export_its_variables_under_allexport` compare against the provider's own unguarded shape, byte for byte where possible |
| `dceebe79c` moved `~` expansion below the non-`-c` branch, so an explicit `BASH_ENV=~/env.sh` was silently skipped by launcher scripts (a regression against `04a07f812`) (A, B) | **Fixed:** the explicit value is expanded before the branch; `test_launcher_script_expands_an_explicit_tilde_bash_env` compares guarded and unguarded output |
| With `HOME` unset, `${HOME:-}/x` produced a root-level `/.bashrc` and exported it (A, B) | **Fixed:** the value exported to the command stays literal (`~/.bashrc`) and the path that gets sourced is expanded by bash itself -- `$HOME`, or the password database when `HOME` is unset -- so both sides read the same file; covered by `test_hook_keeps_the_literal_startup_path_when_home_is_unset` and the measured `HOME`-unset probe |
| `_scrub` deleted a wrapped user `BASH_ENV` instead of restoring it, and `is_guard_hook` matched any user file under a `shell_signal_guard/` directory named `hook-*.sh`, so a declining `apply()` deleted the provider's own startup file (A, B) | **Fixed:** `_scrub` restores a non-hook `OUTER_BASH_ENV` to `BASH_ENV`, and `is_guard_hook` requires a content-addressed `hook-<12 hex>.sh` name *and* either the current build's digest or the generated header line; `test_scrub_restores_a_wrapped_user_startup_file`, `test_is_guard_hook_rejects_a_lookalike_user_file` and `test_declining_the_overlay_keeps_a_lookalike_user_file` |
| The `/bin/sh` exec fallback passed `-o pipefail` to dash (exit 2, command never runs), and it cleared the caller's whole signal mask instead of restoring it (A, B) | **Fixed:** the fallback carries only the POSIX shape (`-c`, name slot, positional parameters) and restores the mask the caller had before the guard blocked anything; `test_exec_fallback_uses_a_posix_only_argv_for_bin_sh` and `test_exec_fallback_keeps_the_callers_blocked_signals` |
| `_explain_unrequested_signal_death` had inverted logic: it blamed the CLI's own tool shell exactly when the guard was installed and would have absorbed that signal, and it claimed "no tool shell can send this signal" for `SIGKILL`, which `kill -9 $PPID` does (A, B) | **Fixed:** the guarded text names a *bypass or external sender* as the likelier origin, the unguarded text keeps the tool shell as plausible, and the text for signals the guard cannot intercept names a direct target, an external kill, the OOM killer and a crash without asserting which. Tests updated to assert the connective, not just a keyword |
| `_shell_signal_guard_active` stayed `True` after a cancelled `_terminate_process` and after the `_run_turn_recovery` rollover abort, which calls `_terminate_subprocess` directly (B) | **Fixed:** cleared in `_terminate_subprocess` (the shared primitive) and before the await in `_terminate_process`; `test_terminate_subprocess_clears_the_guard_flag` |
| `_drain_group` started a fresh 2 s window when the provider died mid-forward (3.52 s instead of ~2 s), and had dead `status`/`deadline`/`grace` parameters; `HOOK_ENV` was set and never read (A, B) | **Fixed:** the forwarded deadline is passed through, the dead parameters are gone, `HOOK_ENV` is removed; `test_drain_group_shares_an_already_running_budget` asserts a 0.3 s budget is honoured instead of a fresh 2 s |
| A direct `run(..., arg0=None, extra=[...])` put `extra[0]` in `$0` (A, B) | **Fixed:** without `arg0` the shell path fills the name slot, so `extra[0]` stays `$1`; `test_direct_run_keeps_extra_out_of_the_name_slot` |
| The hook sourced the startup file while `BASH_ENV` still named the hook, then overwrote a `BASH_ENV` the file exported (A) | **Fixed:** the provider's own value is exported before sourcing and a value the file export wins; `test_fail_open_hands_the_startup_file_its_own_bash_env` compares both streams against unguarded |
| Escaping via `CLAUDE_HUB_DISABLE_SHELL_SIGNAL_GUARD=" 1 "` did not open the hook's hatch although `disabled()` strips whitespace, and the hook did not check the enable flag its docstring promised (B) | **Fixed:** the hook normalizes whitespace and fails open without `ENABLE_ENV`; `test_escape_hatch_accepts_surrounding_whitespace` and `test_hook_without_the_enable_flag_fails_open` |
| Relative `CLAUDE_HUB_HOME` produced a relative `BASH_ENV` hook path (A) | **Fixed:** `_hook_dir` resolves to an absolute path |
| Documentation overclaims: `128 + signal` for a forwarded cancel, `traex` claimed absent from this host, `-x`/`-a`/terminal-restore claims that did not hold, `_drain_group` credited with the forwarded-cancel drain, "environment untouched", the escape hatch described as restoring the untouched environment (A, B) | **Corrected** in this document and in `CHANGELOG.md`; the guard and the tests are fixed to match, rather than the claims kept |

### Bounds this round confirmed

* **Subreaper hosts:** the pre-startup orphan check compares `getppid() <= 1`.
  Under a `PR_SET_CHILD_SUBREAPER` parent (e.g. `systemd --user`), an orphan is
  reparented to the subreaper and the check misses, so a cancel that races guard
  startup can still run the command. Measured on this host only in its
  non-subreaper shape; recorded as a limitation rather than fixed, because
  detecting "my parent is a subreaper that is not the provider" needs a
  provider-issued pid that does not exist at overlay time.
* **Non-bash tool shells:** `dash`/`zsh`/`fish`, and `bash --posix` in POSIX
  mode, ignore `BASH_ENV`, so the hook never fires while Hub still reports the
  guard enabled and sets `_shell_signal_guard_active = True`. For `agy` the tool
  shell was measured to be `bash`, so this is a scope statement, not a defect.
* **Startup-file tracing:** with `-x` the hook no longer traces itself, and the
  `-c` command's own startup file is traced by the guarded `bash` exactly as
  unguarded. A *launcher script* under `-x` sources its explicit startup file
  with tracing off, because the hook keeps `-x` off while it runs; the script's
  own commands are traced normally. Exact trace parity there is not achievable
  without leaking hook internals, and the hook internals are what must stay out
  of the caller's stderr.
* **`/bin/sh` exec fallback:** if the requested shell has disappeared entirely,
  the command runs under `/bin/sh` with no options at all (only the command and
  its positional parameters are carried, because dash rejects bash-only options
  such as `-o pipefail` with exit 2 and `-C` is not worth a special case). The
  alternative — exiting 2 — loses the command altogether.

### Fourth review round

A fourth independent review (same primary tier, read-only, `dceebe79c..1a5c08f48`)
re-tested the third round's fourteen items: ten were closed, four only partly.
It also found that `main()`'s own fallback had never been reached by the earlier
fix. All five are fixed:

| Finding | Outcome |
| --- | --- |
| `main()`'s `/bin/sh` fallback was dead code (`shutil.which` always returns `/bin/sh`), so a missing `--shell` handed dash the bash-only `-o pipefail` and exited 2; both unwrapped paths in `main()` also cleared a mask the caller had set (M) | **Fixed:** the requested shell is resolved once and the fallback only triggers when nothing resolves, with no options at all; `_exec_unwrapped(restore_mask=None)` leaves the caller's mask untouched and the disabled path uses it. `test_a_missing_shell_falls_back_to_a_posix_shell_without_options`, `test_the_disabled_path_leaves_a_caller_blocked_signal_alone` |
| The Python-side `is_guard_hook` was tightened but the hook's own unwrap still blanked any `*/shell_signal_guard/hook-*` name, silently dropping a user startup file that lived in such a directory (m) | **Fixed:** the hook reads the first line and only unwraps a file that carries the generator's marker (regular files only, so a FIFO cannot block it). `test_hook_keeps_a_lookalike_user_startup_file` |
| Under `-a`, the three scratch variables assigned before `set +a` stayed exported, so a startup file's own subprocesses inherited them (m) | **Fixed:** the hook un-exports them before it restores `-a` and sources anything. `test_a_startup_file_does_not_see_the_hooks_scratch_variables` |
| The forwarded-cancel drain test recorded `$$` in the subshell, which is the leader's pid, so its liveness assertion never checked the grandchild (m) | **Fixed:** the test records `$BASHPID`, so the `sleep` grandchild is the process whose death is asserted |
| Stale inverted signal-death text in this document, an inaccurate "removes the guard's own variables" claim in `CHANGELOG.md`, and a wrong `/bin/sh` fallback note (m) | **Corrected** here and in `CHANGELOG.md` |

## Verification

End-to-end, same prompt, same test, `DISABLE_PROCESS_HEALTH_CHECK` unset. The
baseline takes the `--unguarded` path, which installs no overlay at all, so it is
unaffected by any change in the guard:

```
baseline : status=ERROR   error=interrupted  exit 1  response ""
guarded  : status=SUCCESS exit 0             response "Exit code: 255" + full traceback
           guard log: upward signal 15 from 62787 absorbed; command keeps running
```

Re-measured after the second review round reworked the hook (name slot, two
startup files, stale-hook unwrapping, scrub) on the same prompt and test:

```
guarded  : returncode=0 status=SUCCESS duration=19.2s
           response "The command exited with code 255" + the full
           AttributeError: '_Stream' object has no attribute 'device' traceback
           guard log: guarded child=1009654 shell=/usr/bin/bash parent=1004838 flags=[]
                      upward signal 15 from 1009654 absorbed; command keeps running
```

Re-measured once more after the third review round, on the same prompt and test,
with the hook as it stands (its generated file name is the content digest, so it
changed with every fix):

```
guarded  : returncode=0 status=SUCCESS duration=23.7s
           BASH_ENV=<runtime_home>/runtime/shell_signal_guard/hook-245c43080381.sh
           response "The command exited with code `255`" + the full
           AttributeError: '_Stream' object has no attribute 'device' traceback
           guard log: guarded child=1323195 shell=/usr/bin/bash parent=1321879 flags=[]
                      upward signal 15 from 1323195 absorbed; command keeps running
           SSH_CLIENT/SSH2_CLIENT stripped from the CLI environment
```

Re-measured after the fourth round changed the hook (marker-checked unwrap,
bash-side `~` expansion, un-export before sourcing) and the fallback:

```
guarded  : returncode=0 status=SUCCESS duration=18.0s
           BASH_ENV=<runtime_home>/runtime/shell_signal_guard/hook-9cb9dac51e88.sh
           response "The command exited with code `255`" + the full
           AttributeError: '_Stream' object has no attribute 'device' traceback
           guard log: guarded child=1536959 shell=/usr/bin/bash parent=1535765 flags=[]
                      upward signal 15 from 1536959 absorbed; command keeps running
```

`backend/tests/test_shell_signal_guard.py` (68 tests) drives the real hook and
the real guard process: exit codes 0/7/127-style paths, byte-exact stdout and
stderr, pipelines and 50 KB output, upward `SIGTERM` absorbed with the provider
still alive (plus a control case proving the unguarded provider dies with
`-SIGTERM`), `killpg(0)` from inside the command unable to reach the provider,
`nohup … &` not blocking the shell and the daemon still alive afterwards,
provider death reaping the guarded group (including a leader that dies first
while a trapping grandchild remains), a downward cancel forwarded by a provider
double that actually relays it, escalation to `SIGKILL` reported as a signalled
death, `$0`/`$@`/`-e`/`-f`/`pipefail` compared against the unguarded shell,
a launcher script that must not source the CLI's implicit `~/.bashrc`, a stale
generated hook in the ambient environment, the scrub paths, the cancelled
startup race, the terminal-ownership decision, the escape hatch, script shells
left inert, the environment overlay matrix, teardown-reason logging, and the
Antigravity signal-death annotation. The third round added the cases the review
found broken: `-x` and `-a` compared byte-for-byte against the provider-shaped
unguarded shell (including a nested guarded shell that must keep the options it
was started with), the literal `BASH_ENV` a fail-open path hands back, an
explicit `~/…` override on a launcher script, an escape hatch written with
surrounding whitespace, a user `BASH_ENV` that must survive the scrub, a
look-alike user file that must not be mistaken for a hook, a hook-shaped FIFO
that must not be opened at all, the caller's blocked-signal mask across the
`/bin/sh` fallback, `$0`/`$@` from the direct Python API, the terminal handed
back before a signalled death, a signalled death under a pending `SIGINT`, a
trapping grandchild drained after a forwarded cancel, and the shared drain
budget. The fourth round added what it found uncovered: a missing `--shell`
falling back to a POSIX shell without options, a blocked signal surviving both
unwrapped paths, a look-alike user startup file that must still be sourced, and
a startup file whose own subprocesses must not see the hook's scratch variables
under `-a`.

Reproducing the end-to-end run is safe only when the *harness* is isolated too:
the command under test signals its parent, so a bare
the failing pytest suite executed as the
top-level command of an agent turn would signal that turn's own supervisor.
Drive it from a wrapper process that owns the provider as a child (`agy` becomes
the signal target two levels down, so the harness's own parent is never the
target); when that wrapper is itself a top-level command of an agent turn, also
wrap it in `setsid` so even an unguarded run can only reach its own session. The
baseline and the guarded run in this document were both executed through such a
wrapper, which is why the unguarded baseline could reproduce the kill of `agy`
inside the harness without disturbing the harness itself.

Risks that remain:

* Signal filtering covers `SIGTERM`/`SIGINT`/`SIGHUP`/`SIGQUIT` only. A command
  that sends `SIGKILL` upward cannot be intercepted by any process, and one
  that resolves the CLI through a pid file or `/proc` walk rather than the
  parent link is out of scope.
* Absorbing a non-authority signal is a fail-safe choice: a cancellation from a
  process Hub does not know (a human `kill`, a supervisor outside the authority
  set) is logged and ignored rather than honoured. Stop through Hub is
  unaffected because it kills the provider, which the guard observes as parent
  death.
* The hook only applies to `bash` tool shells. A provider that runs `sh`,
  `zsh`, or a hardcoded non-bash shell would need its own hook.
* The guard needs `signal.sigtimedwait` and `os.posix_spawn` (Linux, and other
  POSIX systems that provide them); elsewhere it declines to install rather
  than degrading.
* A guarded provider environment no longer carries `SSH_CLIENT`/`SSH2_CLIENT`,
  because bash would otherwise read `~/.bashrc` instead of the hook. Those
  markers are informational only, `SSH_CONNECTION`/`SSH_TTY` are untouched, and
  the escape hatch restores the untouched environment. The removal is observable
  to a tool command that inspects them; it is confined to the guard's copy of
  the spawn environment, so `session.env` and `_configuration_fingerprint` keep
  the original values.
