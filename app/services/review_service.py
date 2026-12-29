"""Reviews & Ratings service backed by MongoDB 'reviews' and 'reports' collections.

Eligibility policy (transparent until Phase 12 verified requests):
- Authenticated users may submit one active unverified community review per seller
  (matching the existing unique index on (reviewer_id, seller_id, request_id)).
- Users cannot review themselves.
- Users may edit or delete their own reviews.
- Average rating and star-bucket counts are computed via MongoDB aggregation
  and synced to users.rating_avg / users.rating_count after every mutation.
"""

from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.constants import (
    COL_PRODUCTS,
    COL_REPORTS,
    COL_REQUESTS,
    COL_REVIEWS,
    COL_USERS,
    MAX_REVIEW_LEN,
    REPORT_REASONS,
)
from app.database import get_db
from app.utils.security import parse_object_id, utc_now


def validate_review_input(form):
    """Validate rating (strict integer 1..5) and comment. Returns (rating, comment, errors)."""
    raw_rating = (form.get("rating") or "").strip()
    comment = (form.get("comment") or "").strip()
    errors = []

    rating = None
    if not raw_rating:
        errors.append("Please select a star rating from 1 to 5.")
    else:
        try:
            # Reject decimals like "4.5" or non-numeric strings
            if not raw_rating.isdigit():
                raise ValueError("not integer")
            rating = int(raw_rating)
            if rating < 1 or rating > 5:
                errors.append("Rating must be an integer between 1 and 5.")
        except ValueError:
            errors.append("Rating must be an integer between 1 and 5.")
            rating = None

    if not comment:
        errors.append("Please write a short review comment.")
    elif len(comment) > MAX_REVIEW_LEN:
        errors.append(f"Review comment must be {MAX_REVIEW_LEN:,} characters or fewer.")

    return rating, comment, errors


def validate_report_input(form):
    """Validate review report reason and optional details."""
    reason = (form.get("reason") or "").strip()
    details = (form.get("details") or "").strip()
    errors = []

    if reason not in REPORT_REASONS:
        errors.append("Please select a valid reason for reporting.")
    if len(details) > 1000:
        errors.append("Report details must be 1,000 characters or fewer.")

    return reason, details, errors


def get_seller_rating_summary(seller_id, db=None):
    """Compute average rating, total count, and 1..5 star breakdown via aggregation."""
    seller_oid = parse_object_id(seller_id)
    distribution = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0}
    if seller_oid is None:
        return {"average": 0.0, "total": 0, "distribution": distribution}

    database = db if db is not None else get_db()
    pipeline = [
        {
            "$match": {
                "seller_id": seller_oid,
                "is_hidden": False,
                "status": "active",
            }
        },
        {"$group": {"_id": "$rating", "count": {"$sum": 1}}},
    ]

    total = 0
    weighted_sum = 0
    try:
        for row in database[COL_REVIEWS].aggregate(pipeline):
            star = row.get("_id")
            cnt = int(row.get("count", 0))
            if star in distribution:
                distribution[star] = cnt
                total += cnt
                weighted_sum += star * cnt
    except PyMongoError:
        return {"average": 0.0, "total": 0, "distribution": distribution}

    avg = round(weighted_sum / total, 1) if total > 0 else 0.0
    return {
        "average": avg,
        "total": total,
        "distribution": distribution,
    }


def recalculate_seller_rating(seller_id, db=None):
    """Recalculate and persist users.rating_avg and users.rating_count."""
    seller_oid = parse_object_id(seller_id)
    if seller_oid is None:
        return None
    database = db if db is not None else get_db()
    summary = get_seller_rating_summary(seller_oid, db=database)
    try:
        database[COL_USERS].update_one(
            {"_id": seller_oid},
            {
                "$set": {
                    "rating_avg": summary["average"],
                    "rating_count": summary["total"],
                    "updated_at": utc_now(),
                }
            },
        )
    except PyMongoError:
        pass
    return summary


def _serialize_review(doc, reviewer_map=None):
    if not doc:
        return None
    reviewer = (reviewer_map or {}).get(doc.get("reviewer_id"))
    return {
        "_id": doc["_id"],
        "id": str(doc["_id"]),
        "reviewer_id": str(doc["reviewer_id"]) if doc.get("reviewer_id") else "",
        "seller_id": str(doc["seller_id"]) if doc.get("seller_id") else "",
        "product_id": str(doc["product_id"]) if doc.get("product_id") else "",
        "rating": int(doc.get("rating", 0)),
        "comment": doc.get("comment", ""),
        "status": doc.get("status", "active"),
        "is_hidden": bool(doc.get("is_hidden", False)),
        "is_verified_transaction": bool(doc.get("is_verified_transaction", False)),
        "reviewer_name": (reviewer.get("full_name") if reviewer else None) or "Community Member",
        "reviewer_domain": (reviewer.get("domain") if reviewer else "") or "",
        "reviewer_avatar": reviewer.get("avatar") if reviewer else None,
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def _enrich_reviews(docs, database):
    reviewer_ids = list({d.get("reviewer_id") for d in docs if d.get("reviewer_id")})
    reviewer_map = {}
    if reviewer_ids:
        cursor = database[COL_USERS].find(
            {"_id": {"$in": reviewer_ids}},
            {"full_name": 1, "domain": 1, "avatar": 1},
        )
        reviewer_map = {u["_id"]: u for u in cursor}
    return [_serialize_review(d, reviewer_map) for d in docs]


def list_seller_reviews(seller_id, limit=20, db=None):
    """Return active, non-hidden reviews for a seller, newest first."""
    seller_oid = parse_object_id(seller_id)
    if seller_oid is None:
        return []
    database = db if db is not None else get_db()
    docs = list(
        database[COL_REVIEWS]
        .find({"seller_id": seller_oid, "is_hidden": False, "status": "active"})
        .sort("created_at", DESCENDING)
        .limit(limit)
    )
    return _enrich_reviews(docs, database)


def get_review_by_id(review_id, db=None):
    oid = parse_object_id(review_id)
    if oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_REVIEWS].find_one({"_id": oid, "status": "active"})
    if not doc:
        return None
    return _enrich_reviews([doc], database)[0]


def get_user_review_for_seller(reviewer_id, seller_id, db=None):
    reviewer_oid = parse_object_id(reviewer_id)
    seller_oid = parse_object_id(seller_id)
    if reviewer_oid is None or seller_oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_REVIEWS].find_one(
        {
            "reviewer_id": reviewer_oid,
            "seller_id": seller_oid,
            "request_id": None,
            "status": "active",
        }
    )
    if not doc:
        return None
    return _enrich_reviews([doc], database)[0]


def create_review(reviewer_id, seller_id, rating, comment, product_id=None, request_id=None, db=None):
    """Create a review (optionally linked to a completed request) and update seller stats.

    Eligibility:
    - When request_id is supplied: request MUST exist, status == 'completed',
      and reviewer must be the buyer/seller participant (seller_id must match counterpart).
    - Without request_id: preserves Phase 7 unverified community review policy.
    Returns (review_dict, error_message).
    """
    reviewer_oid = parse_object_id(reviewer_id)
    seller_oid = parse_object_id(seller_id)
    if reviewer_oid is None or seller_oid is None:
        return None, "Seller not found."
    if reviewer_oid == seller_oid:
        return None, "You cannot review your own account."

    prod_oid = None
    if product_id:
        prod_oid = parse_object_id(product_id)
        if prod_oid is None:
            return None, "Listing not found."

    req_oid = None
    if request_id:
        req_oid = parse_object_id(request_id)
        if req_oid is None:
            return None, "Request not found."

    database = db if db is not None else get_db()
    seller_doc = database[COL_USERS].find_one({"_id": seller_oid}, {"_id": 1})
    if not seller_doc:
        return None, "Seller not found."

    if req_oid is not None:
        req_doc = database[COL_REQUESTS].find_one({"_id": req_oid})
        if not req_doc:
            return None, "Request not found."
        if req_doc.get("status") != "completed":
            return None, "You can only review a request after both parties confirm completion."
        if reviewer_oid not in (req_doc.get("buyer_id"), req_doc.get("seller_id")):
            return None, "You did not participate in this request."
        if seller_oid not in (req_doc.get("buyer_id"), req_doc.get("seller_id")):
            return None, "Selected user did not participate in this request."
        if prod_oid is None:
            prod_oid = req_doc.get("product_id")

    if prod_oid is not None and req_oid is None:
        prod_doc = database[COL_PRODUCTS].find_one({"_id": prod_oid}, {"owner_id": 1})
        if not prod_doc or prod_doc.get("owner_id") != seller_oid:
            return None, "Listing does not belong to this seller."

    # Duplicate guard (matches unique index (reviewer_id, seller_id, request_id))
    existing = database[COL_REVIEWS].find_one(
        {"reviewer_id": reviewer_oid, "seller_id": seller_oid, "request_id": req_oid},
        {"_id": 1},
    )
    if existing:
        if req_oid is not None:
            return None, "You have already reviewed this completed request."
        return None, "You have already reviewed this seller. You can edit your existing review."

    now = utc_now()
    review_doc = {
        "reviewer_id": reviewer_oid,
        "seller_id": seller_oid,
        "product_id": prod_oid,
        "request_id": req_oid,
        "rating": int(rating),
        "comment": comment.strip(),
        "status": "active",
        "is_hidden": False,
        "is_verified_transaction": False,  # Mutual confirmation only; no online payment verified
        "created_at": now,
        "updated_at": now,
    }

    try:
        res = database[COL_REVIEWS].insert_one(review_doc)
        review_doc["_id"] = res.inserted_id
        recalculate_seller_rating(seller_oid, db=database)

        from app.services.notification_service import create_notification

        create_notification(
            recipient_id=seller_oid,
            sender_id=reviewer_oid,
            notif_type="review",
            title="New Review",
            body=f"Someone left a {int(rating)}-star review on your seller profile.",
            reference_type="review",
            reference_id=res.inserted_id,
            link=f"/seller/{seller_oid}",
            event_key=f"review:{res.inserted_id}",
            db=database,
        )
        return _enrich_reviews([review_doc], database)[0], None
    except DuplicateKeyError:
        return None, "You have already reviewed this seller. You can edit your existing review."
    except PyMongoError:
        return None, "Could not submit your review right now. Please try again."


def update_review(review_id, reviewer_id, rating, comment, db=None):
    """Update a review ONLY if owned by reviewer_id, then refresh seller stats."""
    rev_oid = parse_object_id(review_id)
    reviewer_oid = parse_object_id(reviewer_id)
    if rev_oid is None or reviewer_oid is None:
        return None, "Review not found."

    database = db if db is not None else get_db()
    existing = database[COL_REVIEWS].find_one({"_id": rev_oid, "status": "active"})
    if not existing:
        return None, "Review not found."
    if existing.get("reviewer_id") != reviewer_oid:
        return None, "Forbidden"

    try:
        database[COL_REVIEWS].update_one(
            {"_id": rev_oid, "reviewer_id": reviewer_oid},
            {
                "$set": {
                    "rating": int(rating),
                    "comment": comment.strip(),
                    "updated_at": utc_now(),
                }
            },
        )
        recalculate_seller_rating(existing["seller_id"], db=database)
        updated = database[COL_REVIEWS].find_one({"_id": rev_oid})
        return _enrich_reviews([updated], database)[0], None
    except PyMongoError:
        return None, "Could not update your review right now. Please try again."


def delete_review(review_id, reviewer_id, db=None):
    """Delete a review ONLY if owned by reviewer_id, then refresh seller stats."""
    rev_oid = parse_object_id(review_id)
    reviewer_oid = parse_object_id(reviewer_id)
    if rev_oid is None or reviewer_oid is None:
        return False, None, "Review not found."

    database = db if db is not None else get_db()
    existing = database[COL_REVIEWS].find_one({"_id": rev_oid})
    if not existing:
        return False, None, "Review not found."
    if existing.get("reviewer_id") != reviewer_oid:
        return False, None, "Forbidden"

    seller_id = existing["seller_id"]
    try:
        database[COL_REVIEWS].delete_one(
            {"_id": rev_oid, "reviewer_id": reviewer_oid}
        )
        recalculate_seller_rating(seller_id, db=database)
        return True, str(seller_id), None
    except PyMongoError:
        return False, None, "Could not delete this review right now. Please try again."


def report_review(review_id, reporter_id, reason, details="", db=None):
    """File a moderation report against an inappropriate review in 'reports'."""
    rev_oid = parse_object_id(review_id)
    reporter_oid = parse_object_id(reporter_id)
    if rev_oid is None or reporter_oid is None:
        return False, "Review not found."

    database = db if db is not None else get_db()
    review = database[COL_REVIEWS].find_one(
        {"_id": rev_oid, "status": "active"},
        {"reviewer_id": 1},
    )
    if not review:
        return False, "Review not found."
    if review.get("reviewer_id") == reporter_oid:
        return False, "You cannot report your own review."

    existing_report = database[COL_REPORTS].find_one(
        {
            "reporter_id": reporter_oid,
            "target_type": "review",
            "target_id": rev_oid,
            "status": {"$in": ["Open", "pending", "under_review", "Reviewed"]},
        },
        {"_id": 1},
    )
    if existing_report:
        return False, "You have already reported this review."

    now = utc_now()
    try:
        database[COL_REPORTS].insert_one(
            {
                "reporter_id": reporter_oid,
                "target_type": "review",
                "target_id": rev_oid,
                "reason": reason,
                "details": (details or "").strip(),
                "status": "Open",
                "admin_note": "",
                "resolved_by": None,
                "created_at": now,
                "updated_at": now,
            }
        )
        return True, "Thank you. This review has been reported for moderation."
    except PyMongoError:
        return False, "Could not submit your report right now. Please try again."


def get_public_seller_profile(seller_id, db=None):
    """Fetch public-only seller info (NEVER email, phone, or password_hash)."""
    seller_oid = parse_object_id(seller_id)
    if seller_oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_USERS].find_one(
        {"_id": seller_oid, "is_active": True},
        {
            "full_name": 1,
            "domain": 1,
            "city": 1,
            "area": 1,
            "bio": 1,
            "avatar": 1,
            "rating_avg": 1,
            "rating_count": 1,
            "created_at": 1,
        },
    )
    if not doc:
        return None
    doc["id"] = str(doc["_id"])
    return doc
