"""Idempotent script to migrate legacy local and Cloudinary photos into MongoDB GridFS.

Safety guarantees:
- Runs as a DRY RUN by default (no writes to GridFS or MongoDB).
- Pass ``--apply`` to actually store photos in GridFS and update document refs.
- NEVER deletes original local files or remote Cloudinary assets.
- NEVER prints database credentials, URIs, or .env values.

Usage:
    python scripts/migrate_photos_to_gridfs.py          # dry run
    python scripts/migrate_photos_to_gridfs.py --apply  # perform migration
"""

import argparse
import io
import os
import sys
import uuid
from urllib.parse import urlparse
from urllib.request import Request, urlopen

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.config import Config  # noqa: E402
from app.constants import COL_PRODUCTS, COL_USERS, DEFAULT_IMAGE_SENTINEL  # noqa: E402
from app.database import close_mongo_client, get_gridfs, init_mongo, ping_db  # noqa: E402
from app.utils.uploads import GRIDFS_PREFIX, is_gridfs_ref, sanitize_image_stream  # noqa: E402

_ALLOWED_LEGACY_HOSTS = frozenset({"res.cloudinary.com"})
_MAX_DOWNLOAD_BYTES = 5 * 1024 * 1024 + 1024


def _is_legacy_cloudinary_url(value):
    if not value:
        return False
    parsed = urlparse(str(value).strip())
    return parsed.scheme == "https" and parsed.netloc.lower() in _ALLOWED_LEGACY_HOSTS


def _read_source_bytes(ref, upload_folder, downloader=None):
    """Return (bytes, source_kind, error_reason) without deleting originals."""
    ref_str = str(ref).strip()

    if _is_legacy_cloudinary_url(ref_str):
        try:
            if downloader is not None:
                data = downloader(ref_str)
            else:
                req = Request(ref_str, headers={"User-Agent": "HyperlocalMigration/1.0"})
                with urlopen(req, timeout=20) as resp:
                    data = resp.read(_MAX_DOWNLOAD_BYTES + 1)
            if len(data) > _MAX_DOWNLOAD_BYTES:
                return None, "cloudinary", "remote file exceeds 5 MB limit"
            return data, "cloudinary", None
        except Exception as exc:
            return None, "cloudinary", f"download failed ({exc.__class__.__name__})"

    safe_name = os.path.basename(ref_str)
    upload_root = os.path.abspath(upload_folder)
    target = os.path.abspath(os.path.join(upload_root, safe_name))
    try:
        if os.path.commonpath([upload_root, target]) != upload_root:
            return None, "local", "invalid path"
        if not os.path.isfile(target):
            return None, "local", "file not found on disk"
        with open(target, "rb") as fh:
            data = fh.read(_MAX_DOWNLOAD_BYTES + 1)
        if len(data) > _MAX_DOWNLOAD_BYTES:
            return None, "local", "local file exceeds 5 MB limit"
        return data, "local", None
    except OSError as exc:
        return None, "local", f"read failed ({exc.__class__.__name__})"


def migrate_photos(db, fs, upload_folder, apply=False, downloader=None):
    """Migrate product images and user avatars into GridFS. Returns summary dict."""
    summary = {
        "mode": "apply" if apply else "dry_run",
        "products_scanned": 0,
        "users_scanned": 0,
        "would_migrate": 0,
        "migrated": 0,
        "skipped": 0,
        "failed": 0,
        "errors": [],
    }
    migrated_cache = {}

    def _convert_ref(ref, label):
        if not ref or ref == DEFAULT_IMAGE_SENTINEL or is_gridfs_ref(ref):
            summary["skipped"] += 1
            return ref, False
        ref_str = str(ref).strip()
        if ref_str in migrated_cache:
            summary["migrated" if apply else "would_migrate"] += 1
            return migrated_cache[ref_str], True

        raw_bytes, kind, read_err = _read_source_bytes(ref_str, upload_folder, downloader=downloader)
        if read_err:
            summary["failed"] += 1
            summary["errors"].append(f"{label} ({kind}): {read_err}")
            return ref, False

        sanitized, ext, mime_type, img_format, img_err = sanitize_image_stream(io.BytesIO(raw_bytes))
        if img_err:
            summary["failed"] += 1
            summary["errors"].append(f"{label} ({kind}): {img_err}")
            return ref, False

        if not apply:
            summary["would_migrate"] += 1
            return ref, False

        file_id = fs.put(
            sanitized,
            filename=f"{uuid.uuid4().hex}.{ext}",
            content_type=mime_type,
            metadata={"ext": ext, "format": img_format, "migrated_from": kind},
        )
        new_ref = f"{GRIDFS_PREFIX}{file_id}"
        migrated_cache[ref_str] = new_ref
        summary["migrated"] += 1
        return new_ref, True

    # Products: images[] and optional legacy image field
    for prod in db[COL_PRODUCTS].find({}):
        summary["products_scanned"] += 1
        pid = prod["_id"]
        updates = {}

        if isinstance(prod.get("images"), list):
            new_images = []
            changed = False
            for idx, item in enumerate(prod["images"]):
                conv, did_change = _convert_ref(item, f"product:{pid}:images[{idx}]")
                new_images.append(conv)
                changed = changed or did_change
            if changed:
                updates["images"] = new_images

        if prod.get("image") and not prod.get("images"):
            conv, did_change = _convert_ref(prod["image"], f"product:{pid}:image")
            if did_change:
                updates["images"] = [conv]
                updates["image"] = conv

        if apply and updates:
            db[COL_PRODUCTS].update_one({"_id": pid}, {"$set": updates})

    # Users: avatar
    for user in db[COL_USERS].find({}):
        summary["users_scanned"] += 1
        uid = user["_id"]
        avatar = user.get("avatar")
        if not avatar:
            continue
        conv, did_change = _convert_ref(avatar, f"user:{uid}:avatar")
        if apply and did_change:
            db[COL_USERS].update_one({"_id": uid}, {"$set": {"avatar": conv}})

    return summary


def main():
    parser = argparse.ArgumentParser(
        description="Migrate legacy local and Cloudinary photos into MongoDB GridFS (dry-run by default)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write photos to GridFS and update MongoDB documents (originals are never deleted).",
    )
    args = parser.parse_args()

    ok, info = ping_db(timeout_ms=10000)
    if not ok:
        print(f"ERROR: Could not connect to MongoDB Atlas: {info}", file=sys.stderr)
        close_mongo_client()
        sys.exit(1)

    try:
        db = init_mongo()
        fs = get_gridfs(db)
        summary = migrate_photos(
            db=db,
            fs=fs,
            upload_folder=Config.UPLOAD_FOLDER,
            apply=args.apply,
        )
        print(f"Photo migration ({summary['mode']}) on database '{info}':")
        print(f"  Products scanned : {summary['products_scanned']}")
        print(f"  Users scanned    : {summary['users_scanned']}")
        if args.apply:
            print(f"  Migrated         : {summary['migrated']}")
        else:
            print(f"  Would migrate    : {summary['would_migrate']}")
        print(f"  Skipped          : {summary['skipped']}")
        print(f"  Failed           : {summary['failed']}")
        for err in summary["errors"]:
            print(f"  - {err}")
        if not args.apply:
            print("Dry run complete. Re-run with --apply to write to GridFS (originals are never deleted).")
    finally:
        close_mongo_client()


if __name__ == "__main__":
    main()
