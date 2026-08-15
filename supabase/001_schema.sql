-- Pod Hunter — Postgres / Supabase schema
--
-- Port of podhunter/db/schema.py. Run this in the Supabase SQL editor, or
-- `supabase db push`, before 002_policies.sql.
--
-- What changed from the SQLite original, and why:
--
--   INTEGER PRIMARY KEY  -> bigint generated always as identity
--   TEXT timestamps      -> timestamptz (Postgres has real dates; use them)
--   BLOB                 -> bytea
--   FTS5 virtual tables  -> tsvector generated columns + GIN indexes
--   bm25(col weights)    -> setweight(...) + ts_rank_cd(weights, ...)
--   INSERT OR IGNORE     -> ON CONFLICT DO NOTHING (application side)
--
-- Kept deliberately: the partial unique indexes. Postgres, like SQLite, treats
-- NULLs as distinct in a UNIQUE constraint, so `unique (user_id, podcast_id,
-- episode_id)` still would NOT stop a duplicate save when episode_id is null.

create extension if not exists pg_trgm;      -- fast ILIKE on creator/network
create extension if not exists unaccent;

-- The RLS helper functions live near the bottom of this file, after `users`
-- exists: a `language sql` function body is parsed and validated at creation
-- time, so it cannot reference a table that has not been created yet.

-- ------------------------------------------------------------- categories --

create table categories (
  id          bigint generated always as identity primary key,
  slug        text not null unique,
  name        text not null,
  parent_id   bigint references categories(id) on delete set null,
  is_interest boolean not null default true,
  sort_order  integer not null default 0
);

-- ------------------------------------------------------- podcast identity --

-- Stable identity. Deliberately almost empty: anything that can change over a
-- show's life belongs in podcast_current or a revision row.
create table podcasts (
  id          bigint generated always as identity primary key,
  public_id   text not null unique,
  slug        text not null unique,
  status      text not null default 'pending'
              check (status in ('pending','active','inactive','review','rejected',
                                'feed_unavailable','merged','quarantined')),
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  -- Set when merged into another podcast. The row survives so old URLs,
  -- saved items and historical analytics still resolve.
  merged_into bigint references podcasts(id) on delete set null
);
create index idx_podcasts_status on podcasts(status) where merged_into is null;
create index idx_podcasts_merged on podcasts(merged_into);

create table podcast_current (
  podcast_id       bigint primary key references podcasts(id) on delete cascade,
  title            text not null,
  description      text,
  artwork_url      text,
  author           text,
  network          text,
  website_url      text,
  language         text,
  explicit         boolean not null default false,
  primary_category text,
  copyright        text,
  owner_name       text,
  owner_email      text,
  episode_count    integer not null default 0,
  first_published  timestamptz,
  last_published   timestamptz,
  cadence_days     numeric,          -- median days between episodes
  quality_score    numeric not null default 0,
  updated_at       timestamptz not null default now()
);
create index idx_current_last_published on podcast_current(last_published desc nulls last);
create index idx_current_language on podcast_current(language);
create index idx_current_author_trgm on podcast_current using gin (author gin_trgm_ops);
create index idx_current_network_trgm on podcast_current using gin (network gin_trgm_ops);

-- Append-only history. "Renamed in 2024, left the network in 2025" is a query.
create table podcast_revisions (
  id          bigint generated always as identity primary key,
  podcast_id  bigint not null references podcasts(id) on delete cascade,
  field       text not null,
  old_value   text,
  new_value   text,
  source      text not null,
  feed_id     bigint,               -- FK added after feeds exists
  observed_at timestamptz not null default now()
);
create index idx_revisions_podcast on podcast_revisions(podcast_id, observed_at desc);

create table podcast_categories (
  podcast_id  bigint not null references podcasts(id) on delete cascade,
  category_id bigint not null references categories(id) on delete cascade,
  is_primary  boolean not null default false,
  primary key (podcast_id, category_id)
);
create index idx_podcast_categories_cat on podcast_categories(category_id);

-- ------------------------------------------------------------ feeds/crawl --

-- A feed is a SOURCE, not a podcast. Several feeds can point at one show.
create table feeds (
  id                bigint generated always as identity primary key,
  url               text not null unique,
  canonical_url     text,
  podcast_id        bigint references podcasts(id) on delete set null,
  role              text not null default 'primary' check (role in ('primary','alternate')),
  status            text not null default 'pending',
  discovered_via    text,
  discovered_at     timestamptz not null default now(),
  etag              text,
  last_modified     text,           -- HTTP header, echoed back verbatim
  last_fetched_at   timestamptz,
  last_success_at   timestamptz,
  last_status       integer,
  last_error        text,
  consecutive_fails integer not null default 0,
  next_crawl_at     timestamptz,
  crawl_interval_s  integer not null default 86400,
  quality_score     numeric,
  quality_verdict   text,
  body_hash         text
);
create index idx_feeds_next_crawl on feeds(next_crawl_at) where status not in ('rejected','quarantined');
create index idx_feeds_status on feeds(status);
create index idx_feeds_podcast on feeds(podcast_id);

alter table podcast_revisions
  add constraint podcast_revisions_feed_fk
  foreign key (feed_id) references feeds(id) on delete set null;

-- Byte-exact feed bodies, deduplicated by hash so a quiet feed costs nothing.
-- NOTE: this is the one table that grows without bound. On Supabase, consider
-- moving `body` to Storage and keeping only the hash + object path here.
create table feed_snapshots (
  id          bigint generated always as identity primary key,
  feed_id     bigint not null references feeds(id) on delete cascade,
  fetched_at  timestamptz not null default now(),
  http_status integer,
  body_hash   text not null,
  body        bytea not null,
  unique (feed_id, body_hash)
);
create index idx_feed_snapshots_feed on feed_snapshots(feed_id, fetched_at desc);

create table feed_validations (
  id         bigint generated always as identity primary key,
  feed_id    bigint not null references feeds(id) on delete cascade,
  verdict    text not null check (verdict in ('publish','review','reject')),
  score      numeric not null,
  signals    jsonb not null,          -- jsonb, not text: now queryable
  reason     text,
  checked_at timestamptz not null default now()
);
create index idx_feed_validations_feed on feed_validations(feed_id, checked_at desc);
create index idx_feed_validations_signals on feed_validations using gin (signals);

create table crawl_jobs (
  id          bigint generated always as identity primary key,
  stage       text not null,
  feed_id     bigint references feeds(id) on delete cascade,
  status      text not null,
  started_at  timestamptz not null default now(),
  finished_at timestamptz,
  duration_ms integer,
  items       integer not null default 0,
  error       text
);
create index idx_crawl_jobs_started on crawl_jobs(started_at desc);
create index idx_crawl_jobs_status on crawl_jobs(status, stage);

create table discovery_queue (
  id           bigint generated always as identity primary key,
  url          text not null unique,
  source       text not null,
  referrer     text,
  status       text not null default 'queued',
  attempts     integer not null default 0,
  last_error   text,
  queued_at    timestamptz not null default now(),
  processed_at timestamptz
);
create index idx_discovery_status on discovery_queue(status, queued_at);

create table duplicate_candidates (
  id          bigint generated always as identity primary key,
  podcast_id  bigint not null references podcasts(id) on delete cascade,
  other_id    bigint not null references podcasts(id) on delete cascade,
  confidence  numeric not null,
  signals     jsonb not null,
  state       text not null default 'open',
  resolved_by bigint,                -- FK added after users exists
  resolved_at timestamptz,
  created_at  timestamptz not null default now(),
  unique (podcast_id, other_id),
  constraint duplicate_pair_ordered check (podcast_id < other_id)
);
create index idx_dupes_state on duplicate_candidates(state, confidence desc);

-- --------------------------------------------------------------- episodes --

-- Episodes outlive the feed window they came from.
create table episodes (
  id             bigint generated always as identity primary key,
  public_id      text not null unique,
  podcast_id     bigint not null references podcasts(id) on delete cascade,
  -- Which feed last supplied this. Only a show's PRIMARY feed is authoritative
  -- about removal; a mirror carries a shorter window.
  source_feed_id bigint references feeds(id) on delete set null,
  guid           text not null,
  title          text,
  description    text,
  published_at   timestamptz,
  duration_s     integer,
  episode_number integer,
  season         integer,
  episode_type   text,
  explicit       boolean not null default false,
  audio_url      text,
  audio_type     text,
  audio_bytes    bigint,
  page_url       text,
  image_url      text,
  availability   text not null default 'available'
                 check (availability in ('available','unavailable','removed')),
  first_seen_at  timestamptz not null default now(),
  last_seen_at   timestamptz not null default now(),
  removed_at     timestamptz,
  item_hash      text not null,
  unique (podcast_id, guid)
);
create index idx_episodes_podcast on episodes(podcast_id, published_at desc nulls last);
create index idx_episodes_published on episodes(published_at desc nulls last);
create index idx_episodes_availability on episodes(availability);

create table episode_revisions (
  id          bigint generated always as identity primary key,
  episode_id  bigint not null references episodes(id) on delete cascade,
  field       text not null,
  old_value   text,
  new_value   text,
  observed_at timestamptz not null default now()
);
create index idx_episode_revisions on episode_revisions(episode_id, observed_at desc);

-- --------------------------------------------------------- platform links --

create table platform_links (
  id           bigint generated always as identity primary key,
  podcast_id   bigint references podcasts(id) on delete cascade,
  episode_id   bigint references episodes(id) on delete cascade,
  platform     text not null,
  url          text not null,
  available    boolean not null default true,
  source       text not null default 'rss',   -- 'rss' = discovered, 'search' = generated
  last_checked timestamptz,
  created_at   timestamptz not null default now(),
  constraint platform_link_has_target
    check (num_nonnulls(podcast_id, episode_id) = 1)
);
-- Partial uniques, NOT a composite unique: see the header note about NULLs.
create unique index uq_platform_links_podcast
  on platform_links(podcast_id, platform, url) where podcast_id is not null;
create unique index uq_platform_links_episode
  on platform_links(episode_id, platform, url) where episode_id is not null;
create index idx_platform_links_podcast on platform_links(podcast_id) where available;
create index idx_platform_links_episode on platform_links(episode_id) where available;

create table social_links (
  id         bigint generated always as identity primary key,
  podcast_id bigint not null references podcasts(id) on delete cascade,
  network    text not null,
  url        text not null,
  unique (podcast_id, network, url)
);

-- ------------------------------------------------------------------ users --

-- auth_id links to Supabase Auth. Kept nullable so the crawler, seed scripts
-- and admin tooling can create users without going through GoTrue.
create table users (
  id            bigint generated always as identity primary key,
  auth_id       uuid unique references auth.users(id) on delete cascade,
  public_id     text not null unique,
  email         text not null unique,
  password_hash text,               -- null when Supabase Auth owns the credential
  display_name  text,
  role          text not null default 'user' check (role in ('user','moderator','admin')),
  status        text not null default 'active',
  onboarded_at  timestamptz,
  personalization_enabled boolean not null default true,
  notify_new_episodes     boolean not null default true,
  notify_discovery        boolean not null default true,
  notify_frequency        text not null default 'daily',
  created_at    timestamptz not null default now(),
  last_seen_at  timestamptz
);
create index idx_users_auth on users(auth_id);

alter table duplicate_candidates
  add constraint duplicate_candidates_resolver_fk
  foreign key (resolved_by) references users(id) on delete set null;

-- ---------------------------------------------------------- RLS helpers --

-- Maps the Supabase Auth session to our internal bigint user id. STABLE so
-- Postgres evaluates it once per statement rather than once per row, which
-- matters because nearly every policy in 002_policies.sql calls it.
create or replace function public.current_user_id()
returns bigint
language sql
stable
security definer
set search_path = public
as $$
  select id from public.users where auth_id = auth.uid();
$$;

create or replace function public.is_staff()
returns boolean
language sql
stable
security definer
set search_path = public
as $$
  select coalesce(
    (select role in ('admin', 'moderator') from public.users where auth_id = auth.uid()),
    false
  );
$$;

revoke execute on function public.current_user_id() from public;
revoke execute on function public.is_staff() from public;
grant execute on function public.current_user_id() to anon, authenticated;
grant execute on function public.is_staff() to anon, authenticated;

-- Only needed if you keep Pod Hunter's own sessions. If Supabase Auth issues
-- the JWTs, drop this table.
create table sessions (
  token      text primary key,
  user_id    bigint not null references users(id) on delete cascade,
  created_at timestamptz not null default now(),
  expires_at timestamptz not null,
  user_agent text
);
create index idx_sessions_user on sessions(user_id);

create table user_interests (
  user_id     bigint not null references users(id) on delete cascade,
  category_id bigint not null references categories(id) on delete cascade,
  weight      numeric not null default 1.0,
  created_at  timestamptz not null default now(),
  primary key (user_id, category_id)
);

-- Save and follow stay separate tables: a bookmark and a subscription mean
-- different things.
create table saves (
  id         bigint generated always as identity primary key,
  user_id    bigint not null references users(id) on delete cascade,
  podcast_id bigint references podcasts(id) on delete cascade,
  episode_id bigint references episodes(id) on delete cascade,
  created_at timestamptz not null default now(),
  constraint save_has_target check (num_nonnulls(podcast_id, episode_id) = 1)
);
create unique index uq_saves_podcast on saves(user_id, podcast_id) where podcast_id is not null;
create unique index uq_saves_episode on saves(user_id, episode_id) where episode_id is not null;
create index idx_saves_user on saves(user_id, created_at desc);

create table follows (
  user_id    bigint not null references users(id) on delete cascade,
  podcast_id bigint not null references podcasts(id) on delete cascade,
  created_at timestamptz not null default now(),
  notify     boolean not null default true,
  last_notified_episode_id bigint references episodes(id) on delete set null,
  primary key (user_id, podcast_id)
);
create index idx_follows_podcast on follows(podcast_id);

create table reviews (
  id         bigint generated always as identity primary key,
  user_id    bigint not null references users(id) on delete cascade,
  podcast_id bigint references podcasts(id) on delete cascade,
  episode_id bigint references episodes(id) on delete cascade,
  rating     smallint not null check (rating between 1 and 5),
  title      text,
  body       text,
  status     text not null default 'published' check (status in ('published','hidden','removed')),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint review_has_target check (num_nonnulls(podcast_id, episode_id) = 1)
);
-- One active review per user per target.
create unique index uq_reviews_podcast on reviews(user_id, podcast_id) where podcast_id is not null;
create unique index uq_reviews_episode on reviews(user_id, episode_id) where episode_id is not null;
create index idx_reviews_podcast on reviews(podcast_id, created_at desc) where status = 'published';
create index idx_reviews_episode on reviews(episode_id, created_at desc) where status = 'published';

create table recommendation_feedback (
  id          bigint generated always as identity primary key,
  user_id     bigint not null references users(id) on delete cascade,
  podcast_id  bigint references podcasts(id) on delete cascade,
  category_id bigint references categories(id) on delete cascade,
  action      text not null check (action in ('not_interested','hide_podcast','hide_topic')),
  created_at  timestamptz not null default now(),
  constraint feedback_has_target check (num_nonnulls(podcast_id, category_id) = 1)
);
create unique index uq_rec_feedback_podcast
  on recommendation_feedback(user_id, podcast_id, action) where podcast_id is not null;
create unique index uq_rec_feedback_category
  on recommendation_feedback(user_id, category_id, action) where category_id is not null;
create index idx_rec_feedback_user on recommendation_feedback(user_id);

create table notifications (
  id         bigint generated always as identity primary key,
  user_id    bigint not null references users(id) on delete cascade,
  kind       text not null,
  podcast_id bigint references podcasts(id) on delete cascade,
  episode_id bigint references episodes(id) on delete cascade,
  title      text not null,
  body       text,
  read_at    timestamptz,
  created_at timestamptz not null default now()
);
create index idx_notifications_user on notifications(user_id, created_at desc);
create index idx_notifications_unread on notifications(user_id) where read_at is null;

-- -------------------------------------------------------------- behaviour --

-- Append-only log. Popularity, trending and personalization are all computed
-- from this, so a scoring change is a recompute, not a migration.
--
-- Consider partitioning by month once this passes ~50M rows:
--   create table events (...) partition by range (created_at);
create table events (
  id          bigint generated always as identity primary key,
  user_id     bigint references users(id) on delete cascade,
  anon_id     text,
  kind        text not null,
  podcast_id  bigint references podcasts(id) on delete cascade,
  episode_id  bigint references episodes(id) on delete cascade,
  category_id bigint references categories(id) on delete set null,
  query       text,
  platform    text,
  position    integer,
  weight      numeric not null default 1.0,
  created_at  timestamptz not null default now()
);
create index idx_events_user on events(user_id, created_at desc) where user_id is not null;
create index idx_events_anon on events(anon_id, created_at desc) where anon_id is not null;
create index idx_events_podcast on events(podcast_id, created_at desc);
create index idx_events_kind on events(kind, created_at desc);
create index idx_events_query on events(created_at desc) where kind in ('search','search_click');

-- Rollup caches over `events`. Rebuildable at any time.
create table podcast_metrics (
  podcast_id      bigint primary key references podcasts(id) on delete cascade,
  views_7d        integer not null default 0,
  views_30d       integer not null default 0,
  saves_total     integer not null default 0,
  follows_total   integer not null default 0,
  clickouts_7d    integer not null default 0,
  clickouts_total integer not null default 0,
  searches_7d     integer not null default 0,
  review_count    integer not null default 0,
  rating_avg      numeric,
  popularity      numeric not null default 0,
  trending        numeric not null default 0,
  computed_at     timestamptz
);
create index idx_metrics_popularity on podcast_metrics(popularity desc);
create index idx_metrics_trending on podcast_metrics(trending desc) where trending > 0;

create table episode_metrics (
  episode_id      bigint primary key references episodes(id) on delete cascade,
  views_7d        integer not null default 0,
  saves_total     integer not null default 0,
  clickouts_total integer not null default 0,
  review_count    integer not null default 0,
  rating_avg      numeric,
  popularity      numeric not null default 0,
  trending        numeric not null default 0,
  computed_at     timestamptz
);
create index idx_ep_metrics_popularity on episode_metrics(popularity desc);

-- ------------------------------------------------------------- operations --

create table creator_claims (
  id                 bigint generated always as identity primary key,
  podcast_id         bigint not null references podcasts(id) on delete cascade,
  user_id            bigint not null references users(id) on delete cascade,
  status             text not null default 'pending'
                     check (status in ('pending','verified','rejected')),
  method             text,
  evidence           text,
  verification_token text,
  reviewed_by        bigint references users(id) on delete set null,
  reviewed_at        timestamptz,
  review_note        text,
  created_at         timestamptz not null default now(),
  unique (podcast_id, user_id)
);
create index idx_claims_status on creator_claims(status, created_at);

create table podcast_owners (
  podcast_id bigint not null references podcasts(id) on delete cascade,
  user_id    bigint not null references users(id) on delete cascade,
  granted_at timestamptz not null default now(),
  claim_id   bigint references creator_claims(id) on delete set null,
  primary key (podcast_id, user_id)
);

create table metadata_submissions (
  id              bigint generated always as identity primary key,
  podcast_id      bigint not null references podcasts(id) on delete cascade,
  user_id         bigint not null references users(id) on delete cascade,
  field           text not null,
  value           text,
  requires_review boolean not null default true,
  status          text not null default 'pending',
  reviewed_by     bigint references users(id) on delete set null,
  reviewed_at     timestamptz,
  created_at      timestamptz not null default now()
);
create index idx_submissions_status on metadata_submissions(status, created_at);

create table reports (
  id          bigint generated always as identity primary key,
  reporter_id bigint references users(id) on delete set null,
  podcast_id  bigint references podcasts(id) on delete cascade,
  episode_id  bigint references episodes(id) on delete cascade,
  review_id   bigint references reviews(id) on delete cascade,
  reason      text not null,
  detail      text,
  status      text not null default 'open',
  resolved_by bigint references users(id) on delete set null,
  resolved_at timestamptz,
  resolution  text,
  created_at  timestamptz not null default now()
);
create index idx_reports_status on reports(status, created_at);

-- Sponsored placement. Nothing here is ever read by the organic scorer.
create table sponsored_campaigns (
  id                 bigint generated always as identity primary key,
  podcast_id         bigint not null references podcasts(id) on delete cascade,
  advertiser_id      bigint references users(id) on delete set null,
  name               text not null,
  placement          text not null default 'search' check (placement in ('search','home')),
  target_category_id bigint references categories(id) on delete set null,
  target_query       text,
  status             text not null default 'pending'
                     check (status in ('pending','active','paused','ended','rejected')),
  starts_at          timestamptz,
  ends_at            timestamptz,
  daily_cap          integer,
  impressions        bigint not null default 0,
  clicks             bigint not null default 0,
  created_at         timestamptz not null default now(),
  approved_by        bigint references users(id) on delete set null,
  approved_at        timestamptz
);
create index idx_campaigns_active on sponsored_campaigns(placement, status) where status = 'active';

create table audit_log (
  id          bigint generated always as identity primary key,
  actor_id    bigint references users(id) on delete set null,
  action      text not null,
  entity_type text not null,
  entity_id   text,
  detail      jsonb,
  created_at  timestamptz not null default now()
);
create index idx_audit_created on audit_log(created_at desc);
create index idx_audit_entity on audit_log(entity_type, entity_id);

create table settings (
  key        text primary key,
  value      text not null,
  updated_at timestamptz not null default now()
);

-- ----------------------------------------------------------------- search --

-- Projection tables carry denormalized text that lives in other tables
-- (category names, network) without owning any truth. Repopulate them from
-- the canonical tables; the tsvector maintains itself.
--
-- setweight replaces FTS5's per-column bm25 weights:
--   A = title, B = author/categories, C = network, D = description
create table podcast_search_doc (
  podcast_id  bigint primary key references podcasts(id) on delete cascade,
  title       text not null default '',
  author      text not null default '',
  description text not null default '',
  categories  text not null default '',
  network     text not null default '',
  keywords    text not null default '',
  indexed_at  timestamptz not null default now(),
  search_vector tsvector generated always as (
      setweight(to_tsvector('english', coalesce(title, '')),       'A') ||
      setweight(to_tsvector('english', coalesce(author, '')),      'B') ||
      setweight(to_tsvector('english', coalesce(categories, '')),  'B') ||
      setweight(to_tsvector('english', coalesce(keywords, '')),    'B') ||
      setweight(to_tsvector('english', coalesce(network, '')),     'C') ||
      setweight(to_tsvector('english', coalesce(description, '')), 'D')
  ) stored
);
create index idx_podcast_search on podcast_search_doc using gin (search_vector);
create index idx_podcast_title_trgm on podcast_search_doc using gin (title gin_trgm_ops);

create table episode_search_doc (
  episode_id    bigint primary key references episodes(id) on delete cascade,
  title         text not null default '',
  description   text not null default '',
  podcast_title text not null default '',
  indexed_at    timestamptz not null default now(),
  search_vector tsvector generated always as (
      setweight(to_tsvector('english', coalesce(title, '')),         'A') ||
      setweight(to_tsvector('english', coalesce(podcast_title, '')), 'B') ||
      setweight(to_tsvector('english', coalesce(description, '')),   'D')
  ) stored
);
create index idx_episode_search on episode_search_doc using gin (search_vector);

-- Example of the ranking query this replaces bm25 with. `{D,C,B,A}` weights
-- mirror config.RankingWeights.podcast_columns.
--
--   select p.id, p.slug, c.title,
--          ts_rank_cd('{0.1, 0.3, 0.6, 1.0}', d.search_vector, q) as relevance
--   from podcast_search_doc d
--   join podcasts p        on p.id = d.podcast_id
--   join podcast_current c on c.podcast_id = p.id
--   left join podcast_metrics m on m.podcast_id = p.id,
--        websearch_to_tsquery('english', $1) q
--   where d.search_vector @@ q
--     and p.merged_into is null
--     and p.status in ('active','inactive')
--   order by relevance desc
--   limit 20;
--
-- websearch_to_tsquery is the Postgres equivalent of build_match_query(): it
-- accepts raw user input, supports "quoted phrases" and OR/-, and never raises
-- a syntax error. Do not use to_tsquery() on user input — it does raise.

-- ----------------------------------------------------------- seed taxonomy --

insert into categories (slug, name, is_interest, sort_order) values
  ('technology','Technology',true,0), ('business','Business',true,1),
  ('comedy','Comedy',true,2), ('news','News',true,3),
  ('sports','Sports',true,4), ('health-fitness','Health & Fitness',true,5),
  ('science','Science',true,6), ('history','History',true,7),
  ('true-crime','True Crime',true,8), ('society-culture','Society & Culture',true,9),
  ('arts','Arts',true,10), ('education','Education',true,11),
  ('music','Music',true,12), ('tv-film','TV & Film',true,13),
  ('religion-spirituality','Religion & Spirituality',true,14),
  ('kids-family','Kids & Family',true,15), ('leisure','Leisure',true,16),
  ('government','Government',false,17), ('fiction','Fiction',true,18)
on conflict (slug) do nothing;
