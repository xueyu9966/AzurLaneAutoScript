"""Collect the three-star marks of the hard main chapters with a farm task.

The game allows three hard sorties a day.  ALAS delays a campaign task that
runs in hard mode to the next server update once they are spent, so after a
daily reset the configured farm task is pointed at one hard stage and pointed
back at its own stage once the quota is gone (the nightly stop at the latest).
The daily hard task is turned off meanwhile: it would spend the quota on its
own stage.

Stages are tried in the order of the state file.  A stage whose ``[Map_info]``
line shows three stars is finished.  One that stopped the instance (fleet not
prepared, ALAS giving up) or that two runs in a row could not enter is skipped
with its reason; delete its entry under "stages" to try it again.

The rules read the instance log and the instance config only, so they can be
tested without hardware.
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ALAS_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DATA_DIR = os.path.join(ALAS_ROOT, "config", "gg_modifier")
STATE_PATH = os.path.join(DATA_DIR, "hard_collect.json")
LOG_PATH = os.path.join(DATA_DIR, "maintenance.log")
LOCK_PATH = os.path.join(DATA_DIR, "hard_collect.lock")
WATCH_LOCK_PATH = os.path.join(DATA_DIR, "hard_collect_watch.lock")

sys.path.insert(0, ALAS_ROOT)
from module.gg_modifier.runtime_lock import file_lock

TASK = "Main3"
HARD_TASK = "Hard"
STAMP = "%Y-%m-%d %H:%M:%S"
# What the swap changes in the farm task, and what it hands back.
SWAP_KEYS = ("Campaign.Name", "Campaign.Mode", "Fleet.FleetOrder")
# Nothing is swapped that late: the nightly stop would take it back at once.
SWAP_UNTIL = (20, 0)
# The watcher quits before the evening check, which hands back what is left.
WATCH_UNTIL = (23, 20)
WATCH_INTERVAL = 20
# Runs that failed on an error before the stage was reached, then it is skipped.
BLANK_RUNS = 2
# Longer than the 72 hours the recovery rules look back.
WINDOW_DAYS = 4

DEFAULT_ORDER = ["{}-{}".format(chapter, stage)
                 for chapter in range(1, 16) for stage in range(1, 5)]
DEFAULT_STATE = {"enabled": True, "task": TASK, "order": DEFAULT_ORDER, "stages": {}}

STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
START_RE = re.compile(r"Scheduler: Start task `([^`]+)`")
RUN_RE = re.compile(r'Campaign run: event="[^"]*", name=(\S+)')
MAP_INFO_RE = re.compile(r"\[Map_info\] (.*)")
STAR_RE = re.compile(r"\bstar_([123])\b")
EXHAUSTED_RE = re.compile(r"Remaining number of times of hard mode \S+ is 0")
# Only what ends an instance: ALAS asking for a human, or an unhandled exception.
FATAL_RE = re.compile(r"\| CRITICAL \|")
# A run that got no further than an error.  Warnings are left out: a run that
# waits for oil or mood ends with warnings too.
ERROR_RE = re.compile(r"\| ERROR \| |\| WARNING \| Stage not found: ")

_TAILS = {}


def log(message):
    line = time.strftime(STAMP + " ") + str(message)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as stream:
            stream.write(line + "\n")
    except OSError:
        pass


# ---------------- state and config files ----------------

def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as stream:
            state = json.load(stream)
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    state = dict(DEFAULT_STATE, **state)
    for key, empty in (("order", DEFAULT_ORDER), ("stages", {}), ("windows", [])):
        if not isinstance(state.get(key), type(empty)):
            state[key] = list(empty) if isinstance(empty, list) else dict(empty)
    return state


def save_state(state):
    os.makedirs(DATA_DIR, exist_ok=True)
    temp = STATE_PATH + ".tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, STATE_PATH)


def open_swap(state):
    current = state.get("current")
    return bool(current) and not current.get("restored_at")


def instance_name(cfg, state):
    names = cfg.get("Instances") or []
    name = state.get("instance") or (names[0] if names else "")
    if not name or "/" in name or "\\" in name or ":" in name or name in (".", ".."):
        raise ValueError("no valid instance for the hard-stage collection")
    return name


def instance_path(name):
    return os.path.join(ALAS_ROOT, "config", name + ".json")


def read_instance(path):
    with open(path, encoding="utf-8-sig") as stream:
        data = json.load(stream)
    if not isinstance(data, dict):
        raise ValueError("instance config is not an object")
    return data


def write_instance(path, data):
    temp = path + ".gg-hard.tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def get_path(data, task, path):
    node = data
    for key in [task] + path.split("."):
        if not isinstance(node, dict):
            return None
        node = node.get(key)
    return node


def set_path(data, task, path, value):
    """Set ``task.path``; ``None`` removes the key, as an absent original."""
    node = data.setdefault(task, {})
    if not isinstance(node, dict):
        raise ValueError("{} is not a task".format(task))
    keys = path.split(".")
    for key in keys[:-1]:
        node = node.setdefault(key, {})
        if not isinstance(node, dict):
            raise ValueError("{}.{} is not a group".format(task, path))
    if value is None:
        node.pop(keys[-1], None)
    else:
        node[keys[-1]] = value


def map_name(stage):
    return "campaign_" + stage.replace("-", "_")


def hard_fleet_order(data):
    """The fleet order of the daily hard task: its fleet does all the fighting."""
    fleet = get_path(data, HARD_TASK, "Hard.HardFleet")
    return "fleet1_all_fleet2_standby" if fleet == 1 else "fleet1_standby_fleet2_all"


# ---------------- instance log ----------------

def tail(name, since):
    """Stamped lines of the instance logs since a time, read incrementally."""
    key = (name, since)
    if key not in _TAILS:
        _TAILS[key] = LogTail(name, since)
    return _TAILS[key]


class LogTail(object):
    def __init__(self, name, since):
        self.name = name
        self.since = since
        self.offsets = {}

    def lines(self, until):
        # A line since the swap is in a file written since then; older files are
        # not opened at all.
        limit = time.time() - (WINDOW_DAYS + 1) * 86400
        pattern = os.path.join(ALAS_ROOT, "log", "*_{}.txt".format(self.name))
        out = []
        for path in sorted(glob.glob(pattern)):
            if path.endswith("_gui.txt") or os.path.getmtime(path) < limit:
                continue
            try:
                size = os.path.getsize(path)
                start = self.offsets.get(path, 0)
                if start > size:
                    start = 0
                with open(path, "rb") as stream:
                    stream.seek(start)
                    chunk = stream.read()
            except OSError:
                continue
            cut = chunk.rfind(b"\n")
            if cut < 0:
                continue
            # A line counts once it is complete.
            self.offsets[path] = start + cut + 1
            for line in chunk[:cut].decode("utf-8", errors="replace").split("\n"):
                stamp = STAMP_RE.match(line)
                if stamp and self.since <= stamp.group(1) <= until:
                    out.append(line.rstrip("\r"))
        return out


def sections(lines, task):
    """The lines of each run of ``task``, up to the start of the next task.

    Lines before the first task start belong to a run that began earlier and
    are left out.
    """
    current = None
    for line in lines:
        start = START_RE.search(line)
        if start:
            if current is not None:
                yield current
            current = [line] if start.group(1) == task else None
        elif current is not None:
            current.append(line)
    if current is not None:
        yield current


def stars_of(line):
    match = MAP_INFO_RE.search(line)
    if not match:
        return None
    return len(set(STAR_RE.findall(match.group(1))))


def assess(lines, stage):
    """What the farm task did on ``stage`` since the swap.

    ``runs`` counts its runs on the stage.  ``stars`` is the most stars a
    ``[Map_info]`` line showed before a run, ``first`` the stars at the first
    one.  ``fatal`` is the first line with which ALAS gave up, ``blank`` the
    number of runs that failed on an error before the stage was reached.
    """
    wanted = map_name(stage)
    attempt = {"runs": 0, "stars": None, "first": None, "exhausted": False,
               "fatal": None, "blank": 0, "entered": False}
    for section in sections(lines, TASK):
        on_stage = entered = failed = False
        for line in section:
            run = RUN_RE.search(line)
            if run and run.group(1) == wanted:
                on_stage = True
                attempt["runs"] += 1
            if not on_stage:
                continue
            stars = stars_of(line)
            if stars is not None:
                entered = attempt["entered"] = True
                if attempt["first"] is None:
                    attempt["first"] = stars
                attempt["stars"] = max(attempt["stars"] or 0, stars)
            if EXHAUSTED_RE.search(line):
                attempt["exhausted"] = True
            if FATAL_RE.search(line) and attempt["fatal"] is None:
                attempt["fatal"] = line.split("| CRITICAL |", 1)[1].strip()[:200]
            if ERROR_RE.search(line):
                failed = True
        if on_stage and failed and not entered:
            attempt["blank"] += 1
    return attempt


def outcome(attempt):
    """Why the swap is over: ``fatal``, ``blank``, ``done`` or ``spent``.

    ``None`` while the stage may still be run today.
    """
    if attempt["fatal"]:
        return "fatal"
    if attempt["stars"] == 3:
        return "done"
    if attempt["exhausted"]:
        return "spent"
    if attempt["blank"] >= BLANK_RUNS and not attempt["entered"]:
        return "blank"
    return None


# ---------------- the daily cycle ----------------

def next_stage(state):
    for stage in state["order"]:
        if (state["stages"].get(stage) or {}).get("status") not in ("done", "failed"):
            return stage
    return None


def progress(state):
    statuses = [(entry or {}).get("status") for entry in state["stages"].values()]
    return statuses.count("done"), statuses.count("failed")


def trim_windows(state, now):
    cutoff = (now - dt.timedelta(days=WINDOW_DAYS)).strftime(STAMP)
    state["windows"] = [w for w in state["windows"] if w.get("swapped_at", "") >= cutoff]


def swap(cfg, state, now, logger, dry_run=False):
    """Point the farm task at the next hard stage; returns whether one is open."""
    task = state["task"]
    stage = next_stage(state)
    data = read_instance(instance_path(instance_name(cfg, state)))
    if stage is None:
        finish(cfg, state, data, now, logger, dry_run)
        return False
    if get_path(data, task, "Scheduler.Enable") is not True:
        logger("hard collect: `{}` is disabled, {} waits".format(task, stage))
        return False
    line = "hard collect: {} -> hard {} ({} done, {} skipped)".format(task, stage, *progress(state))
    if dry_run:
        logger(line + " (dry-run)")
        return True

    # The state first: a swap that never reaches the config is simply handed back.
    state["original"] = {key: get_path(data, task, key) for key in SWAP_KEYS}
    if "hard_task_enabled" not in state:
        state["hard_task_enabled"] = get_path(data, HARD_TASK, "Scheduler.Enable") is not False
    current = {"date": now.date().isoformat(), "stage": stage,
               "swapped_at": now.strftime(STAMP), "restored_at": None, "reason": None}
    state["current"] = current
    state["windows"].append(dict(current))
    trim_windows(state, now)
    state["stages"][stage] = dict(state["stages"].get(stage) or {}, status="active")
    state["stages"][stage].pop("reason", None)
    save_state(state)

    set_path(data, task, "Campaign.Name", stage)
    set_path(data, task, "Campaign.Mode", "hard")
    set_path(data, task, "Fleet.FleetOrder", hard_fleet_order(data))
    set_path(data, task, "Scheduler.NextRun", now.strftime(STAMP))
    set_path(data, HARD_TASK, "Scheduler.Enable", False)
    write_instance(instance_path(instance_name(cfg, state)), data)
    if state["hard_task_enabled"]:
        line += "; daily hard task off"
    logger(line)
    return True


def restore(cfg, state, now, logger, dry_run=False, reason=""):
    """Hand the farm task its own stage back and let it run at once."""
    task = state["task"]
    current = state.get("current") or {}
    original = state.get("original") or {}
    line = "hard collect: {} back on {}".format(task, original.get("Campaign.Name") or "its stage")
    if reason:
        line += " ({})".format(reason)
    if dry_run:
        logger(line + " (dry-run)")
        return
    if original:
        path = instance_path(instance_name(cfg, state))
        data = read_instance(path)
        for key in SWAP_KEYS:
            if key in original:
                set_path(data, task, key, original[key])
        set_path(data, task, "Scheduler.NextRun", now.strftime(STAMP))
        write_instance(path, data)

    current.update(restored_at=now.strftime(STAMP), reason=reason or None)
    state["current"] = current
    for window in state["windows"]:
        if window.get("swapped_at") == current.get("swapped_at"):
            window["restored_at"] = current["restored_at"]
    save_state(state)
    logger(line)


def release_hard(state, data, logger):
    """Give the daily hard task back once nothing is collected any more."""
    if "hard_task_enabled" not in state:
        return
    enabled = bool(state["hard_task_enabled"])
    set_path(data, HARD_TASK, "Scheduler.Enable", enabled)
    logger("hard collect: daily hard task {}".format("enabled again" if enabled else "left disabled"))


def finish(cfg, state, data, now, logger, dry_run=False):
    """Every stage is done or skipped."""
    line = "hard collect: finished, {} done, {} skipped".format(*progress(state))
    if dry_run:
        logger(line + " (dry-run)")
        return
    release_hard(state, data, logger)
    write_instance(instance_path(instance_name(cfg, state)), data)
    state.update(enabled=False, finished_at=now.strftime(STAMP))
    state.pop("hard_task_enabled", None)
    save_state(state)
    logger(line)


def settle_now(cfg, state, name, now, logger, dry_run, force=False, until=None, default=""):
    """Close the open swap once its stage is settled; ``force`` closes it anyway.

    Returns whether the swap was closed.
    """
    current = state["current"]
    until = until or now.strftime(STAMP)
    attempt = assess(tail(name, current["swapped_at"]).lines(until), current["stage"])
    result = outcome(attempt)
    entry = state["stages"].setdefault(current["stage"], {})
    if attempt["stars"] is not None:
        entry.update(stars=attempt["stars"], seen=until)
    if result is None and not force:
        return False
    if result == "done":
        entry["status"] = "done"
        reason = "three stars"
    elif result == "fatal":
        entry.update(status="failed", reason=attempt["fatal"])
        reason = "stage skipped: " + attempt["fatal"]
    elif result == "blank":
        entry.update(status="failed", reason="stage not reached in {} runs".format(attempt["blank"]))
        reason = "stage skipped: " + entry["reason"]
    elif result == "spent":
        reason = "quota spent, {}/3 stars".format(attempt["stars"] or 0)
    else:
        reason = default
    restore(cfg, state, now, logger, dry_run, reason)
    return True


def reconcile(cfg, logger, now, dry_run=False, watch=False):
    """One step of the daily cycle; call it at every maintenance run.

    ``watch`` is set by the watcher, which must not start another watcher.
    """
    with file_lock(LOCK_PATH, timeout=15):
        state = load_state()
        name = instance_name(cfg, state)
        if not state.get("enabled", True):
            if not dry_run and "hard_task_enabled" in state:
                data = read_instance(instance_path(name))
                release_hard(state, data, logger)
                write_instance(instance_path(name), data)
                state.pop("hard_task_enabled", None)
                save_state(state)
            if open_swap(state):
                restore(cfg, state, now, logger, dry_run, "collection switched off")
            return

        current = state.get("current") or {}
        if open_swap(state) and current.get("date") != now.date().isoformat():
            # A day that ended without a hand-back, such as a skipped nightly stop.
            settle_now(cfg, state, name, now, logger, dry_run, force=True,
                       until=current["date"] + " 23:59:59", default="the day ended")
        if open_swap(state):
            if settle_now(cfg, state, name, now, logger, dry_run):
                return
            # Still open: what is left is handed back at the nightly stop.
            if not dry_run and not watch and (now.hour, now.minute) < WATCH_UNTIL:
                spawn_watcher(logger)
            return
        if ((now.hour, now.minute) >= SWAP_UNTIL
                or current.get("date") == now.date().isoformat()):
            # One swap a day: after it the quota is spent or given up until the reset.
            return
        if swap(cfg, state, now, logger, dry_run) and not dry_run:
            spawn_watcher(logger)


def settle(cfg, logger, now, dry_run=False):
    """Hand the farm task back for the night; the next reset swaps again."""
    with file_lock(LOCK_PATH, timeout=15):
        state = load_state()
        if state.get("enabled", True) and open_swap(state):
            settle_now(cfg, state, instance_name(cfg, state), now, logger, dry_run,
                       force=True, default="nightly stop")


def attribute(task, when, state=None):
    """The name the recovery rules should know a stop by.

    A stop inside a hard swap belongs to the collection: the stage is skipped
    and the farm task handed back, so the task must not be turned off for it.
    """
    if task != TASK:
        return task
    state = state if state is not None else load_state()
    for window in state.get("windows") or []:
        if window.get("swapped_at", "") <= when and when <= (window.get("restored_at") or "9999"):
            return "HardCollect"
    return task


# ---------------- watcher ----------------

def spawn_watcher(logger):
    """Start a process that hands the farm task back once the quota is spent.

    The maintenance runs are hours apart; without it the task would idle until
    the next one.  One watcher at a time holds the lock.
    """
    try:
        with file_lock(WATCH_LOCK_PATH, timeout=0):
            pass
    except TimeoutError:
        return False
    except OSError as error:
        logger("hard collect: watcher lock unavailable: {}".format(error))
        return False
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        subprocess.Popen(
            [sys.executable, "-I", os.path.abspath(__file__), "watch"], cwd=ALAS_ROOT,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags, close_fds=True)
    except OSError as error:
        logger("hard collect: cannot start the watcher: {}".format(error))
        return False
    return True


def watch(interval=WATCH_INTERVAL):
    """Follow the open swap until the farm task is handed back."""
    from module.gg_modifier.maintenance.maintenance import load_config

    cfg = load_config()
    try:
        with file_lock(WATCH_LOCK_PATH, timeout=0):
            log("hard collect: watching for the quota")
            while True:
                now = dt.datetime.now()
                reconcile(cfg, log, now, watch=True)
                state = load_state()
                if (not state.get("enabled", True) or not open_swap(state)
                        or (now.hour, now.minute) >= WATCH_UNTIL):
                    return
                time.sleep(interval)
    except TimeoutError:
        return


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect hard-mode stars with a farm task.")
    parser.add_argument("role", choices=["watch", "status"], nargs="?", default="status")
    args = parser.parse_args(argv)
    if args.role == "watch":
        watch()
        return 0
    state = load_state()
    print(json.dumps({
        "enabled": state.get("enabled", True),
        "task": state.get("task"),
        "open": open_swap(state),
        "current": state.get("current"),
        "progress": dict(zip(("done", "skipped"), progress(state))),
        "next": next_stage(state),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
