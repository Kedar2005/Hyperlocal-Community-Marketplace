"""Immutable administrative audit logging service (MongoDB 'admin_logs').

Security rules:
- Never stores passwords, hashes, SECRET_KEY, tokens, or private message contents.
- Derives admin_id strictly from the authenticated server-side session.
- Ordinary users have zero access to audit records.
"""

from pymongo import DESCENDING
from pymongo.errors import PyMongoError

from app.constants import COL_ADMIN_LOGS, COL_USERS
from app.database import get_db
from app.utils.pagination import Pagination
from app.utils.security import parse_object_id, utc_now

_FORBIDDEN_META_KEYS = frozenset(
    {"password", "password_hash", "secret", "secret_key", "token", "csrf_token", "message_body"}
)


def _sanitize_metadata(metadata):
    if not isinstance(metadata, dict):
        return {}
    clean = {}
    for k, v in metadata.items():
        if str(k).lower() in _FORBIDDEN_META_KEYS:
            continue
        if isinstance(v, (str, int, float, bool)) or v is None:
            clean[str(k)] = v
        else:
            clean[str(k)] = str(v)[:200]
    return clean


def log_admin_action(admin_id, action, target_type, target_id=None, reason="", metadata=None, db=None):
    """Append an audit log event in 'admin_logs'. Returns inserted_id or None."""
    admin_oid = parse_object_id(admin_id)
    if admin_oid is None:
        return None

    target_oid = parse_object_id(target_id) if target_id is not None else None
    doc = {
        "admin_id": admin_oid,
        "action": str(action).strip()[:80],
        "target_type": str(target_type).strip()[:40],
        "target_id": target_oid if target_oid is not None else (str(target_id)[:60] if target_id else None),
        "reason": (reason or "").strip()[:500],
        "metadata": _sanitize_metadata(metadata),
        "created_at": utc_now(),
    }
    database = db if db is not None else get_db()
    try:
        res = database[COL_ADMIN_LOGS].insert_one(doc)
        return res.inserted_id
    except PyMongoError:
        return None


def list_audit_logs(action="", target_type="", page=1, per_page=20, db=None):
    """Return paginated audit logs enriched with admin names (no sensitive fields)."""
    database = db if db is not None else get_db()
    query = {}
    if action:
        query["action"] = action
    if target_type:
        query["target_type"] = target_type

    page_num = max(1, int(page or 1))
    col = database[COL_ADMIN_LOGS]
    total = col.count_documents(query)
    if total == 0:
        return Pagination([], 1, per_page, 0)

    total_pages = max(1, (total + per_page - 1) // per_page)
    if page_num > total_pages:
        page_num = total_pages
    skip = (page_num - 1) * per_page

    docs = list(col.find(query).sort("created_at", DESCENDING).skip(skip).limit(per_page))
    admin_ids = list({d.get("admin_id") for d in docs if d.get("admin_id")})
    admins_map = {}
    if admin_ids:
        for u in database[COL_USERS].find(
            {"_id": {"$in": admin_ids}},
            {"full_name": 1, "email": 1},
        ):
            admins_map[u["_id"]] = u

    items = []
    for d in docs:
        adm = admins_map.get(d.get("admin_id")) or {}
        items.append(
            {
                "id": str(d["_id"]),
                "admin_id": str(d.get("admin_id") or ""),
                "admin_name": adm.get("full_name") or "Administrator",
                "action": d.get("action", ""),
                "target_type": d.get("target_type", ""),
                "target_id": str(d.get("target_id") or ""),
                "reason": d.get("reason", ""),
                "metadata": d.get("metadata") or {},
                "created_at": d.get("created_at"),
            }
        )
    return Pagination(items, page_num, per_page, total)
