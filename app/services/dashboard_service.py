"""Dashboard statistics service backed by real MongoDB aggregations."""

from pymongo import DESCENDING

from app.constants import COL_FAVORITES, COL_PRODUCTS
from app.database import get_db
from app.services.product_service import enrich_products
from app.services.request_service import (
    get_user_request_summary,
    list_received_requests,
    list_sent_requests,
)
from app.utils.security import parse_object_id


def get_dashboard_summary(user_id, recent_limit=4, db=None):
    """Compute real listing & favorite counts plus recent listings for a user."""
    oid = parse_object_id(user_id)
    summary = {
        "total": 0,
        "available_count": 0,
        "unavailable_count": 0,
        "sell_count": 0,
        "rent_count": 0,
        "donate_count": 0,
        "fav_count": 0,
        "recent_listings": [],
    }
    if oid is None:
        return summary

    database = db if db is not None else get_db()
    prod_col = database[COL_PRODUCTS]

    base_match = {"owner_id": oid, "status": {"$ne": "Removed"}}
    docs_count = list(
        prod_col.aggregate(
            [
                {"$match": base_match},
                {
                    "$group": {
                        "_id": {
                            "type": "$product_type",
                            "status": "$status",
                        },
                        "count": {"$sum": 1},
                    }
                },
            ]
        )
    )

    for row in docs_count:
        cnt = int(row.get("count", 0))
        key = row.get("_id") or {}
        ptype = key.get("type")
        status = key.get("status") or "Available"

        summary["total"] += cnt
        if status == "Available":
            summary["available_count"] += cnt
        else:
            summary["unavailable_count"] += cnt

        if ptype == "Sell":
            summary["sell_count"] += cnt
        elif ptype == "Rent":
            summary["rent_count"] += cnt
        elif ptype == "Donate":
            summary["donate_count"] += cnt

    summary["fav_count"] = database[COL_FAVORITES].count_documents({"user_id": oid})

    recent_docs = list(
        prod_col.find(base_match)
        .sort("created_at", DESCENDING)
        .limit(recent_limit)
    )
    summary["recent_listings"] = enrich_products(recent_docs, database)
    summary["request_summary"] = get_user_request_summary(oid, db=database)
    summary["recent_sent_requests"] = list_sent_requests(oid, page=1, per_page=3, db=database).items
    summary["recent_received_requests"] = list_received_requests(oid, page=1, per_page=3, db=database).items
    return summary
