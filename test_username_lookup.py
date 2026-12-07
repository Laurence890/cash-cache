from dotenv import load_dotenv
import storage

load_dotenv()

postgres_db = storage.PostgresDatabase.from_env()

username = input("Enter username: ").strip()

user = storage.find_postgres_user_by_username(
    postgres_db,
    username
)

if user:
    print("User found!")
    print("UUID:", user["id"])
    print("Username:", user["username"])
    print("Email:", user["email"])
else:
    print("User not found.")