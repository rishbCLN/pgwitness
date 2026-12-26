"""Saves a finding as a replayable file, a plain SQL script and a short summary."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .engine import USE_INDEX, USE_TABLE, Finding


def repro_sql(target, finding: Finding) -> str:
    """A script that anyone can paste into psql, with no need for this tool."""
    last = finding.steps[-1]
    lines = [
        f"-- {target.title} {finding.version}: {finding.failure.kind}",
        f"-- {finding.failure.detail}",
        *([f"CREATE EXTENSION IF NOT EXISTS {target.extension} CASCADE;"] * bool(target.extension)),
        *(f"{statement};" for statement in target.setup_sql()),
    ]
    changes = finding.steps[:-1] if last["do"] == "check" else finding.steps
    for step in changes:
        if step["do"] != "check":
            lines += [f"{statement};" for statement in target.sql(step)]
    if last["do"] == "check":
        lines += [
            "",
            "-- 1. The answer from the index:",
            *(f"{setting};" for setting in USE_INDEX),
            f"{target.index_query(last)};",
            "",
            "-- 2. The answer from reading the whole table (every match):",
            *(f"{setting};" for setting in USE_TABLE),
            f"{target.table_query(last)};",
        ]
    return "\n".join(lines) + "\n"


def save(target, finding: Finding, folder: Path) -> Path:
    kind = re.sub(r"[^a-z0-9]+", "-", finding.failure.kind.lower()).strip("-")
    place = folder / f"{target.name}-{finding.version}" / f"{kind}-{finding.seed}"
    place.mkdir(parents=True, exist_ok=True)
    (place / "steps.json").write_text(
        json.dumps(
            {
                "target": finding.target,
                "version": finding.version,
                "seed": finding.seed,
                "kind": finding.failure.kind,
                "detail": finding.failure.detail,
                "repeats": finding.repeats,
                "warnings": finding.failure.warnings,
                "steps": finding.steps,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (place / "repro.sql").write_text(repro_sql(target, finding), encoding="utf-8", newline="\n")
    return place


def summary(finding: Finding) -> str:
    return "\n".join(
        [
            f"WRONG ANSWER: {finding.failure.kind}",
            f"  {finding.failure.detail}",
            f"  warnings from the server: {len(finding.failure.warnings) or 'none, it was silent'}",
            f"  seed {finding.seed}, happened again in {finding.repeats}",
            f"  cut from {finding.original_steps} steps to {len(finding.steps)} "
            f"({finding.tries} tries)",
        ]
    )
