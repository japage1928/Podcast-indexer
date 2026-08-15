"""Canonical schema for Pod Hunter.

The separations that matter (spec §35) are enforced here rather than by
convention:

  identity        `podcasts` holds a stable internal id and nothing that
                  churns. A feed URL is an *attribute* of a podcast, never its
                  identity -- shows change feeds and merge across networks.
  current state   `podcast_current` holds the latest known metadata.
  history         `podcast_revisions` holds every meaningful change, so
                  "renamed in 2023, left the network in 2024" is queryable.
  sources         `feeds` are inputs. Several feeds can point at one podcast.
  episodes        first-class rows that outlive the feed window they came from.
  behaviour       `events` is an append-only log; `podcast_metrics` is the
                  rollup. Never derive one destructively from the other.

Migrations are append-only and keyed by `PRAGMA user_version`. Never edit a
shipped migration; add another.
"""

from __future__ import annotations

from typing import Sequence, Tuple

# --------------------------------------------------------------------------
# v1 -- identity, sources, episodes, history
# --------------------------------------------------------------------------

_IDENTITY: Sequence[str] = (
    # Stable internal identity. Deliberately almost empty: anything that can
    # change over a show's life belongs in podcast_current or a revision.
    """
    CREATE TABLE podcasts (
        id          INTEGER PRIMARY KEY,
        public_id   TEXT    NOT NULL UNIQUE,
        slug        TEXT    NOT NULL UNIQUE,
        status      TEXT    NOT NULL DEFAULT 'pending',
        created_at  TEXT    NOT NULL,
        updated_at  TEXT    NOT NULL,
        -- Set when this record was merged into another; the row is kept so old
        -- links and old analytics still resolve.
        merged_into INTEGER REFERENCES podcasts(id) ON DELETE SET NULL
    )
    """,
    "CREATE INDEX idx_podcasts_status ON podcasts(status)",
    "CREATE INDEX idx_podcasts_merged ON podcasts(merged_into)",
    # Latest known metadata, one row per podcast.
    """
    CREATE TABLE podcast_current (
        podcast_id       INTEGER PRIMARY KEY REFERENCES podcasts(id) ON DELETE CASCADE,
        title            TEXT    NOT NULL,
        description      TEXT,
        artwork_url      TEXT,
        author           TEXT,
        network          TEXT,
        website_url      TEXT,
        language         TEXT,
        explicit         INTEGER NOT NULL DEFAULT 0,
        primary_category TEXT,
        copyright        TEXT,
        owner_name       TEXT,
        owner_email      TEXT,
        episode_count    INTEGER NOT NULL DEFAULT 0,
        first_published  TEXT,
        last_published   TEXT,
        -- Median days between episodes; drives the "publishing frequency" filter.
        cadence_days     REAL,
        quality_score    REAL    NOT NULL DEFAULT 0,
        updated_at       TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_current_last_published ON podcast_current(last_published DESC)",
    "CREATE INDEX idx_current_language ON podcast_current(language)",
    # Append-only history (spec §7, §25).
    """
    CREATE TABLE podcast_revisions (
        id          INTEGER PRIMARY KEY,
        podcast_id  INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        field       TEXT    NOT NULL,
        old_value   TEXT,
        new_value   TEXT,
        source      TEXT    NOT NULL,
        feed_id     INTEGER REFERENCES feeds(id) ON DELETE SET NULL,
        observed_at TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_revisions_podcast ON podcast_revisions(podcast_id, observed_at DESC)",
    """
    CREATE TABLE podcast_categories (
        podcast_id  INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
        is_primary  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (podcast_id, category_id)
    )
    """,
    "CREATE INDEX idx_podcast_categories_cat ON podcast_categories(category_id)",
    """
    CREATE TABLE categories (
        id          INTEGER PRIMARY KEY,
        slug        TEXT    NOT NULL UNIQUE,
        name        TEXT    NOT NULL,
        parent_id   INTEGER REFERENCES categories(id) ON DELETE SET NULL,
        is_interest INTEGER NOT NULL DEFAULT 0,
        sort_order  INTEGER NOT NULL DEFAULT 0
    )
    """,
    # Outbound listening destinations (spec §15). Availability is tracked so a
    # dead link can be hidden without losing the record that it existed.
    # NOTE ON UNIQUENESS, which applies to this table and to saves, reviews and
    # recommendation_feedback below: SQLite treats NULLs as distinct in a UNIQUE
    # constraint, so `UNIQUE (podcast_id, episode_id, ...)` does NOT prevent
    # duplicates when one of them is NULL. Every "one row per target" rule in
    # this schema is therefore expressed as a pair of *partial* unique indexes.
    """
    CREATE TABLE platform_links (
        id           INTEGER PRIMARY KEY,
        podcast_id   INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id   INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        platform     TEXT    NOT NULL,
        url          TEXT    NOT NULL,
        available    INTEGER NOT NULL DEFAULT 1,
        source       TEXT    NOT NULL DEFAULT 'rss',
        last_checked TEXT,
        created_at   TEXT    NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX uq_platform_links_podcast
        ON platform_links(podcast_id, platform, url) WHERE podcast_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX uq_platform_links_episode
        ON platform_links(episode_id, platform, url) WHERE episode_id IS NOT NULL
    """,
    "CREATE INDEX idx_platform_links_podcast ON platform_links(podcast_id, available)",
    "CREATE INDEX idx_platform_links_episode ON platform_links(episode_id, available)",
    """
    CREATE TABLE social_links (
        id         INTEGER PRIMARY KEY,
        podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        network    TEXT    NOT NULL,
        url        TEXT    NOT NULL,
        UNIQUE (podcast_id, network, url)
    )
    """,
)

_FEEDS: Sequence[str] = (
    # A feed is a *source*, not a podcast. Keeping them separate is what makes
    # feed migrations and multi-feed shows representable.
    """
    CREATE TABLE feeds (
        id                INTEGER PRIMARY KEY,
        url               TEXT    NOT NULL UNIQUE,
        canonical_url     TEXT,
        podcast_id        INTEGER REFERENCES podcasts(id) ON DELETE SET NULL,
        role              TEXT    NOT NULL DEFAULT 'primary',
        status            TEXT    NOT NULL DEFAULT 'pending',
        discovered_via    TEXT,
        discovered_at     TEXT    NOT NULL,
        etag              TEXT,
        last_modified     TEXT,
        last_fetched_at   TEXT,
        last_success_at   TEXT,
        last_status       INTEGER,
        last_error        TEXT,
        consecutive_fails INTEGER NOT NULL DEFAULT 0,
        next_crawl_at     TEXT,
        crawl_interval_s  INTEGER NOT NULL DEFAULT 86400,
        quality_score     REAL,
        quality_verdict   TEXT,
        body_hash         TEXT
    )
    """,
    "CREATE INDEX idx_feeds_next_crawl ON feeds(next_crawl_at)",
    "CREATE INDEX idx_feeds_status ON feeds(status)",
    "CREATE INDEX idx_feeds_podcast ON feeds(podcast_id)",
    # Byte-exact feed bodies, deduplicated by hash so a quiet feed costs nothing.
    """
    CREATE TABLE feed_snapshots (
        id         INTEGER PRIMARY KEY,
        feed_id    INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        fetched_at TEXT    NOT NULL,
        http_status INTEGER,
        body_hash  TEXT    NOT NULL,
        body       BLOB    NOT NULL,
        UNIQUE (feed_id, body_hash)
    )
    """,
    # Every automated decision is logged (spec §11).
    """
    CREATE TABLE feed_validations (
        id          INTEGER PRIMARY KEY,
        feed_id     INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
        verdict     TEXT    NOT NULL,
        score       REAL    NOT NULL,
        signals     TEXT    NOT NULL,
        reason      TEXT,
        checked_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_feed_validations_feed ON feed_validations(feed_id, checked_at DESC)",
    """
    CREATE TABLE crawl_jobs (
        id           INTEGER PRIMARY KEY,
        stage        TEXT    NOT NULL,
        feed_id      INTEGER REFERENCES feeds(id) ON DELETE CASCADE,
        status       TEXT    NOT NULL,
        started_at   TEXT    NOT NULL,
        finished_at  TEXT,
        duration_ms  INTEGER,
        items        INTEGER NOT NULL DEFAULT 0,
        error        TEXT
    )
    """,
    "CREATE INDEX idx_crawl_jobs_started ON crawl_jobs(started_at DESC)",
    "CREATE INDEX idx_crawl_jobs_status ON crawl_jobs(status, stage)",
    # Candidate URLs waiting to be assessed (spec §9 step 1).
    """
    CREATE TABLE discovery_queue (
        id           INTEGER PRIMARY KEY,
        url          TEXT    NOT NULL UNIQUE,
        source       TEXT    NOT NULL,
        referrer     TEXT,
        status       TEXT    NOT NULL DEFAULT 'queued',
        attempts     INTEGER NOT NULL DEFAULT 0,
        last_error   TEXT,
        queued_at    TEXT    NOT NULL,
        processed_at TEXT
    )
    """,
    "CREATE INDEX idx_discovery_status ON discovery_queue(status, queued_at)",
    # Duplicate candidates, resolved automatically or by an admin (spec §12).
    """
    CREATE TABLE duplicate_candidates (
        id           INTEGER PRIMARY KEY,
        podcast_id   INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        other_id     INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        confidence   REAL    NOT NULL,
        signals      TEXT    NOT NULL,
        state        TEXT    NOT NULL DEFAULT 'open',
        resolved_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
        resolved_at  TEXT,
        created_at   TEXT    NOT NULL,
        UNIQUE (podcast_id, other_id)
    )
    """,
    "CREATE INDEX idx_dupes_state ON duplicate_candidates(state, confidence DESC)",
)

_EPISODES: Sequence[str] = (
    # Episodes persist after they fall out of the feed window (spec §8).
    """
    CREATE TABLE episodes (
        id            INTEGER PRIMARY KEY,
        public_id     TEXT    NOT NULL UNIQUE,
        podcast_id    INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        -- Which feed last supplied this episode. A show can have several feeds
        -- (a network migration, a mirror), and only its primary feed is
        -- authoritative about what has been *removed*.
        source_feed_id INTEGER REFERENCES feeds(id) ON DELETE SET NULL,
        guid          TEXT    NOT NULL,
        title         TEXT,
        description   TEXT,
        published_at  TEXT,
        published_ts  INTEGER,
        duration_s    INTEGER,
        episode_number INTEGER,
        season        INTEGER,
        episode_type  TEXT,
        explicit      INTEGER NOT NULL DEFAULT 0,
        audio_url     TEXT,
        audio_type    TEXT,
        audio_bytes   INTEGER,
        page_url      TEXT,
        image_url     TEXT,
        -- 'available' while present in the feed, 'unavailable' once it vanishes.
        availability  TEXT    NOT NULL DEFAULT 'available',
        first_seen_at TEXT    NOT NULL,
        last_seen_at  TEXT    NOT NULL,
        removed_at    TEXT,
        item_hash     TEXT    NOT NULL,
        UNIQUE (podcast_id, guid)
    )
    """,
    "CREATE INDEX idx_episodes_podcast ON episodes(podcast_id, published_ts DESC)",
    "CREATE INDEX idx_episodes_published ON episodes(published_ts DESC)",
    "CREATE INDEX idx_episodes_availability ON episodes(availability)",
    """
    CREATE TABLE episode_revisions (
        id          INTEGER PRIMARY KEY,
        episode_id  INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
        field       TEXT    NOT NULL,
        old_value   TEXT,
        new_value   TEXT,
        observed_at TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_episode_revisions ON episode_revisions(episode_id, observed_at DESC)",
)

_USERS: Sequence[str] = (
    """
    CREATE TABLE users (
        id             INTEGER PRIMARY KEY,
        public_id      TEXT    NOT NULL UNIQUE,
        email          TEXT    NOT NULL UNIQUE,
        password_hash  TEXT    NOT NULL,
        display_name   TEXT,
        role           TEXT    NOT NULL DEFAULT 'user',
        status         TEXT    NOT NULL DEFAULT 'active',
        onboarded_at   TEXT,
        -- Spec §41: personalization must be switchable off.
        personalization_enabled INTEGER NOT NULL DEFAULT 1,
        notify_new_episodes     INTEGER NOT NULL DEFAULT 1,
        notify_discovery        INTEGER NOT NULL DEFAULT 1,
        notify_frequency        TEXT NOT NULL DEFAULT 'daily',
        created_at     TEXT    NOT NULL,
        last_seen_at   TEXT
    )
    """,
    """
    CREATE TABLE sessions (
        token      TEXT PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        user_agent TEXT
    )
    """,
    "CREATE INDEX idx_sessions_user ON sessions(user_id)",
    """
    CREATE TABLE user_interests (
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
        weight      REAL    NOT NULL DEFAULT 1.0,
        created_at  TEXT    NOT NULL,
        PRIMARY KEY (user_id, category_id)
    )
    """,
    # Save and follow are deliberately different tables, not a flag on one
    # (spec §17): a bookmark and a subscription mean different things.
    """
    CREATE TABLE saves (
        id          INTEGER PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        podcast_id  INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id  INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        created_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_saves_user ON saves(user_id, created_at DESC)",
    """
    CREATE UNIQUE INDEX uq_saves_podcast ON saves(user_id, podcast_id)
        WHERE podcast_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX uq_saves_episode ON saves(user_id, episode_id)
        WHERE episode_id IS NOT NULL
    """,
    """
    CREATE TABLE follows (
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        podcast_id   INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        created_at   TEXT    NOT NULL,
        notify       INTEGER NOT NULL DEFAULT 1,
        last_notified_episode_id INTEGER REFERENCES episodes(id) ON DELETE SET NULL,
        PRIMARY KEY (user_id, podcast_id)
    )
    """,
    "CREATE INDEX idx_follows_podcast ON follows(podcast_id)",
    """
    CREATE TABLE reviews (
        id          INTEGER PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        podcast_id  INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id  INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        rating      INTEGER NOT NULL,
        title       TEXT,
        body        TEXT,
        status      TEXT    NOT NULL DEFAULT 'published',
        created_at  TEXT    NOT NULL,
        updated_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_reviews_podcast ON reviews(podcast_id, status, created_at DESC)",
    "CREATE INDEX idx_reviews_episode ON reviews(episode_id, status, created_at DESC)",
    # One active review per user per target (spec §24).
    """
    CREATE UNIQUE INDEX uq_reviews_podcast ON reviews(user_id, podcast_id)
        WHERE podcast_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX uq_reviews_episode ON reviews(user_id, episode_id)
        WHERE episode_id IS NOT NULL
    """,
    # "Not interested" / "hide" (spec §20). Negative signal is stored
    # explicitly rather than inferred from absence.
    """
    CREATE TABLE recommendation_feedback (
        id          INTEGER PRIMARY KEY,
        user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        podcast_id  INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        category_id INTEGER REFERENCES categories(id) ON DELETE CASCADE,
        action      TEXT    NOT NULL,
        created_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_rec_feedback_user ON recommendation_feedback(user_id)",
    """
    CREATE UNIQUE INDEX uq_rec_feedback_podcast
        ON recommendation_feedback(user_id, podcast_id, action) WHERE podcast_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX uq_rec_feedback_category
        ON recommendation_feedback(user_id, category_id, action) WHERE category_id IS NOT NULL
    """,
    """
    CREATE TABLE notifications (
        id         INTEGER PRIMARY KEY,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind       TEXT    NOT NULL,
        podcast_id INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        title      TEXT    NOT NULL,
        body       TEXT,
        read_at    TEXT,
        created_at TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_notifications_user ON notifications(user_id, created_at DESC)",
)

_BEHAVIOUR: Sequence[str] = (
    # Append-only behavioural log (spec §19). Anonymous rows carry an
    # `anon_id` cookie value instead of a user id so session-based
    # personalization works without an account.
    """
    CREATE TABLE events (
        id           INTEGER PRIMARY KEY,
        user_id      INTEGER REFERENCES users(id) ON DELETE CASCADE,
        anon_id      TEXT,
        kind         TEXT    NOT NULL,
        podcast_id   INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id   INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        category_id  INTEGER REFERENCES categories(id) ON DELETE SET NULL,
        query        TEXT,
        platform     TEXT,
        position     INTEGER,
        weight       REAL    NOT NULL DEFAULT 1.0,
        created_at   TEXT    NOT NULL,
        created_ts   INTEGER NOT NULL
    )
    """,
    "CREATE INDEX idx_events_user ON events(user_id, created_ts DESC)",
    "CREATE INDEX idx_events_anon ON events(anon_id, created_ts DESC)",
    "CREATE INDEX idx_events_podcast ON events(podcast_id, created_ts DESC)",
    "CREATE INDEX idx_events_kind ON events(kind, created_ts DESC)",
    # Rollup of `events`. Popular and trending are separate columns because
    # they answer different questions (spec §23).
    """
    CREATE TABLE podcast_metrics (
        podcast_id      INTEGER PRIMARY KEY REFERENCES podcasts(id) ON DELETE CASCADE,
        views_7d        INTEGER NOT NULL DEFAULT 0,
        views_30d       INTEGER NOT NULL DEFAULT 0,
        saves_total     INTEGER NOT NULL DEFAULT 0,
        follows_total   INTEGER NOT NULL DEFAULT 0,
        clickouts_7d    INTEGER NOT NULL DEFAULT 0,
        clickouts_total INTEGER NOT NULL DEFAULT 0,
        searches_7d     INTEGER NOT NULL DEFAULT 0,
        review_count    INTEGER NOT NULL DEFAULT 0,
        rating_avg      REAL,
        popularity      REAL    NOT NULL DEFAULT 0,
        trending        REAL    NOT NULL DEFAULT 0,
        computed_at     TEXT
    )
    """,
    "CREATE INDEX idx_metrics_popularity ON podcast_metrics(popularity DESC)",
    "CREATE INDEX idx_metrics_trending ON podcast_metrics(trending DESC)",
    """
    CREATE TABLE episode_metrics (
        episode_id      INTEGER PRIMARY KEY REFERENCES episodes(id) ON DELETE CASCADE,
        views_7d        INTEGER NOT NULL DEFAULT 0,
        saves_total     INTEGER NOT NULL DEFAULT 0,
        clickouts_total INTEGER NOT NULL DEFAULT 0,
        review_count    INTEGER NOT NULL DEFAULT 0,
        rating_avg      REAL,
        popularity      REAL    NOT NULL DEFAULT 0,
        trending        REAL    NOT NULL DEFAULT 0,
        computed_at     TEXT
    )
    """,
    "CREATE INDEX idx_ep_metrics_popularity ON episode_metrics(popularity DESC)",
    "CREATE INDEX idx_ep_metrics_trending ON episode_metrics(trending DESC)",
)

_OPERATIONS: Sequence[str] = (
    """
    CREATE TABLE creator_claims (
        id            INTEGER PRIMARY KEY,
        podcast_id    INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        status        TEXT    NOT NULL DEFAULT 'pending',
        -- Left open on purpose (spec §27): email, DNS TXT, feed tag, manual.
        method        TEXT,
        evidence      TEXT,
        verification_token TEXT,
        reviewed_by   INTEGER REFERENCES users(id) ON DELETE SET NULL,
        reviewed_at   TEXT,
        review_note   TEXT,
        created_at    TEXT    NOT NULL,
        UNIQUE (podcast_id, user_id)
    )
    """,
    "CREATE INDEX idx_claims_status ON creator_claims(status, created_at)",
    """
    CREATE TABLE podcast_owners (
        podcast_id INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        granted_at TEXT    NOT NULL,
        claim_id   INTEGER REFERENCES creator_claims(id) ON DELETE SET NULL,
        PRIMARY KEY (podcast_id, user_id)
    )
    """,
    # Creator edits to canonical fields queue for review (spec §28).
    """
    CREATE TABLE metadata_submissions (
        id           INTEGER PRIMARY KEY,
        podcast_id   INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        field        TEXT    NOT NULL,
        value        TEXT,
        requires_review INTEGER NOT NULL DEFAULT 1,
        status       TEXT    NOT NULL DEFAULT 'pending',
        reviewed_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
        reviewed_at  TEXT,
        created_at   TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_submissions_status ON metadata_submissions(status, created_at)",
    """
    CREATE TABLE reports (
        id          INTEGER PRIMARY KEY,
        reporter_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        podcast_id  INTEGER REFERENCES podcasts(id) ON DELETE CASCADE,
        episode_id  INTEGER REFERENCES episodes(id) ON DELETE CASCADE,
        review_id   INTEGER REFERENCES reviews(id) ON DELETE CASCADE,
        reason      TEXT    NOT NULL,
        detail      TEXT,
        status      TEXT    NOT NULL DEFAULT 'open',
        resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
        resolved_at TEXT,
        resolution  TEXT,
        created_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_reports_status ON reports(status, created_at)",
    # Sponsored placement is a separate surface from organic ranking (spec §29).
    # No column here is ever read by the organic scorer.
    """
    CREATE TABLE sponsored_campaigns (
        id           INTEGER PRIMARY KEY,
        podcast_id   INTEGER NOT NULL REFERENCES podcasts(id) ON DELETE CASCADE,
        advertiser_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        name         TEXT    NOT NULL,
        placement    TEXT    NOT NULL DEFAULT 'search',
        target_category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
        target_query TEXT,
        status       TEXT    NOT NULL DEFAULT 'pending',
        starts_at    TEXT,
        ends_at      TEXT,
        daily_cap    INTEGER,
        impressions  INTEGER NOT NULL DEFAULT 0,
        clicks       INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT    NOT NULL,
        approved_by  INTEGER REFERENCES users(id) ON DELETE SET NULL,
        approved_at  TEXT
    )
    """,
    "CREATE INDEX idx_campaigns_active ON sponsored_campaigns(status, placement)",
    """
    CREATE TABLE audit_log (
        id          INTEGER PRIMARY KEY,
        actor_id    INTEGER REFERENCES users(id) ON DELETE SET NULL,
        action      TEXT    NOT NULL,
        entity_type TEXT    NOT NULL,
        entity_id   TEXT,
        detail      TEXT,
        created_at  TEXT    NOT NULL
    )
    """,
    "CREATE INDEX idx_audit_created ON audit_log(created_at DESC)",
    "CREATE INDEX idx_audit_entity ON audit_log(entity_type, entity_id)",
    """
    CREATE TABLE settings (
        key        TEXT PRIMARY KEY,
        value      TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
)

_SEARCH: Sequence[str] = (
    # External-content FTS5 over a projection table. The projection exists so
    # the index can carry denormalized text (category names, network) that
    # lives in other tables, without the index owning any truth.
    """
    CREATE TABLE podcast_search_doc (
        podcast_id  INTEGER PRIMARY KEY REFERENCES podcasts(id) ON DELETE CASCADE,
        title       TEXT NOT NULL DEFAULT '',
        author      TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        categories  TEXT NOT NULL DEFAULT '',
        network     TEXT NOT NULL DEFAULT '',
        keywords    TEXT NOT NULL DEFAULT '',
        indexed_at  TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE podcast_fts USING fts5(
        title, author, description, categories, network, keywords,
        content='podcast_search_doc',
        content_rowid='podcast_id',
        tokenize='porter unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TRIGGER podcast_doc_ai AFTER INSERT ON podcast_search_doc BEGIN
        INSERT INTO podcast_fts(rowid, title, author, description, categories, network, keywords)
        VALUES (new.podcast_id, new.title, new.author, new.description,
                new.categories, new.network, new.keywords);
    END
    """,
    """
    CREATE TRIGGER podcast_doc_ad AFTER DELETE ON podcast_search_doc BEGIN
        INSERT INTO podcast_fts(podcast_fts, rowid, title, author, description, categories, network, keywords)
        VALUES ('delete', old.podcast_id, old.title, old.author, old.description,
                old.categories, old.network, old.keywords);
    END
    """,
    """
    CREATE TRIGGER podcast_doc_au AFTER UPDATE ON podcast_search_doc BEGIN
        INSERT INTO podcast_fts(podcast_fts, rowid, title, author, description, categories, network, keywords)
        VALUES ('delete', old.podcast_id, old.title, old.author, old.description,
                old.categories, old.network, old.keywords);
        INSERT INTO podcast_fts(rowid, title, author, description, categories, network, keywords)
        VALUES (new.podcast_id, new.title, new.author, new.description,
                new.categories, new.network, new.keywords);
    END
    """,
    """
    CREATE TABLE episode_search_doc (
        episode_id    INTEGER PRIMARY KEY REFERENCES episodes(id) ON DELETE CASCADE,
        title         TEXT NOT NULL DEFAULT '',
        description   TEXT NOT NULL DEFAULT '',
        podcast_title TEXT NOT NULL DEFAULT '',
        indexed_at    TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE episode_fts USING fts5(
        title, description, podcast_title,
        content='episode_search_doc',
        content_rowid='episode_id',
        tokenize='porter unicode61 remove_diacritics 2'
    )
    """,
    """
    CREATE TRIGGER episode_doc_ai AFTER INSERT ON episode_search_doc BEGIN
        INSERT INTO episode_fts(rowid, title, description, podcast_title)
        VALUES (new.episode_id, new.title, new.description, new.podcast_title);
    END
    """,
    """
    CREATE TRIGGER episode_doc_ad AFTER DELETE ON episode_search_doc BEGIN
        INSERT INTO episode_fts(episode_fts, rowid, title, description, podcast_title)
        VALUES ('delete', old.episode_id, old.title, old.description, old.podcast_title);
    END
    """,
    """
    CREATE TRIGGER episode_doc_au AFTER UPDATE ON episode_search_doc BEGIN
        INSERT INTO episode_fts(episode_fts, rowid, title, description, podcast_title)
        VALUES ('delete', old.episode_id, old.title, old.description, old.podcast_title);
        INSERT INTO episode_fts(rowid, title, description, podcast_title)
        VALUES (new.episode_id, new.title, new.description, new.podcast_title);
    END
    """,
)

SCHEMA_V1: Sequence[str] = tuple(
    # `categories` and `users` are referenced by earlier statements; SQLite
    # resolves foreign keys lazily, so declaration order does not matter.
    list(_IDENTITY) + list(_FEEDS) + list(_EPISODES) + list(_USERS)
    + list(_BEHAVIOUR) + list(_OPERATIONS) + list(_SEARCH)
)

MIGRATIONS: Sequence[Tuple[int, Sequence[str]]] = ((1, SCHEMA_V1),)
