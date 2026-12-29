"""Single source of truth for application enums, statuses, and limits."""

CATEGORIES = (
    "Electronics",
    "Books",
    "Furniture",
    "Clothes",
    "Vehicles",
    "Sports",
    "Other",
)

PRODUCT_TYPES = ("Sell", "Rent", "Donate")

CONDITIONS = ("New", "Like New", "Good", "Fair", "Poor")

PRODUCT_STATUSES = (
    "Available",
    "Reserved",
    "Sold",
    "Rented",
    "Donated",
    "Removed",
)

PUBLIC_PRODUCT_STATUSES = ("Available", "Reserved")

REQUEST_TYPES = ("purchase", "rental", "donation")

REQUEST_STATUSES = (
    "pending",
    "accepted",
    "rejected",
    "cancelled",
    "completed",
    "expired",
)

PRODUCT_TYPE_TO_REQUEST_TYPE = {
    "Sell": "purchase",
    "Rent": "rental",
    "Donate": "donation",
}

PRODUCT_TYPE_TO_FINAL_STATUS = {
    "Sell": "Sold",
    "Rent": "Rented",
    "Donate": "Donated",
}

REPORT_TARGETS = ("product", "review", "user")

REPORT_REASONS = (
    "Spam or duplicate",
    "Fraud or scam",
    "Inappropriate content",
    "Prohibited item",
    "Misleading listing",
    "Harassment",
    "Other",
)

REPORT_STATUSES = ("Open", "Reviewed", "Resolved", "Dismissed")
ADMIN_REPORT_STATUSES = ("pending", "under_review", "resolved", "dismissed")

NOTIFICATION_TYPES = (
    "message",
    "product",
    "favorite",
    "review",
    "rating",
    "request",
    "moderation",
    "account",
    "system",
)

USER_ROLES = ("user", "admin")

# Validation & upload limits
MAX_PRICE = 10_000_000.0
MAX_TITLE_LEN = 150
MAX_DESC_LEN = 5000
MAX_NAME_LEN = 100
MAX_EMAIL_LEN = 100
MAX_PHONE_LEN = 20
MAX_DOMAIN_LEN = 120
MAX_CITY_LEN = 80
MAX_AREA_LEN = 100
MAX_BIO_LEN = 500
MAX_REVIEW_LEN = 1000
MAX_MESSAGE_LEN = 2000
MAX_IMAGES_PER_PRODUCT = 5
MAX_IMAGE_DIM = (1600, 1600)
ALLOWED_IMAGE_EXTENSIONS = frozenset({"png", "jpg", "jpeg", "gif", "webp"})
DEFAULT_IMAGE_SENTINEL = "default.jpg"
ITEMS_PER_PAGE = 12
DEFAULT_SEARCH_RADIUS_KM = 10.0
MAX_SEARCH_RADIUS_KM = 200.0

# MongoDB collection names
COL_USERS = "users"
COL_PRODUCTS = "products"
COL_FAVORITES = "favorites"
COL_REVIEWS = "reviews"
COL_CONVERSATIONS = "conversations"
COL_MESSAGES = "messages"
COL_NOTIFICATIONS = "notifications"
COL_REQUESTS = "requests"
COL_REPORTS = "reports"
COL_ADMIN_LOGS = "admin_logs"

ALL_COLLECTIONS = (
    COL_USERS,
    COL_PRODUCTS,
    COL_FAVORITES,
    COL_REVIEWS,
    COL_CONVERSATIONS,
    COL_MESSAGES,
    COL_NOTIFICATIONS,
    COL_REQUESTS,
    COL_REPORTS,
    COL_ADMIN_LOGS,
)
