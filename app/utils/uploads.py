"""Safe image upload validation, sanitization, resizing, and GridFS storage.

All newly uploaded photos are validated and sanitized via Pillow in memory,
then stored in MongoDB Atlas GridFS (shared get_db() connection) using a
reference string of the form ``gridfs:<ObjectId>``.
"""

import io
import logging
import os
import uuid

from flask import current_app, has_app_context
from gridfs.errors import NoFile
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError
from pymongo.errors import PyMongoError

from app.constants import (
    ALLOWED_IMAGE_EXTENSIONS,
    DEFAULT_IMAGE_SENTINEL,
    MAX_IMAGE_DIM,
)
from app.database import get_gridfs as _default_get_gridfs
from app.utils.security import parse_object_id

logger = logging.getLogger("hyperlocal.uploads")

# Guard against decompression bombs (16 MP cap is generous for marketplace photos).
Image.MAX_IMAGE_PIXELS = 16_000_000
MAX_GIF_FRAMES = 50

GRIDFS_PREFIX = "gridfs:"

PIL_FORMAT_EXT = {
    "PNG": "png",
    "JPEG": "jpg",
    "GIF": "gif",
    "WEBP": "webp",
}

PIL_FORMAT_MIME = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    "GIF": "image/gif",
    "WEBP": "image/webp",
}

ALLOWED_SERVE_MIME_TYPES = frozenset(PIL_FORMAT_MIME.values())


def get_gridfs(db=None):
    """Return active GridFS handle (honors app.extensions['gridfs'] for tests)."""
    if has_app_context() and current_app.extensions.get("gridfs") is not None:
        return current_app.extensions["gridfs"]
    return _default_get_gridfs(db=db)


def is_gridfs_ref(value):
    """Return True if value is a ``gridfs:<id>`` stored image reference."""
    return bool(value) and str(value).strip().startswith(GRIDFS_PREFIX)


def extract_gridfs_id(value):
    """Return the GridFS ObjectId for a ``gridfs:<id>`` ref, or None if invalid."""
    if not is_gridfs_ref(value):
        return None
    raw_id = str(value).strip()[len(GRIDFS_PREFIX):]
    return parse_object_id(raw_id)


def allowed_image_extension(filename):
    """Return True if filename has an allowed image extension."""
    return (
        bool(filename)
        and "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_IMAGE_EXTENSIONS
    )


def _encode_sanitized_gif(img, dest_buf):
    """Re-encode GIF frames through Pillow to strip metadata and reject abuse."""
    frames = []
    durations = []
    for idx, frame in enumerate(ImageSequence.Iterator(img)):
        if idx >= MAX_GIF_FRAMES:
            return "GIF animation exceeds the maximum supported frame count (50 frames)."
        converted = frame.convert("RGBA")
        converted.thumbnail(MAX_IMAGE_DIM, Image.Resampling.LANCZOS)
        frames.append(converted.convert("P", palette=Image.Palette.ADAPTIVE))
        durations.append(int(frame.info.get("duration", 100)))

    if not frames:
        return "The uploaded GIF contains no valid frames."

    loop = int(img.info.get("loop", 0)) if isinstance(img.info.get("loop", 0), int) else 0
    if len(frames) == 1:
        frames[0].save(dest_buf, format="GIF", optimize=True)
    else:
        frames[0].save(
            dest_buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=loop,
            optimize=True,
            disposal=2,
        )
    return None


def sanitize_image_stream(stream):
    """Validate, strip metadata/EXIF, and resize an image stream in memory.

    Returns (bytes, ext, mime_type, format_upper, error_message).
    """
    try:
        stream.seek(0)
        with Image.open(stream) as img:
            img_format = (img.format or "").upper()
            if img_format not in PIL_FORMAT_EXT:
                return None, None, None, None, "Invalid or unsupported image file."
            width, height = img.size
            if width <= 0 or height <= 0 or (width * height) > Image.MAX_IMAGE_PIXELS:
                return None, None, None, None, "Image dimensions exceed allowed limits."
            img.load()
            ext = PIL_FORMAT_EXT[img_format]
            mime_type = PIL_FORMAT_MIME[img_format]

            buf = io.BytesIO()
            if img_format == "GIF":
                gif_err = _encode_sanitized_gif(img, buf)
                if gif_err:
                    return None, None, None, None, gif_err
            else:
                processed = ImageOps.exif_transpose(img)
                if img_format == "JPEG" and processed.mode not in ("RGB", "L"):
                    processed = processed.convert("RGB")
                processed.thumbnail(MAX_IMAGE_DIM, Image.Resampling.LANCZOS)
                save_kwargs = {"optimize": True}
                if img_format in ("JPEG", "WEBP"):
                    save_kwargs["quality"] = 85
                processed.save(buf, format=img_format, **save_kwargs)

            return buf.getvalue(), ext, mime_type, img_format, None
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return None, None, None, None, "The uploaded file is not a valid image."


def save_image_upload(file_obj, upload_folder=None, db=None):
    """Validate actual image bytes via Pillow, resize, strip EXIF, and store in GridFS.

    ``upload_folder`` is accepted for caller compatibility and is unused for new uploads.
    Returns (``gridfs:<ObjectId>``, error_message). If no file was provided, returns (None, None).
    """
    if not file_obj or not getattr(file_obj, "filename", ""):
        return None, None

    raw_name = str(file_obj.filename)
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        return None, "Invalid image filename."

    if not allowed_image_extension(raw_name):
        return None, "Only PNG, JPG, JPEG, GIF or WEBP images are allowed."

    sanitized_bytes, ext, mime_type, img_format, err = sanitize_image_stream(file_obj.stream)
    if err:
        return None, err

    token = uuid.uuid4().hex
    try:
        fs = get_gridfs(db=db)
        file_id = fs.put(
            sanitized_bytes,
            filename=f"{token}.{ext}",
            content_type=mime_type,
            metadata={"ext": ext, "format": img_format},
        )
        return f"{GRIDFS_PREFIX}{file_id}", None
    except PyMongoError as exc:
        logger.error("GridFS upload failed (%s)", exc.__class__.__name__)
        return None, "Could not save image. Please try again."


def delete_image_file(ref, upload_folder=None, db=None):
    """Safely delete a stored photo (GridFS ref or unmigrated legacy local file).

    Ignores ``default.jpg``, missing GridFS entries, and invalid references.
    """
    if not ref or ref == DEFAULT_IMAGE_SENTINEL:
        return

    if is_gridfs_ref(ref):
        oid = extract_gridfs_id(ref)
        if oid is None:
            return
        try:
            fs = get_gridfs(db=db)
            fs.delete(oid)
        except (NoFile, PyMongoError) as exc:
            logger.error("GridFS delete failed (%s)", exc.__class__.__name__)
        return

    # Legacy unmigrated external URLs are not deleted locally.
    ref_str = str(ref).strip()
    if ref_str.startswith("http://") or ref_str.startswith("https://"):
        return

    # Safe cleanup for unmigrated legacy local files only.
    if not upload_folder:
        return
    safe_name = os.path.basename(ref_str)
    upload_root = os.path.abspath(upload_folder)
    target = os.path.abspath(os.path.join(upload_root, safe_name))
    try:
        if os.path.commonpath([upload_root, target]) != upload_root:
            return
        if os.path.isfile(target):
            os.remove(target)
    except OSError:
        pass
