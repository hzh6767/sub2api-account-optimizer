from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from optimizer.cli import _healthcheck, _load_json, _status, main
from optimizer.config import Config
from optimizer.domain import RoundTimeoutError
from optimizer.engine import OptimizerEngine
from optimizer.storage import JsonStore, StateCorruptedError, sanitize


class LocalCommandTests(unittest.TestCase):
    def test_validate_is_local_and_does_not_print_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "unused"
            env = {
                "OPTIMIZER_ROOT": str(root),
                "OPTIMIZER_GROUP_IDS": "7, 59,7",
                "ADMIN_PASSWORD": "private-value",
                "POSTGRES_PASSWORD": "private-value",
            }
            out = io.StringIO()
            with (
                patch.dict(os.environ, env, clear=True),
                patch("optimizer.cli._build_runtime") as build,
                redirect_stdout(out),
            ):
                config = Config.from_env()
                self.assertEqual(0, main(["--check-config"]))
            build.assert_not_called()
            self.assertFalse(root.exists())
            self.assertEqual((7, 59), config.group_ids)
            self.assertNotIn("private-value", repr(config) + out.getvalue())
            result = json.loads(out.getvalue())
            self.assertFalse(result["apply_enabled"])
            self.assertFalse(result["active_probes_enabled"])
            self.assertFalse(result["targeted_test_safe"])

    def test_invalid_settings_fail_before_constructing_runtime(self) -> None:
        for key, value in (
            ("OPTIMIZER_GROUP_IDS", "7,"),
            ("OPTIMIZER_GROUP_IDS", "private-value"),
            ("OPTIMIZER_GROUP_IDS", "0"),
            ("DATABASE_PORT", "65536"),
            ("OPTIMIZER_APPLY_ENABLED", "typo"),
            ("OPTIMIZER_LOOP_INTERVAL_SECONDS", "0"),
            ("OPTIMIZER_ROUND_TIMEOUT_SECONDS", "-5"),
            ("OPTIMIZER_PROBE_INPUT_TOKENS_ESTIMATE", "1.5"),
            ("OPTIMIZER_PROBE_OUTPUT_TOKENS_ESTIMATE", "-1"),
        ):
            with (
                self.subTest(key=key, value=value),
                patch.dict(os.environ, {key: value}, clear=True),
                patch("optimizer.cli._build_runtime") as build,
                redirect_stderr(io.StringIO()) as out,
            ):
                self.assertEqual(2, main(["--once"]))
                self.assertIn(key, json.loads(out.getvalue())["error"])
                self.assertNotIn("private-value", out.getvalue())
                build.assert_not_called()

    def test_health_and_status_leave_missing_directories_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder) / "absent"
            with (
                patch.dict(os.environ, {"OPTIMIZER_ROOT": str(root)}, clear=True),
                patch("optimizer.cli._build_runtime") as build,
                redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(1, main(["--healthcheck"]))
                self.assertEqual(1, main(["--status"]))
            self.assertEqual("no-report", json.loads(out.getvalue())["status"])
            build.assert_not_called()
            self.assertFalse(root.exists())


class ReportIntegrityTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = JsonStore(Path(folder.name))
        self.path = self.store.logs_dir / "latest.json"

    def test_health_uses_report_timestamp_and_timezone_not_file_mtime(self) -> None:
        now = datetime.now(timezone.utc)
        report = {"schema_version": 1, "mode": "apply", "generated_at": now}
        self.store.write_latest(report)
        self.assertEqual(0, _healthcheck(self.store))
        for field, value in (
            ("schema_version", True),
            ("mode", "unknown"),
            ("generated_at", now.replace(tzinfo=None)),
            ("generated_at", now - timedelta(hours=1)),
            ("generated_at", now + timedelta(hours=1)),
            ("generated_at", "invalid"),
        ):
            with self.subTest(field=field, value=value):
                self.store.write_latest({**report, field: value})
                self.path.touch()
                self.assertEqual(1, _healthcheck(self.store))

    def test_status_redacts_legacy_reports_and_header_pairs(self) -> None:
        report = {
            "headers": [["Authorization", "private-value"], ["Accept", "json"]],
            "info": [{"name": "X-Api-Key", "value": "private-value"}],
            "refreshToken": "private-value",
            "client.secret": "private-value",
            "input_tokens": 16,
        }
        self.path.write_text(json.dumps(report), encoding="utf-8")
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(0, _status(self.store))
        self.assertNotIn("private-value", out.getvalue())
        self.assertEqual("json", json.loads(out.getvalue())["headers"][1][1])
        self.assertEqual(16, json.loads(out.getvalue())["input_tokens"])
        self.assertEqual(
            ["Cookie", "[REDACTED]"], sanitize(("Cookie", "private-value"))
        )

    def test_bad_reports_are_unhealthy_and_do_not_echo_bytes(self) -> None:
        for malformed in (
            b"{",
            b"[]",
            b'{"x":1,"x":2}',
            b'{"x":NaN}',
            b'{"x":1e999}',
            b"\xff",
        ):
            self.path.write_bytes(malformed)
            with self.subTest(raw=malformed), redirect_stdout(io.StringIO()) as out:
                self.assertEqual(1, _healthcheck(self.store))
                self.assertEqual(1, _status(self.store))
                self.assertEqual(
                    {"status": "invalid-report"}, json.loads(out.getvalue())
                )

    def test_interrupted_reads_never_become_a_fresh_state(self) -> None:
        with patch(
            "optimizer.storage.json.load", side_effect=RoundTimeoutError("deadline")
        ):
            self.store.write_state({"version": 1, "accounts": {}})
            self.store.write_backup("example.json", {})
            self.store.write_latest({})
            with self.assertRaises(RoundTimeoutError):
                self.store.load_state()
            with self.assertRaises(RoundTimeoutError):
                self.store.load_backup("example.json")
            with self.assertRaises(RoundTimeoutError):
                _load_json(self.path)

    def test_corruption_blocks_apply_before_accessing_dependencies(self) -> None:
        state = self.store.state_dir / "state.json"
        api, database = Mock(), Mock()
        engine = OptimizerEngine(Mock(), database, api, self.store)
        for raw in (
            "{",
            '{"accounts":null}',
            '{"accounts":{},"version":2}',
            '{"accounts":{},"accounts":{}}',
            '{"accounts":{"7":false}}',
        ):
            with self.subTest(raw=raw):
                state.write_text(raw, encoding="utf-8")
                with self.assertRaises(StateCorruptedError):
                    engine.run(dry_run=False)
                self.assertEqual(raw, state.read_text(encoding="utf-8"))
                self.assertEqual({}, self.store.load_state()["accounts"])
        database.snapshot.assert_not_called()
        self.assertFalse(api.mock_calls)

    def test_failed_serialization_preserves_last_report_and_history(self) -> None:
        self.store.write_latest({"ok": True})
        self.store.append_history({"ok": True})
        history = self.store.logs_dir / "history.jsonl"
        self.store.max_history_bytes = history.stat().st_size
        for write in (self.store.write_latest, self.store.append_history):
            with self.assertRaises(ValueError):
                write({"invalid": float("nan")})
        self.assertEqual({"ok": True}, json.loads(history.read_text(encoding="utf-8")))
        self.assertEqual(
            {"ok": True}, json.loads(self.path.read_text(encoding="utf-8"))
        )
        self.assertFalse((self.store.logs_dir / "history.jsonl.1").exists())
        self.assertFalse(list(self.store.logs_dir.glob(".latest.json.*")))

    def test_rotation_includes_incoming_line_size(self) -> None:
        self.store.append_history({"round": 1})
        history = self.store.logs_dir / "history.jsonl"
        self.store.max_history_bytes = history.stat().st_size + 1
        self.store.append_history({"round": 2})
        previous = history.with_name("history.jsonl.1")
        self.assertEqual(1, json.loads(previous.read_text(encoding="utf-8"))["round"])
        self.assertEqual(2, json.loads(history.read_text(encoding="utf-8"))["round"])
        if os.name == "posix":
            for path in (previous, history):
                self.assertEqual(0o600, path.stat().st_mode & 0o777)
