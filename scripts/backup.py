"""Create a consistent timestamped backup of the configured SQLite database."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


def database_path() -> Path:
    url = os.environ.get("DATABASE_URL", "sqlite:///paocards.db")
    if not url.startswith("sqlite:///"):
        raise SystemExit("Only sqlite:/// database URLs are supported")
    return Path(url.removeprefix("sqlite:///")).expanduser().resolve()


def main() -> None:
    source_path = database_path()
    if not source_path.exists():
        raise SystemExit(f"Database does not exist: {source_path}")
    destination_dir = Path(os.environ.get("BACKUP_DIR", source_path.parent / ".backups"))
    destination_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%SZ")
    destination_path = destination_dir / f"{source_path.stem}-{stamp}.db"
    with sqlite3.connect(source_path) as source, sqlite3.connect(destination_path) as destination:
        source.backup(destination)
    print(destination_path)


if __name__ == "__main__":
    main()
