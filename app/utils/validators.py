"""Server-side validators for product and profile forms."""

import math

from app.constants import (
    CATEGORIES,
    CONDITIONS,
    MAX_AREA_LEN,
    MAX_BIO_LEN,
    MAX_CITY_LEN,
    MAX_DESC_LEN,
    MAX_DOMAIN_LEN,
    MAX_NAME_LEN,
    MAX_PRICE,
    MAX_TITLE_LEN,
    PRODUCT_STATUSES,
    PRODUCT_TYPES,
)
from app.utils.location import build_geojson_point, parse_coordinates
from app.utils.security import validate_phone

# Owner-editable statuses (Removed is reserved for moderation/deletion)
OWNER_EDITABLE_STATUSES = tuple(s for s in PRODUCT_STATUSES if s != "Removed")


def validate_product_input(form, include_status=False):
    """Validate product create/edit fields on the server.

    Returns (cleaned_dict, errors_list).
    """
    title = (form.get("title") or "").strip()
    description = (form.get("description") or "").strip()
    category = (form.get("category") or "").strip()
    product_type = (form.get("product_type") or "").strip()
    condition = (form.get("condition") or "Good").strip()
    city = (form.get("city") or "").strip()
    area = (form.get("area") or "").strip()
    price_raw = (form.get("price") or "0").strip()
    status = (form.get("status") or "Available").strip()
    clear_location = (form.get("clear_location") or "").strip() in ("1", "true", "on", "yes")

    errors = []

    if not title:
        errors.append("Item title is required.")
    elif len(title) > MAX_TITLE_LEN:
        errors.append(f"Title must be {MAX_TITLE_LEN} characters or fewer.")

    if len(description) > MAX_DESC_LEN:
        errors.append(f"Description must be {MAX_DESC_LEN:,} characters or fewer.")

    if category not in CATEGORIES:
        errors.append("Please select a valid category.")

    if product_type not in PRODUCT_TYPES:
        errors.append("Please select a valid listing type.")

    if condition not in CONDITIONS:
        errors.append("Please select a valid item condition.")

    if len(city) > MAX_CITY_LEN:
        errors.append(f"City must be {MAX_CITY_LEN} characters or fewer.")

    if len(area) > MAX_AREA_LEN:
        errors.append(f"Area must be {MAX_AREA_LEN} characters or fewer.")

    if include_status and status not in OWNER_EDITABLE_STATUSES:
        errors.append("Please select a valid listing status.")

    location_point = None
    if not clear_location:
        lat, lng, coord_err = parse_coordinates(
            form.get("latitude"), form.get("longitude")
        )
        if coord_err:
            errors.append(coord_err)
        elif lat is not None and lng is not None:
            location_point = build_geojson_point(lat, lng)

    if product_type == "Donate":
        price = 0.0
    else:
        try:
            price = float(price_raw) if price_raw else 0.0
            if not math.isfinite(price):
                errors.append("Price must be a valid finite number.")
                price = 0.0
            elif price < 0:
                errors.append("Price cannot be negative.")
            elif price > MAX_PRICE:
                errors.append(f"Price cannot exceed ₹{int(MAX_PRICE):,}.")
        except ValueError:
            errors.append("Price must be a valid number.")
            price = 0.0

    cleaned = {
        "title": title,
        "description": description,
        "category": category,
        "product_type": product_type,
        "condition": condition,
        "city": city,
        "area": area,
        "price": round(price, 2),
        "location": location_point,
        "clear_location": clear_location,
    }
    if include_status:
        cleaned["status"] = status
    return cleaned, errors


def validate_profile_input(form):
    """Validate profile update fields. Returns (cleaned_dict, errors_list)."""
    full_name = (form.get("full_name") or "").strip()
    phone_raw = form.get("phone") or ""
    domain = (form.get("domain") or "").strip()
    city = (form.get("city") or "").strip()
    area = (form.get("area") or "").strip()
    bio = (form.get("bio") or "").strip()

    errors = []
    if not full_name:
        errors.append("Full name is required.")
    elif len(full_name) > MAX_NAME_LEN:
        errors.append(f"Full name must be {MAX_NAME_LEN} characters or fewer.")

    phone, phone_err = validate_phone(phone_raw, required=False)
    if phone_err:
        errors.append(phone_err)

    if len(domain) > MAX_DOMAIN_LEN:
        errors.append(f"Community / domain must be {MAX_DOMAIN_LEN} characters or fewer.")

    if len(city) > MAX_CITY_LEN:
        errors.append(f"City must be {MAX_CITY_LEN} characters or fewer.")

    if len(area) > MAX_AREA_LEN:
        errors.append(f"Area must be {MAX_AREA_LEN} characters or fewer.")

    if len(bio) > MAX_BIO_LEN:
        errors.append(f"Bio must be {MAX_BIO_LEN} characters or fewer.")

    cleaned = {
        "full_name": full_name,
        "phone": phone,
        "domain": domain,
        "city": city,
        "area": area,
        "bio": bio,
    }
    return cleaned, errors
