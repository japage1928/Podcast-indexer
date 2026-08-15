"""Public routes.

Anonymous users get everything except persistence (spec §16): search, browse,
profiles, click-outs and session-based recommendations all work with no
account. `@login_required` appears only on routes that write to a user.
"""

from __future__ import annotations

import functools
from typing import Optional

from flask import (
    Blueprint, abort, current_app, g, jsonify, make_response, redirect,
    render_template, request, url_for,
)

from ..ingest.platforms import PLATFORM_ORDER, platform_label
from ..models import SearchFilters
from ..recommend.engine import Recommender
from ..repo.admin import CategoryRepo, ClaimRepo, ModerationRepo, SponsorRepo
from ..repo.episodes import EpisodeRepo
from ..repo.events import EventRepo
from ..repo.podcasts import PodcastRepo
from ..repo.users import UserRepo
from ..search.ranking import SORT_MODES, apply, apply_episodes, diversify
from ..search.sqlite_fts import SqliteSearchBackend, timed_search
from . import ANON_COOKIE, SESSION_COOKIE, anon_id

bp = Blueprint("public", __name__)


# ------------------------------------------------------------------ context --


def repos():
    conn = g.conn
    return {
        "podcasts": PodcastRepo(conn),
        "episodes": EpisodeRepo(conn),
        "users": UserRepo(conn),
        "events": EventRepo(conn, g.config),
        "categories": CategoryRepo(conn),
        "search": SqliteSearchBackend(conn, g.config),
        "recommender": Recommender(conn, g.config),
        "moderation": ModerationRepo(conn),
        "claims": ClaimRepo(conn),
        "sponsors": SponsorRepo(conn),
    }


def current_user():
    if "user" in g:
        return g.user
    token = request.cookies.get(SESSION_COOKIE)
    g.user = UserRepo(g.conn).user_for_session(token)
    return g.user


def actor():
    """(user_id, anon_id) for whoever is browsing."""
    user = current_user()
    return (int(user["id"]) if user else None, None if user else anon_id())


def login_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not current_user():
            return redirect(url_for("public.login", next=request.full_path))
        return view(*args, **kwargs)

    return wrapped


@bp.app_context_processor
def inject_globals():
    user = current_user()
    unread = 0
    if user:
        unread = UserRepo(g.conn).unread_count(int(user["id"]))
    return {
        "current_user": user,
        "unread_count": unread,
        "nav_categories": CategoryRepo(g.conn).all(interests_only=True)[:8],
        "sort_modes": SORT_MODES,
        "platform_order": PLATFORM_ORDER,
    }


# --------------------------------------------------------------------- home --


@bp.route("/")
def home():
    user_id, anon = actor()
    bundle = repos()
    shelves = bundle["recommender"].home_shelves(user_id, anon)

    hydrated = []
    for shelf in shelves:
        if shelf.kind == "podcasts":
            shelf.items = bundle["podcasts"].get_many(shelf.items)
        else:
            shelf.items = bundle["episodes"].get_many(shelf.items)
        if shelf.items:
            hydrated.append(shelf)

    # Log what was shown so click-through rate is computable (spec §22).
    shown = [
        int(row["id"]) for shelf in hydrated if shelf.kind == "podcasts"
        for row in shelf.items
    ]
    bundle["events"].record_impressions(shown[:60], user_id, anon)

    sponsored = bundle["sponsors"].active_for("home", limit=1)
    if sponsored:
        bundle["sponsors"].record_impression(int(sponsored[0]["id"]))

    return render_template(
        "home.html", shelves=hydrated,
        sponsored=sponsored[0] if sponsored else None,
        recent_searches=bundle["events"].recent_searches(user_id, anon, limit=6),
    )


# ------------------------------------------------------------------- search --


def _filters_from_request() -> SearchFilters:
    args = request.args

    def maybe_int(name):
        value = args.get(name, "").strip()
        try:
            return int(value) if value else None
        except ValueError:
            return None

    explicit = args.get("explicit", "")
    return SearchFilters(
        kind=args.get("kind", "all"),
        category=args.get("category") or None,
        language=args.get("language") or None,
        explicit=None if explicit == "" else explicit == "1",
        status=args.get("status") or None,
        published_after=args.get("after") or None,
        published_before=args.get("before") or None,
        min_duration_s=(maybe_int("min_minutes") or 0) * 60 or None,
        max_duration_s=(maybe_int("max_minutes") or 0) * 60 or None,
        cadence=args.get("cadence") or None,
        platform=args.get("platform") or None,
        creator=args.get("creator") or None,
        network=args.get("network") or None,
        trending_only=args.get("trending") == "1",
        popular_only=args.get("popular") == "1",
    )


@bp.route("/search")
def search():
    query = (request.args.get("q") or "").strip()
    sort = request.args.get("sort", "relevance")
    page = max(1, int(request.args.get("page", 1) or 1))
    filters = _filters_from_request()
    per_page = g.config.results_per_page
    offset = (page - 1) * per_page

    bundle = repos()
    user_id, anon = actor()

    podcasts, podcast_total, episodes, episode_total, took_ms = timed_search(
        bundle["search"], query, filters, per_page, offset, filters.kind
    )

    # Personalization enters only as a ranking term, never as a filter: it
    # reorders what matched, it never hides a genuine result.
    profile = bundle["recommender"].build_profile(user_id, anon)
    affinity = bundle["recommender"].affinity(
        profile, [hit.podcast_id for hit in podcasts] + [hit.podcast_id for hit in episodes]
    )
    podcasts = apply(podcasts, affinity, sort)
    episodes = apply_episodes(episodes, affinity, sort)

    # Sponsored results are fetched separately and flagged, so they can never
    # displace an organic position (spec §29).
    sponsored = None
    if query and page == 1:
        rows = bundle["sponsors"].active_for("search", query=query, limit=1)
        if rows:
            sponsored = rows[0]
            bundle["sponsors"].record_impression(int(sponsored["id"]))

    if query:
        bundle["events"].record("search", user_id, anon, query=query)
    bundle["events"].record_impressions([hit.podcast_id for hit in podcasts], user_id, anon)

    return render_template(
        "search.html",
        query=query, sort=sort, page=page, per_page=per_page, filters=filters,
        podcasts=podcasts, episodes=episodes,
        podcast_total=podcast_total, episode_total=episode_total,
        took_ms=took_ms, sponsored=sponsored,
        categories=bundle["categories"].all(),
        active_filters=filters.active(),
        has_more_podcasts=podcast_total > offset + len(podcasts),
        has_more_episodes=episode_total > offset + len(episodes),
    )


@bp.route("/charts/<metric>")
def charts(metric: str):
    if metric not in ("popular", "trending"):
        abort(404)
    bundle = repos()
    category_slug = request.args.get("category")
    category = bundle["categories"].by_slug(category_slug) if category_slug else None
    ids = bundle["events"].top_podcasts(
        "popularity" if metric == "popular" else "trending",
        limit=50, category_id=int(category["id"]) if category else None,
    )
    rows = bundle["podcasts"].get_many(ids)
    user_id, anon = actor()
    bundle["events"].record_impressions(ids[:50], user_id, anon)
    return render_template(
        "charts.html", metric=metric, rows=rows, category=category,
        categories=bundle["categories"].all(),
    )


# ---------------------------------------------------------------- profiles --


@bp.route("/podcast/<slug>")
def podcast(slug: str):
    bundle = repos()
    row = bundle["podcasts"].get_by_slug(slug)
    if not row:
        abort(404)
    podcast_id = int(row["id"])

    # A merged podcast redirects to its survivor so old links keep working.
    if row["slug"] != slug:
        return redirect(url_for("public.podcast", slug=row["slug"]), code=301)

    user_id, anon = actor()
    bundle["events"].record("podcast_view", user_id, anon, podcast_id=podcast_id)

    page = max(1, int(request.args.get("page", 1) or 1))
    per_page = 20
    episodes = bundle["episodes"].for_podcast(
        podcast_id, limit=per_page, offset=(page - 1) * per_page
    )
    similar_ids = bundle["recommender"].similar_podcasts(podcast_id, limit=6)

    user = current_user()
    return render_template(
        "podcast.html",
        podcast=row,
        categories=bundle["podcasts"].categories(podcast_id),
        platform_links=bundle["podcasts"].platform_links(podcast_id),
        social_links=bundle["podcasts"].social_links(podcast_id),
        feeds=bundle["podcasts"].feeds(podcast_id),
        episodes=episodes,
        episode_total=bundle["episodes"].count_for_podcast(podcast_id),
        page=page, per_page=per_page,
        history=bundle["podcasts"].history(podcast_id, limit=20, notable_only=True),
        gaps=bundle["podcasts"].publishing_gaps(podcast_id),
        similar=bundle["podcasts"].get_many(similar_ids),
        reviews=bundle["users"].reviews_for(podcast_id=podcast_id),
        my_review=bundle["users"].my_review(int(user["id"]), podcast_id=podcast_id)
        if user else None,
        is_saved=bundle["users"].is_saved(int(user["id"]), podcast_id=podcast_id)
        if user else False,
        is_following=bundle["users"].is_following(int(user["id"]), podcast_id)
        if user else False,
    )


@bp.route("/episode/<public_id>")
def episode(public_id: str):
    bundle = repos()
    row = bundle["episodes"].get_by_public_id(public_id)
    if not row:
        abort(404)
    episode_id = int(row["id"])
    user_id, anon = actor()
    bundle["events"].record("episode_view", user_id, anon,
                            podcast_id=int(row["podcast_id"]), episode_id=episode_id)

    user = current_user()
    links = bundle["episodes"].platform_links(episode_id)
    if not links and row["availability"] == "available":
        # No episode-level link: fall back to the show's, which is honest --
        # it gets the listener to the right place without inventing a URL.
        links = bundle["podcasts"].platform_links(int(row["podcast_id"]))

    return render_template(
        "episode.html",
        episode=row,
        platform_links=links if row["availability"] == "available" else [],
        reviews=bundle["users"].reviews_for(episode_id=episode_id),
        my_review=bundle["users"].my_review(int(user["id"]), episode_id=episode_id)
        if user else None,
        is_saved=bundle["users"].is_saved(int(user["id"]), episode_id=episode_id)
        if user else False,
        more_episodes=bundle["episodes"].for_podcast(int(row["podcast_id"]), limit=6),
    )


@bp.route("/go")
def clickout():
    """Outbound redirect, recorded on the way past (spec §15).

    We record that someone left for a platform. We do not record, claim, or
    display anything about whether they listened -- Pod Hunter cannot know that.
    """
    url = request.args.get("url", "")
    platform = request.args.get("platform", "unknown")
    podcast_id = request.args.get("podcast_id", type=int)
    episode_id = request.args.get("episode_id", type=int)
    campaign_id = request.args.get("campaign_id", type=int)

    if not url.startswith("http://") and not url.startswith("https://"):
        abort(400)

    bundle = repos()
    user_id, anon = actor()
    bundle["events"].record("clickout", user_id, anon, podcast_id=podcast_id,
                            episode_id=episode_id, platform=platform)
    if campaign_id:
        bundle["sponsors"].record_click(campaign_id)
    return redirect(url, code=302)


@bp.route("/track/search-click", methods=["POST"])
def track_search_click():
    """Beacon for search click-through rate."""
    payload = request.get_json(silent=True) or {}
    user_id, anon = actor()
    EventRepo(g.conn, g.config).record(
        "search_click", user_id, anon,
        podcast_id=payload.get("podcast_id"), episode_id=payload.get("episode_id"),
        query=payload.get("query"), position=payload.get("position"),
    )
    return jsonify({"ok": True})


# ---------------------------------------------------------------- accounts --


@bp.route("/register", methods=["GET", "POST"])
def register():
    if current_user():
        return redirect(url_for("public.home"))
    error = None
    if request.method == "POST":
        email = (request.form.get("email") or "").strip().lower()
        password = request.form.get("password") or ""
        users = UserRepo(g.conn)
        if "@" not in email or len(email) < 5:
            error = "Enter a valid email address."
        elif len(password) < 8:
            error = "Password must be at least 8 characters."
        elif users.get_by_email(email):
            error = "That email is already registered."
        else:
            user_id = users.create(email, password,
                                   display_name=request.form.get("display_name"))
            token = users.create_session(user_id, g.config.session_days,
                                         request.headers.get("User-Agent"))
            response = make_response(redirect(url_for("public.onboarding")))
            _set_session_cookie(response, token)
            # The pre-signup browsing session becomes this account's history.
            _adopt_anonymous_history(user_id)
            response.delete_cookie(ANON_COOKIE)
            return response
    return render_template("auth.html", mode="register", error=error)


@bp.route("/login", methods=["GET", "POST"])
def login():
    if current_user():
        return redirect(url_for("public.home"))
    error = None
    if request.method == "POST":
        users = UserRepo(g.conn)
        user = users.verify(request.form.get("email") or "",
                            request.form.get("password") or "")
        if user:
            token = users.create_session(int(user["id"]), g.config.session_days,
                                         request.headers.get("User-Agent"))
            users.touch(int(user["id"]))
            target = request.args.get("next") or url_for("public.home")
            if not target.startswith("/"):
                target = url_for("public.home")
            response = make_response(redirect(target))
            _set_session_cookie(response, token)
            _adopt_anonymous_history(int(user["id"]))
            response.delete_cookie(ANON_COOKIE)
            return response
        error = "Email or password is incorrect."
    return render_template("auth.html", mode="login", error=error)


@bp.route("/logout", methods=["POST"])
def logout():
    UserRepo(g.conn).destroy_session(request.cookies.get(SESSION_COOKIE))
    response = make_response(redirect(url_for("public.home")))
    response.delete_cookie(SESSION_COOKIE)
    return response


def _set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, max_age=g.config.session_days * 86400,
        httponly=True, samesite="Lax",
    )


def _adopt_anonymous_history(user_id: int) -> None:
    """Carry this browser's pre-signup behaviour onto the new account."""
    existing = request.cookies.get(ANON_COOKIE)
    if not existing:
        return
    with g.conn:
        g.conn.execute(
            "UPDATE events SET user_id = ?, anon_id = NULL WHERE anon_id = ?",
            (user_id, existing),
        )


@bp.route("/onboarding", methods=["GET", "POST"])
@login_required
def onboarding():
    """Pick a few broad interests. That is the whole of onboarding (spec §18)."""
    bundle = repos()
    user = current_user()
    if request.method == "POST":
        selected = [int(v) for v in request.form.getlist("category") if v.isdigit()]
        bundle["users"].set_interests(int(user["id"]), selected)
        return redirect(url_for("public.home"))
    return render_template(
        "onboarding.html",
        categories=bundle["categories"].all(interests_only=True),
        selected={row["id"] for row in bundle["users"].interests(int(user["id"]))},
    )


@bp.route("/library")
@login_required
def library():
    bundle = repos()
    user_id = int(current_user()["id"])
    return render_template(
        "library.html",
        tab=request.args.get("tab", "following"),
        following=bundle["users"].followed_podcasts(user_id),
        saved_podcasts=bundle["users"].saved_podcasts(user_id),
        saved_episodes=bundle["users"].saved_episodes(user_id),
    )


@bp.route("/notifications")
@login_required
def notifications():
    users = UserRepo(g.conn)
    user_id = int(current_user()["id"])
    items = users.notifications(user_id)
    users.mark_notifications_read(user_id)
    return render_template("notifications.html", notifications=items)


@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    bundle = repos()
    user = current_user()
    user_id = int(user["id"])
    message = None

    if request.method == "POST":
        action = request.form.get("action")
        if action == "preferences":
            bundle["users"].update_settings(
                user_id,
                display_name=request.form.get("display_name") or user["display_name"],
                personalization_enabled=1 if request.form.get("personalization") else 0,
                notify_new_episodes=1 if request.form.get("notify_episodes") else 0,
                notify_discovery=1 if request.form.get("notify_discovery") else 0,
                notify_frequency=request.form.get("frequency", "daily"),
            )
            message = "Preferences saved."
        elif action == "interests":
            selected = [int(v) for v in request.form.getlist("category") if v.isdigit()]
            bundle["users"].set_interests(user_id, selected)
            message = "Interests updated."
        elif action == "clear_history":
            removed = bundle["users"].clear_history(user_id)
            message = "Cleared %d recorded interactions." % removed
        elif action == "delete_account":
            bundle["users"].delete(user_id)
            response = make_response(redirect(url_for("public.home")))
            response.delete_cookie(SESSION_COOKIE)
            return response
        elif action == "unhide":
            bundle["users"].remove_feedback(user_id, int(request.form["feedback_id"]))
            message = "Recommendation preference removed."
        g.pop("user", None)
        user = current_user()

    return render_template(
        "settings.html", message=message,
        categories=bundle["categories"].all(interests_only=True),
        selected={row["id"] for row in bundle["users"].interests(user_id)},
        feedback=bundle["users"].feedback(user_id),
        claims=bundle["claims"].for_user(user_id),
        owned=bundle["claims"].owned_podcasts(user_id),
    )


# ----------------------------------------------------------------- actions --


@bp.route("/api/save", methods=["POST"])
def api_save():
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "auth_required"}), 401
    payload = request.get_json(silent=True) or {}
    podcast_id = payload.get("podcast_id")
    episode_id = payload.get("episode_id")
    users, events = UserRepo(g.conn), EventRepo(g.conn, g.config)
    user_id = int(user["id"])

    if payload.get("remove"):
        users.unsave(user_id, podcast_id, episode_id)
        return jsonify({"ok": True, "saved": False})
    users.save(user_id, podcast_id, episode_id)
    events.record("save_podcast" if podcast_id else "save_episode", user_id,
                  podcast_id=podcast_id, episode_id=episode_id)
    return jsonify({"ok": True, "saved": True})


@bp.route("/api/follow", methods=["POST"])
def api_follow():
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "auth_required"}), 401
    payload = request.get_json(silent=True) or {}
    podcast_id = int(payload.get("podcast_id") or 0)
    if not podcast_id:
        return jsonify({"ok": False, "error": "podcast_id required"}), 400

    users, events = UserRepo(g.conn), EventRepo(g.conn, g.config)
    user_id = int(user["id"])
    if payload.get("remove"):
        users.unfollow(user_id, podcast_id)
        events.record("unfollow", user_id, podcast_id=podcast_id)
        return jsonify({"ok": True, "following": False})
    users.follow(user_id, podcast_id)
    events.record("follow", user_id, podcast_id=podcast_id)
    return jsonify({"ok": True, "following": True})


@bp.route("/api/feedback", methods=["POST"])
def api_feedback():
    """Not interested / hide podcast / hide topic (spec §20)."""
    user = current_user()
    if not user:
        return jsonify({"ok": False, "error": "auth_required"}), 401
    payload = request.get_json(silent=True) or {}
    action = payload.get("action", "not_interested")
    users, events = UserRepo(g.conn), EventRepo(g.conn, g.config)
    user_id = int(user["id"])
    try:
        users.add_feedback(user_id, action, payload.get("podcast_id"),
                           payload.get("category_id"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    events.record(action, user_id, podcast_id=payload.get("podcast_id"),
                  category_id=payload.get("category_id"))
    return jsonify({"ok": True})


@bp.route("/review", methods=["POST"])
@login_required
def submit_review():
    user_id = int(current_user()["id"])
    users, events = UserRepo(g.conn), EventRepo(g.conn, g.config)
    podcast_id = request.form.get("podcast_id", type=int)
    episode_id = request.form.get("episode_id", type=int)
    try:
        users.upsert_review(
            user_id, int(request.form.get("rating", 0)),
            podcast_id=podcast_id, episode_id=episode_id,
            title=(request.form.get("title") or "").strip()[:200] or None,
            body=(request.form.get("body") or "").strip()[:5000] or None,
        )
    except ValueError:
        abort(400)
    events.record("review", user_id, podcast_id=podcast_id, episode_id=episode_id)
    return redirect(request.form.get("next") or url_for("public.home"))


@bp.route("/review/<int:review_id>/delete", methods=["POST"])
@login_required
def delete_review(review_id: int):
    UserRepo(g.conn).delete_review(int(current_user()["id"]), review_id)
    return redirect(request.form.get("next") or url_for("public.home"))


@bp.route("/report", methods=["POST"])
def report():
    """Anything a user can flag lands in the admin moderation queue (spec §32)."""
    user = current_user()
    ModerationRepo(g.conn).add_report(
        reason=request.form.get("reason", "other"),
        detail=request.form.get("detail"),
        reporter_id=int(user["id"]) if user else None,
        podcast_id=request.form.get("podcast_id", type=int),
        episode_id=request.form.get("episode_id", type=int),
        review_id=request.form.get("review_id", type=int),
    )
    return redirect(request.form.get("next") or url_for("public.home"))


@bp.route("/claim/<slug>", methods=["GET", "POST"])
@login_required
def claim(slug: str):
    """Creator ownership request (spec §27)."""
    bundle = repos()
    row = bundle["podcasts"].get_by_slug(slug)
    if not row:
        abort(404)
    user_id = int(current_user()["id"])
    if request.method == "POST":
        bundle["claims"].create(
            int(row["id"]), user_id,
            method=request.form.get("method"),
            evidence=request.form.get("evidence"),
        )
        return redirect(url_for("public.settings"))
    return render_template("claim.html", podcast=row)


# ------------------------------------------------------------------ errors --


@bp.app_errorhandler(404)
def not_found(error):
    return render_template("error.html", code=404,
                           message="We couldn't find that page."), 404


@bp.app_errorhandler(500)
def server_error(error):  # pragma: no cover
    return render_template("error.html", code=500,
                           message="Something went wrong on our end."), 500
