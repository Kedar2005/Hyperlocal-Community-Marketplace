"""Phase 13 stability regression tests covering confirmed audit fixes."""

from datetime import datetime, timezone

import pytest
from bson import ObjectId

from app import create_app
from app.config import TestConfig
from app.constants import (
    COL_CONVERSATIONS,
    COL_FAVORITES,
    COL_NOTIFICATIONS,
    COL_PRODUCTS,
    COL_REPORTS,
    COL_REQUESTS,
    COL_REVIEWS,
    COL_USERS,
)
from app.services.location_service import build_product_match_query
from app.services.message_service import get_or_create_conversation
from app.services.product_service import (
    delete_product,
    get_marketplace_counts,
    get_product_by_id,
    get_recent_products,
    list_products,
    list_user_products,
    update_product,
)
from app.services.request_service import accept_request, cancel_request, create_request
from app.services.review_service import report_review


from tests.test_requests import _FakeDB, _login, _register_and_login, _seed_product, _user_id


@pytest.fixture
def p13_env(monkeypatch):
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


def test_bug01_product_details_single_reviews_section(p13_env):
    _, client, db = p13_env
    _register_and_login(client, "Seller P13", "sp13@example.com")
    seller_id = _user_id(db, "sp13@example.com")
    pid = _seed_product(db, seller_id, "Study Desk", "Sell", 1800.0)

    html = client.get(f"/product/{pid}").data.decode("utf-8")
    assert html.count('id="reviews"') == 1
    assert html.count('id="review_comment_prod"') <= 1


def test_bug02_block_status_change_with_accepted_request(p13_env):
    _, client, db = p13_env
    _register_and_login(client, "Seller S13", "ss13@example.com")
    seller_id = _user_id(db, "ss13@example.com")
    pid = _seed_product(db, seller_id, "Office Chair", "Sell", 3500.0)
    _register_and_login(client, "Buyer B13", "bb13@example.com")
    buyer_id = _user_id(db, "bb13@example.com")

    req, _ = create_request(buyer_id, pid, "I want it")
    assert accept_request(req["id"], seller_id)[0] is True

    # Changing status away from Reserved while accepted request exists must fail
    updated, _, err = update_product(
        pid,
        seller_id,
        {
            "title": "Office Chair",
            "description": "Updated desc",
            "price": 3500.0,
            "category": "Furniture",
            "product_type": "Sell",
            "condition": "Good",
            "city": "Kolhapur",
            "area": "Rajarampuri",
            "status": "Available",
        },
    )
    assert updated is None
    assert "accepted request is active" in err

    # Keeping status='Reserved' still permits fixing title/description typos
    updated_ok, _, err_ok = update_product(
        pid,
        seller_id,
        {
            "title": "Office Chair Deluxe",
            "description": "Fixed typo",
            "price": 3500.0,
            "category": "Furniture",
            "product_type": "Sell",
            "condition": "Good",
            "city": "Kolhapur",
            "area": "Rajarampuri",
            "status": "Reserved",
        },
    )
    assert err_ok is None and updated_ok["title"] == "Office Chair Deluxe"


def test_bug03_block_delete_with_active_requests(p13_env):
    _, client, db = p13_env
    _register_and_login(client, "Seller D13", "sd13@example.com")
    seller_id = _user_id(db, "sd13@example.com")
    pid = _seed_product(db, seller_id, "Fan", "Sell", 900.0)
    _register_and_login(client, "Buyer D13", "bd13@example.com")
    buyer_id = _user_id(db, "bd13@example.com")

    req, _ = create_request(buyer_id, pid, "Hold please")
    imgs, title, err = delete_product(pid, seller_id)
    assert imgs == [] and title is None
    assert "pending or accepted requests" in err
    assert db[COL_PRODUCTS].find_one({"_id": pid}) is not None

    # After buyer cancels the pending request, owner can delete safely
    assert cancel_request(req["id"], buyer_id)[0] is True
    _, deleted_title, err2 = delete_product(pid, seller_id)
    assert err2 is None and deleted_title == "Fan"


def test_bug04_defense_in_depth_is_hidden_filter(p13_env):
    _, client, db = p13_env
    _register_and_login(client, "Seller H13", "sh13@example.com")
    seller_id = _user_id(db, "sh13@example.com")
    vis_pid = _seed_product(db, seller_id, "Visible Item", "Sell", 100.0, status="Available", is_hidden=False)
    # Simulate inconsistent doc: status='Available' BUT is_hidden=True
    hid_pid = _seed_product(db, seller_id, "Ghost Hidden Item", "Sell", 100.0, status="Available", is_hidden=True)

    _register_and_login(client, "Buyer H13", "bh13@example.com")
    buyer_id = _user_id(db, "bh13@example.com")

    assert get_product_by_id(hid_pid)[0] is None
    assert [p["_id"] for p in list_products(db=db).items] == [vis_pid]
    assert [p["_id"] for p in get_recent_products(db=db)] == [vis_pid]
    assert [p["_id"] for p in list_user_products(seller_id, db=db)] == [vis_pid]
    assert get_marketplace_counts(db=db)["listing_count"] == 1
    assert get_or_create_conversation(hid_pid, buyer_id, db=db)[0] is None
    assert build_product_match_query().get("is_hidden") == {"$ne": True}


def test_bug09_duplicate_review_report_across_statuses(p13_env):
    _, client, db = p13_env
    _register_and_login(client, "Seller R13", "sr13@example.com")
    seller_id = _user_id(db, "sr13@example.com")
    _register_and_login(client, "Buyer R13", "br13@example.com")
    buyer_id = _user_id(db, "br13@example.com")

    rev_id = db[COL_REVIEWS].insert_one(
        {
            "reviewer_id": buyer_id,
            "seller_id": seller_id,
            "rating": 2,
            "comment": "Rude",
            "status": "active",
            "is_hidden": False,
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
        }
    ).inserted_id

    ok1, _ = report_review(rev_id, seller_id, "Harassment", "First report", db=db)
    assert ok1 is True
    # Admin moves status from 'Open' -> 'under_review'
    db[COL_REPORTS].update_one({"target_id": rev_id}, {"$set": {"status": "under_review"}})
    ok2, msg2 = report_review(rev_id, seller_id, "Harassment", "Duplicate report", db=db)
    assert ok2 is False and "already reported" in msg2


def test_bug06_bug07_rate_limit_template_and_nav_icon(p13_env):
    app, client, db = p13_env
    _register_and_login(client, "Admin N13", "an13@example.com")
    admin_id = _user_id(db, "an13@example.com")

    # Regular user does not see Admin Panel in mobile nav
    home_user = client.get("/").data.decode("utf-8")
    assert "Admin Panel" not in home_user

    # Admin sees Admin Panel in mobile nav
    db[COL_USERS].update_one({"_id": admin_id}, {"$set": {"role": "admin"}})
    home_admin = client.get("/").data.decode("utf-8")
    assert "Admin Panel" in home_admin

    # Notification request icon renders fa-handshake
    db[COL_NOTIFICATIONS].insert_one(
        {
            "recipient_id": admin_id,
            "user_id": admin_id,
            "type": "request",
            "title": "New Request",
            "body": "Someone requested your listing.",
            "link": "/requests/sent",
            "is_read": False,
            "created_at": datetime.now(timezone.utc),
        }
    )
    notif_html = client.get("/notifications").data.decode("utf-8")
    assert "fa-handshake" in notif_html
    assert "429" not in notif_html

    # Admin products filter includes Rented and Donated statuses (BUG-11)
    adm_prods_html = client.get("/admin/products").data.decode("utf-8")
    assert 'value="Rented"' in adm_prods_html
    assert 'value="Donated"' in adm_prods_html

    # Directly verify 429 error handler returns JSON for JSON clients & 429.html for auth HTML
    from werkzeug.exceptions import TooManyRequests

    handler = app.error_handler_spec[None][429][TooManyRequests]
    with app.test_request_context("/api/test", headers={"Accept": "application/json"}):
        resp, code = handler(TooManyRequests())
        assert code == 429 and resp.get_json()["error"]
    with client.session_transaction() as sess:
        sess["user_id"] = str(admin_id)
    with app.test_request_context("/requests/sent"):
        from flask import g
        g.current_user = {"_id": admin_id}
        html, code = handler(TooManyRequests())
        assert code == 429 and "Too Many Requests" in html
