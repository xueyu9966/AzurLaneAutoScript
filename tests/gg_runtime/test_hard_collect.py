import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from module.gg_modifier.maintenance import hard_collect as hc

DAY = "2026-12-21"
EVE = "2026-12-20"
NAME = "alas-farm"
CFG = {"Instances": [NAME]}
INSTANCE = {
    "Main3": {
        "Scheduler": {"Enable": True, "NextRun": "2026-12-21 06:00:00"},
        "Campaign": {"Name": "15-1", "Mode": "normal"},
        "Fleet": {"Fleet1": 3, "Fleet2": 4, "FleetOrder": "fleet1_all_fleet2_standby"},
    },
    "Hard": {
        "Scheduler": {"Enable": True, "NextRun": "2026-12-22 00:00:00"},
        "Hard": {"HardStage": "12-4", "HardFleet": 2},
    },
}
ORDER = ["1-1", "1-2", "2-1"]


def line(clock, level, message, day=DAY):
    return "{} {} | {} | {}".format(day, clock, level, message)


def run(start, stage="1-1", end=None, body=(), day=DAY):
    """A run of the farm task on ``stage``."""
    lines = [
        line(start, "INFO", "Scheduler: Start task `Main3`", day),
        line(start, "INFO", 'Campaign run: event="campaign_main", name={}'.format(hc.map_name(stage)), day),
    ]
    lines += list(body)
    if end:
        lines.append(line(end, "INFO", "Scheduler: End task `Main3`", day))
    return lines


def other(start, name="Main2", day=DAY):
    return line(start, "INFO", "Scheduler: Start task `{}`".format(name), day)


ONE_STAR = line("01:06:10.000", "INFO", "[Map_info] 40%, star_1, clear_mode")
THREE_STARS = line("01:06:10.000", "INFO",
                   "[Map_info] 99%, star_1, star_2, star_3, 100_percent_clear, 3_stars, threat_safe, clear_mode")


def spent_run(start="01:06:01.000", stars=1, stage="1-1", day=DAY):
    """A run of all three sorties that used up the day's quota."""
    shown = ", ".join("star_{}".format(n) for n in range(1, stars + 1))
    return run(start, stage, end="01:08:00.000", body=[
        line("01:06:10.000", "INFO", "[Map_info] 40%, {}, clear_mode".format(shown), day),
        line("01:06:40.000", "INFO", "Combat end.", day),
        line("01:07:58.000", "INFO",
             "Remaining number of times of hard mode campaign_main is 0, delay task to next day", day),
    ], day=day)


class AssessTests(unittest.TestCase):
    def test_stars_runs_and_quota(self):
        attempt = hc.assess(spent_run() + [other("01:08:01")], "1-1")
        self.assertEqual(attempt, {"runs": 1, "stars": 1, "first": 1, "exhausted": True,
                                   "fatal": None, "blank": 0, "entered": True})
        self.assertEqual(hc.outcome(attempt), "spent")

    def test_three_stars_finish_the_stage(self):
        # Also when that was so before the first run of the day.
        self.assertEqual(hc.outcome(hc.assess(spent_run(stars=3), "1-1")), "done")
        self.assertEqual(hc.outcome(hc.assess(run("01:06:01", body=[THREE_STARS]), "1-1")), "done")

    def test_still_running(self):
        self.assertIsNone(hc.outcome(hc.assess(run("01:06:01", body=[ONE_STAR]), "1-1")))
        self.assertIsNone(hc.outcome(hc.assess([other("01:06:01")], "1-1")))

    def test_giving_up_fails_the_stage(self):
        body = [
            line("01:06:12.100", "CRITICAL",
                 'Stage "1-1" is a hard mode, please prepare your fleet "1" in game before running Alas'),
            line("01:06:12.300", "CRITICAL", "Request human takeover"),
        ]
        attempt = hc.assess(run("01:06:01", body=body), "1-1")
        self.assertEqual(hc.outcome(attempt), "fatal")
        self.assertTrue(attempt["fatal"].startswith('Stage "1-1" is a hard mode'))

    def test_two_runs_that_never_reach_the_stage(self):
        def blank(start):
            return run(start, body=[line(start[:4] + "59.000", "WARNING", "Stage not found: 1-1"),
                                    line(start[:4] + "59.100", "ERROR", "Traceback (most recent call last):")],
                       end=None)
        self.assertEqual(hc.outcome(hc.assess(blank("01:06:01") + blank("03:10:01"), "1-1")), "blank")
        self.assertIsNone(hc.outcome(hc.assess(blank("01:06:01"), "1-1")))
        # A run that waits for oil or mood only warns.
        waiting = run("01:06:01", end="01:06:20",
                      body=[line("01:06:10.000", "WARNING", "Oil limit reached"),
                            line("01:06:11.000", "WARNING", "Get coin timeout")])
        self.assertIsNone(hc.outcome(hc.assess(waiting + waiting, "1-1")))

    def test_other_stages_and_earlier_runs_are_left_out(self):
        elsewhere = run("01:06:01", stage="15-1", body=[line("01:06:10.000", "ERROR", "GameStuckError: Wait too long")])
        before = [line("01:05:59.000", "INFO", "Scheduler: End task `Main3`")]
        attempt = hc.assess(before + elsewhere + elsewhere, "1-1")
        self.assertEqual((attempt["runs"], attempt["blank"]), (0, 0))


class CycleTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "config" / "gg_modifier").mkdir(parents=True)
        (self.root / "log").mkdir()
        self.config = self.root / "config" / (NAME + ".json")
        self.config.write_text(json.dumps(INSTANCE), encoding="utf-8")
        self.state = {"enabled": True, "task": "Main3", "order": list(ORDER), "stages": {}}
        self.logfile = self.root / "log" / (DAY + "_" + NAME + ".txt")
        self.logfile.write_text("", encoding="utf-8")
        self.messages = []
        self.watchers = 0
        mocks = patch.multiple(
            hc, ALAS_ROOT=str(self.root), DATA_DIR=str(self.root / "config" / "gg_modifier"),
            STATE_PATH=str(self.root / "config" / "gg_modifier" / "hard_collect.json"),
            LOCK_PATH=str(self.root / "hard_collect.lock"),
            WATCH_LOCK_PATH=str(self.root / "hard_collect_watch.lock"),
            spawn_watcher=self.spawn, _TAILS={},
        )
        mocks.start()
        self.addCleanup(mocks.stop)
        # Only now do the paths lead into the temporary folder.
        self.write_state()

    def spawn(self, logger):
        self.watchers += 1
        return True

    def write_state(self, state=None):
        Path(hc.STATE_PATH).write_text(json.dumps(self.state if state is None else state), encoding="utf-8")

    def reconcile(self, clock, dry_run=False, day=DAY):
        now = dt.datetime.strptime(day + " " + clock, hc.STAMP)
        del self.messages[:]
        hc.reconcile(CFG, self.messages.append, now, dry_run)
        return now

    def state_now(self):
        return json.loads(Path(hc.STATE_PATH).read_text(encoding="utf-8"))

    def instance(self):
        return json.loads(self.config.read_text(encoding="utf-8"))

    def write_log(self, lines, day=DAY):
        (self.root / "log" / (day + "_" + NAME + ".txt")).write_text("\n".join(lines) + "\n", encoding="utf-8")

    def swap(self, clock="00:10:41"):
        self.reconcile(clock)
        self.assertTrue(hc.open_swap(self.state_now()))

    def test_swap_points_the_task_at_the_stage(self):
        now = self.reconcile("00:10:41")
        task = self.instance()["Main3"]
        self.assertEqual((task["Campaign"]["Name"], task["Campaign"]["Mode"]), ("1-1", "hard"))
        # The fleet of the daily hard task does the fighting, as it does there.
        self.assertEqual(task["Fleet"]["FleetOrder"], "fleet1_standby_fleet2_all")
        self.assertEqual(task["Fleet"]["Fleet2"], 4)
        self.assertEqual(task["Scheduler"], {"Enable": True, "NextRun": now.strftime(hc.STAMP)})
        self.assertIs(self.instance()["Hard"]["Scheduler"]["Enable"], False)
        state = self.state_now()
        self.assertEqual(state["original"], {"Campaign.Name": "15-1", "Campaign.Mode": "normal",
                                             "Fleet.FleetOrder": "fleet1_all_fleet2_standby"})
        self.assertTrue(state["hard_task_enabled"])
        self.assertEqual(state["current"]["stage"], "1-1")
        self.assertEqual(state["stages"], {"1-1": {"status": "active"}})
        self.assertEqual(len(state["windows"]), 1)
        self.assertEqual((self.watchers, len(self.messages)), (1, 1))

    def test_dry_run_leaves_everything(self):
        self.reconcile("00:10:41", dry_run=True)
        self.assertEqual(self.instance(), INSTANCE)
        self.assertEqual(Path(hc.STATE_PATH).read_text(encoding="utf-8"), json.dumps(self.state))
        self.assertEqual((self.watchers, len(self.messages)), (0, 1))

    def test_quota_spent_hands_the_task_back(self):
        self.swap()
        self.write_log([other("01:00:00")] + spent_run())
        now = self.reconcile("05:10:17")
        task = self.instance()["Main3"]
        self.assertEqual(task["Campaign"], {"Name": "15-1", "Mode": "normal"})
        self.assertEqual(task["Fleet"], INSTANCE["Main3"]["Fleet"])
        self.assertEqual(task["Scheduler"], {"Enable": True, "NextRun": now.strftime(hc.STAMP)})
        self.assertIs(self.instance()["Hard"]["Scheduler"]["Enable"], False)
        state = self.state_now()
        self.assertFalse(hc.open_swap(state))
        self.assertEqual(state["stages"]["1-1"], {"status": "active", "stars": 1, "seen": now.strftime(hc.STAMP)})
        self.assertEqual(state["windows"][0]["restored_at"], state["current"]["restored_at"])
        self.assertEqual(len(self.messages), 1)
        self.assertTrue(self.messages[0].endswith("Main3 back on 15-1 (quota spent, 1/3 stars)"))

    def test_running_swap_is_left_to_the_watcher(self):
        self.swap()
        self.write_log(run("01:06:01", end="01:06:20", body=[ONE_STAR]))
        self.reconcile("01:30:00")
        self.assertTrue(hc.open_swap(self.state_now()))
        self.assertEqual((self.watchers, len(self.messages)), (2, 0))

    def test_dry_run_of_an_open_swap_changes_nothing(self):
        self.swap()
        self.write_log(spent_run())
        self.reconcile("05:10:17", dry_run=True)
        self.assertEqual(self.instance()["Main3"]["Campaign"]["Name"], "1-1")
        self.assertTrue(hc.open_swap(self.state_now()))
        self.assertEqual(self.state_now()["stages"], {"1-1": {"status": "active"}})
        self.assertEqual(len(self.messages), 1)
        self.assertTrue(self.messages[0].endswith("(dry-run)"))

    def test_three_stars_move_on(self):
        self.swap()
        self.write_log(spent_run(stars=3))
        self.reconcile("05:10:17")
        self.assertEqual(self.state_now()["stages"]["1-1"]["status"], "done")
        # The quota is spent: nothing more is swapped until the next reset.
        self.reconcile("06:50:23")
        self.assertFalse(hc.open_swap(self.state_now()))
        self.assertEqual(self.state_now()["current"]["stage"], "1-1")

    def test_next_reset_takes_the_next_stage(self):
        self.swap()
        self.write_log(spent_run(stars=3))
        self.reconcile("05:10:17")
        self.write_state(dict(self.state_now(), current=dict(self.state_now()["current"], date=EVE)))
        self.reconcile("00:10:41")
        self.assertEqual(self.state_now()["current"]["stage"], "1-2")
        self.assertEqual(self.instance()["Main3"]["Campaign"]["Name"], "1-2")

    def test_nightly_stop_hands_back_what_is_left(self):
        self.swap()
        self.write_log(run("01:06:01", end="01:06:20", body=[ONE_STAR]))
        now = dt.datetime.strptime(DAY + " 23:50:19", hc.STAMP)
        del self.messages[:]
        hc.settle(CFG, self.messages.append, now)
        task = self.instance()["Main3"]
        self.assertEqual(task["Campaign"]["Name"], "15-1")
        self.assertEqual(task["Scheduler"]["NextRun"], now.strftime(hc.STAMP))
        state = self.state_now()
        self.assertEqual(state["current"]["reason"], "nightly stop")
        self.assertEqual(state["stages"]["1-1"],
                         {"status": "active", "stars": 1, "seen": now.strftime(hc.STAMP)})
        self.assertTrue(self.messages[0].endswith("Main3 back on 15-1 (nightly stop)"))
        # The stage lacked stars, so the next reset takes it again.
        self.assertEqual(hc.next_stage(state), "1-1")

    def test_a_stage_that_stopped_the_instance_is_skipped(self):
        self.swap()
        body = [line("01:06:12.100", "CRITICAL", 'Stage "1-1" is a hard mode, please prepare your fleet "1" in game'),
                line("01:06:12.300", "CRITICAL", "Request human takeover")]
        self.write_log(run("01:06:01", body=body))
        self.reconcile("05:10:17")
        state = self.state_now()
        self.assertEqual(state["stages"]["1-1"]["status"], "failed")
        self.assertIn("prepare your fleet", state["stages"]["1-1"]["reason"])
        self.assertEqual(self.instance()["Main3"]["Campaign"]["Name"], "15-1")
        self.assertTrue(self.messages[0].startswith("hard collect: Main3 back on 15-1 (stage skipped: Stage"))
        self.reconcile("00:10:41", day=EVE)
        self.assertEqual(self.state_now()["current"]["stage"], "1-2")

    def test_nothing_left_finishes_and_gives_the_hard_task_back(self):
        self.write_state(dict(self.state, order=["1-1"]))
        self.swap()
        self.write_log(spent_run(stars=3))
        self.reconcile("05:10:17")
        self.assertIs(self.instance()["Hard"]["Scheduler"]["Enable"], False)
        # The next day: nothing is left to collect.
        self.write_state(dict(self.state_now(), current=dict(self.state_now()["current"], date=EVE)))
        self.reconcile("00:10:41")
        state = self.state_now()
        self.assertIs(state["enabled"], False)
        self.assertNotIn("hard_task_enabled", state)
        self.assertEqual(self.instance()["Hard"]["Scheduler"], INSTANCE["Hard"]["Scheduler"])
        self.assertEqual((self.watchers, len(self.messages)), (1, 2))
        self.assertEqual(self.messages, ["hard collect: daily hard task enabled again",
                                         "hard collect: finished, 1 done, 0 skipped"])

    def test_a_disabled_farm_task_waits(self):
        data = json.loads(json.dumps(INSTANCE))
        data["Main3"]["Scheduler"]["Enable"] = False
        self.config.write_text(json.dumps(data), encoding="utf-8")
        self.reconcile("00:10:41")
        self.assertEqual(self.instance(), data)
        self.assertEqual(Path(hc.STATE_PATH).read_text(encoding="utf-8"), json.dumps(self.state))
        self.assertEqual(self.messages, ["hard collect: `Main3` is disabled, 1-1 waits"])

    def test_nothing_is_swapped_in_the_evening(self):
        self.reconcile("23:10:19")
        self.reconcile("20:00:00")
        self.assertEqual((self.instance(), self.messages, self.watchers), (INSTANCE, [], 0))

    def test_switching_it_off_hands_everything_back(self):
        self.swap()
        self.state = dict(self.state_now(), enabled=False)
        self.write_state()
        self.reconcile("01:00:00")
        self.assertEqual(self.instance()["Main3"]["Campaign"]["Name"], "15-1")
        self.assertIs(self.instance()["Hard"]["Scheduler"]["Enable"], True)
        self.assertNotIn("hard_task_enabled", self.state_now())
        self.assertTrue(self.messages[-1].endswith("(collection switched off)"))
        # Also when nothing was swapped at the time.
        self.state = dict(self.state_now(), hard_task_enabled=True)
        self.write_state()
        self.reconcile("01:10:00")
        self.assertNotIn("hard_task_enabled", self.state_now())

    def test_a_day_without_a_nightly_stop(self):
        # Left open from yesterday: its log decides, then today starts.
        self.swap()
        self.write_log([other("01:00:00", day=EVE)] + spent_run(day=EVE), day=EVE)
        stale = dict(self.state_now()["current"], date=EVE, swapped_at=EVE + " 00:10:41")
        self.write_state(dict(self.state_now(), current=stale, windows=[dict(stale)]))
        self.assertEqual(hc.attribute("Main3", EVE + " 01:06:30"), "HardCollect")
        self.reconcile("00:50:19")
        state = self.state_now()
        self.assertEqual(state["current"], {"date": DAY, "stage": "1-1", "swapped_at": DAY + " 00:50:19",
                                            "restored_at": None, "reason": None})
        self.assertEqual([w["restored_at"] for w in state["windows"]], [DAY + " 00:50:19", None])
        self.assertEqual(self.instance()["Main3"]["Campaign"]["Name"], "1-1")
        self.assertIn("quota spent, 1/3 stars", self.messages[0])

    def test_a_stop_inside_a_swap_is_not_the_farm_tasks(self):
        self.assertEqual(hc.attribute("Main3", DAY + " 01:00:00"), "Main3")
        self.assertEqual(hc.attribute("Main2", DAY + " 01:00:00"), "Main2")
        self.swap()
        self.assertEqual(hc.attribute("Main3", DAY + " 01:00:00"), "HardCollect")
        self.assertEqual(hc.attribute("Main3", DAY + " 00:10:40"), "Main3")
        self.write_log(spent_run())
        self.reconcile("05:10:17")
        # The window stays known to the recovery rules after the hand-back.
        self.assertEqual(hc.attribute("Main3", DAY + " 01:06:30"), "HardCollect")
        self.assertEqual(hc.attribute("Main3", DAY + " 06:00:00"), "Main3")

    def test_log_tail_reads_each_line_once(self):
        tail = hc.tail(NAME, DAY + " 00:10:41")
        self.logfile.write_text(line("00:10:00.000", "INFO", "before") + "\n" + line("01:00:00.000", "INFO", "one") + "\n" + line("01:00:01.000", "INFO", "half"), encoding="utf-8")
        self.assertEqual(tail.lines(DAY + " 23:59:59"), [line("01:00:00.000", "INFO", "one")])
        with open(str(self.logfile), "a", encoding="utf-8") as stream:
            stream.write(" written\n" + line("01:00:02.000", "INFO", "two") + "\n")
        self.assertEqual(tail.lines(DAY + " 23:59:59"), [line("01:00:01.000", "INFO", "half written"),
                                                         line("01:00:02.000", "INFO", "two")])


if __name__ == "__main__":
    unittest.main()
