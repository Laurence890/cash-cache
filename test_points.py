from dotenv import load_dotenv
from datetime import date
from uuid import uuid4

import storage
import points

load_dotenv()

postgres_db = storage.PostgresDatabase.from_env()

# Replace this with your Supabase authentication user UUID.
user = "0bfdc694-3ea9-468b-975e-1ec295382380"

today = date.today()
period = f"test-{uuid4()}"

# Retrieve current points.
before = points.total_points_postgres(postgres_db, user)
print("Points before:", before)

# Award points for paying a bill on time.
awarded = points.award_postgres(
    postgres_db,
    user,
    "bill",
    period,
    today
)

print("Points awarded:", awarded)

# Retrieve updated points.
after = points.total_points_postgres(postgres_db, user)
print("Points after:", after)

# Attempt to award points for the same bill again.
duplicate = points.award_postgres(
    postgres_db,
    user,
    "bill",
    period,
    today
)

print("Duplicate awarded:", duplicate)
print("Current level:", points.level_for(after))