"""Environment-based configuration for Hyperlocal Community Marketplace.

Reads all sensitive settings strictly from environment variables (.env).
Never hardcodes database credentials or secrets.
"""

import os
import secrets
import sys
from datetime import timedelta
from urllib.parse import quote_plus

from dotenv import load_dotenv

load_dotenv()

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


_PLACEHOLDER_SECRETS = frozenset(
    {
        "replace-with-a-long-random-secret-key",
        "changeme",
        "dev-secret",
        "secret",
    }
)


def _get_secret_key():
    key = os.getenv("SECRET_KEY", "").strip()
    is_prod = os.getenv("FLASK_ENV", "development").lower() == "production"
    if key:
        if is_prod and (len(key) < 32 or key.lower() in _PLACEHOLDER_SECRETS):
            raise RuntimeError(
                "SECRET_KEY must be a non-placeholder value of at least 32 characters in production."
            )
        return key
    if is_prod:
        raise RuntimeError(
            "SECRET_KEY environment variable is required in production."
        )
    print(
        "WARNING: SECRET_KEY is not set in .env; using an ephemeral "
        "development key (sessions will reset on restart).",
        file=sys.stderr,
    )
    return secrets.token_hex(32)


def _parse_trusted_hosts():
    raw = os.getenv("TRUSTED_HOSTS", "").strip()
    if not raw:
        return None
    hosts = [h.strip() for h in raw.split(",") if h.strip()]
    return hosts or None


def _default_cookie_secure():
    explicit = os.getenv("SESSION_COOKIE_SECURE", "").strip()
    if explicit != "":
        return explicit == "1"
    return os.getenv("FLASK_ENV", "development").lower() == "production"


def validate_production_config(config_obj):
    """Fail safely when required production guardrails are misconfigured."""
    env = str(config_obj.get("ENV", "development")).lower()
    if env != "production":
        return

    secret = str(config_obj.get("SECRET_KEY") or "").strip()
    if len(secret) < 32 or secret.lower() in _PLACEHOLDER_SECRETS:
        raise RuntimeError(
            "Production requires a strong SECRET_KEY (>= 32 characters)."
        )

    require_shared = bool(config_obj.get("REQUIRE_SHARED_RATELIMIT", False))
    uri = str(config_obj.get("RATELIMIT_STORAGE_URI") or "memory://").strip()
    if require_shared and uri.startswith("memory://"):
        raise RuntimeError(
            "REQUIRE_SHARED_RATELIMIT=1 requires a shared RATELIMIT_STORAGE_URI (e.g. redis://...)."
        )


def build_mongo_uri():
    """Build a MongoDB Atlas URI strictly from environment variables."""
    explicit_uri = os.getenv("MONGO_URI", "").strip()
    if explicit_uri:
        return explicit_uri

    username = os.getenv("MONGO_USERNAME", "").strip()
    password = os.getenv("MONGO_PASSWORD", "")
    cluster = os.getenv("MONGO_CLUSTER", "").strip()

    missing = [
        name
        for name, val in (
            ("MONGO_USERNAME", username),
            ("MONGO_PASSWORD", password),
            ("MONGO_CLUSTER", cluster),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required MongoDB environment variables: {', '.join(missing)}"
        )

    return (
        f"mongodb+srv://{quote_plus(username)}:{quote_plus(password)}"
        f"@{cluster}/?retryWrites=true&w=majority"
    )


class Config:
    SECRET_KEY = _get_secret_key()
    DEBUG = os.getenv("FLASK_DEBUG", "0") == "1"
    ENV = os.getenv("FLASK_ENV", "development").lower()

    # MongoDB Atlas settings (resolved lazily via build_mongo_uri() when connecting)
    MONGODB_DATABASE = os.getenv("MONGODB_DATABASE", "hyperlocal_marketplace").strip()
    MONGO_SERVER_SELECTION_TIMEOUT_MS = int(
        os.getenv("MONGO_SERVER_SELECTION_TIMEOUT_MS", "10000")
    )

    # Session cookie hardening
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = _default_cookie_secure()
    PERMANENT_SESSION_LIFETIME = timedelta(days=7)

    # Reverse-proxy & host hardening (opt-in so local dev stays unaffected)
    TRUSTED_HOSTS = _parse_trusted_hosts()
    USE_PROXY_FIX = os.getenv("USE_PROXY_FIX", "0") == "1"

    # Rate limiting (optional Redis URI for multi-worker deployments)
    RATELIMIT_STORAGE_URI = os.getenv("RATELIMIT_STORAGE_URI", "memory://").strip() or "memory://"
    REQUIRE_SHARED_RATELIMIT = os.getenv("REQUIRE_SHARED_RATELIMIT", "0") == "1"
    RATELIMIT_SWALLOW_ERRORS = False

    # Logging
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").strip().upper()

    # Optional Cloudinary storage (used in production when configured; local disk in dev/tests)
    CLOUDINARY_URL = os.getenv("CLOUDINARY_URL", "").strip()
    CLOUDINARY_CLOUD_NAME = os.getenv("CLOUDINARY_CLOUD_NAME", "").strip()
    CLOUDINARY_API_KEY = os.getenv("CLOUDINARY_API_KEY", "").strip()
    CLOUDINARY_API_SECRET = os.getenv("CLOUDINARY_API_SECRET", "").strip()
    CLOUDINARY_FOLDER = (
        os.getenv("CLOUDINARY_FOLDER", "hyperlocal_marketplace").strip()
        or "hyperlocal_marketplace"
    )

    # Paths (reuses existing templates/ and static/uploads/ without losing data)
    TEMPLATES_DIR = os.path.join(PROJECT_ROOT, "templates")
    STATIC_DIR = os.path.join(PROJECT_ROOT, "static")
    UPLOAD_FOLDER = os.path.join(PROJECT_ROOT, "static", "uploads")
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB

    # Pagination
    ITEMS_PER_PAGE = 12


class TestConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    RATELIMIT_ENABLED = False
    DEBUG = False
