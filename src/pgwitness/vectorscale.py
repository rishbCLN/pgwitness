"""Target: pgvectorscale, a DiskANN index for finding the nearest vectors.

This index is approximate and says so. It may return rows slightly out of order,
and it may miss a close match. So neither of those counts as a bug here. What does
count: a row returned twice, a row the filter should have removed, and rows that are
never returned even when the search is told to look at everything.
"""

from __future__ import annotations

import random
from typing import Any

from .compare import Verdict, compare_approximate
from .servers import Release, build_image, release_of

Step = dict[str, Any]

_RELEASES = "https://github.com/timescale/pgvectorscale/releases/download"
OPERATORS = {"vector_cosine_ops": "<=>", "vector_l2_ops": "<->", "vector_ip_ops": "<#>"}


class VectorScale:
    """Rows and questions are written as words, such as ``v=[0.1,0.2] l=3``.

    ``v`` is the vector and each ``l`` is a label. The shrinker removes words, so
    text that lost its ``v`` simply means a NULL vector.
    """

    name = "vectorscale"
    title = "pgvectorscale"
    extension = "vectorscale"
    index = "items_idx"
    latest = "0.9.1"
    releases = {
        "0.7.1": Release(
            f"{_RELEASES}/0.7.1/pgvectorscale-0.7.1-pg17-{{arch}}.zip",
            {
                "amd64": "4fbad7c9664d547ed1d3b8ce6ea67b6118ac42be0befa2779f2bc96482f8609d",
                "arm64": "ca0226921265fbed60bfe5a408cea87bb676daf5563cd2714dca44136d069b7c",
            },
        ),
        "0.9.0": Release(
            f"{_RELEASES}/0.9.0/pgvectorscale-0.9.0-pg17-{{arch}}.zip",
            {
                "amd64": "4cc8e0f233bf2d34d460efcd01bf91e11c36969ddc7c6ef06af933d817294429",
                "arm64": "d17b618b27639d7db6c840a4041d20f5554326ba28d794ff3a67641a80d2a2f8",
            },
        ),
        "0.9.1": Release(
            f"{_RELEASES}/0.9.1/pgvectorscale-0.9.1-pg17-{{arch}}.zip",
            {
                "amd64": "0e1594f09ec2f648be77e9bc8a0dced1a1f2fa8961c53a2c3fe54d7080c10c2b",
                "arm64": "86ef56b4fd6e5203c324b04f9558bbb8757df9a65e794c95ac23b950bb0158b7",
            },
        ),
    }

    def image(self, version: str) -> str:
        return build_image(
            f"pgwitness/vectorscale:{version}", "pgvector/pgvector:pg17", release_of(self, version)
        )

    # --- making a random run -------------------------------------------------

    def generate(self, rng: random.Random) -> list[Step]:
        size = rng.choice([3, 8, 32])
        operators = rng.choice(list(OPERATORS))
        labelled = rng.random() < 0.5
        centres = [[rng.gauss(0, 1) for _ in range(size)] for _ in range(4)]
        shape = rng.choice(["spread", "groups", "repeats"])
        repeats = [_vector(rng.gauss(0, 1) for _ in range(size)) for _ in range(5)]
        live: list[int] = []
        next_id = 1

        def vector() -> str:
            if shape == "repeats" and rng.random() < 0.7:
                return rng.choice(repeats)
            if shape == "groups":
                return _vector(value + rng.gauss(0, 0.05) for value in rng.choice(centres))
            return _vector(rng.gauss(0, 1) for _ in range(size))

        def body() -> str:
            words = [] if rng.random() < 0.03 else [f"v={vector()}"]
            if labelled:
                words += [f"l={label}" for label in rng.sample(range(6), rng.choice([0, 1, 1, 3]))]
            return " ".join(words)

        def rows(count: int) -> list[list]:
            nonlocal next_id
            made = [[next_id + offset, body()] for offset in range(count)]
            next_id += count
            return made

        def insert(count: int) -> Step:
            made = rows(count)
            live.extend(row_id for row_id, _ in made)
            return {"do": "insert", "rows": made}

        def check() -> Step:
            # Now and then the question itself is NULL. That is legal, and matches nothing.
            words = [] if rng.random() < 0.03 else [f"v={vector()}"]
            if labelled and rng.random() < 0.6:
                words += [f"l={label}" for label in rng.sample(range(6), rng.choice([1, 2]))]
            return {
                "do": "check",
                "query": " ".join(words),
                "operator": OPERATORS[operators],
                "limit": rng.choice([10, 50, 10000]),
                "filter": f"id % 3 = {rng.randrange(3)}" if rng.random() < 0.2 else None,
            }

        # The add-on refuses plain storage for labels and for inner product.
        plain_allowed = not labelled and operators != "vector_ip_ops"
        # Left out for now: this combination is still being looked into.
        if shape == "repeats" and operators == "vector_cosine_ops":
            plain_allowed = False
        index = {
            "do": "index",
            "operators": operators,
            "labelled": labelled,
            "layout": rng.choice(["memory_optimized", "plain"]) if plain_allowed else None,
            # A graph with fewer links than this trades away rows for size.
            "neighbors": rng.choice([50, 100] if labelled else [20, 50]),
        }
        steps = [{"do": "table", "size": size}, insert(rng.choice([1, 20, 200, 600])), index]
        if rng.random() < 0.3:
            steps[1], steps[2] = steps[2], steps[1]
        steps.append(check())
        for _ in range(8):
            action = rng.choices(
                ["insert", "undone", "delete", "update", "vacuum", "reindex"],
                weights=[5, 1, 4, 3, 5, 0.5],
            )[0]
            if action == "insert":
                steps.append(insert(rng.choice([1, 20, 150])))
            elif action == "undone":
                steps.append({"do": "undone", "rows": rows(rng.choice([1, 20, 100]))})
            elif action == "delete":
                share = rng.choice([2, 3, 10])
                keep_few = rng.random() < 0.4
                ids = [i for i in live if (i % share != 0) == keep_few]
                if ids:
                    gone = set(ids)
                    live = [i for i in live if i not in gone]
                    steps.append({"do": "delete", "ids": ids})
            elif action == "update":
                chosen = rng.sample(live, min(len(live), rng.choice([1, 20, 100])))
                if chosen:
                    steps.append({"do": "update", "rows": [[i, body()] for i in chosen]})
            else:
                steps.append({"do": action})
            steps += [check(), check()]
        return steps

    # --- turning steps into SQL ----------------------------------------------

    def setup_sql(self) -> list[str]:
        # Ask the index to look as widely as it can, so that a missing row is not
        # just the result of a quick search.
        return ["SET diskann.query_search_list_size = 10000", "SET diskann.query_rescore = 1000"]

    def sql(self, step: Step) -> list[str]:
        match step["do"]:
            case "table":
                return [
                    f"CREATE TABLE items (id int PRIMARY KEY, spot vector({step['size']}), "
                    "labels smallint[]) WITH (autovacuum_enabled = off)"
                ]
            case "insert":
                return [f"INSERT INTO items VALUES {_values(step['rows'])}"]
            case "undone":
                return ["BEGIN", f"INSERT INTO items VALUES {_values(step['rows'])}", "ROLLBACK"]
            case "index":
                columns = f"spot {step['operators']}" + (", labels" if step["labelled"] else "")
                options = f"num_neighbors = {step['neighbors']}"
                if step["layout"]:
                    options += f", storage_layout = {step['layout']}"
                return [
                    f"CREATE INDEX {self.index} ON items USING diskann ({columns}) WITH ({options})"
                ]
            case "delete":
                return [f"DELETE FROM items WHERE id IN ({', '.join(map(str, step['ids']))})"]
            case "update":
                return [
                    "UPDATE items SET spot = n.spot, labels = n.labels "
                    f"FROM (VALUES {_values(step['rows'])}) n (id, spot, labels) "
                    "WHERE items.id = n.id"
                ]
            case "vacuum":
                return ["VACUUM items"]
            case "reindex":
                return [f"REINDEX INDEX {self.index}"]
        raise ValueError(f"unknown step: {step['do']}")

    def index_query(self, step: Step) -> str:
        return (
            f"SELECT id, {self._distance(step)} AS distance FROM items{_where(step)} "
            f"ORDER BY {self._distance(step)} LIMIT {step['limit']}"
        )

    def table_query(self, step: Step) -> str:
        return (
            f"SELECT id, {self._distance(step)} AS distance FROM items{_where(step)} ORDER BY 2, 1"
        )

    def _distance(self, step: Step) -> str:
        vector = _parse(step["query"])[0]
        # Postgres drops the ORDER BY for a plain NULL, and then the index is never asked.
        vector = "(SELECT NULL::vector)" if vector.startswith("NULL") else vector
        return f"spot {step['operator']} {vector}"

    # --- judging the two answers ---------------------------------------------

    def judge(self, step: Step, index_rows: list, table_rows: list) -> tuple[Verdict, int]:
        """Rows with a NULL vector are not indexed, so they are dropped first."""
        found = [(row_id, distance) for row_id, distance in index_rows if distance is not None]
        truth = [(row_id, distance) for row_id, distance in table_rows if distance is not None]
        return compare_approximate(found, truth, step["limit"]), len(truth)


def _vector(values) -> str:
    return "[" + ",".join(f"{value:.3f}" for value in values) + "]"


def _parse(words: str | None) -> tuple[str, str]:
    """Turn ``v=[1,2] l=3`` into the SQL for a vector and an array of labels."""
    parts = (words or "").split()
    vectors = [part[2:] for part in parts if part.startswith("v=")]
    labels = [part[2:] for part in parts if part.startswith("l=")]
    return (
        f"'{vectors[0]}'::vector" if vectors else "NULL::vector",
        f"'{{{','.join(labels)}}}'::smallint[]",
    )


def _values(rows: list[list]) -> str:
    return ", ".join("({}, {}, {})".format(row_id, *_parse(body)) for row_id, body in rows)


def _where(step: Step) -> str:
    conditions = [step["filter"]] if step.get("filter") else []
    if "l=" in step["query"]:
        conditions.append(f"labels && {_parse(step['query'])[1]}")
    return " WHERE " + " AND ".join(conditions) if conditions else ""
