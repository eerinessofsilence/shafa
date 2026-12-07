from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import shutil
import signal
import subprocess
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Callable
from uuid import uuid4

from shafa_control import (
    Account,
    AccountRuntimeService,
    AccountSessionStore,
    LogRecord,
    LogStore,
    default_project_dir,
    is_runnable_project_dir,
    nested_runnable_project_dir,
    preferred_project_dir,
    project_main_path,
    resolve_project_dir,
)
from telegram_accounts_api.models.account import AccountCreate, AccountRead, AccountUpdate
from telegram_accounts_api.services.proxy_service import ProxyService
from telegram_accounts_api.utils.account_logging import (
    get_account_log_store,
    is_ignorable_log_message,
    normalize_log_message,
    log,
)
from telegram_accounts_api.utils.exceptions import BadRequestError, NotFoundError, StorageError
from telegram_accounts_api.utils.storage import JsonListStorage, read_json_list_file

LOGGER = logging.getLogger(__name__)
LEGACY_DEFAULT_PROJECT_PATH = "/Users/eeri/coding/python/projects/scripts/shafa"

ACCOUNT_KNOWN_FIELDS = {
    "id",
    "name",
    "phone",
    "phone_number",
    "path",
    "branch",
    "timer_minutes",
    "markup_amount",
    "channel_links",
    "proxy_id",
    "status",
    "last_run",
    "errors",
    "created_at",
    "updated_at",
}


@dataclass
class ManagedAccountProcess:
    account_id: str
    process: subprocess.Popen[str]
    watcher: threading.Thread


class AccountService:
    def __init__(
        self,
        storage: JsonListStorage,
        accounts_dir: Path,
        channel_template_service=None,
        session_store: AccountSessionStore | None = None,
        proxy_service: ProxyService | None = None,
    ) -> None:
        self.storage = storage
        self.accounts_dir = accounts_dir
        self.channel_template_service = channel_template_service
        self.session_store = session_store or AccountSessionStore(
            base_dir=accounts_dir.parent,
            accounts_dir=accounts_dir,
            legacy_state_file=storage.path,
        )
        self.proxy_service = proxy_service
        self.runtime = AccountRuntimeService(
            self.session_store,
            proxy_db_path=self.proxy_service.db_path if self.proxy_service else None,
        )
        self.log_store = LogStore(self.session_store.base_dir / "runtime" / "logs")
        self._records_lock = threading.RLock()
        self._process_lock = threading.RLock()
        self._processes: dict[str, ManagedAccountProcess] = {}
        self._expected_stops: set[str] = set()
        self._operation_locks: dict[str, asyncio.Lock] = {}
        self._shutting_down = False
        self._shutdown_registered = False

    async def list_accounts(self) -> list[AccountRead]:
        payload = await self._read_payload()
        return [await self._to_model(item, include_channel_templates=False) for item in payload]

    def load_runtime_accounts(self) -> list[Account]:
        return [
            self._record_to_account(item)
            for item in self._read_payload_sync()
            if str(item.get("id") or "").strip()
        ]

    async def get_account(self, account_id: str) -> AccountRead:
        item = await self._get_record(account_id)
        return await self._to_model(item)

    async def create_account(self, data: AccountCreate) -> AccountRead:
        account_id = uuid4().hex

        timestamp = datetime.now(UTC).isoformat()
        default_project_path = str(default_project_dir(self.session_store.base_dir))
        proxy_id = self._normalize_proxy_id(data.proxy_id)
        self._validate_proxy_assignment(
            proxy_id,
            account_id=account_id,
            requires_telegram=bool(data.channel_links),
        )
        record = {
            "id": account_id,
            "name": data.name,
            "phone_number": data.phone,
            "path": data.path or default_project_path,
            "branch": data.branch,
            "timer_minutes": data.timer_minutes,
            "markup_amount": data.markup_amount,
            "channel_links": data.channel_links,
            "proxy_id": proxy_id,
            "status": "stopped",
            "last_run": None,
            "errors": 0,
            "created_at": timestamp,
            "updated_at": timestamp,
        }
        def insert(payload):
            self._validate_proxy_assignment(proxy_id, account_id=account_id, requires_telegram=bool(data.channel_links))
            payload.append(record)

        await self.storage.update(insert)
        self._ensure_account_dir(account_id)
        self._sync_account_runtime_state(record)
        self.session_store.mark_pending_telegram_queue_seed(
            self._record_to_account(record)
        )
        log(account_id, "INFO", "Account created.")
        return await self._to_model(record)

    async def update_account(self, account_id: str, data: AccountUpdate) -> AccountRead:
        def update(item):
            if data.name is not None:
                item["name"] = data.name
            if data.path is not None:
                item["path"] = data.path
            if data.timer_minutes is not None:
                item["timer_minutes"] = data.timer_minutes
            if "markup_amount" in data.model_fields_set:
                item["markup_amount"] = data.markup_amount
            if data.channel_links is not None:
                item["channel_links"] = data.channel_links
            if "proxy_id" in data.model_fields_set:
                item["proxy_id"] = self._normalize_proxy_id(data.proxy_id)

            self._validate_proxy_assignment(
                self._normalize_proxy_id(item.get("proxy_id")),
                account_id=account_id,
                requires_telegram=bool(item.get("channel_links") or []),
            )

            item["updated_at"] = datetime.now(UTC).isoformat()

        updated_record = await self._update_record(account_id, update)
        self._sync_account_runtime_state(updated_record)
        LOGGER.info("Updated account %s", account_id)
        log(account_id, "INFO", "Account settings updated.")
        return await self._to_model(updated_record)

    def _operation_lock(self, account_id: str) -> asyncio.Lock:
        return self._operation_locks.setdefault(account_id, asyncio.Lock())

    async def delete_account(self, account_id: str) -> None:
        async with self._operation_lock(account_id):
            await self._stop_account(account_id)
            account_record = await self._get_record(account_id)
            await asyncio.to_thread(self._clear_account_runtime_state, account_record)
            await asyncio.to_thread(self._delete_record_sync, account_id)
            account_dir = self.accounts_dir / account_id
            if account_dir.exists():
                await asyncio.to_thread(shutil.rmtree, account_dir)
            log(account_id, "INFO", "Account deleted.")

    async def start_account(self, account_id: str) -> AccountRead:
        async with self._operation_lock(account_id):
            if self._shutting_down:
                raise BadRequestError("Backend завершает работу; запуск аккаунта отменён.")
            return await self._start_account(account_id)

    async def _start_account(self, account_id: str) -> AccountRead:
        record = await self._get_record(account_id)
        account = self._record_to_account(record)
        running_process = self._active_process(account_id)
        if running_process is not None:
            return await self._to_model(record)
        if str(record.get("status") or "").strip().lower() in {"started", "running"}:
            self._append_log(
                account,
                "[RUN] stale process registry miss "
                f"selected_account_id={account.id} runtime_account_id={account.id} "
                "previous_status=started active_process_registry=false "
                "action=starting_new_process no_process_was_killed=true",
            )

        try:
            launch_context = await asyncio.to_thread(self._build_launch_context, account)
            process = self._spawn_process(account, launch_context)
        except BadRequestError as exc:
            self._append_log(account, f"[ERROR] {exc.message}")
            self._update_record_sync(account_id, self._mark_process_failed)
            raise
        if not self._shutdown_registered:
            atexit.register(self.shutdown_sync)
            self._shutdown_registered = True
        try:
            await asyncio.sleep(0.2)
        except BaseException:
            await asyncio.to_thread(self._terminate_process, process)
            raise

        exit_code = process.poll()
        if exit_code is not None:
            output = self._consume_process_output(process).strip()
            message = self._format_start_failure(account, exit_code, output)
            self._append_log(account, message)
            self._update_record_sync(account_id, self._mark_process_failed)
            raise BadRequestError(message)

        watcher = threading.Thread(
            target=self._watch_process,
            args=(account, process),
            daemon=True,
            name=f"account-process-{account.id}",
        )
        with self._process_lock:
            self._processes[account.id] = ManagedAccountProcess(
                account_id=account.id,
                process=process,
                watcher=watcher,
            )
            self._expected_stops.discard(account.id)

        watcher.start()
        updated_record = await self._update_record(
            account_id,
            lambda item: self._mark_process_started(item),
        )
        if account.channel_links:
            self._append_log(
                account,
                f"[CHANNELS] exported {len(account.channel_links)} link(s)",
            )
        LOGGER.info("Started account %s with pid %s", account_id, process.pid)
        return await self._to_model(updated_record)

    async def stop_account(self, account_id: str) -> AccountRead:
        async with self._operation_lock(account_id):
            return await self._stop_account(account_id)

    async def _stop_account(self, account_id: str) -> AccountRead:
        record = await self._get_record(account_id)
        account = self._record_to_account(record)
        managed = self._active_process(account_id)
        if managed is None:
            updated_record = await self._update_record(
                account_id,
                lambda item: self._mark_process_stopped(item),
            )
            return await self._to_model(updated_record)

        with self._process_lock:
            self._expected_stops.add(account_id)

        await asyncio.to_thread(self._terminate_process, managed.process)
        await asyncio.to_thread(managed.watcher.join, 5)
        updated_record = await self._update_record(
            account_id,
            lambda item: self._mark_process_stopped(item),
        )
        self._append_log(account, "[STOP] stop requested from API")
        LOGGER.info("Stopped account %s", account_id)
        log(account_id, "INFO", "Account status changed to stopped.")
        return await self._to_model(updated_record)

    async def set_account_phone(self, account_id: str, phone: str) -> AccountRead:
        normalized_phone = str(phone or "").strip()
        updated_record = await self._update_record(
            account_id,
            lambda item: self._set_phone_number(item, normalized_phone),
        )
        return await self._to_model(updated_record)

    async def set_status(self, account_id: str, status: str) -> AccountRead:
        if status == "started":
            return await self.start_account(account_id)
        if status == "stopped":
            return await self.stop_account(account_id)
        raise BadRequestError(f"Unsupported account status '{status}'.")

    def account_dir(self, account_id: str) -> Path:
        return self.accounts_dir / account_id

    def session_file(self, account_id: str) -> Path:
        return self.account_dir(account_id) / "telegram.session"

    def credentials_file(self, account_id: str) -> Path:
        return self.account_dir(account_id) / ".env"

    def _ensure_account_dir(self, account_id: str) -> None:
        self.account_dir(account_id).mkdir(parents=True, exist_ok=True)

    async def _to_model(
        self,
        item: dict,
        *,
        include_channel_templates: bool = True,
    ) -> AccountRead:
        phone = str(item.get("phone") or item.get("phone_number") or "").strip()
        extra = {key: value for key, value in item.items() if key not in ACCOUNT_KNOWN_FIELDS}
        account_id = str(item.get("id") or "")
        runtime_account = self._record_to_account(item)
        if self._active_process(account_id) is not None:
            status = "started"
        else:
            status = "stopped"
        channel_templates = []
        if include_channel_templates and self.channel_template_service is not None and account_id:
            channel_templates = await self.channel_template_service.list_template_summaries(account_id)
        return AccountRead(
            id=account_id,
            name=runtime_account.name,
            phone=phone,
            path=runtime_account.path,
            branch=runtime_account.branch,
            timer_minutes=runtime_account.timer_minutes,
            markup_amount=runtime_account.markup_amount,
            channel_links=runtime_account.channel_links,
            proxy_id=runtime_account.proxy_id,
            status=status,
            last_run=item.get("last_run"),
            errors=int(item.get("errors", 0)),
            shafa_session_exists=self.session_store.is_valid_shafa_session(runtime_account),
            telegram_session_exists=self.session_store.is_valid_telegram_session(runtime_account),
            api_credentials_configured=self.credentials_file(account_id).exists(),
            created_at=self._parse_datetime(item.get("created_at")),
            updated_at=self._parse_datetime(item.get("updated_at")),
            channel_templates=channel_templates,
            proxy_summary=(
                self.proxy_service.get_proxy_summary(runtime_account.proxy_id)
                if self.proxy_service is not None
                else None
            ),
            extra=extra,
        )

    async def _read_payload(self) -> list[dict]:
        return await asyncio.to_thread(self._read_payload_sync)

    async def _write_payload(self, payload: list[dict]) -> None:
        await asyncio.to_thread(self._write_payload_sync, payload)

    def _read_payload_sync(self) -> list[dict]:
        return [self._normalize_record(item) for item in read_json_list_file(self.storage.path)]

    def _write_payload_sync(self, payload: list[dict]) -> None:
        self.storage._write_sync([self._normalize_record(item) for item in payload])

    def _delete_record_sync(self, account_id: str) -> None:
        def delete(payload):
            filtered = [item for item in payload if str(item.get("id")) != account_id]
            if len(filtered) == len(payload):
                raise NotFoundError(f"Account '{account_id}' not found.")
            payload[:] = filtered
        self.storage.update_sync(delete)

    async def _get_record(self, account_id: str) -> dict:
        for item in await self._read_payload():
            if str(item.get("id")) == account_id:
                return item
        raise NotFoundError(f"Account '{account_id}' not found.")

    async def _update_record(self, account_id: str, update_fn: Callable[[dict], None]) -> dict:
        return await asyncio.to_thread(self._update_record_sync, account_id, update_fn)

    def _update_record_sync(self, account_id: str, update_fn: Callable[[dict], None]) -> dict:
        def update(payload):
            for index, item in enumerate(payload):
                if str(item.get("id")) == account_id:
                    item = self._normalize_record(item)
                    update_fn(item)
                    payload[index] = item
                    return dict(item)
            raise NotFoundError(f"Account '{account_id}' not found.")
        return self.storage.update_sync(update)

    async def shutdown(self) -> None:
        self._shutting_down = True
        # Wait for pending launches before taking the final process snapshot.
        for lock in list(self._operation_locks.values()):
            async with lock:
                pass
        await asyncio.to_thread(self.shutdown_sync)

    def shutdown_sync(self) -> None:
        self._shutting_down = True
        with self._process_lock:
            processes = list(self._processes.values())
            self._expected_stops.update(managed.account_id for managed in processes)
        for managed in processes:
            self._terminate_process(managed.process)
        for managed in processes:
            if managed.watcher is not threading.current_thread():
                managed.watcher.join(timeout=5)

    @staticmethod
    def _set_phone_number(item: dict, phone: str) -> None:
        item["phone_number"] = phone
        item["updated_at"] = datetime.now(UTC).isoformat()

    def _normalize_record(self, item: dict) -> dict:
        normalized = dict(item)
        normalized.pop("open_browser", None)
        normalized["proxy_id"] = self._normalize_proxy_id(normalized.get("proxy_id"))
        path = str(normalized.get("path") or "").strip()
        default_path = default_project_dir(self.session_store.base_dir)
        default_project_path = str(default_path).strip()
        raw_path = Path(path).expanduser()
        path_is_runnable = False
        if path:
            path_is_runnable = (
                is_runnable_project_dir(preferred_project_dir(raw_path))
                or nested_runnable_project_dir(raw_path) is not None
            )
        has_runtime_project_default = default_path != self.session_store.base_dir
        should_use_default_path = (
            path == LEGACY_DEFAULT_PROJECT_PATH
            or not path
            or (
                has_runtime_project_default
                and default_project_path
                and not path_is_runnable
                and default_project_path != path
            )
        )
        if should_use_default_path:
            normalized["path"] = default_project_path
        return normalized

    def _record_to_account(self, item: dict) -> Account:
        phone = str(item.get("phone") or item.get("phone_number") or "").strip()
        return Account(
            id=str(item.get("id") or ""),
            name=str(item.get("name") or "").strip(),
            path=str(item.get("path") or "").strip(),
            phone_number=phone,
            branch=str(item.get("branch") or "main").strip() or "main",
            timer_minutes=int(item.get("timer_minutes", 5)),
            markup_amount=self._parse_markup_amount(item.get("markup_amount")),
            channel_links=item.get("channel_links") or [],
            proxy_id=self._normalize_proxy_id(item.get("proxy_id")),
            status="started" if str(item.get("status")).strip().lower() in {"started", "running"} else "stopped",
            last_run=item.get("last_run") or "—",
            errors=int(item.get("errors", 0)),
        )

    @staticmethod
    def _parse_markup_amount(value: object) -> int | None:
        if value is None or value == "":
            return None
        try:
            parsed_value = int(value)
        except (TypeError, ValueError):
            return None
        return max(0, min(parsed_value, 100000))

    def _build_launch_context(self, account: Account) -> dict[str, str]:
        if not account.path.strip():
            raise BadRequestError("Перед запуском нужно указать путь проекта аккаунта.")
        normalized_path = resolve_project_dir(Path(account.path).expanduser())
        if not project_main_path(normalized_path).is_file():
            raise BadRequestError(f"main.py не найден по пути {normalized_path}")
        if not self.session_store.is_valid_shafa_session(account):
            raise BadRequestError(
                "Сессия Shafa отсутствует или недействительна. Перед запуском аккаунта выполни вход в Shafa.",
            )
        if account.channel_links and not self.session_store.is_valid_telegram_session(account):
            raise BadRequestError(
                "Сессия Telegram отсутствует или недействительна. Перед синхронизацией каналов выполни вход в Telegram.",
            )
        self._validate_proxy_assignment(
            account.proxy_id,
            account_id=account.id,
            requires_telegram=bool(account.channel_links),
        )

        env = self.runtime.account_env(account)
        env["SHAFA_PARENT_MONITOR"] = "1"
        if account.channel_links:
            channels_file = self.runtime.export_channel_runtime_config(account)
            env["SHAFA_TELEGRAM_CHANNEL_LINKS_FILE"] = str(channels_file)
        return {
            "cwd": str(normalized_path),
            **env,
        }

    def _spawn_process(self, account: Account, launch_context: dict[str, str]) -> subprocess.Popen[str]:
        cwd = launch_context.pop("cwd")
        popen_kwargs: dict[str, object] = {}
        if os.name == "nt":
            popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kwargs["start_new_session"] = True
        try:
            return subprocess.Popen(
                [self.runtime.account_python(account), "main.py", "--shafa"],
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=launch_context,
                **popen_kwargs,
            )
        except OSError as exc:
            raise BadRequestError(f"Не удалось запустить процесс аккаунта: {exc}") from exc

    def _watch_process(self, account: Account, process: subprocess.Popen[str]) -> None:
        try:
            if process.stdout is not None:
                for raw_line in process.stdout:
                    line = raw_line.rstrip()
                    if not line:
                        continue
                    self._append_log(account, line)
        except Exception:
            LOGGER.exception("Failed to stream logs for account %s", account.id)
        finally:
            exit_code = process.wait()
            expected_stop = self._cleanup_process(account.id, process)
            self._handle_process_exit_sync(account, exit_code, expected_stop)

    def _cleanup_process(self, account_id: str, process: subprocess.Popen[str]) -> bool:
        with self._process_lock:
            managed = self._processes.get(account_id)
            if managed is not None and managed.process is process:
                self._processes.pop(account_id, None)
            expected_stop = account_id in self._expected_stops
            self._expected_stops.discard(account_id)
            return expected_stop

    def _handle_process_exit_sync(self, account: Account, exit_code: int, expected_stop: bool) -> None:
        if expected_stop or exit_code == 0:
            self._append_log(account, f"[STOP] process exited with code {exit_code}")
            try:
                self._update_record_sync(account.id, self._mark_process_stopped)
            except NotFoundError:
                return
            return
        self._append_log(account, f"[ERROR] process exited with code {exit_code}")
        try:
            self._update_record_sync(account.id, self._mark_process_failed)
        except NotFoundError:
            return

    def _active_process(self, account_id: str) -> ManagedAccountProcess | None:
        with self._process_lock:
            managed = self._processes.get(account_id)
            if managed is None:
                return None
            if managed.process.poll() is None:
                return managed
            self._processes.pop(account_id, None)
            self._expected_stops.discard(account_id)
            return None

    def _terminate_process(self, process: subprocess.Popen[str]) -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, timeout=5, check=True)
            else:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=5)
            return
        except Exception:
            LOGGER.warning("Graceful stop failed for pid %s, forcing kill", process.pid)
        try:
            if os.name == "nt":
                process.kill()
            else:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        except Exception:
            LOGGER.exception("Failed to kill pid %s", process.pid)

    def _append_log(self, account: Account, message: str) -> None:
        normalized_message = normalize_log_message(message)
        if is_ignorable_log_message(normalized_message):
            return

        record = LogRecord(
            timestamp=datetime.now(),
            message=normalized_message,
            level=self.log_store.detect_level(normalized_message),
            account_id=account.id,
            account_name=account.name,
        )
        self.log_store.append(
            record,
            account_log_file=self.session_store.account_log_file(account),
        )
        get_account_log_store().append(
            account_id=account.id,
            level=record.level,
            message=normalized_message,
            timestamp=record.timestamp,
        )

    def _consume_process_output(self, process: subprocess.Popen[str]) -> str:
        if process.stdout is None:
            return ""
        try:
            return process.stdout.read()
        except OSError:
            return ""

    @staticmethod
    def _mark_process_started(item: dict) -> None:
        item["status"] = "started"
        item["last_run"] = datetime.now().isoformat(timespec="seconds")
        item["updated_at"] = datetime.now(UTC).isoformat()

    @staticmethod
    def _mark_process_stopped(item: dict) -> None:
        item["status"] = "stopped"
        item["updated_at"] = datetime.now(UTC).isoformat()

    @staticmethod
    def _mark_process_failed(item: dict) -> None:
        item["status"] = "stopped"
        item["errors"] = int(item.get("errors", 0)) + 1
        item["updated_at"] = datetime.now(UTC).isoformat()

    def _format_start_failure(self, account: Account, exit_code: int, output: str) -> str:
        tail = output.splitlines()[-1].strip() if output else ""
        detail = f"Аккаунт '{account.name}' сразу завершился с кодом {exit_code}."
        if tail:
            detail = f"{detail} {tail}"
        return detail

    @staticmethod
    def _parse_datetime(value: object) -> datetime | None:
        if not value or not isinstance(value, str):
            return None
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None

    @staticmethod
    def _normalize_proxy_id(value: object) -> str | None:
        normalized = str(value or "").strip()
        return normalized or None

    def _validate_proxy_assignment(
        self,
        proxy_id: str | None,
        *,
        account_id: str | None,
        requires_telegram: bool,
    ) -> None:
        if self.proxy_service is None:
            return
        self.proxy_service.ensure_account_proxy_assignment(
            proxy_id,
            account_id=account_id,
            requires_telegram=requires_telegram,
        )

    def _sync_account_runtime_state(self, record: dict) -> None:
        account = self._record_to_account(record)
        self.session_store.write_account_manifest(account)
        if self.proxy_service is not None:
            self.proxy_service.sync_account_proxy_snapshot(record)

    def _clear_account_runtime_state(self, record: dict) -> None:
        if self.proxy_service is None:
            return
        self.proxy_service.sync_account_proxy_snapshot(
            {
                "id": record.get("id"),
                "proxy_id": None,
            }
        )
