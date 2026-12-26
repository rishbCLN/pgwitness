"""Target: the index types that come with Postgres itself.

All of them are exact, so the rule is simple: the index and the whole table must give
the same rows.
"""

from __future__ import annotations

import random
from typing import Any

from .compare import Verdict, compare_sets

Step = dict[str, Any]

# Each index type, and the column it is built on.
INDEXES = {
    "btree (a)": "a",
    "btree (t text_pattern_ops)": "t",
    "hash (a)": "a",
    "hash (t)": "t",
    "brin (a) WITH (pages_per_range = 1)": "a",
    "brin (a int4_minmax_multi_ops) WITH (pages_per_range = 1)": "a",
    "brin (a int4_bloom_ops) WITH (pages_per_range = 1)": "a",
    "brin (t) WITH (pages_per_range = 1)": "t",
    "brin (span range_inclusion_ops) WITH (pages_per_range = 1)": "span",
    "gin (tags)": "tags",
    "gin (tags) WITH (fastupdate = off)": "tags",
    "gist (span)": "span",
    "spgist (span)": "span",
    "spgist (t)": "t",
}
ONLY_EQUALS = ("hash", "bloom")


class BuiltIn:
    """Rows are written as words, such as ``a=5 t=abc g=1 g=2 s=3:9``.

    ``a`` is a number, ``t`` is text, each ``g`` is one tag and ``s`` is a range. The
    shrinker removes words, so a missing word simply means a NULL in that column.
    """

    name = "postgres"
    title = "Postgres"
    extension = None
    index = "facts_idx"
    latest = "18"

    def image(self, version: str) -> str:
        return f"postgres:{version}-alpine"

    # --- making a random run -------------------------------------------------

    def generate(self, rng: random.Random) -> list[Step]:
        using = rng.choice(list(INDEXES))
        highest = rng.choice([5, 50, 100_000])
        in_order = rng.random() < 0.5
        live: list[int] = []
        next_id = 1

        def number(row_id: int | None = None) -> int:
            return row_id if in_order and row_id else rng.randint(0, highest)

        def text() -> str:
            return "".join(rng.choices("abc", k=rng.choice([1, 2, 5, 12])))

        def span() -> str:
            low = number()
            return f"{low}:{low + rng.choice([0, 1, 10, highest])}"

        def body(row_id: int | None = None) -> str:
            words = [f"a={number(row_id)}", f"t={text()}", f"s={span()}"]
            words += [f"g={tag}" for tag in rng.choices(range(12), k=rng.choice([1, 2, 6]))]
            return " ".join(word for word in words if rng.random() > 0.15)

        def rows(count: int) -> list[list]:
            nonlocal next_id
            made = [[row_id, body(row_id)] for row_id in range(next_id, next_id + count)]
            next_id += count
            return made

        def insert(count: int) -> Step:
            made = rows(count)
            live.extend(row_id for row_id, _ in made)
            return {"do": "insert", "rows": made}

        def check() -> Step:
            return {"do": "check", "where": self._condition(rng, using, number, text, span)}

        steps = [insert(rng.choice([1, 20, 600])), {"do": "index", "using": using}]
        if rng.random() < 0.4:
            steps.reverse()
        steps += [check(), check()]
        for _ in range(12):
            action = rng.choices(
                ["insert", "undone", "delete", "update", "vacuum", "tidy", "reindex"],
                weights=[6, 1, 3, 4, 3, 3, 0.5],
            )[0]
            if action == "insert":
                steps.append(insert(rng.choice([1, 3, 30, 300])))
            elif action == "undone":
                steps.append({"do": "undone", "rows": rows(rng.choice([1, 30]))})
            elif action in ("delete", "update"):
                ids = rng.sample(live, min(len(live), rng.choice([1, 20, 300])))
                if not ids:
                    continue
                if action == "delete":
                    gone = set(ids)
                    live = [row_id for row_id in live if row_id not in gone]
                    steps.append({"do": "delete", "ids": ids})
                else:
                    steps.append({"do": "update", "ids": ids, "body": body()})
            elif action == "tidy":
                # The upkeep that Postgres normally does in the background.
                if using.startswith("brin"):
                    call = rng.choice(["brin_summarize_new_values(", "brin_desummarize_range("])
                    call += f"'{self.index}'" + (", 0)" if "desum" in call else ")")
                elif using.startswith("gin"):
                    call = f"gin_clean_pending_list('{self.index}')"
                else:
                    continue
                steps.append({"do": "tidy", "call": call})
            else:
                steps.append({"do": action})
            steps += [check() for _ in range(3)]
        return steps

    def _condition(self, rng: random.Random, using: str, number, text, span) -> str:
        """A random question that this index type is able to answer."""
        column = INDEXES[using]
        can_find_null = not using.startswith(("hash", "gin"))
        if can_find_null and rng.random() < 0.2:
            return f"{column} IS {rng.choice(['', 'NOT '])}NULL".replace("  ", " ")
        if column == "tags":
            tags = ",".join(str(rng.randrange(12)) for _ in range(rng.choice([0, 1, 2, 5])))
            return f"tags {rng.choice(['&&', '@>', '<@', '='])} '{{{tags}}}'::int[]"
        if column == "span":
            operator = rng.choice(["&&", "@>", "<@", "=", "<<", ">>", "-|-"])
            return f"span {operator} {_range(span())}"
        make = number if column == "a" else (lambda: f"'{text()}'")
        if any(word in using for word in ONLY_EQUALS):
            return f"{column} = {make()}"
        if column == "t":
            if using.startswith("btree"):
                return rng.choice([f"t = {make()}", f"t LIKE '{text()}%'", f"t ~>=~ {make()}"])
            if using.startswith("spgist"):
                return rng.choice([f"t = {make()}", f"t ^@ {make()}", f"t ~<~ {make()}"])
        low, high = sorted([make(), make()])
        return rng.choice(
            [
                f"{column} = {low}",
                f"{column} < {low}",
                f"{column} >= {high}",
                f"{column} BETWEEN {low} AND {high}",
                f"{column} IN ({low}, {high})",
            ]
        )

    # --- turning steps into SQL ----------------------------------------------

    def setup_sql(self) -> list[str]:
        # Background cleanup is off so that the same steps always do the same thing.
        return [
            "CREATE TABLE facts (id int PRIMARY KEY, a int, t text, tags int[], span int4range) "
            "WITH (autovacuum_enabled = off)"
        ]

    def sql(self, step: Step) -> list[str]:
        match step["do"]:
            case "insert":
                return [_insert(step["rows"])]
            case "undone":
                return ["BEGIN", _insert(step["rows"]), "ROLLBACK"]
            case "index":
                return [f"CREATE INDEX {self.index} ON facts USING {step['using']}"]
            case "delete":
                return [f"DELETE FROM facts WHERE id IN ({_ids(step)})"]
            case "update":
                return [
                    f"UPDATE facts SET (a, t, tags, span) = ({_columns(step['body'])}) "
                    f"WHERE id IN ({_ids(step)})"
                ]
            case "vacuum":
                return ["VACUUM facts"]
            case "tidy":
                return [f"SELECT {step['call']}"]
            case "reindex":
                return [f"REINDEX INDEX {self.index}"]
        raise ValueError(f"unknown step: {step['do']}")

    def index_query(self, step: Step) -> str:
        return f"SELECT id FROM facts WHERE {step['where']}"

    def table_query(self, step: Step) -> str:
        return self.index_query(step)

    # --- judging the two answers ---------------------------------------------

    def judge(self, step: Step, index_rows: list, table_rows: list) -> tuple[Verdict, int]:
        found, truth = ([row_id for (row_id,) in rows] for rows in (index_rows, table_rows))
        return compare_sets(found, truth), len(truth)


def _range(words: str) -> str:
    low, high = words.split(":")
    return f"int4range({low}, {high})"


def _columns(body: str | None) -> str:
    """Turn ``a=5 t=abc g=1 g=2 s=3:9`` into the SQL for the four columns."""
    parts = [word.split("=", 1) for word in (body or "").split()]
    values = {name: value for name, value in parts}
    tags = [value for name, value in parts if name == "g"]
    return ", ".join(
        [
            values.get("a", "NULL"),
            f"'{values['t']}'" if "t" in values else "NULL",
            f"'{{{','.join(tags)}}}'" if tags else "NULL",
            _range(values["s"]) if "s" in values else "NULL",
        ]
    )


def _insert(rows: list[list]) -> str:
    values = ", ".join(f"({row_id}, {_columns(body)})" for row_id, body in rows)
    return f"INSERT INTO facts VALUES {values}"


def _ids(step: Step) -> str:
    return ", ".join(map(str, step["ids"]))
