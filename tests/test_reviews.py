"""Phase 7 test suite: Reviews, ratings aggregation, ownership, XSS escaping,
reporting, seller profiles, and invalid ObjectId handling.
"""

import pytest
from bson import ObjectId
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
from app.services.review_service import get_seller_rating_summary


class _InsertResult:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class _ResultCount:
    def __init__(self, count):
        self.matched_count = count
        self.deleted_count = count


def _match(doc, query):
    for key, cond in query.items():
        val = doc.get(key)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == "$ne" and val == target:
                    return False
                if op == "$in" and val not in target:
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


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction=ASCENDING):
        self._docs.sort(
            key=lambda d: (d.get(key) is None, d.get(key)),
            reverse=(direction == DESCENDING),
        )
        return self

    def limit(self, n):
        self._docs = self._docs[:n]
        return self

    def __iter__(self):
        return iter(self._docs)


class _Col:
    def __init__(self, unique_tuples=()):
        self._docs = []
        self._unique = unique_tuples

    def find_one(self, query, projection=None):
        for d in self._docs:
            if _match(d, query):
                return _project(d, projection)
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        return _Cursor([_project(d, projection) for d in self._docs if _match(d, query)])

    def insert_one(self, doc):
        for fields in self._unique:
            key = tuple(doc.get(f) for f in fields)
            for existing in self._docs:
                if tuple(existing.get(f) for f in fields) == key:
                    raise DuplicateKeyError(f"Duplicate {fields}")
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return _InsertResult(stored["_id"])

    def update_one(self, query, update):
        for d in self._docs:
            if _match(d, query):
                if "$set" in update:
                    d.update(update["$set"])
                return _ResultCount(1)
        return _ResultCount(0)

    def delete_one(self, query):
        for idx, d in enumerate(self._docs):
            if _match(d, query):
                del self._docs[idx]
                return _ResultCount(1)
        return _ResultCount(0)

    def count_documents(self, query):
        return sum(1 for d in self._docs if _match(d, query))

    def aggregate(self, pipeline):
        docs = list(self._docs)
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if _match(d, stage["$match"])]
            elif "$group" in stage:
                gid = stage["$group"]["_id"]
                field = gid[1:] if isinstance(gid, str) and gid.startswith("$") else gid
                counts = {}
                for d in docs:
                    k = d.get(field)
                    counts[k] = counts.get(k, 0) + 1
                docs = [{"_id": k, "count": v} for k, v in counts.items()]
        return iter(docs)


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _Col(unique_tuples=(("email",),)),
            COL_PRODUCTS: _Col(),
            COL_FAVORITES: _Col(unique_tuples=(("user_id", "product_id"),)),
            COL_REVIEWS: _Col(unique_tuples=(("reviewer_id", "seller_id", "request_id"),)),
            COL_REPORTS: _Col(),
            COL_CONVERSATIONS: _Col(),
            COL_MESSAGES: _Col(),
            COL_NOTIFICATIONS: _Col(),
            COL_REQUESTS: _Col(),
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
        "app.services.notification_service.get_db",
        "app.services.request_service.get_db",
    ):
        monkeypatch.setattr(mod, lambda: fake_db)

    application = create_app(config_class=TestConfig, init_database=False)
    application.extensions["mongo_db"] = fake_db
    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _register_and_login(client, email, name="User"):
    client.post(
        "/register",
        data={
            "fullname": name,
            "email": email,
            "phone": "+91 9876543210",
            "domain": "Green Valley",
            "password": "Password123",
            "confirm_password": "Password123",
        },
    )
    client.post("/login", data={"email": email, "password": "Password123"})


def _get_uid(fake_db, email):
    return str(fake_db[COL_USERS].find_one({"email": email})["_id"])


# ── 1. Valid submission, XSS escaping & seller profile ─────

def test_valid_review_submission_and_xss_escaping(client, fake_db):
    _register_and_login(client, "seller@example.com", "Seller A")
    seller_id = _get_uid(fake_db, "seller@example.com")
    client.post("/logout")

    _register_and_login(client, "buyer@example.com", "Buyer One")
    resp = client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "5", "comment": "Great! <script>alert(1)</script>"},
        follow_redirects=False,
    )
    assert resp.status_code == 302

    doc = fake_db[COL_REVIEWS].find_one({"seller_id": ObjectId(seller_id)})
    assert doc is not None
    assert doc["rating"] == 5
    assert doc["status"] == "active"
    assert doc["is_verified_transaction"] is False

    # Seller profile shows escaped review and NEVER exposes email/phone
    prof = client.get(f"/seller/{seller_id}")
    assert prof.status_code == 200
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in prof.data
    assert b"<script>alert(1)</script>" not in prof.data
    assert b"seller@example.com" not in prof.data
    assert b"Unverified" in prof.data


# ── 2. Invalid ratings & empty comments ──────────────────────

@pytest.mark.parametrize(
    "rating,comment",
    [
        ("0", "Too low"),
        ("6", "Too high"),
        ("4.5", "Decimal not allowed"),
        ("abc", "Non-numeric"),
        ("", "Missing rating"),
        ("5", "   "),
    ],
)
def test_invalid_review_inputs_rejected(client, fake_db, rating, comment):
    _register_and_login(client, "seller@example.com", "Seller")
    seller_id = _get_uid(fake_db, "seller@example.com")
    client.post("/logout")

    _register_and_login(client, "buyer@example.com", "Buyer")
    client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": rating, "comment": comment},
    )
    assert fake_db[COL_REVIEWS].count_documents({}) == 0


# ── 3. Duplicate review & self-review prevention ───────────

def test_duplicate_and_self_review_prevented(client, fake_db):
    _register_and_login(client, "seller@example.com", "Seller")
    seller_id = _get_uid(fake_db, "seller@example.com")

    # Self-review blocked
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "5", "comment": "Me"})
    assert fake_db[COL_REVIEWS].count_documents({}) == 0
    client.post("/logout")

    # First review allowed, duplicate rejected
    _register_and_login(client, "buyer@example.com", "Buyer")
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "4", "comment": "Good"})
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "1", "comment": "Dup"})
    assert fake_db[COL_REVIEWS].count_documents({}) == 1
    assert fake_db[COL_REVIEWS].find_one({})["rating"] == 4


# ── 4. Edit, unauthorized edit, delete & rating recalc ─────

def test_review_edit_delete_and_rating_aggregation(client, fake_db):
    _register_and_login(client, "seller@example.com", "Seller")
    seller_id = _get_uid(fake_db, "seller@example.com")
    client.post("/logout")

    _register_and_login(client, "b1@example.com", "Buyer 1")
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "5", "comment": "Awesome"})
    rev_id = str(fake_db[COL_REVIEWS].find_one({"rating": 5})["_id"])
    client.post("/logout")

    _register_and_login(client, "b2@example.com", "Buyer 2")
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "3", "comment": "Okay"})

    # Unauthorized edit & delete by Buyer 2 blocked with 403
    assert client.get(f"/reviews/{rev_id}/edit").status_code == 403
    assert client.post(f"/reviews/{rev_id}/edit", data={"rating": "1", "comment": "Hack"}).status_code == 403
    assert client.post(f"/reviews/{rev_id}/delete").status_code == 403

    summary = get_seller_rating_summary(seller_id, db=fake_db)
    assert summary["total"] == 2
    assert summary["average"] == 4.0
    assert summary["distribution"] == {1: 0, 2: 0, 3: 1, 4: 0, 5: 1}
    client.post("/logout")

    # Buyer 1 edits review (5 -> 1): average drops (1+3)/2 = 2.0
    _register_and_login(client, "b1@example.com", "Buyer 1")
    client.post(f"/reviews/{rev_id}/edit", data={"rating": "1", "comment": "Changed mind"})
    summary2 = get_seller_rating_summary(seller_id, db=fake_db)
    assert summary2["average"] == 2.0
    assert summary2["distribution"][1] == 1 and summary2["distribution"][5] == 0

    seller_doc = fake_db[COL_USERS].find_one({"_id": ObjectId(seller_id)})
    assert seller_doc["rating_avg"] == 2.0 and seller_doc["rating_count"] == 2

    # Buyer 1 deletes review: average becomes 3.0, total 1
    client.post(f"/reviews/{rev_id}/delete")
    summary3 = get_seller_rating_summary(seller_id, db=fake_db)
    assert summary3["total"] == 1 and summary3["average"] == 3.0


# ── 5. Report review & invalid ObjectId handling ───────────

def test_report_review_and_invalid_ids(client, fake_db):
    _register_and_login(client, "seller@example.com", "Seller")
    seller_id = _get_uid(fake_db, "seller@example.com")
    client.post("/logout")

    _register_and_login(client, "b1@example.com", "Buyer 1")
    client.post(f"/seller/{seller_id}/reviews", data={"rating": "2", "comment": "Spammy"})
    rev_id = str(fake_db[COL_REVIEWS].find_one({})["_id"])

    # Cannot report own review
    client.post(f"/reviews/{rev_id}/report", data={"reason": "Spam or duplicate"})
    assert fake_db[COL_REPORTS].count_documents({}) == 0
    client.post("/logout")

    # Seller reports review; duplicate report prevented
    _register_and_login(client, "seller@example.com", "Seller")
    client.post(
        f"/reviews/{rev_id}/report",
        data={"reason": "Spam or duplicate", "details": "Suspicious text"},
    )
    client.post(
        f"/reviews/{rev_id}/report",
        data={"reason": "Spam or duplicate", "details": "Again"},
    )
    assert fake_db[COL_REPORTS].count_documents({}) == 1
    rep = fake_db[COL_REPORTS].find_one({})
    assert rep["target_type"] == "review"
    assert rep["status"] == "Open"

    # Invalid ObjectIds return 404
    assert client.get("/seller/bad-id").status_code == 404
    assert client.post("/seller/bad-id/reviews", data={"rating": "5", "comment": "x"}).status_code == 404
    assert client.get("/reviews/bad-id/edit").status_code == 404
    assert client.post("/reviews/bad-id/delete").status_code == 404
    assert client.post("/reviews/bad-id/report", data={"reason": "Other"}).status_code == 404
