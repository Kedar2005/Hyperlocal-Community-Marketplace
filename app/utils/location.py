"""GeoJSON coordinate, radius, and distance formatting utilities.

Strictly follows GeoJSON Point order: [longitude, latitude].
- Longitude: -180 to 180
- Latitude:  -90 to 90
"""

import math

RADIUS_OPTIONS_KM = (1, 3, 5, 10, 25, 50, 100)
DEFAULT_RADIUS_KM = 10.0
MIN_RADIUS_KM = 0.5
MAX_RADIUS_KM = 200.0


def parse_coordinates(raw_lat, raw_lng):
    """Validate optional latitude/longitude strings.

    Returns (lat, lng, error_message).
    - If both are empty: (None, None, None).
    - If only one is provided or either is invalid/out of range: (None, None, error).
    """
    lat_str = (str(raw_lat).strip() if raw_lat is not None else "")
    lng_str = (str(raw_lng).strip() if raw_lng is not None else "")

    if not lat_str and not lng_str:
        return None, None, None
    if not lat_str or not lng_str:
        return None, None, "Both latitude and longitude are required when specifying coordinates."

    try:
        lat = float(lat_str)
    except ValueError:
        return None, None, "Latitude must be a valid number."

    try:
        lng = float(lng_str)
    except ValueError:
        return None, None, "Longitude must be a valid number."

    if not (math.isfinite(lat) and math.isfinite(lng)):
        return None, None, "Coordinates must be valid finite numbers."

    if not (-90.0 <= lat <= 90.0):
        return None, None, "Latitude must be between -90 and 90."

    if not (-180.0 <= lng <= 180.0):
        return None, None, "Longitude must be between -180 and 180."

    return round(lat, 6), round(lng, 6), None


def build_geojson_point(lat, lng):
    """Build a GeoJSON Point strictly in [longitude, latitude] order."""
    if lat is None or lng is None:
        return None
    if not (math.isfinite(lat) and math.isfinite(lng)):
        raise ValueError("Coordinates must be finite numbers.")
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lng <= 180.0):
        raise ValueError("Coordinates out of valid GeoJSON range.")
    return {
        "type": "Point",
        "coordinates": [float(lng), float(lat)],
    }


def is_valid_geojson_point(location_obj):
    """Return True if location_obj is a valid GeoJSON Point document."""
    if not isinstance(location_obj, dict):
        return False
    if location_obj.get("type") != "Point":
        return False
    coords = location_obj.get("coordinates")
    if not isinstance(coords, (list, tuple)) or len(coords) != 2:
        return False
    lng, lat = coords
    if not isinstance(lng, (int, float)) or not isinstance(lat, (int, float)):
        return False
    if not (math.isfinite(lng) and math.isfinite(lat)):
        return False
    return -180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0


def validate_radius_km(raw_radius, default=DEFAULT_RADIUS_KM):
    """Validate search radius in km. Returns (radius_km, error_message)."""
    val_str = (str(raw_radius).strip() if raw_radius is not None else "")
    if not val_str:
        return float(default), None

    try:
        radius = float(val_str)
    except ValueError:
        return float(default), "Search radius must be a valid number."

    if not math.isfinite(radius):
        return float(default), "Search radius must be a valid finite number."

    if radius < MIN_RADIUS_KM or radius > MAX_RADIUS_KM:
        return (
            float(default),
            f"Search radius must be between {MIN_RADIUS_KM} km and {int(MAX_RADIUS_KM)} km.",
        )

    return round(radius, 2), None


def validate_min_distance_km(raw_min, max_radius_km):
    """Validate optional minimum distance in km. Returns (min_km, error_message)."""
    val_str = (str(raw_min).strip() if raw_min is not None else "")
    if not val_str:
        return 0.0, None

    try:
        min_km = float(val_str)
    except ValueError:
        return 0.0, "Minimum distance must be a valid number."

    if not math.isfinite(min_km) or min_km < 0:
        return 0.0, "Minimum distance cannot be negative."

    if min_km >= max_radius_km:
        return 0.0, "Minimum distance must be smaller than the search radius."

    return round(min_km, 2), None


def format_distance(meters):
    """Format a spherical distance in meters into a readable label."""
    if meters is None:
        return ""
    try:
        m = float(meters)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(m) or m < 0:
        return ""
    if m < 50:
        return "Nearby"
    if m < 1000:
        rounded = int(round(m / 10.0) * 10)
        return f"{rounded} m away"
    km = m / 1000.0
    if km < 10:
        return f"{km:.1f} km away"
    return f"{km:.0f} km away"
