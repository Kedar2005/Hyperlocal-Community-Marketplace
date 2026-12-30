"""MongoDB Atlas connection management and idempotent index definitions.

Uses a single shared PyMongo MongoClient instance (connection-pooled).
Never prints credentials, usernames, passwords, or raw connection URIs.
"""

import logging

import gridfs
from pymongo import ASCENDING, DESCENDING, GEOSPHERE, TEXT, IndexModel, MongoClient
from pymongo.errors import PyMongoError

_db_logger = logging.getLogger("hyperlocal.db")

from app.config import Config, build_mongo_uri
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

_client = None
_db = None


def _sanitize_error(exc):
    """Return a safe error description without leaking connection URIs/secrets."""
    return exc.__class__.__name__


def init_mongo(app=None, uri=None, db_name=None, timeout_ms=None):
    """Initialize (or reuse) the shared MongoClient and database handle."""
    global _client, _db

    if uri is None:
        uri = build_mongo_uri()

    if db_name is None:
        db_name = (
            app.config["MONGODB_DATABASE"]
            if app is not None
            else Config.MONGODB_DATABASE
        )

    if timeout_ms is None:
        timeout_ms = (
            app.config["MONGO_SERVER_SELECTION_TIMEOUT_MS"]
            if app is not None
            else Config.MONGO_SERVER_SELECTION_TIMEOUT_MS
        )

    if _client is None:
        _client = MongoClient(
            uri,
            serverSelectionTimeoutMS=timeout_ms,
            tz_aware=True,
        )
    _db = _client[db_name]

    if app is not None:
        app.extensions["mongo_client"] = _client
        app.extensions["mongo_db"] = _db

    return _db


def get_db():
    """Return the active MongoDB database handle, initializing lazily if needed."""
    global _db
    if _db is None:
        init_mongo()
    return _db


def get_gridfs(db=None):
    """Return a GridFS handle backed by the shared MongoDB Atlas connection."""
    database = db if db is not None else get_db()
    return gridfs.GridFS(database)


def close_mongo_client():
    """Close the shared MongoClient (useful for CLI scripts and shutdown)."""
    global _client, _db
    if _client is not None:
        _client.close()
    _client = None
    _db = None


def ping_db(timeout_ms=10000):
    """Verify Atlas connectivity safely. Returns (ok: bool, info: str)."""
    try:
        db = init_mongo(timeout_ms=timeout_ms)
        db.client.admin.command("ping")
        return True, db.name
    except RuntimeError as exc:
        return False, str(exc)
    except PyMongoError as exc:
        _db_logger.error("MongoDB Atlas ping failed (%s)", _sanitize_error(exc))
        return False, f"Database error ({_sanitize_error(exc)}). Check network and credentials in .env."


def get_index_specs():
    """Return index definitions for all 10 marketplace collections."""
    return {
        COL_USERS: [
            IndexModel([("email", ASCENDING)], unique=True, name="uq_users_email"),
            IndexModel(
                [("username", ASCENDING)],
                unique=True,
                sparse=True,
                name="uq_users_username",
            ),
            IndexModel(
                [("legacy_mysql_id", ASCENDING)],
                unique=True,
                sparse=True,
                name="uq_users_legacy_id",
            ),
            IndexModel(
                [("location", GEOSPHERE)],
                sparse=True,
                name="geo_users_location",
            ),
            IndexModel([("domain", ASCENDING)], name="idx_users_domain"),
            IndexModel([("role", ASCENDING)], name="idx_users_role"),
            IndexModel([("is_active", ASCENDING)], name="idx_users_active"),
        ],
        COL_PRODUCTS: [
            IndexModel(
                [
                    ("title", TEXT),
                    ("description", TEXT),
                    ("category", TEXT),
                    ("city", TEXT),
                    ("area", TEXT),
                ],
                name="products_text_search",
            ),
            IndexModel(
                [("location", GEOSPHERE)],
                sparse=True,
                name="geo_products_location",
            ),
            IndexModel(
                [("status", ASCENDING), ("created_at", DESCENDING)],
                name="idx_products_status_created",
            ),
            IndexModel([("owner_id", ASCENDING)], name="idx_products_owner"),
            IndexModel([("category", ASCENDING)], name="idx_products_category"),
            IndexModel([("product_type", ASCENDING)], name="idx_products_type"),
            IndexModel([("condition", ASCENDING)], name="idx_products_condition"),
            IndexModel([("price", ASCENDING)], name="idx_products_price"),
            IndexModel([("domain", ASCENDING)], name="idx_products_domain"),
            IndexModel([("city", ASCENDING)], name="idx_products_city"),
            IndexModel(
                [("legacy_mysql_id", ASCENDING)],
                unique=True,
                sparse=True,
                name="uq_products_legacy_id",
            ),
        ],
        COL_FAVORITES: [
            IndexModel(
                [("user_id", ASCENDING), ("product_id", ASCENDING)],
                unique=True,
                name="uq_favorites_user_product",
            ),
            IndexModel([("product_id", ASCENDING)], name="idx_favorites_product"),
            IndexModel(
                [("legacy_mysql_id", ASCENDING)],
                unique=True,
                sparse=True,
                name="uq_favorites_legacy_id",
            ),
        ],
        COL_REVIEWS: [
            IndexModel(
                [
                    ("reviewer_id", ASCENDING),
                    ("seller_id", ASCENDING),
                    ("request_id", ASCENDING),
                ],
                unique=True,
                name="uq_reviews_reviewer_seller_req",
            ),
            IndexModel(
                [
                    ("seller_id", ASCENDING),
                    ("is_hidden", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="idx_reviews_seller_visible",
            ),
        ],
        COL_CONVERSATIONS: [
            IndexModel(
                [
                    ("product_id", ASCENDING),
                    ("buyer_id", ASCENDING),
                    ("seller_id", ASCENDING),
                ],
                unique=True,
                name="uq_conversations_thread",
            ),
            IndexModel(
                [("buyer_id", ASCENDING), ("last_message_at", DESCENDING)],
                name="idx_conversations_buyer_recent",
            ),
            IndexModel(
                [("seller_id", ASCENDING), ("last_message_at", DESCENDING)],
                name="idx_conversations_seller_recent",
            ),
        ],
        COL_MESSAGES: [
            IndexModel(
                [("conversation_id", ASCENDING), ("created_at", ASCENDING)],
                name="idx_messages_conv_created",
            ),
            IndexModel(
                [("conversation_id", ASCENDING), ("is_read", ASCENDING)],
                name="idx_messages_conv_read",
            ),
        ],
        COL_NOTIFICATIONS: [
            IndexModel(
                [
                    ("user_id", ASCENDING),
                    ("is_read", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="idx_notifications_user_unread",
            ),
            IndexModel(
                [
                    ("recipient_id", ASCENDING),
                    ("is_read", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="idx_notifications_recipient_unread",
            ),
            IndexModel(
                [("event_key", ASCENDING)],
                sparse=True,
                name="idx_notifications_event_key",
            ),
        ],
        COL_REQUESTS: [
            IndexModel(
                [("buyer_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_requests_buyer_created",
            ),
            IndexModel(
                [("seller_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_requests_seller_created",
            ),
            IndexModel(
                [("buyer_id", ASCENDING), ("status", ASCENDING)],
                name="idx_requests_buyer_status",
            ),
            IndexModel(
                [
                    ("seller_id", ASCENDING),
                    ("status", ASCENDING),
                    ("created_at", DESCENDING),
                ],
                name="idx_requests_seller_status",
            ),
            IndexModel(
                [("product_id", ASCENDING), ("status", ASCENDING)],
                name="idx_requests_product_status",
            ),
        ],
        COL_REPORTS: [
            IndexModel(
                [("status", ASCENDING), ("created_at", DESCENDING)],
                name="idx_reports_status_created",
            ),
            IndexModel(
                [("target_type", ASCENDING), ("target_id", ASCENDING)],
                name="idx_reports_target",
            ),
            IndexModel([("reporter_id", ASCENDING)], name="idx_reports_reporter"),
        ],
        COL_ADMIN_LOGS: [
            IndexModel([("created_at", DESCENDING)], name="idx_admin_logs_created"),
            IndexModel(
                [("admin_id", ASCENDING), ("created_at", DESCENDING)],
                name="idx_admin_logs_admin_created",
            ),
            IndexModel(
                [("target_type", ASCENDING), ("target_id", ASCENDING)],
                name="idx_admin_logs_target",
            ),
        ],
    }


def ensure_indexes(db=None):
    """Create all indexes idempotently. Returns dict of collection -> index names."""
    if db is None:
        db = get_db()
    results = {}
    for col_name, models in get_index_specs().items():
        results[col_name] = db[col_name].create_indexes(models)
    return results
