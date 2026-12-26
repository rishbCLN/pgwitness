"""Cut a long failing run down to the shortest one that still fails the same way."""

from __future__ import annotations

import copy
import time
from collections.abc import Callable
from typing import Any

Step = dict[str, Any]


class Budget:
    """Stops the shrinker after a set time, keeping the best result so far."""

    def __init__(self, seconds: float):
        self.deadline = time.monotonic() + seconds
        self.tries = 0

    def spent(self) -> bool:
        return time.monotonic() >= self.deadline


def cut_list(
    items: list, still_fails: Callable[[list], bool], budget: Budget, keep: int = 0
) -> list:
    """Delta debugging: remove ever smaller chunks while the failure stays."""
    chunk = max(1, len(items) // 2)
    while len(items) > keep and not budget.spent():
        start, removed = 0, False
        while start < len(items) and not budget.spent():
            shorter = items[:start] + items[start + chunk :]
            if len(shorter) >= keep and len(shorter) < len(items):
                budget.tries += 1
                if still_fails(shorter):
                    items, removed = shorter, True
                    continue
            start += chunk
        if chunk == 1 and not removed:
            break
        chunk = max(1, chunk // 2)
    return items


def _with(steps: list[Step], position: int, field: str, value: Any) -> list[Step]:
    changed = copy.copy(steps)
    changed[position] = {**steps[position], field: value}
    return changed


def shrink(
    steps: list[Step], still_fails: Callable[[list[Step]], bool], seconds: float = 45
) -> tuple[list[Step], int]:
    """Return the shortest failing steps found, and how many runs it took."""
    budget = Budget(seconds)
    before = None
    while before != steps and not budget.spent():
        before = steps
        steps = cut_list(steps, still_fails, budget, keep=1)
        for position in range(len(steps)):
            steps = _shrink_step(steps, position, still_fails, budget)
    return steps, budget.tries


def _cut_field(
    steps: list[Step],
    position: int,
    field: str,
    parts: list,
    rebuild: Callable[[list], Any],
    still_fails: Callable[[list[Step]], bool],
    budget: Budget,
) -> list[Step]:
    """Shorten one field of one step. ``rebuild`` turns the kept parts back into the field."""
    if len(parts) < 2:
        return steps
    kept = cut_list(
        parts,
        lambda shorter: still_fails(_with(steps, position, field, rebuild(shorter))),
        budget,
        keep=1,
    )
    return _with(steps, position, field, rebuild(kept))


def _shrink_step(
    steps: list[Step], position: int, still_fails: Callable[[list[Step]], bool], budget: Budget
) -> list[Step]:
    # Rows and ids first: fewer rows make every later try faster.
    for field in ("rows", "ids"):
        parts = steps[position].get(field) or []
        steps = _cut_field(steps, position, field, parts, list, still_fails, budget)

    # Then the text, word by word.
    for number, (row_id, body) in enumerate(steps[position].get("rows") or []):
        rows = steps[position]["rows"]

        def one_row(words: list[str], rows=rows, number=number, row_id=row_id) -> list:
            return [*rows[:number], [row_id, " ".join(words)], *rows[number + 1 :]]

        words = (body or "").split()
        steps = _cut_field(steps, position, "rows", words, one_row, still_fails, budget)
    for field in ("body", "query"):
        words = (steps[position].get(field) or "").split()
        steps = _cut_field(steps, position, field, words, " ".join, still_fails, budget)

    # Last, the simplest question that still gets a wrong answer.
    simpler = [("filter", None)] if steps[position].get("filter") else []
    simpler += [("limit", n) for n in (1, 2, 3, 5) if n < (steps[position].get("limit") or 0)]
    for field, value in simpler:
        if budget.spent() or (field == "limit" and value >= steps[position]["limit"]):
            break
        candidate = _with(steps, position, field, value)
        budget.tries += 1
        if still_fails(candidate):
            steps = candidate
    return steps
