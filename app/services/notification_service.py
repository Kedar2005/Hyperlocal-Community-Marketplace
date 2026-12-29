"""Centralized notification service backed by MongoDB 'notifications'.

Compatible with both Phase 10 records ('user_id', 'message') and the Phase 11
schema ('recipient_id', 'body', 'reference_type', 'reference_id', 'event_key').
Always persists to MongoDB BEFORE emitting Socket.IO updates strictly to the
recipient's private room ('user:<recipient_id>').
"""

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.constants import COL_NOTIFICATIONS, NOTIFICATION_TYPES
from app.database import get_db
from app.extensions import socketio
from app.utils.pagination import Pagination
from app.utils.security import is_safe_url, parse_object_id, utc_now

# Legacy type aliases normalized gently on read/write
_TYPE_ALIASES = {
    "listing": "product",
}

MAX_TITLE_LEN = 120
MAX_BODY_LEN = 300


def _normalize_type(notif_type):
    raw = (notif_type or "system").strip().lower()
    raw = _TYPE_ALIASES.get(raw, raw)
    return raw if raw in NOTIFICATION_TYPES else None


def _owner_filter(user_oid):
    """Match notifications belonging to user_oid (supports Phase 10 + 11 docs)."""
    return {"$or": [{"recipient_id": user_oid}, {"user_id": user_oid}]}


def _format_relative_time(dt):
    if not dt:
        return ""
    now = utc_now()
    if dt.tzinfo is None:
        from datetime import timezone
        dt = dt.replace(tzinfo=timezone.utc)
    seconds = int((now - dt).total_seconds())
    if seconds < 60:
        return "Just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days} days ago"
    return dt.strftime("%d %b %Y")


def _serialize_notification(doc):
    if not doc:
        return None
    created = doc.get("created_at")
    read_at = doc.get("read_at")
    link = doc.get("link") or "/notifications"
    if not is_safe_url(link):
        link = "/notifications"
    return {
        "id": str(doc["_id"]),
        "type": _normalize_type(doc.get("type")) or "system",
        "title": doc.get("title") or "Notification",
        "body": doc.get("body") or doc.get("message") or "",
        "reference_type": doc.get("reference_type") or "",
        "reference_id": str(doc["reference_id"]) if doc.get("reference_id") else "",
        "link": link,
        "is_read": bool(doc.get("is_read", False)),
        "read_at": read_at.isoformat() if read_at else None,
        "created_at": created.isoformat() if created else "",
        "time_ago": _format_relative_time(created),
    }


def _emit_realtime(recipient_oid, serialized, db):
    """Push notification & unread count strictly to recipient's private room."""
    if not getattr(socketio, "server", None):
        return
    try:
        room = f"user:{recipient_oid}"
        count = get_unread_count(recipient_oid, db=db)
        socketio.emit("new_notification", serialized, to=room)
        socketio.emit("notification_count_updated", {"unread_count": count}, to=room)
    except Exception:
        # Never let socket delivery errors break database operations
        pass


def create_notification(
    recipient_id,
    notif_type,
    title,
    body,
    sender_id=None,
    reference_type=None,
    reference_id=None,
    link=None,
    event_key=None,
    group_unread=False,
    emit=True,
    db=None,
):
    """Create a notification in MongoDB and optionally push via Socket.IO.

    Idempotency:
    - If `event_key` is supplied and a matching notification already exists
      (either unread when `group_unread=True`, or any record otherwise),
      avoids inserting a duplicate.
    """
    recipient_oid = parse_object_id(recipient_id)
    if recipient_oid is None:
        return None, "Invalid recipient."

    normalized_type = _normalize_type(notif_type)
    if normalized_type is None:
        return None, "Invalid notification type."

    title_clean = (title or "").strip()[:MAX_TITLE_LEN]
    body_clean = (body or "").strip()[:MAX_BODY_LEN]
    if not title_clean or not body_clean:
        return None, "Notification title and body are required."

    sender_oid = parse_object_id(sender_id) if sender_id is not None else None
    ref_oid = parse_object_id(reference_id) if reference_id is not None else None
    safe_link = link if (link and is_safe_url(link)) else "/notifications"

    database = db if db is not None else get_db()
    col = database[COL_NOTIFICATIONS]

    try:
        if event_key:
            dup_query = {
                "event_key": str(event_key),
                **_owner_filter(recipient_oid),
            }
            if group_unread:
                dup_query["is_read"] = False
            existing = col.find_one(dup_query)
            if existing:
                # Refresh timestamp/body when grouping active unread conversation alerts
                if group_unread:
                    now = utc_now()
                    col.update_one(
                        {"_id": existing["_id"]},
                        {"$set": {"body": body_clean, "message": body_clean, "created_at": now}},
                    )
                    existing["body"] = body_clean
                    existing["created_at"] = now
                return _serialize_notification(existing), None

        now = utc_now()
        doc = {
            "recipient_id": recipient_oid,
            "user_id": recipient_oid,  # backward compatibility with Phase 10 index/readers
            "sender_id": sender_oid,
            "type": normalized_type,
            "title": title_clean,
            "body": body_clean,
            "message": body_clean,  # backward compatibility
            "reference_type": (reference_type or "")[:40],
            "reference_id": ref_oid,
            "link": safe_link,
            "is_read": False,
            "read_at": None,
            "created_at": now,
            "metadata": {},
        }
        if event_key:
            doc["event_key"] = str(event_key)[:160]

        res = col.insert_one(doc)
        doc["_id"] = res.inserted_id
        serialized = _serialize_notification(doc)
        if emit:
            _emit_realtime(recipient_oid, serialized, database)
        return serialized, None
    except PyMongoError:
        return None, "Could not create notification."


def get_unread_count(user_id, db=None):
    """Return actual unread notification count from MongoDB."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return 0
    database = db if db is not None else get_db()
    try:
        return database[COL_NOTIFICATIONS].count_documents(
            {"$and": [_owner_filter(user_oid), {"is_read": False}]}
        )
    except PyMongoError:
        return 0


def get_user_notifications(
    user_id, unread_only=False, notif_type="", page=1, per_page=20, db=None
):
    """Return paginated notifications belonging ONLY to user_id, newest first."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return Pagination([], 1, per_page, 0)

    database = db if db is not None else get_db()
    clauses = [_owner_filter(user_oid)]
    if unread_only:
        clauses.append({"is_read": False})
    if notif_type:
        norm = _normalize_type(notif_type)
        if norm:
            clauses.append({"type": norm})

    query = clauses[0] if len(clauses) == 1 else {"$and": clauses}
    col = database[COL_NOTIFICATIONS]
    page_num = max(1, int(page or 1))
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    items = [_serialize_notification(d) for d in docs]
    return Pagination(items, page_num, per_page, total)


def get_notification_by_id(notification_id, user_id, db=None):
    """Fetch a single notification ONLY if owned by user_id."""
    notif_oid = parse_object_id(notification_id)
    user_oid = parse_object_id(user_id)
    if notif_oid is None or user_oid is None:
        return None
    database = db if db is not None else get_db()
    doc = database[COL_NOTIFICATIONS].find_one(
        {"$and": [{"_id": notif_oid}, _owner_filter(user_oid)]}
    )
    return _serialize_notification(doc) if doc else None


def mark_notification_read(notification_id, user_id, db=None):
    """Mark one notification as read ONLY if owned by user_id."""
    notif_oid = parse_object_id(notification_id)
    user_oid = parse_object_id(user_id)
    if notif_oid is None or user_oid is None:
        return False

    database = db if db is not None else get_db()
    try:
        res = database[COL_NOTIFICATIONS].update_one(
            {"$and": [{"_id": notif_oid}, _owner_filter(user_oid)]},
            {"$set": {"is_read": True, "read_at": utc_now()}},
        )
        return res.matched_count > 0
    except PyMongoError:
        return False


def mark_all_notifications_read(user_id, db=None):
    """Mark all unread notifications belonging to user_id as read."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return 0
    database = db if db is not None else get_db()
    try:
        res = database[COL_NOTIFICATIONS].update_many(
            {"$and": [_owner_filter(user_oid), {"is_read": False}]},
            {"$set": {"is_read": True, "read_at": utc_now()}},
        )
        return int(res.modified_count)
    except PyMongoError:
        return 0


def delete_notification(notification_id, user_id, db=None):
    """Delete one notification ONLY if owned by user_id."""
    notif_oid = parse_object_id(notification_id)
    user_oid = parse_object_id(user_id)
    if notif_oid is None or user_oid is None:
        return False
    database = db if db is not None else get_db()
    try:
        res = database[COL_NOTIFICATIONS].delete_one(
            {"$and": [{"_id": notif_oid}, _owner_filter(user_oid)]}
        )
        return res.deleted_count > 0
    except PyMongoError:
        return False


def delete_all_read_notifications(user_id, db=None):
    """Delete all read notifications belonging to user_id."""
    user_oid = parse_object_id(user_id)
    if user_oid is None:
        return 0
    database = db if db is not None else get_db()
    try:
        res = database[COL_NOTIFICATIONS].delete_many(
            {"$and": [_owner_filter(user_oid), {"is_read": True}]}
        )
        return int(res.deleted_count)
    except PyMongoError:
        return 0
