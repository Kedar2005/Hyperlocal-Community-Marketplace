"""Product Request & Mutual Completion Lifecycle Service (MongoDB 'requests').

Enforces strict state-machine transitions server-side:
- pending   -> accepted  (seller only; atomic product reservation / rental overlap check)
- pending   -> rejected  (seller only)
- pending   -> cancelled (buyer only)
- accepted  -> completed (ONLY after BOTH buyer and seller confirm mutually)
- Note: 'expired' status is reserved in constants/filters; automated expiry job is deferred.

Never introduces payment processing or trusts client-supplied user IDs / statuses.
Single-item inventory is enforced truthfully (existing products have no stock field).
"""

from datetime import datetime, timezone

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.constants import (
    COL_PRODUCTS,
    COL_REQUESTS,
    COL_USERS,
    DEFAULT_IMAGE_SENTINEL,
    PRODUCT_TYPE_TO_FINAL_STATUS,
    PRODUCT_TYPE_TO_REQUEST_TYPE,
)
from app.database import get_db
from app.services.notification_service import create_notification
from app.utils.pagination import Pagination
from app.utils.security import parse_object_id, utc_now

MAX_REQUEST_MSG_LEN = 1000
MAX_RESPONSE_LEN = 500


def _parse_iso_date(raw_value):
    """Parse YYYY-MM-DD into a UTC datetime at midnight. Returns (dt, error)."""
    text = (raw_value or "").strip()
    if not text:
        return None, "Date is required."
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return parsed, None
    except ValueError:
        return None, "Date must be in YYYY-MM-DD format."


def _date_to_utc(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _notify_request(database, recipient_id, sender_id, title, body, req_id, event_key):
    create_notification(
        recipient_id=recipient_id,
        sender_id=sender_id,
        notif_type="request",
        title=title,
        body=body,
        reference_type="request",
        reference_id=req_id,
        link=f"/requests/{req_id}",
        event_key=event_key,
        db=database,
    )


def _serialize_request(doc, users_map, products_map):
    prod = products_map.get(doc.get("product_id")) or {}
    buyer = users_map.get(doc.get("buyer_id")) or {}
    seller = users_map.get(doc.get("seller_id")) or {}
    images = prod.get("images") or []
    thumb = images[0] if images else DEFAULT_IMAGE_SENTINEL

    return {
        "_id": doc["_id"],
        "id": str(doc["_id"]),
        "product_id": str(doc["product_id"]) if doc.get("product_id") else "",
        "product_title": prod.get("title") or doc.get("product_title_snapshot") or "Listing",
        "product_price": float(prod.get("price", doc.get("product_price_snapshot", 0.0))),
        "product_type": prod.get("product_type") or doc.get("product_type_snapshot") or "Sell",
        "product_image": thumb,
        "product_status": prod.get("status") or "",
        "buyer_id": str(doc["buyer_id"]) if doc.get("buyer_id") else "",
        "buyer_name": buyer.get("full_name") or "Community Member",
        "seller_id": str(doc["seller_id"]) if doc.get("seller_id") else "",
        "seller_name": seller.get("full_name") or "Community Member",
        "request_type": doc.get("request_type", "purchase"),
        "status": doc.get("status", "pending"),
        "quantity": int(doc.get("quantity", 1)),
        "rental_start_date": doc.get("rental_start_date"),
        "rental_end_date": doc.get("rental_end_date"),
        "buyer_message": doc.get("buyer_message", ""),
        "seller_response": doc.get("seller_response", ""),
        "completion_status": doc.get("completion_status", "not_started"),
        "buyer_completed_at": doc.get("buyer_completed_at"),
        "seller_completed_at": doc.get("seller_completed_at"),
        "accepted_at": doc.get("accepted_at"),
        "rejected_at": doc.get("rejected_at"),
        "cancelled_at": doc.get("cancelled_at"),
        "completed_at": doc.get("completed_at"),
        "history": doc.get("history") or [],
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def _enrich_requests(docs, database):
    user_ids = set()
    prod_ids = set()
    for d in docs:
        if d.get("buyer_id"):
            user_ids.add(d["buyer_id"])
        if d.get("seller_id"):
            user_ids.add(d["seller_id"])
        if d.get("product_id"):
            prod_ids.add(d["product_id"])

    users_map = {}
    if user_ids:
        for u in database[COL_USERS].find(
            {"_id": {"$in": list(user_ids)}}, {"full_name": 1, "domain": 1}
        ):
            users_map[u["_id"]] = u

    products_map = {}
    if prod_ids:
        for p in database[COL_PRODUCTS].find(
            {"_id": {"$in": list(prod_ids)}},
            {"title": 1, "price": 1, "product_type": 1, "images": 1, "status": 1},
        ):
            products_map[p["_id"]] = p

    return [_serialize_request(d, users_map, products_map) for d in docs]


def _has_rental_overlap(database, product_oid, start_dt, end_dt, exclude_request_oid=None):
    """Return True if an accepted rental overlaps [start_dt, end_dt]."""
    query = {
        "product_id": product_oid,
        "request_type": "rental",
        "status": "accepted",
    }
    if exclude_request_oid is not None:
        query["_id"] = {"$ne": exclude_request_oid}

    s_new = _date_to_utc(start_dt)
    e_new = _date_to_utc(end_dt)
    for doc in database[COL_REQUESTS].find(query, {"rental_start_date": 1, "rental_end_date": 1}):
        s_ex = _date_to_utc(doc.get("rental_start_date"))
        e_ex = _date_to_utc(doc.get("rental_end_date"))
        if s_ex and e_ex and s_ex <= e_new and e_ex >= s_new:
            return True
    return False


def create_request(
    buyer_id,
    product_id,
    buyer_message="",
    raw_quantity="1",
    raw_start_date=None,
    raw_end_date=None,
    expected_type=None,
    db=None,
):
    """Validate and create a new product request (purchase / rental / donation)."""
    buyer_oid = parse_object_id(buyer_id)
    prod_oid = parse_object_id(product_id)
    if buyer_oid is None or prod_oid is None:
        return None, "Listing not found."

    database = db if db is not None else get_db()

    buyer = database[COL_USERS].find_one({"_id": buyer_oid}, {"is_active": 1, "full_name": 1})
    if not buyer or not buyer.get("is_active", True):
        return None, "Your account is inactive and cannot create requests."

    product = database[COL_PRODUCTS].find_one({"_id": prod_oid})
    if not product or product.get("is_hidden") or product.get("status") == "Removed":
        return None, "Listing not found."
    if product.get("status") != "Available":
        return None, "This listing is currently unavailable for new requests."

    seller_oid = product.get("owner_id")
    if not seller_oid:
        return None, "Seller account is unavailable."
    if seller_oid == buyer_oid:
        return None, "You cannot submit a request for your own listing."

    req_type = PRODUCT_TYPE_TO_REQUEST_TYPE.get(product.get("product_type"))
    if not req_type:
        return None, "Unsupported listing type."
    if expected_type and expected_type.strip().lower() != req_type:
        return None, "Request type does not match this listing."

    # Validate quantity truthfully (single-item schema has no stock field)
    qty_str = (str(raw_quantity).strip() if raw_quantity is not None else "1")
    if not qty_str:
        qty_str = "1"
    if not qty_str.isdigit():
        return None, "Quantity must be a positive whole number."
    quantity = int(qty_str)
    if quantity != 1:
        return None, "Only quantity 1 is available for this single-item listing."

    # Validate optional message
    msg_clean = (buyer_message or "").strip()
    if len(msg_clean) > MAX_REQUEST_MSG_LEN:
        return None, f"Message must be {MAX_REQUEST_MSG_LEN:,} characters or fewer."

    # Validate rental dates when applicable
    start_dt = end_dt = None
    if req_type == "rental":
        start_dt, s_err = _parse_iso_date(raw_start_date)
        if s_err:
            return None, f"Rental start date: {s_err}"
        end_dt, e_err = _parse_iso_date(raw_end_date)
        if e_err:
            return None, f"Rental end date: {e_err}"
        today = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        if start_dt < today:
            return None, "Rental start date cannot be in the past."
        if end_dt < start_dt:
            return None, "Rental end date must be on or after the start date."
        if _has_rental_overlap(database, prod_oid, start_dt, end_dt):
            return None, "Those rental dates overlap with an already accepted booking."

    # Prevent duplicate active request by same buyer for same product
    dup = database[COL_REQUESTS].find_one(
        {
            "product_id": prod_oid,
            "buyer_id": buyer_oid,
            "status": {"$in": ["pending", "accepted"]},
        },
        {"_id": 1},
    )
    if dup:
        return None, "You already have an active request for this listing."

    now = utc_now()
    req_doc = {
        "product_id": prod_oid,
        "buyer_id": buyer_oid,
        "seller_id": seller_oid,
        "product_title_snapshot": product.get("title", ""),
        "product_price_snapshot": float(product.get("price", 0.0)),
        "product_type_snapshot": product.get("product_type", "Sell"),
        "request_type": req_type,
        "status": "pending",
        "quantity": quantity,
        "rental_start_date": start_dt,
        "rental_end_date": end_dt,
        "buyer_message": msg_clean,
        "seller_response": "",
        "created_at": now,
        "updated_at": now,
        "accepted_at": None,
        "rejected_at": None,
        "cancelled_at": None,
        "buyer_completed_at": None,
        "seller_completed_at": None,
        "completed_at": None,
        "completion_status": "not_started",
        "history": [
            {"event": "created", "actor_id": buyer_oid, "note": req_type, "at": now}
        ],
    }

    try:
        res = database[COL_REQUESTS].insert_one(req_doc)
        req_doc["_id"] = res.inserted_id
        _notify_request(
            database,
            seller_oid,
            buyer_oid,
            f"New {req_type.title()} Request",
            f"You received a {req_type} request for '{product.get('title', 'your listing')}'.",
            res.inserted_id,
            f"req_new:{res.inserted_id}",
        )
        return _enrich_requests([req_doc], database)[0], None
    except PyMongoError:
        return None, "Could not submit your request right now. Please try again."


def get_active_request_for_buyer(buyer_id, product_id, db=None):
    """Return minimal dict for buyer_id's active (pending/accepted) request on product_id."""
    buyer_oid = parse_object_id(buyer_id)
    prod_oid = parse_object_id(product_id)
    if buyer_oid is None or prod_oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_REQUESTS].find_one(
        {
            "product_id": prod_oid,
            "buyer_id": buyer_oid,
            "status": {"$in": ["pending", "accepted"]},
        },
        {"_id": 1, "status": 1},
    )
    if not doc:
        return None
    return {"id": str(doc["_id"]), "status": doc.get("status", "pending")}


def get_request_for_user(request_id, user_id, db=None):
    """Fetch a request ONLY if user_id is the buyer or seller."""
    req_oid = parse_object_id(request_id)
    user_oid = parse_object_id(user_id)
    if req_oid is None or user_oid is None:
        return None, "NotFound"

    database = db if db is not None else get_db()
    doc = database[COL_REQUESTS].find_one({"_id": req_oid})
    if not doc:
        return None, "NotFound"
    if user_oid not in (doc.get("buyer_id"), doc.get("seller_id")):
        return None, "Forbidden"
    return _enrich_requests([doc], database)[0], None


def list_sent_requests(buyer_id, status="", page=1, per_page=20, db=None):
    return _list_requests_for_role("buyer_id", buyer_id, status, page, per_page, db)


def list_received_requests(seller_id, status="", page=1, per_page=20, db=None):
    return _list_requests_for_role("seller_id", seller_id, status, page, per_page, db)


def _list_requests_for_role(role_field, user_id, status, page, per_page, db):
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return Pagination([], 1, per_page, 0)
    database = db if db is not None else get_db()
    query = {role_field: user_oid}
    if status in ("pending", "accepted", "rejected", "cancelled", "completed", "expired"):
        query["status"] = status

    col = database[COL_REQUESTS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)
    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    return Pagination(_enrich_requests(docs, database), page_num, per_page, total)


def accept_request(request_id, seller_id, seller_response="", db=None):
    """Atomically accept a pending request (seller only) and reserve the product."""
    req_oid = parse_object_id(request_id)
    seller_oid = parse_object_id(seller_id)
    if req_oid is None or seller_oid is None:
        return False, "Request not found."

    response_clean = (seller_response or "").strip()[:MAX_RESPONSE_LEN]
    database = db if db is not None else get_db()
    req_doc = database[COL_REQUESTS].find_one({"_id": req_oid})
    if not req_doc:
        return False, "Request not found."
    if req_doc.get("seller_id") != seller_oid:
        return False, "Forbidden"
    if req_doc.get("status") != "pending":
        return False, f"Cannot accept a request with status '{req_doc.get('status')}'."

    prod_oid = req_doc["product_id"]
    now = utc_now()

    if req_doc.get("request_type") == "rental":
        if _has_rental_overlap(
            database,
            prod_oid,
            req_doc.get("rental_start_date"),
            req_doc.get("rental_end_date"),
            exclude_request_oid=req_oid,
        ):
            return False, "Another accepted rental overlaps these dates."

    # Atomic product reservation (prevents two competing single-item accepts!)
    prod_res = database[COL_PRODUCTS].update_one(
        {
            "_id": prod_oid,
            "owner_id": seller_oid,
            "status": "Available",
            "is_hidden": {"$ne": True},
        },
        {"$set": {"status": "Reserved", "updated_at": now}},
    )
    if prod_res.matched_count == 0:
        return False, "This listing is no longer available to accept."

    # Atomic request transition pending -> accepted (roll back product on race loss!)
    req_res = database[COL_REQUESTS].update_one(
        {"_id": req_oid, "seller_id": seller_oid, "status": "pending"},
        {
            "$set": {
                "status": "accepted",
                "seller_response": response_clean,
                "accepted_at": now,
                "updated_at": now,
            },
            "$push": {
                "history": {
                    "event": "accepted",
                    "actor_id": seller_oid,
                    "note": response_clean,
                    "at": now,
                }
            },
        },
    )
    if req_res.matched_count == 0:
        # Roll back product reservation safely
        database[COL_PRODUCTS].update_one(
            {"_id": prod_oid, "owner_id": seller_oid, "status": "Reserved"},
            {"$set": {"status": "Available", "updated_at": now}},
        )
        return False, "Request could not be accepted because its status already changed."

    _notify_request(
        database,
        req_doc["buyer_id"],
        seller_oid,
        "Request Accepted",
        f"Your {req_doc.get('request_type')} request was accepted by the seller.",
        req_oid,
        f"req_accept:{req_oid}",
    )
    return True, "Request accepted and listing reserved."


def reject_request(request_id, seller_id, seller_response="", db=None):
    """Seller rejects a pending request."""
    req_oid = parse_object_id(request_id)
    seller_oid = parse_object_id(seller_id)
    if req_oid is None or seller_oid is None:
        return False, "Request not found."

    response_clean = (seller_response or "").strip()[:MAX_RESPONSE_LEN]
    database = db if db is not None else get_db()
    req_doc = database[COL_REQUESTS].find_one({"_id": req_oid})
    if not req_doc:
        return False, "Request not found."
    if req_doc.get("seller_id") != seller_oid:
        return False, "Forbidden"
    if req_doc.get("status") != "pending":
        return False, f"Cannot reject a request with status '{req_doc.get('status')}'."

    now = utc_now()
    res = database[COL_REQUESTS].update_one(
        {"_id": req_oid, "seller_id": seller_oid, "status": "pending"},
        {
            "$set": {
                "status": "rejected",
                "seller_response": response_clean,
                "rejected_at": now,
                "updated_at": now,
            },
            "$push": {
                "history": {
                    "event": "rejected",
                    "actor_id": seller_oid,
                    "note": response_clean,
                    "at": now,
                }
            },
        },
    )
    if res.matched_count == 0:
        return False, "Request status has already changed."

    _notify_request(
        database,
        req_doc["buyer_id"],
        seller_oid,
        "Request Rejected",
        f"Your {req_doc.get('request_type')} request was declined by the seller.",
        req_oid,
        f"req_reject:{req_oid}",
    )
    return True, "Request rejected."


def cancel_request(request_id, buyer_id, db=None):
    """Buyer cancels their own pending request."""
    req_oid = parse_object_id(request_id)
    buyer_oid = parse_object_id(buyer_id)
    if req_oid is None or buyer_oid is None:
        return False, "Request not found."

    database = db if db is not None else get_db()
    req_doc = database[COL_REQUESTS].find_one({"_id": req_oid})
    if not req_doc:
        return False, "Request not found."
    if req_doc.get("buyer_id") != buyer_oid:
        return False, "Forbidden"
    if req_doc.get("status") != "pending":
        return False, "Only pending requests can be cancelled."

    now = utc_now()
    res = database[COL_REQUESTS].update_one(
        {"_id": req_oid, "buyer_id": buyer_oid, "status": "pending"},
        {
            "$set": {
                "status": "cancelled",
                "cancelled_at": now,
                "updated_at": now,
            },
            "$push": {
                "history": {
                    "event": "cancelled",
                    "actor_id": buyer_oid,
                    "note": "",
                    "at": now,
                }
            },
        },
    )
    if res.matched_count == 0:
        return False, "Request status has already changed."

    _notify_request(
        database,
        req_doc["seller_id"],
        buyer_oid,
        "Request Cancelled",
        f"The buyer cancelled their {req_doc.get('request_type')} request.",
        req_oid,
        f"req_cancel:{req_oid}",
    )
    return True, "Request cancelled."


def confirm_completion(request_id, user_id, db=None):
    """Record mutual completion confirmation from buyer or seller.

    Marks status='completed' ONLY after BOTH parties confirm.
    """
    req_oid = parse_object_id(request_id)
    user_oid = parse_object_id(user_id)
    if req_oid is None or user_oid is None:
        return False, "Request not found."

    database = db if db is not None else get_db()
    req_doc = database[COL_REQUESTS].find_one({"_id": req_oid})
    if not req_doc:
        return False, "Request not found."

    is_buyer = user_oid == req_doc.get("buyer_id")
    is_seller = user_oid == req_doc.get("seller_id")
    if not (is_buyer or is_seller):
        return False, "Forbidden"
    if req_doc.get("status") != "accepted":
        return False, "Only accepted requests can be confirmed as completed."

    field = "buyer_completed_at" if is_buyer else "seller_completed_at"
    if req_doc.get(field) is not None:
        return False, "You have already confirmed completion for this request."

    now = utc_now()
    other_field = "seller_completed_at" if is_buyer else "buyer_completed_at"
    other_user = req_doc["seller_id"] if is_buyer else req_doc["buyer_id"]
    both_done = req_doc.get(other_field) is not None

    updates = {
        field: now,
        "updated_at": now,
    }
    if both_done:
        updates["status"] = "completed"
        updates["completed_at"] = now
        updates["completion_status"] = "completed"
    else:
        updates["completion_status"] = "awaiting_seller" if is_buyer else "awaiting_buyer"

    event_name = "buyer_confirmed_completion" if is_buyer else "seller_confirmed_completion"
    history_items = [{"event": event_name, "actor_id": user_oid, "note": "", "at": now}]
    if both_done:
        history_items.append({"event": "completed", "actor_id": user_oid, "note": "mutual confirmation", "at": now})

    res = database[COL_REQUESTS].update_one(
        {"_id": req_oid, "status": "accepted", field: None},
        {"$set": updates, "$push": {"history": {"$each": history_items}}},
    )
    if res.matched_count == 0:
        return False, "Confirmation could not be recorded (status may have changed)."

    if both_done:
        final_prod_status = PRODUCT_TYPE_TO_FINAL_STATUS.get(
            req_doc.get("product_type_snapshot", "Sell"), "Sold"
        )
        database[COL_PRODUCTS].update_one(
            {"_id": req_doc["product_id"]},
            {"$set": {"status": final_prod_status, "updated_at": now}},
        )
        for uid in (req_doc["buyer_id"], req_doc["seller_id"]):
            _notify_request(
                database,
                uid,
                user_oid,
                "Request Completed",
                "Both parties confirmed completion. You may now leave a request-linked review.",
                req_oid,
                f"req_done:{req_oid}:{uid}",
            )
        return True, "Both parties confirmed! Request is now marked completed."

    role_label = "buyer" if is_buyer else "seller"
    _notify_request(
        database,
        other_user,
        user_oid,
        "Completion Confirmation Received",
        f"The {role_label} confirmed completion. Please confirm on your end to close this request.",
        req_oid,
        f"req_conf:{req_oid}:{role_label}",
    )
    return True, "Your completion confirmation was recorded. Waiting for the other party."


def get_user_request_summary(user_id, db=None):
    """Return real status counts for sent & received requests."""
    oid = parse_object_id(user_id)
    summary = {
        "pending": 0,
        "accepted": 0,
        "rejected": 0,
        "cancelled": 0,
        "completed": 0,
        "expired": 0,
        "sent_count": 0,
        "received_count": 0,
    }
    if oid is None:
        return summary

    database = db if db is not None else get_db()
    col = database[COL_REQUESTS]
    summary["sent_count"] = col.count_documents({"buyer_id": oid})
    summary["received_count"] = col.count_documents({"seller_id": oid})

    for row in col.aggregate(
        [
            {"$match": {"$or": [{"buyer_id": oid}, {"seller_id": oid}]}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ]
    ):
        st = row.get("_id")
        if st in summary:
            summary[st] = int(row.get("count", 0))
    return summary
