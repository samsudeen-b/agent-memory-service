from contextlib import closing, contextmanager
from hashlib import sha256
from os import fspath
from pathlib import Path
import sqlite3


MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# SQL shipped before the ledger stored checksums, hashed with normalized line endings.
LEGACY_MIGRATION_CHECKSUMS = {
    "0001_initial": "0a20a361d9d3aec6f4fb24b2774d8d70f0f0b63ab0e4d6c213dcd01fdf482e63",
}


def is_postgres(target: str) -> bool:
    return target.startswith(("postgresql://", "postgres://"))


class PostgresConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql: str, params=()):
        # Shared API statements use SQLite-style placeholders. Values stay bound.
        return self.connection.execute(sql.replace("?", "%s"), params)


@contextmanager
def scan(db, sql: str, params=()):
    if isinstance(db, PostgresConnection):
        # A server cursor only transfers a batch at a time. A regular psycopg cursor buffers the result.
        with db.connection.cursor(name="memory_scan") as cursor:
            cursor.itersize = 128
            cursor.execute(sql.replace("?", "%s"), params)
            yield cursor
    else:
        with closing(db.execute(sql, params)) as cursor:
            yield cursor


@contextmanager
def connect(path: str):
    path = fspath(path)
    if is_postgres(path):
        import psycopg
        from psycopg.rows import dict_row

        with psycopg.connect(path, row_factory=dict_row) as db:
            db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            yield PostgresConnection(db)
        return

    db = sqlite3.connect(path, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    try:
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def initialize(path: str, *, with_embeddings: bool = False) -> None:
    path = fspath(path)
    if is_postgres(path):
        migrate_postgres(path, with_embeddings=with_embeddings)
        return

    with connect(path) as db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                api_key_hash TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                scope TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                version INTEGER NOT NULL CHECK (version > 0),
                expires_at INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                UNIQUE (user_id, scope, key)
            );
            CREATE INDEX IF NOT EXISTS memories_user_expiry ON memories(user_id, expires_at);
        """)
        if with_embeddings:
            columns = {row["name"] for row in db.execute("PRAGMA table_info(memories)")}
            for column in ("embedding", "embedding_model", "embedding_revision"):
                if column not in columns:
                    db.execute(f"ALTER TABLE memories ADD COLUMN {column} TEXT")


def migrate_postgres(url: str, *, with_embeddings: bool = False) -> None:
    import psycopg
    from psycopg.rows import dict_row

    files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql"))
    migrations = {path.stem: path.read_text(encoding="utf-8") for path in files}
    if not migrations:
        raise RuntimeError("PostgreSQL migration files are missing")
    checksums = {version: sha256(sql.encode("utf-8")).hexdigest() for version, sql in migrations.items()}

    with psycopg.connect(url, row_factory=dict_row) as db:
        db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        # Serialize startup across processes. PostgreSQL releases the lock at transaction end.
        db.execute("SELECT pg_advisory_xact_lock(721308389509304837)")
        db.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                checksum TEXT NOT NULL
            )
        """)
        ledger = db.execute("SELECT * FROM schema_migrations ORDER BY version")
        legacy = "checksum" not in {column.name for column in ledger.description}
        applied = ledger.fetchall()
        versions = list(migrations)
        if [row["version"] for row in applied] != versions[:len(applied)]:
            raise RuntimeError("PostgreSQL migration history does not match the available migrations")

        for row in applied:
            version = row["version"]
            checksum = LEGACY_MIGRATION_CHECKSUMS.get(version) if legacy else row["checksum"]
            if checksum != checksums[version]:
                raise RuntimeError(f"PostgreSQL migration checksum mismatch: {version}")

        if legacy:
            db.execute("ALTER TABLE schema_migrations ADD COLUMN checksum TEXT")
            for row in applied:
                version = row["version"]
                db.execute("UPDATE schema_migrations SET checksum = %s WHERE version = %s",
                           (checksums[version], version))
            db.execute("ALTER TABLE schema_migrations ALTER COLUMN checksum SET NOT NULL")

        for version in versions[len(applied):]:
            # Leave the optional migration and its successors pending on a lexical-only database.
            if version == "0002_memory_embeddings" and not with_embeddings:
                break
            db.execute(migrations[version])
            db.execute("INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                       (version, checksums[version]))
