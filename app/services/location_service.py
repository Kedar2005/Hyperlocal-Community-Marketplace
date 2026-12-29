"""Geospatial product discovery service using MongoDB $geoNear and 2dsphere.

- Strictly uses shared get_db() from app.database.
- Uses MongoDB's spherical $geoNear aggregation (never computes distance across
  the full collection in Python).
- Never exposes raw product/seller coordinates in public serialized dicts.
"""

import re

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from app.constants import (
    CATEGORIES,
    COL_PRODUCTS,
    CONDITIONS,
    ITEMS_PER_PAGE,
    PRODUCT_TYPES,
    PUBLIC_PRODUCT_STATUSES,
)
from app.database import get_db
from app.services.product_service import enrich_products
from app.utils.location import (
    DEFAULT_RADIUS_KM,
    build_geojson_point,
    format_distance,
)
from app.utils.pagination import Pagination


def build_product_match_query(
    search="",
    category="",
    product_type="",
    condition="",
    location="",
    city="",
    area="",
    include_unavailable=False,
):
    """Build a safe PyMongo match document for product filtering."""
    query = {}
    if not include_unavailable:
        query["status"] = {"$in": list(PUBLIC_PRODUCT_STATUSES)}
    else:
        query["status"] = {"$ne": "Removed"}
    query["is_hidden"] = {"$ne": True}

    and_clauses = []

    search_clean = (search or "").strip()
    if search_clean:
        regex = {"$regex": re.escape(search_clean), "$options": "i"}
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

    return query


def find_nearby_products(
    lat,
    lng,
    radius_km=DEFAULT_RADIUS_KM,
    min_distance_km=0.0,
    search="",
    category="",
    product_type="",
    condition="",
    location="",
    city="",
    area="",
    sort="distance",
    page=1,
    per_page=ITEMS_PER_PAGE,
    db=None,
):
    """Discover active products within radius_km using MongoDB $geoNear ($facet pagination).

    Returns (Pagination, error_message).
    """
    try:
        near_point = build_geojson_point(lat, lng)
    except ValueError as exc:
        return Pagination([], 1, per_page, 0), str(exc)

    if near_point is None:
        return Pagination([], 1, per_page, 0), "Valid latitude and longitude are required."

    max_meters = float(radius_km) * 1000.0
    min_meters = max(0.0, float(min_distance_km) * 1000.0)
    match_query = build_product_match_query(
        search=search,
        category=category,
        product_type=product_type,
        condition=condition,
        location=location,
        city=city,
        area=area,
    )

    page_num = max(1, int(page or 1))
    skip = (page_num - 1) * per_page

    geo_stage = {
        "$geoNear": {
            "near": near_point,
            "distanceField": "distance_meters",
            "maxDistance": max_meters,
            "minDistance": min_meters,
            "spherical": True,
            "query": match_query,
        }
    }

    sort_map = {
        "distance": {"distance_meters": ASCENDING, "created_at": DESCENDING},
        "newest": {"created_at": DESCENDING},
        "oldest": {"created_at": ASCENDING},
        "price_low": {"price": ASCENDING, "distance_meters": ASCENDING},
        "price_high": {"price": DESCENDING, "distance_meters": ASCENDING},
    }
    sort_stage = {"$sort": sort_map.get(sort, sort_map["distance"])}

    pipeline = [
        geo_stage,
        sort_stage,
        {
            "$facet": {
                "metadata": [{"$count": "total"}],
                "data": [{"$skip": skip}, {"$limit": per_page}],
            }
        },
    ]

    database = db if db is not None else get_db()
    try:
        result = list(database[COL_PRODUCTS].aggregate(pipeline))
    except PyMongoError:
        return (
            Pagination([], 1, per_page, 0),
            "Nearby search is temporarily unavailable. Please try city or area search.",
        )

    facet = result[0] if result else {}
    meta = facet.get("metadata") or []
    total = int(meta[0]["total"]) if meta else 0
    docs = facet.get("data") or []

    # Enrich owners in one batch query; raw coordinates are stripped by serialize_product.
    items = enrich_products(docs, database)
    for item, raw_doc in zip(items, docs):
        dist = raw_doc.get("distance_meters")
        if dist is not None:
            item["distance_meters"] = round(float(dist), 1)
            item["distance_label"] = format_distance(dist)

    return Pagination(items, page_num, per_page, total), None


def get_distinct_locations(db=None):
    """Return sorted distinct cities and areas from active product documents."""
    database = db if db is not None else get_db()
    active_filter = {
        "status": {"$in": list(PUBLIC_PRODUCT_STATUSES)},
        "is_hidden": {"$ne": True},
    }
    try:
        cities = sorted(
            {
                c.strip()
                for c in database[COL_PRODUCTS].distinct("city", active_filter)
                if isinstance(c, str) and c.strip()
            }
        )
        areas = sorted(
            {
                a.strip()
                for a in database[COL_PRODUCTS].distinct("area", active_filter)
                if isinstance(a, str) and a.strip()
            }
        )
        return cities, areas
    except PyMongoError:
        return [], []
