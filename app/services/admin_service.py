"""Admin dashboard statistics, user management, and moderation notifications.

Security rules:
- Never projects or returns password_hash, tokens, or private message contents.
- Blocks self-suspension and prevents suspending the last active administrator.
- Writes minimal notifications directly to the existing 'notifications' collection
  (avoiding duplicates; full Notification Center UI belongs to Phase 11).
"""

import re

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.constants import (
    COL_CONVERSATIONS,
    COL_NOTIFICATIONS,
    COL_PRODUCTS,
    COL_REPORTS,
    COL_REQUESTS,
    COL_REVIEWS,
    COL_USERS,
    PUBLIC_PRODUCT_STATUSES,
)
from app.database import get_db
from app.services.audit_service import list_audit_logs, log_admin_action
from app.services.product_service import enrich_products
from app.services.review_service import get_seller_rating_summary
from app.utils.pagination import Pagination
from app.utils.security import parse_object_id, utc_now

REPORT_PENDING_VALUES = ("pending", "Open")
REPORT_REVIEW_VALUES = ("under_review", "Reviewed")
REPORT_RESOLVED_VALUES = ("resolved", "Resolved")
REPORT_DISMISSED_VALUES = ("dismissed", "Dismissed")


def _notify_user(database, user_id, notif_type, title, message, link="/dashboard", event_key=None):
    """Delegate directly to the centralized notification service (no duplicate writer)."""
    from app.services.notification_service import create_notification

    create_notification(
        recipient_id=user_id,
        notif_type=notif_type,
        title=title,
        body=message,
        link=link,
        event_key=event_key,
        db=database,
    )


def get_admin_dashboard_stats(db=None):
    """Compute real platform-wide metrics using MongoDB queries and aggregations."""
    database = db if db is not None else get_db()
    stats = {
        "total_users": 0,
        "active_users": 0,
        "suspended_users": 0,
        "total_products": 0,
        "active_products": 0,
        "unavailable_products": 0,
        "hidden_products": 0,
        "total_reviews": 0,
        "hidden_reviews": 0,
        "total_reports": 0,
        "pending_reports": 0,
        "resolved_reports": 0,
        "total_conversations": 0,
        "total_requests": 0,
        "pending_requests": 0,
        "recent_users": [],
        "recent_products": [],
        "recent_reports": [],
        "recent_audit_logs": [],
    }
    try:
        # Users counts via $group
        for row in database[COL_USERS].aggregate(
            [{"$group": {"_id": "$is_active", "count": {"$sum": 1}}}]
        ):
            cnt = int(row.get("count", 0))
            stats["total_users"] += cnt
            if row.get("_id", True) is False:
                stats["suspended_users"] += cnt
            else:
                stats["active_users"] += cnt

        # Products counts via $group
        for row in database[COL_PRODUCTS].aggregate(
            [
                {
                    "$group": {
                        "_id": {"status": "$status", "is_hidden": "$is_hidden"},
                        "count": {"$sum": 1},
                    }
                }
            ]
        ):
            cnt = int(row.get("count", 0))
            key = row.get("_id") or {}
            status = key.get("status") or "Available"
            hidden = bool(key.get("is_hidden", False)) or status == "Removed"
            stats["total_products"] += cnt
            if hidden:
                stats["hidden_products"] += cnt
            elif status in PUBLIC_PRODUCT_STATUSES:
                stats["active_products"] += cnt
            else:
                stats["unavailable_products"] += cnt

        # Reviews counts
        stats["total_reviews"] = database[COL_REVIEWS].count_documents({})
        stats["hidden_reviews"] = database[COL_REVIEWS].count_documents({"is_hidden": True})

        # Reports counts
        for row in database[COL_REPORTS].aggregate(
            [{"$group": {"_id": "$status", "count": {"$sum": 1}}}]
        ):
            cnt = int(row.get("count", 0))
            st = row.get("_id")
            stats["total_reports"] += cnt
            if st in REPORT_PENDING_VALUES or st in REPORT_REVIEW_VALUES:
                stats["pending_reports"] += cnt
            elif st in REPORT_RESOLVED_VALUES or st in REPORT_DISMISSED_VALUES:
                stats["resolved_reports"] += cnt

        stats["total_conversations"] = database[COL_CONVERSATIONS].count_documents({})
        stats["total_requests"] = database[COL_REQUESTS].count_documents({})
        stats["pending_requests"] = database[COL_REQUESTS].count_documents({"status": "pending"})

        # Recent slices (safe projections only)
        user_docs = list(
            database[COL_USERS]
            .find({}, {"password_hash": 0})
            .sort("created_at", DESCENDING)
            .limit(5)
        )
        for u in user_docs:
            u["id"] = str(u["_id"])
        stats["recent_users"] = user_docs

        prod_docs = list(
            database[COL_PRODUCTS].find({}).sort("created_at", DESCENDING).limit(5)
        )
        stats["recent_products"] = enrich_products(prod_docs, database)

        rep_docs = list(
            database[COL_REPORTS].find({}).sort("created_at", DESCENDING).limit(5)
        )
        for r in rep_docs:
            r["id"] = str(r["_id"])
            r["target_id_str"] = str(r.get("target_id") or "")
        stats["recent_reports"] = rep_docs

        stats["recent_audit_logs"] = list_audit_logs(page=1, per_page=6, db=database).items
    except PyMongoError:
        pass
    return stats


def list_users_admin(search="", role="", status="", page=1, per_page=20, db=None):
    """Return paginated users for admin management (never exposes password_hash)."""
    database = db if db is not None else get_db()
    query = {}

    q = (search or "").strip()
    if q:
        regex = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [{"full_name": regex}, {"email": regex}, {"domain": regex}]

    if role in ("user", "admin"):
        query["role"] = role

    if status == "active":
        query["is_active"] = True
    elif status == "suspended":
        query["is_active"] = False

    col = database[COL_USERS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(
        col.find(query, {"password_hash": 0})
        .sort("created_at", DESCENDING)
        .skip(skip)
        .limit(per_page)
    )
    for u in docs:
        u["id"] = str(u["_id"])
        u["product_count"] = database[COL_PRODUCTS].count_documents({"owner_id": u["_id"]})
    return Pagination(docs, page_num, per_page, total)


def get_user_details_admin(user_id, db=None):
    """Return safe user profile, product count, rating summary, and report history."""
    oid = parse_object_id(user_id)
    if oid is None:
        return None
    database = db if db is not None else get_db()
    user = database[COL_USERS].find_one({"_id": oid}, {"password_hash": 0})
    if not user:
        return None
    user["id"] = str(user["_id"])

    prod_docs = list(
        database[COL_PRODUCTS]
        .find({"owner_id": oid})
        .sort("created_at", DESCENDING)
        .limit(10)
    )
    products = enrich_products(prod_docs, database)
    product_count = database[COL_PRODUCTS].count_documents({"owner_id": oid})
    rating_summary = get_seller_rating_summary(oid, db=database)

    reports_against = list(
        database[COL_REPORTS]
        .find({"target_type": "user", "target_id": oid})
        .sort("created_at", DESCENDING)
        .limit(10)
    )
    reports_filed = database[COL_REPORTS].count_documents({"reporter_id": oid})

    return {
        "user": user,
        "products": products,
        "product_count": product_count,
        "rating_summary": rating_summary,
        "reports_against": reports_against,
        "reports_filed": reports_filed,
    }


def suspend_user(target_user_id, admin_id, reason, db=None):
    """Suspend a user account with safety guards (no self-suspend, protect last admin)."""
    target_oid = parse_object_id(target_user_id)
    admin_oid = parse_object_id(admin_id)
    if target_oid is None or admin_oid is None:
        return False, "User not found."

    reason_clean = (reason or "").strip()
    if not reason_clean:
        return False, "A reason is required to suspend an account."
    if len(reason_clean) > 500:
        return False, "Suspension reason must be 500 characters or fewer."

    if target_oid == admin_oid:
        return False, "You cannot suspend your own administrator account."

    database = db if db is not None else get_db()
    user = database[COL_USERS].find_one({"_id": target_oid}, {"password_hash": 0})
    if not user:
        return False, "User not found."

    if not user.get("is_active", True):
        return False, "This account is already suspended."

    if (user.get("role") or "user").lower() == "admin":
        active_admins = database[COL_USERS].count_documents(
            {"role": "admin", "is_active": True}
        )
        if active_admins <= 1:
            return False, "Cannot suspend the last active administrator account."

    now = utc_now()
    history_entry = {
        "action": "suspended",
        "reason": reason_clean,
        "admin_id": admin_oid,
        "at": now,
    }
    try:
        database[COL_USERS].update_one(
            {"_id": target_oid},
            {
                "$set": {
                    "is_active": False,
                    "suspended_at": now,
                    "suspended_reason": reason_clean,
                    "suspended_by": admin_oid,
                    "updated_at": now,
                },
                "$push": {"suspension_history": history_entry},
            },
        )
        log_admin_action(
            admin_id=admin_oid,
            action="user_suspended",
            target_type="user",
            target_id=target_oid,
            reason=reason_clean,
            metadata={"target_role": user.get("role", "user")},
            db=database,
        )
        _notify_user(
            database,
            target_oid,
            "system",
            "Account Suspended",
            f"Your account has been suspended by moderation. Reason: {reason_clean}",
            link="/login",
        )
        return True, "Account has been suspended."
    except PyMongoError:
        return False, "Could not suspend account right now. Please try again."


def reactivate_user(target_user_id, admin_id, reason="", db=None):
    """Reactivate a suspended user while preserving historical suspension records."""
    target_oid = parse_object_id(target_user_id)
    admin_oid = parse_object_id(admin_id)
    if target_oid is None or admin_oid is None:
        return False, "User not found."

    reason_clean = (reason or "Account reinstated by administrator.").strip()[:500]

    database = db if db is not None else get_db()
    user = database[COL_USERS].find_one({"_id": target_oid}, {"password_hash": 0})
    if not user:
        return False, "User not found."
    if user.get("is_active", True):
        return False, "This account is already active."

    now = utc_now()
    history_entry = {
        "action": "reactivated",
        "reason": reason_clean,
        "admin_id": admin_oid,
        "at": now,
    }
    try:
        database[COL_USERS].update_one(
            {"_id": target_oid},
            {
                "$set": {"is_active": True, "updated_at": now},
                "$push": {"suspension_history": history_entry},
            },
        )
        log_admin_action(
            admin_id=admin_oid,
            action="user_reactivated",
            target_type="user",
            target_id=target_oid,
            reason=reason_clean,
            db=database,
        )
        _notify_user(
            database,
            target_oid,
            "system",
            "Account Reactivated",
            "Your account has been reactivated. You may now sign in again.",
            link="/dashboard",
        )
        return True, "Account has been reactivated."
    except PyMongoError:
        return False, "Could not reactivate account right now. Please try again."
