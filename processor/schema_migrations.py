"""Versioned, transactional migrations for the output Postgres database."""

import logging
import re
from pathlib import Path

log = logging.getLogger("news-processor")

MIGRATIONS_DIR = Path(__file__).resolve().with_name("migrations")
_MIGRATION_NAME = re.compile(r"^(\d+)_.+\.sql$")

_SCHEMA_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     INTEGER PRIMARY KEY,
    name        VARCHAR(255) NOT NULL,
    applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def _migration_files(directory: Path) -> list[tuple[int, Path]]:
    migrations = []
    for path in directory.glob("*.sql"):
        match = _MIGRATION_NAME.match(path.name)
        if not match:
            raise ValueError(f"Migration filename must start with a numeric version: {path.name}")
        migrations.append((int(match.group(1)), path))
    migrations.sort(key=lambda item: item[0])
    versions = [version for version, _ in migrations]
    if len(versions) != len(set(versions)):
        raise ValueError("Migration versions must be unique")
    return migrations


def apply_migrations(conn, directory: Path = MIGRATIONS_DIR) -> None:
    """Upgrade a fresh or legacy output database, committing each migration."""
    try:
        with conn.cursor() as cur:
            cur.execute(_SCHEMA_MIGRATIONS_DDL)
            cur.execute("SELECT to_regclass('public.processed_articles')")
            if cur.fetchone()[0] is None:
                raise RuntimeError(
                    "Output schema is missing processed_articles; initialize the output volume first."
                )
            cur.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            current_version = cur.fetchone()[0]
            if current_version == 0:
                # Volumes created before schema_migrations used the original schema.
                cur.execute(
                    "INSERT INTO schema_migrations (version, name) "
                    "VALUES (1, 'legacy baseline')"
                )
                current_version = 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    for version, path in _migration_files(directory):
        if version <= current_version:
            continue
        try:
            with conn.cursor() as cur:
                cur.execute(path.read_text())
                cur.execute(
                    "INSERT INTO schema_migrations (version, name) VALUES (%s, %s)",
                    (version, path.name),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        current_version = version
        log.info("Applied output database migration %d (%s)", version, path.name)
