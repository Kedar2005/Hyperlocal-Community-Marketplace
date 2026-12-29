"""Focused test for product details user_request context wiring."""

from app import create_app
from app.config import TestConfig
from app.services.request_service import create_request
from tests.test_requests import _FakeDB, _login, _register_and_login, _seed_product, _user_id


def test_product_details_shows_buyer_active_request_only_to_requester(monkeypatch):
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

    _register_and_login(client, "Seller UR", "sur@example.com")
    seller_id = _user_id(fake_db, "sur@example.com")
    pid = _seed_product(fake_db, seller_id, "Desk Fan", "Sell", 1100.0)

    _register_and_login(client, "Buyer UR", "bur@example.com")
    buyer_id = _user_id(fake_db, "bur@example.com")
    req, err = create_request(buyer_id, pid, "Can pick up today", db=fake_db)
    assert req and not err

    # Requester sees "View your request" link and NOT the request creation form
    buyer_html = client.get(f"/product/{pid}").data.decode("utf-8")
    assert "View your request" in buyer_html
    assert f'/requests/{req["id"]}' in buyer_html
    assert "Send purchase request" not in buyer_html

    # Another logged-in user does NOT see buyer's request
    _register_and_login(client, "Other UR", "our@example.com")
    other_html = client.get(f"/product/{pid}").data.decode("utf-8")
    assert "View your request" not in other_html
    assert "Send purchase request" in other_html

    # Owner still sees Edit/Delete, not buyer's request or request form
    _login(client, "sur@example.com")
    owner_html = client.get(f"/product/{pid}").data.decode("utf-8")
    assert "Your listing" in owner_html
    assert "View your request" not in owner_html
