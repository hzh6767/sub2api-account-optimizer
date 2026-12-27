from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .api import AdminAPI
from .config import Config, ConfigError
from .database import Database
from .domain import RoundTimeoutError
from .engine import (
    OptimizerEngine,
    rollback_owned_account_ids,
    scheduling_rollback_mutations,
)
from .errors import RedactedError, redacted_errors
from .health import dependency_health
from .mutations import MutationExecutor
from .storage import JsonStore, StateCorruptedError, read_json, sanitize


@contextmanager
def single_instance(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+")
    try:
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:  # pragma: no cover - Windows development only
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise RuntimeError(
                "another optimizer process already holds the lock"
            ) from exc
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        yield
    finally:
        try:
            if os.name != "nt":
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


@contextmanager
def round_timeout(seconds: int) -> Iterator[None]:
    if os.name == "nt" or not hasattr(signal, "SIGALRM"):
        print(
            "round deadline unavailable on this platform: "
            f"{seconds}s limit will not be enforced",
            file=sys.stderr,
        )
        yield
        return

    def timed_out(_signum: int, _frame: object) -> None:
        raise RoundTimeoutError("optimizer round exceeded its maximum execution time")

    previous = signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(max(1, seconds))
    try:
        yield
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)


def _build_runtime(config: Config) -> tuple[OptimizerEngine, JsonStore, AdminAPI]:
    store = JsonStore(config.root)
    api = AdminAPI(
        config.api_base_url,
        targeted_test_safe=config.targeted_test_safe,
        admin_email=config.admin_email,
        admin_password=config.admin_password,
        admin_api_key_file=config.admin_api_key_file,
    )
    engine = OptimizerEngine(
        config,
        Database(config),
        api,
        store,
        dependency_checker=lambda: dependency_health(config),
    )
    return engine, store, api


def _summary(report: dict[str, object]) -> dict[str, object]:
    rankings = report.get("rankings", {})
    groups: dict[str, object] = {}
    if isinstance(rankings, dict):
        for group_id, rows in rankings.items():
            groups[str(group_id)] = [
                {
                    "rank": row.get("rank"),
                    "account_id": row.get("account_id"),
                    "account_name": row.get("account_name"),
                    "samples": row.get("sample_count"),
                    "score_ms": row.get("score_ms"),
                    "target_priority": row.get("target_priority"),
                    "target_load_factor": row.get("target_load_factor"),
                }
                for row in rows
                if isinstance(row, dict)
            ]
    return {
        "mode": report.get("mode"),
        "generated_at": report.get("generated_at"),
        "groups": groups,
        "warnings": report.get("warnings", []),
        "estimated_daily_probe_usage": report.get("estimated_daily_probe_usage", {}),
    }


def _load_json(path: Path) -> dict[str, object]:
    try:
        value = read_json(path)
    except RoundTimeoutError:
        raise
    except (OSError, ValueError, RecursionError) as exc:
        raise RedactedError(type(exc).__name__) from None
    if not isinstance(value, dict):
        raise TypeError(f"expected JSON object in {path}")
    return value


def _status(store: JsonStore) -> int:
    path = store.logs_dir / "latest.json"
    if not path.exists():
        print(json.dumps({"status": "no-report"}))
        return 1
    try:
        report = sanitize(_load_json(path))
    except (RedactedError, TypeError, RecursionError):
        print(json.dumps({"status": "invalid-report"}))
        return 1
    print(json.dumps(report, ensure_ascii=True, indent=2, sort_keys=True))
    return 0


def _healthcheck(store: JsonStore, *, max_age_seconds: int = 1800) -> int:
    """Evaluate the report timestamp so touching a stale file cannot revive it."""
    try:
        report = _load_json(store.logs_dir / "latest.json")
        if (
            type(report.get("schema_version")) is not int
            or report["schema_version"] != 1
            or report.get("mode") not in ("apply", "dry-run")
        ):
            return 1
        generated_at = datetime.fromisoformat(report["generated_at"])
        if generated_at.tzinfo is None:
            return 1
        age = (datetime.now(timezone.utc) - generated_at).total_seconds()
    except (KeyError, ValueError, TypeError, OverflowError, RedactedError):
        return 1
    return 0 if -60 <= age <= max_age_seconds else 1


def _rollback(config: Config, store: JsonStore, api: AdminAPI) -> int:
    if not config.apply_enabled:
        print("rollback blocked: OPTIMIZER_APPLY_ENABLED is false", file=sys.stderr)
        return 2
    path = store.backups_dir / "activation-baseline.json"
    if not path.exists():
        print("rollback blocked: activation baseline is missing", file=sys.stderr)
        return 2
    baseline = _load_json(path)
    owned_account_ids = rollback_owned_account_ids(store.load_state(strict=True))
    results = MutationExecutor(api, apply_enabled=True).execute(
        scheduling_rollback_mutations(baseline, owned_account_ids=owned_account_ids),
        dry_run=False,
    )
    print(json.dumps(sanitize(results), ensure_ascii=True, indent=2, sort_keys=True))
    return 0 if all(result.status == "applied" for result in results) else 1


def _daemon(config: Config, engine: OptimizerEngine) -> int:
    if not config.apply_enabled:
        print("daemon blocked: OPTIMIZER_APPLY_ENABLED is false", file=sys.stderr)
        return 2
    stopping = False

    def stop(_signum: int, _frame: object) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while not stopping:
        cycle_started = time.monotonic()
        try:
            with redacted_errors():
                with round_timeout(config.round_timeout_seconds):
                    report = engine.run(dry_run=False)
                print(
                    json.dumps(_summary(report), ensure_ascii=True, sort_keys=True),
                    flush=True,
                )
        except (RedactedError, RoundTimeoutError) as exc:
            error_type = (
                exc.error_type if isinstance(exc, RedactedError) else type(exc).__name__
            )
            print(
                json.dumps({"status": "error", "error_type": error_type}),
                file=sys.stderr,
                flush=True,
            )
        remaining = max(
            0, config.loop_interval_seconds - (time.monotonic() - cycle_started)
        )
        while remaining > 0 and not stopping:
            delay = min(1.0, remaining)
            time.sleep(delay)
            remaining -= delay
    return 0


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Sub2API OpenAI account optimizer")
    modes = result.add_mutually_exclusive_group(required=True)
    modes.add_argument(
        "--dry-run",
        action="store_true",
        help="read telemetry and preview decisions only",
    )
    modes.add_argument(
        "--once", action="store_true", help="run one enabled optimization cycle"
    )
    modes.add_argument("--status", action="store_true", help="print the latest report")
    modes.add_argument(
        "--rollback",
        action="store_true",
        help="restore the activation account-scheduling baseline",
    )
    modes.add_argument(
        "--daemon",
        action="store_true",
        help="run a light cycle every configured interval",
    )
    modes.add_argument(
        "--check-config",
        action="store_true",
        help="validate local settings without connecting",
    )
    modes.add_argument("--healthcheck", action="store_true", help=argparse.SUPPRESS)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(
            json.dumps({"status": "invalid-config", "error": str(exc)}), file=sys.stderr
        )
        return 2
    if args.check_config:
        print(
            json.dumps(
                {
                    "status": "valid-config",
                    "group_count": len(config.group_ids),
                    "apply_enabled": config.apply_enabled,
                    "active_probes_enabled": config.active_probes_enabled,
                    "targeted_test_safe": config.targeted_test_safe,
                },
                sort_keys=True,
            )
        )
        return 0
    try:
        return _run_command(config, args)
    except StateCorruptedError as exc:
        print(
            json.dumps(
                {"status": "invalid-state", "file": exc.name, "reason": exc.reason}
            ),
            file=sys.stderr,
        )
        return 1
    except (RedactedError, RoundTimeoutError) as exc:
        kind = exc.error_type if isinstance(exc, RedactedError) else type(exc).__name__
        print(json.dumps({"status": "error", "error_type": kind}), file=sys.stderr)
        return 1


def _run_command(config: Config, args: argparse.Namespace) -> int:
    if args.status or args.healthcheck:
        store = JsonStore(config.root, create=False)
        if args.status:
            return _status(store)
        max_age = max(
            1800, 2 * config.loop_interval_seconds + config.round_timeout_seconds
        )
        return _healthcheck(store, max_age_seconds=max_age)

    engine, store, api = _build_runtime(config)
    with single_instance(store.state_dir / "optimizer.lock"):
        if args.dry_run:
            with round_timeout(config.round_timeout_seconds):
                report = engine.run(dry_run=True)
            print(
                json.dumps(
                    _summary(report), ensure_ascii=True, indent=2, sort_keys=True
                )
            )
            return 0
        if args.rollback:
            return _rollback(config, store, api)
        if args.daemon:
            return _daemon(config, engine)
        if not config.apply_enabled:
            print(
                "apply cycle blocked: OPTIMIZER_APPLY_ENABLED is false", file=sys.stderr
            )
            return 2
        with round_timeout(config.round_timeout_seconds):
            report = engine.run(dry_run=False)
        print(json.dumps(_summary(report), ensure_ascii=True, indent=2, sort_keys=True))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
