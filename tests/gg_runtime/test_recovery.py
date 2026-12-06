import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from module.gg_modifier.maintenance import recovery as rc

DAY = dt.date.today().isoformat()
YESTERDAY = (dt.date.today() - dt.timedelta(days=1)).isoformat()


def line(day, clock, level, message):
    return "{} {} | {} | {}".format(day, clock, level, message)


def task(name, start="00:10:00", end="00:11:00", day=DAY):
    lines = [line(day, start, "INFO", "Scheduler: Start task `{}`".format(name))]
    if end:
        lines.append(line(day, end, "INFO", "Scheduler: End task `{}`".format(name)))
    return lines


def start(name, at="00:28:07", day=DAY):
    return [line(day, at, "INFO", "Scheduler: Start task `{}`".format(name))]


def crash(day=DAY):
    """An unhandled exception: the traceback has no timestamp of its own."""
    return [
        line(day, "00:28:21.089", "INFO", "┌──────────────── Traceback ─"),
        "│ D:\\Alas\\module\\os_shop\\item.py:58 in <listcomp>",
        "ValueError: invalid literal for int() with base 10: ''",
        line(day, "00:28:21.136", "INFO", "No provider specified, skip sending"),
    ]


def takeover(day=DAY, clock="00:19"):
    """ALAS gave up on a task and asked for a human."""
    return [
        line(day, clock + ":48.290", "ERROR", "GameTooManyClickError: Too many click between 2 buttons"),
        line(day, clock + ":58.310", "INFO", "Scheduler: End task `OpsiShop`"),
        line(day, clock + ":58.311", "CRITICAL", "Task `OpsiShop` failed 3 or more times."),
        line(day, clock + ":58.313", "CRITICAL", "Request human takeover"),
    ]


class ScanLogTests(unittest.TestCase):
    def test_open_stops(self):
        stops, open_error = rc.scan_log(task("Restart") + start("OpsiShop") + crash())
        self.assertEqual(stops, [("{} 00:28:21".format(DAY), "OpsiShop",
                                  "ValueError: invalid literal for int() with base 10: ''")])
        self.assertTrue(open_error)
        stops, open_error = rc.scan_log(task("Restart") + start("OpsiShop") + takeover())
        self.assertEqual([(when, name) for when, name, _ in stops],
                         [("{} 00:19:58".format(DAY), "OpsiShop")])
        self.assertTrue(open_error)

    def test_handled_errors_and_clean_ends_are_not_stops(self):
        # A stuck game: ALAS restarts the game inside the task and carries on.
        lines = (task("Research", "08:30:00", None)
                 + [line(DAY, "08:39:05.729", "ERROR", "GameStuckError: Wait too long"),
                    line(DAY, "08:39:15.742", "INFO", "Scheduler: End task `Research`")]
                 + task("Restart", "08:39:15", "08:39:51"))
        self.assertEqual(rc.scan_log(lines), ([], False))
        # The atx-agent error of the first task after an emulator boot.
        lines = (task("Exercise", "00:10:51", None)
                 + [line(DAY, "00:10:52.715", "ERROR", "ConnectionError: ('Connection aborted.',)"),
                    line(DAY, "00:10:54.013", "INFO", "Scheduler: End task `Exercise`")]
                 + task("Restart", "00:10:55", "00:11:33"))
        self.assertEqual(rc.scan_log(lines), ([], False))
        # A maintenance stop in the middle of a task.
        lines = task("Restart") + start("Main", "23:50:02") + [line(DAY, "23:50:22", "INFO", "Combat status")]
        self.assertEqual(rc.scan_log(lines), ([], False))
        self.assertEqual(rc.scan_log([]), ([], False))

    def test_stop_before_a_later_restart_is_history(self):
        lines = (task("Daily") + start("OpsiShop") + takeover()
                 + [line(DAY, "19:35:01", "INFO", "Electron detected")]
                 + task("Commission", "19:35:05", "19:35:09"))
        self.assertEqual(rc.scan_log(lines), (
            [("{} 00:19:58".format(DAY), "OpsiShop",
              line(DAY, "00:19:58.313", "CRITICAL", "Request human takeover"))],
            False))


class RecoverTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "log").mkdir()
        (self.root / "config" / "data").mkdir(parents=True)
        (self.root / "config" / "alas.json").write_text(json.dumps({
            "Alas": {"Emulator": {"Serial": "127.0.0.1:16384", "PackageName": "com.bilibili.azurlane"}},
            "OpsiShop": {"Scheduler": {"Enable": True, "NextRun": "2026-12-10 00:00:00"}},
            "Restart": {"Scheduler": {"Enable": True}},
            "Main": {"Scheduler": {"Enable": True}},
        }), encoding="utf-8")
        for change in [
            patch.object(rc, "ALAS_ROOT", str(self.root)),
            patch.object(rc, "STATE_PATH", str(self.root / "config" / "data" / "recovery.json")),
            patch.object(rc, "instance_log",
                         lambda name, day: str(self.root / "log" / "{}_{}.txt".format(day.isoformat(), name))),
        ]:
            change.start()
            self.addCleanup(change.stop)
        self.calls = []
        self.alive = []
        self.phase = "complete"
        self.vm = True
        self.cfg = {"Instances": ["alas"], "Serial": "127.0.0.1:16384"}
        self.tools = types.SimpleNamespace(
            journal_phase=lambda: self.phase,
            emulator_running=lambda: self.vm,
            api_ready=lambda: True,
            alive=lambda: list(self.alive),
            serial=lambda name: "127.0.0.1:16384",
            stop_game=lambda serial, package: self.calls.append(("stop_game", serial, package)),
            start_instance=lambda name: (self.calls.append(("start", name)), self.alive.append(name)),
        )

    def write(self, lines, days_ago=0):
        day = dt.date.today() - dt.timedelta(days=days_ago)
        path = Path(rc.instance_log("alas", day))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def enabled(self, name):
        data = json.loads((self.root / "config" / "alas.json").read_text(encoding="utf-8"))
        return data[name]["Scheduler"]["Enable"]

    def recover(self, **options):
        return rc.recover_instances(self.cfg, lambda message: None, self.tools, **options)

    def test_alive_or_clean_stops_are_left_alone(self):
        self.alive.append("alas")
        self.write(task("Restart") + start("OpsiShop") + crash())
        self.assertEqual(self.recover(), [])
        self.alive.clear()
        self.write(task("Commission"))  # paused by the user between two tasks
        self.assertEqual(self.recover(), [])
        self.write(start("Main") + [line(DAY, "23:50:22", "INFO", "Combat status")])  # maintenance
        self.assertEqual(self.recover(), [])
        self.assertEqual(self.calls, [])

    def test_first_stop_closes_the_game_and_starts_the_instance(self):
        self.write(task("Restart") + start("OpsiShop") + crash())
        self.assertEqual(self.recover(), ["alas"])
        self.assertEqual(self.calls, [("stop_game", "127.0.0.1:16384", "com.bilibili.azurlane"),
                                      ("start", "alas")])
        self.assertTrue(self.enabled("OpsiShop"))
        event = json.loads(Path(rc.STATE_PATH).read_text(encoding="utf-8"))["events"][-1]
        self.assertEqual((event["task"], event["count_72h"], event["disabled"]),
                         ("OpsiShop", 1, False))

    def test_repeated_stop_disables_the_task(self):
        self.write(task("Daily", day=YESTERDAY) + start("OpsiShop", day=YESTERDAY)
                   + takeover(YESTERDAY)
                   + task("Commission", "19:35:05", "19:35:09", YESTERDAY), days_ago=1)
        self.write(task("Restart") + start("OpsiShop") + crash())
        self.assertEqual(self.recover(), ["alas"])
        self.assertEqual(self.calls[0][0], "stop_game")
        self.assertFalse(self.enabled("OpsiShop"))
        self.assertTrue(self.enabled("Restart"))
        self.assertTrue(self.enabled("Main"))
        event = json.loads(Path(rc.STATE_PATH).read_text(encoding="utf-8"))["events"][-1]
        self.assertEqual((event["count_72h"], event["disabled"]), (2, True))

    def test_history_of_another_task_or_too_old_does_not_count(self):
        self.write(start("Research") + ["ValueError: boom"], days_ago=1)
        self.write(start("OpsiShop") + takeover(), days_ago=5)
        self.write(task("Restart") + start("OpsiShop") + crash())
        self.assertEqual(self.recover(), ["alas"])
        self.assertTrue(self.enabled("OpsiShop"))

    def test_restart_task_is_never_disabled(self):
        self.write(start("Restart") + takeover(), days_ago=1)
        self.write(start("Restart") + ["OSError: game cannot start"])
        self.assertEqual(self.recover(), ["alas"])
        self.assertTrue(self.enabled("Restart"))

    def test_pending_maintenance_or_stopped_vm_skips_recovery(self):
        self.write(task("Restart") + start("OpsiShop") + crash())
        self.phase = "stopped"
        self.assertEqual(self.recover(), [])
        self.phase = "complete"
        self.vm = False
        self.assertEqual(self.recover(), [])
        self.assertEqual(self.calls, [])

    def test_error_outside_any_task_is_left_alone(self):
        self.write(crash())
        self.assertEqual(self.recover(), [])
        self.assertEqual(self.calls, [])

    def test_dry_run_changes_nothing(self):
        self.write(task("Restart") + start("OpsiShop") + takeover())
        self.assertEqual(self.recover(dry_run=True), [])
        self.assertEqual(self.calls, [])
        self.assertTrue(self.enabled("OpsiShop"))
        self.assertFalse(Path(rc.STATE_PATH).exists())
