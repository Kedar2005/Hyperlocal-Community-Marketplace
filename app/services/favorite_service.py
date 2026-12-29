"""Favorites service backed by MongoDB 'favorites' collection."""

from pymongo import DESCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.constants import COL_FAVORITES, COL_PRODUCTS
from app.database import get_db
from app.services.product_service import enrich_products
from app.utils.security import parse_object_id, utc_now


def add_favorite(user_id, product_id, db=None):
    """Add a product to user's favorites. Respects unique (user_id, product_id)."""
    user_oid = parse_object_id(user_id)
    prod_oid = parse_object_id(product_id)
    if user_oid is None or prod_oid is None:
        return False, "Listing not found."

    database = db if db is not None else get_db()
    product = database[COL_PRODUCTS].find_one(
        {"_id": prod_oid, "status": {"$ne": "Removed"}},
        {"owner_id": 1},
    )
    if not product:
        return False, "Listing not found."
    if product.get("owner_id") == user_oid:
        return False, "You cannot save your own listing."

    try:
        database[COL_FAVORITES].insert_one(
            {
                "user_id": user_oid,
                "product_id": prod_oid,
                "created_at": utc_now(),
            }
        )
        # Notify product owner once per (product, liker) to avoid toggle spam
        if product.get("owner_id") and product["owner_id"] != user_oid:
            from app.services.notification_service import create_notification

            create_notification(
                recipient_id=product["owner_id"],
                sender_id=user_oid,
                notif_type="favorite",
                title="Listing Saved",
                body="A community member saved your listing.",
                reference_type="product",
                reference_id=prod_oid,
                link=f"/product/{prod_oid}",
                event_key=f"fav:{prod_oid}:{user_oid}",
                db=database,
            )
        return True, "Added to your saved items."
    except DuplicateKeyError:
        return False, "This item is already in your saved items."
    except PyMongoError:
        return False, "Could not save this item right now. Please try again."


def remove_favorite(user_id, product_id, db=None):
    """Remove a product from user's favorites."""
    user_oid = parse_object_id(user_id)
    prod_oid = parse_object_id(product_id)
    if user_oid is None or prod_oid is None:
        return False, "Listing not found."

    database = db if db is not None else get_db()
    try:
        res = database[COL_FAVORITES].delete_one(
            {"user_id": user_oid, "product_id": prod_oid}
        )
        if res.deleted_count > 0:
            return True, "Removed from your saved items."
        return False, "Item was not in your saved items."
    except PyMongoError:
        return False, "Could not update saved items right now. Please try again."


def toggle_favorite(user_id, product_id, db=None):
    """Toggle favorite state. Returns (action: 'added'|'removed'|'error', message)."""
    user_oid = parse_object_id(user_id)
    prod_oid = parse_object_id(product_id)
    if user_oid is None or prod_oid is None:
        return "error", "Listing not found."

    database = db if db is not None else get_db()
    existing = database[COL_FAVORITES].find_one(
        {"user_id": user_oid, "product_id": prod_oid},
        {"_id": 1},
    )
    if existing:
        ok, msg = remove_favorite(user_oid, prod_oid, db=database)
        return ("removed" if ok else "error"), msg

    ok, msg = add_favorite(user_oid, prod_oid, db=database)
    return ("added" if ok else "error"), msg


def is_product_favorited(user_id, product_id, db=None):
    user_oid = parse_object_id(user_id)
    prod_oid = parse_object_id(product_id)
    if user_oid is None or prod_oid is None:
        return False
    database = db if db is not None else get_db()
    return (
        database[COL_FAVORITES].find_one(
            {"user_id": user_oid, "product_id": prod_oid},
            {"_id": 1},
        )
        is not None
    )


def get_user_favorite_ids(user_id, db=None):
    """Return a set of product_id strings favorited by user_id."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return set()
    database = db if db is not None else get_db()
    cursor = database[COL_FAVORITES].find(
        {"user_id": user_oid},
        {"product_id": 1},
    )
    return {str(doc["product_id"]) for doc in cursor if doc.get("product_id")}


def list_user_favorites(user_id, db=None):
    """Return serialized saved products in most-recently-saved order (no N+1)."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return []

    database = db if db is not None else get_db()
    fav_docs = list(
        database[COL_FAVORITES]
        .find({"user_id": user_oid})
        .sort("created_at", DESCENDING)
    )
    prod_ids = [f["product_id"] for f in fav_docs if f.get("product_id")]
    if not prod_ids:
        return []

    prod_docs = list(
        database[COL_PRODUCTS].find(
            {"_id": {"$in": prod_ids}, "status": {"$ne": "Removed"}}
        )
    )
    by_id = {d["_id"]: d for d in prod_docs}
    ordered_docs = [by_id[pid] for pid in prod_ids if pid in by_id]
    return enrich_products(ordered_docs, database)
