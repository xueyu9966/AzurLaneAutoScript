#!/usr/bin/env python3
"""ALAS x GameGuardian multiplier control panel.

Local-only web UI (127.0.0.1) for:
  * editing the gg_modifier.json settings shared with the ALAS hook
  * switching mode: always_on / always_off / auto (per task)
  * immediate apply / restore
  * live status: game PID, current memory state, ALAS current task

Run:  python server.py [--port 22333]
"""
import argparse
import bisect
import datetime as dt
import glob
import hashlib
import http.client
import io
import json
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.parse
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PANEL_DIR = os.path.dirname(os.path.abspath(__file__))
MODULE_DIR = os.path.dirname(PANEL_DIR)
ALAS_ROOT = os.path.abspath(os.path.join(MODULE_DIR, "..", ".."))
sys.path.insert(0, MODULE_DIR)
import alas_gg  # noqa: E402
from task_rules import is_sensitive  # noqa: E402

try:
    import resources as gg_resources  # noqa: E402
except Exception:
    gg_resources = None

DEFAULT_CONFIG_PATH = os.path.join(ALAS_ROOT, "config", "gg_modifier", "settings.json")
DEFAULT_LOG_DIR = os.path.join(ALAS_ROOT, "log")
DEFAULT_ALAS_PORT = 22267
DEFAULT_PORT = 22333

DEFAULT_TASKS_ON = [
    "Main", "Main2", "Main3",
    "Event", "Event2", "EventA", "EventB", "EventC", "EventD", "EventSp",
]

DEFAULT_CONFIG = {
    "version": 4,
    "Enable": True,
    "Mode": "auto",  # always_on | always_off | auto（按任务开关）
    "Multiplier": 555,
    "Tasks": {name: True for name in DEFAULT_TASKS_ON},
    "Instance": "",
    "Serial": "",
    # Audit only: log decisions, never write memory.
    "DryRun": False,
    # Always restore sensitive tasks even if they are enabled in Tasks.
    "ProtectSensitive": True,
}

TASK_GROUPS = {
    "出战/活动": [
        "Main", "Main2", "Main3", "Event", "Event2",
        "EventA", "EventB", "EventC", "EventD", "EventSp",
        "Raid", "RaidDaily", "GemsFarming", "Coalition", "CoalitionSp",
        "WarArchives", "Hospital", "EventShop",
    ],
    "日常/其他": [
        "Exercise", "Daily", "Hard", "Commission", "Research", "Dorm",
        "Meowfficer", "Guild", "Reward", "ShopFrequent", "ShopOnce",
        "Tactical", "Freebies", "Minigame", "PrivateQuarters",
        "Awaken", "Shipyard", "Gacha", "EventStory",
        "IslandProduction", "IslandOrder", "IslandTransport", "IslandFreebie",
        "IslandCollect", "IslandSeasonTask", "IslandBusiness", "IslandProductionPlanner",
    ],
    "大世界": [
        "OpsiAshAssist", "OpsiAshBeacon", "OpsiExplore", "OpsiShop",
        "OpsiVoucher", "OpsiDaily", "OpsiObscure", "OpsiMonthBoss",
        "OpsiAbyssal", "OpsiArchive", "OpsiStronghold",
        "OpsiMeowfficerFarming", "OpsiHazard1Leveling", "OpsiCrossMonth",
    ],
}

# Scheduler task groups shown as quick switches.  These control the ALAS
# instance's Scheduler.Enable flags, not the GG modifier whitelist above.
SCHEDULE_GROUPS = [
    {"id": "farm", "label": "出击", "tasks": ["Main", "Main2", "Main3", "GemsFarming"]},
    {"id": "event", "label": "活动", "tasks": [
        "Coalition", "Event", "Event2", "Raid", "Hospital", "EventShop", "WarArchives",
    ]},
    {"id": "event_daily", "label": "活动每日", "tasks": [
        "CoalitionSp", "EventA", "EventB", "EventC", "EventD", "EventSp", "RaidDaily",
    ]},
]
_SCHEDULE_GROUP_BY_ID = {group["id"]: group for group in SCHEDULE_GROUPS}
_TASK_GROUP_LOCK = threading.Lock()

AUTO_FARM_PATH = os.path.join(alas_gg.DATA_DIR, "auto_farm.json")
AUTO_FARM_NEAR = 23000
AUTO_FARM_STOP = 18000
AUTO_FARM_STOP_EVENT = 20000
AUTO_FARM_TASKS = ("Main", "Main2")
AUTO_FARM_MAX_AGE = 7200
AUTO_FARM_OIL_MAX = 25000
# Seconds between the monitor's own looks at the farm state.
AUTO_FARM_POLL = 30
_AUTO_FARM_EVENT = threading.Event()
_AUTO_FARM_LOCK = threading.Lock()

# original task name -> localized name (loaded from ALAS i18n)
TASK_DISPLAY = {}
# normalized original/display name -> original task name
TASK_ALIASES = {}


def _norm_task(name):
    return str(name).strip().lower().replace("_", "").replace(" ", "")


def resolve_task(name):
    name = str(name).strip()
    return TASK_ALIASES.get(_norm_task(name), name)


def load_task_names(config_path):
    """Load Task.<name>.name from ALAS zh-CN i18n next to the config dir."""
    global TASK_DISPLAY, TASK_ALIASES
    TASK_DISPLAY = {}
    TASK_ALIASES = {}
    root = os.path.dirname(os.path.abspath(config_path))
    for _ in range(6):
        if os.path.isdir(os.path.join(root, "module", "config", "i18n")):
            break
        parent = os.path.dirname(root)
        if parent == root:
            break
        root = parent
    candidates = [
        os.path.join(root, "module", "config", "i18n", "zh-CN.json"),
        os.path.join(root, "module", "config", "i18n", "zh_CN.json"),
    ]
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        task = data.get("Task", {}) if isinstance(data, dict) else {}
        if isinstance(task, dict):
            for key, val in task.items():
                display = val.get("name") if isinstance(val, dict) else None
                TASK_DISPLAY[key] = display or key
                TASK_ALIASES[_norm_task(key)] = key
                if display:
                    TASK_ALIASES[_norm_task(display)] = key
        break

RE_START = re.compile(r"Scheduler: Start task `([^`]+)`")
RE_END = re.compile(r"Scheduler: End task `([^`]+)`")
RE_WAIT = re.compile(r"Wait until (.+?) for task `([^`]+)`")

_ACTION_LOCK = threading.Lock()


def _save_state_file(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _plog(message):
    """Small panel-side log (stdout is discarded when started by ALAS)."""
    try:
        path = os.path.join(alas_gg.DATA_DIR, "panel.log")
        if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
            os.replace(path, path + ".1")
        with open(path, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + message + "\n")
    except OSError:
        pass


# ---------------- resource snapshots ----------------
_RES_CACHE = {}
_RES_TIMES = {}
_RES_OFFSETS = {}
_RES_LOCK = threading.RLock()
_RES_MIN_INTERVAL = 60
_RES_WINDOW_HOURS = 48


def _resource_cutoff():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() - _RES_WINDOW_HOURS * 3600))


def _res_index(record, cache, by_value):
    if record.get("oil", 0) > 25000:
        return
    cache.setdefault(record["config"], []).append(record)
    key = (record["config"], record["oil"], record["coin"])
    stamp = gg_resources.parse_time(record["time"])
    bisect.insort(by_value.setdefault(key, []), stamp)


def _res_append(record):
    if record["oil"] <= 0 or record["coin"] <= 0:
        return False
    stamp = gg_resources.parse_time(record["time"])
    key = (record["config"], record["oil"], record["coin"])
    with _RES_LOCK:
        times = _RES_TIMES.get(key, [])
        pos = bisect.bisect_left(times, stamp)
        for other in times[max(0, pos - 1):pos + 1]:
            if abs((stamp - other).total_seconds()) < _RES_MIN_INTERVAL:
                return False
        if not gg_resources.append_record(record):
            raise OSError("could not persist resource sample")
        _res_index(record, _RES_CACHE, _RES_TIMES)
        return True


def _res_reload():
    global _RES_CACHE, _RES_TIMES
    cache, by_value = {}, {}
    for row in gg_resources.load_window(_resource_cutoff()):
        _res_index(row, cache, by_value)
    with _RES_LOCK:
        _RES_CACHE, _RES_TIMES = cache, by_value


def _res_tail(log_dir):
    cutoff = _resource_cutoff()
    added = 0
    paths = gg_resources.log_files(days=2, log_dir=log_dir)
    for expired in set(_RES_OFFSETS).difference(paths):
        del _RES_OFFSETS[expired]
    for path in paths:
        try:
            with open(path, "rb") as stream:
                stat = os.fstat(stream.fileno())
                identity = (stat.st_dev, stat.st_ino)
                previous, offset, pending = _RES_OFFSETS.get(path, (None, 0, {}))
                if identity != previous or stat.st_size < offset:
                    offset, pending = 0, {}
                if stat.st_size == offset:
                    continue
                stream.seek(offset)
                name = gg_resources.config_from_path(path)
                for end, text in gg_resources.log_blocks(stream):
                    # Commit the offset and unmatched OCR half together only after
                    # the entire block is durable. A failed write can be retried.
                    pending = pending.copy()
                    for row in gg_resources.parse_log_text(text, name, pending):
                        if row["time"] >= cutoff and _res_append(row):
                            added += 1
                    _RES_OFFSETS[path] = (identity, end, pending)
        except FileNotFoundError:
            continue
    return added


def _resource_loop(log_dir):
    if gg_resources is None:
        return
    next_reload = 0
    while True:
        try:
            if time.monotonic() >= next_reload:
                _res_reload()
                next_reload = time.monotonic() + 60
            _res_tail(log_dir)
        except Exception as error:
            _plog("resources: {}".format(error))
        time.sleep(10)


def resource_state(config_name=None):
    with _RES_LOCK:
        rows = list(_RES_CACHE.get(config_name, []))
    cutoff = _resource_cutoff()
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    recent = sorted((r for r in rows if cutoff <= r["time"] <= now), key=lambda r: r["time"])
    bounds = {}
    if recent:
        for key in ("oil", "coin"):
            values = [int(r[key]) for r in recent]
            bounds[key] = [min(values), max(values)]
    return {
        "latest": max((r for r in rows if r["time"] <= now), key=lambda r: r["time"], default=None),
        "samples": recent[-200:],
        "count": len(recent),
        "range": bounds,
        "window_hours": _RES_WINDOW_HOURS,
    }


# ---------------- config ----------------
def load_config(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError):
        data = {"Enable": False, "DryRun": True}
    if not isinstance(data, dict):
        data = {"Enable": False, "DryRun": True}
    return normalize_config(data)


def normalize_config(data):
    cfg = dict(DEFAULT_CONFIG)
    if isinstance(data, dict):
        for k in cfg:
            if k in data:
                cfg[k] = data[k]
    cfg["Enable"] = bool(cfg.get("Enable", True))
    cfg["DryRun"] = bool(cfg.get("DryRun", False))
    cfg["ProtectSensitive"] = bool(cfg.get("ProtectSensitive", True))
    if cfg.get("Mode") not in ("always_on", "always_off", "auto"):
        cfg["Mode"] = "auto"
    try:
        cfg["Multiplier"] = float(cfg.get("Multiplier", 555))
        if cfg["Multiplier"] <= 0:
            cfg["Multiplier"] = 555.0
    except (TypeError, ValueError):
        cfg["Multiplier"] = 555.0

    # New schema: {"Tasks": {"Main": true, ...}}.  Migrate the old
    # RestoreTasks/ApplyTasks schema when Tasks is absent.
    raw_tasks = data.get("Tasks") if isinstance(data, dict) else None
    tasks = {}
    if isinstance(raw_tasks, dict):
        for key, value in raw_tasks.items():
            if value:
                tasks[resolve_task(key)] = True
    else:
        for item in (data.get("ApplyTasks") or []) if isinstance(data, dict) else []:
            if isinstance(item, str):
                tasks[resolve_task(item)] = True
        # RestoreTasks entries are off by default and can be omitted.
    cfg["Tasks"] = tasks
    cfg["Instance"] = str(cfg.get("Instance") or "").strip()
    cfg["Serial"] = str(cfg.get("Serial") or "").strip()
    return cfg


def save_config(path, data):
    cfg = normalize_config(data)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return cfg


# ---------------- status ----------------
def port_open(port, timeout=0.3):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def list_instances(config_path):
    """ALAS config names (files under ./config, excluding templates/mods)."""
    config_dir = os.path.dirname(os.path.dirname(os.path.abspath(config_path)))
    out = []
    try:
        for f in os.listdir(config_dir):
            name, ext = os.path.splitext(f)
            if ext != ".json" or "." in name or name.startswith("template"):
                continue
            out.append(name)
    except OSError:
        pass
    return sorted(out)


def _instance_config_path(config_path, config_name):
    config_dir = os.path.dirname(os.path.dirname(os.path.abspath(config_path)))
    return os.path.join(config_dir, f"{config_name}.json")


def _load_instance_config(path):
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("instance config is not an object")
    return data


def _write_instance_config(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".gg-panel.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _scheduler_enabled(data, task):
    entry = data.get(task)
    scheduler = entry.get("Scheduler") if isinstance(entry, dict) else None
    return bool(isinstance(scheduler, dict) and scheduler.get("Enable") is True)


def pause_schedule_group(config_path, config_name, group_id):
    """Disable every task in one scheduler group (one-way pause)."""
    group = _SCHEDULE_GROUP_BY_ID.get(str(group_id))
    if group is None:
        return False, "未知任务组"
    if not config_name or config_name not in list_instances(config_path):
        return False, "实例不存在"
    path = _instance_config_path(config_path, config_name)
    with _TASK_GROUP_LOCK:
        try:
            data = _load_instance_config(path)
        except (OSError, ValueError) as error:
            return False, f"读取实例配置失败: {error}"
        existing = [task for task in group["tasks"] if isinstance(data.get(task), dict)]
        if not existing:
            return False, "实例中没有该组任务"
        for task in existing:
            entry = data[task]
            scheduler = entry.setdefault("Scheduler", {})
            if not isinstance(scheduler, dict):
                scheduler = {}
                entry["Scheduler"] = scheduler
            scheduler["Enable"] = False
        try:
            _write_instance_config(path, data)
        except OSError as error:
            return False, f"写入实例配置失败: {error}"
        _plog("paused group {}/{}: {}".format(config_name, group["id"], existing))
        return True, "已暂停：" + "、".join(existing)


_SERIAL_CACHE = {}


def instance_device(config_path, config_name):
    """Return (serial or None, package) from the ALAS instance config."""
    config_dir = os.path.dirname(os.path.dirname(os.path.abspath(config_path)))
    serial = None
    package = "com.bilibili.azurlane"
    try:
        with open(os.path.join(config_dir, f"{config_name}.json"), "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
        emu = data.get("Alas", {}).get("Emulator", {}) if isinstance(data.get("Alas"), dict) else {}
        if not emu:
            emu = data.get("Emulator", {}) if isinstance(data.get("Emulator"), dict) else {}
        s = emu.get("Serial")
        p = emu.get("PackageName")
        if s and s != "auto":
            serial = s
        if p and p != "auto":
            package = p
    except (OSError, ValueError):
        pass
    if not serial:
        # Fall back to the serial ALAS actually used, parsed from its log.
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(config_path))))
        log_dir = os.path.join(root, "log")
        try:
            files = [
                f for f in glob.glob(os.path.join(log_dir, f"*_{config_name}.txt"))
                if not os.path.basename(f).endswith("_gui.txt")
            ]
            if files:
                path = max(files, key=os.path.getmtime)
                key = (path, os.path.getmtime(path))
                if key in _SERIAL_CACHE:
                    serial = _SERIAL_CACHE[key]
                else:
                    size = os.path.getsize(path)
                    with open(path, "rb") as f:
                        head = f.read(256 * 1024)
                        tail = b""
                        if size > 256 * 1024:
                            f.seek(max(0, size - 2 * 1024 * 1024))
                            tail = f.read()
                    text = (head + b"\n" + tail).decode("utf-8", errors="replace")
                    matches = re.findall(r"\[AdbDevice\]\s*AdbDevice\(serial=([^)\s]+)\)", text)
                    serial = matches[-1] if matches else None
                    _SERIAL_CACHE[key] = serial
                    if len(_SERIAL_CACHE) > 20:
                        _SERIAL_CACHE.clear()
                        _SERIAL_CACHE[key] = serial
        except OSError:
            pass
    return serial, package


def latest_log(log_dir, config_name=None):
    pattern = f"*_{config_name}.txt" if config_name else "*.txt"
    files = [
        f for f in glob.glob(os.path.join(log_dir, pattern))
        if not os.path.basename(f).endswith("_gui.txt")
    ]
    if not files:
        return None
    return max(files, key=os.path.getmtime)


_SCHED_CACHE = {"path": None, "time": 0.0, "value": None}


def scheduler_running(log_dir, config_name=None, fresh=False):
    """True if some process holds that instance's scheduler log file open."""
    try:
        import psutil
    except Exception:
        return None
    path = latest_log(log_dir, config_name)
    if not path:
        return None
    target = os.path.abspath(path)
    now = time.time()
    if not fresh and _SCHED_CACHE["path"] == target and now - _SCHED_CACHE["time"] < 20:
        return _SCHED_CACHE["value"]
    found = False
    for proc in psutil.process_iter(["pid", "name"]):
        if (proc.info.get("name") or "").lower() not in ("python.exe", "python", "python3"):
            continue
        try:
            for f in proc.open_files():
                if os.path.abspath(f.path) == target:
                    found = True
                    break
        except Exception:
            continue
        if found:
            break
    _SCHED_CACHE.update(path=target, time=now, value=found)
    return found


def running_instances(log_dir, config_names):
    """One psutil pass: which instances' logs are held open."""
    try:
        import psutil
    except Exception:
        return None
    held = set()
    for proc in psutil.process_iter(["pid", "name"]):
        if (proc.info.get("name") or "").lower() not in ("python.exe", "python", "python3"):
            continue
        try:
            for f in proc.open_files():
                held.add(os.path.abspath(f.path))
        except Exception:
            continue
    out = []
    for name in config_names:
        path = latest_log(log_dir, name)
        if path and os.path.abspath(path) in held:
            out.append(name)
    return out


def latest_instance(log_dir, config_names):
    best = None
    for name in config_names:
        path = latest_log(log_dir, name)
        if not path:
            continue
        mtime = os.path.getmtime(path)
        if best is None or mtime > best[1]:
            best = (name, mtime)
    return best[0] if best else (config_names[0] if config_names else None)


def log_revision(log_dir, state):
    if state.get("log"):
        try:
            stat = os.stat(os.path.join(log_dir, state["log"]))
            return (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        except OSError:
            pass
    return None


def _scheduler_edge(stream, size, state):
    # Most recent complete edge, without allocating the entire log tail or
    # letting the previous wait leak into a later task. Bound scans on noisy logs.
    pos, fragment = size, b""
    floor = max(0, size - 2 * 1024 * 1024)
    while pos > floor:
        n = min(16384, pos - floor)
        pos -= n
        stream.seek(pos)
        chunk = stream.read(n) + fragment
        if pos + n == size:
            chunk = chunk[:chunk.rfind(b"\n") + 1]
        lines = chunk.split(b"\n")
        fragment = lines.pop(0) if pos else b""
        if len(fragment) > 16384:
            fragment = b""
        for raw in reversed(lines):
            if b"Scheduler: " not in raw and b"Wait until " not in raw:
                continue
            line = raw.decode("utf-8", errors="replace")
            start = RE_START.search(line)
            wait = RE_WAIT.search(line)
            if start:
                state["task"] = start.group(1)
                state["task_started_at"] = line[:23]
            elif wait:
                state["waiting"] = {"until": wait.group(1), "task": wait.group(2)}
            else:
                ended = RE_END.search(line)
                if not ended:
                    continue
                state["last_task"] = ended.group(1)
            state["edge_at"] = line[:23]
            return


def alas_state(log_dir, port, config_name=None):
    webui = port_open(port)
    # Prefer the owning scheduler for display. The independent process check
    # stays in place for guard decisions and as a fallback during startup.
    sched = _instance_alive(config_name) if config_name else None
    if sched is None:
        sched = scheduler_running(log_dir, config_name)
    state = {
        "running": webui if sched is None else sched,
        "webui": webui,
        "scheduler_known": sched is not None,
        "task": None,
        "waiting": None,
        "last_task": None,
        "log": None,
    }
    path = latest_log(log_dir, config_name)
    if not path:
        return state
    state["log"] = os.path.basename(path)
    try:
        with open(path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            state["_revision"] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            _scheduler_edge(stream, stat.st_size, state)
    except OSError:
        return state
    if sched is False:
        # Scheduler stopped: do not present the stale task as currently running.
        state["last_task"] = state["task"] or state["last_task"] or (
            state["waiting"]["task"] if state["waiting"] else None
        )
        state["task"] = None
        state["waiting"] = None
    return state


def memory_state(pid, multiplier, config_name=None):
    out = {
        "mode": "unknown", "value": None, "count": 0, "values": None,
        "cached": False, "task": None, "error": None,
    }
    cache = alas_gg.load_json(alas_gg.CACHE_PATH, {})
    addrs = cache.get("addresses") or []
    out["count"] = len(addrs)

    # Prefer the state file written by the task hook: no adb reads while polling.
    state = alas_gg.load_json(os.path.join(alas_gg.DATA_DIR, "state.json"), {})
    entry = None
    if config_name and isinstance(state, dict) and isinstance(state.get(config_name), dict):
        cand = state[config_name]
        if cand.get("pid") != pid:
            out["reason"] = "pid_changed"
            return out
        entry = cand
    else:
        best = None
        for value in (state.values() if isinstance(state, dict) else []):
            if not isinstance(value, dict) or value.get("pid") != pid:
                continue
            if best is None or str(value.get("time", "")) > str(best.get("time", "")):
                best = value
        entry = best
    if entry:
        out["cached"] = True
        out["task"] = entry.get("task")
        out["reported_at"] = entry.get("time")
        out["error"] = entry.get("error") or entry.get("guard_error")
        state_mode = entry.get("mode")
        if state_mode == "pending":
            out["mode"] = "pending"
            out["value"] = entry.get("value", multiplier)
            return out
        if state_mode == "error":
            out["mode"] = "error"
            out["value"] = entry.get("value", multiplier)
            return out
        cache_value = None
        if cache.get("pid") == pid:
            try:
                cache_value = float(cache.get("value"))
            except (TypeError, ValueError):
                cache_value = None
        if cache_value is not None:
            cache_mode = (
                "applied" if abs(cache_value - float(multiplier)) < 1e-9
                else "restored" if abs(cache_value - 1.0) < 1e-9
                else None
            )
            if cache_mode and state_mode in ("applied", "restored") and cache_mode != state_mode:
                # State file and address cache disagree; do not claim a clean state.
                out["mode"] = "mixed"
                out["value"] = cache_value
                return out
        if state_mode == "applied":
            out["mode"] = "applied"
            out["value"] = entry.get("value", multiplier)
        elif state_mode == "restored":
            out["mode"] = "restored"
            out["value"] = 1.0
        return out

    if cache.get("pid") == pid and addrs:
        out["cached"] = True
        try:
            value = float(cache.get("value"))
        except (TypeError, ValueError):
            value = None
        if value is not None and abs(value - float(multiplier)) < 1e-9:
            out["mode"] = "applied"
            out["value"] = float(multiplier)
        elif value is not None and abs(value - 1.0) < 1e-9:
            out["mode"] = "restored"
            out["value"] = 1.0
    return out


_PID_CACHE = {}
_PID_TTL = 5.0


def game_pid(serial, package):
    """Cached game PID: avoid an adb shell round-trip on every panel poll."""
    key = (serial, package)
    now = time.monotonic()
    hit = _PID_CACHE.get(key)
    if hit and now - hit[0] < _PID_TTL:
        return hit[1]
    try:
        pid = alas_gg.MemPatcher(serial=serial, package=package).get_pid()
    except Exception:
        pid = None
    if len(_PID_CACHE) >= 16:
        _PID_CACHE.clear()
    _PID_CACHE[key] = (now, pid)
    return pid


def get_state(config_path, log_dir, alas_port, config_name=None, compact=False):
    cfg = load_config(config_path)
    instances = list_instances(config_path)

    if not config_name:
        bound = cfg.get("Instance") or ""
        if bound and bound in instances:
            config_name = bound
        else:
            config_name = latest_instance(log_dir, instances)

    serial, package = (
        instance_device(config_path, config_name)
        if config_name
        else (None, "com.bilibili.azurlane")
    )
    pid = game_pid(serial or alas_gg.DEFAULT_SERIAL, package)
    sched = alas_state(log_dir, alas_port, config_name)
    mem = memory_state(pid, float(cfg["Multiplier"]), config_name) if pid else {
        "mode": "unknown", "value": None, "count": 0, "values": None, "cached": False,
        "reason": "pid_unavailable",
    }
    # The on-disk state and the scheduler log are separate writers. Check
    # the edge again if the log advanced during this short sampling window.
    if sched.get("_revision") != log_revision(log_dir, sched):
        after = alas_state(log_dir, alas_port, config_name)
        if (after.get("edge_at"), after["task"]) != (sched.get("edge_at"), sched["task"]):
            after["crossed_edge"] = True
        sched = after
    sched.pop("_revision", None)
    if compact:
        return {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "selected": config_name,
                "memory": mem, "alas": sched, "config": cfg, "game": {"pid": pid}}
    return {
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "config": cfg,
        "config_path": config_path,
        "instances": instances,
        "selected": config_name,
        "instance_serial": serial,
        "game": {
            "running": pid is not None,
            "pid": pid,
            "serial": serial or alas_gg.DEFAULT_SERIAL,
        },
        "memory": mem,
        "alas": sched,
        "protected_tasks": sorted(t for t in set(TASK_DISPLAY).union(
            cfg.get("Tasks", {}), *(tasks for tasks in TASK_GROUPS.values())) if is_sensitive(t)),
        "resources": resource_state(config_name),
        "task_groups": TASK_GROUPS,
        "task_names": TASK_DISPLAY,
    }


# ---------------- actions ----------------
def do_action(action, config_path, config_name=None):
    cfg = load_config(config_path)
    if action not in ("apply", "restore"):
        return False, "未知的手动操作"
    if cfg.get("DryRun"):
        _plog("dry-run: skipped manual {}".format(action))
        return True, "试运行已记录，本次手动操作未写入设备"
    value = float(cfg["Multiplier"])
    serial, package = (
        instance_device(config_path, config_name)
        if config_name
        else (None, "com.bilibili.azurlane")
    )
    serial = serial or alas_gg.DEFAULT_SERIAL

    # Short-circuit when already in the requested state.
    try:
        probe = alas_gg.MemPatcher(serial=serial, package=package)
        pid = probe.get_pid()
        mem = memory_state(pid, value, config_name)
        if action == "apply" and mem["mode"] == "applied":
            return True, f"已经是修改状态（{value:g}）"
        if action == "restore" and mem["mode"] == "restored":
            return True, "已经是未修改状态（1.0）"
    except Exception:
        pass

    buf = io.StringIO()
    with _ACTION_LOCK:
        if load_config(config_path).get("DryRun"):
            _plog("dry-run: skipped queued manual {}".format(action))
            return True, "试运行已记录，本次手动操作未写入设备"
        p = alas_gg.MemPatcher(serial=serial, package=package)
        try:
            if action == "apply":
                with redirect_stdout(buf):
                    code = alas_gg.cmd_apply(p, value, False)
            elif action == "restore":
                with redirect_stdout(buf):
                    code = alas_gg.cmd_restore(p, value, False)
            else:
                return False, f"unknown action: {action}"
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"
    text = buf.getvalue().strip()
    if code == 0:
        try:
            pid = p.get_pid()
            state_path = os.path.join(alas_gg.DATA_DIR, "state.json")
            data = alas_gg.load_json(state_path, {})
            data[config_name or "panel"] = {
                "pid": pid,
                "serial": serial,
                "mode": "applied" if action == "apply" else "restored",
                "value": value,
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "task": "manual",
                "desired": action,
                "manual": True,
            }
            _save_state_file(state_path, data)
        except Exception:
            pass
    return code == 0, text or f"exit code {code}"


# ---------------- orphan cleanup ----------------
def _process_alive(pid, create_time=None):
    """True/False, or None when psutil is unavailable."""
    try:
        import psutil
    except Exception:
        return None
    try:
        proc = psutil.Process(int(pid))
        if not proc.is_running():
            return False
        if create_time:
            return abs(proc.create_time() - float(create_time)) < 2.0
        return True
    except Exception:
        return False


def orphan_guard_once(config_path, log_dir):
    """Restore values left behind by a scheduler that was hard-killed.

    State entries written by the task hook carry task_pid/task_ctime.  A manual
    apply from the panel has no task_pid and is intentionally left alone.
    """
    try:
        import psutil  # noqa: F401
    except Exception:
        return
    state_path = os.path.join(alas_gg.DATA_DIR, "state.json")
    state = alas_gg.load_json(state_path, {})
    if not isinstance(state, dict):
        return
    cfg = load_config(config_path)
    if cfg.get("DryRun"):
        return
    for name, entry in list(state.items()):
        if not isinstance(entry, dict):
            continue
        if entry.get("manual"):
            continue
        if entry.get("mode") not in ("applied", "pending", "error"):
            continue
        task_pid = entry.get("task_pid")
        if not task_pid:
            continue
        alive = _process_alive(task_pid, entry.get("task_ctime"))
        if alive is None or alive:
            continue
        # A new scheduler for the same instance may already own the state.
        if scheduler_running(log_dir, name) is not False:
            continue

        serial, package = instance_device(config_path, name)
        serial = serial or alas_gg.DEFAULT_SERIAL
        try:
            value = float(entry.get("value") or cfg.get("Multiplier") or 555)
        except (TypeError, ValueError):
            value = float(cfg.get("Multiplier") or 555)

        with _ACTION_LOCK:
            if load_config(config_path).get("DryRun"):
                return
            p = alas_gg.MemPatcher(serial=serial, package=package)
            try:
                pid = p.get_pid()
            except Exception:
                entry.update({
                    "mode": "restored", "value": value, "pid": 0,
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "guard": "game_not_running",
                })
                entry.pop("guard_error", None)
                _save_state_file(state_path, state)
                _plog(f"orphan cleanup {name}: game not running")
                continue

            if entry.get("pid") in (None, 0) or entry.get("pid") != pid:
                # A new game process starts with 1.0; the old modification is gone.
                entry.update({
                    "mode": "restored", "value": value, "pid": pid,
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "guard": "game_restarted",
                })
                entry.pop("guard_error", None)
                _save_state_file(state_path, state)
                _plog(f"orphan cleanup {name}: game restarted")
                continue

            try:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    code = alas_gg.cmd_restore(p, value, False)
                ok = code == 0
                if not ok and code == 1:
                    # cmd_restore found no modified values.  Confirm that the
                    # targets are actually at 1.0 before claiming success.
                    addrs = alas_gg.cache_valid(p, pid, 1.0)
                    if not addrs:
                        addrs = p.scan(pid, anchor=0.0001, target=1.0)
                    if addrs:
                        alas_gg.save_json(
                            alas_gg.CACHE_PATH,
                            {
                                "pid": pid, "value": 1.0,
                                "addresses": addrs, "time": time.time(),
                            },
                        )
                        ok = True
                if ok:
                    entry.update({
                        "mode": "restored", "value": value, "pid": pid,
                        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "guard": "orphan_cleanup",
                    })
                    entry.pop("guard_error", None)
                    _save_state_file(state_path, state)
                    last = (buf.getvalue().strip().splitlines() or ["ok"])[-1]
                    _plog(f"orphan cleanup {name}: {last}")
                else:
                    entry["guard_error"] = (
                        buf.getvalue().strip() or f"restore exit code {code}"
                    )
                    _save_state_file(state_path, state)
                    _plog(f"orphan cleanup {name} failed: {entry['guard_error']}")
            except Exception as e:
                entry["guard_error"] = f"{type(e).__name__}: {e}"
                _save_state_file(state_path, state)
                _plog(f"orphan cleanup {name} error: {entry['guard_error']}")


def code_fingerprint():
    """Hash of the panel's own code as it is on disk."""
    digest = hashlib.sha1()
    for name in ("panel/server.py", "alas_gg.py", "resources.py", "task_rules.py"):
        try:
            with open(os.path.join(MODULE_DIR, *name.split("/")), "rb") as stream:
                digest.update(name.encode("utf-8"))
                digest.update(stream.read())
        except OSError:
            pass
    return digest.hexdigest()


def _guard_loop(config_path, log_dir):
    code = code_fingerprint()
    while True:
        try:
            orphan_guard_once(config_path, log_dir)
            if code_fingerprint() != code:
                # The ALAS WebUI brings the panel back within a minute, so a
                # deployed fix does not wait for someone to restart it by hand.
                _plog("panel code changed on disk, restarting")
                os._exit(0)
        except Exception as e:
            _plog(f"orphan guard error: {type(e).__name__}: {e}")
        time.sleep(60)


def _load_auto_farm():
    default = {"active": False, "armed": True, "tasks": [], "last_oil": None}
    try:
        with open(AUTO_FARM_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        return default
    if not isinstance(data, dict):
        return default
    for key, value in default.items():
        data.setdefault(key, value)
    return data


def _save_auto_farm(state):
    os.makedirs(os.path.dirname(AUTO_FARM_PATH), exist_ok=True)
    _save_state_file(AUTO_FARM_PATH, state)


def _latest_oil(instance):
    latest = (resource_state(instance) or {}).get("latest")
    if not isinstance(latest, dict):
        return None, None
    try:
        oil = int(latest.get("oil") or 0)
    except (TypeError, ValueError):
        return None, None
    try:
        age = time.time() - time.mktime(
            time.strptime(str(latest.get("time")), "%Y-%m-%d %H:%M:%S")
        )
    except (TypeError, ValueError):
        age = None
    return oil, age


def auto_farm_stop_threshold():
    """20k on an event-update day, otherwise 18k."""
    path = os.path.join(alas_gg.DATA_DIR, "update_check.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            report = json.load(f)
    except (OSError, ValueError):
        report = {}
    if not isinstance(report, dict):
        report = {}
    today = time.strftime("%Y-%m-%d")
    dates = set()
    wiki = report.get("wiki")
    if isinstance(wiki, dict):
        dates.add(str(wiki.get("timestamp") or "")[:10])
    config = report.get("config")
    if isinstance(config, dict):
        dates.add(str(config.get("date") or ""))
    return AUTO_FARM_STOP_EVENT if today in dates else AUTO_FARM_STOP


def auto_farm_next_stop_time():
    now = dt.datetime.now()
    stop = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if now >= stop:
        stop += dt.timedelta(days=1)
    return stop.strftime("%Y-%m-%d %H:%M:%S")


def _auto_farm_instance(config_path, config_name, log_dir):
    if not config_name:
        cfg = load_config(config_path)
        instances = list_instances(config_path)
        config_name = cfg.get("Instance") or latest_instance(log_dir, instances)
    return config_name


def _disable_auto_farm_tasks(data, tasks):
    for task in tasks:
        entry = data.get(task)
        if not isinstance(entry, dict):
            continue
        scheduler = entry.setdefault("Scheduler", {})
        if not isinstance(scheduler, dict):
            scheduler = {}
            entry["Scheduler"] = scheduler
        scheduler["Enable"] = False


def _instance_alive(config_name):
    """Ask the ALAS control API whether this scheduler instance is alive."""
    connection = http.client.HTTPConnection("127.0.0.1", 22334, timeout=1.5)
    try:
        connection.request("GET", "/status")
        response = connection.getresponse()
        if response.status != 200:
            return None
        data = json.loads(response.read(65536))
        if data.get("ok") is not True:
            return None
        value = (data.get("instances") or {}).get(config_name, {}).get("alive")
        return value if isinstance(value, bool) else None
    except Exception:
        return None
    finally:
        connection.close()


def auto_farm_check(config_path, config_name, log_dir):
    """Scheduled-task entry point: start Main/Main2 when oil is near 24k."""
    instance = _auto_farm_instance(config_path, config_name, log_dir)
    if not instance:
        return None
    alive = _instance_alive(instance)
    if alive is None:
        alive = scheduler_running(log_dir, instance, fresh=True)
    if alive is not True:
        return None
    path = _instance_config_path(config_path, instance)
    try:
        data = _load_instance_config(path)
    except (OSError, ValueError) as error:
        _plog(f"auto farm config read failed: {error}")
        return None
    oil, age = _latest_oil(instance)
    if (oil is None or oil > AUTO_FARM_OIL_MAX
            or (age is not None and age > AUTO_FARM_MAX_AGE)):
        return None
    any_enabled = any(
        _scheduler_enabled(data, task)
        for group in SCHEDULE_GROUPS
        for task in group["tasks"]
    )
    with _AUTO_FARM_LOCK:
        state = _load_auto_farm()
        if state.get("active"):
            # The monitor may have missed the start; wake it again.
            _AUTO_FARM_EVENT.set()
            return state
        changed = False
        if state.get("last_oil") != oil:
            state["last_oil"] = oil
            changed = True
        if oil < AUTO_FARM_NEAR and not state.get("armed", True):
            state["armed"] = True
            changed = True
        if state.get("armed", True) and oil >= AUTO_FARM_NEAR and not any_enabled:
            existing = [
                task for task in AUTO_FARM_TASKS if isinstance(data.get(task), dict)
            ]
            if existing:
                now = time.strftime("%Y-%m-%d %H:%M:%S")
                for task in existing:
                    entry = data[task]
                    scheduler = entry.setdefault("Scheduler", {})
                    if not isinstance(scheduler, dict):
                        scheduler = {}
                        entry["Scheduler"] = scheduler
                    scheduler["Enable"] = True
                    scheduler["NextRun"] = now
                try:
                    _write_instance_config(path, data)
                except OSError as error:
                    _plog(f"auto farm config write failed: {error}")
                    return state
                state.update(
                    active=True, armed=False, tasks=existing, started_at=now,
                    stop_at=auto_farm_next_stop_time(), start_oil=oil,
                    last_oil=oil, last_action="started",
                )
                changed = True
                _plog(f"auto farm: started {existing} at oil={oil}")
        if changed:
            try:
                _save_auto_farm(state)
            except OSError as error:
                _plog(f"auto farm state write failed: {error}")
            else:
                # Only now is the start on disk.  The monitor reads the file the
                # moment it wakes, and does nothing when it is not active.
                if state.get("active"):
                    _AUTO_FARM_EVENT.set()
        return state


def auto_farm_monitor_once(config_path, log_dir):
    """Active monitoring: stop at 08:00 or at the oil threshold."""
    state = _load_auto_farm()
    if not state.get("active"):
        return state
    instance = _auto_farm_instance(config_path, None, log_dir)
    if not instance:
        return state
    path = _instance_config_path(config_path, instance)
    try:
        data = _load_instance_config(path)
    except (OSError, ValueError):
        return state
    oil, age = _latest_oil(instance)
    if (oil is None or oil > AUTO_FARM_OIL_MAX
            or (age is not None and age > AUTO_FARM_MAX_AGE)):
        # No usable reading: the oil limit waits for one, the time limit
        # must not, or a farm could run past its stop for as long as the
        # game shows no oil to read.
        oil = None
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    stop_threshold = auto_farm_stop_threshold()
    with _AUTO_FARM_LOCK:
        state = _load_auto_farm()
        if not state.get("active"):
            return state
        tasks = [task for task in state.get("tasks", []) if task in AUTO_FARM_TASKS]
        enabled_now = [task for task in tasks if _scheduler_enabled(data, task)]
        changed = False
        if not enabled_now:
            state.update(
                active=False, armed=False, last_oil=oil, stopped_at=now,
                last_action="stopped_externally",
            )
            changed = True
            _plog(f"auto farm: tasks stopped externally at oil={oil}")
        elif state.get("stop_at") and now >= str(state["stop_at"]):
            _disable_auto_farm_tasks(data, tasks)
            _write_instance_config(path, data)
            state.update(
                active=False, armed=False, last_oil=oil, stopped_at=now,
                last_action="stopped_time",
            )
            changed = True
            _plog(f"auto farm: stopped {tasks} at {state['stop_at']}")
        elif oil is not None and oil <= stop_threshold:
            _disable_auto_farm_tasks(data, tasks)
            _write_instance_config(path, data)
            state.update(
                active=False, armed=False, last_oil=oil, stopped_at=now,
                last_action="stopped_low_oil", stop_threshold=stop_threshold,
            )
            changed = True
            _plog(f"auto farm: stopped {tasks} at oil={oil} (threshold {stop_threshold})")
        elif oil is not None and state.get("last_oil") != oil:
            state["last_oil"] = oil
            changed = True
        if changed:
            try:
                _save_auto_farm(state)
            except OSError as error:
                _plog(f"auto farm state write failed: {error}")
        return state


def _auto_farm_tick(config_path, log_dir, monitoring):
    """Watch a running farm for one round; returns whether one is running."""
    if not _load_auto_farm().get("active"):
        return False
    if not monitoring:
        _plog("auto farm loop: active monitoring started")
    auto_farm_monitor_once(config_path, log_dir)
    return True


def _auto_farm_loop(config_path, log_dir):
    _plog("auto farm loop: started")
    if _load_auto_farm().get("active"):
        _AUTO_FARM_EVENT.set()
    monitoring = False
    while True:
        # A start wakes the loop at once.  The timeout is the safety net: the
        # loop looks at the state again by itself, so a signal that was lost,
        # or a wake-up that still saw the previous state, cannot leave a farm
        # unwatched.
        _AUTO_FARM_EVENT.wait(AUTO_FARM_POLL)
        _AUTO_FARM_EVENT.clear()
        try:
            monitoring = _auto_farm_tick(config_path, log_dir, monitoring)
        except Exception as e:
            _plog(f"auto farm monitor error: {type(e).__name__}: {e}")


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    config_path = DEFAULT_CONFIG_PATH
    log_dir = DEFAULT_LOG_DIR
    alas_port = DEFAULT_ALAS_PORT

    def log_message(self, fmt, *args):
        return

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            index = os.path.join(PANEL_DIR, "index.html")
            try:
                with open(index, "r", encoding="utf-8") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                self._send(500, "index.html not found", "text/plain; charset=utf-8")
            return
        if path == "/api/state":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            config_name = (qs.get("config") or [None])[0]
            try:
                compact = qs.get("compact") == ["1"]
                self._json(200, get_state(self.config_path, self.log_dir, self.alas_port,
                                          config_name, compact=compact))
            except Exception as e:
                self._json(500, {"error": f"{type(e).__name__}: {e}"})
            return
        if path == "/api/config":
            self._json(200, load_config(self.config_path))
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode("utf-8"))
        except ValueError:
            self._json(400, {"ok": False, "error": "invalid json"})
            return

        if path == "/api/config":
            try:
                with _ACTION_LOCK:
                    cfg = save_config(self.config_path, body)
                self._json(200, {"ok": True, "config": cfg})
            except Exception as e:
                self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
            return

        if path == "/api/auto_farm/check":
            try:
                state = auto_farm_check(
                    self.config_path, body.get("config"), self.log_dir
                )
            except Exception as e:
                self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                return
            self._json(200, {"ok": True, "state": state})
            return

        if path == "/api/pause_group":
            try:
                ok, message = pause_schedule_group(
                    self.config_path, body.get("config"), body.get("group")
                )
            except Exception as e:
                self._json(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})
                return
            self._json(200 if ok else 400, {"ok": ok, "message": message})
            return

        if path == "/api/action":
            action = body.get("action")
            ok, message = do_action(action, self.config_path, body.get("config"))
            self._json(200 if ok else 500, {"ok": ok, "message": message})
            return

        self._json(404, {"error": "not found"})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    ap.add_argument("--log-dir", default=DEFAULT_LOG_DIR)
    ap.add_argument("--alas-port", type=int, default=DEFAULT_ALAS_PORT)
    args = ap.parse_args()

    Handler.config_path = args.config
    Handler.log_dir = args.log_dir
    Handler.alas_port = args.alas_port
    load_task_names(args.config)

    # The local scheduler API is authoritative for the display. Scanning all
    # open files is only needed as a fallback, never as a startup warm-up.
    if not os.path.exists(args.config):
        save_config(args.config, DEFAULT_CONFIG)

    threading.Thread(
        target=_guard_loop, args=(args.config, args.log_dir), daemon=True
    ).start()
    threading.Thread(
        target=_resource_loop, args=(args.log_dir,), daemon=True
    ).start()
    threading.Thread(
        target=_auto_farm_loop, args=(args.config, args.log_dir), daemon=True
    ).start()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"GG panel: http://{args.host}:{args.port}/", flush=True)
    print(f"config:   {args.config}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
