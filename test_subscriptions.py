from dotenv import load_dotenv
import storage

load_dotenv()

postgres_db = storage.PostgresDatabase.from_env()

test_user_id = "63f83fe7-eed4-46c3-9557-2c963252f92a"

storage.add_postgres_subscription(
    postgres_db,
    test_user_id,
    "Netflix Test",
    15.49,
    "2026-12-20",
    category="subscription"
)

print("Subscription successfully added!")

subscriptions = storage.list_postgres_subscriptions(
    postgres_db,
    test_user_id
)

for subscription in subscriptions:
    print(subscription)