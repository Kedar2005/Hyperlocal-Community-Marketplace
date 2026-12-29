"""Favorites Blueprint: save/remove and view bookmarked products."""

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from app.services.favorite_service import list_user_favorites, toggle_favorite
from app.utils.decorators import login_required
from app.utils.security import parse_object_id, sanitize_next_url

favorites_bp = Blueprint("favorites", __name__)


@favorites_bp.route("/favorite/<product_id>", methods=["POST"])
@login_required
def toggle(product_id):
    next_target = sanitize_next_url(request.form.get("next")) or url_for(
        "products.list_view"
    )
    if parse_object_id(product_id) is None:
        flash("Listing not found.", "error")
        return redirect(next_target)

    action, msg = toggle_favorite(g.current_user["_id"], product_id)
    if action in ("added", "removed"):
        flash(msg, "success")
    else:
        flash(msg, "warn" if "own listing" in msg else "error")

    return redirect(next_target)


@favorites_bp.route("/favorites")
@login_required
def list_view():
    fav_products = list_user_favorites(g.current_user["_id"])
    fav_ids = {p["id"] for p in fav_products}
    return render_template(
        "favorites.html",
        products=fav_products,
        fav_ids=fav_ids,
    )
