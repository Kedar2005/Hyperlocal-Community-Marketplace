"""Phase 11 test suite: Centralized notifications, grouping/idempotency,
ownership/IDOR checks, XSS escaping, real-time Socket.IO delivery to private
user rooms, triggers (messages, reviews, favorites), and legacy doc compatibility.
"""

from datetime import datetime, timezone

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
from app.services.message_service import get_or_create_conversation, send_message
from app.services.notification_service import (
    create_notification,
    get_unread_count,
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

    def find_one(self, query, projection=None):
        for d in self._docs:
            if _match(d, query):
                copy = dict(d)
                if projection:
                    for k, v in projection.items():
                        if v == 0:
                            copy.pop(k, None)
                return copy
        return None

    def find(self, query=None, projection=None):
        query = query or {}
        return _Cursor([dict(d) for d in self._docs if _match(d, query)])

    def insert_one(self, doc):
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return _Res(inserted_id=stored["_id"])

    def update_one(self, query, update):
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    _set_nested(d, k, v)
                for k, v in update.get("$inc", {}).items():
                    _set_nested(d, k, (_get_nested(d, k) or 0) + v)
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

    def count_documents(self, query):
        return sum(1 for d in self._docs if _match(d, query))

    def aggregate(self, pipeline):
        return iter([])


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


def _make_user(app, fake_db, email, name):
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
    c.post("/login", data={"email": email, "password": "Password123"})
    uid = str(fake_db[COL_USERS].find_one({"email": email})["_id"])
    return c, uid


# ── 1. Validation, Idempotency & Legacy Compatibility ──────

def test_create_validation_idempotency_and_legacy_read(app, fake_db):
    user_c, uid = _make_user(app, fake_db, "u@example.com", "User")

    assert create_notification("bad-id", "system", "Hi", "Body", db=fake_db)[0] is None
    assert create_notification(uid, "unknown_type", "Hi", "Body", db=fake_db)[0] is None
    assert create_notification(uid, "system", "", "Body", db=fake_db)[0] is None

    # Idempotent event_key prevents duplicate insert
    n1, _ = create_notification(uid, "system", "Alert", "First", event_key="evt:1", db=fake_db)
    n2, _ = create_notification(uid, "system", "Alert", "Dup", event_key="evt:1", db=fake_db)
    assert n1["id"] == n2["id"]
    assert fake_db[COL_NOTIFICATIONS].count_documents({}) == 1

    # Legacy Phase 10 doc (only user_id + message) remains visible!
    fake_db[COL_NOTIFICATIONS].insert_one(
        {
            "user_id": ObjectId(uid),
            "type": "listing",
            "title": "Legacy Notice",
            "message": "Old format still works",
            "link": "/my-products",
            "is_read": False,
            "created_at": datetime.now(timezone.utc),
        }
    )
    assert get_unread_count(uid, db=fake_db) == 2
    api = user_c.get("/notifications/api").get_json()
    assert api["unread_count"] == 2
    assert any(n["title"] == "Legacy Notice" and n["type"] == "product" for n in api["notifications"])


# ── 2. Triggers: Messaging (Privacy + Grouping), Reviews, Favorites ──

def test_triggers_for_messages_reviews_and_favorites(app, fake_db):
    seller_c, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")
    buyer_c, buyer_id = _make_user(app, fake_db, "buyer@example.com", "Buyer")

    seller_c.post(
        "/add-product",
        data={"title": "Guitar", "description": "d", "price": "3000", "category": "Other", "product_type": "Sell", "condition": "Good"},
        content_type="multipart/form-data",
    )
    pid = str(fake_db[COL_PRODUCTS].find_one({"title": "Guitar"})["_id"])

    # Two messages in same unread conversation group into ONE notification & never leak body!
    conv_id, _ = get_or_create_conversation(pid, buyer_id, db=fake_db)
    send_message(conv_id, buyer_id, "SECRET PRIVATE TEXT 12345", db=fake_db)
    send_message(conv_id, buyer_id, "ANOTHER SECRET TEXT 67890", db=fake_db)
    msg_notifs = list(fake_db[COL_NOTIFICATIONS].find({"recipient_id": ObjectId(seller_id), "type": "message"}))
    assert len(msg_notifs) == 1
    assert "SECRET PRIVATE TEXT" not in msg_notifs[0]["body"]
    assert "ANOTHER SECRET TEXT" not in msg_notifs[0]["body"]

    # Review triggers notification for seller
    buyer_c.post(f"/seller/{seller_id}/reviews", data={"rating": "5", "comment": "Great!"})
    assert fake_db[COL_NOTIFICATIONS].count_documents({"recipient_id": ObjectId(seller_id), "type": "review"}) == 1

    # Repeated favorite toggles do not spam owner
    buyer_c.post(f"/favorite/{pid}")
    buyer_c.post(f"/favorite/{pid}")
    buyer_c.post(f"/favorite/{pid}")
    assert fake_db[COL_NOTIFICATIONS].count_documents({"recipient_id": ObjectId(seller_id), "type": "favorite"}) == 1


# ── 3. IDOR Protection, Read/Delete Bulk Actions & XSS ─────

def test_ownership_idor_xss_and_bulk_actions(app, fake_db):
    user_a, uid_a = _make_user(app, fake_db, "a@example.com", "Alice")
    user_b, uid_b = _make_user(app, fake_db, "b@example.com", "Bob")

    notif, _ = create_notification(
        uid_a, "system", "XSS <script>alert(1)</script>", "Check <b>safe</b>", db=fake_db
    )
    nid = notif["id"]

    # Bob cannot read or delete Alice's notification (returns 404 to prevent enumeration)
    assert user_b.post(f"/notifications/{nid}/read", headers={"Accept": "application/json"}).status_code == 404
    assert user_b.post(f"/notifications/{nid}/delete", headers={"Accept": "application/json"}).status_code == 404
    assert get_unread_count(uid_a, db=fake_db) == 1

    # Alice sees HTML-escaped content
    page = user_a.get("/notifications")
    assert page.status_code == 200
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in page.data
    assert b"<script>alert(1)</script>" not in page.data

    # Mark read -> delete read clears only read items
    assert user_a.post(f"/notifications/{nid}/read", headers={"Accept": "application/json"}).status_code == 200
    assert get_unread_count(uid_a, db=fake_db) == 0
    user_a.post("/notifications/delete-read")
    assert fake_db[COL_NOTIFICATIONS].count_documents({"recipient_id": ObjectId(uid_a)}) == 0

    # Mark all read
    create_notification(uid_a, "system", "N1", "B1", db=fake_db)
    create_notification(uid_a, "system", "N2", "B2", db=fake_db)
    assert user_a.get("/notifications/unread-count").get_json()["unread_count"] == 2
    user_a.post("/notifications/read-all")
    assert get_unread_count(uid_a, db=fake_db) == 0

    # Unauthenticated access blocked
    anon = app.test_client()
    assert anon.get("/notifications", follow_redirects=False).status_code == 302
    assert anon.get("/notifications/api", headers={"Accept": "application/json"}).status_code == 401


# ── 4. Real-Time Socket.IO Private User Room Delivery ──────

def test_socketio_realtime_notification_isolation(app, fake_db):
    user_a, uid_a = _make_user(app, fake_db, "a@example.com", "Alice")
    user_b, uid_b = _make_user(app, fake_db, "b@example.com", "Bob")

    sio_a = socketio.test_client(app, flask_test_client=user_a)
    sio_b = socketio.test_client(app, flask_test_client=user_b)
    assert sio_a.is_connected() and sio_b.is_connected()
    sio_a.get_received()
    sio_b.get_received()

    # Push notification ONLY to Alice
    notif, _ = create_notification(
        uid_a, "system", "Private Alert", "Only Alice sees this", emit=True, db=fake_db
    )
    events_a = sio_a.get_received()
    events_b = sio_b.get_received()
    assert any(e["name"] == "new_notification" for e in events_a)
    assert any(e["name"] == "notification_count_updated" and e["args"][0]["unread_count"] == 1 for e in events_a)
    assert not any(e["name"] == "new_notification" for e in events_b)

    # Socket mark-read updates count cleanly
    sio_a.emit("notification_read", {"notification_id": notif["id"]})
    after = sio_a.get_received()
    assert any(e["name"] == "notification_count_updated" and e["args"][0]["unread_count"] == 0 for e in after)

    sio_a.disconnect()
    sio_b.disconnect()


# ── 5. CSRF Enforcement ────────────────────────────────────

def test_notification_csrf_enforced(fake_db, monkeypatch):
    monkeypatch.setattr("app.services.notification_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.auth_service.get_db", lambda: fake_db)

    class _CsrfCfg(Config):
        TESTING = True
        WTF_CSRF_ENABLED = True
        RATELIMIT_ENABLED = False

    capp = create_app(config_class=_CsrfCfg, init_database=False)
    capp.extensions["mongo_db"] = fake_db
    c = capp.test_client()
    assert c.post("/notifications/read-all").status_code == 400
