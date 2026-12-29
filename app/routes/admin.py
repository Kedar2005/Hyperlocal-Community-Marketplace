"""Admin Dashboard & Moderation Blueprint (strictly protected by @admin_required)."""

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from app.constants import ADMIN_REPORT_STATUSES, REPORT_TARGETS
from app.extensions import limiter
from app.services.admin_service import (
    get_admin_dashboard_stats,
    get_user_details_admin,
    list_users_admin,
    reactivate_user,
    suspend_user,
)
from app.services.audit_service import list_audit_logs
from app.services.moderation_service import (
    get_report_details_admin,
    hide_product,
    hide_review,
    list_products_admin,
    list_reports_admin,
    list_reviews_admin,
    unhide_product,
    unhide_review,
    update_report_status,
)
from app.utils.decorators import admin_required
from app.utils.security import parse_object_id

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.route("")
@admin_bp.route("/")
@admin_required
def dashboard():
    stats = get_admin_dashboard_stats()
    return render_template("admin/dashboard.html", stats=stats)


# ── User Management ────────────────────────────────────────

@admin_bp.route("/users")
@admin_required
def users():
    search = request.args.get("search", "").strip()
    role = request.args.get("role", "").strip()
    status = request.args.get("status", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    pagination = list_users_admin(search=search, role=role, status=status, page=page)
    return render_template(
        "admin/users.html",
        users=pagination.items,
        pagination=pagination,
        search=search,
        role=role,
        status=status,
    )


@admin_bp.route("/users/<user_id>")
@admin_required
def user_details(user_id):
    if parse_object_id(user_id) is None:
        return render_template("404.html"), 404
    data = get_user_details_admin(user_id)
    if not data:
        return render_template("404.html"), 404
    return render_template("admin/user_details.html", **data)


@admin_bp.route("/users/<user_id>/suspend", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def suspend(user_id):
    if parse_object_id(user_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = suspend_user(user_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.user_details", user_id=user_id))


@admin_bp.route("/users/<user_id>/reactivate", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def reactivate(user_id):
    if parse_object_id(user_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = reactivate_user(user_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.user_details", user_id=user_id))


# ── Product Moderation ─────────────────────────────────────

@admin_bp.route("/products")
@admin_required
def products():
    search = request.args.get("search", "").strip()
    category = request.args.get("category", "").strip()
    product_type = request.args.get("product_type", "").strip()
    status = request.args.get("status", "").strip()
    seller_id = request.args.get("seller_id", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    pagination = list_products_admin(
        search=search,
        category=category,
        product_type=product_type,
        status=status,
        seller_id=seller_id,
        page=page,
    )
    return render_template(
        "admin/products.html",
        products=pagination.items,
        pagination=pagination,
        search=search,
        category=category,
        product_type=product_type,
        status=status,
        seller_id=seller_id,
    )


@admin_bp.route("/products/<product_id>/hide", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def product_hide(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = hide_product(product_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.products"))


@admin_bp.route("/products/<product_id>/unhide", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def product_unhide(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = unhide_product(product_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.products"))


# ── Review Moderation ──────────────────────────────────────

@admin_bp.route("/reviews")
@admin_required
def reviews():
    search = request.args.get("search", "").strip()
    rating = request.args.get("rating", "").strip()
    status = request.args.get("status", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    pagination = list_reviews_admin(
        search=search, rating=rating, status=status, page=page
    )
    return render_template(
        "admin/reviews.html",
        reviews=pagination.items,
        pagination=pagination,
        search=search,
        rating=rating,
        status=status,
    )


@admin_bp.route("/reviews/<review_id>/hide", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def review_hide(review_id):
    if parse_object_id(review_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = hide_review(review_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.reviews"))


@admin_bp.route("/reviews/<review_id>/unhide", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def review_unhide(review_id):
    if parse_object_id(review_id) is None:
        return render_template("404.html"), 404
    reason = request.form.get("reason", "").strip()
    ok, msg = unhide_review(review_id, g.current_user["_id"], reason)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("admin.reviews"))


# ── Report Management ──────────────────────────────────────

@admin_bp.route("/reports")
@admin_required
def reports():
    search = request.args.get("search", "").strip()
    target_type = request.args.get("target_type", "").strip()
    status = request.args.get("status", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    pagination = list_reports_admin(
        search=search, target_type=target_type, status=status, page=page
    )
    return render_template(
        "admin/reports.html",
        reports=pagination.items,
        pagination=pagination,
        search=search,
        target_type=target_type,
        status=status,
        report_targets=REPORT_TARGETS,
        report_statuses=ADMIN_REPORT_STATUSES,
    )


@admin_bp.route("/reports/<report_id>")
@admin_required
def report_details(report_id):
    if parse_object_id(report_id) is None:
        return render_template("404.html"), 404
    report = get_report_details_admin(report_id)
    if not report:
        return render_template("404.html"), 404
    return render_template(
        "admin/report_details.html",
        report=report,
        report_statuses=ADMIN_REPORT_STATUSES,
    )


@admin_bp.route("/reports/<report_id>/status", methods=["POST"])
@admin_required
@limiter.limit("30 per minute")
def report_status(report_id):
    if parse_object_id(report_id) is None:
        return render_template("404.html"), 404
    new_status = request.form.get("status", "").strip()
    admin_notes = request.form.get("admin_notes", "").strip()
    resolution = request.form.get("resolution", "").strip()

    ok, msg = update_report_status(
        report_id=report_id,
        admin_id=g.current_user["_id"],
        new_status=new_status,
        admin_notes=admin_notes,
        resolution=resolution,
    )
    flash(msg, "success" if ok else "error")
    if not ok and msg == "Invalid report status.":
        return redirect(url_for("admin.report_details", report_id=report_id)), 400
    return redirect(url_for("admin.report_details", report_id=report_id))


# ── Audit Logs ─────────────────────────────────────────────

@admin_bp.route("/audit-logs")
@admin_required
def audit_logs():
    action = request.args.get("action", "").strip()
    target_type = request.args.get("target_type", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    pagination = list_audit_logs(action=action, target_type=target_type, page=page)
    return render_template(
        "admin/audit_logs.html",
        logs=pagination.items,
        pagination=pagination,
        action=action,
        target_type=target_type,
    )
