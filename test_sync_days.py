from datetime import date, timedelta
from dotenv import load_dotenv

import storage
import points

load_dotenv()

postgres_db = storage.PostgresDatabase.from_env()

user = "0bfdc694-3ea9-468b-975e-1ec295382380"

today = date.today()

before = points.total_points_postgres(postgres_db, user)

print(f"Starting points: {before}")
print("-" * 40)

for i in range(7):
    sync_date = today - timedelta(days=6 - i)

    awarded = points.record_sync_day_postgres(
        postgres_db,
        user,
        sync_date
    )

    print(f"Day {i + 1}: {sync_date}")
    print(f"Reward awarded: {awarded}")

    print("-" * 40)

after = points.total_points_postgres(postgres_db, user)

print(f"Final points: {after}")
print(f"Points earned: {after - before}")

# Test duplicate synchronization
duplicate = points.record_sync_day_postgres(
    postgres_db,
    user,
    today
)

print(f"Duplicate reward awarded: {duplicate}")