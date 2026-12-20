import os

try:
    import psycopg
except Exception:
    psycopg = None


def get_base_connection():
    if psycopg is None:
        raise RuntimeError("psycopg is not installed")
    url = os.getenv("DATABASE_URL")
    if not url:
        raise RuntimeError("DATABASE_URL environment variable is not set")
    return psycopg.connect(url)


_DDL_ADVISORY_LOCK_KEY = 728411903
