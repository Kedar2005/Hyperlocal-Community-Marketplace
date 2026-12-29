"""User profile viewing and editing service backed by MongoDB."""

from pymongo.errors import PyMongoError

from app.constants import COL_FAVORITES, COL_PRODUCTS, COL_USERS
from app.database import get_db
from app.services.auth_service import get_user_by_id
from app.utils.security import parse_object_id, utc_now


def get_profile_data(user_id, db=None):
    """Return safe user profile dict + real listing/favorite counts."""
    oid = parse_object_id(user_id)
    if oid is None:
        return None
    database = db if db is not None else get_db()
    user = get_user_by_id(oid, db=database)
    if not user:
        return None

    listing_count = database[COL_PRODUCTS].count_documents(
        {"owner_id": oid, "status": {"$ne": "Removed"}}
    )
    fav_count = database[COL_FAVORITES].count_documents({"user_id": oid})
    return {
        "user": user,
        "listing_count": listing_count,
        "fav_count": fav_count,
    }


def update_profile(user_id, data, new_avatar=None, db=None):
    """Update only the authenticated user's editable profile fields.

    Preserves existing avatar and untouched fields when not replaced.
    Returns (updated_user_dict, old_avatar_to_delete, error_message).
    """
    oid = parse_object_id(user_id)
    if oid is None:
        return None, None, "User not found."

    database = db if db is not None else get_db()
    users_col = database[COL_USERS]

    try:
        existing = users_col.find_one({"_id": oid}, {"password_hash": 0})
        if not existing:
            return None, None, "User not found."

        updates = {
            "full_name": data["full_name"],
            "phone": data.get("phone", ""),
            "domain": data.get("domain", ""),
            "city": data.get("city", ""),
            "area": data.get("area", ""),
            "bio": data.get("bio", ""),
            "updated_at": utc_now(),
        }

        old_avatar = None
        if new_avatar:
            old_avatar = existing.get("avatar")
            updates["avatar"] = new_avatar

        users_col.update_one({"_id": oid}, {"$set": updates})
        updated_user = get_user_by_id(oid, db=database)
        return updated_user, old_avatar, None
    except PyMongoError:
        return None, None, "Could not update your profile right now. Please try again."
