# Podcast moment-search (v1)

Ingest podcast RSS feeds that already publish transcripts, chunk those
transcripts into timestamped moments, index them with SQLite FTS5, and search
them.

Python 3.8+ and the standard library. No pip install, no services, one file on
disk.

```bash
python3 main.py check-feeds          # which feeds actually ship transcripts
python3 main.py sync                 # fetch, store, chunk, index
python3 main.py search "the thing you half remember hearing"
```

```
 1. [01:32] 1: Search Infrastructure
    Test Signals  2024-03-05
    Underneath all of it you are still building an [inverted] [index], the same...
    https://example.com/podcast/1?t=92
```

From Python:

```python
from podcast_indexer import search

for moment in search("prompt caching", limit=5):
    print(moment.timestamp, moment.episode_title, moment.deep_link)
```

## Feeds to test against

`feeds.txt` ships with four shows that publish `<podcast:transcript>` links.
**Verify before trusting any of them** — shows turn transcripts on and off, and
I could not reach the open internet from the sandbox this was built in, so
these are from knowledge rather than a live check:

| Feed | Why |
| --- | --- |
| `https://feeds.buzzsprout.com/231452.rss` | Buzzcast, Buzzsprout's own show. Buzzsprout auto-generates transcripts, so this is the most reliable smoke test. |
| `https://feeds.buzzsprout.com/1538779.rss` | Podcasting 2.0, by the people who defined the transcript tag. |
| `https://changelog.com/podcast/feed` | The Changelog. Long, human-edited, technical. |
| `https://feeds.fireside.fm/linuxunplugged/rss` | LINUX Unplugged, on Fireside. |

`check-feeds` tells you the truth in one command and writes nothing:

```
$ python3 main.py check-feeds
https://feeds.buzzsprout.com/231452.rss
  Buzzcast
  120 episode(s), 118 with a <podcast:transcript> link (98%)
  formats: text/vtt x118
  sample:  https://.../transcript.vtt
```

Any feed reporting `no transcripts declared` is not usable until v1.5 adds
Whisper. If none of the four work, search Podcast Index for shows with the
transcript tag and drop their URLs into `feeds.txt`.

## Schema

The database splits in half, and that split is the main design decision.

**Raw** — everything from the network, kept as close to the wire as practical.
Only `sync` writes here.

| Table | Holds |
| --- | --- |
| `feeds` | Feed identity plus the ETag/Last-Modified from the last fetch. |
| `feed_snapshots` | Byte-exact feed bodies, one row per *distinct* body. |
| `raw_episodes` | Parsed item fields **and** `raw_item_xml`, the original `<item>`. |
| `transcript_refs` | Every `<podcast:transcript>` the feed declared. |
| `raw_transcripts` | Transcript bodies verbatim — VTT, SRT, JSON or HTML, unparsed. |
| `transcript_status` | Per-episode outcome: fetched, none declared, error. |

**Derived** — everything computed. `index --rebuild` deletes all of it and
recreates it from the raw tables with zero network calls.

| Table | Holds |
| --- | --- |
| `chunks` | The searchable moments: text, `start_ms`, `end_ms`, speaker. |
| `chunks_fts` | FTS5 index over `chunks`. |
| `index_state` | Which chunker version produced each transcript's chunks. |

Why it is built this way:

- **Dedup lives in the schema, not in code.** `UNIQUE(feed_id, guid)` on
  `raw_episodes` is the dedup rule. Re-running sync updates in place; it cannot
  insert a second copy even if the sync logic has a bug.

- **Raw bodies are stored so chunking can be wrong.** Chunk size is a guess and
  you will want to change it. Because the transcript body is on disk,
  re-chunking every episode is `index --rebuild`, which takes seconds and
  touches no network. Storing only chunks would mean re-downloading everything
  to change one parameter.

- **`feed_snapshots` is deduplicated on a content hash**, so re-syncing a quiet
  feed adds no rows. It exists so a parser bug found later can be replayed
  against the exact bytes that triggered it.

- **`transcript_refs` is separate from `raw_transcripts`** — what was declared
  versus what was actually downloaded. That distinction is what lets sync
  notice when a feed swaps in a new transcript URL for an old episode.

- **FTS5 is external-content** (`content='chunks'`). The text is stored once in
  `chunks`; the index holds only terms. Triggers keep the two in sync,
  including deletes, so `DELETE FROM chunks` cleans up the index correctly.

- **The tokenizer is `porter unicode61 remove_diacritics 2`.** Porter stemming
  means a search for "negotiate" finds "negotiating". The cost is slightly
  fuzzier exact-phrase matching, which is the right trade when the query is a
  topic you half remember rather than a string you know verbatim.

- **Ranking is BM25 weighted 10:1** toward transcript text over speaker name,
  so a name in the speaker field cannot outrank someone actually discussing the
  topic.

- **Timestamps are milliseconds as integers.** No float drift, sorts correctly,
  and `format_timestamp` handles display.

Migrations run off `PRAGMA user_version`. To change the schema, append a new
`(version, statements)` pair to `MIGRATIONS` in `db.py`; never edit an existing
one.

## Chunking

A WebVTT cue is about five words — too small to match against and too granular
to be a useful timestamp. Cues are glued into chunks of roughly 700 characters
(~45-60 seconds of speech), with these rules:

- a pause longer than 4 seconds starts a new chunk (pauses are usually topic
  boundaries)
- chunks overlap by ~150 characters so a phrase straddling a boundary is still
  findable, and so each chunk has context on both sides for later embedding
- a chunk never exceeds 2 minutes or 1100 characters

Tune with `python3 main.py index --rebuild --target-chars 400`. The chunker
config is hashed into `index_state.chunker_version`, so changing it
automatically marks every transcript stale and re-chunks it — no manual
bookkeeping.

Transcripts with no timings (plain HTML) still index; their moments come back
with `timestamp == "--:--"` and a link to the episode rather than a position.

## Layout

```
main.py                      entry point
podcast_indexer/
  config.py                  defaults and tunables
  models.py                  the dataclasses passed between stages
  db.py                      schema, migrations, pragmas
  storage.py                 the writer: every INSERT/UPDATE
  formats.py                 VTT / SRT / JSON / HTML -> cues
  chunking.py                cues -> timestamped moments
  indexer.py                 raw -> chunks -> FTS (never touches the network)
  search.py                  the query function
  sync.py                    orchestration
  cli.py                     argparse
  fetchers/
    base.py                  the TranscriptFetcher seam
    http.py                  stdlib HTTP: conditional GET, retries, gzip
    rss.py                   feed -> episodes + transcript links
    transcripts.py           downloads a declared transcript
    whisper.py               v1.5 placeholder, with the four steps written down
tests/                       58 tests, fully offline
```

## The two seams

**Swapping in Whisper.** `fetchers/base.py` defines the whole contract: take an
`EpisodeRef`, return a `TranscriptDoc` or `None`. `whisper.py` has the skeleton
and a `cues_to_podcast_json()` helper that serializes Whisper segments into the
JSON transcript format `formats.py` already parses. `raw_transcripts.source`
records which fetcher produced each body, so an RSS transcript and a Whisper
one can coexist for the same episode. Chain them:

```python
fetcher = FirstAvailable([
    RssTranscriptFetcher(transport),
    WhisperTranscriptFetcher(model_path="models/ggml-base.en.bin"),
])
```

**Adding vector search.** Chunks already have stable integer ids, overlap, and
a size suited to embedding. Add one table:

```sql
CREATE TABLE chunk_embeddings (
    chunk_id INTEGER PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
    model    TEXT NOT NULL,
    vector   BLOB NOT NULL
);
```

Then fuse the two rankings with `search.rrf_fuse`, which is already written and
tested:

```python
fts_ids    = [row["chunk_id"] for row in _fts_rows(conn, match, limit=100, ...)]
vector_ids = nearest_chunk_ids(conn, embed(query), limit=100)
rows       = chunks_by_id(conn, rrf_fuse(fts_ids, vector_ids)[:limit])
```

Reciprocal Rank Fusion reads only rank position, never scores, so it needs no
calibration between the two systems and survives swapping the embedding model.

## Searching

```python
search(
    "vector databases",
    limit=20,
    podcast="Changelog",        # substring of podcast title or feed URL
    since="2024-01-01",
    per_episode_limit=2,        # stop one chatty episode dominating
    prefix=False,               # True: "hallucin" finds "hallucination"
)
```

Query text is never handed to FTS5 raw. `build_match_query` quotes every term,
so `C++ (2024)` searches instead of raising a syntax error. `"Quoted phrases"`
stay phrases and `AND` / `OR` / `NOT` work. Pass `raw_query=True` for FTS5
syntax like `NEAR(alpha beta, 5)`.

Each result carries a `deep_link` with the timestamp appended (`?t=92`), which
most web players honour.

## Running the tests

```bash
python3 -m unittest discover -s tests -t .
```

All 58 tests are offline — a fixture feed and fake transport stand in for the
network — so they run in under a second and prove the parts that are easy to
get wrong: GUID dedup, 304 handling, FTS delete propagation, chunk overlap
without stalling, query sanitizing, and rebuilding the index from raw storage
with no network access.

## Operational notes

- `sync` is safe to re-run. An unchanged feed transfers nothing (conditional
  GET), inserts nothing (GUID dedup) and re-indexes nothing (transcript body
  hash).
- `--max-episodes N` caps transcript downloads per feed per run (default 25).
  All feed items are still stored — only the downloads are throttled. Use
  `--max-episodes 0` to backfill everything.
- A failing feed or a missing transcript file is recorded in
  `feeds.last_error` / `transcript_status` and the sync continues.
- WAL is enabled, so you can search while a sync is running.
- `feed_snapshots.body` is the one table that grows without bound. It is
  deduplicated by hash, so growth tracks how often feeds actually change; delete
  old rows if it ever matters.

## Not in v1

Whisper transcription, semantic/vector search, any UI. The point of v1 is to
prove ingest → index → search works on free transcript-bearing data first.
