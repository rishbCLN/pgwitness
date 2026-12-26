"""Decide whether the index told the truth.

Every check asks the same question twice in the same state of the database:
once through the index, once by reading the whole table. The whole-table answer
is treated as the truth, because it does not touch the index's own search code.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Verdict:
    ok: bool
    kind: str = ""
    detail: str = ""


OK = Verdict(True)


def compare_ranked(
    index_rows: Sequence[tuple[int, float]],
    full_rows: Sequence[tuple[int, float]],
    limit: int,
    tolerance: float = 0.002,
) -> Verdict:
    """Compare a "best N" answer from an index with the full list of matches.

    Both lists hold (id, score), and a lower score is a better match.
    Rows with equal scores may come back in any order, so ids are never compared
    position by position. Only scores are.
    """
    truth = dict(full_rows)
    ids = [row_id for row_id, _ in index_rows]

    repeated = [row_id for row_id, count in Counter(ids).items() if count > 1]
    if repeated:
        return Verdict(False, "duplicate rows", f"ids returned twice: {repeated[:5]}")

    ghosts = [row_id for row_id in ids if row_id not in truth]
    if ghosts:
        return Verdict(False, "rows that should not match", f"ids: {ghosts[:5]}")

    expected = min(limit, len(full_rows))
    if len(ids) < expected:
        return Verdict(False, "missing rows", f"index gave {len(ids)} rows, expected {expected}")
    if len(ids) > limit:
        return Verdict(False, "too many rows", f"index gave {len(ids)} rows for limit {limit}")

    for row_id, score in index_rows:
        if abs(score - truth[row_id]) > tolerance:
            return Verdict(
                False,
                "wrong score",
                f"id {row_id}: index says {score:.4f}, whole table says {truth[row_id]:.4f}",
            )

    for (left_id, left), (right_id, right) in zip(index_rows, index_rows[1:]):
        if left > right + tolerance:
            return Verdict(
                False,
                "wrong order",
                f"id {left_id} ({left:.4f}) came before better id {right_id} ({right:.4f})",
            )

    best = sorted(score for _, score in full_rows)[:expected]
    for position, ((row_id, score), wanted) in enumerate(zip(index_rows, best), start=1):
        if abs(score - wanted) > tolerance:
            return Verdict(
                False,
                "better row left out",
                f"place {position}: index gave id {row_id} ({score:.4f}), best is {wanted:.4f}",
            )
    return OK


def compare_approximate(
    index_rows: Sequence[tuple[int, float]],
    full_rows: Sequence[tuple[int, float]],
    limit: int,
) -> Verdict:
    """Compare an answer from an index that only promises to come close.

    Order and small misses are allowed. Repeated rows, rows that should not match
    and too few rows are not.
    """
    truth = {row_id for row_id, _ in full_rows}
    ids = [row_id for row_id, _ in index_rows]

    repeated = [row_id for row_id, count in Counter(ids).items() if count > 1]
    if repeated:
        return Verdict(False, "duplicate rows", f"ids returned twice: {repeated[:5]}")
    ghosts = [row_id for row_id in ids if row_id not in truth]
    if ghosts:
        return Verdict(False, "rows that should not match", f"ids: {ghosts[:5]}")
    expected = min(limit, len(truth))
    if len(ids) < expected:
        lost = sorted(truth - set(ids))
        return Verdict(
            False,
            "missing rows",
            f"index gave {len(ids)} rows, expected {expected}; never returned: {lost[:5]}",
        )
    return OK


def compare_sets(index_rows: Iterable, full_rows: Iterable) -> Verdict:
    """Compare two answers where order does not matter but every row must be there."""
    from_index, from_table = Counter(index_rows), Counter(full_rows)
    missing = from_table - from_index
    extra = from_index - from_table
    if missing:
        return Verdict(
            False,
            "missing rows",
            f"index gave {sum(from_index.values())} rows, whole table has "
            f"{sum(from_table.values())}; missing: {sorted(missing)[:5]}",
        )
    if extra:
        return Verdict(False, "extra rows", f"only in the index answer: {sorted(extra)[:5]}")
    return OK
