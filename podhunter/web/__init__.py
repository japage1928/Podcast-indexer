"""Flask application factory.

Server-rendered HTML with a small amount of vanilla JS. No build step, no CDN,
no client-side framework: the product is search and browse, both of which are
faster and more accessible rendered on the server. Interactive bits (save,
follow, not-interested) post via fetch and swap a button state.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Optional

from flask import Flask, g, request

from ..config import CONFIG, Config
from ..db import connect

ANON_COOKIE = "ph_anon"
SESSION_COOKIE = "ph_session"


def create_app(config: Optional[Config] = None, db_path: Optional[str] = None) -> Flask:
    config = config or CONFIG
    if db_path:
        # Kept as a string, not wrapped in Path: Path() collapses the double
        # slash in a DSN ("postgresql://..." -> "postgresql:/..."), which made
        # connect() fall through to the SQLite branch and silently create a
        # file named after the DSN.
        config.db_path = str(db_path)

    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config["PODHUNTER"] = config
    app.config["SECRET_KEY"] = os.environ.get("PODHUNTER_SECRET", secrets.token_hex(32))
    app.config["JSON_SORT_KEYS"] = False

    @app.before_request
    def _open_connection():
        g.conn = connect(config.db_path)
        g.config = config

    @app.teardown_request
    def _close_connection(exception=None):
        conn = g.pop("conn", None)
        if conn is not None:
            conn.close()

    @app.after_request
    def _set_anon_cookie(response):
        """Give anonymous visitors a stable id so session personalization works.

        Not an identity: it is a random value used only to group this
        browser's own events, and it is replaced entirely once someone signs in.
        """
        anon_id = getattr(g, "new_anon_id", None)
        if anon_id:
            response.set_cookie(
                ANON_COOKIE, anon_id, max_age=180 * 86400,
                httponly=True, samesite="Lax",
            )
        return response

    from .views import bp as public_bp
    from .admin_views import bp as admin_bp

    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp, url_prefix="/admin")

    from . import filters

    filters.register(app)
    return app


def anon_id() -> str:
    """Current browser's anonymous id, minting one if needed."""
    existing = request.cookies.get(ANON_COOKIE)
    if existing:
        return existing
    if not hasattr(g, "new_anon_id"):
        g.new_anon_id = "anon_" + secrets.token_urlsafe(16)
    return g.new_anon_id
