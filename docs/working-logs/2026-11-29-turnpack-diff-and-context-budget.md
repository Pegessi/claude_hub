# TurnPack Incremental Diff and CI Context Byte Budget Guard (2026-11-29)

## Objective

1. Replace full per-turn repetition of Dot's `TurnPack` state sections (`Focus`, `Tracked work`, `Memory`, and `Pending obligations`) with consecutive-turn incremental diffing within the same session while automatically emitting a full baseline on the first turn, after session rotation, or after an idle gap (`> 30m`) / turn-span ceiling (`12` turns).
2. Establish an explicit CI byte-budget configuration (`context_budget.json` + `test_context_budget.py`) covering Dot `SessionPack`, `TurnPack` baseline and incremental modes, Worker bootstrap/assignment prompts, Blind Reviewer prompts, and CLI runtime guidance blocks.

## Key Changes

- **`backend/claude_hub/services/dot/context.py`**:
  - Added per-section SHA-256 item & section fingerprinting for `focus`, `work`, `memory`, and `obligations` in `TurnPack.snapshot`.
  - Distinguished omitted `previous_snapshot` (`_SNAPSHOT_OMITTED` sentinel) from explicit `previous_snapshot=None` so callers passing `None` always emit a full baseline without falling back to cached or `state.json` snapshots.
  - Enforced explicit UTF-8 byte ceilings (`SESSION_PACK_MAX_BYTES = 12000`, `TURN_PACK_MAX_BYTES = 5500`, `_WORKER_PREF_MAX_BYTES = 1900`) alongside character caps in `_take_lines`, `_assemble_session_pack`, `build_turn_pack`, and `recall_worker_preferences`.
  - Implemented `_build_diff_entries` and `_resolve_injected_items` so unchanged sections emit a single-line summary marker (`- (unchanged (N): [id1], ...)`) and modified sections emit only `+ [id] ...` (added), `~ [id] ...` (changed), `- [id] (removed)` (removed), plus a compact count of unchanged IDs.
  - Added `_should_use_incremental_diff` to automatically fall back to a full baseline when `first_turn=True`, `session_turn <= 1`, no prior snapshot exists, time elapsed exceeds `TURN_PACK_DIFF_MAX_AGE` (30 minutes), or turns since the last baseline reach `TURN_PACK_DIFF_MAX_TURNS` (12 turns).
  - Preserved budget-truncation safety so any `+`, `~`, or `-` entry cut by `TURN_PACK_CHARS` / `TURN_PACK_MAX_BYTES` is not marked as delivered in `snapshot` and remains pending for the next turn.
- **`backend/claude_hub/services/dot/runtime/session.py`**:
  - Recorded `prev_turn_pack_snapshot` and `turn_pack_snapshot` on `sent_turns` entries and updated `clear_conversation_association`, `recover_interrupted_deliveries`, `yield_turn`, `_turn_ended`, and `request_rotation` so unconfirmed first-turn retries, interrupted crash recoveries, preempted wake turns, and failed/cancelled turns never treat an undelivered snapshot as a committed baseline.
- **`backend/claude_hub/services/workspace_manager/prompts/{context_budget.json,budget.py,__init__.py}` & `backend/tests/test_context_budget.py`**:
  - Defined explicit UTF-8 byte ceilings for 26 prompt/context surfaces and minimum multi-turn savings ratio (`>= 65%`), verified in `backend/tests/test_context_budget.py` (including multi-byte Chinese fixtures for `SessionPack`, `TurnPack`, and Worker preferences).

## Quantitative Multi-Turn TurnPack Comparison

Measured on the representative active Dot session fixture (`_populate_typical_dot_store` in `backend/tests/test_context_budget.py`: 5 `Focus` items with steps/waiting state, 8 `Tracked work` items, 2 `Pending obligations`, and 3 recalled `Memory` cards).

- **10-Turn Session Composition Formula**:
  - Full repeat baseline total = `Turn 1 baseline` + `9 × post-mutation full baseline` (`2,743 + 9 × 2,710 = 27,133 chars`; `2,788 + 9 × 2,755 = 27,583 UTF-8 bytes`).
  - Incremental diff total = `1 × Turn 1 baseline` + `6 × Turn 2 unchanged` + `2 × Turn 4 single-item delta` + `1 × Turn 3 multi-section delta` (`2,743 + 6 × 564 + 2 × 643 + 1,174 = 8,587 chars`; `2,788 + 6 × 566 + 2 × 647 + 1,192 = 8,670 UTF-8 bytes`).

| Metric | Full Baseline (`Turn 1`) | Consecutive Unchanged (`Turn 2`) | Single-Item Delta (`Turn 4`) | Multi-Item Delta (`Turn 3`) | 10-Turn Session Total (Full Repeat vs Incremental Diff) |
| --- | --- | --- | --- | --- | --- |
| **Characters** | 2,743 chars | 564 chars (`-79.44%`) | 643 chars (`-76.27%`) | 1,174 chars (`-56.68%`) | 27,133 chars → 8,587 chars (**`-68.35%`**) |
| **UTF-8 Bytes** | 2,788 B | 566 B (`-79.70%`) | 647 B (`-76.52%`) | 1,192 B (`-56.73%`) | 27,583 B → 8,670 B (**`-68.57%`**) |
| **Est. Tokens (~4 chars/tok)** | ~686 tokens | ~141 tokens (`-79.45%`) | ~161 tokens (`-76.24%`) | ~294 tokens (`-56.68%`) | ~6,783 tokens → ~2,147 tokens (**`-68.35%`**) |
