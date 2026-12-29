"""Reviews & Ratings Blueprint: seller profiles, submit, edit, delete, report."""

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from app.constants import REPORT_REASONS
from app.services.product_service import list_user_products
from app.services.review_service import (
    create_review,
    delete_review,
    get_public_seller_profile,
    get_review_by_id,
    get_seller_rating_summary,
    get_user_review_for_seller,
    list_seller_reviews,
    report_review,
    update_review,
    validate_report_input,
    validate_review_input,
)
from app.utils.decorators import login_required
from app.utils.security import parse_object_id, sanitize_next_url

reviews_bp = Blueprint("reviews", __name__)


@reviews_bp.route("/seller/<seller_id>")
def seller_profile(seller_id):
    if parse_object_id(seller_id) is None:
        return render_template("404.html"), 404

    seller = get_public_seller_profile(seller_id)
    if not seller:
        return render_template("404.html"), 404

    rating_summary = get_seller_rating_summary(seller_id)
    reviews = list_seller_reviews(seller_id)
    listings = [
        p for p in list_user_products(seller_id) if p.get("status") != "Removed"
    ]

    user_review = None
    if g.get("current_user") is not None:
        user_review = get_user_review_for_seller(g.current_user["_id"], seller_id)

    return render_template(
        "seller_profile.html",
        seller=seller,
        rating_summary=rating_summary,
        reviews=reviews,
        listings=listings,
        user_review=user_review,
        report_reasons=REPORT_REASONS,
    )


@reviews_bp.route("/seller/<seller_id>/reviews", methods=["POST"])
@login_required
def submit(seller_id):
    fallback = url_for("reviews.seller_profile", seller_id=seller_id)
    next_target = sanitize_next_url(request.form.get("next")) or fallback

    if parse_object_id(seller_id) is None:
        return render_template("404.html"), 404

    rating, comment, errors = validate_review_input(request.form)
    if errors:
        for err in errors:
            flash(err, "error")
        return redirect(next_target)

    product_id = (request.form.get("product_id") or "").strip() or None
    request_id = (request.form.get("request_id") or "").strip() or None
    _, err = create_review(
        reviewer_id=g.current_user["_id"],
        seller_id=seller_id,
        rating=rating,
        comment=comment,
        product_id=product_id,
        request_id=request_id,
    )
    if err:
        flash(err, "warn" if "already reviewed" in err or "own account" in err else "error")
    else:
        flash("Your review has been submitted. Thank you!", "success")

    return redirect(next_target)


@reviews_bp.route("/reviews/<review_id>/edit", methods=["GET", "POST"])
@login_required
def edit(review_id):
    if parse_object_id(review_id) is None:
        return render_template("404.html"), 404

    review = get_review_by_id(review_id)
    if not review:
        return render_template("404.html"), 404

    if review["reviewer_id"] != str(g.current_user["_id"]):
        return render_template("403.html"), 403

    seller = get_public_seller_profile(review["seller_id"])

    if request.method == "POST":
        rating, comment, errors = validate_review_input(request.form)
        if errors:
            for err in errors:
                flash(err, "error")
            merged = dict(review)
            merged["rating"] = rating if rating is not None else review["rating"]
            merged["comment"] = request.form.get("comment", review["comment"])
            return render_template("edit_review.html", review=merged, seller=seller), 400

        updated, err = update_review(
            review_id=review_id,
            reviewer_id=g.current_user["_id"],
            rating=rating,
            comment=comment,
        )
        if err == "Forbidden":
            return render_template("403.html"), 403
        if err == "Review not found.":
            return render_template("404.html"), 404
        if err:
            flash(err, "error")
            return render_template("edit_review.html", review=review, seller=seller), 500

        flash("Your review has been updated.", "success")
        return redirect(
            url_for("reviews.seller_profile", seller_id=updated["seller_id"])
        )

    return render_template("edit_review.html", review=review, seller=seller)


@reviews_bp.route("/reviews/<review_id>/delete", methods=["POST"])
@login_required
def delete(review_id):
    if parse_object_id(review_id) is None:
        return render_template("404.html"), 404

    ok, seller_id, err = delete_review(review_id, g.current_user["_id"])
    if err == "Forbidden":
        return render_template("403.html"), 403
    if err == "Review not found.":
        return render_template("404.html"), 404
    if not ok:
        flash(err or "Could not delete review.", "error")
        return redirect(url_for("dashboard.index"))

    flash("Your review has been deleted.", "success")
    next_target = sanitize_next_url(request.form.get("next"))
    if next_target:
        return redirect(next_target)
    return redirect(url_for("reviews.seller_profile", seller_id=seller_id))


@reviews_bp.route("/reviews/<review_id>/report", methods=["POST"])
@login_required
def report(review_id):
    if parse_object_id(review_id) is None:
        return render_template("404.html"), 404

    review = get_review_by_id(review_id)
    if not review:
        return render_template("404.html"), 404

    fallback = url_for("reviews.seller_profile", seller_id=review["seller_id"])
    next_target = sanitize_next_url(request.form.get("next")) or fallback

    reason, details, errors = validate_report_input(request.form)
    if errors:
        for err in errors:
            flash(err, "error")
        return redirect(next_target)

    ok, msg = report_review(
        review_id=review_id,
        reporter_id=g.current_user["_id"],
        reason=reason,
        details=details,
    )
    flash(msg, "success" if ok else "warn")
    return redirect(next_target)
