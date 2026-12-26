"""The tool must catch bugs we already know about, and stay quiet once they are fixed.

If one of the "caught" tests fails, the tool is broken, and its clean results
on other versions mean nothing.
"""

import pytest

from pgwitness import servers
from pgwitness.builtin import BuiltIn
from pgwitness.engine import hunt, investigate, run_steps
from pgwitness.live import hunt_live
from pgwitness.report import repro_sql
from pgwitness.textsearch import TextSearch
from pgwitness.vectorscale import VectorScale

pytestmark = pytest.mark.docker


def test_old_textsearch_is_caught():
    """pg_textsearch 1.5.1 returns rows in the wrong order (its issue 557)."""
    target = TextSearch()
    with servers.running(target.image("1.5.1")) as server:
        _, found = hunt(server, target, "1.5.1", seconds=30, seed=1)
        assert found, "the known bug was missed"
        finding = investigate(server, target, "1.5.1", *found[0], seconds=20)
        assert finding.repeats == "3 of 3 replays"
        assert len(finding.steps) <= 6

        # The saved script has to show the bug by itself, using plain psql.
        lines = server.psql("CREATE SCHEMA alone; SET search_path = alone, public;\n"
                            + repro_sql(target, finding)).splitlines()  # fmt: skip
        rows = [(int(a), float(b)) for a, b in (line.split("|") for line in lines if "|" in line)]
        limit = finding.steps[-1]["limit"]
        table_rows = rows[-len(finding.failure.table_rows) :]
        index_rows = rows[: len(rows) - len(table_rows)]
        verdict, _ = target.judge({"limit": limit}, index_rows, table_rows)
        assert verdict.kind == finding.failure.kind


def test_fixed_textsearch_is_clean():
    target = TextSearch()
    with servers.running(target.image("1.7.0")) as server:
        tally, found = hunt(server, target, "1.7.0", seconds=20, seed=1)
    assert not found
    assert tally.checks > 200
    assert tally.index_unused == 0


def test_old_vectorscale_is_caught():
    """pgvectorscale 0.7.1 crashes the server when asked about a NULL (its issue 238)."""
    target = VectorScale()
    with servers.running(target.image("0.7.1")) as server:
        _, found = hunt(server, target, "0.7.1", seconds=30, seed=1)
    assert found, "the known bug was missed"
    assert found[0][1].kind == "server crash"


def test_old_brin_is_caught():
    """Postgres 15.2 forgets NULLs in a BRIN index once a normal value follows them."""
    target = BuiltIn()
    with servers.running(target.image("15.2")) as server:
        _, found = hunt(server, target, "15.2", seconds=60, seed=1)
        assert found, "the known bug was missed"
        finding = investigate(server, target, "15.2", *found[0], seconds=20)
        shown = server.psql(repro_sql(target, finding)).splitlines()
    assert finding.failure.kind == "missing rows"
    assert finding.repeats == "3 of 3 replays"
    assert len(finding.steps) <= 6
    assert "brin" in next(step["using"] for step in finding.steps if step["do"] == "index")
    # The saved script has to show the bug by itself, using plain psql.
    rows = len(finding.failure.index_rows) + len(finding.failure.table_rows)
    assert len([line for line in shown if line.isdigit()]) == rows


@pytest.mark.parametrize("target", [BuiltIn(), VectorScale()], ids=lambda target: target.name)
def test_newest_version_is_clean(target):
    with servers.running(target.image(target.latest)) as server:
        tally, found = hunt(server, target, target.latest, seconds=20, seed=1)
    assert not found
    assert tally.checks > 200
    assert tally.index_unused == 0


def test_a_server_crash_is_reported_not_hidden():
    target = TextSearch()
    with servers.running(target.image("1.7.0")) as server:
        conn = server.connect()
        conn.cursor().execute("CREATE EXTENSION pg_textsearch")
        crash = "SELECT pg_terminate_backend(pg_backend_pid())"
        target.sql = lambda step: [crash]
        failure = run_steps(conn, target, [{"do": "vacuum"}], "crash")
    assert failure.kind == "server crash"


def test_postgres_14_3_is_caught():
    """Postgres 14.0 to 14.3 could lose rows while rebuilding an index (fixed in 14.4)."""
    with servers.running("postgres:14.3-alpine") as server:
        result = hunt_live(server, seconds=40)
    assert result.first is not None, "the known bug was missed"
    assert result.first.kind == "missing rows"
    assert result.still_wrong_at_rest
    assert result.postgres_checker != "says the index is fine"


def test_fixed_postgres_is_clean():
    with servers.running("postgres:16-alpine") as server:
        result = hunt_live(server, seconds=20)
    assert result.first is None
    assert not result.errors
    assert result.checks > 50
    assert result.rebuilds > 1
