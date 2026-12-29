"""Application entry point for the modular MongoDB Flask application."""

import sys

from app import create_app
from app.database import close_mongo_client, ensure_indexes, init_mongo, ping_db
from app.extensions import socketio

app = create_app(init_database=False)


if __name__ == "__main__":
    ok, info = ping_db(timeout_ms=10000)
    if not ok:
        print(f"ERROR: Could not connect to MongoDB Atlas: {info}", file=sys.stderr)
        close_mongo_client()
        sys.exit(1)

    db = init_mongo(app)
    ensure_indexes(db)
    print(f"Connected to MongoDB Atlas database: {info}")
    socketio.run(app, debug=app.config["DEBUG"])
