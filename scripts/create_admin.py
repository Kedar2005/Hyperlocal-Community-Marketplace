"""Explicit, one-time operator CLI tool to promote an existing user to admin.

Security rules:
- Never hardcodes credentials or passwords.
- Never auto-promotes the first registered user.
- Requires the user to already exist (registered via normal flow with hashed password).
- Requires explicit --confirm flag to prevent accidental promotions.

Usage:
    .\\venv\\Scripts\\python.exe scripts\\create_admin.py --email admin@example.com --confirm
"""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.constants import COL_USERS  # noqa: E402
from app.database import close_mongo_client, get_db, ping_db  # noqa: E402
from app.services.audit_service import log_admin_action  # noqa: E402
from app.utils.security import utc_now  # noqa: E402


def main():
    parser = argparse.ArgumentParser(
        description="Promote an existing Hyperlocal Marketplace user to administrator."
    )
    parser.add_argument("--email", required=True, help="Email of the existing user account")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Explicitly confirm granting administrator privileges",
    )
    args = parser.parse_args()

    if not args.confirm:
        print(
            "Aborted: pass --confirm to explicitly promote this user to admin.",
            file=sys.stderr,
        )
        sys.exit(1)

    ok, info = ping_db(timeout_ms=10000)
    if not ok:
        print(f"ERROR: Could not connect to MongoDB Atlas: {info}", file=sys.stderr)
        close_mongo_client()
        sys.exit(1)

    try:
        db = get_db()
        email = args.email.strip().lower()
        user = db[COL_USERS].find_one({"email": email}, {"full_name": 1, "role": 1, "is_active": 1})
        if not user:
            print("ERROR: No registered user found with that email address.", file=sys.stderr)
            sys.exit(1)

        if user.get("role") == "admin":
            print(f"User '{user.get('full_name')}' is already an administrator.")
            return

        if not user.get("is_active", True):
            print("ERROR: Cannot promote a suspended account.", file=sys.stderr)
            sys.exit(1)

        db[COL_USERS].update_one(
            {"_id": user["_id"]},
            {"$set": {"role": "admin", "updated_at": utc_now()}},
        )
        log_admin_action(
            admin_id=user["_id"],
            action="admin_bootstrap_promoted",
            target_type="user",
            target_id=user["_id"],
            reason="Explicit CLI operator bootstrap",
            db=db,
        )
        print(f"SUCCESS: Promoted '{user.get('full_name')}' to administrator.")
    finally:
        close_mongo_client()


if __name__ == "__main__":
    main()
