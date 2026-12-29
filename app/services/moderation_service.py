"""Content moderation service: products, reviews, and reports management.

Preserves original records, uploaded images, review text, and ratings.
Every moderation change creates an entry in 'admin_logs' and updates
relevant seller rating statistics or notifications safely.
"""

import re

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.constants import (
    ADMIN_REPORT_STATUSES,
    CATEGORIES,
    COL_PRODUCTS,
    COL_REPORTS,
    COL_REVIEWS,
    COL_USERS,
    PRODUCT_TYPES,
    REPORT_TARGETS,
)
from app.database import get_db
from app.services.admin_service import _notify_user
from app.services.audit_service import log_admin_action
from app.services.product_service import enrich_products
from app.services.review_service import recalculate_seller_rating
from app.utils.pagination import Pagination
from app.utils.security import parse_object_id, utc_now

# Backward-compatible status filter mapping (supports Phase 7 'Open' + Phase 10 'pending')
_REPORT_STATUS_QUERY_MAP = {
    "pending": ["pending", "Open"],
    "under_review": ["under_review", "Reviewed"],
    "resolved": ["resolved", "Resolved"],
    "dismissed": ["dismissed", "Dismissed"],
}


def normalize_report_status(raw_status):
    st = (raw_status or "").strip()
    if st in ("Open", "pending"):
        return "pending"
    if st in ("Reviewed", "under_review"):
        return "under_review"
    if st in ("Resolved", "resolved"):
        return "resolved"
    if st in ("Dismissed", "dismissed"):
        return "dismissed"
    return st.lower()


# ── Product Moderation ─────────────────────────────────────

def list_products_admin(
    search="", category="", product_type="", status="", seller_id="", page=1, per_page=20, db=None
):
    database = db if db is not None else get_db()
    query = {}

    q = (search or "").strip()
    if q:
        query["title"] = {"$regex": re.escape(q), "$options": "i"}
    if category in CATEGORIES:
        query["category"] = category
    if product_type in PRODUCT_TYPES:
        query["product_type"] = product_type

    if status == "hidden":
        query["$or"] = [{"is_hidden": True}, {"status": "Removed"}]
    elif status:
        query["status"] = status

    if seller_id:
        soid = parse_object_id(seller_id)
        if soid is not None:
            query["owner_id"] = soid

    col = database[COL_PRODUCTS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    items = enrich_products(docs, database)
    for item, raw in zip(items, docs):
        item["is_hidden"] = bool(raw.get("is_hidden", False)) or raw.get("status") == "Removed"
        item["moderation_reason"] = raw.get("moderation_reason", "")
        item["moderation_history"] = raw.get("moderation_history") or []
    return Pagination(items, page_num, per_page, total)


def hide_product(product_id, admin_id, reason, db=None):
    prod_oid = parse_object_id(product_id)
    admin_oid = parse_object_id(admin_id)
    if prod_oid is None or admin_oid is None:
        return False, "Product not found."

    reason_clean = (reason or "").strip()
    if not reason_clean:
        return False, "A moderation reason is required."
    if len(reason_clean) > 500:
        return False, "Reason must be 500 characters or fewer."

    database = db if db is not None else get_db()
    prod = database[COL_PRODUCTS].find_one({"_id": prod_oid})
    if not prod:
        return False, "Product not found."
    if prod.get("is_hidden") or prod.get("status") == "Removed":
        return False, "This listing is already hidden."

    now = utc_now()
    prev_status = prod.get("status") or "Available"
    entry = {"action": "hidden", "reason": reason_clean, "admin_id": admin_oid, "at": now}
    try:
        database[COL_PRODUCTS].update_one(
            {"_id": prod_oid},
            {
                "$set": {
                    "is_hidden": True,
                    "previous_status": prev_status,
                    "status": "Removed",
                    "moderation_reason": reason_clean,
                    "moderated_by": admin_oid,
                    "moderated_at": now,
                    "updated_at": now,
                },
                "$push": {"moderation_history": entry},
            },
        )
        log_admin_action(
            admin_id=admin_oid,
            action="product_hidden",
            target_type="product",
            target_id=prod_oid,
            reason=reason_clean,
            metadata={"previous_status": prev_status},
            db=database,
        )
        if prod.get("owner_id"):
            _notify_user(
                database,
                prod["owner_id"],
                "product",
                "Listing Hidden by Moderation",
                f"Your listing '{prod.get('title', '')}' was hidden. Reason: {reason_clean}",
                link="/my-products",
            )
        return True, "Listing has been hidden from public discovery."
    except PyMongoError:
        return False, "Could not hide listing right now. Please try again."


def unhide_product(product_id, admin_id, reason="", db=None):
    prod_oid = parse_object_id(product_id)
    admin_oid = parse_object_id(admin_id)
    if prod_oid is None or admin_oid is None:
        return False, "Product not found."

    reason_clean = (reason or "Restored by administrator.").strip()[:500]
    database = db if db is not None else get_db()
    prod = database[COL_PRODUCTS].find_one({"_id": prod_oid})
    if not prod:
        return False, "Product not found."
    if not (prod.get("is_hidden") or prod.get("status") == "Removed"):
        return False, "This listing is already visible."

    restore_status = prod.get("previous_status") or "Available"
    if restore_status == "Removed":
        restore_status = "Available"

    now = utc_now()
    entry = {"action": "restored", "reason": reason_clean, "admin_id": admin_oid, "at": now}
    try:
        database[COL_PRODUCTS].update_one(
            {"_id": prod_oid},
            {
                "$set": {
                    "is_hidden": False,
                    "status": restore_status,
                    "moderation_reason": "",
                    "moderated_by": admin_oid,
                    "moderated_at": now,
                    "updated_at": now,
                },
                "$push": {"moderation_history": entry},
            },
        )
        log_admin_action(
            admin_id=admin_oid,
            action="product_unhidden",
            target_type="product",
            target_id=prod_oid,
            reason=reason_clean,
            metadata={"restored_status": restore_status},
            db=database,
        )
        if prod.get("owner_id"):
            _notify_user(
                database,
                prod["owner_id"],
                "product",
                "Listing Restored",
                f"Your listing '{prod.get('title', '')}' is visible again.",
                link=f"/product/{prod_oid}",
            )
        return True, "Listing has been restored."
    except PyMongoError:
        return False, "Could not restore listing right now. Please try again."


# ── Review Moderation ──────────────────────────────────────

def list_reviews_admin(search="", rating="", status="", page=1, per_page=20, db=None):
    database = db if db is not None else get_db()
    query = {}

    q = (search or "").strip()
    if q:
        query["comment"] = {"$regex": re.escape(q), "$options": "i"}

    if rating and str(rating).isdigit():
        r_int = int(rating)
        if 1 <= r_int <= 5:
            query["rating"] = r_int

    if status == "hidden":
        query["is_hidden"] = True
    elif status == "active":
        query["is_hidden"] = False

    col = database[COL_REVIEWS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    user_ids = set()
    prod_ids = set()
    rev_ids = [d["_id"] for d in docs]
    for d in docs:
        if d.get("reviewer_id"):
            user_ids.add(d["reviewer_id"])
        if d.get("seller_id"):
            user_ids.add(d["seller_id"])
        if d.get("product_id"):
            prod_ids.add(d["product_id"])

    users_map = {}
    if user_ids:
        for u in database[COL_USERS].find({"_id": {"$in": list(user_ids)}}, {"full_name": 1}):
            users_map[u["_id"]] = u.get("full_name") or "User"

    prods_map = {}
    if prod_ids:
        for p in database[COL_PRODUCTS].find({"_id": {"$in": list(prod_ids)}}, {"title": 1}):
            prods_map[p["_id"]] = p.get("title") or "Listing"

    report_counts = {}
    if rev_ids:
        for row in database[COL_REPORTS].aggregate(
            [
                {"$match": {"target_type": "review", "target_id": {"$in": rev_ids}}},
                {"$group": {"_id": "$target_id", "count": {"$sum": 1}}},
            ]
        ):
            report_counts[row["_id"]] = int(row.get("count", 0))

    items = []
    for d in docs:
        items.append(
            {
                "id": str(d["_id"]),
                "reviewer_id": str(d.get("reviewer_id") or ""),
                "reviewer_name": users_map.get(d.get("reviewer_id"), "User"),
                "seller_id": str(d.get("seller_id") or ""),
                "seller_name": users_map.get(d.get("seller_id"), "User"),
                "product_id": str(d.get("product_id") or ""),
                "product_title": prods_map.get(d.get("product_id"), ""),
                "rating": int(d.get("rating", 0)),
                "comment": d.get("comment", ""),
                "is_hidden": bool(d.get("is_hidden", False)),
                "is_verified_transaction": bool(d.get("is_verified_transaction", False)),
                "moderation_reason": d.get("moderation_reason", ""),
                "report_count": report_counts.get(d["_id"], 0),
                "created_at": d.get("created_at"),
            }
        )
    return Pagination(items, page_num, per_page, total)


def hide_review(review_id, admin_id, reason, db=None):
    rev_oid = parse_object_id(review_id)
    admin_oid = parse_object_id(admin_id)
    if rev_oid is None or admin_oid is None:
        return False, "Review not found."

    reason_clean = (reason or "").strip()
    if not reason_clean:
        return False, "A moderation reason is required."
    if len(reason_clean) > 500:
        return False, "Reason must be 500 characters or fewer."

    database = db if db is not None else get_db()
    rev = database[COL_REVIEWS].find_one({"_id": rev_oid})
    if not rev:
        return False, "Review not found."
    if rev.get("is_hidden"):
        return False, "This review is already hidden."

    now = utc_now()
    entry = {"action": "hidden", "reason": reason_clean, "admin_id": admin_oid, "at": now}
    try:
        # Preserve original comment text & rating untouched
        database[COL_REVIEWS].update_one(
            {"_id": rev_oid},
            {
                "$set": {
                    "is_hidden": True,
                    "status": "hidden",
                    "moderation_reason": reason_clean,
                    "moderated_by": admin_oid,
                    "moderated_at": now,
                    "updated_at": now,
                },
                "$push": {"moderation_history": entry},
            },
        )
        recalculate_seller_rating(rev["seller_id"], db=database)
        log_admin_action(
            admin_id=admin_oid,
            action="review_hidden",
            target_type="review",
            target_id=rev_oid,
            reason=reason_clean,
            db=database,
        )
        return True, "Review hidden and seller rating recalculated."
    except PyMongoError:
        return False, "Could not hide review right now. Please try again."


def unhide_review(review_id, admin_id, reason="", db=None):
    rev_oid = parse_object_id(review_id)
    admin_oid = parse_object_id(admin_id)
    if rev_oid is None or admin_oid is None:
        return False, "Review not found."

    reason_clean = (reason or "Restored by administrator.").strip()[:500]
    database = db if db is not None else get_db()
    rev = database[COL_REVIEWS].find_one({"_id": rev_oid})
    if not rev:
        return False, "Review not found."
    if not rev.get("is_hidden"):
        return False, "This review is already visible."

    now = utc_now()
    entry = {"action": "restored", "reason": reason_clean, "admin_id": admin_oid, "at": now}
    try:
        database[COL_REVIEWS].update_one(
            {"_id": rev_oid},
            {
                "$set": {
                    "is_hidden": False,
                    "status": "active",
                    "moderation_reason": "",
                    "moderated_by": admin_oid,
                    "moderated_at": now,
                    "updated_at": now,
                },
                "$push": {"moderation_history": entry},
            },
        )
        recalculate_seller_rating(rev["seller_id"], db=database)
        log_admin_action(
            admin_id=admin_oid,
            action="review_restored",
            target_type="review",
            target_id=rev_oid,
            reason=reason_clean,
            db=database,
        )
        return True, "Review restored and seller rating recalculated."
    except PyMongoError:
        return False, "Could not restore review right now. Please try again."


# ── Report Management ──────────────────────────────────────

def list_reports_admin(search="", target_type="", status="", page=1, per_page=20, db=None):
    database = db if db is not None else get_db()
    query = {}

    q = (search or "").strip()
    if q:
        regex = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [{"reason": regex}, {"details": regex}, {"description": regex}]

    if target_type in REPORT_TARGETS:
        query["target_type"] = target_type

    if status in _REPORT_STATUS_QUERY_MAP:
        query["status"] = {"$in": _REPORT_STATUS_QUERY_MAP[status]}

    col = database[COL_REPORTS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    reporter_ids = list({d.get("reporter_id") for d in docs if d.get("reporter_id")})
    reporters = {}
    if reporter_ids:
        for u in database[COL_USERS].find({"_id": {"$in": reporter_ids}}, {"full_name": 1}):
            reporters[u["_id"]] = u.get("full_name") or "User"

    items = []
    for d in docs:
        items.append(
            {
                "id": str(d["_id"]),
                "reporter_name": reporters.get(d.get("reporter_id"), "User"),
                "target_type": d.get("target_type", ""),
                "target_id": str(d.get("target_id") or ""),
                "reason": d.get("reason", ""),
                "description": d.get("description") or d.get("details") or "",
                "status": normalize_report_status(d.get("status")),
                "resolution": d.get("resolution", ""),
                "created_at": d.get("created_at"),
                "updated_at": d.get("updated_at"),
            }
        )
    return Pagination(items, page_num, per_page, total)


def get_report_details_admin(report_id, db=None):
    rep_oid = parse_object_id(report_id)
    if rep_oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_REPORTS].find_one({"_id": rep_oid})
    if not doc:
        return None

    reporter = database[COL_USERS].find_one(
        {"_id": doc.get("reporter_id")}, {"full_name": 1, "domain": 1}
    )
    target_info = None
    tid = doc.get("target_id")
    ttype = doc.get("target_type")
    if tid:
        if ttype == "product":
            target_info = database[COL_PRODUCTS].find_one({"_id": tid})
        elif ttype == "review":
            target_info = database[COL_REVIEWS].find_one({"_id": tid})
        elif ttype == "user":
            target_info = database[COL_USERS].find_one({"_id": tid}, {"password_hash": 0})

    return {
        "id": str(doc["_id"]),
        "reporter_id": str(doc.get("reporter_id") or ""),
        "reporter_name": (reporter.get("full_name") if reporter else "User"),
        "target_type": ttype or "",
        "target_id": str(tid or ""),
        "target_info": target_info,
        "reason": doc.get("reason", ""),
        "description": doc.get("description") or doc.get("details") or "",
        "status": normalize_report_status(doc.get("status")),
        "admin_notes": doc.get("admin_notes") or doc.get("admin_note") or "",
        "resolution": doc.get("resolution", ""),
        "status_history": doc.get("status_history") or [],
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
        "resolved_at": doc.get("resolved_at"),
    }


def update_report_status(report_id, admin_id, new_status, admin_notes="", resolution="", db=None):
    rep_oid = parse_object_id(report_id)
    admin_oid = parse_object_id(admin_id)
    if rep_oid is None or admin_oid is None:
        return False, "Report not found."

    if new_status not in ADMIN_REPORT_STATUSES:
        return False, "Invalid report status."

    database = db if db is not None else get_db()
    rep = database[COL_REPORTS].find_one({"_id": rep_oid})
    if not rep:
        return False, "Report not found."

    now = utc_now()
    notes_clean = (admin_notes or "").strip()[:1000]
    res_clean = (resolution or "").strip()[:500]
    old_status = normalize_report_status(rep.get("status"))

    updates = {
        "status": new_status,
        "assigned_admin_id": admin_oid,
        "admin_notes": notes_clean,
        "admin_note": notes_clean,
        "resolution": res_clean,
        "updated_at": now,
    }
    if new_status in ("resolved", "dismissed"):
        updates["resolved_at"] = now
        updates["resolved_by"] = admin_oid

    history_entry = {
        "from_status": old_status,
        "to_status": new_status,
        "admin_id": admin_oid,
        "resolution": res_clean,
        "at": now,
    }

    try:
        database[COL_REPORTS].update_one(
            {"_id": rep_oid},
            {"$set": updates, "$push": {"status_history": history_entry}},
        )
        log_admin_action(
            admin_id=admin_oid,
            action="report_resolved" if new_status in ("resolved", "dismissed") else "report_status_changed",
            target_type="report",
            target_id=rep_oid,
            reason=res_clean or f"{old_status} -> {new_status}",
            metadata={"from_status": old_status, "to_status": new_status},
            db=database,
        )
        # Notify reporter on final status WITHOUT exposing internal admin notes
        if new_status in ("resolved", "dismissed") and rep.get("reporter_id"):
            _notify_user(
                database,
                rep["reporter_id"],
                "system",
                "Report Updated",
                f"Your report has been marked as {new_status}. Thank you for helping keep the community safe.",
                link="/dashboard",
            )
        return True, f"Report status updated to {new_status.replace('_', ' ')}."
    except PyMongoError:
        return False, "Could not update report right now. Please try again."
