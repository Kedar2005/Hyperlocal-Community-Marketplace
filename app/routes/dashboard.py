"""Dashboard Blueprint: real MongoDB statistics and recent user listings."""

from flask import Blueprint, g, render_template

from app.services.dashboard_service import get_dashboard_summary
from app.utils.decorators import login_required

dashboard_bp = Blueprint("dashboard", __name__)


@dashboard_bp.route("/dashboard")
@login_required
def index():
    user = g.current_user
    summary = get_dashboard_summary(user["_id"])
    return render_template(
        "dashboard.html",
        user=user,
        name=user.get("full_name", ""),
        domain=user.get("domain", ""),
        total=summary["total"],
        available_count=summary["available_count"],
        unavailable_count=summary["unavailable_count"],
        sell_count=summary["sell_count"],
        rent_count=summary["rent_count"],
        donate_count=summary["donate_count"],
        fav_count=summary["fav_count"],
        recent_listings=summary["recent_listings"],
        request_summary=summary["request_summary"],
        recent_sent_requests=summary["recent_sent_requests"],
        recent_received_requests=summary["recent_received_requests"],
    )
