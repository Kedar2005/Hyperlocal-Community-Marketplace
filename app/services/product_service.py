"""Product CRUD, search, filter, sort, and pagination service (MongoDB)."""

import re

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from app.constants import (
    CATEGORIES,
    COL_FAVORITES,
    COL_PRODUCTS,
    COL_REQUESTS,
    COL_USERS,
    CONDITIONS,
    DEFAULT_IMAGE_SENTINEL,
    ITEMS_PER_PAGE,
    PRODUCT_TYPES,
    PUBLIC_PRODUCT_STATUSES,
)
from app.database import get_db
from app.utils.location import is_valid_geojson_point
from app.utils.pagination import Pagination
from app.utils.security import parse_object_id, utc_now


def _load_owners_map(owner_ids, database):
    """Fetch public owner summaries in ONE query (prevents N+1 lookups)."""
    unique_ids = list({oid for oid in owner_ids if oid is not None})
    if not unique_ids:
        return {}
    cursor = database[COL_USERS].find(
        {"_id": {"$in": unique_ids}},
        {
            "full_name": 1,
            "domain": 1,
            "city": 1,
            "area": 1,
            "avatar": 1,
            "rating_avg": 1,
            "rating_count": 1,
        },
    )
    return {doc["_id"]: doc for doc in cursor}


def serialize_product(doc, owner_doc=None):
    """Convert a MongoDB product document into a safe template-friendly dict."""
    if not doc:
        return None

    images = doc.get("images") or []
    primary_image = images[0] if images else (doc.get("image") or DEFAULT_IMAGE_SENTINEL)

    city = (doc.get("city") or (owner_doc.get("city") if owner_doc else "") or "").strip()
    area = (doc.get("area") or (owner_doc.get("area") if owner_doc else "") or "").strip()
    domain = (doc.get("domain") or (owner_doc.get("domain") if owner_doc else "") or "").strip()

    if area and city:
        location_label = f"{area}, {city}"
    else:
        location_label = area or city or domain

    return {
        "_id": doc["_id"],
        "id": str(doc["_id"]),
        "owner_id": str(doc["owner_id"]) if doc.get("owner_id") else "",
        "title": doc.get("title", ""),
        "description": doc.get("description", ""),
        "price": float(doc.get("price", 0.0)),
        "category": doc.get("category", "Other"),
        "product_type": doc.get("product_type", "Sell"),
        "condition": doc.get("condition", "Good"),
        "status": doc.get("status", "Available"),
        "images": images if images else [primary_image],
        "image": primary_image,
        "city": city,
        "area": area,
        "domain": domain,
        "location_label": location_label,
        "has_location": is_valid_geojson_point(doc.get("location")),
        "distance_meters": None,
        "distance_label": "",
        "display_seller": (owner_doc.get("full_name") if owner_doc else None) or "Community Member",
        "display_domain": domain,
        "seller_avatar": owner_doc.get("avatar") if owner_doc else None,
        "seller_rating_avg": float(owner_doc.get("rating_avg", 0.0)) if owner_doc else 0.0,
        "seller_rating_count": int(owner_doc.get("rating_count", 0)) if owner_doc else 0,
        "views_count": int(doc.get("views_count", 0)),
        "created_at": doc.get("created_at"),
        "updated_at": doc.get("updated_at"),
    }


def enrich_products(docs, database):
    """Attach public owner metadata to a list of product docs with one batch query."""
    owners_map = _load_owners_map([d.get("owner_id") for d in docs], database)
    return [serialize_product(d, owners_map.get(d.get("owner_id"))) for d in docs]


def create_product(owner_doc, data, image_filename=None, db=None):
    """Insert a new product document into MongoDB. Returns (product_dict, error)."""
    database = db if db is not None else get_db()
    now = utc_now()
    images = [image_filename] if image_filename else [DEFAULT_IMAGE_SENTINEL]

    product_doc = {
        "owner_id": owner_doc["_id"],
        "title": data["title"],
        "description": data["description"],
        "price": data["price"],
        "category": data["category"],
        "product_type": data["product_type"],
        "condition": data["condition"],
        "status": "Available",
        "images": images,
        "domain": (owner_doc.get("domain") or "").strip(),
        "city": data.get("city") or (owner_doc.get("city") or "").strip(),
        "area": data.get("area") or (owner_doc.get("area") or "").strip(),
        "views_count": 0,
        "created_at": now,
        "updated_at": now,
    }
    # Store GeoJSON Point strictly when valid coordinates were supplied
    if data.get("location") is not None and is_valid_geojson_point(data["location"]):
        product_doc["location"] = data["location"]
    try:
        res = database[COL_PRODUCTS].insert_one(product_doc)
        product_doc["_id"] = res.inserted_id
        return serialize_product(product_doc, owner_doc), None
    except PyMongoError:
        return None, "Could not create your listing right now. Please try again."


def get_product_by_id(product_id, db=None, include_removed=False, include_owner_contact=False):
    """Fetch a single product by ObjectId string. Returns (product_dict, owner_contact_dict)."""
    oid = parse_object_id(product_id)
    if oid is None:
        return None, None

    database = db if db is not None else get_db()
    query = {"_id": oid}
    if not include_removed:
        query["status"] = {"$ne": "Removed"}
        query["is_hidden"] = {"$ne": True}

    try:
        doc = database[COL_PRODUCTS].find_one(query)
        if not doc:
            return None, None
        owner_doc = None
        if doc.get("owner_id"):
            projection = {"password_hash": 0} if include_owner_contact else {
                "full_name": 1,
                "domain": 1,
                "city": 1,
                "area": 1,
                "avatar": 1,
                "rating_avg": 1,
                "rating_count": 1,
            }
            owner_doc = database[COL_USERS].find_one({"_id": doc["owner_id"]}, projection)
        return serialize_product(doc, owner_doc), owner_doc
    except PyMongoError:
        return None, None


def list_products(
    search="",
    category="",
    product_type="",
    condition="",
    location="",
    city="",
    area="",
    sort="newest",
    page=1,
    per_page=ITEMS_PER_PAGE,
    include_unavailable=False,
    db=None,
):
    """Search, filter, sort, and paginate products using safe PyMongo queries."""
    database = db if db is not None else get_db()
    query = {}

    if not include_unavailable:
        query["status"] = {"$in": list(PUBLIC_PRODUCT_STATUSES)}
        query["is_hidden"] = {"$ne": True}
    else:
        query["status"] = {"$ne": "Removed"}
        query["is_hidden"] = {"$ne": True}

    and_clauses = []

    search_clean = (search or "").strip()
    if search_clean:
        escaped = re.escape(search_clean)
        regex = {"$regex": escaped, "$options": "i"}
        and_clauses.append(
            {
                "$or": [
                    {"title": regex},
                    {"description": regex},
                    {"category": regex},
                    {"city": regex},
                    {"area": regex},
                    {"domain": regex},
                ]
            }
        )

    loc_clean = (location or "").strip()
    if loc_clean:
        loc_regex = {"$regex": re.escape(loc_clean), "$options": "i"}
        and_clauses.append(
            {
                "$or": [
                    {"city": loc_regex},
                    {"area": loc_regex},
                    {"domain": loc_regex},
                ]
            }
        )

    city_clean = (city or "").strip()
    if city_clean:
        and_clauses.append({"city": {"$regex": re.escape(city_clean), "$options": "i"}})

    area_clean = (area or "").strip()
    if area_clean:
        and_clauses.append({"area": {"$regex": re.escape(area_clean), "$options": "i"}})

    if and_clauses:
        query["$and"] = and_clauses

    if category in CATEGORIES:
        query["category"] = category
    if product_type in PRODUCT_TYPES:
        query["product_type"] = product_type
    if condition in CONDITIONS:
        query["condition"] = condition

    sort_spec = {
        "oldest": [("created_at", ASCENDING)],
        "price_low": [("price", ASCENDING), ("created_at", DESCENDING)],
        "price_high": [("price", DESCENDING), ("created_at", DESCENDING)],
    }.get(sort, [("created_at", DESCENDING)])

    page_num = max(1, int(page or 1))
    col = database[COL_PRODUCTS]

    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = (total + per_page - 1) // per_page
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort(sort_spec).skip(skip).limit(per_page))
    items = enrich_products(docs, database)
    return Pagination(items, page_num, per_page, total)


def list_user_products(owner_id, db=None):
    """Fetch all non-removed products belonging to a user, newest first."""
    oid = parse_object_id(owner_id)
    if oid is None:
        return []
    database = db if db is not None else get_db()
    docs = list(
        database[COL_PRODUCTS]
        .find({"owner_id": oid, "status": {"$ne": "Removed"}, "is_hidden": {"$ne": True}})
        .sort("created_at", DESCENDING)
    )
    return enrich_products(docs, database)


def update_product(product_id, owner_id, data, new_image_filename=None, db=None):
    """Update a product document ONLY if owned by owner_id.

    Returns (updated_product_dict, old_image_to_delete, error_message).
    """
    prod_oid = parse_object_id(product_id)
    owner_oid = parse_object_id(owner_id)
    if prod_oid is None or owner_oid is None:
        return None, None, "Listing not found."

    database = db if db is not None else get_db()
    col = database[COL_PRODUCTS]

    try:
        existing = col.find_one({"_id": prod_oid, "status": {"$ne": "Removed"}})
        if not existing:
            return None, None, "Listing not found."
        if existing.get("is_hidden"):
            return None, None, "This listing has been hidden by moderation and cannot be edited."
        if existing.get("owner_id") != owner_oid:
            return None, None, "Forbidden"

        updates = {
            "title": data["title"],
            "description": data["description"],
            "price": data["price"],
            "category": data["category"],
            "product_type": data["product_type"],
            "condition": data["condition"],
            "city": data.get("city", existing.get("city", "")),
            "area": data.get("area", existing.get("area", "")),
            "updated_at": utc_now(),
        }
        if "status" in data:
            new_status = data["status"]
            if new_status != existing.get("status"):
                active_req = database[COL_REQUESTS].find_one(
                    {"product_id": prod_oid, "status": "accepted"},
                    {"_id": 1},
                )
                if active_req:
                    return (
                        None,
                        None,
                        "Cannot change listing status while an accepted request is active. Complete the request first.",
                    )
            updates["status"] = new_status

        old_image = None
        if new_image_filename:
            old_images = existing.get("images") or []
            if old_images and old_images[0] != DEFAULT_IMAGE_SENTINEL:
                old_image = old_images[0]
            updates["images"] = [new_image_filename]

        update_doc = {"$set": updates}
        if data.get("clear_location"):
            update_doc["$unset"] = {"location": ""}
        elif data.get("location") is not None and is_valid_geojson_point(data["location"]):
            updates["location"] = data["location"]

        res = col.update_one(
            {"_id": prod_oid, "owner_id": owner_oid},
            update_doc,
        )
        if res.matched_count == 0:
            return None, None, "Forbidden"

        updated_doc = col.find_one({"_id": prod_oid})
        owner_doc = database[COL_USERS].find_one(
            {"_id": owner_oid},
            {"full_name": 1, "domain": 1, "city": 1, "area": 1, "avatar": 1},
        )
        return serialize_product(updated_doc, owner_doc), old_image, None
    except PyMongoError:
        return None, None, "Could not update your listing right now. Please try again."


def delete_product(product_id, owner_id, db=None):
    """Delete a product ONLY if owned by owner_id and remove its favorites.

    Returns (images_to_delete, deleted_title, error_message).
    """
    prod_oid = parse_object_id(product_id)
    owner_oid = parse_object_id(owner_id)
    if prod_oid is None or owner_oid is None:
        return [], None, "Listing not found."

    database = db if db is not None else get_db()
    col = database[COL_PRODUCTS]

    try:
        existing = col.find_one({"_id": prod_oid})
        if not existing:
            return [], None, "Listing not found."
        if existing.get("owner_id") != owner_oid:
            return [], None, "Forbidden"

        active_req = database[COL_REQUESTS].find_one(
            {
                "product_id": prod_oid,
                "status": {"$in": ["pending", "accepted"]},
            },
            {"_id": 1},
        )
        if active_req:
            return (
                [],
                None,
                "Cannot delete this listing while it has pending or accepted requests. Please respond to or complete them first.",
            )

        res = col.delete_one({"_id": prod_oid, "owner_id": owner_oid})
        if res.deleted_count == 0:
            return [], None, "Forbidden"

        database[COL_FAVORITES].delete_many({"product_id": prod_oid})
        images = [
            img for img in (existing.get("images") or [])
            if img and img != DEFAULT_IMAGE_SENTINEL
        ]
        return images, existing.get("title", "Listing"), None
    except PyMongoError:
        return [], None, "Could not delete this listing right now. Please try again."


def get_recent_products(limit=6, db=None):
    """Return the most recent public products for the home page."""
    database = db if db is not None else get_db()
    docs = list(
        database[COL_PRODUCTS]
        .find({"status": {"$in": list(PUBLIC_PRODUCT_STATUSES)}, "is_hidden": {"$ne": True}})
        .sort("created_at", DESCENDING)
        .limit(limit)
    )
    return enrich_products(docs, database)


def get_marketplace_counts(db=None):
    """Return real active product and member counts for the home page."""
    database = db if db is not None else get_db()
    try:
        listing_count = database[COL_PRODUCTS].count_documents(
            {"status": {"$in": list(PUBLIC_PRODUCT_STATUSES)}, "is_hidden": {"$ne": True}}
        )
        member_count = database[COL_USERS].count_documents({"is_active": True})
        return {"listing_count": listing_count, "member_count": member_count}
    except PyMongoError:
        return {"listing_count": 0, "member_count": 0}
