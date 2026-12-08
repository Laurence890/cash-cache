"""Create confirmed Ca$h Cache test accounts in Supabase, without sending a
confirmation email (so the sign-up email limit doesn't apply).

    python create_test_users.py

It asks for a Supabase secret key (Project Settings > API Keys), then for each
account a username, email and password. The key and passwords are typed hidden,
used once, and never saved or printed. Delete test accounts later under
Authentication > Users; their app data goes with them.
"""
import getpass
import os

from dotenv import load_dotenv
from supabase import create_client
from supabase.client import ClientOptions

import storage
from app import EMAIL_PATTERN, USERNAME_PATTERN, validate_registration

load_dotenv()


def ask_account(db):
    while True:
        username = input("  Username: ").strip()
        email = input("  Email: ").strip().lower()
        password = getpass.getpass("  Password (hidden): ")
        confirm = getpass.getpass("  Password again (hidden): ")
        error = validate_registration(username, email, password, confirm)
        if not error and storage.find_postgres_profile(db, username):
            error = "That username is taken."
        if not error:
            return username, email, password
        print(f"  {error} Try again.\n")


def main():
    url = os.environ.get("SUPABASE_URL")
    if not url:
        raise SystemExit("SUPABASE_URL is missing from .env")
    key = getpass.getpass("Supabase secret key, sb_secret_... (hidden): ").strip()
    if not key.startswith("sb_secret_"):
        raise SystemExit("That isn't a secret key (it should start with sb_secret_).")
    admin = create_client(url, key, options=ClientOptions(persist_session=False,
                                                          auto_refresh_token=False)).auth.admin
    db = storage.PostgresDatabase.from_env()

    count = input("How many test accounts? [2]: ").strip() or "2"
    for n in range(1, int(count) + 1):
        print(f"\nAccount {n}")
        username, email, password = ask_account(db)
        try:
            response = admin.create_user({
                "email": email,
                "password": password,
                "email_confirm": True,                 # confirmed now: no email is sent
                "user_metadata": {"username": username},
            })
        except Exception as exc:
            print(f"  Couldn't create {username}: {getattr(exc, 'message', exc)}")
            continue
        print(f"  Created {username} ({response.user.id}). You can log in now.")


if __name__ == "__main__":
    main()
