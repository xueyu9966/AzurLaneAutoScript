import datetime as dt
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from module.gg_modifier.maintenance import maintenance as m
from module.gg_modifier.maintenance import update_check as uc
from module.gg_modifier.maintenance import zcode_trigger


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "config").mkdir()
        self.alive = {"active": True, "paused": False, "other-vm": True}
        for name in self.alive:
            serial = "localhost:123" if name != "other-vm" else "localhost:456"
            (self.root / "config" / (name + ".json")).write_text(
                json.dumps({"Alas": {"Emulator": {"Serial": serial}}}), encoding="utf-8")
        self.vm_on = True
        self.calls = []
        self.recoveries = []
        self.steps = []
        self.cfg = dict(m.DEFAULT_CONFIG, Serial="127.0.0.1:123", Instances=["paused"])
        mocks = patch.multiple(
            m, ALAS_ROOT=str(self.root), DATA_DIR=str(self.root),
            STATE_PATH=str(self.root / "state.json"), LOCK_PATH=str(self.root / "maintenance.lock"),
            load_config=lambda: self.cfg, log=lambda line: None, gpu_memory=lambda: "test",
            api=self.api, manager_result=self.manager, ensure_webui=lambda cfg: True,
            adb_booted=lambda cfg: True, request_auto_farm_check=lambda cfg: None,
            run_recovery=self.run_recovery, collect_hard_stars=self.collect_hard,
        )
        mocks.start()
        self.addCleanup(mocks.stop)
        # The stop's update check would read the wiki and write the real report.
        update = patch.object(uc, "check_updates", lambda cfg, log=None: None)
        update.start()
        self.addCleanup(update.stop)

    def collect_hard(self, cfg, now, dry_run=False, settle=False):
        self.steps.append("settle" if settle else "swap")

    def run_recovery(self, cfg, dry_run=False):
        self.recoveries.append(dry_run)
        self.steps.append("recover")

    def api(self, path, params=None, **kwargs):
        if path == "/status":
            return {"ok": True, "instances": {n: {"alive": v} for n, v in self.alive.items()}}
        name = params["config"]
        before = self.alive[name]
        self.calls.append((path, name))
        self.alive[name] = path == "/start"
        return {"ok": True, "config": name, "stopped": before, "started": not before}

    def manager(self, cfg, args, timeout):
        if args[0] == "info":
            return {"index": "0", "is_process_started": self.vm_on, "adb_port": 123}
        self.calls.append(("VM", args[-1]))
        if args[-1] in ("launch", "shutdown"):
            self.vm_on = args[-1] == "launch"
        return {"errcode": 0}

    def auto(self, planned, actual=None):
        return m.main(["auto", "--scheduled-at", planned, "--now", actual or planned])

    def stop(self):
        return self.auto("2026-11-17 23:50")

    def test_hard_stars_are_collected_around_the_nightly_cycle(self):
        self.stop()
        # Handed back for the night once the instances are stopped.
        self.assertEqual(self.steps, ["settle"])
        self.auto("2026-11-18 00:10")
        # Swapped after the reset and before the instances read their settings.
        self.assertEqual(self.steps, ["settle", "swap"])
        self.assertEqual(self.calls[-1][0], "/start")
        self.auto("2026-11-18 00:50")
        # Looked at before an instance is recovered.
        self.assertEqual(self.steps, ["settle", "swap", "swap", "recover"])

    def test_delayed_check_never_stops(self):
        self.assertEqual(self.auto("2026-11-17 23:10", "2026-11-18 00:01"), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(m.load_state(), {})

    def test_only_a_live_check_recovers_a_stopped_instance(self):
        self.assertEqual(self.auto("2026-11-17 23:10", "2026-11-18 00:01"), 0)
        self.assertEqual(self.recoveries, [False])
        self.assertEqual(m.main(["auto", "--dry-run", "--scheduled-at", "2026-11-17 23:10",
                                 "--now", "2026-11-17 23:11"]), 0)
        self.assertEqual(self.recoveries, [False])
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.auto("2026-11-18 00:10"), 0)
        self.assertEqual(self.recoveries, [False])

    def test_explicit_recover_role(self):
        self.assertEqual(m.main(["recover"]), 0)
        self.assertEqual(m.main(["recover", "--dry-run"]), 0)
        self.assertEqual(self.recoveries, [False, True])

    def test_delayed_stop_and_recovery_are_scoped_and_idempotent(self):
        self.assertEqual(self.auto("2026-11-17 23:50", "2026-11-18 00:01"), 0)
        self.assertEqual(m.load_state()["instances"], ["active"])
        self.assertEqual(self.calls, [("/stop", "active"), ("VM", "shutdown")])
        self.assertTrue(self.alive["other-vm"])
        self.assertEqual(self.auto("2026-11-17 23:50", "2026-11-18 00:03"), 0)
        self.assertEqual(self.auto("2026-11-18 00:10", "2026-11-18 00:45"), 0)
        self.alive["active"] = False  # user pauses it after the successful restore
        self.assertEqual(self.auto("2026-11-18 00:50"), 0)
        self.assertEqual(self.auto("2026-11-18 00:10", "2026-11-18 00:55"), 0)
        self.assertFalse(self.alive["active"])
        self.assertFalse(self.alive["paused"])
        self.assertEqual(m.load_state()["phase"], "complete")
        self.assertEqual(len(self.calls), 5)
        self.assertIn(("VM", "hide_window"), self.calls)

    def test_early_or_expired_stop_is_skipped(self):
        for actual in ("2026-11-17 23:49", "2026-11-18 00:05", "2026-11-18 00:20"):
            self.assertEqual(self.auto("2026-11-17 23:50", actual), 0)
        self.assertEqual(self.calls, [])

    def test_late_stop_trigger_continues_with_start(self):
        self.assertEqual(self.auto("2026-11-17 23:50", "2026-11-18 00:01"), 0)
        self.assertEqual(m.load_state()["phase"], "stopped")
        self.assertEqual(self.auto("2026-11-17 23:50", "2026-11-18 00:10"), 0)
        self.assertTrue(self.alive["active"])
        self.assertTrue(self.vm_on)
        self.assertEqual(m.load_state()["phase"], "complete")
        self.assertIn(("VM", "launch"), self.calls)
        self.assertIn(("VM", "hide_window"), self.calls)

    def test_hide_emulator_can_be_disabled(self):
        self.cfg["HideEmulator"] = False
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.auto("2026-11-18 00:10"), 0)
        self.assertTrue(self.alive["active"])
        self.assertNotIn(("VM", "hide_window"), self.calls)

    def test_checkpoint_can_restore_only_an_existing_cycle(self):
        self.assertEqual(self.auto("2026-11-18 00:10"), 0)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.auto("2026-11-19 00:10"), 0)
        self.assertFalse(self.vm_on)
        self.assertEqual(self.auto("2026-11-18 00:50"), 0)
        self.assertTrue(self.alive["active"])

    def test_month_end_and_year_boundary(self):
        for when in ("2026-11-30 23:50", "2026-12-01 00:10", "2026-12-31 23:50",
                     "2027-01-01 00:10", "2028-02-28 05:50"):
            self.assertIsNone(m.scheduled_role(dt.datetime.fromisoformat(when)))
        self.assertEqual(self.auto("2026-11-30 05:50"), 0)
        self.assertEqual(self.auto("2026-11-30 06:10", "2026-11-30 06:45"), 0)
        self.assertTrue(self.alive["active"])
        self.assertEqual(m.scheduled_role(dt.datetime(2028, 2, 29, 5, 50)), "stop-month-end")

    def test_journal_failure_prevents_stop(self):
        with patch.object(m, "save_state", side_effect=OSError("disk full")):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(self.calls, [])

    def test_shutdown_failure_retains_confirmed_instances(self):
        with patch.object(m, "shutdown_emulator", return_value=False):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(m.load_state()["instances"], ["active"])
        self.assertEqual(self.auto("2026-11-18 00:10"), 0)
        self.assertTrue(self.alive["active"])
        self.assertTrue(self.alive["other-vm"])
        self.assertNotIn(("VM", "launch"), self.calls)

    def event_stages(self, name):
        """Give an instance the event stages with recorded fleet mood."""
        path = self.root / "config" / (name + ".json")
        data = json.loads(path.read_text(encoding="utf-8"))
        for task, first in (("Event", 150), ("Event2", 0)):
            data[task] = {"Emotion": {
                "Mode": "calculate", "Fleet1Value": first, "Fleet1Record": "2026-11-03 20:51:24",
                "Fleet2Value": 94, "Fleet2Control": "prevent_green_face",
            }}
        data["Main"] = {"Emotion": {"Fleet1Value": 121, "Fleet1Record": "2026-11-17 18:14:30"}}
        path.write_text(json.dumps(data), encoding="utf-8")

    def mood(self, name, task):
        data = json.loads((self.root / "config" / (name + ".json")).read_text(encoding="utf-8"))
        return data[task]["Emotion"]

    def test_stop_resets_the_recorded_mood_of_the_event_fleets(self):
        for name in ("active", "paused", "other-vm"):
            self.event_stages(name)
        with patch.object(m, "log") as report:
            self.assertEqual(self.stop(), 0)
        self.assertTrue(any(
            "event mood reset: active: Event [150, 94] -> 0; Event2 [0, 94] -> 0" in call[0][0]
            for call in report.call_args_list))
        # Stopped by the stop, or configured for this VM: both are stopped now.
        for name in ("active", "paused"):
            for task in ("Event", "Event2"):
                emotion = self.mood(name, task)
                for fleet in (1, 2):
                    self.assertEqual(emotion["Fleet%dValue" % fleet], 0)
                    age = dt.datetime.now() - dt.datetime.strptime(
                        emotion["Fleet%dRecord" % fleet], "%Y-%m-%d %H:%M:%S")
                    self.assertLess(abs(age.total_seconds()), 120)
            # Other tasks keep the records ALAS made for them.
            self.assertEqual(self.mood(name, "Main")["Fleet1Value"], 121)
        # Another VM's instances are not ours to touch.
        self.assertEqual(self.mood("other-vm", "Event")["Fleet1Value"], 150)
        self.assertEqual(list((self.root / "config").glob("*.tmp")), [])

    def test_mood_reset_needs_the_instances_stopped_and_survives_a_failed_shutdown(self):
        self.event_stages("active")
        with patch.object(m, "save_state", side_effect=OSError("disk full")):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(self.mood("active", "Event")["Fleet1Value"], 150)
        with patch.object(m, "shutdown_emulator", return_value=False):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(self.mood("active", "Event")["Fleet1Value"], 0)
        self.assertEqual(m.load_state()["instances"], ["active"])

    def test_an_unreadable_instance_config_is_logged_and_the_stop_still_completes(self):
        (self.root / "config" / "paused.json").write_text("{", encoding="utf-8")
        self.event_stages("active")
        with patch.object(m, "log") as report:
            self.assertEqual(self.stop(), 0)
        self.assertTrue(any("event mood reset failed for paused: JSONDecodeError" in call[0][0]
                            for call in report.call_args_list))
        self.assertEqual(self.mood("active", "Event")["Fleet1Value"], 0)
        self.assertEqual(m.load_state()["phase"], "stopped")

    def test_partial_restore_keeps_only_unfinished_instances(self):
        self.alive["paused"] = True
        self.assertEqual(self.stop(), 0)
        def partial(path, params=None, **kwargs):
            if path == "/start" and params["config"] == "paused":
                raise OSError("interrupted")
            return self.api(path, params, **kwargs)
        with patch.object(m, "api", side_effect=partial):
            self.assertEqual(self.auto("2026-11-18 00:10"), 1)
        self.assertEqual(m.load_state()["instances"], ["paused"])
        self.alive["active"] = False
        self.assertEqual(self.auto("2026-11-18 00:50"), 0)
        self.assertFalse(self.alive["active"])

    def test_unknown_instance_or_wrong_vm_fails_before_stop(self):
        self.alive["unconfigured"] = True
        self.assertEqual(self.stop(), 1)
        del self.alive["unconfigured"]
        with patch.object(m, "manager_result", return_value={"index": "1", "is_process_started": True}):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(self.calls, [])

    def test_duplicate_stop_cannot_erase_a_pending_list(self):
        self.assertEqual(self.stop(), 0)
        self.assertEqual(self.stop(), 0)
        self.assertEqual(m.load_state()["instances"], ["active"])
        self.assertEqual(self.calls.count(("/stop", "active")), 1)

    def test_unacknowledged_stop_preserves_journal_and_never_guesses(self):
        def lost_reply(path, params=None, **kwargs):
            result = self.api(path, params, **kwargs)
            if path == "/stop":
                raise OSError("acknowledgement lost")
            return result
        with patch.object(m, "api", side_effect=lost_reply):
            self.assertEqual(self.stop(), 1)
        self.assertEqual(m.load_state()["stopping"], "active")
        self.assertEqual(self.auto("2026-11-18 00:10"), 1)
        self.assertNotIn(("/start", "active"), self.calls)

    def test_legacy_pending_state_survives_midnight_upgrade(self):
        Path(m.STATE_PATH).write_text(json.dumps({
            "role": "stop-night", "stopped_at": "2026-11-18 00:02:00",
            "instances": ["active"], "emulator_was_running": True,
        }), encoding="utf-8")
        self.alive["active"] = self.vm_on = False
        self.assertEqual(self.auto("2026-11-18 00:10"), 0)
        self.assertTrue(self.alive["active"])

    def test_no_device_writes_in_dry_run(self):
        with patch.object(m, "log") as report:
            self.assertEqual(m.main(["stop", "--dry-run"]), 0)
            self.assertTrue(any("dry_run=True" in call[0][0] for call in report.call_args_list))
        self.assertEqual(self.calls, [])
        self.assertEqual(m.load_state(), {})


class AutoFarmCheckLogTests(unittest.TestCase):
    def check(self, state):
        reply = io.BytesIO(json.dumps({"ok": True, "state": state}).encode("utf-8"))
        with patch.object(m.urllib.request, "urlopen", return_value=reply), \
                patch.object(m, "log") as report:
            m.request_auto_farm_check({"Instances": ["active"], "PanelPort": 22333})
        return report.call_args[0][0]

    def test_a_skipped_check_is_not_reported_as_idle(self):
        line = self.check(None)
        self.assertIn("not checked", line)
        self.assertNotIn("idle", line)
        self.assertIn("idle armed=True", self.check({"active": False, "armed": True}))
        self.assertIn("active tasks=['Main']", self.check({
            "active": True, "tasks": ["Main"], "stop_at": "x", "last_oil": 1}))


class DeviceAndTriggerTests(unittest.TestCase):
    def test_exact_boot_flag_and_exit_status(self):
        for output, expected in [("1", True), ("0", False), ("error: 127.0.0.1 not found", False),
                                 ("timeout after 15s", False)]:
            with patch.object(m, "run", return_value=output):
                self.assertEqual(m.adb_booted(m.DEFAULT_CONFIG), expected)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, b"1")):
            with self.assertRaises(RuntimeError):
                m.adb_booted(m.DEFAULT_CONFIG)

    def test_queue_origin_follows_parent_message(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "db.sqlite"
            db = sqlite3.connect(str(db_path))
            db.executescript("CREATE TABLE part(session_id,message_id,time_created,data);"
                             "CREATE TABLE message(id,data);"
                             "CREATE TABLE session_input(session_id,promoted_message_id,payload);")
            actual = dt.datetime(2026, 11, 18, 0, 1, 53)
            original = dt.datetime(2026, 11, 17, 23, 10)
            cfg = {"ZCodeDb": str(db_path), "ZCodeSession": "s", "ZCodeAutomation": "a"}
            for parent, planned in [("original", original), ("newer", dt.datetime(2026, 11, 17, 23, 50))]:
                source = "a:" + str(int(planned.timestamp() * 1000))
                db.execute("insert into session_input values(?,?,?)", ("s", parent, json.dumps({
                    "conversationInputIntent": {"sourceCommandId": source}})))
            db.execute("insert into message values(?,?)", ("m", json.dumps({"parentID": "original"})))
            part = json.dumps({"tool": "Bash", "state": {"status": "running", "input": {
                "command": "python -I /dir/maintenance.py auto"}}})
            db.execute("insert into part values(?,?,?,?)", ("s", "m", int(actual.timestamp()*1000), part))
            db.commit()
            self.assertEqual(zcode_trigger.planned_time(cfg, actual), original)
            db.execute("delete from part")
            db.commit()
            db.close()
            with patch.object(zcode_trigger.time, "sleep"):
                with self.assertRaises(ValueError):
                    zcode_trigger.planned_time(cfg, actual)
