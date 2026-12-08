import datetime as dt
import json
from pathlib import Path
import sys
import tempfile
import unittest
import urllib.parse
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from module.gg_modifier.maintenance import update_check as uc


class UpdateCheckTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "config").mkdir()
        (self.root / "data").mkdir()
        for change in [
            patch.object(uc, "ALAS_ROOT", str(self.root)),
            patch.object(uc, "DATA_DIR", str(self.root / "data")),
            patch.object(uc, "REPORT_PATH", str(self.root / "data" / "update_check.json")),
        ]:
            change.start()
            self.addCleanup(change.stop)

    def write_instance(self, campaigns):
        data = {}
        for task, campaign in campaigns.items():
            data[task] = {"Campaign": {"Event": campaign}}
        (self.root / "config" / "sample.json").write_text(
            json.dumps(data), encoding="utf-8"
        )

    def test_campaign_type(self):
        coalition = uc.campaign_info("coalition_20261124")
        self.assertEqual(coalition["kind"], "coalition")
        self.assertEqual(coalition["label"], "共斗")
        self.assertEqual(coalition["date"], "2026-11-24")
        event = uc.campaign_info("event_20261022_cn")
        self.assertEqual(event["kind"], "event")
        self.assertEqual(event["label"], "活动图")
        self.assertIsNone(uc.campaign_info("raid_20261124"))

    def test_current_event_uses_newest_campaign(self):
        self.write_instance({
            "Coalition": "coalition_20261124",
            "Event": "event_20261022_cn",
        })
        self.assertEqual(uc.current_event("sample")["campaign"], "coalition_20261124")
        self.write_instance({
            "Coalition": "coalition_20261124",
            "Event": "event_20261201_cn",
        })
        self.assertEqual(uc.current_event("sample")["campaign"], "event_20261201_cn")

    def test_wiki_events_filters_and_sorts(self):
        payload = {
            "query": {
                "recentchanges": [
                    {"title": "碧蓝海事局甲活动专题", "timestamp": "2026-11-25T15:12:21Z"},
                    {"title": "无关页面", "timestamp": "2026-11-25T15:13:21Z"},
                    {"title": "碧蓝海事局乙活动专题", "timestamp": "2026-11-26T15:12:21Z"},
                ]
            }
        }
        with patch.object(uc, "_get_json", return_value=payload):
            rows = uc.wiki_events()
        self.assertEqual([row["title"] for row in rows],
                         ["碧蓝海事局乙活动专题", "碧蓝海事局甲活动专题"])

    def test_check_ok_and_wiki_newer(self):
        event = uc.campaign_info("coalition_20261124")
        latest = {"title": "碧蓝海事局真理学院的转校生活动专题",
                  "timestamp": "2026-11-25T15:12:21Z", "url": "x"}
        with patch.object(uc, "current_event", return_value=event), \
                patch.object(uc, "wiki_events", return_value=[latest]):
            report = uc.check("sample")
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["config"]["label"], "共斗")
        self.assertTrue(Path(uc.REPORT_PATH).exists())

        newer = dict(latest, timestamp="2026-11-27T15:12:21Z")
        with patch.object(uc, "current_event", return_value=event), \
                patch.object(uc, "wiki_events", return_value=[newer]):
            report = uc.check("sample")
        self.assertEqual(report["status"], "wiki_newer")

    def test_check_reports_missing_config_and_wiki_errors(self):
        with patch.object(uc, "current_event", return_value=None), \
                patch.object(uc, "wiki_events", return_value=[]):
            self.assertEqual(uc.check("sample")["status"], "no_config")
        with patch.object(uc, "current_event", return_value=uc.campaign_info("event_20261022_cn")), \
                patch.object(uc, "wiki_events", side_effect=OSError("network")):
            self.assertEqual(uc.check("sample")["status"], "wiki_error")

    def write_settings(self, tasks):
        path = self.root / "config" / "gg_modifier" / "settings.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"Tasks": tasks}), encoding="utf-8")
        return path

    def read_tasks(self, path):
        return json.loads(path.read_text(encoding="utf-8"))["Tasks"]

    def test_new_coalition_resets_multiplier(self):
        settings = self.write_settings({"Coalition": True, "CoalitionSp": True, "Main": True})
        Path(uc.REPORT_PATH).write_text(
            json.dumps({"last_coalition": "coalition_20260723"}), encoding="utf-8"
        )
        event = uc.campaign_info("coalition_20261124")
        with patch.object(uc, "current_event", return_value=event), \
                patch.object(uc, "coalition_campaign", return_value="coalition_20261124"), \
                patch.object(uc, "wiki_events", return_value=[]):
            report = uc.check("sample")
        self.assertIn("reset_coalition_multiplier", report["actions"])
        self.assertEqual(report["last_coalition"], "coalition_20261124")
        tasks = self.read_tasks(settings)
        self.assertNotIn("Coalition", tasks)
        self.assertNotIn("CoalitionSp", tasks)
        self.assertTrue(tasks["Main"])

    def test_same_coalition_does_not_reset(self):
        settings = self.write_settings({"Coalition": True, "CoalitionSp": True})
        Path(uc.REPORT_PATH).write_text(
            json.dumps({"last_coalition": "coalition_20261124"}), encoding="utf-8"
        )
        event = uc.campaign_info("coalition_20261124")
        with patch.object(uc, "current_event", return_value=event), \
                patch.object(uc, "coalition_campaign", return_value="coalition_20261124"), \
                patch.object(uc, "wiki_events", return_value=[]):
            report = uc.check("sample")
        self.assertEqual(report["actions"], [])
        self.assertTrue(self.read_tasks(settings)["Coalition"])

    def test_first_run_records_baseline_without_reset(self):
        settings = self.write_settings({"Coalition": True})
        if Path(uc.REPORT_PATH).exists():  # Python 3.7 has no unlink(missing_ok)
            Path(uc.REPORT_PATH).unlink()
        event = uc.campaign_info("coalition_20261124")
        with patch.object(uc, "current_event", return_value=event), \
                patch.object(uc, "coalition_campaign", return_value="coalition_20261124"), \
                patch.object(uc, "wiki_events", return_value=[]):
            report = uc.check("sample")
        self.assertEqual(report["actions"], [])
        self.assertEqual(report["last_coalition"], "coalition_20261124")
        self.assertTrue(self.read_tasks(settings)["Coalition"])


class RerunWatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "data").mkdir()
        for change in [
            patch.object(uc, "ALAS_ROOT", str(self.root)),
            patch.object(uc, "DATA_DIR", str(self.root / "data")),
            patch.object(uc, "REPORT_PATH", str(self.root / "data" / "update_check.json")),
            patch.object(uc, "WATCH_PATH", str(self.root / "data" / "event_watch.json")),
            patch.object(uc, "I18N_PATH", str(self.root / "i18n.json")),
        ]:
            change.start()
            self.addCleanup(change.stop)

    def seed(self, since="2026-01-01"):
        Path(uc.WATCH_PATH).write_text(json.dumps({
            "events": list(uc.DEFAULT_WATCH_EVENTS),
            "watching_since": {name: since for name in uc.DEFAULT_WATCH_EVENTS},
        }), encoding="utf-8")

    def api(self, hubs=(), notices=(), texts=None, created=None):
        """Answer the wiki endpoints the watch uses."""
        def get(url, timeout=None):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if params.get("list") == ["allpages"]:
                return {"query": {"allpages": [{"title": title} for title in hubs]}}
            if params.get("list") == ["recentchanges"]:
                return {"query": {"recentchanges": [
                    {"title": title, "timestamp": "2026-12-01T12:00:00Z"}
                    for title in notices]}}
            if params.get("prop") == ["revisions"]:
                titles = params["titles"][0].split("|")
                if params.get("rvprop") == ["timestamp"]:
                    return {"query": {"pages": {
                        str(index): {"title": title, "revisions": [{"timestamp": (
                            created or {}).get(title, "2026-11-30T12:00:00Z")}]}
                        for index, title in enumerate(titles)}}}
                return {"query": {"pages": {
                    str(index): {"title": title, "revisions": [
                        {"slots": {"main": {"*": (texts or {}).get(title, "")}}}]}
                    for index, title in enumerate(titles)}}}
            raise AssertionError("unexpected request " + url)
        return get

    def watch(self, **payload):
        with patch.object(uc, "_get_json", side_effect=self.api(**payload)):
            return uc.watch_reruns()

    def test_rerun_matching_rules(self):
        self.assertTrue(uc.is_rerun_title("碧蓝海事局复刻幽影迷城活动专题", "幽影迷城"))
        self.assertTrue(uc.is_rerun_title("碧蓝海事局幽影迷城·再现活动专题", "幽影迷城"))
        self.assertFalse(uc.is_rerun_title("碧蓝海事局幽影迷城活动专题", "幽影迷城"))
        self.assertFalse(uc.is_rerun_title("碧蓝海事局复刻永夜幻光活动专题", "幽影迷城"))
        self.assertTrue(uc.opens_event(
            "1.开启限时大型活动「'''飓风与雾霭回廊'''」，活动时间3月18日维护后",
            "飓风与雾霭回廊"))
        self.assertTrue(uc.opens_event(
            '<span style="color:red;">开启限时活动「幽影迷城」</span>', "幽影迷城"))
        self.assertFalse(uc.opens_event("◆幽影迷城◆", "幽影迷城"))
        self.assertFalse(uc.opens_event("「幽影迷城」活动商店即将关闭", "幽影迷城"))
        self.assertFalse(uc.opens_event("开启限时大型活动「幽影迷城SP」", "幽影迷城"))
        self.assertFalse(uc.opens_event(
            "※限时活动「'''复刻：电气功率增幅中'''」即将上线", "幽影迷城"))

    def test_hub_and_notice_sources(self):
        self.seed()
        result = self.watch(
            hubs=["碧蓝海事局幽影迷城活动专题", "碧蓝海事局复刻幽影迷城活动专题"],
            notices=["2027年3月18日10:00港区改建", "2027年3月25日10:00港区改建"],
            texts={
                "2027年3月18日10:00港区改建":
                    "1.开启限时大型活动「'''飓风与雾霭回廊'''」\n◆复刻贩售◆",
                "2027年3月25日10:00港区改建": "◆幽影迷城◆\n◆复刻贩售◆",
            })
        self.assertEqual(result["pending"], ["幽影迷城", "飓风与雾霭回廊"])
        self.assertEqual(result["errors"], {})
        evidence = result["detections"]
        self.assertEqual(evidence["幽影迷城"]["evidence"],
                         {"wiki": ["碧蓝海事局复刻幽影迷城活动专题"]})
        self.assertEqual(evidence["飓风与雾霭回廊"]["evidence"],
                         {"announce": ["2027年3月18日10:00港区改建"]})

    def test_config_source_reads_alas_names(self):
        self.seed()
        Path(uc.I18N_PATH).write_text(json.dumps({"Campaign": {"Event": {
            "event_20260908_cn": "幽影迷城", "event_20270318_cn": "复刻幽影迷城"}}}),
            encoding="utf-8")
        result = self.watch()
        self.assertEqual(result["pending"], ["幽影迷城"])
        self.assertEqual(result["detections"]["幽影迷城"]["evidence"],
                         {"config": ["event_20270318_cn 复刻幽影迷城"]})

    def test_history_before_watching_is_ignored(self):
        """The original run and an earlier re-run must not read as a new re-run."""
        self.seed(since="2026-12-01")
        Path(uc.I18N_PATH).write_text(json.dumps({"Campaign": {"Event": {
            "event_20261022_cn": "飓风与雾霭回廊",
            "event_20261120_cn": "复刻飓风与雾霭回廊"}}}), encoding="utf-8")
        hub = "碧蓝海事局复刻飓风与雾霭回廊活动专题"
        opening = "1.开启限时大型活动「'''飓风与雾霭回廊'''」"
        payload = dict(
            hubs=[hub],
            notices=["2026年10月22日10:00港区改建", "2026年11月20日10:00港区改建"],
            texts={"2026年10月22日10:00港区改建": opening,
                   "2026年11月20日10:00港区改建": opening},
            created={hub: "2026-11-19T12:00:00Z"})
        result = self.watch(**payload)
        self.assertEqual(result["pending"], [])
        self.assertEqual(result["detections"], {})
        # Watching since before the earlier re-run, that re-run is the evidence.
        self.seed(since="2026-11-01")
        result = self.watch(**payload)
        self.assertEqual(result["pending"], ["飓风与雾霭回廊"])
        self.assertEqual(result["detections"]["飓风与雾霭回廊"]["evidence"], {
            "wiki": [hub],
            "announce": ["2026年11月20日10:00港区改建"],
            "config": ["event_20261120_cn 复刻飓风与雾霭回廊"],
        })

    def test_first_run_dates_the_watch_to_today(self):
        today = dt.date.today().isoformat()
        self.assertEqual(self.watch()["pending"], [])
        self.assertEqual(uc.load_watch()["watching_since"],
                         {name: today for name in uc.DEFAULT_WATCH_EVENTS})

    def test_reminder_persists_until_acknowledged(self):
        self.seed()
        hub = "碧蓝海事局复刻幽影迷城活动专题"
        lines = []
        with patch.object(uc, "_get_json", side_effect=self.api(hubs=[hub])):
            self.assertEqual(uc.watch_reruns(log=lines.append)["pending"], ["幽影迷城"])
            self.assertEqual(uc.watch_reruns(log=lines.append)["pending"], ["幽影迷城"])
        self.assertEqual(sum("re-run detected" in line for line in lines), 1)
        self.assertEqual(uc.acknowledge("幽影迷城"), [])
        self.assertEqual(uc.load_watch()["detections"]["幽影迷城"]["acknowledged"], [hub])
        # A later re-run of the same event is new evidence and reminds again.
        self.assertEqual(self.watch(hubs=[hub, "碧蓝海事局幽影迷城·再现活动专题"])["pending"],
                         ["幽影迷城"])
        self.assertEqual(uc.acknowledge(), [])
        self.assertEqual(self.watch(hubs=[hub, "碧蓝海事局幽影迷城·再现活动专题"])["pending"], [])

    def test_select_pool_source(self):
        """「自选轻量复刻」: a watched event joining the selectable pool."""
        page = (
            "[[2026年10月8日10:00港区改建|第一期]]可开启轻量化复刻的活动包含「起舞于天原之上」。\n"
            "[[2026年12月3日10:00港区改建|第二期]]新增：'''「响彻于天穹之音」'''\n"
            "==自选轻量复刻范围==\n"
            "| 起舞于天原之上 || 响彻于天穹之音\n")
        result = self.watch(texts={uc.SELECT_PAGE: page})
        self.assertEqual(result["pending"], [])
        self.assertEqual(uc.load_watch()["select_pool"],
                         {"幽影迷城": False, "飓风与雾霭回廊": False})
        # A later period adds a watched event; its dated line wins over the table row.
        page += ("[[2027年1月21日10:00港区改建|第三期]]新增：'''「幽影迷城」'''\n"
                 "| 起舞于天原之上 || 响彻于天穹之音 || 幽影迷城\n")
        result = self.watch(texts={uc.SELECT_PAGE: page})
        self.assertEqual(result["pending"], ["幽影迷城"])
        self.assertEqual(result["detections"]["幽影迷城"]["evidence"],
                         {"select": ["自选轻量复刻·第三期可选（2027-01-21）"]})
        self.assertTrue(uc.load_watch()["select_pool"]["幽影迷城"])

    def test_select_pool_ignores_history_and_undated_baseline(self):
        self.seed(since="2026-12-10")
        page = "[[2026年12月3日10:00港区改建|第二期]]新增：'''「飓风与雾霭回廊」'''\n"
        # Dated before watching started: baseline only.
        self.assertEqual(self.watch(texts={uc.SELECT_PAGE: page})["pending"], [])
        # An undated mention of an event that was not listed last time still counts.
        result = self.watch(texts={uc.SELECT_PAGE: page + "'''「幽影迷城」'''\n"})
        self.assertEqual(result["pending"], ["幽影迷城"])
        self.assertEqual(result["detections"]["幽影迷城"]["evidence"],
                         {"select": ["自选轻量复刻：「幽影迷城」"]})
        # The first look at an undated mention is only a baseline.
        self.seed(since="2026-12-10")
        self.assertEqual(
            self.watch(texts={uc.SELECT_PAGE: "'''「幽影迷城」'''"})["pending"], [])

    def test_source_errors_keep_previous_detections(self):
        self.seed()
        with patch.object(uc, "_get_json", side_effect=self.api(
                hubs=["碧蓝海事局复刻幽影迷城活动专题"])):
            uc.watch_reruns()
        with patch.object(uc, "_get_json", side_effect=OSError("network down")):
            result = uc.watch_reruns()
        self.assertEqual(result["pending"], ["幽影迷城"])
        self.assertEqual(list(result["errors"]), ["wiki", "select"])

    def test_reminder_wording_tells_a_re_run_from_the_selectable_pool(self):
        self.seed()
        self.assertEqual(self.watch(texts={uc.SELECT_PAGE: ""})["reminders"], [])
        page = "[[2027年1月21日10:00港区改建|第三期]]新增：'''「幽影迷城」'''\n"
        # Only the pool page mentions it: that is an offer, not a re-run.
        result = self.watch(texts={uc.SELECT_PAGE: page})
        self.assertEqual(result["reminders"], [(
            "【复刻提醒】幽影迷城 已进入自选轻量复刻可选池——首次发现 "
            f"{result['detections']['幽影迷城']['first_seen']}"
            "，依据：自选轻量复刻页：自选轻量复刻·第三期可选（2027-01-21）")])
        # A wiki re-run page makes it a real re-run, and both sources are named.
        line = self.watch(texts={uc.SELECT_PAGE: page},
                          hubs=["碧蓝海事局复刻幽影迷城活动专题"])["reminders"][0]
        self.assertTrue(line.startswith("【复刻提醒】幽影迷城 已检测到复刻——首次发现 "), line)
        self.assertLess(line.index("碧蓝海事局复刻幽影迷城活动专题"),
                        line.index("自选轻量复刻·第三期可选（2027-01-21）"))

    def test_check_updates_merges_watch_into_report(self):
        self.seed()
        with patch.object(uc, "current_event",
                          return_value=uc.campaign_info("coalition_20261124")), \
                patch.object(uc, "wiki_events", return_value=[{
                    "title": "碧蓝海事局真理学院的转校生活动专题",
                    "timestamp": "2026-11-23T12:26:21Z", "url": "x"}]), \
                patch.object(uc, "_get_json", side_effect=self.api(
                    hubs=["碧蓝海事局复刻飓风与雾霭回廊活动专题"])):
            report = uc.check_updates({"Instances": ["sample"]})
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["watch"]["pending"], ["飓风与雾霭回廊"])
        self.assertTrue(report["watch"]["reminders"][0].startswith(
            "【复刻提醒】飓风与雾霭回廊 已检测到复刻——首次发现 "))
        saved = json.loads(Path(uc.REPORT_PATH).read_text(encoding="utf-8"))
        self.assertEqual(saved["watch"]["pending"], ["飓风与雾霭回廊"])

    def test_new_pages_use_a_time_window_and_follow_pagination(self):
        first = {"query": {"recentchanges": [
            {"title": "无关页面", "timestamp": "2026-11-20T12:26:21Z"}]},
            "continue": {"rccontinue": "20261119000000|0", "continue": "-||"}}
        second = {"query": {"recentchanges": [
            {"title": "甲活动专题", "timestamp": "2026-11-25T12:26:21Z"}]}}
        seen = []

        def get(url, timeout=None):
            seen.append(urllib.parse.parse_qs(urllib.parse.urlparse(url).query))
            return first if len(seen) == 1 else second

        with patch.object(uc, "_get_json", side_effect=get):
            rows = uc.wiki_events()
        self.assertEqual([row["title"] for row in rows], ["甲活动专题"])
        self.assertIn("rcstart", seen[0])
        self.assertIn("rcend", seen[0])
        self.assertEqual(seen[1]["rccontinue"], ["20261119000000|0"])
