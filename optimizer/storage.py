from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .domain import RoundTimeoutError

SENSITIVE_KEYS = {
    "password",
    "cookie",
    "cookies",
    "credentials",
    "access_token",
    "refresh_token",
    "api_key",
    "x_api_key",
    "authorization",
    "proxy_authorization",
    "set_cookie",
    "secret",
    "jwt",
    "token",
    "id_token",
    "client_secret",
    "admin_api_key",
    "admin_password",
    "database_password",
    "postgres_password",
    "redis_password",
    "x_auth_token",
    "x_access_token",
    "x_session_token",
}
_SECRET_NAMES = {key.replace("_", "") for key in SENSITIVE_KEYS}


def _sensitive(key: object) -> bool:
    if not isinstance(key, str):
        return False
    compact = "".join(char for char in key.casefold() if char.isalnum())
    return compact in _SECRET_NAMES


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for name, value in pairs:
        if name in obj:
            raise ValueError("duplicate JSON field")
        obj[name] = value
    return obj


def _finite_number(text: str) -> float:
    result = float(text)
    if not math.isfinite(result):
        raise ValueError("non-finite JSON number")
    return result


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as handle:
        return json.load(
            handle,
            object_pairs_hook=_unique_keys,
            parse_float=_finite_number,
            parse_constant=_finite_number,
        )


def sanitize(value: Any) -> Any:
    if is_dataclass(value):
        value = asdict(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        header = _sensitive(value.get("name"))
        for key, item in value.items():
            hidden = _sensitive(key) or (header and str(key).casefold() == "value")
            result[str(key)] = "[REDACTED]" if hidden else sanitize(item)
        return result
    if isinstance(value, (tuple, list)) and len(value) == 2 and _sensitive(value[0]):
        return [value[0], "[REDACTED]"]
    if isinstance(value, (list, tuple, set)):
        return [sanitize(item) for item in value]
    return value


def _empty_state() -> dict[str, Any]:
    return {"version": 1, "accounts": {}, "probe_history": []}


class StateCorruptedError(RuntimeError):
    def __init__(self, name: str, reason: str) -> None:
        super().__init__(f"{name} is unreadable: {reason}")
        self.name = name
        self.reason = reason


class JsonStore:
    def __init__(
        self,
        root: Path,
        *,
        max_history_bytes: int = 10 * 1024 * 1024,
        create: bool = True,
    ) -> None:
        self.root = root
        self.logs_dir = root / "logs"
        self.state_dir = root / "state"
        self.backups_dir = root / "backups"
        self.max_history_bytes = max_history_bytes
        if create:
            for path in (self.logs_dir, self.state_dir, self.backups_dir):
                path.mkdir(parents=True, exist_ok=True)

    def _atomic_json(self, path: Path, payload: Any) -> None:
        clean = sanitize(payload)
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{path.name}.", dir=path.parent
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(
                    clean,
                    handle,
                    ensure_ascii=True,
                    indent=2,
                    sort_keys=True,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def write_latest(self, report: dict[str, Any]) -> None:
        self._atomic_json(self.logs_dir / "latest.json", report)

    def append_history(self, report: dict[str, Any]) -> None:
        path = self.logs_dir / "history.jsonl"
        # Prepare a complete line before rotating a valid history file.
        line = (
            json.dumps(
                sanitize(report), ensure_ascii=True, sort_keys=True, allow_nan=False
            )
            + "\n"
        )
        if path.exists():
            size = path.stat().st_size
            if size and size + len(line) > self.max_history_bytes:
                path.replace(self.logs_dir / "history.jsonl.1")
        flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
        with os.fdopen(
            os.open(path, flags, 0o600), "a", encoding="utf-8", newline="\n"
        ) as handle:
            os.chmod(path, 0o600)
            handle.write(line)

    def load_state(self, *, strict: bool = False) -> dict[str, Any]:
        """Allow previews of damaged state, but never reset ownership for a write."""
        path = self.state_dir / "state.json"
        try:
            data = read_json(path)
        except RoundTimeoutError:
            raise
        except FileNotFoundError:
            return _empty_state()
        except (OSError, ValueError, RecursionError) as exc:
            if strict:
                raise StateCorruptedError(path.name, type(exc).__name__) from None
            return _empty_state()
        if (
            not isinstance(data, dict)
            or type(data.get("version", 1)) is not int
            or data.get("version", 1) != 1
            or not isinstance(data.get("accounts"), dict)
            or any(not isinstance(row, dict) for row in data["accounts"].values())
            or not isinstance(data.get("probe_history", []), list)
        ):
            if strict:
                raise StateCorruptedError(path.name, "InvalidStateSchema")
            return _empty_state()
        return data

    def write_state(self, state: dict[str, Any]) -> None:
        self._atomic_json(self.state_dir / "state.json", state)

    def write_backup_once(self, filename: str, payload: Any) -> Path:
        path = self.backups_dir / filename
        if not path.exists():
            self._atomic_json(path, payload)
        return path

    def load_backup(self, filename: str) -> dict[str, Any] | None:
        path = self.backups_dir / filename
        try:
            value = read_json(path)
        except RoundTimeoutError:
            raise
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as exc:
            raise StateCorruptedError(filename, type(exc).__name__) from None
        if not isinstance(value, dict):
            raise TypeError(f"expected JSON object in backup {filename}")
        return value

    def write_backup(self, filename: str, payload: Any) -> Path:
        path = self.backups_dir / filename
        self._atomic_json(path, payload)
        return path
