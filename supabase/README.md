# Pod Hunter on Supabase

```
001_schema.sql     37 SQLite tables -> 35 Postgres tables + tsvector search
002_policies.sql   Row Level Security on all 35, plus grants
```

Run them in order, in the Supabase SQL editor or via `supabase db push`.

Both files were applied and exercised against a real PostgreSQL 16 instance —
schema creation, RLS enforcement from `anon` and two different authenticated
users, and full-text search — not just written and hoped for.

## Why 35 tables, not 37

The two FTS5 virtual tables (`podcast_fts`, `episode_fts`) become `tsvector`
generated columns on the existing `_search_doc` projection tables, with GIN
indexes. Everything else maps one to one.

## Read this before you point a browser at it

**Supabase exposes every table in the `public` schema through PostgREST.** A
table with RLS disabled is readable — often writable — by anyone holding the
anon key, and that key ships in your frontend bundle. `002_policies.sql` turns
RLS on for all 35 tables and then grants access back deliberately.

Verified behaviour:

| Actor | Can | Cannot |
| --- | --- | --- |
| `anon` | read active/inactive podcasts, episodes, categories, live platform links, metrics, published reviews; insert a report | see rejected shows, read `feeds`, `events`, `saves`, or any operational table |
| authenticated | all of the above, plus their own saves/follows/reviews/interests/notifications/claims | read another user's rows; promote themselves to admin |
| moderator/admin | additionally read feeds, validations, crawl jobs, duplicates, reports, claims, audit log | — |
| `service_role` | everything (bypasses RLS) | — ship this key to a browser and it is over |

Two escalation attempts are blocked by policy and were tested: inserting a row
under someone else's `user_id`, and `update users set role='admin'` on your own
row.

`events` is deliberately closed to the client. Letting a browser insert
behavioural events means anyone with the anon key can forge popularity and
trending — the two numbers the entire discovery surface is built on. Write
events from the backend on the service key, or behind an Edge Function that
validates the session and rate-limits.

## Search

`bm25()` with per-column weights becomes `setweight()` at index time plus
`ts_rank_cd()` at query time:

```sql
select d.title,
       ts_rank_cd('{0.1, 0.3, 0.6, 1.0}', d.search_vector, q) as relevance
from podcast_search_doc d,
     websearch_to_tsquery('english', $1) q
where d.search_vector @@ q
order by relevance desc;
```

Weights are `{D, C, B, A}` — title A, author/categories B, network C,
description D, mirroring `config.RankingWeights.podcast_columns`.

**Use `websearch_to_tsquery`, never `to_tsquery`, on user input.** It accepts
raw text, supports `"quoted phrases"` and `-negation`, and returns empty on
garbage. `to_tsquery('english', 'C++ (2024)')` raises a syntax error — verified.
It is the Postgres equivalent of `search.backend.build_match_query`, so that
function is no longer needed on this path.

Ranking above the relevance score is unchanged: `search/ranking.py` blends
relevance, engagement, freshness and personalization in Python and does not care
where relevance came from.

## The Python data layer

**Ported and tested.** `podhunter/db/dialect.py` gives the repositories one SQL
surface over both backends, and `connect()` takes either a file path or a
`postgres://` DSN:

```bash
export DATABASE_URL='postgresql://...supabase.co:5432/postgres'
python3 -m podhunter.cli --db "$DATABASE_URL" demo
python3 -m podhunter.cli --db "$DATABASE_URL" serve
```

The same 180 tests run against either backend, which is how the port was
validated rather than assumed:

```bash
python3 -m unittest discover -s tests -t .                    # SQLite,  ~12s
PODHUNTER_TEST_DSN='postgresql://...' \
  python3 -m unittest discover -s tests -t .                  # Postgres, ~41s
```

Only four things genuinely differ, and they live in `dialect.py`: `?` vs `%s`
placeholders, `IS ?` vs `IS NOT DISTINCT FROM`, `GROUP_CONCAT` vs `string_agg`,
and `substr(ts,1,10)` vs `to_char`. Everything else is written once — both
databases support `ON CONFLICT DO NOTHING/DO UPDATE` and `RETURNING`, which
removed most of the expected work.

Search picks its implementation from the dialect: `SqliteSearchBackend` (FTS5 +
bm25) and `PostgresSearchBackend` (tsvector + `ts_rank_cd`) share a base class
and differ only in the match predicate, the relevance expression, relevance
normalization, and index rebuild.

### Bugs the port surfaced

Real defects, not translation friction — several were latent on SQLite too:

| Bug | Why it mattered |
| --- | --- |
| `Path()` applied to a DSN | Collapses `postgresql://` to `postgresql:/`, so `connect()` fell through to SQLite and silently created a *file named after the DSN*. Everything "worked" against the wrong database. Now rejected loudly. |
| Bare columns beside aggregates | `SELECT query, COUNT(*) ... GROUP BY LOWER(query)` — SQLite picks an arbitrary row, Postgres refuses. Three queries were relying on undefined behaviour. |
| `? IS NULL OR id > ?` | Postgres cannot infer a parameter's type when it only appears in `IS NULL`. Replaced with a portable `COALESCE`. |
| Booleans as `0`/`1` | SQLite has no boolean type; Postgres rejects `smallint` for `boolean`. |
| Timestamps assumed to be strings | Postgres returns `datetime`; `value[:19]` raised, and the failure was swallowed by a bare `except`, so shows silently never went inactive. |
| `%` inside SQL literals | psycopg scans for placeholders without tracking quoting, so `LIKE '%'` raised. |
| Idle-in-transaction connections | psycopg with `autocommit=False` opens a transaction on the *first read* and holds it. A read-mostly web app accumulates connections that block DDL, `VACUUM` and `TRUNCATE`. Now autocommit, with explicit transactions around writes. |

### Connections

The app opens one connection per request and closes it on teardown. That is fine
behind Supabase's pooler (port 6543, transaction mode) and fine at low volume
directly (port 5432). If you go direct and traffic grows, put a pool in front —
`connect()` is the single place that would change.

## Hosting

Netlify cannot run this: Netlify Functions support JavaScript/TypeScript and Go,
not Python, and the crawler is a long-running job that would not fit in a
function's execution window regardless of language.

Anywhere that runs a Python process works — Render, Railway, Fly.io, a VM. Two
things to deploy:

```bash
gunicorn wsgi:app                                  # the web app
python3 -m podhunter.cli crawl --limit 200         # the crawler, on a schedule
python3 -m podhunter.cli notify                    # daily
```

Both read `DATABASE_URL`, so pointing them at Supabase is configuration, not
code. An hourly `crawl` and a daily `notify` is a complete production schedule.
