"""Target: Postgres's own B-tree index, rebuilt while many users change rows.

Both questions are asked inside one frozen view of the data (REPEATABLE READ),
so the two answers must match even though other users keep writing.
"""

from __future__ import annotations

import random
import threading
import time
from dataclasses import dataclass, field

import psycopg2

from .compare import Verdict, compare_sets
from .engine import USE_INDEX, USE_TABLE, run_all
from .servers import Server

ROWS = 3000
QUERY = f"SELECT id FROM live WHERE slow_key(id) BETWEEN 1 AND {ROWS}"

SETUP = f"""
CREATE EXTENSION IF NOT EXISTS amcheck;
DROP TABLE IF EXISTS live;
CREATE OR REPLACE FUNCTION slow_key(k int) RETURNS int IMMUTABLE LANGUAGE plpgsql AS $$
BEGIN
    -- Only the rebuilding user is slowed down. That widens the risky moment.
    IF current_setting('pgwitness.slow', true) = '1' THEN PERFORM pg_sleep(0.0003); END IF;
    RETURN k;
END $$;
CREATE TABLE live (id int PRIMARY KEY, note text) WITH (fillfactor = 50);
INSERT INTO live SELECT g, 'x' FROM generate_series(1, {ROWS}) g;
CREATE INDEX live_idx ON live (slow_key(id));
"""


@dataclass
class LiveResult:
    checks: int = 0
    rebuilds: int = 0
    updates: int = 0
    index_unused: int = 0
    first: Verdict | None = None
    first_after: float = 0.0
    still_wrong_at_rest: bool = False
    postgres_checker: str = ""
    errors: set[str] = field(default_factory=set)


def ask_twice(conn) -> tuple[Verdict, bool]:
    """Return the verdict, and whether the index was really used."""
    cur = conn.cursor()
    try:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        for setting in USE_INDEX:
            cur.execute(setting.replace("SET ", "SET LOCAL ", 1))
        cur.execute("EXPLAIN (COSTS OFF) " + QUERY)
        used = any("live_idx" in line for (line,) in cur.fetchall())
        cur.execute(QUERY)
        from_index = [row_id for (row_id,) in cur.fetchall()]
        for setting in USE_TABLE:
            cur.execute(setting.replace("SET ", "SET LOCAL ", 1))
        cur.execute(QUERY)
        from_table = [row_id for (row_id,) in cur.fetchall()]
        return compare_sets(from_index, from_table), used
    finally:
        if not conn.closed:
            cur.execute("ROLLBACK")


def hunt_live(server: Server, seconds: float, writers: int = 6, seed: int = 1) -> LiveResult:
    setup = server.connect()
    setup.cursor().execute(SETUP)
    setup.cursor().execute("VACUUM ANALYZE live")

    result, lock, stop = LiveResult(), threading.Lock(), threading.Event()
    start = time.monotonic()
    deadline = start + seconds

    rebuilder = server.connect()
    rebuilder.cursor().execute("SET pgwitness.slow = '1'")

    def looping(action, conn=None) -> threading.Thread:
        def loop(conn=conn) -> None:
            conn = conn or server.connect()
            while time.monotonic() < deadline and not stop.is_set():
                try:
                    action(conn)
                except psycopg2.Error as error:
                    if stop.is_set() and isinstance(error, psycopg2.errors.QueryCanceled):
                        break  # we cancelled this rebuild ourselves
                    with lock:
                        result.errors.add(str(error).strip().splitlines()[0])
                    if conn.closed:
                        break
            conn.close()

        return threading.Thread(target=loop, daemon=True)

    def writer(number: int) -> threading.Thread:
        rng = random.Random(f"{seed}-{number}")

        def update(conn) -> None:
            conn.cursor().execute(
                "UPDATE live SET note = %s WHERE id = %s",
                (str(rng.random()), rng.randint(1, ROWS)),
            )
            with lock:
                result.updates += 1

        return looping(update)

    def rebuild(conn) -> None:
        conn.cursor().execute("REINDEX INDEX CONCURRENTLY live_idx")
        with lock:
            result.rebuilds += 1

    def check(conn) -> None:
        verdict, used = ask_twice(conn)
        with lock:
            result.checks += used
            result.index_unused += not used
            if used and not verdict.ok and result.first is None:
                result.first, result.first_after = verdict, time.monotonic() - start
                # Stop the rebuild too, or a fresh index would replace the broken one.
                stop.set()
                rebuilder.cancel()
        time.sleep(0.05)

    threads = [writer(number) for number in range(writers)]
    threads += [looping(rebuild, rebuilder), looping(check)]
    run_all(threads)

    # Everyone has stopped. Is the index still wrong, and does Postgres notice?
    verdict, _ = ask_twice(setup)
    result.still_wrong_at_rest = not verdict.ok
    try:
        setup.cursor().execute("SELECT bt_index_check('live_idx', heapallindexed => true)")
        result.postgres_checker = "says the index is fine"
    except psycopg2.Error as error:
        result.postgres_checker = str(error).strip().splitlines()[0]
    setup.close()
    return result
