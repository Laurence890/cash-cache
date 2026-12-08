import os
import psycopg
from dotenv import load_dotenv

load_dotenv()

database_url = os.getenv("DATABASE_URL")

try:
    with psycopg.connect(database_url, connect_timeout=10) as conn:
        print("Successfully connected to Supabase!")

        with conn.cursor() as cursor:
            cursor.execute("SELECT version();")
            print("PostgreSQL version:", cursor.fetchone())

            cursor.execute("SELECT COUNT(*) FROM public.subscriptions;")
            print("Total subscriptions:", cursor.fetchone()[0])

except psycopg.Error as e:
    print("Database connection or query failed:")
    print(e)