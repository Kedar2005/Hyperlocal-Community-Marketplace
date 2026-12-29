"""Idempotent CLI script to create all MongoDB Atlas collections and indexes.

Usage:
    python scripts/create_indexes.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import close_mongo_client, ensure_indexes, ping_db  # noqa: E402


def main():
    ok, info = ping_db(timeout_ms=10000)
    if not ok:
        print(f"ERROR: Could not connect to MongoDB Atlas: {info}", file=sys.stderr)
        close_mongo_client()
        sys.exit(1)

    try:
        results = ensure_indexes()
        print(f"Indexes ensured successfully on database '{info}':")
        for col, names in results.items():
            print(f"  - {col}: {len(names)} indexes ({', '.join(names)})")
    finally:
        close_mongo_client()


if __name__ == "__main__":
    main()
