from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from shafa_control.file_storage import atomic_write_text, file_lock

from .exceptions import StorageError


def read_json_list_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StorageError(f"Failed to read JSON file: {path}") from exc
    normalized_text = raw_text.lstrip("\ufeff").strip()
    if not normalized_text:
        return []
    try:
        raw = json.loads(normalized_text)
    except json.JSONDecodeError as exc:
        raise StorageError(f"Failed to read JSON file: {path}") from exc
    if not isinstance(raw, list):
        raise StorageError(f"Expected a JSON list in {path}")
    return [item for item in raw if isinstance(item, dict)]


class JsonListStorage:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def read(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self._read_sync)

    async def write(self, payload: list[dict[str, Any]]) -> None:
        await asyncio.to_thread(self._write_sync, payload)

    async def update(self, mutate):
        return await asyncio.to_thread(self.update_sync, mutate)

    def update_sync(self, mutate):
        with file_lock(self.path):
            payload = self._read_sync()
            result = mutate(payload)
            self._write_unlocked(payload)
            return result

    def _read_sync(self) -> list[dict[str, Any]]:
        return read_json_list_file(self.path)

    def _write_sync(self, payload: list[dict[str, Any]]) -> None:
        with file_lock(self.path):
            self._write_unlocked(payload)

    def _write_unlocked(self, payload: list[dict[str, Any]]) -> None:
        try:
            atomic_write_text(
                self.path,
                json.dumps(payload, ensure_ascii=False, indent=2),
            )
        except OSError as exc:
            raise StorageError(f"Failed to write JSON file: {self.path}") from exc
