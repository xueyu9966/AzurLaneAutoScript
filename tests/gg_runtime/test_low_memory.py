"""Read-only fixtures for bounded log processing, panel and health reporting."""
import io
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from module.gg_modifier import monitor, resources, task_rules
from module.gg_modifier.panel import server as panel


class BoundedLogTests(unittest.TestCase):
    def test_multibyte_lines_chunks_and_incomplete_end(self):
        oil = "2026-12-19 01:02:03.123 | INFO | [OCR_OIL 0.1s] 123\n"
        coin = "2026-12-19 01:02:05.123 | INFO | [OCR_COIN 0.1s] 456\n"
        text = ("中文\n" * 50 + oil + "尾部\n" * 5 + coin + "unfinished").encode()
        source = io.BytesIO(text)
        pending, rows = {}, []
        for end, block in resources.log_blocks(source, 79):
            self.assertLessEqual(len(block.encode("utf-8")), 79)
            rows += resources.parse_log_text(block, "test", pending)
        self.assertEqual(end, len(text) - len("unfinished"))
        self.assertEqual([(r["oil"], r["coin"]) for r in rows], [(123, 456)])

    def test_large_line_is_skipped_without_discarding_next_sample(self):
        line = b"2026-12-19 01:02:03.123 | INFO | [OCR_OIL 0.1s] 123\n"
        source = io.BytesIO(b"x"*200000 + b"\n" + line)
        blocks = list(resources.log_blocks(source, 256))
        self.assertEqual(blocks[-1][0], source.tell())
        self.assertIn("OCR_OIL", blocks[-1][1])

    def test_static_import_without_last_newline(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "demo"
            path.write_bytes(b"2026-12-19 01:02:03.123 | INFO | [OCR_OIL 0.1s] 123\n"
                             b"2026-12-19 01:02:04.123 | INFO | [OCR_COIN 0.1s] 456")
            self.assertEqual(resources.parse_log_file(str(path), "test")[0]["coin"], 456)

    def test_expired_offsets_removed(self):
        with patch.object(panel, "_RES_OFFSETS", {"old": (None, 42, {})}), \
                patch.object(panel.gg_resources, "log_files", return_value=[]):
            self.assertEqual(panel._res_tail("unused"), 0)
            self.assertEqual(panel._RES_OFFSETS, {})

    def test_task_started_over_256k_ago_and_earlier_wait(self):
        data = ("2026-12-19 01:00:01.000 | INFO | Wait until 2026-12-19 01:01:00 for task @Main@\n"
                "2026-12-19 01:01:01.000 | INFO | Scheduler: Start task @Main@\n").replace("@", chr(96))
        text = data.encode() + (b"fight\n" * 50000) + b"Scheduler: End task"
        state = {}
        panel._scheduler_edge(io.BytesIO(text), len(text), state)
        self.assertEqual(state["task"], "Main")
        self.assertEqual(state["task_started_at"], "2026-12-19 01:01:01.000")
        self.assertNotIn("waiting", state)

    def test_short_end_and_wait(self):
        for event, key in [("End task @Main@", "last_task"), ("Wait until 23:59 for task @Main@", "waiting")]:
            text = ("2026-12-19 01:01:01.000 | INFO | Scheduler: " + event + "\n").replace("@", chr(96)).encode()
            state = {}
            panel._scheduler_edge(io.BytesIO(text), len(text), state)
            self.assertIn(key, state)
            self.assertNotIn("task", state)

    def test_scheduler_marker_crosses_chunk(self):
        line = b"2026-12-19 01:01:01.000 | INFO | Scheduler: Start task " + bytes([96]) + b"Main" + bytes([96, 10])
        text = b"z\n" + line + b"c"*16360 + b"\n"
        state = {}
        panel._scheduler_edge(io.BytesIO(text), len(text), state)
        self.assertEqual(state.get("task"), "Main")


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.logs = []
        self.alive = True
        self.sample = {}
        for p in (patch.multiple(monitor, incident=None, last_sample_key=None, last_mem_line=None,
                                 last_alive=None, last_task=None, last_mem=None, last_start=None, errors=0),
                  patch.object(monitor, "log", new=lambda text, *args: self.logs.append(text)),
                  patch.object(monitor, "panel", new=lambda: self.sample),
                  patch.object(monitor, "control", new=lambda: {
                      "instances": {monitor.CONFIG: {"alive": self.alive}}})):
            p.start()
            self.addCleanup(p.stop)

    def poll(self, task=None, mode="applied", stamp="2026-12-19 01:02:03.300", pid=1):
        self.sample = {"memory": {"mode": mode, "value": 2}, "game": {"pid": pid},
                       "alas": {"task": task, "task_started_at": stamp, "edge_at": stamp},
                       "time": "2026-12-19 01:02:04",
                       "config": {"Tasks": {"Main3": True, "Hard": True, "OpsiStronghold": True}}}
        monitor.check_state()

    def count(self, prefix):
        return sum(line.startswith(prefix) for line in self.logs)

    def test_fleeting_idle_is_logged_and_closed(self):
        self.poll()
        self.poll(mode="restored")
        self.assertEqual(self.count("SUSPECT"), 1)
        self.assertEqual(self.count("VIOLATION"), 0)
        self.assertEqual(self.count("INCIDENT resolved"), 1)

    def test_persistent_idle_is_escalated_once(self):
        self.alive = False
        for i in range(23):
            self.poll()
        self.assertEqual(self.count("VIOLATION"), 1)
        self.poll(mode="restored")
        self.poll()
        self.poll()
        self.assertEqual(self.count("VIOLATION"), 2)

    def test_stale_named_task_when_stopped(self):
        self.alive = False
        self.poll("Main3")
        self.poll("Main3")
        self.assertEqual(self.count("VIOLATION"), 1)

    def test_disconnection_or_pid_change_does_not_confirm_idle(self):
        self.poll()
        self.sample = None
        monitor.check_state()
        self.poll()
        self.poll(pid=2)
        self.poll(mode="unknown", pid=2)
        self.assertFalse(self.count("VIOLATION"))
        self.assertEqual(self.count("PANEL unavailable"), 1)
        self.assertEqual(self.count("INCIDENT resolved"), 0)
        self.assertIsNone(monitor.incident)

    def test_repeat_rearms_after_restore_or_new_run(self):
        self.poll("Research")
        self.poll("Research")
        self.assertEqual(self.count("VIOLATION"), 1)
        self.assertIn("transition=pending", next(l for l in self.logs if l.startswith("VIOLATION")))
        self.poll("Research", "restored")
        self.poll("Research")
        self.poll("Research", stamp="2026-12-19 01:02:04.100")
        self.assertEqual(self.count("VIOLATION"), 3)

    def test_protection_and_auto_switches(self):
        self.poll("Hard")
        self.poll("Main3")
        self.assertEqual(self.count("VIOLATION"), 0)
        self.poll("OpsiStronghold")
        self.assertEqual(self.count("VIOLATION"), 1)
        self.assertTrue(task_rules.is_sensitive("opsi_abyssal"))
        self.assertFalse(monitor.expected_task("Hard", {"Tasks": {}}))
        self.assertFalse(monitor.expected_task("Hard", {}))
        for k, v in [("Mode", "always_off"), ("Enable", False), ("DryRun", True), ("Instance", "other")]:
            self.assertFalse(monitor.expected_task("Hard", {k: v, "Tasks": {"Hard": True}}))

    def test_no_retained_error_text(self):
        for i in range(505):
            monitor.record_event("2026-12-19 00:00:01.000 | ERROR | simulated")
        self.assertEqual(monitor.errors, 505)

    def test_state_error_logged_again_after_recovery(self):
        self.poll(mode="mixed")
        self.poll(mode="mixed")
        self.poll(mode="restored")
        self.poll(mode="mixed")
        self.assertEqual(self.count("STATE mixed"), 2)


class PanelTests(unittest.TestCase):
    def test_owner_status_handles_false_and_absent_separately(self):
        with patch.object(panel.http.client, "HTTPConnection") as factory:
            client = factory.return_value
            response = client.getresponse.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true,"instances":{"sample":{"alive":false}}}'
            self.assertIs(panel._instance_alive("sample"), False)
            self.assertIsNone(panel._instance_alive("other"))
            response.status = 503
            self.assertIsNone(panel._instance_alive("sample"))
            self.assertEqual(client.close.call_count, 3)

    def test_long_monitor_line_then_split_newline(self):
        with tempfile.TemporaryDirectory() as folder:
            f = Path(folder) / "2026-12-20_test.txt"
            f.write_bytes(b"2026-12-20 00:00:00.000 | ERROR | " + b"x" * 200000)
            cursor, seen = {"config":"test"}, []
            monitor.read_logs(folder, cursor, seen.append, lambda c: None)
            self.assertEqual(seen, [])
            with f.open("ab") as s:
                s.write(b"\n2026-12-20 00:00:01.000 | INFO | done\n")
            monitor.read_logs(folder, cursor, seen.append, lambda c: None)
            self.assertEqual(len(seen), 2)
            self.assertLess(len(seen[0]), 1100)
            self.assertEqual(cursor["offset"], f.stat().st_size)

    def test_changed_game_has_clear_reason(self):
        with patch.object(panel.alas_gg, "load_json", side_effect=[{}, {"test": {"pid": 7}}]):
            self.assertEqual(panel.memory_state(8, 2, "test")["reason"], "pid_changed")

    def test_compact_poll_and_crossed_edge(self):
        first = {"task": "Main3", "edge_at": "before", "_revision": 1}
        second = {"task": "Reward", "edge_at": "after", "_revision": 2}
        with patch.multiple(panel, alas_state=Mock(side_effect=[first, second]), log_revision=Mock(return_value=2),
                            list_instances=Mock(return_value=["test"]), instance_device=Mock(return_value=("dev", "app")),
                            game_pid=Mock(return_value=2), memory_state=Mock(return_value={"mode":"restored"}),
                            load_config=Mock(return_value=panel.DEFAULT_CONFIG),
                            resource_state=Mock(side_effect=AssertionError("compact path should skip resources"))):
            out = panel.get_state("", "", 0, "test", compact=True)
            self.assertTrue(out["alas"]["crossed_edge"])
            self.assertNotIn("_revision", out["alas"])
            self.assertNotIn("resources", out)
            self.assertEqual(out["alas"]["task"], "Reward")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.dev = Mock()
        self.dev.image.shape = (720, 1280, 3)
        self.logger = types.ModuleType("module.logger")
        self.logger.logger = logging.getLogger("resources-test")
        for p in (patch.dict(sys.modules, {"module.logger": self.logger}),
                  patch.object(resources, "_LAST_SNAPSHOT", {}),
                  patch.object(resources, "append_record", return_value=True),
                  patch.object(resources, "_standard_pair", return_value=(200, 300)),
                  patch.object(resources, "_custom_ocr", return_value=(111, 222))):
            p.start()
            self.addCleanup(p.stop)

    def snapshot(self, source="goto_main"):
        return resources.snapshot_from_device(None, self.dev, "test", source)

    def test_reuses_verified_frame_and_keeps_only_numbers(self):
        result = self.snapshot()
        self.assertEqual((result["oil"], result["coin"]), (111, 222))
        self.assertEqual(self.dev.screenshot.call_count, 1)
        self.assertEqual(resources._custom_ocr.call_count, 2)
        self.assertNotIn("image", result)
        resources._standard_pair.assert_not_called()
        self.assertIsNone(self.snapshot())
        resources.append_record.assert_called_once()

    def test_mismatch_uses_standard(self):
        resources._custom_ocr.side_effect = [(10, 20), (10, 30)]
        self.assertEqual(self.snapshot()["oil"], 200)
        resources._standard_pair.assert_called_once()

    def test_wrong_layout_or_out_of_range(self):
        self.dev.image.shape = (600, 800)
        self.assertEqual(self.snapshot()["oil"], 200)
        resources._custom_ocr.assert_not_called()
        self.dev.image.shape = (720, 1280, 3)
        resources._custom_ocr.return_value = (25001, 85000)
        self.assertIsNone(resources._main_page_pair(self.dev))

    def test_other_source_uses_standard_path(self):
        self.assertEqual(self.snapshot("other")["coin"], 300)
        resources._custom_ocr.assert_not_called()
        self.dev.screenshot.assert_called_once()

    def test_cannot_save_invalid_values(self):
        resources._custom_ocr.return_value = (0, 0)
        resources._standard_pair.return_value = (26000, 100)
        with patch.object(resources.time, "sleep"), self.assertLogs(self.logger.logger, level="WARNING"):
            self.assertIsNone(self.snapshot())
        resources.append_record.assert_not_called()


if __name__ == "__main__":
    unittest.main()
