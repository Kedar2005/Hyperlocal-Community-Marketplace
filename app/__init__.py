"""Hyperlocal Community Marketplace — Flask Application Factory.

Uses MongoDB Atlas via PyMongo (app.database) with zero SQLAlchemy/MySQL.
Legacy app.py, models.py, and config.py remain untouched as backup.
"""

import math
import os

from flask import Flask, flash, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from flask_wtf.csrf import CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix

from app.config import Config, validate_production_config
from app.constants import (
    CATEGORIES,
    CONDITIONS,
    PRODUCT_STATUSES,
    PRODUCT_TYPES,
    REQUEST_TYPES,
)
from app.database import init_mongo
from app.extensions import csrf, limiter, socketio
from app.routes.admin import admin_bp
from app.routes.auth import auth_bp
from app.routes.dashboard import dashboard_bp
from app.routes.favorites import favorites_bp
from app.routes.media import media_bp
from app.routes.messages import messages_bp
from app.routes.notifications import notifications_bp
from app.routes.products import products_bp
from app.routes.profile import profile_bp
from app.routes.requests import requests_bp
from app.routes.reviews import reviews_bp
from app.services.auth_service import get_user_by_id
from app.services.message_service import (
    configure_message_rate_limiter,
    get_total_unread_count,
)
from app.services.notification_service import get_unread_count as get_unread_notifications_count
from app.services.product_service import get_marketplace_counts, get_recent_products
from app.sockets.messaging import register_messaging_handlers
from app.utils.logging_setup import configure_logging
from app.utils.uploads import extract_gridfs_id, is_gridfs_ref


def _wants_json_error():
    return (
        request.is_json
        or request.accept_mimetypes.best == "application/json"
        or request.path.startswith("/api/")
    )


def _format_price(value):
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "₹0"
    if not math.isfinite(num):
        return "₹0"
    if num.is_integer():
        return f"₹{int(num):,}"
    return f"₹{num:,.2f}"


def _media_url(value):
    """Resolve a GridFS ref (``gridfs:<id>``) or legacy local filename to an img src."""
    if not value or value == "default.jpg":
        return ""
    val = str(value).strip()
    if is_gridfs_ref(val):
        oid = extract_gridfs_id(val)
        if oid is None:
            return ""
        return url_for("media.serve", file_id=str(oid))
    return url_for("static", filename=f"uploads/{val}")


def create_app(config_class=Config, init_database=False):
    """Create and configure the Flask application instance."""
    app = Flask(
        __name__,
        template_folder=config_class.TEMPLATES_DIR,
        static_folder=config_class.STATIC_DIR,
    )
    app.config.from_object(config_class)
    validate_production_config(app.config)
    configure_logging(app)

    if app.config.get("USE_PROXY_FIX"):
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)

    # Extensions
    csrf.init_app(app)
    limiter.init_app(app)
    configure_message_rate_limiter(app.config.get("RATELIMIT_STORAGE_URI", "memory://"))
    socketio.init_app(app)
    register_messaging_handlers(socketio)

    if init_database:
        init_mongo(app)

    # Template globals & filters
    app.jinja_env.filters["format_price"] = _format_price
    app.jinja_env.filters["media_url"] = _media_url

    @app.context_processor
    def inject_constants():
        user = g.get("current_user")
        unread_messages_count = (
            get_total_unread_count(user["_id"]) if user is not None else 0
        )
        unread_notifications_count = (
            get_unread_notifications_count(user["_id"]) if user is not None else 0
        )
        return {
            "CATEGORIES": CATEGORIES,
            "PRODUCT_TYPES": PRODUCT_TYPES,
            "CONDITIONS": CONDITIONS,
            "PRODUCT_STATUSES": PRODUCT_STATUSES,
            "REQUEST_TYPES": REQUEST_TYPES,
            "current_user": user,
            "unread_messages_count": unread_messages_count,
            "unread_notifications_count": unread_notifications_count,
        }

    # Request lifecycle hooks
    @app.before_request
    def load_current_user():
        g.current_user = None
        user_id = session.get("user_id")
        if not user_id:
            return
        db = app.extensions.get("mongo_db")
        user = get_user_by_id(user_id, db=db)
        if user is None or not user.get("is_active", True):
            session.clear()
            return
        g.current_user = user

    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        response.headers.setdefault(
            "Referrer-Policy", "strict-origin-when-cross-origin"
        )
        return response

    # Blueprints
    app.register_blueprint(auth_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(products_bp)
    app.register_blueprint(favorites_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(profile_bp)
    app.register_blueprint(reviews_bp)
    app.register_blueprint(messages_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(requests_bp)
    app.register_blueprint(admin_bp)

    @app.route("/favicon.ico")
    def favicon():
        return send_from_directory(
            app.config["STATIC_DIR"], "favicon.svg", mimetype="image/svg+xml"
        )

    # Ensure url_for('dashboard') alias works cleanly alongside 'dashboard.index'
    @app.route("/")
    def home():
        recent = get_recent_products(limit=6)
        stats = get_marketplace_counts()
        return render_template(
            "index.html",
            recent_products=recent,
            stats=stats,
        )

    # Error handlers (JSON for API clients, styled templates for browsers)
    @app.errorhandler(CSRFError)
    def handle_csrf_error(e):
        if _wants_json_error():
            return jsonify({"error": "Invalid or missing CSRF token."}), 400
        flash(
            "Your session expired or the form submission was invalid. Please try again.",
            "error",
        )
        if g.get("current_user") is not None:
            return redirect(url_for("dashboard.index"))
        return render_template("login.html", email="", next_url=""), 400

    @app.errorhandler(403)
    def forbidden(e):
        if _wants_json_error():
            return jsonify({"error": "Access denied."}), 403
        return render_template("403.html"), 403

    @app.errorhandler(404)
    def not_found(e):
        if _wants_json_error():
            return jsonify({"error": "Resource not found."}), 404
        return render_template("404.html"), 404

    @app.errorhandler(413)
    def too_large(e):
        if _wants_json_error():
            return jsonify({"error": "Uploaded file exceeds the 5 MB limit."}), 413
        flash("The file you uploaded is too large. Maximum size is 5 MB.", "error")
        return redirect(url_for("dashboard.index"))

    @app.errorhandler(429)
    def rate_limited(e):
        if _wants_json_error():
            return (
                jsonify({"error": "Too many attempts. Please wait a minute and try again."}),
                429,
            )
        flash("Too many attempts. Please wait a minute and try again.", "error")
        if g.get("current_user") is not None:
            return render_template("429.html"), 429
        return render_template("login.html", email="", next_url=""), 429

    @app.errorhandler(500)
    def server_error(e):
        app.logger.error("Unhandled internal server error on %s", request.path, exc_info=e)
        if _wants_json_error():
            return jsonify({"error": "An unexpected server error occurred."}), 500
        return render_template("500.html"), 500

    return app
