"""Media Blueprint: serve user-uploaded photos from MongoDB GridFS."""

import logging

from flask import Blueprint, Response, render_template, request
from gridfs.errors import NoFile
from pymongo.errors import PyMongoError

from app.utils.security import parse_object_id
from app.utils.uploads import ALLOWED_SERVE_MIME_TYPES, get_gridfs

media_bp = Blueprint("media", __name__)
logger = logging.getLogger("hyperlocal.media")


@media_bp.route("/media/<file_id>")
def serve(file_id):
    oid = parse_object_id(file_id)
    if oid is None:
        return render_template("404.html"), 404

    etag = f'"{file_id}"'
    if request.headers.get("If-None-Match") == etag:
        resp = Response(status=304)
        resp.headers["ETag"] = etag
        resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp

    try:
        fs = get_gridfs()
        grid_out = fs.get(oid)
        data = grid_out.read()
        content_type = (getattr(grid_out, "content_type", None) or "").lower()
    except NoFile:
        return render_template("404.html"), 404
    except PyMongoError as exc:
        logger.error("GridFS read failed (%s)", exc.__class__.__name__)
        return render_template("404.html"), 404

    if content_type not in ALLOWED_SERVE_MIME_TYPES:
        content_type = "application/octet-stream"

    resp = Response(data, status=200, mimetype=content_type)
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    resp.headers["ETag"] = etag
    resp.headers["Content-Length"] = str(len(data))
    return resp
