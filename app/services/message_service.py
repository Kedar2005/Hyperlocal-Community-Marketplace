"""Buyer-seller messaging service backed by MongoDB 'conversations' and 'messages'.

Follows the Phase 2 indexes strictly:
- conversations: unique (product_id, buyer_id, seller_id), buyer/seller recent indexes
- messages: (conversation_id, created_at asc), (conversation_id, is_read)

Never trusts client-supplied sender IDs and never exposes private threads to
non-participants.
"""

import re
import time
from collections import defaultdict, deque

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError, PyMongoError

from app.constants import (
    COL_CONVERSATIONS,
    COL_MESSAGES,
    COL_PRODUCTS,
    COL_USERS,
    DEFAULT_IMAGE_SENTINEL,
    MAX_MESSAGE_LEN,
)
from app.database import get_db
from app.utils.security import parse_object_id, utc_now

MESSAGES_PER_PAGE = 25
MAX_PREVIEW_LEN = 120
MESSAGE_RATE_LIMIT = 20
MESSAGE_RATE_WINDOW_SEC = 60

# Rate limiter: uses shared `limits` backend (e.g. Redis) when configured via
# RATELIMIT_STORAGE_URI, falling back to process-local sliding window in dev.
_rate_buckets = defaultdict(deque)
_shared_limiter = None
_shared_item = None


def configure_message_rate_limiter(storage_uri):
    """Initialize optional shared `limits` backend for message sending."""
    global _shared_limiter, _shared_item
    uri = (storage_uri or "memory://").strip()
    if uri.startswith("memory://"):
        _shared_limiter = None
        _shared_item = None
        return
    from limits import RateLimitItemPerMinute
    from limits.storage import storage_from_string
    from limits.strategies import MovingWindowRateLimiter

    storage = storage_from_string(uri)
    _shared_limiter = MovingWindowRateLimiter(storage)
    _shared_item = RateLimitItemPerMinute(MESSAGE_RATE_LIMIT)


def check_message_rate_limit(user_id, limit=MESSAGE_RATE_LIMIT, window=MESSAGE_RATE_WINDOW_SEC):
    """Return True if the user is allowed to send a message right now."""
    key = str(user_id)
    if _shared_limiter is not None and _shared_item is not None and limit == MESSAGE_RATE_LIMIT and window == MESSAGE_RATE_WINDOW_SEC:
        return _shared_limiter.hit(_shared_item, f"msg:{key}")
    now = time.monotonic()
    bucket = _rate_buckets[key]
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def reset_rate_limits():
    """Clear rate-limit buckets (used by automated tests)."""
    _rate_buckets.clear()


def validate_message_body(raw_body):
    """Validate and clean message text. Returns (cleaned, error)."""
    body = (raw_body or "").strip()
    if not body:
        return "", "Message cannot be empty."
    if len(body) > MAX_MESSAGE_LEN:
        return "", f"Message must be {MAX_MESSAGE_LEN:,} characters or fewer."
    return body, None


def _is_participant_doc(conv_doc, user_oid):
    if not conv_doc or user_oid is None:
        return False
    return user_oid in (conv_doc.get("buyer_id"), conv_doc.get("seller_id"))


def is_conversation_participant(conversation_id, user_id, db=None):
    conv_oid = parse_object_id(conversation_id)
    user_oid = parse_object_id(user_id)
    if conv_oid is None or user_oid is None:
        return False
    database = db if db is not None else get_db()
    conv = database[COL_CONVERSATIONS].find_one(
        {"_id": conv_oid},
        {"buyer_id": 1, "seller_id": 1},
    )
    return _is_participant_doc(conv, user_oid)


def get_or_create_conversation(product_id, buyer_id, db=None):
    """Find or create a private conversation between buyer and product's seller.

    Returns (conversation_id_str, error_message).
    """
    prod_oid = parse_object_id(product_id)
    buyer_oid = parse_object_id(buyer_id)
    if prod_oid is None or buyer_oid is None:
        return None, "Listing not found."

    database = db if db is not None else get_db()
    product = database[COL_PRODUCTS].find_one(
        {"_id": prod_oid, "status": {"$ne": "Removed"}, "is_hidden": {"$ne": True}},
        {"owner_id": 1, "title": 1},
    )
    if not product:
        return None, "Listing not found."

    seller_oid = product.get("owner_id")
    if not seller_oid:
        return None, "Seller account is unavailable."
    if seller_oid == buyer_oid:
        return None, "You cannot message yourself about your own listing."

    conv_col = database[COL_CONVERSATIONS]
    existing = conv_col.find_one(
        {
            "product_id": prod_oid,
            "buyer_id": buyer_oid,
            "seller_id": seller_oid,
        },
        {"_id": 1},
    )
    if existing:
        return str(existing["_id"]), None

    now = utc_now()
    conv_doc = {
        "product_id": prod_oid,
        "buyer_id": buyer_oid,
        "seller_id": seller_oid,
        "participant_ids": [buyer_oid, seller_oid],
        "last_message": "",
        "last_message_preview": "",
        "last_message_at": now,
        "unread_counts": {str(buyer_oid): 0, str(seller_oid): 0},
        "created_at": now,
        "updated_at": now,
    }
    try:
        res = conv_col.insert_one(conv_doc)
        return str(res.inserted_id), None
    except DuplicateKeyError:
        existing = conv_col.find_one(
            {
                "product_id": prod_oid,
                "buyer_id": buyer_oid,
                "seller_id": seller_oid,
            },
            {"_id": 1},
        )
        if existing:
            return str(existing["_id"]), None
        return None, "Could not open conversation. Please try again."
    except PyMongoError:
        return None, "Could not start conversation right now. Please try again."


def _serialize_conversation(doc, viewer_oid, users_map, products_map):
    buyer_oid = doc.get("buyer_id")
    seller_oid = doc.get("seller_id")
    other_oid = seller_oid if viewer_oid == buyer_oid else buyer_oid
    other_user = users_map.get(other_oid) or {}
    product = products_map.get(doc.get("product_id")) or {}
    images = product.get("images") or []
    thumb = images[0] if images else DEFAULT_IMAGE_SENTINEL
    unread_counts = doc.get("unread_counts") or {}

    return {
        "id": str(doc["_id"]),
        "product_id": str(doc["product_id"]) if doc.get("product_id") else "",
        "product_title": product.get("title") or "Listing unavailable",
        "product_price": float(product.get("price", 0.0)) if product else 0.0,
        "product_type": product.get("product_type") or "Sell",
        "product_image": thumb,
        "product_status": product.get("status") or "",
        "buyer_id": str(buyer_oid) if buyer_oid else "",
        "seller_id": str(seller_oid) if seller_oid else "",
        "other_user_id": str(other_oid) if other_oid else "",
        "other_user_name": other_user.get("full_name") or "Community Member",
        "other_user_domain": other_user.get("domain") or "",
        "other_user_avatar": other_user.get("avatar"),
        "last_message": doc.get("last_message") or doc.get("last_message_preview") or "",
        "last_message_at": doc.get("last_message_at") or doc.get("updated_at"),
        "unread_count": int(unread_counts.get(str(viewer_oid), 0)),
        "is_buyer": viewer_oid == buyer_oid,
    }


def _enrich_conversations(docs, viewer_oid, database):
    user_ids = set()
    prod_ids = set()
    for d in docs:
        if d.get("buyer_id"):
            user_ids.add(d["buyer_id"])
        if d.get("seller_id"):
            user_ids.add(d["seller_id"])
        if d.get("product_id"):
            prod_ids.add(d["product_id"])

    users_map = {}
    if user_ids:
        for u in database[COL_USERS].find(
            {"_id": {"$in": list(user_ids)}},
            {"full_name": 1, "domain": 1, "avatar": 1},
        ):
            users_map[u["_id"]] = u

    products_map = {}
    if prod_ids:
        for p in database[COL_PRODUCTS].find(
            {"_id": {"$in": list(prod_ids)}},
            {"title": 1, "price": 1, "product_type": 1, "images": 1, "status": 1},
        ):
            products_map[p["_id"]] = p

    return [_serialize_conversation(d, viewer_oid, users_map, products_map) for d in docs]


def list_user_conversations(user_id, search="", db=None):
    """List all conversations for user_id, newest activity first."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return []
    database = db if db is not None else get_db()
    docs = list(
        database[COL_CONVERSATIONS]
        .find({"$or": [{"buyer_id": user_oid}, {"seller_id": user_oid}]})
        .sort("last_message_at", DESCENDING)
    )
    items = _enrich_conversations(docs, user_oid, database)

    q = (search or "").strip().lower()
    if q:
        items = [
            c
            for c in items
            if q in c["other_user_name"].lower()
            or q in c["product_title"].lower()
            or q in c["last_message"].lower()
        ]
    return items


def get_conversation_for_user(conversation_id, user_id, db=None):
    """Return enriched conversation dict ONLY if user_id is a participant."""
    conv_oid = parse_object_id(conversation_id)
    user_oid = parse_object_id(user_id)
    if conv_oid is None or user_oid is None:
        return None, "NotFound"

    database = db if db is not None else get_db()
    doc = database[COL_CONVERSATIONS].find_one({"_id": conv_oid})
    if not doc:
        return None, "NotFound"
    if not _is_participant_doc(doc, user_oid):
        return None, "Forbidden"

    return _enrich_conversations([doc], user_oid, database)[0], None


def _serialize_message(doc, users_map):
    sender = users_map.get(doc.get("sender_id")) or {}
    created = doc.get("created_at")
    return {
        "id": str(doc["_id"]),
        "conversation_id": str(doc["conversation_id"]),
        "sender_id": str(doc["sender_id"]),
        "receiver_id": str(doc["receiver_id"]) if doc.get("receiver_id") else "",
        "sender_name": sender.get("full_name") or "Community Member",
        "message": doc.get("body") or doc.get("message") or "",
        "is_read": bool(doc.get("is_read", False)),
        "created_at": created.isoformat() if created else "",
        "created_display": created.strftime("%d %b, %I:%M %p") if created else "",
    }


def list_messages(conversation_id, user_id, page=1, per_page=MESSAGES_PER_PAGE, db=None):
    """Return paginated message history (oldest -> newest within page) for participants.

    Page 1 returns the most recent `per_page` messages; page 2 returns older ones.
    """
    conv_oid = parse_object_id(conversation_id)
    user_oid = parse_object_id(user_id)
    if conv_oid is None or user_oid is None:
        return None, "NotFound"

    database = db if db is not None else get_db()
    conv = database[COL_CONVERSATIONS].find_one(
        {"_id": conv_oid}, {"buyer_id": 1, "seller_id": 1}
    )
    if not conv:
        return None, "NotFound"
    if not _is_participant_doc(conv, user_oid):
        return None, "Forbidden"

    page_num = max(1, int(page or 1))
    msg_col = database[COL_MESSAGES]
    total = msg_col.count_documents({"conversation_id": conv_oid})
    total_pages = max(1, (total + per_page - 1) // per_page) if total else 1
    skip = (page_num - 1) * per_page

    # Fetch newest window descending, then reverse for chronological display
    desc_docs = list(
        msg_col.find({"conversation_id": conv_oid})
        .sort("created_at", DESCENDING)
        .skip(skip)
        .limit(per_page)
    )
    docs = list(reversed(desc_docs))

    sender_ids = list({d.get("sender_id") for d in docs if d.get("sender_id")})
    users_map = {}
    if sender_ids:
        for u in database[COL_USERS].find(
            {"_id": {"$in": sender_ids}}, {"full_name": 1}
        ):
            users_map[u["_id"]] = u

    return {
        "messages": [_serialize_message(d, users_map) for d in docs],
        "page": page_num,
        "per_page": per_page,
        "total": total,
        "total_pages": total_pages,
        "has_older": page_num < total_pages,
    }, None


def send_message(conversation_id, sender_id, raw_body, db=None):
    """Validate, rate-limit, persist message in MongoDB, and update conversation metadata.

    Returns (serialized_message, error_code_or_msg).
    """
    conv_oid = parse_object_id(conversation_id)
    sender_oid = parse_object_id(sender_id)
    if conv_oid is None or sender_oid is None:
        return None, "Conversation not found."

    body, err = validate_message_body(raw_body)
    if err:
        return None, err

    if not check_message_rate_limit(sender_oid):
        return None, "You are sending messages too quickly. Please wait a moment."

    database = db if db is not None else get_db()
    sender_doc = database[COL_USERS].find_one({"_id": sender_oid}, {"is_active": 1})
    if not sender_doc or not sender_doc.get("is_active", True):
        return None, "Your account is suspended and cannot send messages."

    conv = database[COL_CONVERSATIONS].find_one({"_id": conv_oid})
    if not conv:
        return None, "Conversation not found."
    if not _is_participant_doc(conv, sender_oid):
        return None, "Forbidden"

    receiver_oid = (
        conv["seller_id"] if sender_oid == conv["buyer_id"] else conv["buyer_id"]
    )
    now = utc_now()
    preview = body[:MAX_PREVIEW_LEN]

    msg_doc = {
        "conversation_id": conv_oid,
        "sender_id": sender_oid,
        "receiver_id": receiver_oid,
        "body": body,
        "message": body,
        "is_read": False,
        "read_at": None,
        "created_at": now,
    }
    try:
        res = database[COL_MESSAGES].insert_one(msg_doc)
        msg_doc["_id"] = res.inserted_id

        database[COL_CONVERSATIONS].update_one(
            {"_id": conv_oid},
            {
                "$set": {
                    "last_message": preview,
                    "last_message_preview": preview,
                    "last_message_at": now,
                    "updated_at": now,
                },
                "$inc": {f"unread_counts.{str(receiver_oid)}": 1},
            },
        )

        sender_user = database[COL_USERS].find_one(
            {"_id": sender_oid}, {"full_name": 1}
        )
        users_map = {sender_oid: sender_user} if sender_user else {}

        # Create grouped, privacy-safe notification (no full message content leaked)
        from app.services.notification_service import create_notification

        sender_name = (sender_user.get("full_name") if sender_user else None) or "another marketplace user"
        create_notification(
            recipient_id=receiver_oid,
            sender_id=sender_oid,
            notif_type="message",
            title="New Message",
            body=f"You received a message from {sender_name}.",
            reference_type="conversation",
            reference_id=conv_oid,
            link=f"/messages/{conv_oid}",
            event_key=f"msg:{conv_oid}",
            group_unread=True,
            db=database,
        )
        return _serialize_message(msg_doc, users_map), None
    except PyMongoError:
        return None, "Could not send message right now. Please try again."


def mark_conversation_read(conversation_id, reader_id, db=None):
    """Mark all messages addressed to reader_id as read and reset unread count."""
    conv_oid = parse_object_id(conversation_id)
    reader_oid = parse_object_id(reader_id)
    if conv_oid is None or reader_oid is None:
        return False, "NotFound"

    database = db if db is not None else get_db()
    conv = database[COL_CONVERSATIONS].find_one(
        {"_id": conv_oid}, {"buyer_id": 1, "seller_id": 1}
    )
    if not conv:
        return False, "NotFound"
    if not _is_participant_doc(conv, reader_oid):
        return False, "Forbidden"

    now = utc_now()
    try:
        database[COL_MESSAGES].update_many(
            {
                "conversation_id": conv_oid,
                "receiver_id": reader_oid,
                "is_read": False,
            },
            {"$set": {"is_read": True, "read_at": now}},
        )
        database[COL_CONVERSATIONS].update_one(
            {"_id": conv_oid},
            {"$set": {f"unread_counts.{str(reader_oid)}": 0}},
        )
        return True, None
    except PyMongoError:
        return False, "Error"


def get_total_unread_count(user_id, db=None):
    """Return total unread message count across all conversations for a user."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return 0
    database = db if db is not None else get_db()
    uid_str = str(user_oid)
    total = 0
    try:
        cursor = database[COL_CONVERSATIONS].find(
            {"$or": [{"buyer_id": user_oid}, {"seller_id": user_oid}]},
            {"unread_counts": 1},
        )
        for doc in cursor:
            total += int((doc.get("unread_counts") or {}).get(uid_str, 0))
    except PyMongoError:
        return 0
    return total
