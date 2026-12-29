"""Phase 9 test suite: GeoJSON validation, 2dsphere nearby search ($geoNear),
radius filtering, distance sorting, missing coordinates, city/area filtering,
combined filters, pagination, privacy, and error handling.
"""

import math
import re

import pytest
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import PyMongoError

from app import create_app
from app.config import TestConfig
from app.constants import (
    COL_CONVERSATIONS,
    COL_FAVORITES,
    COL_MESSAGES,
    COL_NOTIFICATIONS,
    COL_PRODUCTS,
    COL_REPORTS,
    COL_REQUESTS,
    COL_REVIEWS,
    COL_USERS,
)
from app.services.location_service import find_nearby_products
from app.utils.location import (
    build_geojson_point,
    format_distance,
    is_valid_geojson_point,
    parse_coordinates,
    validate_min_distance_km,
    validate_radius_km,
)


def _haversine_meters(lng1, lat1, lng2, lat2):
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _match(doc, query):
    for key, cond in query.items():
        if key == "$and":
            if not all(_match(doc, sub) for sub in cond):
                return False
            continue
        if key == "$or":
            if not any(_match(doc, sub) for sub in cond):
                return False
            continue
        val = doc.get(key)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == "$ne" and val == target:
                    return False
                if op == "$in" and val not in target:
                    return False
                if op == "$regex":
                    flags = re.IGNORECASE if "i" in cond.get("$options", "") else 0
                    if not isinstance(val, str) or re.search(target, val, flags) is None:
                        return False
        elif val != cond:
            return False
    return True


def _project(doc, projection):
    copy = dict(doc)
    if not projection:
        return copy
    includes = [k for k, v in projection.items() if v == 1]
    excludes = [k for k, v in projection.items() if v == 0]
    if includes:
        res = {"_id": copy["_id"]}
        for k in includes:
            if k in copy:
                res[k] = copy[k]
        return res
    for k in excludes:
        copy.pop(k, None)
    return copy


class _InsertRes:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class _CountRes:
    def __init__(self, count):
        self.matched_count = count
        self.deleted_count = count


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key_or_list, direction=ASCENDING):
        specs = [(key_or_list, direction)] if isinstance(key_or_list, str) else list(key_or_list)
        for field, direc in reversed(specs):
            self._docs.sort(
                key=lambda d: (d.get(field) is None, d.get(field)),
                reverse=(direc == DESCENDING),
            )
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class _GeoFakeCol:
    def __init__(self):
        self._docs = []
        self.raise_on_aggregate = False

    def find_one(self, query, projection=None):
        for d in self._docs:
            if _match(d, query):
                return _project(d, projection)
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        return _Cursor([_project(d, projection) for d in self._docs if _match(d, query)])

    def insert_one(self, doc):
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return _InsertRes(stored["_id"])

    def update_one(self, query, update):
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    d[k] = v
                for k in update.get("$unset", {}).keys():
                    d.pop(k, None)
                return _CountRes(1)
        return _CountRes(0)

    def delete_one(self, query):
        for i, d in enumerate(self._docs):
            if _match(d, query):
                del self._docs[i]
                return _CountRes(1)
        return _CountRes(0)

    def count_documents(self, query):
        return sum(1 for d in self._docs if _match(d, query))

    def distinct(self, field, query=None):
        query = query or {}
        return list({d.get(field) for d in self._docs if _match(d, query) and d.get(field)})

    def aggregate(self, pipeline):
        if self.raise_on_aggregate:
            raise PyMongoError("Simulated geo failure")
        docs = list(self._docs)
        for stage in pipeline:
            if "$geoNear" in stage:
                spec = stage["$geoNear"]
                n_lng, n_lat = spec["near"]["coordinates"]
                max_d = spec.get("maxDistance", float("inf"))
                min_d = spec.get("minDistance", 0.0)
                q = spec.get("query") or {}
                out = []
                for d in docs:
                    loc = d.get("location")
                    if not is_valid_geojson_point(loc):
                        continue
                    if not _match(d, q):
                        continue
                    p_lng, p_lat = loc["coordinates"]
                    dist = _haversine_meters(n_lng, n_lat, p_lng, p_lat)
                    if min_d <= dist <= max_d:
                        c = dict(d)
                        c[spec["distanceField"]] = dist
                        out.append(c)
                out.sort(key=lambda x: x[spec["distanceField"]])
                docs = out
            elif "$sort" in stage:
                for field, direc in reversed(list(stage["$sort"].items())):
                    docs.sort(
                        key=lambda d: (d.get(field) is None, d.get(field)),
                        reverse=(direc == DESCENDING),
                    )
            elif "$facet" in stage:
                f = stage["$facet"]
                skip_n = next((s["$skip"] for s in f["data"] if "$skip" in s), 0)
                lim_n = next((s["$limit"] for s in f["data"] if "$limit" in s), len(docs))
                return iter(
                    [
                        {
                            "metadata": [{"total": len(docs)}] if docs else [],
                            "data": docs[skip_n : skip_n + lim_n],
                        }
                    ]
                )
        return iter(docs)


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _GeoFakeCol(),
            COL_PRODUCTS: _GeoFakeCol(),
            COL_FAVORITES: _GeoFakeCol(),
            COL_REVIEWS: _GeoFakeCol(),
            COL_REPORTS: _GeoFakeCol(),
            COL_CONVERSATIONS: _GeoFakeCol(),
            COL_MESSAGES: _GeoFakeCol(),
            COL_NOTIFICATIONS: _GeoFakeCol(),
            COL_REQUESTS: _GeoFakeCol(),
        }

    def __getitem__(self, name):
        return self._cols[name]


@pytest.fixture
def fake_db():
    return _FakeDB()


@pytest.fixture
def app(fake_db, monkeypatch):
    for mod in (
        "app.services.auth_service.get_db",
        "app.services.product_service.get_db",
        "app.services.favorite_service.get_db",
        "app.services.dashboard_service.get_db",
        "app.services.profile_service.get_db",
        "app.services.review_service.get_db",
        "app.services.message_service.get_db",
        "app.services.location_service.get_db",
        "app.services.notification_service.get_db",
        "app.services.request_service.get_db",
    ):
        monkeypatch.setattr(mod, lambda: fake_db)

    class _Cfg(TestConfig):
        ITEMS_PER_PAGE = 2

    application = create_app(config_class=_Cfg, init_database=False)
    application.extensions["mongo_db"] = fake_db
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _login_user(client):
    client.post(
        "/register",
        data={
            "fullname": "Geo Seller",
            "email": "geo@example.com",
            "phone": "+91 9876543210",
            "domain": "Shivaji Nagar",
            "password": "Password123",
            "confirm_password": "Password123",
        },
    )
    client.post("/login", data={"email": "geo@example.com", "password": "Password123"})


def _create_item(client, **overrides):
    data = {
        "title": "Sample Item",
        "description": "Nice item",
        "price": "500",
        "category": "Electronics",
        "product_type": "Sell",
        "condition": "Good",
        "city": "Pune",
        "area": "Kothrud",
    }
    data.update(overrides)
    return client.post(
        "/add-product",
        data=data,
        content_type="multipart/form-data",
        follow_redirects=False,
    )


# ── 1. Coordinate & GeoJSON Unit Tests ─────────────────────

def test_geojson_validation_and_ordering():
    lat, lng, err = parse_coordinates("16.7012", "74.4567")
    assert err is None and lat == 16.7012 and lng == 74.4567

    pt = build_geojson_point(lat, lng)
    assert pt == {"type": "Point", "coordinates": [74.4567, 16.7012]}  # [lng, lat]!
    assert is_valid_geojson_point(pt) is True

    # Missing both optional coordinates is allowed
    assert parse_coordinates("", "") == (None, None, None)

    # Half-specified coordinates rejected
    assert parse_coordinates("16.7", "")[2] is not None
    assert parse_coordinates("", "74.4")[2] is not None

    # Out-of-range / invalid values rejected
    for bad_lat, bad_lng in [
        ("91", "74.4"),
        ("-90.1", "74.4"),
        ("16.7", "181"),
        ("16.7", "-180.1"),
        ("nan", "74.4"),
        ("16.7", "inf"),
        ("abc", "74.4"),
    ]:
        assert parse_coordinates(bad_lat, bad_lng)[2] is not None

    # Radius & min distance validation
    assert validate_radius_km("10") == (10.0, None)
    assert validate_radius_km("0.1")[1] is not None
    assert validate_radius_km("500")[1] is not None
    assert validate_radius_km("abc")[1] is not None
    assert validate_min_distance_km("15", 10.0)[1] is not None

    assert format_distance(30) == "Nearby"
    assert format_distance(500) == "500 m away"
    assert format_distance(1234) == "1.2 km away"


# ── 2. Product Creation & Editing With Optional Location ───

def test_product_create_and_edit_with_location(client, fake_db):
    _login_user(client)

    # Without coordinates still works
    assert _create_item(client, title="No Pin Item").status_code == 302
    no_pin = fake_db[COL_PRODUCTS].find_one({"title": "No Pin Item"})
    assert "location" not in no_pin

    # Invalid coordinates rejected
    bad = _create_item(client, title="Bad Pin", latitude="120", longitude="74.4")
    assert bad.status_code == 400
    assert fake_db[COL_PRODUCTS].find_one({"title": "Bad Pin"}) is None

    # Valid coordinates stored in [lng, lat] order
    assert _create_item(client, title="Pinned Item", latitude="18.5074", longitude="73.8077").status_code == 302
    pinned = fake_db[COL_PRODUCTS].find_one({"title": "Pinned Item"})
    assert pinned["location"] == {"type": "Point", "coordinates": [73.8077, 18.5074]}

    pid = str(pinned["_id"])
    # Public product page must NOT leak exact raw coordinates
    detail = client.get(f"/product/{pid}")
    assert detail.status_code == 200
    assert b"18.5074" not in detail.data
    assert b"73.8077" not in detail.data

    # Editing without coords preserves existing location
    client.post(
        f"/edit-product/{pid}",
        data={
            "title": "Pinned Item Edited",
            "description": "Updated",
            "price": "500",
            "category": "Electronics",
            "product_type": "Sell",
            "condition": "Good",
            "status": "Available",
            "city": "Pune",
            "area": "Kothrud",
        },
        content_type="multipart/form-data",
    )
    assert fake_db[COL_PRODUCTS].find_one({"_id": pinned["_id"]})["location"]["coordinates"] == [73.8077, 18.5074]

    # Updating coords works, then clear_location removes it
    client.post(
        f"/edit-product/{pid}",
        data={
            "title": "Pinned Item Edited",
            "description": "Updated",
            "price": "500",
            "category": "Electronics",
            "product_type": "Sell",
            "condition": "Good",
            "status": "Available",
            "city": "Pune",
            "area": "Baner",
            "latitude": "18.5590",
            "longitude": "73.7868",
        },
        content_type="multipart/form-data",
    )
    assert fake_db[COL_PRODUCTS].find_one({"_id": pinned["_id"]})["location"]["coordinates"] == [73.7868, 18.5590]

    client.post(
        f"/edit-product/{pid}",
        data={
            "title": "Pinned Item Edited",
            "description": "Updated",
            "price": "500",
            "category": "Electronics",
            "product_type": "Sell",
            "condition": "Good",
            "status": "Available",
            "city": "Pune",
            "area": "Baner",
            "clear_location": "1",
        },
        content_type="multipart/form-data",
    )
    assert "location" not in fake_db[COL_PRODUCTS].find_one({"_id": pinned["_id"]})


# ── 3. Nearby Search, Radius, Distance Sorting & Privacy ───

def test_nearby_search_radius_sorting_filters_and_pagination(client, fake_db):
    _login_user(client)
    # Center: Kothrud, Pune (18.5074, 73.8077)
    _create_item(client, title="Closest Lamp", category="Electronics", product_type="Sell", latitude="18.5100", longitude="73.8090", city="Pune", area="Kothrud")
    _create_item(client, title="Mid Bike", category="Vehicles", product_type="Rent", latitude="18.5300", longitude="73.8300", city="Pune", area="Deccan")
    _create_item(client, title="Near Books", category="Books", product_type="Donate", latitude="18.5150", longitude="73.8120", city="Pune", area="Karve Nagar")
    _create_item(client, title="Far Mumbai", category="Electronics", product_type="Sell", latitude="19.0760", longitude="72.8777", city="Mumbai", area="Andheri")
    _create_item(client, title="NoCoords Item", category="Electronics", product_type="Sell", city="Pune", area="Kothrud")

    # Radius 10 km excludes Far Mumbai & NoCoords
    page1, err = find_nearby_products(18.5074, 73.8077, radius_km=10, page=1, per_page=2, db=fake_db)
    assert err is None
    assert page1.total == 3
    assert [p["title"] for p in page1.items] == ["Closest Lamp", "Near Books"]
    assert page1.items[0]["distance_meters"] < page1.items[1]["distance_meters"]
    assert "away" in page1.items[0]["distance_label"]
    assert "location" not in page1.items[0]  # raw coords stripped!

    # Page 2 returns Mid Bike
    page2, _ = find_nearby_products(18.5074, 73.8077, radius_km=10, page=2, per_page=2, db=fake_db)
    assert [p["title"] for p in page2.items] == ["Mid Bike"]

    # Combined category + nearby & product_type + nearby
    veh_page, _ = find_nearby_products(18.5074, 73.8077, radius_km=10, category="Vehicles", product_type="Rent", db=fake_db)
    assert veh_page.total == 1 and veh_page.items[0]["title"] == "Mid Bike"

    # Consume creation flash messages before asserting on rendered grid
    client.get("/my-products")

    # City & area filter works even for items without coordinates
    city_resp = client.get("/products?city=Pune&area=Kothrud")
    assert city_resp.status_code == 200
    assert b"Closest Lamp" in city_resp.data
    assert b"NoCoords Item" in city_resp.data
    assert b"Far Mumbai" not in city_resp.data


# ── 4. Invalid Radius & Geo Query Error Handling ───────────

def test_invalid_radius_and_geo_error_handling(client, fake_db):
    bad_r = client.get("/products?lat=18.5074&lng=73.8077&radius=999")
    assert bad_r.status_code == 200
    assert b"between" in bad_r.data

    # Simulate MongoDB error in $geoNear safely
    fake_db[COL_PRODUCTS].raise_on_aggregate = True
    pg, err = find_nearby_products(18.5074, 73.8077, radius_km=10, db=fake_db)
    assert pg.total == 0 and err is not None
    assert "temporarily unavailable" in err.lower()
