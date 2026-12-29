"""Notifications Blueprint: inbox center, JSON API, read/unread & delete routes."""

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from app.constants import NOTIFICATION_TYPES
from app.extensions import limiter
from app.services.notification_service import (
    delete_all_read_notifications,
    delete_notification,
    get_unread_count,
    get_user_notifications,
    mark_all_notifications_read,
    mark_notification_read,
)
from app.utils.decorators import login_required
from app.utils.security import parse_object_id

notifications_bp = Blueprint("notifications", __name__)


def _wants_json():
    return (
        request.is_json
        or request.accept_mimetypes.best == "application/json"
    )


@notifications_bp.route("/notifications")
@login_required
def center():
    unread_only = request.args.get("unread", "") in ("1", "true", "yes")
    notif_type = request.args.get("type", "").strip().lower()
    if notif_type not in NOTIFICATION_TYPES:
        notif_type = ""
    page = request.args.get("page", 1, type=int) or 1

    pagination = get_user_notifications(
        g.current_user["_id"],
        unread_only=unread_only,
        notif_type=notif_type,
        page=page,
        per_page=20,
    )
    unread_count = get_unread_count(g.current_user["_id"])

    return render_template(
        "notifications.html",
        notifications=pagination.items,
        pagination=pagination,
        unread_only=unread_only,
        notif_type=notif_type,
        notification_types=NOTIFICATION_TYPES,
        unread_count=unread_count,
    )


@notifications_bp.route("/notifications/api")
@login_required
def api_list():
    unread_only = request.args.get("unread", "") in ("1", "true", "yes")
    notif_type = request.args.get("type", "").strip().lower()
    page = request.args.get("page", 1, type=int) or 1
    per_page = min(20, max(1, request.args.get("per_page", 8, type=int) or 8))

    pagination = get_user_notifications(
        g.current_user["_id"],
        unread_only=unread_only,
        notif_type=notif_type,
        page=page,
        per_page=per_page,
    )
    return jsonify(
        {
            "notifications": pagination.items,
            "unread_count": get_unread_count(g.current_user["_id"]),
            "page": pagination.page,
            "pages": pagination.pages,
            "total": pagination.total,
        }
    )


@notifications_bp.route("/notifications/unread-count")
@login_required
def unread_count():
    return jsonify({"unread_count": get_unread_count(g.current_user["_id"])})


@notifications_bp.route("/notifications/<notification_id>/read", methods=["POST"])
@login_required
@limiter.limit("60 per minute")
def mark_read(notification_id):
    if parse_object_id(notification_id) is None:
        return (jsonify({"error": "Notification not found."}), 404) if _wants_json() else (render_template("404.html"), 404)

    ok = mark_notification_read(notification_id, g.current_user["_id"])
    if not ok:
        # Return 404 (not 403) so IDs owned by other users cannot be enumerated
        return (jsonify({"error": "Notification not found."}), 404) if _wants_json() else (render_template("404.html"), 404)

    count = get_unread_count(g.current_user["_id"])
    if _wants_json():
        return jsonify({"status": "ok", "unread_count": count})
    return redirect(url_for("notifications.center"))


@notifications_bp.route("/notifications/read-all", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def read_all():
    mark_all_notifications_read(g.current_user["_id"])
    if _wants_json():
        return jsonify({"status": "ok", "unread_count": 0})
    flash("All notifications marked as read.", "success")
    return redirect(url_for("notifications.center"))


@notifications_bp.route("/notifications/<notification_id>/delete", methods=["POST"])
@login_required
@limiter.limit("60 per minute")
def delete_one(notification_id):
    if parse_object_id(notification_id) is None:
        return (jsonify({"error": "Notification not found."}), 404) if _wants_json() else (render_template("404.html"), 404)

    ok = delete_notification(notification_id, g.current_user["_id"])
    if not ok:
        return (jsonify({"error": "Notification not found."}), 404) if _wants_json() else (render_template("404.html"), 404)

    count = get_unread_count(g.current_user["_id"])
    if _wants_json():
        return jsonify({"status": "ok", "unread_count": count})
    flash("Notification deleted.", "success")
    return redirect(url_for("notifications.center"))


@notifications_bp.route("/notifications/delete-read", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def delete_read():
    deleted = delete_all_read_notifications(g.current_user["_id"])
    if _wants_json():
        return jsonify({"status": "ok", "deleted": deleted})
    flash(f"Cleared {deleted} read notification{'s' if deleted != 1 else ''}.", "success")
    return redirect(url_for("notifications.center"))
