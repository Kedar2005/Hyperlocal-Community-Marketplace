"""Tests for Cloudinary production upload storage & local dev/test fallback."""

import io
from unittest.mock import MagicMock, patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from app import create_app
from app.config import Config
from app.utils.uploads import (
    delete_image_file,
    extract_cloudinary_public_id,
    is_cloudinary_url,
    save_image_upload,
)


def _make_png_storage(filename="photo.png"):
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), (20, 120, 80)).save(buf, format="PNG")
    buf.seek(0)
    return FileStorage(stream=buf, filename=filename, content_type="image/png")


def _prod_app():
    class _ProdCfg(Config):
        ENV = "production"
        TESTING = False
        SECRET_KEY = "p" * 40
        RATELIMIT_ENABLED = False
        CLOUDINARY_CLOUD_NAME = "demo-cloud"
        CLOUDINARY_API_KEY = "demo-key"
        CLOUDINARY_API_SECRET = "demo-secret"
        CLOUDINARY_FOLDER = "hyperlocal_marketplace"

    return create_app(_ProdCfg, init_database=False)


def test_cloudinary_url_helpers():
    url = "https://res.cloudinary.com/demo-cloud/image/upload/v1700000000/hyperlocal_marketplace/abc123.png"
    assert is_cloudinary_url(url) is True
    assert extract_cloudinary_public_id(url) == "hyperlocal_marketplace/abc123"
    assert is_cloudinary_url("https://evil.example.com/image/upload/x.png") is False
    assert is_cloudinary_url("local_file.png") is False
    assert extract_cloudinary_public_id("local_file.png") is None


def test_save_and_delete_use_cloudinary_in_production(tmp_path):
    app = _prod_app()
    fake_url = "https://res.cloudinary.com/demo-cloud/image/upload/v1700/hyperlocal_marketplace/tok99.png"
    mock_cloudinary = MagicMock()
    mock_uploader = MagicMock()
    mock_uploader.upload.return_value = {"secure_url": fake_url}
    mock_cloudinary.uploader = mock_uploader

    with app.app_context(), patch.dict(
        "sys.modules", {"cloudinary": mock_cloudinary, "cloudinary.uploader": mock_uploader}
    ):
        saved, err = save_image_upload(_make_png_storage(), str(tmp_path))
        assert err is None
        assert saved == fake_url
        assert list(tmp_path.iterdir()) == []
        mock_uploader.upload.assert_called_once()

        delete_image_file(saved, str(tmp_path))
        mock_uploader.destroy.assert_called_once_with(
            "hyperlocal_marketplace/tok99", resource_type="image", invalidate=True
        )


def test_media_url_filter_supports_local_and_cloudinary():
    app = _prod_app()
    fn = app.jinja_env.filters["media_url"]
    cloud_url = "https://res.cloudinary.com/demo-cloud/image/upload/v1/hyperlocal_marketplace/a.jpg"
    with app.test_request_context("/"):
        assert fn(cloud_url) == cloud_url
        assert fn("abc.jpg") == "/static/uploads/abc.jpg"
        assert fn("default.jpg") == ""
        assert fn("https://tracker.example.com/x.png").startswith("/static/uploads/")
