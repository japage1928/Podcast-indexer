"""Admin dashboard (spec §31) -- a first-class V1 surface, not an afterthought.

Every mutation here calls `AuditRepo.log`, so "who merged these two shows and
when" is always answerable.
"""

from __future__ import annotations

import functools

from flask import (
    Blueprint, abort, flash, g, redirect, render_template, request, url_for,
)

from ..ingest.pipeline import Crawler
from ..repo.admin import (
    AuditRepo, CategoryRepo, ClaimRepo, DiscoveryRepo, FeedRepo, JobRepo,
    ModerationRepo, SponsorRepo,
)
from ..repo.episodes import EpisodeRepo
from ..repo.events import EventRepo
from ..repo.podcasts import PodcastRepo
from ..repo.users import UserRepo
from ..search.sqlite_fts import SqliteSearchBackend
from .views import current_user

bp = Blueprint("admin", __name__)


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        user = current_user()
        if not user:
            return redirect(url_for("public.login", next=request.full_path))
        if user["role"] not in ("admin", "moderator"):
            abort(403)
        return view(*args, **kwargs)

    return wrapped


def audit(action: str, entity_type: str, entity_id=None, detail=None) -> None:
    user = current_user()
    AuditRepo(g.conn).log(int(user["id"]) if user else None, action,
                          entity_type, entity_id, detail)


@bp.app_context_processor
def inject_admin_context():
    user = current_user()
    if not user or user["role"] not in ("admin", "moderator"):
        return {}
    return {"queue_counts": ModerationRepo(g.conn).open_counts()}


# ---------------------------------------------------------------- overview --


@bp.route("/")
@admin_required
def dashboard():
    conn = g.conn
    events = EventRepo(conn, g.config)
    return render_template(
        "admin/dashboard.html",
        counts={
            "podcasts": _scalar("SELECT COUNT(*) FROM podcasts WHERE merged_into IS NULL"),
            "active": _scalar("SELECT COUNT(*) FROM podcasts WHERE status = 'active'"),
            "inactive": _scalar("SELECT COUNT(*) FROM podcasts WHERE status = 'inactive'"),
            "episodes": _scalar("SELECT COUNT(*) FROM episodes"),
            "unavailable": _scalar(
                "SELECT COUNT(*) FROM episodes WHERE availability != 'available'"),
            "users": _scalar("SELECT COUNT(*) FROM users"),
            "reviews": _scalar("SELECT COUNT(*) FROM reviews"),
        },
        feed_health=FeedRepo(conn).health_summary(),
        discovery=DiscoveryRepo(conn).summary(),
        jobs=JobRepo(conn).summary(),
        recent_jobs=JobRepo(conn).recent(limit=10),
        activity=events.activity_summary(7),
        top_queries=events.top_queries(days=7, limit=10),
        platforms=events.platform_distribution(30),
    )


def _scalar(sql: str) -> int:
    return int(g.conn.execute(sql).fetchone()[0])


# ---------------------------------------------------------------- podcasts --


@bp.route("/podcasts")
@admin_required
def podcasts():
    repo = PodcastRepo(g.conn)
    query = request.args.get("q") or None
    status = request.args.get("status") or None
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 50
    return render_template(
        "admin/podcasts.html",
        rows=repo.list_admin(query, status, per_page, (page - 1) * per_page),
        total=repo.count_admin(query, status),
        query=query or "", status=status or "", page=page, per_page=per_page,
    )


@bp.route("/podcast/<int:podcast_id>", methods=["GET", "POST"])
@admin_required
def podcast_detail(podcast_id: int):
    podcasts_repo = PodcastRepo(g.conn)
    row = podcasts_repo.get(podcast_id, follow_merge=False)
    if not row:
        abort(404)

    if request.method == "POST":
        action = request.form.get("action")
        if action == "status":
            new_status = request.form.get("status", "active")
            podcasts_repo.set_status(podcast_id, new_status)
            audit("podcast.status", "podcast", podcast_id, {"status": new_status})
            flash("Status set to %s." % new_status)
        elif action == "edit":
            changed = podcasts_repo.upsert_current(podcast_id, {
                "title": request.form.get("title"),
                "description": request.form.get("description"),
                "author": request.form.get("author"),
                "network": request.form.get("network"),
                "website_url": request.form.get("website_url"),
            }, source="admin")
            SqliteSearchBackend(g.conn, g.config).index_podcast(podcast_id)
            audit("podcast.edit", "podcast", podcast_id, {"fields": changed})
            flash("Updated %d field(s)." % len(changed))
        elif action == "merge":
            target = request.form.get("target_id", type=int)
            if target:
                moved = podcasts_repo.merge(podcast_id, target,
                                            int(current_user()["id"]))
                audit("podcast.merge", "podcast", podcast_id,
                      {"target": target, "moved": moved})
                flash("Merged into #%d." % target)
                return redirect(url_for("admin.podcast_detail", podcast_id=target))
        elif action == "split":
            podcasts_repo.split(podcast_id, int(current_user()["id"]))
            audit("podcast.split", "podcast", podcast_id)
            flash("Un-merged. The next crawl will repopulate it.")
        elif action == "refresh":
            feeds = podcasts_repo.feeds(podcast_id)
            feed_repo = FeedRepo(g.conn)
            for feed in feeds:
                feed_repo.schedule_now(int(feed["id"]))
            crawler = Crawler(g.conn, config=g.config)
            crawler.crawl_feeds([int(feed["id"]) for feed in feeds])
            audit("podcast.refresh", "podcast", podcast_id)
            flash("Refreshed %d feed(s)." % len(feeds))
        elif action == "reindex":
            backend = SqliteSearchBackend(g.conn, g.config)
            backend.index_podcast(podcast_id)
            backend.index_podcast_episodes(podcast_id)
            audit("podcast.reindex", "podcast", podcast_id)
            flash("Reindexed.")
        return redirect(url_for("admin.podcast_detail", podcast_id=podcast_id))

    return render_template(
        "admin/podcast_detail.html",
        podcast=row,
        feeds=podcasts_repo.feeds(podcast_id),
        categories=podcasts_repo.categories(podcast_id),
        history=podcasts_repo.history(podcast_id, limit=100),
        episodes=EpisodeRepo(g.conn).for_podcast(podcast_id, limit=25),
        episode_total=EpisodeRepo(g.conn).count_for_podcast(podcast_id),
        platform_links=podcasts_repo.platform_links(podcast_id, include_unavailable=True),
    )


# ------------------------------------------------------------------- feeds --


@bp.route("/feeds", methods=["GET", "POST"])
@admin_required
def feeds():
    repo = FeedRepo(g.conn)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "add":
            urls = [
                line.strip()
                for line in (request.form.get("urls") or "").splitlines()
                if line.strip()
            ]
            for url in urls:
                repo.add(url, source="admin")
            audit("feed.add", "feed", None, {"count": len(urls)})
            flash("Added %d feed(s)." % len(urls))
        elif action == "crawl":
            feed_id = request.form.get("feed_id", type=int)
            repo.schedule_now(feed_id)
            summary = Crawler(g.conn, config=g.config).crawl_feeds([feed_id])
            audit("feed.crawl", "feed", feed_id, summary.counts())
            flash("Crawled: %s" % summary.summary())
        elif action == "status":
            feed_id = request.form.get("feed_id", type=int)
            repo.set_status(feed_id, request.form.get("status", "active"))
            audit("feed.status", "feed", feed_id, {"status": request.form.get("status")})
        return redirect(url_for("admin.feeds", **request.args))

    return render_template(
        "admin/feeds.html",
        rows=repo.list_admin(
            status=request.args.get("status") or None,
            query=request.args.get("q") or None,
            failing=request.args.get("failing") == "1",
            limit=100,
        ),
        health=repo.health_summary(),
        discovery=DiscoveryRepo(g.conn).summary(),
        status=request.args.get("status", ""),
        query=request.args.get("q", ""),
    )


@bp.route("/feed/<int:feed_id>")
@admin_required
def feed_detail(feed_id: int):
    repo = FeedRepo(g.conn)
    row = repo.get(feed_id)
    if not row:
        abort(404)
    return render_template(
        "admin/feed_detail.html", feed=row,
        validations=repo.validations(feed_id, limit=20),
        jobs=g.conn.execute(
            "SELECT * FROM crawl_jobs WHERE feed_id = ? ORDER BY started_at DESC LIMIT 20",
            (feed_id,),
        ).fetchall(),
        snapshots=g.conn.execute(
            "SELECT id, fetched_at, http_status, body_hash, LENGTH(body) AS size "
            "FROM feed_snapshots WHERE feed_id = ? ORDER BY fetched_at DESC LIMIT 10",
            (feed_id,),
        ).fetchall(),
    )


@bp.route("/crawler", methods=["POST"])
@admin_required
def run_crawler():
    crawler = Crawler(g.conn, config=g.config)
    mode = request.form.get("mode", "due")
    if mode == "discover":
        count = crawler.discover(50)
        flash("Discovery promoted %d feed(s)." % count)
    elif mode == "analytics":
        count = crawler.recompute_analytics()
        flash("Recomputed metrics for %d podcast(s)." % count)
    elif mode == "reindex":
        count = SqliteSearchBackend(g.conn, g.config).rebuild()
        flash("Reindexed %d document(s)." % count)
    else:
        summary = crawler.crawl_due(limit=request.form.get("limit", 25, type=int))
        flash("Crawl: %s" % summary.summary())
    audit("crawler.run", "system", None, {"mode": mode})
    return redirect(request.referrer or url_for("admin.dashboard"))


# -------------------------------------------------------------- moderation --


@bp.route("/moderation")
@admin_required
def moderation():
    repo = ModerationRepo(g.conn)
    return render_template(
        "admin/moderation.html",
        reports=repo.reports("open"),
        reviews=repo.flagged_reviews(),
        duplicates=repo.duplicate_candidates("open"),
        submissions=ClaimRepo(g.conn).pending_submissions(),
    )


@bp.route("/moderation/act", methods=["POST"])
@admin_required
def moderation_act():
    repo = ModerationRepo(g.conn)
    claims = ClaimRepo(g.conn)
    actor_id = int(current_user()["id"])
    action = request.form.get("action")

    if action == "resolve_report":
        report_id = request.form.get("report_id", type=int)
        repo.resolve_report(report_id, actor_id, request.form.get("resolution", "reviewed"))
        audit("report.resolve", "report", report_id)
    elif action == "review_status":
        review_id = request.form.get("review_id", type=int)
        status = request.form.get("status", "hidden")
        repo.set_review_status(review_id, status)
        audit("review.status", "review", review_id, {"status": status})
    elif action == "merge_duplicate":
        candidate_id = request.form.get("candidate_id", type=int)
        source = request.form.get("source_id", type=int)
        target = request.form.get("target_id", type=int)
        PodcastRepo(g.conn).merge(source, target, actor_id)
        repo.resolve_duplicate(candidate_id, "merged", actor_id)
        audit("duplicate.merge", "podcast", source, {"target": target})
    elif action == "dismiss_duplicate":
        candidate_id = request.form.get("candidate_id", type=int)
        repo.resolve_duplicate(candidate_id, "dismissed", actor_id)
        audit("duplicate.dismiss", "duplicate", candidate_id)
    elif action == "submission":
        submission_id = request.form.get("submission_id", type=int)
        approve = request.form.get("decision") == "approve"
        claims.decide_submission(submission_id, approve, actor_id)
        audit("submission.decide", "submission", submission_id, {"approved": approve})
    return redirect(url_for("admin.moderation"))


# ------------------------------------------------------------------ claims --


@bp.route("/claims", methods=["GET", "POST"])
@admin_required
def claims():
    repo = ClaimRepo(g.conn)
    if request.method == "POST":
        claim_id = request.form.get("claim_id", type=int)
        approve = request.form.get("decision") == "approve"
        repo.decide(claim_id, approve, int(current_user()["id"]),
                    request.form.get("note"))
        audit("claim.decide", "claim", claim_id, {"approved": approve})
        flash("Claim %s." % ("verified" if approve else "rejected"))
        return redirect(url_for("admin.claims"))
    return render_template("admin/claims.html", rows=repo.pending())


# ------------------------------------------------------------------- users --


@bp.route("/users", methods=["GET", "POST"])
@admin_required
def users():
    repo = UserRepo(g.conn)
    if request.method == "POST":
        user_id = request.form.get("user_id", type=int)
        action = request.form.get("action")
        if action == "suspend":
            repo.update_settings(user_id, status="suspended")
            audit("user.suspend", "user", user_id)
        elif action == "activate":
            repo.update_settings(user_id, status="active")
            audit("user.activate", "user", user_id)
        elif action == "delete":
            repo.delete(user_id)
            audit("user.delete", "user", user_id)
        elif action == "role":
            role = request.form.get("role", "user")
            repo.update_settings(user_id, role=role)
            audit("user.role", "user", user_id, {"role": role})
        return redirect(url_for("admin.users", **request.args))

    query = request.args.get("q", "").strip()
    sql = ["SELECT u.*, (SELECT COUNT(*) FROM follows f WHERE f.user_id = u.id) AS follows, "
           "(SELECT COUNT(*) FROM reviews r WHERE r.user_id = u.id) AS reviews "
           "FROM users u WHERE 1 = 1"]
    params = []
    if query:
        sql.append("AND (u.email LIKE ? OR u.display_name LIKE ?)")
        params.extend(["%%%s%%" % query] * 2)
    sql.append("ORDER BY u.created_at DESC LIMIT 100")
    return render_template("admin/users.html",
                           rows=g.conn.execute(" ".join(sql), params).fetchall(),
                           query=query)


# -------------------------------------------------------------- sponsorship --


@bp.route("/sponsored", methods=["GET", "POST"])
@admin_required
def sponsored():
    repo = SponsorRepo(g.conn)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            podcast = PodcastRepo(g.conn).get_by_slug(request.form.get("slug", "").strip())
            if podcast:
                campaign_id = repo.create(
                    int(podcast["id"]), request.form.get("name", "Untitled"),
                    placement=request.form.get("placement", "search"),
                    target_query=request.form.get("target_query") or None,
                    starts_at=request.form.get("starts_at") or None,
                    ends_at=request.form.get("ends_at") or None,
                )
                audit("campaign.create", "campaign", campaign_id)
                flash("Campaign created (pending approval).")
            else:
                flash("No podcast with that slug.")
        else:
            campaign_id = request.form.get("campaign_id", type=int)
            status = request.form.get("status", "active")
            repo.set_status(campaign_id, status, int(current_user()["id"]))
            audit("campaign.status", "campaign", campaign_id, {"status": status})
        return redirect(url_for("admin.sponsored"))
    return render_template("admin/sponsored.html", rows=repo.list_all())


# -------------------------------------------------------------- categories --


@bp.route("/categories", methods=["GET", "POST"])
@admin_required
def categories():
    repo = CategoryRepo(g.conn)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            from ..repo.podcasts import slugify

            name = (request.form.get("name") or "").strip()
            if name:
                category_id = repo.create(name, slugify(name),
                                          bool(request.form.get("is_interest")))
                audit("category.create", "category", category_id, {"name": name})
        elif action == "update":
            category_id = request.form.get("category_id", type=int)
            repo.update(category_id, request.form.get("name", ""),
                        bool(request.form.get("is_interest")))
            audit("category.update", "category", category_id)
        elif action == "delete":
            category_id = request.form.get("category_id", type=int)
            repo.delete(category_id)
            audit("category.delete", "category", category_id)
        return redirect(url_for("admin.categories"))
    return render_template("admin/categories.html", rows=repo.with_counts())


# --------------------------------------------------------------- analytics --


@bp.route("/analytics")
@admin_required
def analytics():
    events = EventRepo(g.conn, g.config)
    return render_template(
        "admin/analytics.html",
        activity=events.activity_summary(30),
        top_queries=events.top_queries(days=30, limit=25),
        platforms=events.platform_distribution(30),
        daily=events.daily_counts(days=30),
        top_popular=PodcastRepo(g.conn).get_many(
            events.top_podcasts("popularity", 15)),
        top_trending=PodcastRepo(g.conn).get_many(
            events.top_podcasts("trending", 15)),
        campaigns=SponsorRepo(g.conn).list_all(),
    )


@bp.route("/audit")
@admin_required
def audit_log():
    return render_template(
        "admin/audit.html",
        rows=AuditRepo(g.conn).recent(limit=200,
                                      entity_type=request.args.get("entity") or None),
        entity=request.args.get("entity", ""),
    )
