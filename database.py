"""SQLite connection, migrations, and transaction helpers for PAO Cards."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from flask import current_app, g


SCHEMA_VERSION = 6
SUITS = ("Clubs", "Diamonds", "Hearts", "Spades")
RANKS = (
    ("Ace", "A"),
    ("2", "2"),
    ("3", "3"),
    ("4", "4"),
    ("5", "5"),
    ("6", "6"),
    ("7", "7"),
    ("8", "8"),
    ("9", "9"),
    ("10", "10"),
    ("Jack", "J"),
    ("Queen", "Q"),
    ("King", "K"),
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def resolve_database_path(database_url: str) -> Path:
    """Resolve the supported sqlite URL without silently accepting another backend."""
    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise RuntimeError("PAO Cards currently requires a sqlite:/// DATABASE_URL")
    return Path(database_url.removeprefix(prefix)).expanduser().resolve()


def get_db() -> sqlite3.Connection:
    if "database" not in g:
        connection = sqlite3.connect(
            current_app.config["DATABASE_PATH"], timeout=5, detect_types=sqlite3.PARSE_DECLTYPES
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        g.database = connection
    return g.database


def close_db(_error=None) -> None:
    connection = g.pop("database", None)
    if connection is not None:
        connection.close()


def query_all(sql: str, parameters=()) -> list[dict]:
    rows = get_db().execute(sql, parameters).fetchall()
    return [dict(row) for row in rows]


def query_one(sql: str, parameters=()) -> dict | None:
    row = get_db().execute(sql, parameters).fetchone()
    return dict(row) if row else None


def execute(sql: str, parameters=()) -> int:
    connection = get_db()
    cursor = connection.execute(sql, parameters)
    connection.commit()
    return cursor.lastrowid


@contextmanager
def transaction():
    connection = get_db()
    try:
        connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise


def _column_names(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _add_column(connection: sqlite3.Connection, table: str, definition: str) -> None:
    name = definition.split()[0]
    if name not in _column_names(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def _backup_before_migration(
    path: Path, current_version: int, source: sqlite3.Connection
) -> Path | None:
    if not path.exists() or path.stat().st_size == 0 or current_version >= SCHEMA_VERSION:
        return None
    backup_dir = path.parent / ".backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    destination = backup_dir / f"{path.stem}-before-v{SCHEMA_VERSION}-{timestamp}.db"
    with sqlite3.connect(destination) as backup:
        source.backup(backup)
    return destination


def initialize_database(path: Path) -> Path | None:
    """Create or safely migrate a PAO database, returning a backup path if made."""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        current_version = connection.execute("PRAGMA user_version").fetchone()[0]
        backup_path = _backup_before_migration(path, current_version, connection)

        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                recovery_hash TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                password_changed_at TEXT,
                auth_version INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS standard_cards (
                std_card_id INTEGER PRIMARY KEY,
                img_path TEXT NOT NULL,
                suit TEXT NOT NULL,
                rank TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS custom_cards (
                cust_card_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                std_card_id INTEGER NOT NULL,
                person TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL DEFAULT '',
                obj TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY (std_card_id) REFERENCES standard_cards(std_card_id)
            );

            CREATE TABLE IF NOT EXISTS practice_stats (
                user_id INTEGER NOT NULL,
                std_card_id INTEGER NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                remembered INTEGER NOT NULL DEFAULT 0,
                missed INTEGER NOT NULL DEFAULT 0,
                total_response_ms INTEGER NOT NULL DEFAULT 0,
                last_practiced_at TEXT,
                PRIMARY KEY (user_id, std_card_id),
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE,
                FOREIGN KEY (std_card_id) REFERENCES standard_cards(std_card_id)
            );

            CREATE TABLE IF NOT EXISTS practice_sessions (
                practice_session_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL UNIQUE,
                card_ids TEXT NOT NULL,
                position INTEGER NOT NULL DEFAULT 1,
                order_mode TEXT NOT NULL,
                direction TEXT NOT NULL,
                suit_filter TEXT NOT NULL,
                rank_filter TEXT NOT NULL DEFAULT 'All',
                timed INTEGER NOT NULL DEFAULT 0,
                remembered INTEGER NOT NULL DEFAULT 0,
                missed INTEGER NOT NULL DEFAULT 0,
                rated_positions TEXT NOT NULL DEFAULT '[]',
                started_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS rate_limits (
                bucket TEXT PRIMARY KEY,
                window_started INTEGER NOT NULL,
                hits INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS deck_challenges (
                challenge_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                deck_order TEXT NOT NULL,
                recall_order TEXT NOT NULL DEFAULT '[]',
                phase TEXT NOT NULL DEFAULT 'memorize',
                memorize_started_at TEXT NOT NULL,
                memorize_ms INTEGER,
                recall_started_at TEXT,
                recall_ms INTEGER,
                correct_count INTEGER,
                completed_at TEXT,
                FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
            );
            """
        )

        # Bring databases created by the original project forward without losing data.
        _add_column(connection, "users", "recovery_hash TEXT")
        _add_column(connection, "users", "created_at TEXT")
        _add_column(connection, "users", "password_changed_at TEXT")
        _add_column(connection, "users", "auth_version INTEGER NOT NULL DEFAULT 1")
        _add_column(connection, "custom_cards", "updated_at TEXT")
        _add_column(
            connection, "practice_sessions", "rank_filter TEXT NOT NULL DEFAULT 'All'"
        )

        card_id = 1
        for suit in SUITS:
            suit_code = suit[0]
            for rank, rank_code in RANKS:
                connection.execute(
                    """
                    INSERT OR IGNORE INTO standard_cards (std_card_id, img_path, suit, rank)
                    VALUES (?, ?, ?, ?)
                    """,
                    (card_id, f"{rank_code}{suit_code}.png", suit, rank),
                )
                card_id += 1

        # An old database could contain duplicate rows because it had no uniqueness rule.
        # Keep the newest row for each user/card before enforcing the invariant.
        connection.execute(
            """
            DELETE FROM custom_cards
            WHERE cust_card_id NOT IN (
                SELECT MAX(cust_card_id)
                FROM custom_cards
                GROUP BY user_id, std_card_id
            )
            """
        )
        connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS custom_cards_user_card_unique
            ON custom_cards(user_id, std_card_id)
            """
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS practice_stats_user_missed ON practice_stats(user_id, missed)"
        )
        connection.execute(
            """
            CREATE INDEX IF NOT EXISTS deck_challenges_user_completed
            ON deck_challenges(user_id, completed_at)
            """
        )
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        connection.commit()
        connection.execute("PRAGMA journal_mode = WAL")
        return backup_path
    finally:
        connection.close()


def save_practice_session(
    user_id: int,
    session_id: str,
    card_ids: list[int],
    order_mode: str,
    direction: str,
    suit_filter: str,
    rank_filter: str,
    timed: bool,
) -> None:
    now = utc_now()
    with transaction() as connection:
        connection.execute("DELETE FROM practice_sessions WHERE user_id = ?", (user_id,))
        connection.execute(
            """
            INSERT INTO practice_sessions (
                practice_session_id, user_id, card_ids, position, order_mode,
                direction, suit_filter, rank_filter, timed, started_at, updated_at
            ) VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id,
                user_id,
                json.dumps(card_ids),
                order_mode,
                direction,
                suit_filter,
                rank_filter,
                int(timed),
                now,
                now,
            ),
        )


def init_app(app) -> None:
    app.teardown_appcontext(close_db)
    backup_path = initialize_database(Path(app.config["DATABASE_PATH"]))
    if backup_path:
        app.logger.warning("Database backup created before migration: %s", backup_path)
