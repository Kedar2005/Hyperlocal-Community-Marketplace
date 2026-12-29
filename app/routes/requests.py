"""Product Requests Blueprint: create, sent, received, details, state transitions."""

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from app.constants import REQUEST_STATUSES
from app.extensions import limiter
from app.services.request_service import (
    accept_request,
    cancel_request,
    confirm_completion,
    create_request,
    get_request_for_user,
    list_received_requests,
    list_sent_requests,
    reject_request,
)
from app.utils.decorators import login_required
from app.utils.security import parse_object_id

requests_bp = Blueprint("requests", __name__, url_prefix="/requests")


@requests_bp.route("/create/<product_id>", methods=["POST"])
@login_required
@limiter.limit("20 per minute")
def create(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    req_doc, err = create_request(
        buyer_id=g.current_user["_id"],
        product_id=product_id,
        buyer_message=request.form.get("message", ""),
        raw_quantity=request.form.get("quantity", "1"),
        raw_start_date=request.form.get("rental_start_date"),
        raw_end_date=request.form.get("rental_end_date"),
        expected_type=request.form.get("request_type"),
    )
    if err:
        flash(err, "warn" if "already have" in err or "own listing" in err else "error")
        return redirect(url_for("products.details", product_id=product_id))

    flash("Your request has been sent to the seller!", "success")
    return redirect(url_for("requests.details", request_id=req_doc["id"]))


@requests_bp.route("/sent")
@login_required
def sent():
    status = request.args.get("status", "").strip().lower()
    if status not in REQUEST_STATUSES:
        status = ""
    page = request.args.get("page", 1, type=int) or 1
    pagination = list_sent_requests(g.current_user["_id"], status=status, page=page)
    return render_template(
        "requests/sent.html",
        requests_list=pagination.items,
        pagination=pagination,
        status=status,
        request_statuses=REQUEST_STATUSES,
    )


@requests_bp.route("/received")
@login_required
def received():
    status = request.args.get("status", "").strip().lower()
    if status not in REQUEST_STATUSES:
        status = ""
    page = request.args.get("page", 1, type=int) or 1
    pagination = list_received_requests(g.current_user["_id"], status=status, page=page)
    return render_template(
        "requests/received.html",
        requests_list=pagination.items,
        pagination=pagination,
        status=status,
        request_statuses=REQUEST_STATUSES,
    )


@requests_bp.route("/<request_id>")
@login_required
def details(request_id):
    if parse_object_id(request_id) is None:
        return render_template("404.html"), 404
    req_item, err = get_request_for_user(request_id, g.current_user["_id"])
    if err == "Forbidden":
        return render_template("403.html"), 403
    if err == "NotFound" or not req_item:
        return render_template("404.html"), 404

    uid = str(g.current_user["_id"])
    is_buyer = uid == req_item["buyer_id"]
    is_seller = uid == req_item["seller_id"]

    # Check if buyer already submitted a review tied to this completed request
    has_reviewed = False
    if req_item["status"] == "completed" and is_buyer:
        from app.constants import COL_REVIEWS
        from app.database import get_db
        db = get_db()
        has_reviewed = (
            db[COL_REVIEWS].find_one(
                {
                    "reviewer_id": g.current_user["_id"],
                    "seller_id": parse_object_id(req_item["seller_id"]),
                    "request_id": req_item["_id"],
                },
                {"_id": 1},
            )
            is not None
        )

    return render_template(
        "requests/details.html",
        req=req_item,
        is_buyer=is_buyer,
        is_seller=is_seller,
        has_reviewed=has_reviewed,
    )


@requests_bp.route("/<request_id>/accept", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def accept(request_id):
    if parse_object_id(request_id) is None:
        return render_template("404.html"), 404
    ok, msg = accept_request(
        request_id, g.current_user["_id"], request.form.get("seller_response", "")
    )
    if msg == "Forbidden":
        return render_template("403.html"), 403
    if msg == "Request not found.":
        return render_template("404.html"), 404
    flash(msg, "success" if ok else "error")
    return redirect(url_for("requests.details", request_id=request_id))


@requests_bp.route("/<request_id>/reject", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def reject(request_id):
    if parse_object_id(request_id) is None:
        return render_template("404.html"), 404
    ok, msg = reject_request(
        request_id, g.current_user["_id"], request.form.get("seller_response", "")
    )
    if msg == "Forbidden":
        return render_template("403.html"), 403
    if msg == "Request not found.":
        return render_template("404.html"), 404
    flash(msg, "success" if ok else "error")
    return redirect(url_for("requests.details", request_id=request_id))


@requests_bp.route("/<request_id>/cancel", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def cancel(request_id):
    if parse_object_id(request_id) is None:
        return render_template("404.html"), 404
    ok, msg = cancel_request(request_id, g.current_user["_id"])
    if msg == "Forbidden":
        return render_template("403.html"), 403
    if msg == "Request not found.":
        return render_template("404.html"), 404
    flash(msg, "success" if ok else "error")
    return redirect(url_for("requests.details", request_id=request_id))


@requests_bp.route("/<request_id>/confirm-completion", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def confirm(request_id):
    if parse_object_id(request_id) is None:
        return render_template("404.html"), 404
    ok, msg = confirm_completion(request_id, g.current_user["_id"])
    if msg == "Forbidden":
        return render_template("403.html"), 403
    if msg == "Request not found.":
        return render_template("404.html"), 404
    flash(msg, "success" if ok else "warn")
    return redirect(url_for("requests.details", request_id=request_id))


@requests_bp.route("/api")
@login_required
def api_list():
    direction = request.args.get("direction", "sent").strip().lower()
    status = request.args.get("status", "").strip().lower()
    page = request.args.get("page", 1, type=int) or 1
    if direction == "received":
        pg = list_received_requests(g.current_user["_id"], status=status, page=page)
    else:
        pg = list_sent_requests(g.current_user["_id"], status=status, page=page)
    items = [
        {
            "id": r["id"],
            "product_title": r["product_title"],
            "request_type": r["request_type"],
            "status": r["status"],
            "completion_status": r["completion_status"],
            "buyer_name": r["buyer_name"],
            "seller_name": r["seller_name"],
        }
        for r in pg.items
    ]
    return jsonify({"requests": items, "total": pg.total, "page": pg.page, "pages": pg.pages})
