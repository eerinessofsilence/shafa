from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping

from shafa_logic.utils.proxy import PROXY_CONFIG_ENV, PROXY_DB_ENV
from telegram_channels import export_runtime_config

from .models import Account
from .session_store import AccountSessionStore


def project_main_path(project_dir: Path) -> Path:
    return project_dir / "main.py"


def is_runnable_project_dir(project_dir: Path) -> bool:
    return project_dir.is_dir() and project_main_path(project_dir).is_file()


def preferred_project_dir(project_dir: Path) -> Path:
    shafa_logic_dir = project_dir / "shafa_logic"
    if is_runnable_project_dir(shafa_logic_dir):
        return shafa_logic_dir
    return project_dir


def project_root_dir(project_dir: Path) -> Path:
    preferred = preferred_project_dir(project_dir)
    if preferred.name == "shafa_logic":
        return preferred.parent
    return preferred


def python_candidates(project_dir: Path, *, windows: bool | None = None) -> list[Path]:
    preferred = preferred_project_dir(project_dir)
    root = project_root_dir(project_dir)

    if windows is None:
        windows = os.name == "nt"

    if windows:
        relative_candidates = [
            (".venv", "Scripts", "python.exe"),
            ("venv", "Scripts", "python.exe"),
        ]
    else:
        relative_candidates = [
            (".venv", "bin", "python"),
            ("venv", "bin", "python"),
        ]

    bases: list[Path] = [preferred]
    if root != preferred:
        bases.append(root)

    candidates: list[Path] = []
    for base in bases:
        for relative in relative_candidates:
            candidate = base.joinpath(*relative)
            if candidate not in candidates:
                candidates.append(candidate)
    return candidates


def nested_runnable_project_dir(project_dir: Path) -> Path | None:
    if not project_dir.is_dir():
        return None
    candidates = [
        child
        for child in project_dir.iterdir()
        if child.is_dir() and is_runnable_project_dir(child)
    ]
    if len(candidates) == 1:
        return candidates[0]
    return None


def configured_runtime_project_dir() -> Path | None:
    configured = os.getenv("SHAFA_RUNTIME_PROJECT_DIR", "").strip()
    if not configured:
        return None

    project_dir = Path(configured).expanduser()
    preferred = preferred_project_dir(project_dir)
    if is_runnable_project_dir(preferred):
        return preferred

    nested = nested_runnable_project_dir(project_dir)
    if nested is not None:
        return nested

    return None


def default_project_dir(base_dir: Path) -> Path:
    return configured_runtime_project_dir() or base_dir


def resolve_project_dir(project_dir: Path) -> Path:
    preferred = preferred_project_dir(project_dir)
    if is_runnable_project_dir(preferred):
        return preferred

    nested = nested_runnable_project_dir(project_dir)
    if nested is not None:
        return nested

    return configured_runtime_project_dir() or preferred


def read_env_file(path: Path) -> dict[str, str]:
    credentials = {
        "SHAFA_TELEGRAM_API_ID": "",
        "SHAFA_TELEGRAM_API_HASH": "",
    }
    if not path.exists():
        return credentials
    try:
        raw_lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return credentials
    for raw_line in raw_lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key in credentials:
            credentials[key] = value.strip().strip("\"'")
    return credentials


class AccountRuntimeService:
    def __init__(
        self,
        store: AccountSessionStore,
        *,
        proxy_db_path: Path | None = None,
    ) -> None:
        self.store = store
        self.proxy_db_path = proxy_db_path

    @staticmethod
    def root_env_path() -> Path:
        return Path(__file__).resolve().parents[1] / ".env"

    def state_dir(self, account: Account) -> Path:
        return self.store.account_dir(account)

    def account_env(
        self,
        account: Account,
        *,
        app_mode: str | None = None,
        base_env: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        env = dict(base_env) if base_env is not None else os.environ.copy()
        state_dir = self.state_dir(account)
        telegram_credentials = self.store.load_telegram_credentials(account)
        root_credentials = read_env_file(self.root_env_path())
        env.setdefault("PYTHONUNBUFFERED", "1")
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env["SHAFA_ACCOUNT_ID"] = account.id
        env["SHAFA_ACCOUNT_NAME"] = account.name
        env["SHAFA_ACCOUNT_PHONE"] = account.phone_number
        env["SHAFA_TIMER_MINUTES"] = str(account.timer_minutes)
        env["SHAFA_PARENT_MONITOR"] = "1"
        env["SHAFA_ACCOUNT_STATE_DIR"] = str(state_dir)
        env["SHAFA_STORAGE_STATE_PATH"] = str(self.store.auth_file(account))
        env["SHAFA_DB_PATH"] = str(self.store.db_file(account))
        env["SHAFA_SHARED_TELEGRAM_DB_PATH"] = str(self.store.shared_telegram_db_file())
        env["SHAFA_CREATION_PRODUCTS_DB_PATH"] = str(self.store.creation_products_db_file())
        env["SHAFA_MEDIA_DIR_PATH"] = str(self.store.media_dir(account))
        env["SHAFA_TELEGRAM_SESSION_PATH"] = str(self.store.telegram_session_file(account))
        env["SHAFA_TELEGRAM_LOGIN_STATE_PATH"] = str(self.store.telegram_login_state_file(account))
        env["SHAFA_TELEGRAM_CHANNELS_PATH"] = str(self.store.channels_file(account))
        env["SHAFA_TELEGRAM_QUEUE_SEED_MARKER_PATH"] = str(
            self.store.telegram_queue_seed_marker_file(account)
        )
        if self.store.has_pending_telegram_queue_seed(account):
            env["SHAFA_TELEGRAM_QUEUE_SEED_PENDING"] = "1"
        else:
            env.pop("SHAFA_TELEGRAM_QUEUE_SEED_PENDING", None)
        env[PROXY_CONFIG_ENV] = str(self.store.proxy_config_file(account))
        if self.proxy_db_path is not None:
            env[PROXY_DB_ENV] = str(self.proxy_db_path)
        else:
            env.pop(PROXY_DB_ENV, None)
        if account.markup_amount is None:
            env.pop("SHAFA_PRICE_MARKUP", None)
        else:
            env["SHAFA_PRICE_MARKUP"] = str(account.markup_amount)
        api_id = (
            telegram_credentials.get("SHAFA_TELEGRAM_API_ID", "").strip()
            or root_credentials.get("SHAFA_TELEGRAM_API_ID", "").strip()
            or str(env.get("SHAFA_TELEGRAM_API_ID", "")).strip()
        )
        api_hash = (
            telegram_credentials.get("SHAFA_TELEGRAM_API_HASH", "").strip()
            or root_credentials.get("SHAFA_TELEGRAM_API_HASH", "").strip()
            or str(env.get("SHAFA_TELEGRAM_API_HASH", "")).strip()
        )
        if api_id:
            env["SHAFA_TELEGRAM_API_ID"] = api_id
        else:
            env.pop("SHAFA_TELEGRAM_API_ID", None)
        if api_hash:
            env["SHAFA_TELEGRAM_API_HASH"] = api_hash
        else:
            env.pop("SHAFA_TELEGRAM_API_HASH", None)
        if app_mode:
            env["SHAFA_APP_MODE"] = str(app_mode).strip()
        return env

    def account_python(self, account: Account) -> str:
        project_path = resolve_project_dir(Path(account.path).expanduser())
        for candidate in python_candidates(project_path):
            if candidate.exists():
                return str(candidate)
        return str(Path(sys.executable))

    def run_account_command(
        self,
        account: Account,
        args: list[str],
        *,
        app_mode: str | None = None,
        base_env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess:
        project_path = resolve_project_dir(Path(account.path).expanduser())
        if not project_main_path(project_path).is_file():
            return subprocess.CompletedProcess(
                [self.account_python(account), *args],
                1,
                stdout="",
                stderr=f"main.py не найден по пути {project_path}",
            )
        return subprocess.run(
            [self.account_python(account), *args],
            cwd=str(project_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self.account_env(account, app_mode=app_mode, base_env=base_env),
            timeout=120,
        )

    def export_channel_runtime_config(self, account: Account) -> Path:
        return export_runtime_config(
            account_name=account.name,
            account_path=str(resolve_project_dir(Path(account.path).expanduser())),
            links=account.channel_links,
            output_dir=self.state_dir(account),
        )
