"""Phase 10 test suite: Admin RBAC, dashboard stats, user suspension/reactivation,
product & review moderation, report management, audit logs, notifications,
Socket.IO suspension guard, and CSRF enforcement.
"""

import re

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
from app.extensions import socketio
from app.services.audit_service import log_admin_action
from app.services.message_service import get_or_create_conversation, send_message
from app.services.review_service import get_seller_rating_summary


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


class _Col:
    def __init__(self):
        self._docs = []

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
                    _set_nested(d, k, v)
                for k, v in update.get("$inc", {}).items():
                    _set_nested(d, k, (_get_nested(d, k) or 0) + v)
                for k, v in update.get("$push", {}).items():
                    cur = d.get(k)
                    if not isinstance(cur, list):
                        cur = []
                        d[k] = cur
                    cur.append(v)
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
        docs = list(self._docs)
        for stage in pipeline:
            if "$match" in stage:
                docs = [d for d in docs if _match(d, stage["$match"])]
            elif "$group" in stage:
                gid = stage["$group"]["_id"]
                buckets = {}
                for d in docs:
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
                docs = [
                    {"_id": dict(k) if isinstance(k, tuple) else k, "count": v}
                    for k, v in buckets.items()
                ]
        return iter(docs)


class _FakeDB:
    def __init__(self):
        self._cols = {
            name: _Col()
            for name in (
                COL_USERS,
                COL_PRODUCTS,
                COL_FAVORITES,
                COL_REVIEWS,
                COL_REPORTS,
                COL_CONVERSATIONS,
                COL_MESSAGES,
                COL_NOTIFICATIONS,
                COL_REQUESTS,
                COL_ADMIN_LOGS,
            )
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
        "app.services.audit_service.get_db",
        "app.services.admin_service.get_db",
        "app.services.moderation_service.get_db",
        "app.services.notification_service.get_db",
        "app.services.request_service.get_db",
    ):
        monkeypatch.setattr(mod, lambda: fake_db)

    application = create_app(config_class=TestConfig, init_database=False)
    application.extensions["mongo_db"] = fake_db
    return application


def _make_user(app, fake_db, email, name, role="user"):
    c = app.test_client()
    c.post(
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
    uid = fake_db[COL_USERS].find_one({"email": email})["_id"]
    if role == "admin":
        fake_db[COL_USERS].update_one({"_id": uid}, {"$set": {"role": "admin"}})
    c.post("/login", data={"email": email, "password": "Password123"})
    return c, str(uid)


# ── 1. RBAC & Invalid IDs & Spoofing ───────────────────────

def test_admin_rbac_and_invalid_ids(app, fake_db):
    anon = app.test_client()
    assert anon.get("/admin", follow_redirects=False).status_code == 302
    assert anon.get("/admin/audit-logs", follow_redirects=False).status_code == 302

    user_c, _ = _make_user(app, fake_db, "user@example.com", "Normal User")
    # Spoofing role via query/header/session attempt has zero effect
    assert user_c.get("/admin?role=admin").status_code == 403
    assert user_c.get("/admin/users").status_code == 403
    assert user_c.get("/admin/products").status_code == 403
    assert user_c.get("/admin/reviews").status_code == 403
    assert user_c.get("/admin/reports").status_code == 403
    assert user_c.get("/admin/audit-logs").status_code == 403

    admin_c, _ = _make_user(app, fake_db, "admin@example.com", "Site Admin", role="admin")
    assert admin_c.get("/admin").status_code == 200
    assert admin_c.get("/admin/users").status_code == 200
    assert admin_c.get("/admin/users/bad-id").status_code == 404
    assert admin_c.get("/admin/reports/bad-id").status_code == 404
    assert admin_c.post("/admin/products/bad-id/hide", data={"reason": "x"}).status_code == 404


# ── 2. User Suspension, Reactivation & Socket.IO Block ─────

def test_user_suspend_reactivate_and_guards(app, fake_db):
    admin_c, admin_id = _make_user(app, fake_db, "admin@example.com", "Admin", role="admin")
    user_c, user_id = _make_user(app, fake_db, "member@example.com", "Member")
    other_c, other_id = _make_user(app, fake_db, "other@example.com", "Other")

    # Cannot suspend self (last active admin)
    admin_c.post(f"/admin/users/{admin_id}/suspend", data={"reason": "oops"})
    assert fake_db[COL_USERS].find_one({"_id": ObjectId(admin_id)})["is_active"] is True

    # Create a listing & conversation before suspension
    user_c.post(
        "/add-product",
        data={"title": "Phone", "description": "d", "price": "5000", "category": "Electronics", "product_type": "Sell", "condition": "Good"},
        content_type="multipart/form-data",
    )
    pid = str(fake_db[COL_PRODUCTS].find_one({"title": "Phone"})["_id"])
    conv_id, _ = get_or_create_conversation(pid, other_id, db=fake_db)

    # Suspend user
    resp = admin_c.post(
        f"/admin/users/{user_id}/suspend",
        data={"reason": "Repeated spam"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    u = fake_db[COL_USERS].find_one({"_id": ObjectId(user_id)})
    assert u["is_active"] is False
    assert len(u["suspension_history"]) == 1
    assert u["suspension_history"][0]["action"] == "suspended"

    # Suspended user cannot access protected route, send messages, or open Socket.IO
    assert user_c.get("/dashboard", follow_redirects=False).status_code == 302
    _, msg_err = send_message(conv_id, user_id, "Trying while suspended", db=fake_db)
    assert msg_err is not None and "suspended" in msg_err.lower()

    user_c.post("/login", data={"email": "member@example.com", "password": "Password123"})
    sio = socketio.test_client(app, flask_test_client=user_c)
    assert sio.is_connected() is False

    # Notification & audit log created
    assert fake_db[COL_NOTIFICATIONS].count_documents({"user_id": ObjectId(user_id)}) == 1
    assert fake_db[COL_ADMIN_LOGS].count_documents({"action": "user_suspended"}) == 1

    # Reactivate preserves history
    admin_c.post(f"/admin/users/{user_id}/reactivate", data={"reason": "Issue resolved"})
    u2 = fake_db[COL_USERS].find_one({"_id": ObjectId(user_id)})
    assert u2["is_active"] is True
    assert len(u2["suspension_history"]) == 2
    assert fake_db[COL_ADMIN_LOGS].count_documents({"action": "user_reactivated"}) == 1


# ── 3. Product Moderation (Hide / Bypass Block / Restore) ──

def test_product_hide_excludes_public_and_restores(app, fake_db):
    admin_c, _ = _make_user(app, fake_db, "admin@example.com", "Admin", role="admin")
    seller_c, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")

    seller_c.post(
        "/add-product",
        data={"title": "Moderated Lamp", "description": "desc", "price": "400", "category": "Electronics", "product_type": "Sell", "condition": "Good"},
        content_type="multipart/form-data",
    )
    pid = str(fake_db[COL_PRODUCTS].find_one({"title": "Moderated Lamp"})["_id"])

    # Consume creation flash before asserting on public grid
    seller_c.get("/my-products")

    # Hide product
    admin_c.post(f"/admin/products/{pid}/hide", data={"reason": "Misleading listing"})
    assert fake_db[COL_PRODUCTS].find_one({"_id": ObjectId(pid)})["is_hidden"] is True
    assert fake_db[COL_PRODUCTS].find_one({"_id": ObjectId(pid)})["owner_id"] == ObjectId(seller_id)

    # Hidden product excluded from public discovery
    pub = seller_c.get("/products")
    assert b"Moderated Lamp" not in pub.data
    assert seller_c.get(f"/product/{pid}").status_code == 404

    # Owner cannot bypass moderation by editing hidden listing
    from app.services.product_service import update_product
    _, _, bypass_err = update_product(
        pid, seller_id,
        {"title": "Sneaky Edit", "description": "", "price": 1.0, "category": "Electronics", "product_type": "Sell", "condition": "Good", "status": "Available"},
        db=fake_db,
    )
    assert bypass_err is not None
    assert fake_db[COL_PRODUCTS].find_one({"_id": ObjectId(pid)})["title"] == "Moderated Lamp"
    assert fake_db[COL_PRODUCTS].find_one({"_id": ObjectId(pid)})["is_hidden"] is True

    # Restore product
    admin_c.post(f"/admin/products/{pid}/unhide", data={"reason": "Verified OK"})
    assert fake_db[COL_PRODUCTS].find_one({"_id": ObjectId(pid)})["is_hidden"] is False
    assert seller_c.get(f"/product/{pid}").status_code == 200


# ── 4. Review Moderation & Rating Recalculation ────────────

def test_review_moderation_recalculates_seller_rating(app, fake_db):
    admin_c, _ = _make_user(app, fake_db, "admin@example.com", "Admin", role="admin")
    _, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")
    b1_c, _ = _make_user(app, fake_db, "b1@example.com", "Buyer 1")
    b2_c, _ = _make_user(app, fake_db, "b2@example.com", "Buyer 2")

    b1_c.post(f"/seller/{seller_id}/reviews", data={"rating": "5", "comment": "Great"})
    b2_c.post(f"/seller/{seller_id}/reviews", data={"rating": "1", "comment": "Abusive review"})
    bad_rev = fake_db[COL_REVIEWS].find_one({"rating": 1})
    bad_rev_id = str(bad_rev["_id"])

    assert get_seller_rating_summary(seller_id, db=fake_db)["average"] == 3.0

    # Hide abusive review -> comment preserved, average jumps to 5.0
    admin_c.post(f"/admin/reviews/{bad_rev_id}/hide", data={"reason": "Harassment"})
    stored = fake_db[COL_REVIEWS].find_one({"_id": bad_rev["_id"]})
    assert stored["is_hidden"] is True
    assert stored["comment"] == "Abusive review"
    assert stored["rating"] == 1
    assert get_seller_rating_summary(seller_id, db=fake_db)["average"] == 5.0

    # Restore -> average drops back to 3.0
    admin_c.post(f"/admin/reviews/{bad_rev_id}/unhide", data={"reason": "Reviewed"})
    assert get_seller_rating_summary(seller_id, db=fake_db)["average"] == 3.0


# ── 5. Report Management, Audit Privacy & CSRF ─────────────

def test_report_management_audit_sanitization_and_csrf(app, fake_db):
    admin_c, admin_id = _make_user(app, fake_db, "admin@example.com", "Admin", role="admin")
    seller_c, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")
    b1_c, b1_id = _make_user(app, fake_db, "b1@example.com", "Buyer")

    b1_c.post(f"/seller/{seller_id}/reviews", data={"rating": "2", "comment": "Odd"})
    rev_id = str(fake_db[COL_REVIEWS].find_one({})["_id"])
    # Seller (non-author) reports Buyer's review
    seller_c.post(f"/reviews/{rev_id}/report", data={"reason": "Spam or duplicate", "details": "Check this"})
    rep_id = str(fake_db[COL_REPORTS].find_one({})["_id"])

    # Invalid status rejected
    bad_st = admin_c.post(f"/admin/reports/{rep_id}/status", data={"status": "magic"})
    assert bad_st.status_code == 400

    # Resolve report -> status history + reporter notified WITHOUT internal admin notes
    ok_st = admin_c.post(
        f"/admin/reports/{rep_id}/status",
        data={
            "status": "resolved",
            "admin_notes": "SECRET INTERNAL NOTE",
            "resolution": "Action completed.",
        },
        follow_redirects=False,
    )
    assert ok_st.status_code == 302
    rep = fake_db[COL_REPORTS].find_one({"_id": ObjectId(rep_id)})
    assert rep["status"] == "resolved"
    assert len(rep["status_history"]) == 1

    notif = fake_db[COL_NOTIFICATIONS].find_one({"user_id": ObjectId(seller_id)})
    assert notif is not None
    assert "SECRET INTERNAL NOTE" not in notif["message"]

    # Audit sanitizer strips forbidden keys
    log_admin_action(
        admin_id,
        "test_event",
        "user",
        seller_id,
        reason="check",
        metadata={"password_hash": "leak", "secret_key": "leak", "safe_key": "ok"},
        db=fake_db,
    )
    log_doc = fake_db[COL_ADMIN_LOGS].find_one({"action": "test_event"})
    assert "password_hash" not in log_doc["metadata"]
    assert "secret_key" not in log_doc["metadata"]
    assert log_doc["metadata"]["safe_key"] == "ok"

    # CSRF enforced on admin POST under default Config
    class _CsrfCfg(Config):
        TESTING = True
        WTF_CSRF_ENABLED = True
        RATELIMIT_ENABLED = False

    csrf_app = create_app(config_class=_CsrfCfg, init_database=False)
    csrf_app.extensions["mongo_db"] = fake_db
    c = csrf_app.test_client()
    assert c.post(f"/admin/reports/{rep_id}/status", data={"status": "resolved"}).status_code == 400
