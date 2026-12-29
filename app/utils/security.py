"""Security, password hashing, input validation, and safe-redirect helpers.

Never logs, prints, or returns plain-text passwords or password hashes.
"""

import re
from datetime import datetime, timezone
from urllib.parse import urlparse

from bson import ObjectId
from bson.errors import InvalidId
from werkzeug.security import check_password_hash, generate_password_hash

from app.constants import (
    MAX_DOMAIN_LEN,
    MAX_EMAIL_LEN,
    MAX_NAME_LEN,
    MAX_PHONE_LEN,
)

MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_RE = re.compile(r"^[0-9+\-\s()]{7,20}$")
HAS_LETTER_RE = re.compile(r"[A-Za-z]")
HAS_DIGIT_RE = re.compile(r"\d")


def utc_now():
    """Return a timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


def hash_password(plain_password):
    """Hash a password using Werkzeug's secure scrypt/pbkdf2 algorithm."""
    if not plain_password or not isinstance(plain_password, str):
        raise ValueError("Password must be a non-empty string.")
    return generate_password_hash(plain_password)


def verify_password(password_hash, plain_password):
    """Verify a plain-text password against a stored Werkzeug hash."""
    if not password_hash or not plain_password:
        return False
    if not isinstance(password_hash, str) or not isinstance(plain_password, str):
        return False
    try:
        return check_password_hash(password_hash, plain_password)
    except (ValueError, TypeError):
        return False


def validate_email(raw_email):
    """Normalize and validate an email address. Returns (normalized, error)."""
    email = (raw_email or "").strip().lower()
    if not email:
        return email, "Email address is required."
    if len(email) > MAX_EMAIL_LEN:
        return email, f"Email address must be {MAX_EMAIL_LEN} characters or fewer."
    if not EMAIL_RE.match(email):
        return email, "Please enter a valid email address."
    return email, None


def validate_password_strength(password):
    """Return a list of password-strength validation errors."""
    errors = []
    if not password:
        return ["Password is required."]
    if len(password) < MIN_PASSWORD_LEN:
        errors.append(f"Password must be at least {MIN_PASSWORD_LEN} characters long.")
    if len(password) > MAX_PASSWORD_LEN:
        errors.append(f"Password must be {MAX_PASSWORD_LEN} characters or fewer.")
    if not password.strip():
        errors.append("Password cannot be only spaces.")
    if not HAS_LETTER_RE.search(password):
        errors.append("Password must include at least one letter.")
    if not HAS_DIGIT_RE.search(password):
        errors.append("Password must include at least one number.")
    return errors


def validate_phone(raw_phone, required=True):
    """Validate a phone number. Returns (cleaned_phone, error)."""
    phone = (raw_phone or "").strip()
    if not phone:
        return phone, ("Phone number is required." if required else None)
    if len(phone) > MAX_PHONE_LEN or not PHONE_RE.match(phone):
        return phone, "Please enter a valid phone number."
    return phone, None


def validate_registration_input(form):
    """Validate user registration fields on the server.

    Returns (cleaned_dict, form_data_for_repopulation, errors_list).
    """
    full_name = (form.get("fullname") or form.get("full_name") or "").strip()
    email_raw = form.get("email", "")
    phone_raw = form.get("phone", "")
    domain = (form.get("domain") or "").strip()
    password = form.get("password") or ""
    confirm_password = form.get("confirm_password")

    email, email_err = validate_email(email_raw)
    phone, phone_err = validate_phone(phone_raw, required=True)

    errors = []
    if not full_name:
        errors.append("Full name is required.")
    elif len(full_name) > MAX_NAME_LEN:
        errors.append(f"Full name must be {MAX_NAME_LEN} characters or fewer.")

    if email_err:
        errors.append(email_err)

    if phone_err:
        errors.append(phone_err)

    if not domain:
        errors.append("Community / domain is required.")
    elif len(domain) > MAX_DOMAIN_LEN:
        errors.append(f"Community / domain must be {MAX_DOMAIN_LEN} characters or fewer.")

    errors.extend(validate_password_strength(password))

    if confirm_password is not None and confirm_password != password:
        errors.append("Passwords do not match.")

    form_data = {
        "fullname": full_name,
        "email": email,
        "phone": phone,
        "domain": domain,
    }
    cleaned = {
        **form_data,
        "full_name": full_name,
        "password": password,
    }
    return cleaned, form_data, errors


def validate_login_input(form):
    """Validate login fields on the server. Returns (email, password, errors)."""
    email, email_err = validate_email(form.get("email", ""))
    password = form.get("password") or ""
    errors = []
    if email_err:
        errors.append("Please enter a valid email address.")
    if not password:
        errors.append("Please enter your password.")
    return email, password, errors


def is_safe_url(target):
    """Allow only same-origin relative URLs starting with a single '/'."""
    if not target or not isinstance(target, str):
        return False
    if "\\" in target or "\r" in target or "\n" in target:
        return False
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc:
        return False
    return target.startswith("/") and not target.startswith("//")


def sanitize_next_url(target):
    """Return target if it is a safe relative URL, otherwise None."""
    if target and is_safe_url(target):
        return target
    return None


def parse_object_id(value):
    """Safely convert a value to a BSON ObjectId or return None."""
    if isinstance(value, ObjectId):
        return value
    if not value or not isinstance(value, str):
        return None
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None


def public_user_dict(user_doc):
    """Return a safe copy of a MongoDB user document without password_hash."""
    if not user_doc:
        return None
    safe = {k: v for k, v in user_doc.items() if k != "password_hash"}
    if "_id" in safe:
        safe["id"] = str(safe["_id"])
    return safe
