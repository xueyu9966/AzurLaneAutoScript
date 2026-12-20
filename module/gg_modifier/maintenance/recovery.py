"""Restart an instance that stopped on an error; disable a task that keeps stopping it.

Standing rule for unattended runs: when an instance stops on an error, close
the game and start the instance again; when it keeps stopping at the same step,
disable that task.  A stop that is not an error (the user pausing the instance,
a maintenance stop) is never touched.  Device and ALAS access is injected, so
the rules can be tested without hardware.
"""
import datetime as dt
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
ALAS_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DATA_DIR = os.path.join(ALAS_ROOT, "config", "gg_modifier")
STATE_PATH = os.path.join(DATA_DIR, "recovery.json")
DEFAULT_PACKAGE = "com.bilibili.azurlane"
# A task that stopped the instance this often within HISTORY_HOURS is disabled.
DISABLE_AT = 2
HISTORY_HOURS = 72
# Other tasks call it, and a failure means the game itself cannot start.
PROTECTED_TASKS = ("Restart",)
TAIL_BYTES = 128 * 1024

START_RE = re.compile(r"Scheduler: Start task `([^`]+)`")
SCHEDULER_RE = re.compile(r"Scheduler: (?:Start|End) task `")
STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})")
# Only what ends an instance: ALAS asking for a human, or an unhandled exception.
# A plain ``ERROR`` line is recovered by ALAS itself (game stuck -> Restart).
STOP_RE = re.compile(r"\| CRITICAL \|")
EXCEPTION_RE = re.compile(r"^\w+(?:\.\w+)*(?:Error|Exception)\b(?::|\()")


def normalized_serial(serial):
    return str(serial or "").strip().lower().replace("localhost:", "127.0.0.1:")


def instance_log(name, day):
    return os.path.join(ALAS_ROOT, "log", "{}_{}.txt".format(day.isoformat(), name))


def scan_log(lines):
    """Where an instance log stopped on an error: ([(time, task, last line)], still open).

    A stop is recorded when stop markers are followed by another scheduler
    event, or by the end of the log (``still open``).  Only what ends an
    instance counts as a marker: ALAS asking for a human (``CRITICAL``), or an
    unhandled exception.  A plain ``ERROR`` line, such as a game-stuck restart,
    is recovered by ALAS itself inside the task.
    """
    stops = []
    task = when = None
    markers = []
    for line in lines:
        if SCHEDULER_RE.search(line):
            if markers:
                stops.append((markers[-1][0], task, markers[-1][1]))
                markers = []
            start = START_RE.search(line)
            if start:
                task = start.group(1)
        stamp = STAMP_RE.match(line)
        if stamp:
            when = stamp.group(1)
        if STOP_RE.search(line) or EXCEPTION_RE.match(line.strip()):
            markers.append((when, line.strip()))
    if markers:
        stops.append((markers[-1][0], task, markers[-1][1]))
    return stops, bool(markers)


def read_lines(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read().splitlines()
    except OSError:
        return []


def recent_stops(name, task, now):
    """Times the task stopped the instance within the history window."""
    cutoff = (now - dt.timedelta(hours=HISTORY_HOURS)).strftime("%Y-%m-%d %H:%M:%S")
    times = []
    for back in range(HISTORY_HOURS // 24 + 1):
        stops, _ = scan_log(read_lines(instance_log(name, now.date() - dt.timedelta(days=back))))
        times += [when for when, stopped, _ in stops if stopped == task and when >= cutoff]
    return times


def game_package(name):
    path = os.path.join(ALAS_ROOT, "config", name + ".json")
    try:
        with open(path, encoding="utf-8-sig") as stream:
            emulator = (json.load(stream).get("Alas") or {}).get("Emulator") or {}
    except (OSError, ValueError, AttributeError):
        emulator = {}
    package = emulator.get("PackageName")
    return package if package and package != "auto" else DEFAULT_PACKAGE


def disable_task(name, task):
    """Turn one task off in the instance config, as unchecking it in ALAS would."""
    path = os.path.join(ALAS_ROOT, "config", name + ".json")
    with open(path, encoding="utf-8-sig") as stream:
        data = json.load(stream)
    entry = data.get(task)
    scheduler = entry.get("Scheduler") if isinstance(entry, dict) else None
    if not isinstance(scheduler, dict):
        return False
    if scheduler.get("Enable") is not False:
        scheduler["Enable"] = False
        temp = path + ".gg-recover.tmp"
        with open(temp, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    return True


def record(event):
    try:
        with open(STATE_PATH, encoding="utf-8") as stream:
            state = json.load(stream)
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    events = state.setdefault("events", [])
    if isinstance(events, list):
        events.append(event)
        state["events"] = events[-30:]
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    temp = STATE_PATH + ".tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(state, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, STATE_PATH)


def recover_instances(cfg, log, tools, dry_run=False):
    """Apply the recovery rule to the configured instances; returns the recoveries."""
    recoveries = []
    if tools.journal_phase() not in (None, "complete"):
        # A maintenance stop is pending: its own restore will start the instance.
        log("recover: skipped, a maintenance cycle is pending")
        return recoveries
    if not tools.emulator_running() or not tools.api_ready():
        return recoveries
    now = dt.datetime.now()
    alive = tools.alive()
    serial = normalized_serial(cfg["Serial"])
    for name in cfg.get("Instances") or []:
        if name in alive or tools.serial(name) != serial:
            continue
        stops, open_error = scan_log(read_lines(instance_log(name, now.date())))
        if not open_error:
            log("recover: {} is stopped, but not on an error; leaving it".format(name))
            continue
        when, task, detail = stops[-1]
        if task is None:
            log("recover: {} stopped on an error outside any task at {}: {}; leaving it".format(
                name, when, detail[:140]))
            continue
        # A stop that belongs to something the task was pointed at, such as a
        # hard-stage collection, is not counted against the task.
        label = task
        attribute = getattr(tools, "attribute", None)
        if attribute is not None:
            label = attribute(task, when)
        times = recent_stops(name, label, now)
        # The open stop is the latest entry of today's log.
        count = len(times) or 1
        disable = count >= DISABLE_AT and task not in PROTECTED_TASKS and label == task
        log("recover: {} stopped on an error in `{}`{} at {} ({} in {}h): {}".format(
            name, task, " during `{}`".format(label) if label != task else "",
            when, count, HISTORY_HOURS, detail[:140]))
        if dry_run:
            log("recover: dry-run, would close the game and start {}{}".format(
                name, " after disabling `{}`".format(task) if disable else ""))
            continue
        if disable and not disable_task(name, task):
            log("recover: cannot disable `{}` of {}: no such scheduler task".format(task, name))
        tools.stop_game(serial, game_package(name))
        tools.start_instance(name)
        log("recover: closed the game and started {}{}{}".format(
            name, ", disabled task `{}`".format(task) if disable else "",
            " (kept `{}`, other tasks depend on it)".format(task)
            if task in PROTECTED_TASKS and count >= DISABLE_AT else ""))
        record({"time": now.strftime("%Y-%m-%d %H:%M:%S"), "instance": name,
                "task": task, "cause": label, "stopped_at": when, "count_72h": count,
                "disabled": bool(disable), "detail": detail[:300]})
        recoveries.append(name)
        alive.append(name)
    return recoveries
