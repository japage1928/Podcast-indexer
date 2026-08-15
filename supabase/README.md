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

## What is NOT done: the Python data layer

The schema is ported. **The application's SQL is not.** `podhunter/repo/*` and
`podhunter/search/sqlite_fts.py` are written in SQLite dialect and will not run
against Postgres unchanged. Measured surface:

| Construct | Count | Postgres form |
| --- | --- | --- |
| `?` placeholders | ~598 | `%s` (psycopg) |
| `INSERT OR IGNORE` | 18 | `INSERT ... ON CONFLICT DO NOTHING` |
| `strftime(...)` | 10 | `now()`, `date_trunc` |
| `cursor.lastrowid` | 9 | `INSERT ... RETURNING id` |
| `IS ?` (null-safe compare) | 8 | `IS NOT DISTINCT FROM %s` |
| `PRAGMA` | 7 | not applicable |
| `UPDATE OR IGNORE` | 4 | `ON CONFLICT DO NOTHING` or a guarded `WHERE` |
| `MATCH` / `bm25()` | 5 | `@@` / `ts_rank_cd` |
| `GROUP_CONCAT` | 1 | `string_agg` |
| `substr(created_at,1,10)` | 1 | `date_trunc('day', created_at)` |

Seven files are affected: `db/__init__.py`, `repo/{admin,episodes,podcasts,users}.py`,
`search/{backend,sqlite_fts}.py`.

That is a real piece of work, not a find-and-replace — roughly a day. The
repository pattern is what makes it tractable: all SQL is already confined to
those seven files, and the 180 tests define the expected behaviour, so a
`PostgresSearchBackend` and a psycopg-flavoured repo set can be validated
against the same suite.

## Netlify

**Netlify cannot host the Flask app.** Netlify Functions run JavaScript/TypeScript
and Go; Python is not a supported runtime. The crawler is worse — it is a
long-running job that would not fit in a function's execution window regardless
of language.

Workable shapes, cheapest first:

1. **Keep Python, move hosting.** Flask on Render / Railway / Fly.io, Postgres on
   Supabase, crawler as a scheduled worker on the same host. Nothing is
   rewritten; only `DATABASE_URL` and the repo dialect change. Netlify is unused.
2. **Netlify for the frontend only.** A JS frontend on Netlify talking to
   Supabase through PostgREST (RLS is already written for exactly this), with the
   crawler on a small worker somewhere. The Flask templates get rewritten; the
   Python ingest pipeline survives untouched.
3. **Supabase-native.** Edge Functions (Deno) plus `pg_cron` for scheduling. This
   means rewriting the crawler in TypeScript — the RSS parser, quality scorer and
   deduplication logic are about 1,200 lines of the most load-bearing code in the
   project, so this is the most expensive path and I would not pick it first.

Option 1 preserves everything already built and tested. Option 2 is reasonable if
a JS frontend matters to you. Either way Supabase stays as the database, and both
files here apply as written.
