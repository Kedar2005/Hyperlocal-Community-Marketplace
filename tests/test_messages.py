"""Phase 8 test suite: Real-time buyer-seller messaging (HTTP + Flask-SocketIO).

Covers conversation creation/reuse, message persistence, real-time broadcasts,
participant authorization, invalid IDs, empty/long message validation, unread
counts, mark-as-read, history pagination, Socket.IO auth & room isolation,
rate limiting, and XSS-safe rendering.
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
    MAX_MESSAGE_LEN,
)
from app.extensions import socketio
from app.services.message_service import (
    MESSAGE_RATE_LIMIT,
    get_total_unread_count,
    list_messages,
    reset_rate_limits,
    send_message,
)


class _InsertRes:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class _CountRes:
    def __init__(self, count):
        self.matched_count = count
        self.modified_count = count


def _get_nested(doc, dotted):
    parts = dotted.split(".")
    cur = doc
    for p in parts:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)
    return cur


def _set_nested(doc, dotted, value):
    parts = dotted.split(".")
    cur = doc
    for p in parts[:-1]:
        if p not in cur or not isinstance(cur[p], dict):
            cur[p] = {}
        cur = cur[p]
    cur[parts[-1]] = value


def _match(doc, query):
    for key, cond in query.items():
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

    def skip(self, n):
        self._docs = self._docs[n:]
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
        return _InsertRes(stored["_id"])

    def update_one(self, query, update):
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    _set_nested(d, k, v)
                for k, v in update.get("$inc", {}).items():
                    cur = _get_nested(d, k) or 0
                    _set_nested(d, k, cur + v)
                return _CountRes(1)
        return _CountRes(0)

    def update_many(self, query, update):
        cnt = 0
        for d in self._docs:
            if _match(d, query):
                for k, v in update.get("$set", {}).items():
                    _set_nested(d, k, v)
                cnt += 1
        return _CountRes(cnt)

    def count_documents(self, query):
        return sum(1 for d in self._docs if _match(d, query))

    def aggregate(self, pipeline):
        return iter([])


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _Col(unique_tuples=(("email",),)),
            COL_PRODUCTS: _Col(),
            COL_FAVORITES: _Col(unique_tuples=(("user_id", "product_id"),)),
            COL_REVIEWS: _Col(unique_tuples=(("reviewer_id", "seller_id", "request_id"),)),
            COL_REPORTS: _Col(),
            COL_CONVERSATIONS: _Col(unique_tuples=(("product_id", "buyer_id", "seller_id"),)),
            COL_MESSAGES: _Col(),
            COL_NOTIFICATIONS: _Col(),
            COL_REQUESTS: _Col(),
        }

    def __getitem__(self, name):
        return self._cols[name]


@pytest.fixture
def fake_db():
    reset_rate_limits()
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


def _make_product(client, fake_db, title="Desk Lamp"):
    client.post(
        "/add-product",
        data={
            "title": title,
            "description": "Bright LED lamp",
            "price": "500",
            "category": "Electronics",
            "product_type": "Sell",
            "condition": "Good",
        },
        content_type="multipart/form-data",
    )
    return str(fake_db[COL_PRODUCTS].find_one({"title": title})["_id"])


# ── 1. Start & Reuse Conversation, Self-Message Block ──────

def test_start_and_reuse_conversation(app, fake_db):
    seller_c, _ = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)

    # Seller cannot message self
    seller_c.post(f"/messages/start/{pid}")
    assert fake_db[COL_CONVERSATIONS].count_documents({}) == 0

    buyer_c, _ = _make_user(app, fake_db, "buyer@example.com", "Buyer")
    r1 = buyer_c.post(f"/messages/start/{pid}", follow_redirects=False)
    r2 = buyer_c.post(f"/messages/start/{pid}", follow_redirects=False)
    assert r1.status_code == 302 and r2.status_code == 302
    assert r1.headers["Location"] == r2.headers["Location"]
    assert fake_db[COL_CONVERSATIONS].count_documents({}) == 1


# ── 2. Message Persistence, Unread Count & Mark as Read ────

def test_send_persist_unread_and_mark_read(app, fake_db):
    seller_c, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)
    buyer_c, buyer_id = _make_user(app, fake_db, "buyer@example.com", "Buyer")

    loc = buyer_c.post(f"/messages/start/{pid}", follow_redirects=False).headers["Location"]
    conv_id = loc.rsplit("/", 1)[-1]

    resp = buyer_c.post(
        f"/messages/{conv_id}/send",
        json={"message": "Hi, is this <script>alert(1)</script> still available?"},
    )
    assert resp.status_code == 201
    assert fake_db[COL_MESSAGES].count_documents({}) == 1
    assert get_total_unread_count(seller_id, db=fake_db) == 1
    assert get_total_unread_count(buyer_id, db=fake_db) == 0

    # Seller opens conversation -> HTML escapes script, marks read, resets unread to 0
    page = seller_c.get(f"/messages/{conv_id}")
    assert page.status_code == 200
    assert b"&lt;script&gt;alert(1)&lt;/script&gt;" in page.data
    assert b"<script>alert(1)</script>" not in page.data
    assert get_total_unread_count(seller_id, db=fake_db) == 0

    # Contact page does not leak seller email/phone
    contact = buyer_c.get(f"/contact/{pid}")
    assert contact.status_code == 200
    assert b"seller@example.com" not in contact.data
    assert b"9876543210" not in contact.data


# ── 3. Authorization & Invalid Conversation ID ─────────────

def test_unauthorized_access_and_invalid_ids(app, fake_db):
    seller_c, _ = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)
    buyer_c, _ = _make_user(app, fake_db, "buyer@example.com", "Buyer")
    intruder_c, _ = _make_user(app, fake_db, "intruder@example.com", "Intruder")

    conv_id = buyer_c.post(f"/messages/start/{pid}").headers["Location"].rsplit("/", 1)[-1]

    assert intruder_c.get(f"/messages/{conv_id}").status_code == 403
    assert intruder_c.get(f"/messages/{conv_id}/history").status_code == 403
    assert intruder_c.post(f"/messages/{conv_id}/send", json={"message": "Hi"}).status_code == 403
    assert intruder_c.post(f"/messages/{conv_id}/read").status_code == 403

    assert buyer_c.get("/messages/not-an-id").status_code == 404
    assert buyer_c.get("/messages/not-an-id/history").status_code == 404
    assert buyer_c.post("/messages/not-an-id/send", json={"message": "Hi"}).status_code == 404


# ── 4. Empty, Length Validation & Rate Limiting ────────────

def test_message_validation_and_rate_limit(app, fake_db):
    seller_c, _ = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)
    buyer_c, buyer_id = _make_user(app, fake_db, "buyer@example.com", "Buyer")
    conv_id = buyer_c.post(f"/messages/start/{pid}").headers["Location"].rsplit("/", 1)[-1]

    assert buyer_c.post(f"/messages/{conv_id}/send", json={"message": "   "}).status_code == 400
    assert buyer_c.post(f"/messages/{conv_id}/send", json={"message": "x" * (MAX_MESSAGE_LEN + 1)}).status_code == 400

    # Rate limit enforcement
    for i in range(MESSAGE_RATE_LIMIT):
        msg, err = send_message(conv_id, buyer_id, f"msg {i}", db=fake_db)
        assert err is None and msg is not None
    blocked, err = send_message(conv_id, buyer_id, "one too many", db=fake_db)
    assert blocked is None and "too quickly" in err


# ── 5. Conversation History Pagination ─────────────────────

def test_conversation_history_pagination(app, fake_db):
    seller_c, _ = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)
    buyer_c, buyer_id = _make_user(app, fake_db, "buyer@example.com", "Buyer")
    conv_id = buyer_c.post(f"/messages/start/{pid}").headers["Location"].rsplit("/", 1)[-1]

    for i in range(6):
        send_message(conv_id, buyer_id, f"Message {i}", db=fake_db)

    page1, err1 = list_messages(conv_id, buyer_id, page=1, per_page=4, db=fake_db)
    page2, err2 = list_messages(conv_id, buyer_id, page=2, per_page=4, db=fake_db)
    assert err1 is None and err2 is None
    assert page1["total"] == 6 and page1["has_older"] is True and len(page1["messages"]) == 4
    assert page2["has_older"] is False and len(page2["messages"]) == 2


# ── 6. Socket.IO Auth, Real-Time Exchange & Room Isolation ─

def test_socketio_auth_room_isolation_and_realtime(app, fake_db):
    seller_c, seller_id = _make_user(app, fake_db, "seller@example.com", "Seller")
    pid = _make_product(seller_c, fake_db)
    buyer_c, buyer_id = _make_user(app, fake_db, "buyer@example.com", "Buyer")
    intruder_c, _ = _make_user(app, fake_db, "intruder@example.com", "Intruder")

    conv_id = buyer_c.post(f"/messages/start/{pid}").headers["Location"].rsplit("/", 1)[-1]

    # Unauthenticated socket must be rejected
    anon_sio = socketio.test_client(app)
    assert anon_sio.is_connected() is False

    # Authenticated buyer & seller sockets connect and join room
    buyer_sio = socketio.test_client(app, flask_test_client=buyer_c)
    seller_sio = socketio.test_client(app, flask_test_client=seller_c)
    intruder_sio = socketio.test_client(app, flask_test_client=intruder_c)
    assert buyer_sio.is_connected() and seller_sio.is_connected() and intruder_sio.is_connected()

    # Clear initial 'connected' events
    buyer_sio.get_received()
    seller_sio.get_received()
    intruder_sio.get_received()

    # Intruder cannot join private conversation room
    intruder_sio.emit("join_conversation", {"conversation_id": conv_id})
    intruder_events = intruder_sio.get_received()
    assert any(e["name"] == "error_event" for e in intruder_events)

    buyer_sio.emit("join_conversation", {"conversation_id": conv_id})
    seller_sio.emit("join_conversation", {"conversation_id": conv_id})
    buyer_sio.get_received()
    seller_sio.get_received()

    # Buyer sends real-time message (even if spoofing sender_id, server ignores it!)
    buyer_sio.emit(
        "send_message",
        {
            "conversation_id": conv_id,
            "sender_id": seller_id,  # spoof attempt — must be ignored!
            "message": "Can we meet at 5 PM?",
        },
    )

    seller_events = seller_sio.get_received()
    recv = [e for e in seller_events if e["name"] == "receive_message"]
    assert len(recv) == 1
    assert recv[0]["args"][0]["message"] == "Can we meet at 5 PM?"
    assert recv[0]["args"][0]["sender_id"] == buyer_id  # verified from session!

    # Intruder never receives the private message
    assert not any(e["name"] == "receive_message" for e in intruder_sio.get_received())

    # Mark as read broadcasts messages_read
    seller_sio.emit("mark_as_read", {"conversation_id": conv_id})
    buyer_events = buyer_sio.get_received()
    assert any(e["name"] == "messages_read" for e in buyer_events)

    buyer_sio.disconnect()
    seller_sio.disconnect()
    intruder_sio.disconnect()
