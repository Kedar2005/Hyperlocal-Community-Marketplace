"""Phase 12 test suite: Product Request & Mutual Completion Lifecycle.

Covers:
- Purchase, rental, and donation request creation
- Server-side validation (auth, self-request, invalid/hidden/unavailable product,
  type mismatch, quantity, past/reversed rental dates, duplicate active request)
- Strict state machine transitions (accept, reject, cancel, mutual completion)
- Role authorization & IDOR protection (403 / 404)
- Atomic single-item reservation, competing accept blocking, rollback on race loss
- Rental date overlap prevention
- Phase 11 notifications + event_key idempotency
- Phase 8 conversation start/reuse integration
- Phase 7 request-linked review eligibility (completed only, unverified flag)
- Security (CSRF, XSS escaping, suspended user blocking, admin stats RBAC)
- Request API endpoint & pagination/filtering
"""

from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId
from pymongo import ASCENDING, DESCENDING

from app import create_app
from app.config import Config, TestConfig
from app.constants import (
    COL_ADMIN_LOGS,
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
from app.services.request_service import (
    accept_request,
    cancel_request,
    confirm_completion,
    create_request,
    reject_request,
)


def _get_nested(doc, dotted):
    cur = doc
    for p in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _set_nested(doc, dotted, val):
    parts = dotted.split(".")
    cur = doc
    for p in parts[:-1]:
        if p not in cur or not isinstance(cur[p], dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = val


def _unset_nested(doc, dotted):
    parts = dotted.split(".")
    cur = doc
    for p in parts[:-1]:
        if not isinstance(cur, dict) or p not in cur:
            return
        cur = cur[p]
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)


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
        val = _get_nested(doc, key) if "." in key else doc.get(key)
        if isinstance(cond, dict):
            for op, target in cond.items():
                if op == "$ne" and val == target:
                    return False
                if op == "$in" and val not in target:
                    return False
                if op == "$nin" and val in target:
                    return False
                if op == "$gte" and (val is None or val < target):
                    return False
                if op == "$lte" and (val is None or val > target):
                    return False
        elif val != cond:
            return False
    return True


class _Res:
    def __init__(self, count=0, inserted_id=None):
        self.matched_count = count
        self.modified_count = count
        self.deleted_count = count
        self.inserted_id = inserted_id


class _Cursor:
    def __init__(self, docs):
        self._docs = list(docs)

    def sort(self, key, direction=ASCENDING):
        if isinstance(key, list):
            for field, d in reversed(key):
                self._docs.sort(
                    key=lambda doc: (doc.get(field) is None, doc.get(field)),
                    reverse=(d == DESCENDING),
                )
            return self
        self._docs.sort(
            key=lambda d: (d.get(key) is None, d.get(key)),
            reverse=(direction == DESCENDING),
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


class _Col:
    def __init__(self):
        self._docs = []
        self._before_update_hook = None

    def find_one(self, query, projection=None):
        for d in self._docs:
            if _match(d, query):
                copy = dict(d)
                if projection:
                    if any(v == 1 for v in projection.values()):
                        kept = {"_id": copy["_id"]}
                        for k, v in projection.items():
                            if v == 1 and k in copy:
                                kept[k] = copy[k]
                        return kept
                    for k, v in projection.items():
                        if v == 0:
                            copy.pop(k, None)
                return copy
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        docs = [dict(d) for d in self._docs if _match(d, query)]
        return _Cursor(docs)

    def count_documents(self, query=None):
        query = query or {}
        return sum(1 for d in self._docs if _match(d, query))

    def insert_one(self, doc):
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        if "history" in stored and isinstance(stored["history"], list):
            stored["history"] = [dict(item) for item in stored["history"]]
        self._docs.append(stored)
        return _Res(inserted_id=stored["_id"])

    def update_one(self, query, update):
        if self._before_update_hook is not None:
            self._before_update_hook(query, update)
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    _set_nested(d, k, v)
                for k, v in update.get("$inc", {}).items():
                    _set_nested(d, k, (_get_nested(d, k) or 0) + v)
                for k in update.get("$unset", {}):
                    _unset_nested(d, k)
                for k, v in update.get("$push", {}).items():
                    arr = d.setdefault(k, [])
                    if isinstance(v, dict) and "$each" in v:
                        arr.extend(v["$each"])
                    else:
                        arr.append(v)
                return _Res(count=1)
        return _Res(count=0)

    def update_many(self, query, update):
        cnt = 0
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    _set_nested(d, k, v)
                cnt += 1
        return _Res(count=cnt)

    def delete_one(self, query):
        for i, d in enumerate(self._docs):
            if _match(d, query):
                del self._docs[i]
                return _Res(count=1)
        return _Res(count=0)

    def delete_many(self, query):
        before = len(self._docs)
        self._docs = [d for d in self._docs if not _match(d, query)]
        return _Res(count=before - len(self._docs))

    def aggregate(self, pipeline):
        docs = [dict(d) for d in self._docs]
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if _match(d, stage["$match"])]
            elif "$group" in stage:
                spec = stage["$group"]
                group_key = spec["_id"]
                buckets = {}
                for d in docs:
                    if isinstance(group_key, str) and group_key.startswith("$"):
                        raw_k = d.get(group_key[1:])
                        hash_k = raw_k
                    elif isinstance(group_key, dict):
                        resolved = {
                            fk: (d.get(fv[1:]) if isinstance(fv, str) and fv.startswith("$") else fv)
                            for fk, fv in group_key.items()
                        }
                        raw_k = resolved
                        hash_k = tuple(sorted(resolved.items()))
                    else:
                        raw_k = group_key
                        hash_k = group_key
                    if hash_k not in buckets:
                        buckets[hash_k] = {"_id": raw_k}
                        for field_name in spec:
                            if field_name != "_id":
                                buckets[hash_k][field_name] = 0
                    for field_name, expr in spec.items():
                        if field_name == "_id":
                            continue
                        if isinstance(expr, dict) and "$sum" in expr:
                            inc = expr["$sum"]
                            if inc == 1:
                                buckets[hash_k][field_name] += 1
                            elif isinstance(inc, str) and inc.startswith("$"):
                                buckets[hash_k][field_name] += d.get(inc[1:], 0)
                docs = list(buckets.values())
        return docs


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _Col(),
            COL_PRODUCTS: _Col(),
            COL_FAVORITES: _Col(),
            COL_REVIEWS: _Col(),
            COL_CONVERSATIONS: _Col(),
            COL_MESSAGES: _Col(),
            COL_NOTIFICATIONS: _Col(),
            COL_REQUESTS: _Col(),
            COL_REPORTS: _Col(),
            COL_ADMIN_LOGS: _Col(),
        }

    def __getitem__(self, name):
        return self._cols[name]


class _ReqTestConfig(TestConfig):
    RATELIMIT_ENABLED = False


class _ReqCsrfTestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = True
    RATELIMIT_ENABLED = False
    SESSION_COOKIE_SECURE = False
    SECRET_KEY = "test-csrf-secret-key-for-requests"


@pytest.fixture
def env(monkeypatch):
    fake_db = _FakeDB()
    for mod in (
        "app.database",
        "app.services.auth_service",
        "app.services.product_service",
        "app.services.favorite_service",
        "app.services.dashboard_service",
        "app.services.profile_service",
        "app.services.review_service",
        "app.services.message_service",
        "app.services.location_service",
        "app.services.admin_service",
        "app.services.moderation_service",
        "app.services.audit_service",
        "app.services.notification_service",
        "app.services.request_service",
    ):
        monkeypatch.setattr(f"{mod}.get_db", lambda db=fake_db: db)

    app = create_app(_ReqTestConfig)
    client = app.test_client()
    return app, client, fake_db


def _register_and_login(client, full_name, email, password="StrongPassword1!"):
    client.post("/logout")
    client.post(
        "/register",
        data={
            "full_name": full_name,
            "email": email,
            "password": password,
            "confirm_password": password,
            "phone": "9999999999",
            "domain": "Local",
        },
        follow_redirects=True,
    )
    client.post(
        "/login",
        data={"email": email, "password": password},
        follow_redirects=True,
    )


def _login(client, email, password="StrongPassword1!"):
    client.post("/logout")
    return client.post(
        "/login",
        data={"email": email, "password": password},
        follow_redirects=True,
    )


def _user_id(fake_db, email):
    return fake_db[COL_USERS].find_one({"email": email.lower()})["_id"]


def _seed_product(fake_db, owner_id, title="Bicycle", product_type="Sell", price=2500.0, status="Available", is_hidden=False):
    now = datetime.now(timezone.utc)
    doc = {
        "owner_id": owner_id,
        "title": title,
        "description": f"Great {title}",
        "price": price,
        "category": "Sports",
        "product_type": product_type,
        "condition": "Good",
        "city": "Kolhapur",
        "area": "Rajarampuri",
        "images": [],
        "status": status,
        "is_hidden": is_hidden,
        "created_at": now,
        "updated_at": now,
    }
    res = fake_db[COL_PRODUCTS].insert_one(doc)
    return res.inserted_id


def _future_date(days=2):
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")


def _past_date(days=2):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def test_purchase_rental_donation_creation_and_notifications(env):
    _, client, db = env
    _register_and_login(client, "Seller One", "seller1@example.com")
    seller_id = _user_id(db, "seller1@example.com")
    sale_id = _seed_product(db, seller_id, "Mountain Bike", "Sell", 4000.0)
    rent_id = _seed_product(db, seller_id, "Camping Tent", "Rent", 300.0)
    donate_id = _seed_product(db, seller_id, "Old Textbooks", "Donate", 0.0)

    _register_and_login(client, "Buyer One", "buyer1@example.com")
    buyer_id = _user_id(db, "buyer1@example.com")

    # Purchase request via route
    r1 = client.post(
        f"/requests/create/{sale_id}",
        data={"request_type": "purchase", "quantity": "1", "message": "Interested in buying!"},
        follow_redirects=False,
    )
    assert r1.status_code == 302
    assert "/requests/" in r1.headers["Location"]

    # Rental request via route
    r2 = client.post(
        f"/requests/create/{rent_id}",
        data={
            "request_type": "rental",
            "quantity": "1",
            "rental_start_date": _future_date(2),
            "rental_end_date": _future_date(5),
            "message": "Need for weekend trip.",
        },
        follow_redirects=False,
    )
    assert r2.status_code == 302

    # Donation request via route
    r3 = client.post(
        f"/requests/create/{donate_id}",
        data={"request_type": "donation", "quantity": "1", "message": "Would love these books."},
        follow_redirects=False,
    )
    assert r3.status_code == 302

    all_reqs = list(db[COL_REQUESTS].find({"buyer_id": buyer_id}))
    assert len(all_reqs) == 3
    types = {r["request_type"] for r in all_reqs}
    assert types == {"purchase", "rental", "donation"}
    assert all(r["status"] == "pending" for r in all_reqs)
    assert all(r["completion_status"] == "not_started" for r in all_reqs)
    assert all(len(r["history"]) == 1 and r["history"][0]["event"] == "created" for r in all_reqs)

    # Verify Phase 11 notifications sent to seller with event_key
    notifs = list(db[COL_NOTIFICATIONS].find({"recipient_id": seller_id}))
    assert len(notifs) == 3
    assert all(n["type"] == "request" for n in notifs)
    assert all(n["event_key"].startswith("req_new:") for n in notifs)

    # Duplicate active request blocked
    dup_req, dup_err = create_request(buyer_id, sale_id, "Trying again")
    assert dup_req is None
    assert "already have an active request" in dup_err

    # Product details page renders cleanly
    pd = client.get(f"/product/{sale_id}")
    assert pd.status_code == 200

    # Sent requests page & API endpoint work
    sent_page = client.get("/requests/sent")
    assert sent_page.status_code == 200
    assert b"Mountain Bike" in sent_page.data
    api_resp = client.get("/requests/api?direction=sent&status=pending")
    assert api_resp.status_code == 200
    api_json = api_resp.get_json()
    assert api_json["total"] == 3


def test_request_creation_validation_guards(env):
    _, client, db = env
    _register_and_login(client, "Seller V", "sv@example.com")
    seller_id = _user_id(db, "sv@example.com")
    avail_sale = _seed_product(db, seller_id, "Desk Lamp", "Sell", 500.0)
    avail_rent = _seed_product(db, seller_id, "Drill Machine", "Rent", 200.0)
    hidden_prod = _seed_product(db, seller_id, "Hidden Item", "Sell", 100.0, is_hidden=True)
    reserved_prod = _seed_product(db, seller_id, "Reserved Item", "Sell", 100.0, status="Reserved")
    sold_prod = _seed_product(db, seller_id, "Sold Item", "Sell", 100.0, status="Sold")

    # Unauthenticated blocked
    client.post("/logout")
    unauth = client.post(f"/requests/create/{avail_sale}", data={"message": "hi"})
    assert unauth.status_code == 302
    assert "/login" in unauth.headers["Location"]

    # Invalid ObjectId -> 404
    _login(client, "sv@example.com")
    assert client.post("/requests/create/not-an-id", data={}).status_code == 404

    # Self-request blocked
    res, err = create_request(seller_id, avail_sale, "My own item")
    assert res is None and "own listing" in err

    _register_and_login(client, "Buyer V", "bv@example.com")
    buyer_id = _user_id(db, "bv@example.com")

    # Hidden / Reserved / Sold blocked
    assert create_request(buyer_id, hidden_prod)[0] is None
    assert "unavailable" in create_request(buyer_id, reserved_prod)[1]
    assert "unavailable" in create_request(buyer_id, sold_prod)[1]

    # Nonexistent product blocked
    assert create_request(buyer_id, ObjectId())[0] is None

    # Type mismatch blocked
    res, err = create_request(buyer_id, avail_sale, expected_type="rental")
    assert res is None and "does not match" in err

    # Invalid quantities blocked
    for bad_qty in ("0", "2", "abc", "-1"):
        res, err = create_request(buyer_id, avail_sale, raw_quantity=bad_qty)
        assert res is None and err

    # Message length exceeded
    res, err = create_request(buyer_id, avail_sale, buyer_message="x" * 1001)
    assert res is None and "1,000" in err

    # Rental date validation
    assert create_request(buyer_id, avail_rent, raw_start_date="", raw_end_date=_future_date(3))[0] is None
    assert create_request(buyer_id, avail_rent, raw_start_date=_past_date(1), raw_end_date=_future_date(3))[0] is None
    assert create_request(buyer_id, avail_rent, raw_start_date=_future_date(5), raw_end_date=_future_date(2))[0] is None
    assert create_request(buyer_id, avail_rent, raw_start_date="bad-date", raw_end_date=_future_date(3))[0] is None

    # Suspended user blocked
    db[COL_USERS].update_one({"_id": buyer_id}, {"$set": {"is_active": False}})
    res, err = create_request(buyer_id, avail_sale)
    assert res is None and "inactive" in err


def test_state_machine_authorization_and_competing_accept(env):
    _, client, db = env
    _register_and_login(client, "Seller S", "ss@example.com")
    seller_id = _user_id(db, "ss@example.com")
    prod_id = _seed_product(db, seller_id, "Camera", "Sell", 15000.0)

    _register_and_login(client, "Buyer A", "ba@example.com")
    buyer_a = _user_id(db, "ba@example.com")
    _register_and_login(client, "Buyer B", "bb@example.com")
    buyer_b = _user_id(db, "bb@example.com")
    _register_and_login(client, "Stranger", "stranger@example.com")
    stranger_id = _user_id(db, "stranger@example.com")

    req_a, _ = create_request(buyer_a, prod_id, "First buyer")
    req_b, _ = create_request(buyer_b, prod_id, "Second buyer")

    # Buyer cannot accept or reject; seller cannot cancel
    assert accept_request(req_a["id"], buyer_a)[1] == "Forbidden"
    assert reject_request(req_a["id"], buyer_a)[1] == "Forbidden"
    assert cancel_request(req_a["id"], seller_id)[1] == "Forbidden"

    # Unrelated user gets 403 on HTTP routes & details
    assert client.get(f"/requests/{req_a['id']}").status_code == 403
    assert client.post(f"/requests/{req_a['id']}/accept").status_code == 403
    assert client.post(f"/requests/{req_a['id']}/reject").status_code == 403
    assert client.post(f"/requests/{req_a['id']}/cancel").status_code == 403
    assert client.post(f"/requests/{req_a['id']}/confirm-completion").status_code == 403
    assert client.get("/requests/bad-object-id").status_code == 404

    # Seller accepts req_a -> product becomes Reserved
    ok, msg = accept_request(req_a["id"], seller_id, "Meet at 5pm")
    assert ok is True
    assert db[COL_PRODUCTS].find_one({"_id": prod_id})["status"] == "Reserved"
    assert db[COL_REQUESTS].find_one({"_id": req_a["_id"]})["status"] == "accepted"

    # Competing accept for req_b MUST fail because product is Reserved
    ok2, msg2 = accept_request(req_b["id"], seller_id)
    assert ok2 is False
    assert "no longer available" in msg2

    # Repeated transitions fail
    assert accept_request(req_a["id"], seller_id)[0] is False
    assert reject_request(req_a["id"], seller_id)[0] is False
    assert cancel_request(req_a["id"], buyer_a)[0] is False

    # Seller can still reject pending req_b; buyer cannot accept it later
    ok_rej, _ = reject_request(req_b["id"], seller_id, "Already reserved")
    assert ok_rej is True
    assert accept_request(req_b["id"], seller_id)[0] is False

    # Buyer cancel flow on separate listing
    prod_c = _seed_product(db, seller_id, "Headphones", "Sell", 1200.0)
    req_c, _ = create_request(buyer_a, prod_c, "Maybe")
    ok_c, _ = cancel_request(req_c["id"], buyer_a)
    assert ok_c is True
    assert db[COL_REQUESTS].find_one({"_id": req_c["_id"]})["status"] == "cancelled"
    assert accept_request(req_c["id"], seller_id)[0] is False

    # Stranger still denied by service
    assert confirm_completion(req_a["id"], stranger_id)[1] == "Forbidden"

    # Check notifications emitted for accept / reject / cancel
    buyer_a_notifs = list(db[COL_NOTIFICATIONS].find({"recipient_id": buyer_a}))
    assert any(n["event_key"] == f"req_accept:{req_a['id']}" for n in buyer_a_notifs)
    buyer_b_notifs = list(db[COL_NOTIFICATIONS].find({"recipient_id": buyer_b}))
    assert any(n["event_key"] == f"req_reject:{req_b['id']}" for n in buyer_b_notifs)
    seller_notifs = list(db[COL_NOTIFICATIONS].find({"recipient_id": seller_id}))
    assert any(n["event_key"] == f"req_cancel:{req_c['id']}" for n in seller_notifs)


def test_accept_rollback_on_concurrent_request_change(env):
    _, client, db = env
    _register_and_login(client, "Seller R", "sr@example.com")
    seller_id = _user_id(db, "sr@example.com")
    prod_id = _seed_product(db, seller_id, "Guitar", "Sell", 6000.0)
    _register_and_login(client, "Buyer R", "br@example.com")
    buyer_id = _user_id(db, "br@example.com")

    req_doc, _ = create_request(buyer_id, prod_id, "Buy guitar")

    # Simulate race: buyer cancels right after product reservation succeeds
    triggered = {"done": False}

    def _hook(query, update):
        if (
            not triggered["done"]
            and query.get("_id") == req_doc["_id"]
            and query.get("status") == "pending"
        ):
            triggered["done"] = True
            stored = db[COL_REQUESTS].find_one({"_id": req_doc["_id"]})
            for d in db[COL_REQUESTS]._docs:
                if d["_id"] == stored["_id"]:
                    d["status"] = "cancelled"

    db[COL_REQUESTS]._before_update_hook = _hook
    try:
        ok, msg = accept_request(req_doc["id"], seller_id)
    finally:
        db[COL_REQUESTS]._before_update_hook = None

    assert ok is False
    assert "status already changed" in msg
    # Product MUST have been rolled back to Available!
    assert db[COL_PRODUCTS].find_one({"_id": prod_id})["status"] == "Available"


def test_mutual_completion_product_final_status_and_reviews(env):
    _, client, db = env
    _register_and_login(client, "Seller M", "sm@example.com")
    seller_id = _user_id(db, "sm@example.com")
    sale_id = _seed_product(db, seller_id, "Laptop", "Sell", 30000.0)
    rent_id = _seed_product(db, seller_id, "Projector", "Rent", 500.0)
    donate_id = _seed_product(db, seller_id, "Winter Coat", "Donate", 0.0)

    _register_and_login(client, "Buyer M", "bm@example.com")
    buyer_id = _user_id(db, "bm@example.com")

    req_sale, _ = create_request(buyer_id, sale_id, "Buying laptop")
    req_rent, _ = create_request(
        buyer_id,
        rent_id,
        "Weekend event",
        raw_start_date=_future_date(2),
        raw_end_date=_future_date(4),
    )
    req_donate, _ = create_request(buyer_id, donate_id, "Thank you!")

    # Review blocked while pending
    r_pend = client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "5", "comment": "Too early", "request_id": req_sale["id"], "product_id": str(sale_id)},
        follow_redirects=True,
    )
    assert b"both parties confirm completion" in r_pend.data
    assert db[COL_REVIEWS].count_documents({}) == 0

    # Accept all 3
    assert accept_request(req_sale["id"], seller_id)[0] is True
    assert accept_request(req_rent["id"], seller_id)[0] is True
    assert accept_request(req_donate["id"], seller_id)[0] is True

    # Buyer confirms sale alone -> stays accepted (awaiting_seller)
    ok_b, _ = confirm_completion(req_sale["id"], buyer_id)
    assert ok_b is True
    mid = db[COL_REQUESTS].find_one({"_id": req_sale["_id"]})
    assert mid["status"] == "accepted"
    assert mid["completion_status"] == "awaiting_seller"
    assert mid["buyer_completed_at"] is not None
    assert mid["seller_completed_at"] is None
    assert db[COL_PRODUCTS].find_one({"_id": sale_id})["status"] == "Reserved"

    # Repeated confirmation blocked
    assert confirm_completion(req_sale["id"], buyer_id)[0] is False

    # Review still blocked while only 1 party confirmed
    r_half = client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "5", "comment": "Still half", "request_id": req_sale["id"], "product_id": str(sale_id)},
        follow_redirects=True,
    )
    assert b"both parties confirm completion" in r_half.data

    # Seller confirms sale -> NOW completed + product Sold
    ok_s, _ = confirm_completion(req_sale["id"], seller_id)
    assert ok_s is True
    done = db[COL_REQUESTS].find_one({"_id": req_sale["_id"]})
    assert done["status"] == "completed"
    assert done["completion_status"] == "completed"
    assert done["completed_at"] is not None
    assert db[COL_PRODUCTS].find_one({"_id": sale_id})["status"] == "Sold"

    # Cannot cancel completed request
    assert cancel_request(req_sale["id"], buyer_id)[0] is False

    # Seller confirms rent first -> awaiting_buyer, then buyer completes -> Rented
    assert confirm_completion(req_rent["id"], seller_id)[0] is True
    assert db[COL_REQUESTS].find_one({"_id": req_rent["_id"]})["completion_status"] == "awaiting_buyer"
    assert confirm_completion(req_rent["id"], buyer_id)[0] is True
    assert db[COL_PRODUCTS].find_one({"_id": rent_id})["status"] == "Rented"

    # Both confirm donation -> Donated
    assert confirm_completion(req_donate["id"], buyer_id)[0] is True
    assert confirm_completion(req_donate["id"], seller_id)[0] is True
    assert db[COL_PRODUCTS].find_one({"_id": donate_id})["status"] == "Donated"

    # Request-linked review now ALLOWED (keeps is_verified_transaction=False)
    r_ok = client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "5", "comment": "Smooth handover!", "request_id": req_sale["id"], "product_id": str(sale_id)},
        follow_redirects=True,
    )
    assert r_ok.status_code == 200
    rev = db[COL_REVIEWS].find_one({"request_id": req_sale["_id"]})
    assert rev is not None
    assert rev["is_verified_transaction"] is False
    assert rev["rating"] == 5

    # Duplicate review for same completed request blocked
    client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "4", "comment": "Again", "request_id": req_sale["id"], "product_id": str(sale_id)},
        follow_redirects=True,
    )
    assert db[COL_REVIEWS].count_documents({"request_id": req_sale["_id"]}) == 1

    # Unrelated user cannot review that completed request
    _register_and_login(client, "Other U", "otheru@example.com")
    r_other = client.post(
        f"/seller/{seller_id}/reviews",
        data={"rating": "1", "comment": "Fake", "request_id": req_sale["id"], "product_id": str(sale_id)},
        follow_redirects=True,
    )
    assert b"did not participate" in r_other.data

    # Mutual completion notifications exist
    done_notifs = list(
        db[COL_NOTIFICATIONS].find({"event_key": f"req_done:{req_sale['id']}:{buyer_id}"})
    )
    assert len(done_notifs) == 1

    # Messaging integration from request works
    _login(client, "bm@example.com")
    msg_start = client.post(f"/messages/start/{sale_id}", follow_redirects=False)
    assert msg_start.status_code == 302
    assert "/messages/" in msg_start.headers["Location"]


def test_rental_overlap_detection_and_xss_and_admin_stats(env):
    _, client, db = env
    _register_and_login(client, "Seller X", "sx@example.com")
    seller_id = _user_id(db, "sx@example.com")
    rent_id = _seed_product(db, seller_id, "DSLR Lens", "Rent", 400.0)

    _register_and_login(client, "Buyer X", "bx@example.com")
    buyer_x = _user_id(db, "bx@example.com")

    # XSS payload safely escaped on request details & lists
    xss_msg = "<script>alert('xss')</script>"
    req1, _ = create_request(
        buyer_x,
        rent_id,
        buyer_message=xss_msg,
        raw_start_date=_future_date(3),
        raw_end_date=_future_date(6),
    )
    details_html = client.get(f"/requests/{req1['id']}").data.decode("utf-8")
    assert "<script>alert('xss')</script>" not in details_html
    assert "&lt;script&gt;alert" in details_html

    # Seller accepts req1 -> overlap blocks a new request for overlapping dates
    assert accept_request(req1["id"], seller_id)[0] is True

    # Reset product status temporarily to test _has_rental_overlap directly
    db[COL_PRODUCTS].update_one({"_id": rent_id}, {"$set": {"status": "Available"}})
    _register_and_login(client, "Buyer Y", "by@example.com")
    buyer_y = _user_id(db, "by@example.com")
    overlap_req, overlap_err = create_request(
        buyer_y,
        rent_id,
        raw_start_date=_future_date(5),
        raw_end_date=_future_date(8),
    )
    assert overlap_req is None
    assert "overlap" in overlap_err

    # Dashboard shows real request counts
    _login(client, "sx@example.com")
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert b"DSLR Lens" in dash.data

    # Received requests page works
    recv = client.get("/requests/received")
    assert recv.status_code == 200
    assert b"DSLR Lens" in recv.data

    # Non-admin blocked from admin dashboard
    assert client.get("/admin/").status_code == 403

    # Admin sees real total_requests / pending_requests
    db[COL_USERS].update_one({"_id": seller_id}, {"$set": {"role": "admin"}})
    admin_dash = client.get("/admin/")
    assert admin_dash.status_code == 200
    assert b"Requests (0 pending)" in admin_dash.data


def test_csrf_enforced_on_request_post(monkeypatch):
    fake_db = _FakeDB()
    for mod in (
        "app.database",
        "app.services.auth_service",
        "app.services.product_service",
        "app.services.favorite_service",
        "app.services.dashboard_service",
        "app.services.profile_service",
        "app.services.review_service",
        "app.services.message_service",
        "app.services.location_service",
        "app.services.admin_service",
        "app.services.moderation_service",
        "app.services.audit_service",
        "app.services.notification_service",
        "app.services.request_service",
    ):
        monkeypatch.setattr(f"{mod}.get_db", lambda db=fake_db: db)

    app = create_app(_ReqCsrfTestConfig)
    client = app.test_client()
    r = client.post(f"/requests/create/{ObjectId()}", data={"message": "no csrf"})
    assert r.status_code == 400
