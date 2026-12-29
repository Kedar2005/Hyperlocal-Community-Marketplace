"""Profile Blueprint: view and edit the authenticated user's profile."""

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.services.profile_service import get_profile_data, update_profile
from app.services.review_service import get_seller_rating_summary, list_seller_reviews
from app.utils.decorators import login_required
from app.utils.uploads import delete_image_file, save_image_upload
from app.utils.validators import validate_profile_input

profile_bp = Blueprint("profile", __name__)


@profile_bp.route("/profile")
@login_required
def view():
    data = get_profile_data(g.current_user["_id"])
    if not data:
        session.clear()
        return redirect(url_for("auth.login"))
    rating_summary = get_seller_rating_summary(g.current_user["_id"])
    recent_reviews = list_seller_reviews(g.current_user["_id"], limit=5)
    return render_template(
        "profile.html",
        user=data["user"],
        listing_count=data["listing_count"],
        fav_count=data["fav_count"],
        rating_summary=rating_summary,
        recent_reviews=recent_reviews,
    )


@profile_bp.route("/edit-profile", methods=["GET", "POST"])
@login_required
def edit():
    user = g.current_user
    if request.method == "POST":
        cleaned, errors = validate_profile_input(request.form)
        if errors:
            for err in errors:
                flash(err, "error")
            merged = dict(user)
            merged.update(cleaned)
            return render_template("edit_profile.html", user=merged), 400

        upload_folder = current_app.config["UPLOAD_FOLDER"]
        new_avatar, upload_err = save_image_upload(
            request.files.get("avatar"), upload_folder
        )
        if upload_err:
            flash(upload_err, "error")
            merged = dict(user)
            merged.update(cleaned)
            return render_template("edit_profile.html", user=merged), 400

        updated, old_avatar, err = update_profile(user["_id"], cleaned, new_avatar)
        if err:
            if new_avatar:
                delete_image_file(new_avatar, upload_folder)
            flash(err, "error")
            return render_template("edit_profile.html", user=user), 500

        if old_avatar and old_avatar != new_avatar:
            delete_image_file(old_avatar, upload_folder)

        # Keep signed session values in sync
        session["user_name"] = updated.get("full_name", "")
        session["domain"] = updated.get("domain", "")

        flash("Profile updated successfully.", "success")
        return redirect(url_for("profile.view"))

    return render_template("edit_profile.html", user=user)
