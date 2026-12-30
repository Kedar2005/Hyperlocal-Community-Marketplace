"""Tests for MongoDB GridFS photo storage, /media/<id> route, and migration script."""

import io
import os
import sys
from unittest.mock import patch

from bson import ObjectId
from gridfs.errors import NoFile
from PIL import Image
from werkzeug.datastructures import FileStorage

from app import create_app
from app.config import TestConfig
from app.constants import COL_PRODUCTS, COL_USERS
from app.utils.uploads import (
    delete_image_file,
    extract_gridfs_id,
    is_gridfs_ref,
    save_image_upload,
)

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from scripts.migrate_photos_to_gridfs import migrate_photos  # noqa: E402


class _FakeGridOut:
    def __init__(self, data, content_type, filename, metadata=None):
        self._data = data
        self.content_type = content_type
        self.filename = filename
        self.metadata = metadata or {}

    def read(self):
        return self._data


class _FakeGridFS:
    def __init__(self):
        self.files = {}

    def put(self, data, filename="", content_type="", metadata=None):
        oid = ObjectId()
        self.files[oid] = _FakeGridOut(bytes(data), content_type, filename, metadata)
        return oid

    def get(self, oid):
        if oid not in self.files:
            raise NoFile()
        return self.files[oid]

    def delete(self, oid):
        self.files.pop(oid, None)


class _SimpleCol:
    def __init__(self):
        self.docs = []

    def find(self, query=None):
        return list(self.docs)

    def update_one(self, query, update):
        for d in self.docs:
            if d["_id"] == query.get("_id"):
                if "$set" in update:
                    d.update(update["$set"])
                return


class _SimpleDB:
    def __init__(self):
        self.cols = {COL_PRODUCTS: _SimpleCol(), COL_USERS: _SimpleCol()}

    def __getitem__(self, name):
        return self.cols[name]


def _make_img(fmt="PNG", color=(20, 120, 80), size=(64, 64)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format=fmt)
    buf.seek(0)
    return buf


def _make_app():
    fs = _FakeGridFS()
    app = create_app(TestConfig, init_database=False)
    app.extensions["gridfs"] = fs
    return app, fs


def test_gridfs_ref_helpers():
    oid = ObjectId()
    ref = f"gridfs:{oid}"
    assert is_gridfs_ref(ref) is True
    assert extract_gridfs_id(ref) == oid
    assert is_gridfs_ref("legacy.jpg") is False
    assert extract_gridfs_id("gridfs:not-an-id") is None


def test_save_serve_etag_and_delete_gridfs_photo():
    app, fs = _make_app()
    client = app.test_client()

    with app.app_context():
        ref, err = save_image_upload(
            FileStorage(stream=_make_img("WEBP"), filename="item.webp", content_type="image/webp")
        )
        assert err is None and is_gridfs_ref(ref)
        fid = str(extract_gridfs_id(ref))
        assert len(fs.files) == 1

    # Serve with exact content type & immutable cache headers
    r = client.get(f"/media/{fid}")
    assert r.status_code == 200
    assert r.mimetype == "image/webp"
    assert "immutable" in r.headers.get("Cache-Control", "")
    assert r.headers.get("ETag") == f'"{fid}"'
    assert r.headers.get("X-Content-Type-Options") == "nosniff"

    # Conditional ETag returns 304
    r304 = client.get(f"/media/{fid}", headers={"If-None-Match": f'"{fid}"'})
    assert r304.status_code == 304

    # Invalid & missing IDs return 404
    assert client.get("/media/not-a-valid-id").status_code == 404
    assert client.get(f"/media/{ObjectId()}").status_code == 404

    # Deleting removes GridFS entry
    with app.app_context():
        delete_image_file(ref)
        assert len(fs.files) == 0
    assert client.get(f"/media/{fid}").status_code == 404


def test_media_url_filter_resolves_gridfs_and_legacy():
    app, _ = _make_app()
    fn = app.jinja_env.filters["media_url"]
    oid = ObjectId()
    with app.test_request_context("/"):
        assert fn(f"gridfs:{oid}") == f"/media/{oid}"
        assert fn("abc.jpg") == "/static/uploads/abc.jpg"
        assert fn("default.jpg") == ""
        assert fn("gridfs:bad") == ""


def test_migration_script_dry_run_and_apply_preserves_originals(tmp_path):
    db = _SimpleDB()
    fs = _FakeGridFS()

    local_file = tmp_path / "legacy_lamp.png"
    local_file.write_bytes(_make_img("PNG").getvalue())
    cloud_url = "https://res.cloudinary.com/demo/image/upload/v1/old/chair.jpg"
    existing_ref = f"gridfs:{ObjectId()}"

    p1 = {"_id": ObjectId(), "images": ["legacy_lamp.png", "default.jpg", existing_ref]}
    u1 = {"_id": ObjectId(), "avatar": cloud_url}
    db[COL_PRODUCTS].docs.append(p1)
    db[COL_USERS].docs.append(u1)

    fake_dl = lambda url: _make_img("JPEG").getvalue()

    # Dry run: no GridFS writes, no doc mutations, originals untouched
    dry = migrate_photos(db, fs, str(tmp_path), apply=False, downloader=fake_dl)
    assert dry["mode"] == "dry_run"
    assert dry["would_migrate"] == 2
    assert dry["skipped"] == 2
    assert dry["failed"] == 0
    assert len(fs.files) == 0
    assert p1["images"][0] == "legacy_lamp.png"
    assert u1["avatar"] == cloud_url

    # Apply: migrates both, preserves local original file
    applied = migrate_photos(db, fs, str(tmp_path), apply=True, downloader=fake_dl)
    assert applied["migrated"] == 2
    assert applied["skipped"] == 2
    assert applied["failed"] == 0
    assert len(fs.files) == 2
    assert is_gridfs_ref(p1["images"][0])
    assert p1["images"][1] == "default.jpg"
    assert p1["images"][2] == existing_ref
    assert is_gridfs_ref(u1["avatar"])
    assert local_file.is_file()  # original NOT deleted

    # Re-run is idempotent (nothing left to migrate)
    again = migrate_photos(db, fs, str(tmp_path), apply=True, downloader=fake_dl)
    assert again["migrated"] == 0
    assert len(fs.files) == 2


def test_replace_and_delete_product_photo_via_routes():
    app, fs = _make_app()
    with app.app_context(), patch("app.utils.uploads.get_gridfs", return_value=fs):
        ref1, err1 = save_image_upload(
            FileStorage(stream=_make_img("PNG"), filename="one.png", content_type="image/png")
        )
        assert err1 is None and len(fs.files) == 1
        ref2, err2 = save_image_upload(
            FileStorage(stream=_make_img("JPEG"), filename="two.jpg", content_type="image/jpeg")
        )
        assert err2 is None and len(fs.files) == 2
        delete_image_file(ref1)
        assert len(fs.files) == 1
        assert extract_gridfs_id(ref1) not in fs.files
        assert extract_gridfs_id(ref2) in fs.files
