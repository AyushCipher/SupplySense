"""Admin CLI.   python -m supplysense.admin create-user alice --role admin
Uses DATABASE_URL (or .env). Prompts for the password."""
from __future__ import annotations

import argparse
import getpass

from .auth import USERNAME_RE, hash_password
from .settings import load_env
from .store import make_store


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("username")
    c.add_argument("--role", choices=["planner", "admin"], default="planner")
    sub.add_parser("list-users")
    args = ap.parse_args()
    load_env()
    store = make_store()
    if args.cmd == "create-user":
        if not USERNAME_RE.match(args.username):
            raise SystemExit("username: 3-32 letters, digits, . _ -")
        pw = getpass.getpass("password (8+ chars): ")
        if len(pw) < 8:
            raise SystemExit("password too short")
        store.create_user(args.username, hash_password(pw), args.role)
        print(f"created {args.username} ({args.role}) in {store.kind} store")
    else:
        for u in store.list_users():
            print(u["username"], u["role"])


if __name__ == "__main__":
    main()
