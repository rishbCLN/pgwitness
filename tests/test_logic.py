"""Fast tests that need no database."""

import random

import pytest

from pgwitness import servers
from pgwitness.builtin import BuiltIn
from pgwitness.cli import main
from pgwitness.compare import compare_approximate, compare_ranked, compare_sets
from pgwitness.engine import Failure, Finding, Tally, _check
from pgwitness.report import repro_sql
from pgwitness.shrink import shrink
from pgwitness.textsearch import TextSearch
from pgwitness.vectorscale import VectorScale

TRUTH = [(1, -5.0), (2, -4.0), (3, -4.0), (4, -1.0)]


@pytest.mark.parametrize(
    ("rows", "limit", "kind"),
    [
        ([(1, -5.0), (2, -4.0)], 2, ""),
        ([(1, -5.0), (3, -4.0)], 2, ""),  # equal scores: either row is right
        (TRUTH, 10, ""),
        ([(1, -5.0), (1, -5.0)], 2, "duplicate rows"),
        ([(1, -5.0), (9, -4.0)], 2, "rows that should not match"),
        ([(1, -5.0)], 2, "missing rows"),
        ([(1, -5.0), (2, -4.0)], 1, "too many rows"),
        ([(1, -5.0), (2, -3.0)], 2, "wrong score"),
        ([(2, -4.0), (1, -5.0)], 2, "wrong order"),
        ([(1, -5.0), (4, -1.0)], 2, "better row left out"),
    ],
)
def test_ranked_answers(rows, limit, kind):
    verdict = compare_ranked(rows, TRUTH, limit)
    assert (verdict.ok, verdict.kind) == (not kind, kind)


def test_set_answers():
    assert compare_sets([1, 2, 3], [3, 2, 1]).ok
    assert compare_sets([1, 2], [1, 2, 3]).kind == "missing rows"
    assert compare_sets([1, 2, 2], [1, 2]).kind == "extra rows"


@pytest.mark.parametrize(
    ("ids", "limit", "kind"),
    [
        ([1, 2, 3, 4], 10, ""),
        ([4, 1], 2, ""),  # out of order and not the closest: allowed for this kind of index
        ([1, 2, 2], 3, "duplicate rows"),
        ([1, 9], 2, "rows that should not match"),
        ([1, 2, 3], 10, "missing rows"),
        ([], 1, "missing rows"),
    ],
)
def test_approximate_answers(ids, limit, kind):
    verdict = compare_approximate([(row_id, 0.0) for row_id in ids], TRUTH, limit)
    assert (verdict.ok, verdict.kind) == (not kind, kind)


def test_vector_words_become_sql():
    target = VectorScale()
    insert = {"do": "insert", "rows": [[1, "v=[1,2] l=3 l=4"], [2, "l=5"], [3, None]]}
    assert target.sql(insert) == [
        "INSERT INTO items VALUES (1, '[1,2]'::vector, '{3,4}'::smallint[]), "
        "(2, NULL::vector, '{5}'::smallint[]), (3, NULL::vector, '{}'::smallint[])"
    ]
    check = {"do": "check", "query": "v=[1,2] l=3", "operator": "<=>", "limit": 5}
    assert "WHERE labels && '{3}'::smallint[]" in target.index_query(check | {"filter": None})
    assert "WHERE id > 1 AND labels &&" in target.table_query(check | {"filter": "id > 1"})


def test_built_in_words_become_sql():
    insert = {"do": "insert", "rows": [[1, "a=5 t=abc g=1 g=2 s=3:9"], [2, None]]}
    assert BuiltIn().sql(insert) == [
        "INSERT INTO facts VALUES (1, 5, 'abc', '{1,2}', int4range(3, 9)), "
        "(2, NULL, NULL, NULL, NULL)"
    ]


@pytest.mark.parametrize(
    "target", [BuiltIn(), TextSearch(), VectorScale()], ids=lambda target: target.name
)
def test_same_seed_gives_the_same_run(target):
    first, again, other = (target.generate(random.Random(seed)) for seed in ("a", "a", "b"))
    assert first == again
    assert first != other


@pytest.mark.parametrize(
    "target", [BuiltIn(), TextSearch(), VectorScale()], ids=lambda target: target.name
)
def test_generated_runs_never_reuse_an_id(target):
    for seed in range(30):
        steps = target.generate(random.Random(seed))
        added = [step for step in steps if step["do"] in ("insert", "undone")]
        ids = [row_id for step in added for row_id, _ in step["rows"]]
        assert len(ids) == len(set(ids))


def test_shrink_keeps_only_what_matters():
    steps = [{"do": "insert", "rows": [[n, f"w{n} filler text"] for n in range(50)]}]
    steps += [{"do": "vacuum"}, {"do": "spill"}] * 5
    steps += [{"do": "check", "query": "w7 w8 w9", "limit": 50, "filter": "id % 3 = 1"}]

    def still_fails(candidate):
        words = {
            word for step in candidate for _, body in step.get("rows", []) for word in body.split()
        }
        checks = [step for step in candidate if step["do"] == "check"]
        spilled = any(step["do"] == "spill" for step in candidate)
        return bool("w7" in words and spilled and checks and "w7" in checks[0]["query"])

    small, _ = shrink(steps, still_fails, seconds=5)
    assert small == [
        {"do": "insert", "rows": [[7, "w7"]]},
        {"do": "spill"},
        {"do": "check", "query": "w7", "limit": 1, "filter": None},
    ]


def test_shrink_stops_when_time_is_up():
    steps = [{"do": "vacuum"} for _ in range(20)]
    small, tries = shrink(steps, lambda candidate: True, seconds=0)
    assert small == steps
    assert tries == 0


class FakeCursor:
    """Answers EXPLAIN with a fixed plan and gives no rows otherwise."""

    def __init__(self, plan):
        self.plan, self.last = plan, ""

    def execute(self, statement):
        self.last = statement

    def fetchall(self):
        return [(self.plan,)] if self.last.startswith("EXPLAIN") else []


@pytest.mark.parametrize(
    ("plan", "checks", "unused"), [("Seq Scan on docs", 0, 1), ("Index Scan using docs_idx", 1, 0)]
)
def test_a_check_only_counts_if_the_index_was_used(plan, checks, unused):
    tally = Tally()
    step = {"do": "check", "query": "w1", "limit": 5, "filter": None}
    assert _check(FakeCursor(plan), TextSearch(), step, 0, tally) is None
    assert (tally.checks, tally.index_unused) == (checks, unused)


def test_script_quotes_text_and_leaves_out_old_checks():
    check = {"do": "check", "query": "w1", "limit": 5, "filter": None}
    steps = [{"do": "insert", "rows": [[1, "it's"], [2, None]]}, check, {"do": "index"}, check]
    script = repro_sql(
        TextSearch(), Finding("textsearch", "1.5.1", "x", Failure("k", "d", 3), steps, 4)
    )
    assert "(1, 'it''s'), (2, NULL)" in script
    assert script.count("LIMIT 5") == 1


def test_download_with_a_wrong_hash_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(servers, "CACHE", tmp_path)
    (tmp_path / "addon.zip").write_bytes(b"changed")
    with pytest.raises(servers.ServerError, match="wrong hash"):
        servers.fetch(servers.Release("https://example.invalid/addon.zip", {"amd64": "0"}), "amd64")


def test_missing_package_or_network_is_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(servers, "CACHE", tmp_path / "not" / "made" / "yet")
    release = servers.Release("http://127.0.0.1:1/addon-{arch}.zip", {"amd64": "0"})
    with pytest.raises(servers.ServerError, match="no package for arm64"):
        servers.fetch(release, "arm64")
    with pytest.raises(servers.ServerError, match="could not download .*addon-amd64.zip"):
        servers.fetch(release, "amd64")


@pytest.mark.parametrize("content", [None, "not json", "[]", '{"target": "unknown"}'])
def test_replay_of_a_bad_file_is_reported(content, tmp_path, capsys):
    if content is not None:
        (tmp_path / "steps.json").write_text(content)
    assert main(["replay", str(tmp_path / "steps.json")]) == 2
    assert "is not a saved finding" in capsys.readouterr().err


def test_unknown_version_is_reported(capsys):
    assert main(["hunt", "textsearch", "--version", "0.0.0"]) == 2
    assert "unknown version" in capsys.readouterr().err
