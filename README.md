# Pod Hunter

A podcast and episode discovery engine. It crawls RSS feeds, builds a canonical
database with full history, indexes everything for search, and learns from what
people actually do with it.

Pod Hunter does not host audio. It helps you find a show and sends you to where
you already listen.

```bash
pip install -r requirements.txt
python3 -m podhunter.cli demo      # sample data through the real pipeline
python3 -m podhunter.cli serve     # http://127.0.0.1:5000
```

The demo signs you in as `demo@podhunter.local` / `demodemo` (admin).

For real data:

```bash
python3 -m podhunter.cli seed feeds.txt   # queue feeds or websites
python3 -m podhunter.cli crawl            # discover -> fetch -> ... -> index
python3 -m podhunter.cli serve
```

## Stack

Python 3.9+, Flask, and either SQLite or PostgreSQL. Flask is the only required
dependency (psycopg only if you use Postgres); HTTP, RSS parsing, search,
quality scoring and recommendations are all standard library. No build step, no
CDN, no client-side framework — the product is search and browse, both of which
are faster rendered on the server.

`connect()` takes a file path or a `postgres://` DSN and the application is
identical either way:

```bash
python3 -m podhunter.cli serve                                  # SQLite
DATABASE_URL='postgresql://...' python3 -m podhunter.cli serve  # Supabase
```

SQLite is the default because a read-mostly directory handles millions of rows
in one file with no operations at all. Postgres is there for when you want
managed hosting, connection pooling and concurrent writers. See
`supabase/README.md` for the schema, Row Level Security, and what the port
changed.

## Layout

```
podhunter/
  config.py            tunable weights: ranking, quality, signals, trending
  models.py            the shapes passed between layers
  db/schema.py         the SQLite schema, with the reasoning inline
  db/dialect.py        one SQL surface over SQLite and Postgres
  repo/                all SQL lives here — podcasts, episodes, users, events, admin
  ingest/              http, rss, quality, dedupe, platforms, pipeline
  search/              backend interface, SQLite + Postgres implementations, ranking
  recommend/engine.py  profiles, affinity, shelves
  web/                 routes, templates, one stylesheet
  notifications.py     new-episode and discovery fan-out
  cli.py               operator commands
supabase/              Postgres schema + Row Level Security
tests/                 180 tests, offline, runnable on either backend
```

## Data model

The schema splits into three concerns, and that split is the main design
decision.

**Identity is separate from metadata.** `podcasts` holds a stable internal id
and almost nothing else. A feed URL is an *attribute* of a podcast, never its
identity — shows change feeds, get acquired, and merge. `podcast_current` holds
the latest known metadata; `podcast_revisions` records every meaningful change,
which makes "renamed in 2024, left the network in 2025" a query rather than an
archaeology project.

**Feeds are inputs, not podcasts.** Several feeds can point at one show. Only a
show's *primary* feed is authoritative about what has been removed — a mirror
usually carries a shorter window, and letting it prune would retire the real
back catalogue.

**Episodes outlive their feed.** Most feeds expose only the last 50 items. When
an episode disappears we mark it `unavailable`, stamp `removed_at`, and
deactivate its listening links. The metadata stays searchable and nothing in the
UI implies you can still play it.

**Behaviour is an append-only log.** `events` is the only place behaviour is
recorded. Popularity, trending and personalization are all computed from it, so
a scoring change is a recompute rather than a migration. `podcast_metrics` is a
cache that can be rebuilt from scratch at any time.

A note on uniqueness that bit during development and is now documented in the
schema: **SQLite treats NULLs as distinct in a UNIQUE constraint.** So
`UNIQUE (user_id, podcast_id, episode_id)` does *not* stop duplicate saves when
`episode_id` is NULL. Every "one row per target" rule here is expressed as a
pair of partial unique indexes instead.

Migrations run off `PRAGMA user_version` and are append-only.

## Search

Ranking blends four inputs in the order the product needs them:

1. **Query relevance** — bm25, weighted so title beats author beats body
2. **Engagement** — Pod Hunter's own popularity, from observed activity
3. **Freshness** — decays over ~2 years but never reaches zero, because an
   inactive podcast is still a real podcast
4. **Personalization** — this user's interests and behaviour

Each is normalized to roughly 0..1 before weighting, so tuning a weight in
`config.RankingWeights` has a predictable effect. The weights are asserted by a
test, so reordering them is a deliberate act.

Personalization enters only as a ranking term. It reorders what matched; it
never hides a genuine result.

Every filter in the product spec is implemented: kind, category, topic, date
range, active/inactive, language, explicit, duration, publishing frequency,
trending, popular, platform availability, creator, network. Sorting: relevance,
popularity, trending, newest, most reviewed, alphabetical, personalized.

User input never reaches FTS5 raw. `build_match_query` quotes every term, so
searching `C++ (2024)` returns results instead of a syntax error, while
`"quoted phrases"` and `AND`/`OR`/`NOT` still work.

## Popular vs trending

Deliberately different measurements:

- **Popular** — total observed activity, log-scaled so one viral week cannot
  permanently dwarf every other show.
- **Trending** — *acceleration*: this week's activity against the preceding
  weeks' baseline, smoothed, with a floor of real activity so three clicks on a
  dead feed cannot look like a rocket.

That is what lets a small show with genuine momentum out-trend a large flat one.
On a brand-new install, popularity falls back to recently-active shows so the
home page works; trending returns nothing until something is genuinely
accelerating. An empty trending shelf is honest.

## Personalization

Interests picked at onboarding provide the cold start and are **capped**;
behaviour accumulates without a cap, so what you do eventually outweighs what
you said. Signals decay with a 45-day half-life, so last year's obsession stops
dominating. "Not interested" and "hide" are hard suppressions, not soft
penalties. Turning personalization off in settings makes the profile genuinely
empty — no stored signal is consulted at all.

Anonymous visitors get session-based recommendations from a random cookie id,
and that history is adopted onto the account if they sign up.

## What Pod Hunter does not claim to know

Click-outs are recorded as *"this person left for Spotify"* — never as a listen.
Nothing in the product infers, displays, or scores what happens after someone
leaves. Popularity is explicitly "popular on Pod Hunter", not a global audience
estimate.

Listening links come from two places: URLs discovered in the feed, and
deterministic search URLs on the big platforms. The second kind is labelled `↗`
and described as a search, because we have not verified that page exists.

## Sponsored placement

Sponsored results are fetched by a separate repository, rendered in labelled
slots, and never touch the organic scorer — no column on `sponsored_campaigns`
is readable from the ranking path. A test asserts that activating a campaign
leaves organic ordering byte-identical.

## The two seams

**Swapping the search engine.** Everything talks to
`search.backend.SearchBackend`. Ranking is deliberately *not* part of that
contract — backends return candidates with a relevance score, and
`search.ranking.blend` combines it with the rest. Moving to OpenSearch means
writing one class, not touching a route or a template.

**Adding semantic search.** Chunks of the retrieval path already return ranked
id lists, and `search.backend.rrf_fuse` is written and tested:

```python
keyword_ids = [hit.podcast_id for hit in backend.search_podcasts(q, filters, 100, 0)[0]]
vector_ids  = vector_index.nearest(embed(q))
ordered     = rrf_fuse(keyword_ids, vector_ids)
```

Reciprocal Rank Fusion reads only rank position, so the two systems need no
score calibration and swapping the embedding model changes nothing else.

The recommender has the same property: `ProfileVector` is a plain dict of
scores, so a learned model just has to produce the same structure.

## Admin

A first-class surface, not an afterthought: podcast search/edit/merge/split/
status/force-refresh/history, feed health with crawl history and stored
snapshots, per-decision validation signals, user management, creator claims,
moderation queues (reports, flagged reviews, duplicate candidates, creator
metadata submissions), sponsored campaigns, category taxonomy, analytics, and an
audit log. Every mutation writes an audit row.

## Testing

```bash
python3 -m unittest discover -s tests -t .                     # SQLite,  ~12s

PODHUNTER_TEST_DSN='postgresql://...' \
  python3 -m unittest discover -s tests -t .                   # Postgres, ~41s
```

180 tests, entirely offline — a fixture feed generator and a fake transport
stand in for the network, so the whole crawler runs in about twelve seconds.

**The same 180 tests run against both databases.** That is the point of the
dialect layer in `db/dialect.py`: testing on SQLite while shipping on Postgres
would mean the tests stop testing what actually runs.

They cover the QA list from the spec: malformed feeds and bare ampersands, Atom,
feed URL changes, renames, artwork and network changes, deleted episodes,
inactive podcasts, duplicate feeds and duplicate episodes, spam feeds, crawler
failures and backoff, creator claims and unauthorized access, review abuse,
recommendation feedback, user deletion, history deletion, personalization
opt-out, search ranking and every filter, sponsored/organic separation, open
redirects, stored XSS, session handling, and a cold-start check that a fresh
install does not render an empty home page.

Mobile and desktop layouts, plus the absence of horizontal overflow, were
verified in a real browser.

## Operations

```bash
python3 -m podhunter.cli crawl --limit 200 --workers 8
python3 -m podhunter.cli analytics     # recompute popularity and trending
python3 -m podhunter.cli notify        # queue new-episode alerts
python3 -m podhunter.cli reindex       # rebuild the search index
```

A cron entry running `crawl` hourly and `notify` daily is a complete production
schedule for V1. What keeps it cheap: conditional GET means an unchanged feed
transfers nothing, a body-hash check means an unchanged body is never reparsed,
and failing feeds back off exponentially instead of being retried forever.

Fetches run in a thread pool; every database write stays on one thread, which
keeps SQLite happy with no locking ceremony.

## Not built in V1

Stated plainly rather than left to be discovered:

- **Notification delivery.** Rows are queued in `notifications` and shown in the
  app; no email or push sender is wired up.
- **Creator verification.** The claim workflow, ownership grants and review
  queue all work, but no automated verification *method* is implemented — the
  spec deliberately left the mechanism open, so `method`, `evidence` and
  `verification_token` are there for whichever comes first.
- **Billing.** Campaigns can be created, targeted, approved and measured. There
  is no payment integration.
- **Display advertising.** Sponsored podcast placement is built; general display
  and native ad slots are not.
- **Semantic/vector search and any ML ranking.** By design — see the seam above.
- **Connection pooling.** One connection per request, closed on teardown. Fine
  behind Supabase's transaction-mode pooler; put a pool in front if you connect
  directly and traffic grows.
- **Verification against live feeds.** This was built in a sandbox with no
  outbound network access, so the crawler has been exercised extensively against
  generated fixtures but never against a real podcast host. Expect to find
  real-world feed quirks on first contact; `feed_snapshots` stores the exact
  bytes of anything that breaks so you can replay it.
