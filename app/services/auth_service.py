"""Authentication service backed by MongoDB Atlas (PyMongo).

Uses the single shared database connection from app.database.get_db().
Never stores, logs, or returns plain-text passwords or password hashes.
"""

from pymongo.errors import DuplicateKeyError, PyMongoError

from app.constants import COL_USERS
from app.database import get_db
from app.utils.security import (
    hash_password,
    parse_object_id,
    public_user_dict,
    utc_now,
    verify_password,
)

# Pre-computed dummy hash for constant-time comparison when email does not exist.
_DUMMY_HASH = hash_password("Dummy!NotARealPassword123")


def register_user(full_name, email, password, phone, domain, db=None):
    """Register a new user in MongoDB 'users' collection.

    Returns (safe_user_dict, error_message).
    """
    database = db if db is not None else get_db()
    users_col = database[COL_USERS]
    normalized_email = email.strip().lower()

    try:
        if users_col.find_one({"email": normalized_email}, {"_id": 1}):
            return None, "That email address is already registered. Please log in."

        now = utc_now()
        user_doc = {
            "full_name": full_name.strip(),
            "email": normalized_email,
            "password_hash": hash_password(password),
            "phone": (phone or "").strip(),
            "domain": (domain or "").strip(),
            "city": "",
            "area": "",
            "bio": "",
            "avatar": None,
            "role": "user",
            "is_active": True,
            "rating_avg": 0.0,
            "rating_count": 0,
            "created_at": now,
            "updated_at": now,
        }
        result = users_col.insert_one(user_doc)
        user_doc["_id"] = result.inserted_id
        return public_user_dict(user_doc), None
    except DuplicateKeyError:
        return None, "That email address is already registered. Please log in."
    except PyMongoError:
        return None, "Could not create your account right now. Please try again."


def authenticate_user(email, password, db=None):
    """Verify credentials against MongoDB 'users' collection.

    Returns (safe_user_dict, error_message). Uses a generic error for bad
    credentials so account existence is never leaked.
    """
    database = db if db is not None else get_db()
    users_col = database[COL_USERS]
    normalized_email = (email or "").strip().lower()

    try:
        user_doc = users_col.find_one({"email": normalized_email})
    except PyMongoError:
        return None, "Unable to sign in right now. Please try again."

    if not user_doc:
        # Equalize timing slightly without leaking existence
        verify_password(_DUMMY_HASH, password)
        return None, "Incorrect email or password. Please try again."

    stored_hash = user_doc.get("password_hash", "")
    if not verify_password(stored_hash, password):
        return None, "Incorrect email or password. Please try again."

    if not user_doc.get("is_active", True):
        return (
            None,
            "Your account has been deactivated. Please contact an administrator.",
        )

    return public_user_dict(user_doc), None


def get_user_by_id(user_id, db=None):
    """Fetch a user document by ObjectId/string without exposing password_hash."""
    oid = parse_object_id(user_id)
    if oid is None:
        return None

    database = db if db is not None else get_db()
    try:
        user_doc = database[COL_USERS].find_one(
            {"_id": oid},
            {"password_hash": 0},
        )
        return public_user_dict(user_doc)
    except PyMongoError:
        return None


def build_session_payload(user_dict):
    """Return minimal, non-sensitive values stored in the signed session cookie."""
    return {
        "user_id": str(user_dict["_id"]),
        "user_name": user_dict.get("full_name", ""),
        "domain": user_dict.get("domain", ""),
        "role": (user_dict.get("role") or "user").lower(),
    }
