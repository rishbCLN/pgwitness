"""Runs steps against a server and checks the index after each change."""

from __future__ import annotations

import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import psycopg2

from .servers import Server
from .shrink import shrink

Step = dict[str, Any]

USE_INDEX = [
    "SET enable_seqscan = off",
    "SET enable_indexscan = on",
    "SET enable_bitmapscan = on",
    "SET enable_indexonlyscan = on",
]
USE_TABLE = [
    "SET enable_seqscan = on",
    "SET enable_indexscan = off",
    "SET enable_bitmapscan = off",
    "SET enable_indexonlyscan = off",
]


@dataclass
class Tally:
    """What was really checked. A clean result only means something next to these."""

    rounds: int = 0
    checks: int = 0
    empty: int = 0
    index_unused: int = 0
    failures: Counter = field(default_factory=Counter)

    def add(self, other: Tally) -> None:
        self.rounds += other.rounds
        self.checks += other.checks
        self.empty += other.empty
        self.index_unused += other.index_unused
        self.failures += other.failures


@dataclass
class Failure:
    kind: str
    detail: str
    position: int
    index_rows: list = field(default_factory=list)
    table_rows: list = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass
class Finding:
    target: str
    version: str
    seed: str
    failure: Failure
    steps: list[Step]
    original_steps: int
    tries: int = 0
    repeats: str = ""


def run_all(threads: list[threading.Thread]) -> None:
    for thread in threads:
        thread.start()
    for thread in threads:
        while thread.is_alive():
            thread.join(0.2)  # on Windows, Ctrl+C can not interrupt a join without a limit


def install(conn, target) -> None:
    if target.extension:
        conn.cursor().execute(f"CREATE EXTENSION IF NOT EXISTS {target.extension} CASCADE")


def run_steps(
    conn, target, steps: list[Step], schema: str, tally: Tally | None = None
) -> Failure | None:
    """Run every step in an empty schema and stop at the first wrong answer."""
    tally = tally if tally is not None else Tally()
    cur = conn.cursor()
    cur.execute("SET client_min_messages = warning")
    conn.notices.clear()
    cur.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    cur.execute(f"CREATE SCHEMA {schema}")
    cur.execute(f"SET search_path = {schema}, public")
    cur.execute("SET statement_timeout = '20s'")
    for statement in target.setup_sql():
        cur.execute(statement)

    indexed = False
    for position, step in enumerate(steps):
        try:
            if step["do"] != "check":
                for statement in target.sql(step):
                    cur.execute(statement)
                indexed = indexed or step["do"] == "index"
                continue
            if not indexed:
                continue
            failure = _check(cur, target, step, position, tally)
        except psycopg2.Error as error:
            failure = _error(conn, error, position)
        if failure:
            # Did the server say anything, or was the wrong answer silent?
            failure.warnings = [notice.strip() for notice in conn.notices]
            return failure
    return None


def _check(cur, target, step: Step, position: int, tally: Tally) -> Failure | None:
    query = target.index_query(step)
    for setting in USE_INDEX:
        cur.execute(setting)
    cur.execute("EXPLAIN (COSTS OFF) " + query)
    if not any(target.index in line for (line,) in cur.fetchall()):
        # Without this, two whole-table reads would agree and look like a pass.
        tally.index_unused += 1
        return None
    cur.execute(query)
    index_rows = cur.fetchall()

    for setting in USE_TABLE:
        cur.execute(setting)
    cur.execute(target.table_query(step))
    table_rows = cur.fetchall()

    verdict, matches = target.judge(step, index_rows, table_rows)
    tally.checks += 1
    tally.empty += matches == 0
    if verdict.ok:
        return None
    return Failure(verdict.kind, verdict.detail, position, index_rows, table_rows)


def _error(conn, error: psycopg2.Error, position: int) -> Failure:
    """Every generated statement is valid, so any error is worth a look."""
    message = (str(error).strip().splitlines() or ["unknown error"])[0]
    if conn.closed:
        return Failure("server crash", message, position)
    if isinstance(error, psycopg2.errors.QueryCanceled):
        return Failure("query never finished", message, position)
    return Failure(f"error {error.pgcode}", message, position)


def fails_the_same(server: Server, target, steps: list[Step], schema: str, kind: str) -> bool:
    server.wait()
    conn = server.connect()
    try:
        failure = run_steps(conn, target, steps, schema)
    finally:
        conn.close()
    return failure is not None and failure.kind == kind


def hunt(
    server: Server,
    target,
    version: str,
    seconds: float,
    seed: int,
    workers: int = 2,
    max_findings: int = 1,
) -> tuple[Tally, list[tuple[str, Failure, list[Step]]]]:
    """Run random rounds until time is up or enough failures are found."""
    conn = server.connect()
    install(conn, target)
    conn.close()

    deadline = time.monotonic() + seconds
    total, found, lock, stop = Tally(), [], threading.Lock(), threading.Event()
    problems: list[BaseException] = []

    def work(worker: int) -> None:
        conn = None
        number = 0
        try:
            while time.monotonic() < deadline and not stop.is_set():
                if conn is None or conn.closed:
                    server.wait()
                    conn = server.connect()
                number += 1
                round_seed = f"{seed}-{worker}-{number}"
                steps = target.generate(random.Random(round_seed))
                tally = Tally(rounds=1)
                failure = run_steps(conn, target, steps, f"w{worker}", tally)
                with lock:
                    if failure:
                        tally.failures[failure.kind] += 1
                        found.append((round_seed, failure, steps))
                        if len(found) >= max_findings:
                            stop.set()
                    total.add(tally)
        except BaseException as error:  # a broken worker must not look like a clean run
            problems.append(error)
            stop.set()
        finally:
            if conn is not None and not conn.closed:
                conn.close()

    # Daemon threads, so that Ctrl+C ends the program at once.
    threads = [
        threading.Thread(target=work, args=(number,), daemon=True) for number in range(workers)
    ]
    run_all(threads)
    if problems:
        raise problems[0]
    return total, found


def investigate(
    server: Server,
    target,
    version: str,
    seed: str,
    failure: Failure,
    steps: list[Step],
    seconds: float = 30,
) -> Finding:
    """Replay a failure on its own, then cut it down to the shortest version."""
    steps = steps[: failure.position + 1]
    original = len(steps)

    def still_fails(candidate: list[Step]) -> bool:
        return fails_the_same(server, target, candidate, "shrink", failure.kind)

    repeats = sum(still_fails(steps) for _ in range(3))
    tries = 0
    if repeats == 3:
        steps, tries = shrink(steps, still_fails, seconds)
        server.wait()
        conn = server.connect()
        failure = run_steps(conn, target, steps, "shrink") or failure
        conn.close()
    return Finding(
        target.name, version, seed, failure, steps, original, tries, f"{repeats} of 3 replays"
    )
