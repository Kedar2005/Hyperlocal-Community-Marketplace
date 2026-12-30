"""Phase 14 security hardening tests: POST-only logout, upload sanitization,
CDN SRI presence, production config validation, logging redaction, JSON errors.
"""

import io
import logging
import os

import pytest
from PIL import Image
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import Forbidden, InternalServerError, NotFound, TooManyRequests

from app import create_app
from app.config import Config, TestConfig, validate_production_config
from app.services.message_service import configure_message_rate_limiter
from app.utils.logging_setup import SensitiveDataFilter, redact_sensitive
from app.utils.uploads import delete_image_file, save_image_upload
from tests.test_requests import _FakeDB, _register_and_login, _user_id


class _CsrfTestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = True
    RATELIMIT_ENABLED = False
    SESSION_COOKIE_SECURE = False
    SECRET_KEY = "phase14-csrf-test-secret-key-at-least-32-chars"


@pytest.fixture
def p14_env(monkeypatch):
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

    app = create_app(TestConfig)
    client = app.test_client()
    return app, client, fake_db


def _make_image_bytes(fmt, size=(40, 40), animated=False):
    buf = io.BytesIO()
    if fmt == "GIF" and animated:
        f1 = Image.new("RGB", size, (255, 0, 0))
        f2 = Image.new("RGB", size, (0, 0, 255))
        f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    else:
        mode = "RGB" if fmt == "JPEG" else "RGBA"
        img = Image.new(mode, size, (100, 150, 200))
        img.save(buf, format=fmt)
    buf.seek(0)
    return buf


# ── POST-only logout ───────────────────────────────────────

def test_logout_post_only_and_session_cleanup(p14_env):
    _, client, _ = p14_env
    _register_and_login(client, "Logout User", "logout@example.com")

    # GET /logout MUST be rejected with 405 and keep session alive
    get_res = client.get("/logout")
    assert get_res.status_code == 405
    assert client.get("/dashboard").status_code == 200

    # Authenticated POST /logout clears session and redirects to /login
    post_res = client.post("/logout", follow_redirects=False)
    assert post_res.status_code == 302
    assert "/login" in post_res.headers["Location"]
    assert client.get("/dashboard", follow_redirects=False).status_code == 302

    # Unauthenticated POST /logout still redirects cleanly to /login
    anon_res = client.post("/logout", follow_redirects=False)
    assert anon_res.status_code == 302
    assert "/login" in anon_res.headers["Location"]


def test_logout_requires_csrf_token(monkeypatch):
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

    app = create_app(_CsrfTestConfig)
    client = app.test_client()
    r = client.post("/logout")
    assert r.status_code == 400


# ── Upload hardening ───────────────────────────────────────

@pytest.mark.parametrize(
    "fmt,filename,animated",
    [
        ("JPEG", "photo.jpg", False),
        ("PNG", "photo.png", False),
        ("WEBP", "photo.webp", False),
        ("GIF", "static.gif", False),
        ("GIF", "anim.gif", True),
    ],
)
def test_upload_valid_formats_reencoded_and_cleaned(monkeypatch, tmp_path, fmt, filename, animated):
    from bson import ObjectId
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

    fake_fs = _FakeGridFS()
    monkeypatch.setattr("app.utils.uploads.get_gridfs", lambda db=None: fake_fs)

    data = _make_image_bytes(fmt, animated=animated)
    fs = FileStorage(stream=data, filename=filename, content_type=f"image/{fmt.lower()}")
    saved, err = save_image_upload(fs, str(tmp_path))
    assert err is None and saved is not None
    assert saved.startswith("gridfs:")
    assert saved != filename
    assert len(fake_fs.files) == 1
    stored_bytes, content_type, _ = next(iter(fake_fs.files.values()))
    assert content_type == f"image/{fmt.lower()}"
    with Image.open(io.BytesIO(stored_bytes)) as check:
        assert (check.format or "").upper() == fmt

    delete_image_file(saved, str(tmp_path))
    assert len(fake_fs.files) == 0


def test_upload_rejects_malformed_bad_ext_and_traversal(p14_env, tmp_path):
    _, client, _ = p14_env
    # Malformed bytes disguised as jpg
    bad = FileStorage(stream=io.BytesIO(b"not an image"), filename="fake.jpg")
    saved, err = save_image_upload(bad, str(tmp_path))
    assert saved is None and err

    # Unsupported extension
    txt = FileStorage(stream=_make_image_bytes("PNG"), filename="shell.php")
    saved, err = save_image_upload(txt, str(tmp_path))
    assert saved is None and err

    # Path traversal / slash filenames
    for bad_name in ("../evil.png", "..\\evil.png", "sub/img.png", "img.png\x00.jpg"):
        fs = FileStorage(stream=_make_image_bytes("PNG"), filename=bad_name)
        saved, err = save_image_upload(fs, str(tmp_path))
        assert saved is None and err

    # Oversized HTTP payload (>5 MB) returns 413 JSON for authenticated API clients
    _register_and_login(client, "Uploader", "up14@example.com")
    big = io.BytesIO(b"0" * (5 * 1024 * 1024 + 1024))
    res = client.post(
        "/add-product",
        data={"image": (big, "huge.png")},
        content_type="multipart/form-data",
        headers={"Accept": "application/json"},
    )
    assert res.status_code == 413


# ── CDN SRI & production config & logging ──────────────────

def test_cdn_sri_attributes_present(p14_env):
    _, client, db = p14_env
    _register_and_login(client, "Admin SRI", "sri@example.com")
    uid = _user_id(db, "sri@example.com")
    db["users"].update_one({"_id": uid}, {"$set": {"role": "admin"}})

    home_html = client.get("/").data.decode("utf-8")
    assert "sha512-SnH5WK+bZxgPHs44uWIX+LLJAJ9/2PkPKZ5QiAj6Ta86w+fsb2TkcmfRyVX3pBnMFcV7oQPJkl9QevSCWr3W6A==" in home_html
    assert "sha384-mkQ3/7FUtcGyoppY6bz/PORYoGqOl7/aSUMn2ymDOJcapfS6PHqxhRTMh1RR0Q6+" in home_html
    assert 'crossorigin="anonymous"' in home_html
    assert 'method="POST" action="/logout"' in home_html

    admin_html = client.get("/admin/").data.decode("utf-8")
    assert "sha512-SnH5WK+bZxgPHs44uWIX+LLJAJ9/2PkPKZ5QiAj6Ta86w+fsb2TkcmfRyVX3pBnMFcV7oQPJkl9QevSCWr3W6A==" in admin_html
    assert 'method="POST" action="/logout"' in admin_html


def test_production_config_guardrails_and_rate_limiter_selection():
    with pytest.raises(RuntimeError):
        validate_production_config({"ENV": "production", "SECRET_KEY": "short"})

    with pytest.raises(RuntimeError):
        validate_production_config(
            {"ENV": "production", "SECRET_KEY": "replace-with-a-long-random-secret-key"}
        )

    with pytest.raises(RuntimeError):
        validate_production_config(
            {
                "ENV": "production",
                "SECRET_KEY": "a" * 40,
                "REQUIRE_SHARED_RATELIMIT": True,
                "RATELIMIT_STORAGE_URI": "memory://",
            }
        )

    # Valid production config passes
    validate_production_config(
        {
            "ENV": "production",
            "SECRET_KEY": "x" * 40,
            "REQUIRE_SHARED_RATELIMIT": True,
            "RATELIMIT_STORAGE_URI": "redis://localhost:6379/0",
        }
    )

    # Local dev memory URI stays safe
    configure_message_rate_limiter("memory://")


def test_logging_redacts_secrets_and_error_handlers_return_json(p14_env):
    sample = (
        "URI=mongodb+srv://admin:s3cr3t@cluster0.mongodb.net/db "
        "redis://:redispw@cache:6379/0 password=MyPass123 csrf_token=abc123 "
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig cookie=session=xyz"
    )
    redacted = redact_sensitive(sample)
    for leak in ("s3cr3t", "redispw", "MyPass123", "abc123", "eyJhbGciOiJIUzI1NiJ9", "session=xyz"):
        assert leak not in redacted
    assert "[REDACTED]" in redacted

    filt = SensitiveDataFilter()
    rec = logging.LogRecord("hyperlocal", logging.ERROR, __file__, 1, "password=%s", ("TopSecret!",), None)
    filt.filter(rec)
    assert "TopSecret!" not in rec.getMessage()
    assert "[REDACTED]" in rec.getMessage()

    app, _, _ = p14_env
    for status, exc in (
        (403, Forbidden()),
        (404, NotFound()),
        (429, TooManyRequests()),
        (500, InternalServerError("secret internal detail")),
    ):
        handler = app.error_handler_spec[None][status][type(exc)]
        with app.test_request_context("/api/probe", headers={"Accept": "application/json"}):
            resp, code = handler(exc)
            assert code == status
            payload = resp.get_json()
            assert "error" in payload
            assert "secret internal detail" not in str(payload)
