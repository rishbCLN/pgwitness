"""Target: pg_textsearch, a full-text ranking (BM25) index for Postgres."""

from __future__ import annotations

import random
from typing import Any

from .compare import Verdict, compare_ranked
from .servers import Release, build_image, release_of

Step = dict[str, Any]

_RELEASES = "https://github.com/timescale/pg_textsearch/releases/download"
WORDS = [f"w{number}" for number in range(40)]
_COMMONNESS = [1 / (number + 1) for number in range(40)]


def quote(text: str | None) -> str:
    return "NULL" if text is None else "'" + text.replace("'", "''") + "'"


class TextSearch:
    name = "textsearch"
    title = extension = "pg_textsearch"
    index = "docs_idx"
    latest = "1.7.0"
    releases = {
        "1.5.1": Release(
            f"{_RELEASES}/v1.5.1/pg-textsearch-v1.5.1-pg17-{{arch}}.zip",
            {
                "amd64": "ed4410e8b6879a8971cd87fd03853f182e47b85b199c9bfcd9b34f159caba9fb",
                "arm64": "e65f953e99f47c05dde88a031884cf36ea269bcb62377f554b76ddb4d13fdc3e",
            },
        ),
        "1.7.0": Release(
            f"{_RELEASES}/v1.7.0/pg-textsearch-v1.7.0-pg17-{{arch}}.zip",
            {
                "amd64": "16deee97622f9b34cd2afd72a34aa960347a67d51025910e43e8e3cf7205a6cd",
                "arm64": "246e6e5da1ff79e6dac1ef52a3ee30582f84fa0704c5b7b785bc88aaa897b181",
            },
        ),
    }

    def image(self, version: str) -> str:
        return build_image(
            f"pgwitness/textsearch:{version}",
            "pgvector/pgvector:pg17",
            release_of(self, version),
            self.extension,
        )

    # --- making a random run -------------------------------------------------

    def generate(self, rng: random.Random) -> list[Step]:
        """Build a full run up front, so the same seed always gives the same run."""
        live: list[int] = []
        next_id = 1

        def body() -> str | None:
            if rng.random() < 0.03:
                return rng.choice([None, ""])
            length = rng.choice([1, 3, 8, 20, 60, 300])
            return " ".join(rng.choices(WORDS, weights=_COMMONNESS, k=length))

        def rows(count: int) -> list[list]:
            nonlocal next_id
            made = [[next_id + offset, body()] for offset in range(count)]
            next_id += count
            return made

        def insert(count: int) -> Step:
            made = rows(count)
            live.extend(row_id for row_id, _ in made)
            return {"do": "insert", "rows": made}

        steps = [insert(rng.choice([1, 5, 50, 400])), {"do": "index"}]
        if rng.random() < 0.25:
            steps.reverse()

        for _ in range(12):
            action = rng.choices(
                ["insert", "undone", "delete", "update", "vacuum", "spill", "merge", "reindex"],
                weights=[6, 1, 3, 3, 3, 3, 1, 0.5],
            )[0]
            if action == "insert":
                steps.append(insert(rng.choice([1, 10, 200])))
            elif action == "undone":
                steps.append({"do": "undone", "rows": rows(rng.choice([1, 10, 100]))})
            elif action in ("delete", "update"):
                share = rng.choice([2, 3, 7])
                ids = [row_id for row_id in live if row_id % share == 0]
                if not ids:
                    continue
                if action == "delete":
                    live = [row_id for row_id in live if row_id % share]
                    steps.append({"do": "delete", "ids": ids})
                else:
                    steps.append({"do": "update", "ids": ids, "body": body()})
            else:
                steps.append({"do": action})
            steps.extend(self._check(rng) for _ in range(3))
        return steps

    def _check(self, rng: random.Random) -> Step:
        return {
            "do": "check",
            "query": " ".join(rng.sample(WORDS, rng.choice([1, 1, 2, 4]))),
            "limit": rng.choice([1, 5, 10, 50]),
            "filter": f"id % 3 = {rng.randrange(3)}" if rng.random() < 0.2 else None,
        }

    # --- turning steps into SQL ----------------------------------------------

    def setup_sql(self) -> list[str]:
        # Background cleanup is off so that the same steps always do the same thing.
        return ["CREATE TABLE docs (id int PRIMARY KEY, body text) WITH (autovacuum_enabled = off)"]

    def sql(self, step: Step) -> list[str]:
        match step["do"]:
            case "insert":
                return [self._insert(step["rows"])]
            case "undone":
                return ["BEGIN", self._insert(step["rows"]), "ROLLBACK"]
            case "index":
                return [
                    f"CREATE INDEX {self.index} ON docs USING bm25 (body) "
                    "WITH (text_config = 'simple')"
                ]
            case "delete":
                return [f"DELETE FROM docs WHERE id IN ({_ids(step)})"]
            case "update":
                return [f"UPDATE docs SET body = {quote(step['body'])} WHERE id IN ({_ids(step)})"]
            case "vacuum":
                return ["VACUUM docs"]
            case "spill":
                return [f"SELECT bm25_spill_index('{self.index}')"]
            case "merge":
                return [f"SELECT bm25_force_merge('{self.index}')"]
            case "reindex":
                return [f"REINDEX INDEX {self.index}"]
        raise ValueError(f"unknown step: {step['do']}")

    def _insert(self, rows: list[list]) -> str:
        values = ", ".join(f"({row_id}, {quote(body)})" for row_id, body in rows)
        return f"INSERT INTO docs VALUES {values}"

    def index_query(self, step: Step) -> str:
        score = self._score(step)
        where = f" WHERE {step['filter']}" if step.get("filter") else ""
        select = f"SELECT id, {score} AS score FROM docs{where}"
        return f"{select} ORDER BY {score} LIMIT {step['limit']}"

    def table_query(self, step: Step) -> str:
        where = f" WHERE {step['filter']}" if step.get("filter") else ""
        return f"SELECT id, {self._score(step)} AS score FROM docs{where} ORDER BY 2, 1"

    def _score(self, step: Step) -> str:
        return f"body <@> to_bm25query({quote(step['query'])}, '{self.index}')"

    # --- judging the two answers ---------------------------------------------

    def judge(self, step: Step, index_rows: list, table_rows: list) -> tuple[Verdict, int]:
        """Rows that do not match the query score 0 (or NULL), so they are dropped first."""
        found, truth = _matches(index_rows), _matches(table_rows)
        return compare_ranked(found, truth, step["limit"]), len(truth)


def _ids(step: Step) -> str:
    return ", ".join(map(str, step["ids"]))


def _matches(rows: list) -> list[tuple[int, float]]:
    return [(row_id, float(score)) for row_id, score in rows if score is not None and score < 0]
