"""Explicit byte budget definitions for system prompts, context packs, and CLI guidance.

Mirrors the CI byte-lock discipline (`context_budget.json`) so accidental prompt
inflation is caught deterministically before it degrades Prompt Cache reuse or
crowds conversation context windows.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

CONTEXT_BUDGET_JSON_PATH = Path(__file__).with_name("context_budget.json")


@lru_cache(maxsize=1)
def load_context_budget_config() -> dict[str, Any]:
    """Load the canonical context byte budget configuration from ``context_budget.json``."""
    raw = json.loads(CONTEXT_BUDGET_JSON_PATH.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("budgets"), dict):
        raise ValueError(f"Invalid context budget config at {CONTEXT_BUDGET_JSON_PATH}")
    return raw


def get_context_budgets() -> dict[str, int | float]:
    """Return the mapping of budget keys to their byte/ratio limits."""
    return dict(load_context_budget_config()["budgets"])


def utf8_byte_len(text: str) -> int:
    """Return the UTF-8 byte length of ``text``."""
    return len(text.encode("utf-8"))
