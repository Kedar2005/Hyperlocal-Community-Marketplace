"""Phase 6 test suite: Products CRUD, search/filter/pagination, favorites,
dashboard stats, profile viewing/updating, ObjectId guards, and image uploads.

Runs completely isolated against an in-memory MongoDB double and tmp_path
uploads folder so existing uploads and production Atlas data are never touched.
"""

import io
import re

import pytest
from bson import ObjectId
from PIL import Image
from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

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
from app.utils.uploads import delete_image_file, save_image_upload


class _InsertResult:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class _UpdateResult:
    def __init__(self, matched_count):
        self.matched_count = matched_count


class _DeleteResult:
    def __init__(self, deleted_count):
        self.deleted_count = deleted_count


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
        else:
            if val != cond:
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


class _FakeCursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key_or_list, direction=ASCENDING):
        if isinstance(key_or_list, str):
            specs = [(key_or_list, direction)]
        else:
            specs = list(key_or_list)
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


class _FakeCollection:
    def __init__(self, unique_tuples=()):
        self._docs = []
        self._unique_tuples = unique_tuples

    def find_one(self, query, projection=None):
        for d in self._docs:
            if _match(d, query):
                return _project(d, projection)
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        return _FakeCursor([_project(d, projection) for d in self._docs if _match(d, query)])

    def insert_one(self, doc):
        for fields in self._unique_tuples:
            key = tuple(doc.get(f) for f in fields)
            if all(v is not None for v in key):
                for existing in self._docs:
                    if tuple(existing.get(f) for f in fields) == key:
                        raise DuplicateKeyError(f"Duplicate key for {fields}")
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return _InsertResult(stored["_id"])

    def update_one(self, query, update):
        for d in self._docs:
            if _match(d, query):
                if "$set" in update:
                    d.update(update["$set"])
                return _UpdateResult(1)
        return _UpdateResult(0)

    def delete_one(self, query):
        for idx, d in enumerate(self._docs):
            if _match(d, query):
                del self._docs[idx]
                return _DeleteResult(1)
        return _DeleteResult(0)

    def delete_many(self, query):
        before = len(self._docs)
        self._docs = [d for d in self._docs if not _match(d, query)]
        return _DeleteResult(before - len(self._docs))

    def count_documents(self, query):
        return sum(1 for d in self._docs if _match(d, query))

    def distinct(self, field, query=None):
        query = query or {}
        return list({d.get(field) for d in self._docs if _match(d, query) and d.get(field) is not None})

    def aggregate(self, pipeline):
        docs = list(self._docs)
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if _match(d, stage["$match"])]
            elif "$group" in stage:
                spec = stage["$group"]
                buckets = {}
                for d in docs:
                    gid = spec["_id"]
                    if isinstance(gid, str) and gid.startswith("$"):
                        key = d.get(gid[1:])
                    elif isinstance(gid, dict):
                        key = tuple(
                            (k, d.get(v[1:]) if isinstance(v, str) and v.startswith("$") else v)
                            for k, v in gid.items()
                        )
                    else:
                        key = gid
                    buckets[key] = buckets.get(key, 0) + 1
                out = []
                for key, count in buckets.items():
                    if isinstance(key, tuple):
                        id_val = dict(key)
                    else:
                        id_val = key
                    out.append({"_id": id_val, "count": count})
                docs = out
        return iter(docs)


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _FakeCollection(unique_tuples=(("email",),)),
            COL_PRODUCTS: _FakeCollection(),
            COL_FAVORITES: _FakeCollection(unique_tuples=(("user_id", "product_id"),)),
            COL_REVIEWS: _FakeCollection(),
            COL_REPORTS: _FakeCollection(),
            COL_CONVERSATIONS: _FakeCollection(),
            COL_MESSAGES: _FakeCollection(),
            COL_NOTIFICATIONS: _FakeCollection(),
            COL_REQUESTS: _FakeCollection(),
        }

    def __getitem__(self, name):
        return self._cols[name]


def _make_png_bytes(size=(64, 64), color=(37, 99, 235)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    buf.seek(0)
    return buf


@pytest.fixture
def fake_db():
    return _FakeDB()


@pytest.fixture
def app(fake_db, monkeypatch, tmp_path):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()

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

    class _LocalTestConfig(TestConfig):
        UPLOAD_FOLDER = str(upload_dir)
        ITEMS_PER_PAGE = 4

    class _MemGridFS:
        def __init__(self):
            self.files = {}

        def put(self, data, filename="", content_type="", metadata=None):
            from types import SimpleNamespace
            oid = ObjectId()
            self.files[oid] = SimpleNamespace(
                _data=bytes(data),
                content_type=content_type,
                filename=filename,
                metadata=metadata or {},
                read=lambda d=bytes(data): d,
            )
            return oid

        def get(self, oid):
            from gridfs.errors import NoFile
            if oid not in self.files:
                raise NoFile()
            return self.files[oid]

        def delete(self, oid):
            self.files.pop(oid, None)

    application = create_app(config_class=_LocalTestConfig, init_database=False)
    application.extensions["mongo_db"] = fake_db
    application.extensions["gridfs"] = _MemGridFS()
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _create_and_login(client, email="seller@example.com", name="Seller One", password="Password123"):
    client.post(
        "/register",
        data={
            "fullname": name,
            "email": email,
            "phone": "+91 9876543210",
            "domain": "Green Valley",
            "password": password,
            "confirm_password": password,
        },
    )
    resp = client.post("/login", data={"email": email, "password": password})
    assert resp.status_code == 302


def _add_product(client, **overrides):
    data = {
        "title": "Study Table",
        "description": "Solid wooden study desk in great shape",
        "price": "1500",
        "category": "Furniture",
        "product_type": "Sell",
        "condition": "Like New",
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


# ── 1. Product Creation, Listing, Details ──────────────────

def test_product_create_list_and_details(client, fake_db):
    _create_and_login(client)
    resp = _add_product(client, image=(_make_png_bytes(), "desk.png"))
    assert resp.status_code == 302

    doc = fake_db[COL_PRODUCTS].find_one({"title": "Study Table"})
    assert doc is not None
    assert doc["price"] == 1500.0
    assert doc["category"] == "Furniture"
    assert doc["condition"] == "Like New"
    assert doc["city"] == "Pune"
    assert doc["area"] == "Kothrud"
    assert doc["status"] == "Available"
    assert len(doc["images"]) == 1 and doc["images"][0].startswith("gridfs:")
    media_id = doc["images"][0].split(":", 1)[1]
    media_resp = client.get(f"/media/{media_id}")
    assert media_resp.status_code == 200 and media_resp.mimetype == "image/png"

    pid = str(doc["_id"])
    listing_resp = client.get("/products")
    assert listing_resp.status_code == 200
    assert b"Study Table" in listing_resp.data
    assert b"Kothrud, Pune" in listing_resp.data

    detail_resp = client.get(f"/product/{pid}")
    assert detail_resp.status_code == 200
    assert b"Solid wooden study desk" in detail_resp.data


# ── 2. Donate Forces Zero Price & Server Validation ────────

def test_donate_product_forces_zero_price(client, fake_db):
    _create_and_login(client)
    _add_product(client, title="Old Novels", category="Books", product_type="Donate", price="999")
    doc = fake_db[COL_PRODUCTS].find_one({"title": "Old Novels"})
    assert doc is not None
    assert doc["price"] == 0.0


def test_product_create_rejects_invalid_fields(client, fake_db):
    _create_and_login(client)
    bad = _add_product(client, title="", category="BadCat", product_type="Swap", price="-10")
    assert bad.status_code == 400
    assert fake_db[COL_PRODUCTS].count_documents({}) == 0


# ── 3. Product Edit, Delete & Ownership Enforcement ────────

def test_product_edit_and_delete_by_owner(client, fake_db):
    _create_and_login(client)
    _add_product(client)
    doc = fake_db[COL_PRODUCTS].find_one({"title": "Study Table"})
    pid = str(doc["_id"])

    edit_resp = client.post(
        f"/edit-product/{pid}",
        data={
            "title": "Study Table Updated",
            "description": "Updated desc",
            "price": "1200",
            "category": "Furniture",
            "product_type": "Sell",
            "condition": "Good",
            "status": "Reserved",
            "city": "Pune",
            "area": "Baner",
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert edit_resp.status_code == 302
    updated = fake_db[COL_PRODUCTS].find_one({"_id": doc["_id"]})
    assert updated["title"] == "Study Table Updated"
    assert updated["status"] == "Reserved"
    assert updated["area"] == "Baner"

    # Delete must be POST only
    assert client.get(f"/delete-product/{pid}").status_code == 405
    del_resp = client.post(f"/delete-product/{pid}", follow_redirects=False)
    assert del_resp.status_code == 302
    assert fake_db[COL_PRODUCTS].count_documents({}) == 0


def test_unauthorized_user_cannot_edit_or_delete_product(client, fake_db):
    _create_and_login(client, email="owner@example.com", name="Owner")
    _add_product(client)
    pid = str(fake_db[COL_PRODUCTS].find_one({"title": "Study Table"})["_id"])
    client.post("/logout")

    _create_and_login(client, email="other@example.com", name="Other")
    assert client.get(f"/edit-product/{pid}").status_code == 403
    assert client.post(f"/edit-product/{pid}", data={"title": "Hacked"}).status_code == 403
    assert client.post(f"/delete-product/{pid}").status_code == 403
    assert fake_db[COL_PRODUCTS].count_documents({}) == 1


# ── 4. Search, Filter, Sort & Pagination ───────────────────

def test_search_filter_sort_and_pagination(client, fake_db):
    _create_and_login(client)
    for i in range(6):
        _add_product(
            client,
            title=f"Bicycle {i}" if i < 3 else f"Laptop {i}",
            description="Great condition commuter" if i < 3 else "Fast coding laptop",
            price=str(1000 + i * 500),
            category="Vehicles" if i < 3 else "Electronics",
            product_type="Rent" if i == 0 else "Sell",
            city="Pune" if i % 2 == 0 else "Mumbai",
            area="Kothrud" if i % 2 == 0 else "Andheri",
        )

    # Consume creation flash messages before asserting on rendered grid
    client.get("/my-products")

    # Search by description
    r_search = client.get("/products?search=commuter")
    assert r_search.status_code == 200
    assert b"Bicycle 0" in r_search.data and b"Laptop 3" not in r_search.data

    # Filter by category & location
    r_cat = client.get("/products?category=Electronics&location=Andheri")
    assert b"Laptop 3" in r_cat.data and b"Bicycle" not in r_cat.data

    # Filter by type
    r_type = client.get("/products?product_type=Rent")
    assert b"Bicycle 0" in r_type.data and b"Bicycle 1" not in r_type.data

    # Pagination (ITEMS_PER_PAGE=4 -> page 1 has 4 items, page 2 has 2 items)
    p1 = client.get("/products?page=1&sort=price_low")
    p2 = client.get("/products?page=2&sort=price_low")
    assert p1.status_code == 200 and p2.status_code == 200
    assert b'Showing <strong style="color:var(--text-h)">4</strong>' in p1.data
    assert b'Showing <strong style="color:var(--text-h)">2</strong>' in p2.data


# ── 5. Favorites: Add, Duplicate Prevention, Remove ────────

def test_favorites_add_prevent_duplicate_and_remove(client, fake_db):
    _create_and_login(client, email="seller@example.com")
    _add_product(client, title="Camera Lens")
    pid = str(fake_db[COL_PRODUCTS].find_one({"title": "Camera Lens"})["_id"])

    # Owner cannot favorite own listing
    client.post(f"/favorite/{pid}")
    assert fake_db[COL_FAVORITES].count_documents({}) == 0
    client.post("/logout")

    # Buyer can favorite, duplicate rejected at service layer, then toggle removes
    _create_and_login(client, email="buyer@example.com", name="Buyer")
    from app.services.favorite_service import add_favorite

    buyer_id = fake_db[COL_USERS].find_one({"email": "buyer@example.com"})["_id"]
    ok1, _ = add_favorite(buyer_id, pid, db=fake_db)
    ok2, msg2 = add_favorite(buyer_id, pid, db=fake_db)
    assert ok1 is True
    assert ok2 is False and "already" in msg2.lower()
    assert fake_db[COL_FAVORITES].count_documents({}) == 1

    fav_page = client.get("/favorites")
    assert fav_page.status_code == 200
    assert b"Camera Lens" in fav_page.data

    # Toggle removes it
    client.post(f"/favorite/{pid}", data={"next": "/favorites"})
    assert fake_db[COL_FAVORITES].count_documents({}) == 0


# ── 6. Dashboard Stats (Real MongoDB Data) ─────────────────

def test_dashboard_shows_real_mongodb_stats(client, fake_db):
    _create_and_login(client)
    _add_product(client, title="Item Sell", product_type="Sell")
    _add_product(client, title="Item Rent", product_type="Rent")
    _add_product(client, title="Item Donate", product_type="Donate")
    rent_doc = fake_db[COL_PRODUCTS].find_one({"title": "Item Rent"})
    fake_db[COL_PRODUCTS].update_one({"_id": rent_doc["_id"]}, {"$set": {"status": "Rented"}})

    resp = client.get("/dashboard")
    assert resp.status_code == 200
    assert b"Item Sell" in resp.data
    assert b"Item Rent" in resp.data
    # 3 total, 2 available, 1 unavailable
    from app.services.dashboard_service import get_dashboard_summary

    uid = fake_db[COL_USERS].find_one({"email": "seller@example.com"})["_id"]
    summary = get_dashboard_summary(uid, db=fake_db)
    assert summary["total"] == 3
    assert summary["available_count"] == 2
    assert summary["unavailable_count"] == 1
    assert summary["sell_count"] == 1
    assert summary["rent_count"] == 1
    assert summary["donate_count"] == 1


# ── 7. Profile View & Update (Preserves Avatar/Password) ───

def test_profile_view_and_update(client, fake_db):
    _create_and_login(client)
    view_resp = client.get("/profile")
    assert view_resp.status_code == 200
    assert b"Seller One" in view_resp.data

    orig_hash = fake_db[COL_USERS].find_one({"email": "seller@example.com"})["password_hash"]
    upd_resp = client.post(
        "/edit-profile",
        data={
            "full_name": "Seller Updated",
            "phone": "+91 9111122222",
            "domain": "Sunrise Apartments",
            "city": "Pune",
            "area": "Wakad",
            "bio": "Trusted local seller.",
            "avatar": (_make_png_bytes((48, 48)), "avatar.png"),
        },
        content_type="multipart/form-data",
        follow_redirects=False,
    )
    assert upd_resp.status_code == 302
    user = fake_db[COL_USERS].find_one({"email": "seller@example.com"})
    assert user["full_name"] == "Seller Updated"
    assert user["city"] == "Pune"
    assert user["area"] == "Wakad"
    assert user["bio"] == "Trusted local seller."
    assert user["avatar"].startswith("gridfs:")
    assert user["password_hash"] == orig_hash  # password never disturbed

    # Updating bio without new avatar preserves existing avatar
    saved_avatar = user["avatar"]
    client.post(
        "/edit-profile",
        data={
            "full_name": "Seller Updated",
            "phone": "+91 9111122222",
            "domain": "Sunrise Apartments",
            "city": "Pune",
            "area": "Wakad",
            "bio": "Updated bio only.",
        },
        content_type="multipart/form-data",
    )
    assert fake_db[COL_USERS].find_one({"email": "seller@example.com"})["avatar"] == saved_avatar


# ── 8. Invalid ObjectId & Image Upload Validation ──────────

def test_invalid_object_id_returns_404(client):
    _create_and_login(client)
    assert client.get("/product/not-an-objectid").status_code == 404
    assert client.get("/edit-product/12345").status_code == 404
    assert client.post("/delete-product/bad-id").status_code == 404
    assert client.get("/contact/bad-id").status_code == 404


def test_image_upload_validation(monkeypatch, tmp_path):
    from gridfs.errors import NoFile

    class _FakeGridFS:
        def __init__(self):
            self.files = {}

        def put(self, data, filename="", content_type="", metadata=None):
            oid = ObjectId()
            self.files[oid] = (bytes(data), content_type, filename)
            return oid

        def get(self, oid):
            if oid not in self.files:
                raise NoFile()
            return self.files[oid]

        def delete(self, oid):
            self.files.pop(oid, None)

    class _FakeUpload:
        def __init__(self, filename, content):
            self.filename = filename
            self.stream = io.BytesIO(content)

    fake_fs = _FakeGridFS()
    monkeypatch.setattr("app.utils.uploads.get_gridfs", lambda db=None: fake_fs)

    folder = str(tmp_path / "up")
    # Disallowed extension
    name, err = save_image_upload(_FakeUpload("evil.svg", b"<svg></svg>"), folder)
    assert name is None and err is not None

    # Fake JPG containing plain text (magic-byte rejection!)
    name, err = save_image_upload(_FakeUpload("fake.jpg", b"not real image bytes"), folder)
    assert name is None and err is not None

    # Valid PNG accepted into GridFS & safely deletable
    png = _make_png_bytes().getvalue()
    name, err = save_image_upload(_FakeUpload("photo.png", png), folder)
    assert err is None and name.startswith("gridfs:") and len(fake_fs.files) == 1
    delete_image_file(name, folder)
    assert len(fake_fs.files) == 0
