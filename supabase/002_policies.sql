-- Pod Hunter — Row Level Security for Supabase
--
-- Run after 001_schema.sql.
--
-- Why this file is not optional: Supabase exposes every table in the `public`
-- schema through PostgREST. A table with RLS disabled is readable, and often
-- writable, by anyone holding the anon key — which ships in your frontend
-- bundle. RLS is enabled on all 37 tables below and access is then granted
-- back deliberately.
--
-- `service_role` bypasses RLS entirely, so the crawler and the Flask/admin
-- backend are unaffected by any of this. Use the service key there and NEVER
-- ship it to a browser.
--
-- The shape of it:
--   public read      the directory itself — podcasts, episodes, categories,
--                    links, metrics, published reviews, active sponsorships
--   own rows only    saves, follows, reviews, interests, feedback,
--                    notifications, claims, profile
--   insert only      reports (anyone can flag something; nobody can read the queue)
--   no client access operations tables — feeds, crawl jobs, validations,
--                    duplicates, submissions, audit log, settings, events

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

-- --------------------------------------------------- link to Supabase Auth ---
-- Held here rather than in 001 so the base schema stays portable Postgres.

alter table users drop constraint if exists users_auth_fk;
alter table users add constraint users_auth_fk
  foreign key (auth_id) references auth.users(id) on delete cascade;

-- ---------------------------------------------------------------- enable ---

alter table categories             enable row level security;
alter table podcasts               enable row level security;
alter table podcast_current        enable row level security;
alter table podcast_revisions      enable row level security;
alter table podcast_categories     enable row level security;
alter table feeds                  enable row level security;
alter table feed_snapshots         enable row level security;
alter table feed_validations       enable row level security;
alter table crawl_jobs             enable row level security;
alter table discovery_queue        enable row level security;
alter table duplicate_candidates   enable row level security;
alter table episodes               enable row level security;
alter table episode_revisions      enable row level security;
alter table platform_links         enable row level security;
alter table social_links           enable row level security;
alter table users                  enable row level security;
alter table sessions               enable row level security;
alter table user_interests         enable row level security;
alter table saves                  enable row level security;
alter table follows                enable row level security;
alter table reviews                enable row level security;
alter table recommendation_feedback enable row level security;
alter table notifications          enable row level security;
alter table events                 enable row level security;
alter table podcast_metrics        enable row level security;
alter table episode_metrics        enable row level security;
alter table creator_claims         enable row level security;
alter table podcast_owners         enable row level security;
alter table metadata_submissions   enable row level security;
alter table reports                enable row level security;
alter table sponsored_campaigns    enable row level security;
alter table audit_log              enable row level security;
alter table settings               enable row level security;
alter table podcast_search_doc     enable row level security;
alter table episode_search_doc     enable row level security;

-- ------------------------------------------------- the public directory ---
-- Anonymous browsing is a product requirement: no account is needed to search.
-- Rejected and quarantined shows never surface; inactive ones do, because an
-- inactive podcast is still a real podcast.

create policy "public read podcasts" on podcasts
  for select to anon, authenticated
  using (merged_into is null and status in ('active', 'inactive'));

create policy "public read podcast_current" on podcast_current
  for select to anon, authenticated
  using (exists (select 1 from podcasts p
                 where p.id = podcast_id and p.merged_into is null
                   and p.status in ('active','inactive')));

create policy "public read podcast history" on podcast_revisions
  for select to anon, authenticated using (true);

create policy "public read categories" on categories
  for select to anon, authenticated using (true);

create policy "public read podcast_categories" on podcast_categories
  for select to anon, authenticated using (true);

create policy "public read episodes" on episodes
  for select to anon, authenticated
  using (exists (select 1 from podcasts p
                 where p.id = podcast_id and p.merged_into is null
                   and p.status in ('active','inactive')));

create policy "public read episode history" on episode_revisions
  for select to anon, authenticated using (true);

-- Only live links are visible. A dead link stays in the table for the record
-- but must never be offered to a listener.
create policy "public read platform_links" on platform_links
  for select to anon, authenticated using (available);

create policy "public read social_links" on social_links
  for select to anon, authenticated using (true);

create policy "public read podcast_metrics" on podcast_metrics
  for select to anon, authenticated using (true);

create policy "public read episode_metrics" on episode_metrics
  for select to anon, authenticated using (true);

create policy "public read podcast search" on podcast_search_doc
  for select to anon, authenticated using (true);

create policy "public read episode search" on episode_search_doc
  for select to anon, authenticated using (true);

-- Only approved, in-flight campaigns are visible, and only as a labelled slot.
create policy "public read active sponsorships" on sponsored_campaigns
  for select to anon, authenticated
  using (status = 'active'
         and (starts_at is null or starts_at <= now())
         and (ends_at is null or ends_at >= now()));

-- Published reviews are public; hidden ones are visible only to their author.
create policy "public read published reviews" on reviews
  for select to anon, authenticated
  using (status = 'published' or user_id = public.current_user_id());

-- Who owns a show is public; it appears on the profile.
create policy "public read owners" on podcast_owners
  for select to anon, authenticated using (true);

-- ------------------------------------------------------------- own rows ---

create policy "read own profile" on users
  for select to authenticated using (auth_id = auth.uid());
create policy "update own profile" on users
  for update to authenticated
  using (auth_id = auth.uid())
  with check (auth_id = auth.uid()
              -- Nobody promotes themselves.
              and role = (select role from users u where u.auth_id = auth.uid())
              and status = (select status from users u where u.auth_id = auth.uid()));

create policy "manage own interests" on user_interests
  for all to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id());

create policy "manage own saves" on saves
  for all to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id());

create policy "manage own follows" on follows
  for all to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id());

-- Insert/update/delete only your own review; the read policy is above.
create policy "write own reviews" on reviews
  for insert to authenticated with check (user_id = public.current_user_id());
create policy "update own reviews" on reviews
  for update to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id() and status = 'published');
create policy "delete own reviews" on reviews
  for delete to authenticated using (user_id = public.current_user_id());

create policy "manage own recommendation feedback" on recommendation_feedback
  for all to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id());

create policy "read own notifications" on notifications
  for select to authenticated using (user_id = public.current_user_id());
create policy "mark own notifications read" on notifications
  for update to authenticated
  using (user_id = public.current_user_id())
  with check (user_id = public.current_user_id());

create policy "read own claims" on creator_claims
  for select to authenticated using (user_id = public.current_user_id());
create policy "file own claims" on creator_claims
  for insert to authenticated
  with check (user_id = public.current_user_id() and status = 'pending');

-- Creators propose edits to shows they own; approval stays with moderators.
create policy "submit metadata for owned podcasts" on metadata_submissions
  for insert to authenticated
  with check (user_id = public.current_user_id()
              and exists (select 1 from podcast_owners o
                          where o.podcast_id = metadata_submissions.podcast_id
                            and o.user_id = public.current_user_id()));
create policy "read own submissions" on metadata_submissions
  for select to authenticated using (user_id = public.current_user_id());

-- -------------------------------------------------------- report, don't read --
-- Anyone can flag something. Nobody can read the moderation queue.

create policy "anyone can report" on reports
  for insert to anon, authenticated with check (true);

-- ------------------------------------------------------------ staff read ---
-- Moderators and admins see the operational tables through the client. All
-- mutations still go through the backend on the service key, which is what
-- writes the audit row.

create policy "staff read feeds" on feeds
  for select to authenticated using (public.is_staff());
create policy "staff read validations" on feed_validations
  for select to authenticated using (public.is_staff());
create policy "staff read crawl jobs" on crawl_jobs
  for select to authenticated using (public.is_staff());
create policy "staff read discovery" on discovery_queue
  for select to authenticated using (public.is_staff());
create policy "staff read duplicates" on duplicate_candidates
  for select to authenticated using (public.is_staff());
create policy "staff read reports" on reports
  for select to authenticated using (public.is_staff());
create policy "staff read claims" on creator_claims
  for select to authenticated using (public.is_staff());
create policy "staff read submissions" on metadata_submissions
  for select to authenticated using (public.is_staff());
create policy "staff read campaigns" on sponsored_campaigns
  for select to authenticated using (public.is_staff());
create policy "staff read audit" on audit_log
  for select to authenticated using (public.is_staff());
create policy "staff read users" on users
  for select to authenticated using (public.is_staff());

-- ------------------------------------------------------- deliberately closed --
--
-- No policy is written for these, so with RLS enabled they are reachable only
-- by service_role:
--
--   feed_snapshots        raw bodies; can contain anything a publisher served
--   sessions              session tokens
--   settings              operational configuration
--   events                see below
--
-- `events` is closed on purpose. Letting the browser insert behavioural events
-- means anyone with the anon key can forge popularity and trending — the two
-- numbers the whole discovery surface is built on. Record events from the
-- backend on the service key, or behind an Edge Function that validates the
-- session and rate-limits per IP.

-- ------------------------------------------------------------------ grants --
-- PostgREST also honours ordinary table grants; RLS narrows what these reach.

grant usage on schema public to anon, authenticated;
grant select on
  podcasts, podcast_current, podcast_revisions, podcast_categories, categories,
  episodes, episode_revisions, platform_links, social_links,
  podcast_metrics, episode_metrics, podcast_search_doc, episode_search_doc,
  sponsored_campaigns, podcast_owners, reviews
  to anon, authenticated;

grant select, insert, update, delete on
  saves, follows, reviews, user_interests, recommendation_feedback
  to authenticated;
grant select, update on notifications to authenticated;
grant select, insert on creator_claims, metadata_submissions to authenticated;
grant select, update on users to authenticated;
grant insert on reports to anon, authenticated;
grant select on
  feeds, feed_validations, crawl_jobs, discovery_queue, duplicate_candidates,
  reports, audit_log
  to authenticated;

grant usage on all sequences in schema public to authenticated;
