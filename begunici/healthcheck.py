"""Probe Django through the local listener without credentials or network egress."""
import http.client
import os
import psycopg2
from contextlib import closing


def main():
    with closing(psycopg2.connect(
        dbname=os.environ["DB_NAME"], user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"], host=os.environ["DB_HOST"],
        port=os.environ["DB_PORT"], connect_timeout=2, options="-c statement_timeout=1500",
    )) as db, db.cursor() as cursor:
        cursor.execute("SELECT 1 FROM django_migrations LIMIT 1")
        if cursor.fetchone() != (1,):
            raise SystemExit("Empty migration history")
    host = os.environ.get("ALLOWED_HOSTS", "localhost").split(",")[0].strip()
    path = "/site/" if os.environ.get("APP_MODE") == "public" else "/login/"
    conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=3)
    try:
        conn.request("GET", path, headers={"Host": host, "X-Forwarded-Proto": "https"})
        response = conn.getresponse()
        if response.status != 200:
            raise SystemExit(f"Application probe HTTP {response.status}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
