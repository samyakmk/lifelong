import os

from psycopg import Connection, IsolationLevel
from psycopg.rows import dict_row


class PostgresConnection(Connection):
    # The application's parameterized SQL uses SQLite's qmark placeholders.
    def execute(self, query, params=None):
        return super().execute(query.replace("?", "%s") if params is not None else query, params)

    def executemany(self, query, params):
        with self.cursor() as cursor:
            cursor.executemany(query.replace("?", "%s"), params)


def settings_from_env():
    keys = {"host": "DB_HOST", "dbname": "DB_NAME", "user": "DB_USER", "password": "DB_PASSWORD"}
    missing = [variable for variable in keys.values() if not os.environ.get(variable)]
    if missing:
        raise RuntimeError("Missing PostgreSQL settings: " + ", ".join(missing))
    settings = {key: os.environ[variable] for key, variable in keys.items()}
    settings["port"] = os.environ.get("DB_PORT", "5432")
    return settings


def connect(settings):
    db = PostgresConnection.connect(**settings, autocommit=True, row_factory=dict_row, connect_timeout=5)
    db.isolation_level = IsolationLevel.READ_COMMITTED
    return db
