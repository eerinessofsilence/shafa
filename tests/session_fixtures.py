from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path


def write_valid_telegram_session(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE sessions (dc_id INTEGER, server_address TEXT, port INTEGER, auth_key BLOB, takeout_id INTEGER)"
        )
        connection.execute(
            "INSERT INTO sessions VALUES (2, '149.154.167.50', 443, ?, NULL)",
            (sqlite3.Binary(bytes(range(256))),),
        )


def valid_telegram_session_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "telegram.session"
        write_valid_telegram_session(path)
        return path.read_bytes()
