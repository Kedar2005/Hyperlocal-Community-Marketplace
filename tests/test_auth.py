"""Phase 5 test suite: Authentication, authorization, CSRF, and security.

Uses a lightweight in-memory MongoDB collection double so tests run fast,
deterministically, and never pollute the production Atlas database.
"""

from datetime import datetime, timezone

import pytest
from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from app import create_app
from app.config import Config, TestConfig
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
from app.utils.decorators import admin_required, login_required
from app.utils.security import (
    hash_password,
    is_safe_url,
    validate_password_strength,
    verify_password,
)


class _InsertResult:
    def __init__(self, inserted_id):
        self.inserted_id = inserted_id


class _FakeCollection:
    def __init__(self, unique_fields=()):
        self._docs = []
        self._unique = unique_fields

    def _matches(self, doc, query):
        for k, v in query.items():
            if doc.get(k) != v:
                return False
        return True

    def find_one(self, query, projection=None):
        for doc in self._docs:
            if self._matches(doc, query):
                copy = dict(doc)
                if projection:
                    excludes = [k for k, val in projection.items() if val == 0]
                    includes = [k for k, val in projection.items() if val == 1]
                    if includes:
                        result = {"_id": copy["_id"]}
                        for k in includes:
                            if k in copy:
                                result[k] = copy[k]
                        return result
                    for k in excludes:
                        copy.pop(k, None)
                return copy
        return None

    def insert_one(self, doc):
        for field in self._unique:
            val = doc.get(field)
            if val is not None and any(d.get(field) == val for d in self._docs):
                raise DuplicateKeyError(f"Duplicate value for {field}")
        stored = dict(doc)
        stored.setdefault("_id", ObjectId())
        self._docs.append(stored)
        return _InsertResult(stored["_id"])

    def update_one(self, query, update):
        for doc in self._docs:
            if self._matches(doc, query):
                if "$set" in update:
                    doc.update(update["$set"])
                return

    def count_documents(self, query):
        return sum(1 for d in self._docs if self._matches(d, query))

    def find(self, query=None, projection=None):
        query = query or {}
        docs = [dict(d) for d in self._docs if self._matches(d, query)]

        class _C:
            def __init__(self, items):
                self.items = items

            def sort(self, *args, **kwargs):
                return self

            def limit(self, n):
                self.items = self.items[:n]
                return self

            def __iter__(self):
                return iter(self.items)

        return _C(docs)

    def aggregate(self, pipeline):
        return []


class _FakeDB:
    def __init__(self):
        self._cols = {
            COL_USERS: _FakeCollection(unique_fields=("email",)),
            COL_PRODUCTS: _FakeCollection(),
            COL_FAVORITES: _FakeCollection(),
            COL_REVIEWS: _FakeCollection(),
            COL_REPORTS: _FakeCollection(),
            COL_CONVERSATIONS: _FakeCollection(),
            COL_MESSAGES: _FakeCollection(),
            COL_NOTIFICATIONS: _FakeCollection(),
            COL_REQUESTS: _FakeCollection(),
        }

    def __getitem__(self, name):
        return self._cols[name]


@pytest.fixture
def fake_db():
    return _FakeDB()


@pytest.fixture
def app(fake_db, monkeypatch):
    monkeypatch.setattr("app.services.auth_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.dashboard_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.product_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.favorite_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.profile_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.review_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.message_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.notification_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.request_service.get_db", lambda: fake_db)

    application = create_app(config_class=TestConfig, init_database=False)
    application.extensions["mongo_db"] = fake_db

    @application.route("/_test/protected")
    @login_required
    def _protected():
        return "protected-ok", 200

    @application.route("/_test/admin")
    @admin_required
    def _admin_only():
        return "admin-ok", 200

    return application


@pytest.fixture
def client(app):
    return app.test_client()


def _register(client, **overrides):
    data = {
        "fullname": "Asha Patil",
        "email": "asha@example.com",
        "phone": "+91 9876543210",
        "domain": "Green Valley Society",
        "password": "Password123",
        "confirm_password": "Password123",
    }
    data.update(overrides)
    return client.post("/register", data=data, follow_redirects=False)


# ── 1. Registration & MongoDB Document Structure ───────────

def test_register_creates_valid_hashed_user_document(client, fake_db):
    resp = _register(client)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

    doc = fake_db[COL_USERS].find_one({"email": "asha@example.com"})
    assert doc is not None
    assert doc["full_name"] == "Asha Patil"
    assert doc["email"] == "asha@example.com"
    assert doc["phone"] == "+91 9876543210"
    assert doc["domain"] == "Green Valley Society"
    assert doc["role"] == "user"
    assert doc["is_active"] is True
    assert isinstance(doc["_id"], ObjectId)
    assert isinstance(doc["created_at"], datetime)
    assert doc["created_at"].tzinfo == timezone.utc
    assert isinstance(doc["updated_at"], datetime)

    # Password must be hashed, never plain text
    assert "password" not in doc
    assert doc["password_hash"] != "Password123"
    assert doc["password_hash"].startswith(("scrypt:", "pbkdf2:"))
    assert verify_password(doc["password_hash"], "Password123") is True
    assert verify_password(doc["password_hash"], "WrongPass1") is False


# ── 2. Duplicate Email Rejection ───────────────────────────

def test_register_rejects_duplicate_email_case_insensitive(client, fake_db):
    assert _register(client).status_code == 302
    dup = _register(client, email="ASHA@EXAMPLE.COM")
    assert dup.status_code == 409
    assert b"already registered" in dup.data
    assert fake_db[COL_USERS].count_documents({}) == 1


# ── 3. Invalid Registration Data Rejection ─────────────────

@pytest.mark.parametrize(
    "overrides",
    [
        {"fullname": ""},
        {"email": "not-an-email"},
        {"phone": "abc"},
        {"domain": ""},
        {"password": "short", "confirm_password": "short"},
        {"password": "onlyletters", "confirm_password": "onlyletters"},
        {"password": "12345678", "confirm_password": "12345678"},
        {"confirm_password": "Different1"},
    ],
)
def test_register_rejects_invalid_data(client, fake_db, overrides):
    resp = _register(client, **overrides)
    assert resp.status_code == 400
    assert fake_db[COL_USERS].count_documents({}) == 0


# ── 4. Login Success, Session Refresh, & Bad Credentials ───

def test_login_succeeds_and_refreshes_session(client, fake_db):
    _register(client)

    with client.session_transaction() as sess:
        sess["stale_key"] = "should-be-cleared"

    resp = client.post(
        "/login",
        data={"email": "asha@example.com", "password": "Password123"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/dashboard" in resp.headers["Location"]

    with client.session_transaction() as sess:
        assert "stale_key" not in sess
        assert sess["user_name"] == "Asha Patil"
        assert sess["role"] == "user"
        assert "password_hash" not in sess


def test_login_rejects_wrong_password_and_unknown_email(client):
    _register(client)

    bad_pw = client.post(
        "/login",
        data={"email": "asha@example.com", "password": "WrongPassword9"},
    )
    assert bad_pw.status_code == 401
    assert b"Incorrect email or password" in bad_pw.data

    unknown = client.post(
        "/login",
        data={"email": "nobody@example.com", "password": "Password123"},
    )
    assert unknown.status_code == 401
    assert b"Incorrect email or password" in unknown.data


def test_login_blocks_inactive_account(client, fake_db):
    _register(client)
    fake_db[COL_USERS].update_one(
        {"email": "asha@example.com"},
        {"$set": {"is_active": False}},
    )
    resp = client.post(
        "/login",
        data={"email": "asha@example.com", "password": "Password123"},
    )
    assert resp.status_code == 403
    assert b"deactivated" in resp.data


# ── 5. Logout & Protected Route Guard ──────────────────────

def test_logout_clears_session_and_blocks_protected_routes(client):
    _register(client)
    client.post(
        "/login",
        data={"email": "asha@example.com", "password": "Password123"},
    )
    assert client.get("/_test/protected").status_code == 200
    assert client.get("/dashboard").status_code == 200

    out = client.post("/logout", follow_redirects=False)
    assert out.status_code == 302
    assert "/login" in out.headers["Location"]

    # After logout, protected routes must redirect to /login?next=...
    prot = client.get("/_test/protected", follow_redirects=False)
    assert prot.status_code == 302
    assert "/login?next=" in prot.headers["Location"]


# ── 6. Role-Based Authorization ────────────────────────────

def test_admin_route_blocks_regular_user_and_allows_admin(client, fake_db):
    _register(client)
    client.post(
        "/login",
        data={"email": "asha@example.com", "password": "Password123"},
    )
    assert client.get("/_test/admin").status_code == 403

    # Promote to admin in DB
    fake_db[COL_USERS].update_one(
        {"email": "asha@example.com"},
        {"$set": {"role": "admin"}},
    )
    assert client.get("/_test/admin").status_code == 200


# ── 7. Security Helpers & CSRF Enforcement ─────────────────

def test_open_redirect_protection(client):
    _register(client)
    resp = client.post(
        "/login?next=https://evil.example/phish",
        data={"email": "asha@example.com", "password": "Password123"},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/dashboard")

    assert is_safe_url("/dashboard")
    assert not is_safe_url("//evil.example")
    assert not is_safe_url("https://evil.example")
    assert not is_safe_url("\\evil")


def test_csrf_enforced_under_default_config(fake_db, monkeypatch):
    monkeypatch.setattr("app.services.auth_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.dashboard_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.product_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.favorite_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.profile_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.review_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.message_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.notification_service.get_db", lambda: fake_db)
    monkeypatch.setattr("app.services.request_service.get_db", lambda: fake_db)

    class _CsrfTestConfig(Config):
        TESTING = True
        WTF_CSRF_ENABLED = True
        RATELIMIT_ENABLED = False

    csrf_app = create_app(config_class=_CsrfTestConfig, init_database=False)
    csrf_app.extensions["mongo_db"] = fake_db
    c = csrf_app.test_client()

    resp = c.post("/login", data={"email": "a@b.com", "password": "Password1"})
    assert resp.status_code == 400
    assert b"session expired" in resp.data.lower() or b"invalid" in resp.data.lower()


def test_password_helpers():
    h = hash_password("SecurePass9")
    assert verify_password(h, "SecurePass9")
    assert not verify_password(h, "OtherPass9")
    assert not verify_password("plain_text_not_a_hash", "plain_text_not_a_hash")
    assert validate_password_strength("GoodPass1") == []
    assert len(validate_password_strength("bad")) > 0
