"""Safe image upload validation, sanitization, resizing, and deletion.

Storage backend:
- Production (FLASK_ENV=production) with Cloudinary credentials configured:
  uploads sanitized image bytes to Cloudinary and stores the HTTPS secure_url.
- Development & tests (or when Cloudinary is not configured):
  stores sanitized images locally inside upload_folder.
"""

import io
import logging
import os
import re
import uuid
from urllib.parse import urlparse

from flask import current_app, has_app_context
from PIL import Image, ImageOps, ImageSequence, UnidentifiedImageError

from app.constants import (
    ALLOWED_IMAGE_EXTENSIONS,
    DEFAULT_IMAGE_SENTINEL,
    MAX_IMAGE_DIM,
)

logger = logging.getLogger("hyperlocal.uploads")

# Guard against decompression bombs (16 MP cap is generous for marketplace photos).
Image.MAX_IMAGE_PIXELS = 16_000_000
MAX_GIF_FRAMES = 50

PIL_FORMAT_EXT = {
    "PNG": "png",
    "JPEG": "jpg",
    "GIF": "gif",
    "WEBP": "webp",
}

_CLOUDINARY_HOST = "res.cloudinary.com"
_CLOUDINARY_UPLOAD_RE = re.compile(r"/upload/(?:v\d+/)?(.+?)(?:\.[A-Za-z0-9]+)?$")


def is_cloudinary_url(value):
    """Return True if value is an HTTPS URL hosted on Cloudinary."""
    if not value:
        return False
    parsed = urlparse(str(value).strip())
    return parsed.scheme == "https" and parsed.netloc.lower() == _CLOUDINARY_HOST


def extract_cloudinary_public_id(url):
    """Extract the Cloudinary public_id from a secure_url, or None if invalid."""
    if not is_cloudinary_url(url):
        return None
    path = urlparse(str(url).strip()).path
    match = _CLOUDINARY_UPLOAD_RE.search(path)
    if not match:
        return None
    public_id = match.group(1).strip("/")
    return public_id or None


def _get_cloudinary_config():
    """Return dict of Cloudinary config if active in production, else None."""
    if not has_app_context():
        return None
    cfg = current_app.config
    if cfg.get("TESTING"):
        return None
    if str(cfg.get("ENV", "development")).lower() != "production":
        return None

    cloud_url = (cfg.get("CLOUDINARY_URL") or "").strip()
    cloud_name = (cfg.get("CLOUDINARY_CLOUD_NAME") or "").strip()
    api_key = (cfg.get("CLOUDINARY_API_KEY") or "").strip()
    api_secret = (cfg.get("CLOUDINARY_API_SECRET") or "").strip()
    folder = (cfg.get("CLOUDINARY_FOLDER") or "hyperlocal_marketplace").strip()

    if cloud_url:
        return {"cloudinary_url": cloud_url, "folder": folder}
    if cloud_name and api_key and api_secret:
        return {
            "cloud_name": cloud_name,
            "api_key": api_key,
            "api_secret": api_secret,
            "folder": folder,
        }
    return None


def _configure_cloudinary(cfg_dict):
    import cloudinary

    if cfg_dict.get("cloudinary_url"):
        cloudinary.config(cloudinary_url=cfg_dict["cloudinary_url"], secure=True)
    else:
        cloudinary.config(
            cloud_name=cfg_dict["cloud_name"],
            api_key=cfg_dict["api_key"],
            api_secret=cfg_dict["api_secret"],
            secure=True,
        )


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


def _upload_to_cloudinary(data_bytes, ext, public_id, cfg_dict):
    """Upload sanitized image bytes to Cloudinary. Returns (secure_url, error)."""
    try:
        import cloudinary.uploader

        _configure_cloudinary(cfg_dict)
        result = cloudinary.uploader.upload(
            io.BytesIO(data_bytes),
            folder=cfg_dict["folder"],
            public_id=public_id,
            resource_type="image",
            format=ext,
            overwrite=False,
        )
        secure_url = (result or {}).get("secure_url")
        if not secure_url or not is_cloudinary_url(secure_url):
            logger.error("Cloudinary upload returned an invalid URL.")
            return None, "Could not upload image. Please try again."
        return secure_url, None
    except Exception as exc:
        logger.error("Cloudinary upload failed (%s)", exc.__class__.__name__)
        return None, "Could not upload image. Please try again."


def save_image_upload(file_obj, upload_folder):
    """Validate actual image bytes via Pillow, resize, strip EXIF/metadata, and save.

    Returns (filename_or_url, error_message). If no file was provided, returns (None, None).
    """
    if not file_obj or not getattr(file_obj, "filename", ""):
        return None, None

    raw_name = str(file_obj.filename)
    if "/" in raw_name or "\\" in raw_name or "\x00" in raw_name:
        return None, "Invalid image filename."

    if not allowed_image_extension(raw_name):
        return None, "Only PNG, JPG, JPEG, GIF or WEBP images are allowed."

    try:
        file_obj.stream.seek(0)
        with Image.open(file_obj.stream) as img:
            img_format = (img.format or "").upper()
            if img_format not in PIL_FORMAT_EXT:
                return None, "Invalid or unsupported image file."
            width, height = img.size
            if width <= 0 or height <= 0 or (width * height) > Image.MAX_IMAGE_PIXELS:
                return None, "Image dimensions exceed allowed limits."
            img.load()
            ext = PIL_FORMAT_EXT[img_format]
            token = uuid.uuid4().hex

            buf = io.BytesIO()
            if img_format == "GIF":
                gif_err = _encode_sanitized_gif(img, buf)
                if gif_err:
                    return None, gif_err
            else:
                processed = ImageOps.exif_transpose(img)
                if img_format == "JPEG" and processed.mode not in ("RGB", "L"):
                    processed = processed.convert("RGB")
                processed.thumbnail(MAX_IMAGE_DIM, Image.Resampling.LANCZOS)
                save_kwargs = {"optimize": True}
                if img_format in ("JPEG", "WEBP"):
                    save_kwargs["quality"] = 85
                processed.save(buf, format=img_format, **save_kwargs)

            sanitized_bytes = buf.getvalue()

            cloud_cfg = _get_cloudinary_config()
            if cloud_cfg is not None:
                return _upload_to_cloudinary(sanitized_bytes, ext, token, cloud_cfg)

            os.makedirs(upload_folder, exist_ok=True)
            upload_root = os.path.abspath(upload_folder)
            filename = f"{token}.{ext}"
            dest_path = os.path.abspath(os.path.join(upload_root, filename))
            if os.path.commonpath([upload_root, dest_path]) != upload_root:
                return None, "Invalid upload destination."

            with open(dest_path, "wb") as out:
                out.write(sanitized_bytes)
            return filename, None
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        return None, "The uploaded file is not a valid image."


def delete_image_file(filename, upload_folder):
    """Safely delete a stored image (Cloudinary URL or local file). Ignores default.jpg."""
    if not filename or filename == DEFAULT_IMAGE_SENTINEL:
        return

    if is_cloudinary_url(filename):
        public_id = extract_cloudinary_public_id(filename)
        if not public_id:
            return
        cloud_cfg = _get_cloudinary_config()
        if cloud_cfg is None:
            # Allow destroying a Cloudinary URL even if FLASK_ENV drifted, if creds exist.
            if has_app_context():
                cfg = current_app.config
                cloud_url = (cfg.get("CLOUDINARY_URL") or "").strip()
                cn = (cfg.get("CLOUDINARY_CLOUD_NAME") or "").strip()
                ak = (cfg.get("CLOUDINARY_API_KEY") or "").strip()
                asc = (cfg.get("CLOUDINARY_API_SECRET") or "").strip()
                if cloud_url:
                    cloud_cfg = {"cloudinary_url": cloud_url}
                elif cn and ak and asc:
                    cloud_cfg = {"cloud_name": cn, "api_key": ak, "api_secret": asc}
        if cloud_cfg is None:
            return
        try:
            import cloudinary.uploader

            _configure_cloudinary(cloud_cfg)
            cloudinary.uploader.destroy(public_id, resource_type="image", invalidate=True)
        except Exception as exc:
            logger.error("Cloudinary delete failed (%s)", exc.__class__.__name__)
        return

    safe_name = os.path.basename(str(filename))
    upload_root = os.path.abspath(upload_folder)
    target = os.path.abspath(os.path.join(upload_root, safe_name))
    try:
        if os.path.commonpath([upload_root, target]) != upload_root:
            return
        if os.path.isfile(target):
            os.remove(target)
    except OSError:
        pass
