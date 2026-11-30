import json
import logging
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import urllib.error
import io

import monitor


class StateTests(unittest.TestCase):
    def test_legacy_state_migrates(self):
        state = monitor.normalize_state({"ping": True, "ha": False, "daily_report_date": "2026-01-02"})
        self.assertTrue(state["home"])
        self.assertFalse(state["ha"])
        self.assertEqual(state["daily_report_date"], "2026-01-02")
        self.assertEqual(state["counters"]["home_fail"], 0)

    def test_malformed_structure_is_rejected_and_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text("[]", encoding="utf-8")
            state = monitor.load_state(path)
            self.assertIsNone(state["home"])
            self.assertEqual((path.with_name("state.json.corrupt")).read_text(), "[]")

    def test_state_round_trip_includes_counters_and_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            state = monitor.initial_state()
            state["counters"]["home_fail"] = 3
            state["pending_notifications"] = ["retry me"]
            monitor.save_state(path, state)
            loaded = monitor.load_state(path)
            self.assertEqual(loaded["counters"]["home_fail"], 3)
            self.assertEqual(loaded["pending_notifications"], ["retry me"])


class MonitoringTests(unittest.TestCase):
    def state_online(self):
        state = monitor.initial_state()
        state["home"] = state["ha"] = True
        return state

    def test_home_failure_requires_four_cycles_and_persists_counter(self):
        state = self.state_online()
        with tempfile.TemporaryDirectory() as directory:
            cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "x", "y", "z",
                                 daily_report_enabled=False, state_file=Path(directory) / "state.json")
            for _ in range(3):
                monitor.tick(cfg, state, False, False, None, sender=lambda *_: False)
            self.assertTrue(state["home"])
            self.assertEqual(state["counters"]["home_fail"], 3)
            self.assertTrue(state["ha"])  # HA diagnosis is gated while the home path is down.
            self.assertFalse(monitor.load_state(cfg.state_file)["home"] is False)
            monitor.tick(cfg, state, False, False, None, sender=lambda *_: False)
            self.assertFalse(state["home"])

    def test_ha_failure_requires_three_cycles_when_ping_works(self):
        state = self.state_online()
        messages = []
        for _ in range(3):
            messages += monitor.process_results(state, True, False)
        self.assertFalse(state["ha"])
        self.assertTrue(any("Home Assistant" in m for m in messages))

    def test_recovery_requires_two_cycles(self):
        state = self.state_online()
        state["home"] = state["ha"] = False
        monitor.process_results(state, True, True)
        self.assertFalse(state["home"])
        self.assertFalse(state["ha"])
        monitor.process_results(state, True, True)
        self.assertTrue(state["home"])
        self.assertTrue(state["ha"])

    def test_queue_retries_oldest_before_newer(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "x", "y", "z",
                                 daily_report_enabled=False, state_file=Path(directory) / "state.json")
            state = self.state_online()
            state["pending_notifications"] = ["first", "second"]
            sent = []
            monitor.tick(cfg, state, True, True, "1", sender=lambda _cfg, msg: sent.append(msg) or True)
            self.assertEqual(sent, ["first"])
            self.assertEqual(state["pending_notifications"], ["second"])

    def test_event_message_contains_confirmation_time(self):
        state = self.state_online()
        state["home"] = False
        fixed = datetime(2026, 11, 29, 12, 34, 56, tzinfo=timezone.utc)
        messages = []
        for _ in range(2):
            messages.extend(monitor.process_results(state, True, True, timezone="UTC", now=fixed))
        self.assertTrue(any("Время события: 29.11.2026 12:34:56 UTC" in m for m in messages))

    def test_failed_delivery_is_logged_and_kept_for_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "x", "y", "z",
                                 daily_report_enabled=False, state_file=Path(directory) / "state.json")
            state = self.state_online()
            state["pending_notifications"] = ["must retry"]
            with self.assertLogs(level="WARNING") as captured:
                monitor.tick(cfg, state, True, True, None, sender=lambda *_: False)
            self.assertIn("retained at queue head", "\n".join(captured.output))
            self.assertEqual(state["pending_notifications"], ["must retry"])

    def test_attached_production_state_fields_are_migrated(self):
        state = monitor.normalize_state({"schema_version": 2, "initialized": True,
                                         "home_channel": False, "ha": True,
                                         "pending_notifications": ["queued"]})
        self.assertFalse(state["home"])
        self.assertTrue(state["ha"])
        self.assertEqual(state["pending_notifications"], ["queued"])

    def test_rotating_logs_are_created_and_rotated(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "monitor.log"
            cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "x", "y", "z",
                                 log_file=path, log_max_bytes=100, log_backup_count=2)
            monitor.configure_logging(cfg)
            logger = logging.getLogger("rotation-test")
            logger.info("x" * 150)
            logger.info("y" * 150)
            for handler in logging.getLogger().handlers:
                handler.flush()
            self.assertTrue(path.exists())
            self.assertTrue(path.with_name("monitor.log.1").exists())
            for handler in logging.getLogger().handlers[:]:
                logging.getLogger().removeHandler(handler)
                handler.close()

    def test_telegram_api_rejection_is_false_and_logged(self):
        cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "secret", "42", "ha")
        response = io.BytesIO(b'{"ok":false,"description":"chat not found"}')
        response.status = 200
        with patch.object(monitor.urllib.request, "urlopen", return_value=response):
            with self.assertLogs(level="ERROR") as captured:
                self.assertFalse(monitor.send_telegram(cfg, "test"))
        self.assertIn("chat not found", "\n".join(captured.output))

    def test_telegram_http_error_is_logged_without_losing_queue_semantics(self):
        cfg = monitor.Config("203.0.113.1", "http://ha/api/config", "secret", "42", "ha")
        error = urllib.error.HTTPError("https://api.telegram.org/", 429, "Too Many Requests", {}, io.BytesIO(b'{"description":"retry later"}'))
        with patch.object(monitor.urllib.request, "urlopen", side_effect=error):
            with self.assertLogs(level="ERROR") as captured:
                self.assertFalse(monitor.send_telegram(cfg, "test"))
        self.assertIn("status=429", "\n".join(captured.output))

    def test_ha_timeout_is_a_concise_unavailable_result_without_traceback(self):
        cfg = monitor.Config("203.0.113.1", "https://ha.example/api/config", "x", "y", "z")
        with patch.object(monitor.urllib.request, "urlopen",
                          side_effect=urllib.error.URLError(TimeoutError("timed out"))):
            with self.assertLogs(level="WARNING") as captured:
                self.assertEqual(monitor.check_ha(cfg), (False, None))
        joined = "\n".join(captured.output)
        self.assertIn("Home Assistant unavailable: timed out", joined)
        self.assertNotIn("Traceback", joined)

    def test_ha_http_error_is_logged_as_unavailable_without_traceback(self):
        cfg = monitor.Config("203.0.113.1", "https://ha.example/api/config", "x", "y", "z")
        error = urllib.error.HTTPError("https://ha.example/api/config", 502, "Bad Gateway", {}, None)
        with patch.object(monitor.urllib.request, "urlopen", side_effect=error):
            with self.assertLogs(level="WARNING") as captured:
                self.assertEqual(monitor.check_ha(cfg), (False, None))
        joined = "\n".join(captured.output)
        self.assertIn("HTTP status=502", joined)
        self.assertNotIn("Traceback", joined)


if __name__ == "__main__":
    unittest.main()
