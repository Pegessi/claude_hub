# TurnPack Incremental Diff and CI Context Byte Budget Guard (2026-11-29)

## Objective

1. Replace full per-turn repetition of Dot's `TurnPack` state sections (`Focus`, `Tracked work`, `Memory`, and `Pending obligations`) with consecutive-turn incremental diffing within the same session while automatically emitting a full baseline on the first turn, after session rotation, or after an idle gap (`> 30m`) / turn-span ceiling (`12` turns).
2. Establish an explicit CI byte-budget configuration (`context_budget.json` + `test_context_budget.py`) covering Dot `SessionPack`, `TurnPack` baseline and incremental modes, Worker bootstrap/assignment prompts, Blind Reviewer prompts, and CLI runtime guidance blocks.

## Key Changes

- **`backend/claude_hub/services/dot/context.py`**:
  - Added per-section SHA-256 item & section fingerprinting for `focus`, `work`, `memory`, and `obligations` in `TurnPack.snapshot`.
  - Implemented `_build_diff_entries` and `_resolve_injected_items` so unchanged sections emit a single-line summary marker (`- (unchanged (N): [id1], ...)`) and modified sections emit only `+ [id] ...` (added), `~ [id] ...` (changed), `- [id] (removed)` (removed), plus a compact count of unchanged IDs.
  - Added `_should_use_incremental_diff` to automatically fall back to a full baseline when `first_turn=True`, `session_turn <= 1`, no prior snapshot exists, time elapsed exceeds `TURN_PACK_DIFF_MAX_AGE` (30 minutes), or turns since the last baseline reach `TURN_PACK_DIFF_MAX_TURNS` (12 turns).
  - Preserved budget-truncation safety so any `+`, `~`, or `-` entry cut by `TURN_PACK_CHARS` is not marked as delivered in `snapshot` and remains pending for the next turn.
- **`backend/claude_hub/services/dot/runtime/session.py`**:
  - Persisted `turn_pack_snapshot` across turns in the active session and recorded `prev_turn_pack_snapshot` on in-flight turn records so preempted (`yield_turn`), unacknowledged, or failed/cancelled (`_turn_ended`) turns roll back the snapshot cleanly.
- **`backend/claude_hub/services/workspace_manager/prompts/{context_budget.json,budget.py,__init__.py}` & `backend/tests/test_context_budget.py`**:
  - Defined explicit UTF-8 byte ceilings for 26 prompt/context surfaces and minimum multi-turn savings ratio (`>= 65%`), verified in `backend/tests/test_context_budget.py`.

## Quantitative Multi-Turn TurnPack Comparison

Measured on a representative active Dot session (5 Focus items with steps/waiting state, 8 Tracked work items, 2 Pending obligations, and 3 recalled Memory cards):

| Metric | Full Baseline (`Turn 1`) | Consecutive Unchanged (`Turn 2`) | Single-Item Delta (`Turn 4`) | Multi-Item Delta (`Turn 3`) | 10-Turn Session Total (Full Repeat vs Incremental Diff) |
| --- | --- | --- | --- | --- | --- |
| **Characters** | 2,758 chars | 560 chars (`-79.7%`) | 638 chars (`-76.9%`) | 853 chars (`-69.1%`) | 27,850 chars → 7,247 chars (**`-74.0%`**) |
| **UTF-8 Bytes** | 2,802 B | 566 B (`-79.8%`) | 644 B (`-77.0%`) | 863 B (`-69.2%`) | 28,290 B → 7,349 B (**`-74.0%`**) |
| **Est. Tokens (~4 chars/tok)** | ~690 tokens | ~140 tokens (`-79.7%`) | ~160 tokens (`-76.8%`) | ~213 tokens (`-69.1%`) | ~6,963 tokens → ~1,812 tokens (**`-74.0%`**) |
