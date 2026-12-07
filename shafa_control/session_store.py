from __future__ import annotations

import json
import sqlite3
import shutil
import logging
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from .models import Account
from .file_storage import atomic_write_text

LOGGER = logging.getLogger(__name__)

PENDING_TELEGRAM_AUTH_STEPS = {
    "WAIT_PHONE",
    "WAIT_CODE",
    "WAIT_PASSWORD",
}
NEW_ACCOUNT_TELEGRAM_QUEUE_SEED_MARKER = "seed_existing_telegram_products.pending"

TELEGRAM_AUTH_STEP_ALIASES = {
    "": "INIT",
    "IDLE": "INIT",
    "INIT": "INIT",
    "WAIT_PHONE": "WAIT_PHONE",
    "WAIT_PHONE_INPUT": "WAIT_PHONE",
    "PHONE_RECEIVED": "WAIT_PHONE",
    "PHONE_SUBMITTED": "WAIT_PHONE",
    "SENDING_CODE": "WAIT_PHONE",
    "WAIT_CODE": "WAIT_CODE",
    "WAIT_CODE_INPUT": "WAIT_CODE",
    "WAITING_FOR_CODE": "WAIT_CODE",
    "AWAITING_CODE_INPUT": "WAIT_CODE",
    "CODE_RECEIVED": "WAIT_CODE",
    "VERIFYING": "WAIT_CODE",
    "VERIFYING_CODE": "WAIT_CODE",
    "WAIT_PASSWORD": "WAIT_PASSWORD",
    "PASSWORD_REQUIRED": "WAIT_PASSWORD",
    "PASSWORD_REQUESTED": "WAIT_PASSWORD",
    "SUCCESS": "SUCCESS",
    "FAILED": "FAILED",
}
_SQLITE_SESSION_TIMEOUT_SECONDS = 60.0
_SQLITE_LOCK_ERROR_MARKERS = (
    "database is locked",
    "database schema is locked",
    "database table is locked",
    "database is busy",
)


class AccountSessionStore:
    def __init__(
        self,
        base_dir: Path,
        accounts_dir: Path,
        legacy_state_file: Path,
        index_file: Path | None = None,
    ) -> None:
        self.base_dir = base_dir
        self.accounts_dir = accounts_dir
        self.legacy_state_file = legacy_state_file
        self.index_file = index_file or accounts_dir / "index.json"

    def load_accounts(self) -> list[Account]:
        raw_accounts = self._read_payload(self.index_file)
        if raw_accounts is None:
            raw_accounts = self._read_payload(self.legacy_state_file)
        if raw_accounts is None:
            return []

        accounts = [Account.from_json(item) for item in raw_accounts if item.get("path")]
        for account in accounts:
            account.status = "stopped"
            account.process = None
        return accounts

    def save_accounts(self, accounts: Iterable[Account]) -> None:
        payload = [account.to_json() for account in accounts]
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        rendered = json.dumps(payload, ensure_ascii=False, indent=2)
        atomic_write_text(self.index_file, rendered)
        atomic_write_text(self.legacy_state_file, rendered)
        for account in accounts:
            self.write_account_manifest(account)

    def write_account_manifest(self, account: Account) -> Path:
        account_dir = self.account_dir(account)
        manifest_path = account_dir / "account.json"
        manifest = {
            "id": account.id,
            "name": account.name,
            "phone_number": account.phone_number,
            "project_path": account.path,
            "branch": account.branch,
            "browser_session_path": str(self.auth_file(account)),
            "shafa_session_path": str(self.auth_file(account)),
            "browser_session_valid": self.is_valid_shafa_session(account),
            "telegram_session_path": str(self.telegram_session_file(account)),
            "telegram_session_valid": self.is_valid_telegram_session(account),
            "telegram_login_state_path": str(self.telegram_login_state_file(account)),
            "telegram_login_pending": self.has_pending_telegram_code(account),
            "telegram_credentials_path": str(self.telegram_credentials_file(account)),
            "telegram_credentials_configured": self.has_telegram_credentials(account),
            "telegram_channels_path": str(self.channels_file(account)),
            "telegram_queue_seed_marker_path": str(self.telegram_queue_seed_marker_file(account)),
            "telegram_queue_seed_pending": self.has_pending_telegram_queue_seed(account),
            "creation_products_db_path": str(self.creation_products_db_file()),
            "media_dir_path": str(self.media_dir(account)),
            "proxy_id": account.proxy_id,
            "proxy_config_path": str(self.proxy_config_file(account)),
            "proxy_assigned": bool(account.proxy_id),
            "logs_path": str(self.account_log_file(account)),
        }
        atomic_write_text(
            manifest_path,
            json.dumps(manifest, ensure_ascii=False, indent=2),
        )
        return manifest_path

    def account_dir(self, account: Account) -> Path:
        account_dir = self.accounts_dir / account.id
        account_dir.mkdir(parents=True, exist_ok=True)
        return account_dir

    def auth_file(self, account: Account) -> Path:
        return self.account_dir(account) / "auth.json"

    def media_dir(self, account: Account) -> Path:
        return self.account_dir(account) / "media"

    @staticmethod
    def _preferred_project_dir(project_dir: Path) -> Path:
        shafa_logic_dir = project_dir / "shafa_logic"
        if shafa_logic_dir.is_dir() and (shafa_logic_dir / "main.py").is_file():
            return shafa_logic_dir
        return project_dir

    @classmethod
    def _project_root_dir(cls, project_dir: Path) -> Path:
        preferred = cls._preferred_project_dir(project_dir)
        if preferred.name == "shafa_logic":
            return preferred.parent
        return preferred

    def db_file(self, account: Account) -> Path:
        return self.account_dir(account) / "shafa.sqlite3"

    def telegram_session_file(self, account: Account) -> Path:
        return self.account_dir(account) / "telegram.session"

    def telegram_login_state_file(self, account: Account) -> Path:
        return self.account_dir(account) / "telegram_login_state.json"

    def telegram_credentials_file(self, account: Account) -> Path:
        return self.account_dir(account) / ".env"

    def channels_file(self, account: Account) -> Path:
        return self.account_dir(account) / "shafa_telegram_channels.json"

    def channel_templates_file(self, account: Account) -> Path:
        return self.account_dir(account) / "channel_templates.json"

    def proxy_config_file(self, account: Account) -> Path:
        return self.account_dir(account) / "proxy.json"

    def telegram_queue_seed_marker_file(self, account: Account) -> Path:
        return self.account_dir(account) / NEW_ACCOUNT_TELEGRAM_QUEUE_SEED_MARKER

    def mark_pending_telegram_queue_seed(self, account: Account) -> Path:
        path = self.telegram_queue_seed_marker_file(account)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)
        self.write_account_manifest(account)
        return path

    def clear_pending_telegram_queue_seed(self, account: Account) -> None:
        self.telegram_queue_seed_marker_file(account).unlink(missing_ok=True)
        self.write_account_manifest(account)

    def has_pending_telegram_queue_seed(self, account: Account) -> bool:
        return self.telegram_queue_seed_marker_file(account).exists()

    def shared_telegram_dir(self) -> Path:
        path = self.base_dir / "telegram_shared"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def shared_telegram_db_file(self) -> Path:
        return self.shared_telegram_dir() / "telegram_feed.sqlite3"

    def creation_products_db_file(self) -> Path:
        return self.shared_telegram_dir() / "creation_products.sqlite3"

    def shared_telegram_channels_file(self) -> Path:
        return self.shared_telegram_dir() / "shafa_telegram_channels.json"

    def logs_dir(self, account: Account) -> Path:
        path = self.account_dir(account) / "logs"
        path.mkdir(parents=True, exist_ok=True)
        return path

    def account_log_file(self, account: Account) -> Path:
        return self.logs_dir(account) / "app.log"

    def has_pending_telegram_code(self, account: Account) -> bool:
        path = self.telegram_login_state_file(account)
        if not path.exists():
            return False
        if self.is_valid_telegram_session(account):
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        step = TELEGRAM_AUTH_STEP_ALIASES.get(
            str(payload.get("current_auth_step") or "").strip().upper(),
            "INIT",
        )
        return step in PENDING_TELEGRAM_AUTH_STEPS

    def is_valid_shafa_session(self, account: Account) -> bool:
        path = self.auth_file(account)
        if not path.exists():
            return False
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return False
        cookies = payload.get("cookies")
        if not isinstance(cookies, list) or not cookies:
            return False
        return self._has_valid_shafa_cookies(cookies)

    def is_valid_telegram_session(self, account: Account) -> bool:
        path = self.telegram_session_file(account)
        return self.is_valid_telegram_session_path(path)

    @staticmethod
    def is_valid_telegram_session_path(path: Path) -> bool:
        if not path.exists() or not path.is_file():
            return False
        try:
            if path.stat().st_size <= 0:
                return False
            with path.open("rb") as handle:
                if handle.read(16) != b"SQLite format 3\x00":
                    return False
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
                rows = conn.execute("SELECT dc_id, auth_key FROM sessions").fetchall()
                return any(dc_id and isinstance(key, bytes) and len(key) == 256 for dc_id, key in rows)
        except (OSError, sqlite3.Error):
            return False

    def delete_telegram_session(self, account: Account) -> None:
        session_file = self.telegram_session_file(account)
        session_file.unlink(missing_ok=True)
        Path(f"{session_file}-journal").unlink(missing_ok=True)
        self.telegram_login_state_file(account).unlink(missing_ok=True)
        self.write_account_manifest(account)

    def load_telegram_credentials(self, account: Account) -> dict[str, str]:
        path = self.telegram_credentials_file(account)
        if not path.exists():
            return {
                "SHAFA_TELEGRAM_API_ID": "",
                "SHAFA_TELEGRAM_API_HASH": "",
            }
        credentials = {
            "SHAFA_TELEGRAM_API_ID": "",
            "SHAFA_TELEGRAM_API_HASH": "",
        }
        try:
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                if key not in credentials:
                    continue
                credentials[key] = value.strip().strip('"').strip("'")
        except OSError:
            return {
                "SHAFA_TELEGRAM_API_ID": "",
                "SHAFA_TELEGRAM_API_HASH": "",
            }
        return credentials

    def save_telegram_credentials(self, account: Account, api_id: str, api_hash: str) -> Path:
        clean_api_id = str(api_id or "").strip()
        clean_api_hash = str(api_hash or "").strip()
        if not clean_api_id or not clean_api_hash:
            raise RuntimeError("Нужны Telegram API ID и API hash.")
        path = self.telegram_credentials_file(account)
        path.parent.mkdir(parents=True, exist_ok=True)
        rendered = (
            f"SHAFA_TELEGRAM_API_ID={clean_api_id}\n"
            f"SHAFA_TELEGRAM_API_HASH={clean_api_hash}\n"
        )
        atomic_write_text(path, rendered)
        self.write_account_manifest(account)
        return path

    def delete_telegram_credentials(self, account: Account) -> None:
        self.telegram_credentials_file(account).unlink(missing_ok=True)
        self.write_account_manifest(account)

    def has_telegram_credentials(self, account: Account) -> bool:
        credentials = self.load_telegram_credentials(account)
        return bool(
            credentials["SHAFA_TELEGRAM_API_ID"].strip()
            and credentials["SHAFA_TELEGRAM_API_HASH"].strip()
        )

    def delete_shafa_session(self, account: Account) -> None:
        self.auth_file(account).unlink(missing_ok=True)
        self._clear_shafa_db_cookies(account)
        self.write_account_manifest(account)

    def delete_account_data(self, account: Account) -> None:
        account_dir = self.accounts_dir / account.id
        if account_dir.exists():
            for child in sorted(account_dir.rglob("*"), reverse=True):
                if child.is_file() or child.is_symlink():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    child.rmdir()
            account_dir.rmdir()

    def copy_telegram_session(self, source: Account, target: Account) -> None:
        source_file = self.telegram_session_file(source)
        if not self.is_valid_telegram_session(source):
            raise RuntimeError("Сессия Telegram исходного аккаунта недействительна.")
        target_file = self.telegram_session_file(target)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        self._replace_telegram_session(source_file, target_file)
        if self.has_telegram_credentials(source):
            shutil.copy2(self.telegram_credentials_file(source), self.telegram_credentials_file(target))
        self.write_account_manifest(target)

    def copy_shafa_session(self, source: Account, target: Account) -> None:
        if not self.is_valid_shafa_session(source):
            raise RuntimeError("Сессия Shafa исходного аккаунта недействительна.")
        target_file = self.auth_file(target)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.auth_file(source), target_file)
        self.write_account_manifest(target)

    def import_telegram_session(self, account: Account, source_path: Path) -> None:
        if not self.is_valid_telegram_session_path(source_path):
            raise RuntimeError("Импортированный файл сессии Telegram недействителен.")
        target_file = self.telegram_session_file(account)
        target_file.parent.mkdir(parents=True, exist_ok=True)
        self._replace_telegram_session(source_path, target_file)
        self.write_account_manifest(account)

    @classmethod
    def _replace_telegram_session(cls, source: Path, target: Path) -> None:
        # A SQLite backup includes committed WAL data without copying a live journal.
        with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".session", delete=False) as handle:
            temporary_path = Path(handle.name)
        try:
            with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src:
                with closing(sqlite3.connect(temporary_path)) as dest:
                    src.backup(dest)
            if not cls.is_valid_telegram_session_path(temporary_path):
                raise RuntimeError("Импортированная сессия Telegram не прошла проверку.")
            temporary_path.replace(target)
        finally:
            temporary_path.unlink(missing_ok=True)

    def export_telegram_session(self, account: Account, target_path: Path) -> None:
        if not self.is_valid_telegram_session(account):
            raise RuntimeError("Сессия Telegram отсутствует или недействительна.")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(self.telegram_session_file(account), target_path)

    @staticmethod
    def _read_payload(path: Path) -> list[dict] | None:
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(raw, list):
            return None
        return raw

    @staticmethod
    def _has_valid_shafa_cookies(cookies: list[dict]) -> bool:
        has_csrftoken = False
        has_shafa_cookie = False
        for cookie in cookies:
            if not isinstance(cookie, dict):
                continue
            domain = AccountSessionStore._normalize_cookie_domain(cookie.get("domain", ""))
            name = str(cookie.get("name") or "").strip()
            if not name:
                continue
            if AccountSessionStore._is_allowed_shafa_domain(domain):
                has_shafa_cookie = True
                if name in {"csrftoken", "shafa_csrftoken"}:
                    value = cookie.get("value")
                    if isinstance(value, str) and value.strip():
                        has_csrftoken = True
        return has_shafa_cookie and has_csrftoken

    @staticmethod
    def _normalize_cookie_domain(domain: str) -> str:
        raw = str(domain or "").strip()
        if "://" in raw:
            parsed = urlparse(raw)
            raw = parsed.hostname or raw
        return raw.lstrip(".").lower()

    @staticmethod
    def _is_allowed_shafa_domain(domain: str) -> bool:
        return domain == "shafa.ua" or domain.endswith(".shafa.ua")

    @staticmethod
    def _is_transient_sqlite_lock_error(exc: sqlite3.Error) -> bool:
        message = " ".join(str(exc).split()).lower()
        return any(marker in message for marker in _SQLITE_LOCK_ERROR_MARKERS)

    def _clear_shafa_db_cookies(self, account: Account) -> None:
        path = self.db_file(account)
        if not path.exists():
            return
        try:
            with closing(sqlite3.connect(path, timeout=_SQLITE_SESSION_TIMEOUT_SECONDS)) as conn, conn:
                conn.execute(
                    f"PRAGMA busy_timeout = {int(_SQLITE_SESSION_TIMEOUT_SECONDS * 1000)}"
                )
                cookies_table_exists = conn.execute(
                    """
                    SELECT 1
                    FROM sqlite_master
                    WHERE type = 'table' AND name = 'cookies'
                    """
                ).fetchone()
                if cookies_table_exists is None:
                    return
                conn.execute("DELETE FROM cookies")
        except sqlite3.Error as exc:
            if self._is_transient_sqlite_lock_error(exc):
                return
            LOGGER.warning("Could not clear cookies in %s; account database was preserved: %s", path, exc)
            raise RuntimeError("Не удалось очистить cookies; база аккаунта сохранена.") from exc
