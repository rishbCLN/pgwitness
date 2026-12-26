# pgwitness

[![test](https://github.com/rishbCLN/pgwitness/actions/workflows/test.yml/badge.svg)](https://github.com/rishbCLN/pgwitness/actions/workflows/test.yml)

Finds Postgres indexes that give wrong answers.

An index is meant to be a shortcut to the same answer. When it has a bug, Postgres usually gives no
error: rows are just missing or in the wrong order. pgwitness makes random changes to a table and
asks each question twice, once through the index and once by reading the whole table. If the answers
differ, it replays the failure and cuts it down to a short SQL script.

Here it is on Postgres 15.2, which has a bug in BRIN indexes:

```
$ pgwitness hunt postgres --version 15.2
Postgres 15.2: 3893 checks in 118 rounds (1941 had no matching rows, 0 skipped because Postgres did not use the index)
WRONG ANSWER: missing rows
  index gave 0 rows, whole table has 1; missing: [1]
  warnings from the server: none, it was silent
  seed 1-0-59, happened again in 3 of 3 replays
  cut from 12 steps to 4 (30 tries)
  saved in findings/postgres-15.2/missing-rows-1-0-59
```

The saved `repro.sql` runs in plain `psql`. Shortened, it is:

```sql
CREATE TABLE facts (id int PRIMARY KEY, a int, t text, tags int[], span int4range);
CREATE INDEX facts_idx ON facts USING brin (t) WITH (pages_per_range = 1);
INSERT INTO facts VALUES (1, NULL, NULL, '{5}', NULL);
INSERT INTO facts VALUES (2, NULL, 'bcbccbccbaac', NULL, NULL);
SELECT id FROM facts WHERE t IS NULL;  -- the index finds nothing, the table has row 1
```

## Use it

You need Python 3.11+ and Docker. It never touches your own databases: every server it uses is a
throwaway container that it starts and removes itself.

```
pip install git+https://github.com/rishbCLN/pgwitness

pgwitness hunt postgres                       # Postgres's own index types, newest version
pgwitness hunt postgres --version 16.4        # any version that has a postgres:<version>-alpine image
pgwitness hunt textsearch --seconds 300       # an add-on, for longer
pgwitness live --image postgres:14.3-alpine   # rebuild an index while many users write
pgwitness replay findings/.../steps.json      # run a saved failure again
pgwitness clean                               # remove leftover pgwitness containers
```

Exit codes: 0 no wrong answers, 1 something was found, 2 nothing could be checked. So it can run in
CI as it is. Use `--seed` to try different random changes.

## What it checks

| Command | What | Known bug it must catch |
| --- | --- | --- |
| `hunt postgres` | B-tree, hash, BRIN, GIN, GiST and SP-GiST, one user | 15.2 forgets NULLs in BRIN indexes (fixed in 15.4) |
| `hunt textsearch` | [pg_textsearch](https://github.com/timescale/pg_textsearch), one user | 1.5.1 returns rows in the wrong order ([issue 557](https://github.com/timescale/pg_textsearch/issues/557)) |
| `hunt vectorscale` | [pgvectorscale](https://github.com/timescale/pgvectorscale), one user | 0.7.1 crashes on a NULL question ([issue 238](https://github.com/timescale/pgvectorscale/issues/238)) |
| `live` | B-tree, many users, constant rebuilds | 14.3 loses rows during a rebuild (fixed in 14.4) |

pgvectorscale is approximate, so small misses and order are allowed there. Repeated rows, rows that
should not match, and rows that are never returned even by the widest search are not.

## Why a clean result can be trusted

- A check only counts if Postgres really used the index. Skipped checks are shown.
- The known bugs above are permanent tests. If one is missed, the tool is broken.
- Any database error or crash counts as a finding, because every generated statement is valid.

## Limits

- "No wrong answers" means none were found, not that none exist.
- The whole-table answer is taken as the truth. A bug that breaks both answers the same way is
  missed.
- `hunt postgres` compares which rows come back, not their order.
- `hunt vectorscale` only uses `num_neighbors` of 20 or more (50 or more with labels), and leaves out
  one combination of settings that is still being looked into.
- `live` failures depend on timing, so they are not shortened or replayed.
- Crashes in the middle of a write and standby copies are not covered.

## Reporting what it finds

Findings are saved in `findings/` in the current folder. Before reporting one, run its `repro.sql` on
a clean install of the newest version and search the project's existing issues. Send crashes and
memory bugs to the project's private security contact, not to its public issue list.

## Working on it

```
git clone https://github.com/rishbCLN/pgwitness && cd pgwitness
pip install -e .[dev]
pytest -m "not docker"    # a few seconds
pytest -m docker -n 4     # real servers, side by side
```

To add an index, copy the shape of `src/pgwitness/builtin.py`: make random steps, turn them into SQL,
judge the two answers. Then add a test that catches a known bug in it.

## License

MIT
