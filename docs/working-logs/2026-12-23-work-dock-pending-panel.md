# Working Log: Empty Subagents Panel Behind "N 待验收"

Date: 2026-12-23
Branch: `feat/bug-3391e39b`
Base: `f5c2b2635` (`main`)

## Goal

Dot reported that the pane-chrome pill showed `● 4 待验收` and the panel that opened
from it contained nothing. The pill counter comes from
`subagentWorkDockBreakdown(unifiedChips)` in
`frontend/src/features/chat/presentation/subagentJump.ts`; the panel lists the same
`unifiedChips` through `ChatSubagentList`. A count of 4 therefore means four rows
existed, so the rows were not filtered away by the data layer.

## Root cause

The panel has two layouts selected by pane width in
`frontend/src/features/chat/components/ChatUnifiedWorkDock.vue`:

- narrow pane (`gutter < 250px`): the `.work-dock-popover` dialog, positioned
  relative to the dock (`position: relative`), and mobile uses a fixed bottom sheet;
- wide pane (`gutter >= 250px`, i.e. pane width >= 1360px): a right-gutter
  `aside.work-dock-rail` that the pill shows/hides by toggling `userCollapsed`.

The rail markup lived inside `.pane-chrome`
(`frontend/src/components/TerminalPane.vue`), and `.subagent-dock.is-rail` only reset
the dock itself to `position: static`. The nearest positioned ancestor was still
`.pane-chrome`, which is `position: absolute; top: 6px; right: 8px` and exactly 24px
tall (one `--pane-chrome-control-size` row). The rail is
`position: absolute; top: 40px; right: 12px; bottom: 84px`, so its used height was
`24 - 40 - 84 = -100px`, which CSS clamps to `0`. With `overflow-y: auto` the rows
rendered into a zero-height box: the pill kept its count, and expanding it produced
no visible content.

Git history shows how this happened: `6a82173fc` rendered the wide-pane list as a
drop-down anchored under the pill (`top: calc(100% + 8px); max-height: min(70vh, 560px)`),
which the 24px chrome still contained. `558940699` turned it into a pane-gutter rail
with `top: 40px; bottom: 84px`, but the containing block was never moved from
`.pane-chrome` to `.terminal-pane`.

The count and the list rows themselves used one predicate
(`linkedTask.pendingApproval && !linkedTask.needsAttention`, with pending rows placed
in `group: 'active'`), so no data-level split was involved. A regression test now
locks that invariant.

## Fix

- `ChatUnifiedWorkDock.vue` teleports the rail into the `.terminal-pane` element
  (`<Teleport :to="paneEl ?? 'body'" :disabled="!paneEl">`), so `top/right/bottom`
  resolve against the pane box. `.work-dock-rail` gets `box-sizing: border-box` and
  `z-index: 3` so it paints above `.pane-structured` (2) and below `.pane-chrome` (5)
  without pushing its padding outside the measured gutter width.
- The `ResizeObserver` now records pane height as well as width, and the desktop
  popover uses it (`popoverStyle`) to bound `max-height` to the pane, so
  `.terminal-pane`'s `overflow: hidden` cannot clip rows in a short pane.
- `presentation/subagentJump.ts` exports `isAwaitingAcceptance()`; the pill counter
  (`subagentWorkDockBreakdown`) and the row action label (`ChatSubagentRow.vue`) both
  read it, so the count and the rendered acceptance rows share one definition.

## Verification

- `frontend/tests/unifiedWorkDockPending.test.mjs`:
  - builds the reported state (4 acceptance rows: two hydrated Task cards, two
    Subagent fallback records, plus a duplicate/archived child, a running Task,
    a failed Task and a native row), and asserts
    `breakdown.pendingApproval === active rows with isAwaitingAcceptance === 4`,
    that no acceptance row sits in the collapsed `Earlier` section, and that every
    acceptance row exposes title, `3/3 等你验收` stage, `等你验收` label and
    `canOpen: true`;
  - asserts the rail is teleported to the pane (`closest<HTMLElement>('.terminal-pane')`,
    `:to="paneEl ?? 'body'"`, `:disabled="!paneEl"`), that `.work-dock-rail` keeps
    pane-relative `top: 40px / right: 12px / bottom: 84px` with `z-index: 3`, and that
    the popover is height-bounded by the measured pane;
  - asserts the pill counter, row action label and list partition share the predicate.
- `npm run test:unit` (`node --test tests/*.test.mjs`): 1774 tests pass.
- `npm run typecheck` (`vue-tsc --noEmit`): no errors.
- `npm run build`: succeeds (existing chunk-size warnings only).

Note: this repository has no `vitest` dependency or config; frontend unit tests run
through the existing `node --test tests/*.test.mjs` harness that
`./scripts/verify.sh frontend-tests` uses, so the regression test is written for that
harness rather than adding a second test runner.

## Remaining risk

No browser binary is available in this environment (`~/.cache/ms-playwright` is empty),
so the 0-height rail was verified by the CSS containing-block rule and the source
contract test, not by a rendered screenshot. The pre-existing Playwright checks
(`frontend/tests/browser_subagent_jump_card.py`, `browser_native_subagent_dock.py`)
cover the popover layout and should be re-run where a browser is installed.

## Rework after review round 1

The independent reviewer found a second clipping path in the narrow desktop layout,
and it is real. `.work-dock-popover` used `right: 0` with `.subagent-dock` as its
containing block. The dock is the left-most child of `.pane-chrome`, whose
`max-width: 55%` and `right: 8px` leave the dock's right edge well inside the pane:

- 769-870px viewport with the default 240px sidebar -> pane width 519-620px. With
  the chrome capped at `55%` (285-341px), the dock's right edge sits at roughly
  x=322 on a 519px pane, so a 376px panel starts at x=-54 and `.terminal-pane`'s
  `overflow: hidden` cuts the header, status dots and row titles.
- 2x1 split panes on 1280-1440px desktops give the same 512-592px pane widths.

Fix: the dock now carries `is-popover` (only while the desktop popover is open) which
sets `position: static`, so the panel's `right: 0` resolves against `.pane-chrome`
(pane right edge minus 8px) while it stays a DOM child of the dock, keeping
outside-pointer dismissal (`rootRef.contains`) intact. `popoverStyle` also clamps
`max-width` to `paneWidth - 16px`, so a pane narrower than the 376px design width
still keeps the panel inside with an 8px margin. The vertical offset is unchanged:
`top: calc(100% + 6px)` resolves against the chrome's 24px height instead of the
dock's identical 24px height.

Regression coverage: `frontend/tests/unifiedWorkDockPending.test.mjs` adds
"desktop popover stays inside a narrow pane instead of clipping at its left edge",
which asserts the chrome geometry (`position: absolute; right: 8px; max-width: 55%`),
`.terminal-pane { overflow: hidden }`, the `is-popover` state and class, the
`position: static` rule, the `right: 0` anchor and the `paneWidth - 16px` clamp.

