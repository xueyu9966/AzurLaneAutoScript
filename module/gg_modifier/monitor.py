"""Continuous read-only monitor for the ALAS 'alas小开' scheduler.

Watches the live log and the GG panel/control APIs, records task transitions,
GGModifier decisions and memory state changes, and flags if 555 is applied
while a non-whitelisted task is running.

Runs until stopped (Ctrl+C / task kill).  All ALAS/adb writes are untouched.
"""
import argparse
import glob
import hashlib
import json
import os
import subprocess
import time
import sys
from datetime import datetime
import urllib.parse
import urllib.request

ALAS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ALAS)
from module.gg_modifier.runtime_lock import file_lock
from module.gg_modifier.task_rules import is_sensitive

LOG_DIR = os.path.join(ALAS, "log")
CONFIG = "alas小开"
OUT_DEFAULT = os.path.join(ALAS, "config", "gg_modifier", "monitor.log")
WHITELIST = {
    "Main", "Main2", "Main3", "Hard",
    "Event", "Event2", "EventA", "EventB", "EventC", "EventD", "EventSp",
}

started = time.time()
events = 0
errors = 0
incident = None
last_start = None
last_sample_key = None
starts = 0
ends = 0
applies = 0
restores = 0
last_mem = None
last_mem_line = None
last_task = None
last_alive = None


def log(line, source=None):
    if source:
        line += " | ALAS " + source
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}"
    if sys.stdout is not None:
        print(line, flush=True)
    if os.path.exists(args.out) and os.path.getsize(args.out) > 2 * 1024 * 1024:
        os.replace(args.out, args.out + ".1")
    with open(args.out, "a", encoding="utf-8") as out:
        out.write(line + "\n")


def api(port, path, timeout=10):
    with urllib.request.urlopen(
        f"http://127.0.0.1:{port}{path}", timeout=timeout
    ) as response:
        return json.loads(response.read().decode("utf-8"))


def panel():
    try:
        return api(22333, "/api/state?config=" + urllib.parse.quote(CONFIG) + "&compact=1", timeout=20)
    except Exception:
        return None


def control():
    try:
        return api(22334, "/status", timeout=10)
    except Exception:
        return None


def expected_task(task, cfg):
    """Keep an independent ceiling even if the panel has extra boxes checked."""
    if not task or task not in WHITELIST or is_sensitive(task):
        return False
    if not cfg.get("Enable", True) or cfg.get("DryRun") or cfg.get("Instance") not in (None, "", CONFIG):
        return False
    mode = cfg.get("Mode", "auto")
    if mode == "always_on":
        return True
    if mode != "auto":
        return False
    if "Tasks" not in cfg:  # Older panel without switch information.
        return task != "Hard"
    return (cfg.get("Tasks") or {}).get(task) is True


def near_edge(alas, sampled_at):
    if alas.get("crossed_edge"):
        return True
    try:
        age = datetime.fromisoformat(sampled_at) - datetime.fromisoformat(alas["edge_at"])
        return -1 < age.total_seconds() <= 6
    except (KeyError, TypeError, ValueError):
        return False


def update_incident(key, mode, task, value, alive, boundary, sampled_at):
    """Retain one open episode. Never infer recovery from a missing observation."""
    global incident
    if incident and incident["key"] != key:
        confirmed = mode == "restored"
        log("INCIDENT {} opened={} task={} next={} next_task={}".format(
            "resolved" if confirmed else "unconfirmed", incident["opened"],
            incident["task"] or "-", mode or "unavailable", task or "-"))
        incident = None
    if key is None:
        return
    if incident is not None:
        if not incident["confirmed"]:
            incident["confirmed"] = True
            if key[0] == "empty":
                log("VIOLATION: memory applied {} with no active task on consecutive polls "
                    "scheduler={} opened={}".format(value, alive, incident["opened"]))
            else:
                log("INCIDENT persists task={} opened={}".format(task, incident["opened"]))
        return
    incident = {"key": key, "task": task, "opened": sampled_at,
                "confirmed": key[0] != "empty" and not boundary}
    note = " transition=pending" if boundary else ""
    if key[0] == "empty":
        log("SUSPECT memory applied {} with no active task scheduler={}{}".format(value, alive, note))
    else:
        log(f"VIOLATION: memory applied {value} while non-whitelisted task `{task}` is running{note}")


def check_state():
    """Poll the dashboard and scheduler without performing any repair action."""
    global last_mem, last_mem_line, last_task, last_alive, last_sample_key
    state = panel()
    ctrl = control()
    alive = None
    if ctrl:
        alive = (ctrl.get("instances") or {}).get(CONFIG, {}).get("alive")
    if not state or state.get("selected", CONFIG) != CONFIG:
        if last_mem_line != "panel-down":
            log("PANEL unavailable")
            last_mem_line = "panel-down"
        state = {}
    mem = state.get("memory") or {}
    alas = state.get("alas") or {}
    mode, value = mem.get("mode"), mem.get("value")
    task = alas.get("task")
    last_task, last_mem = task, mode
    sample_time = state.get("time") or time.strftime("%Y-%m-%d %H:%M:%S")
    started_at = alas.get("task_started_at")
    if not started_at and task and last_start and last_start[0] == task:
        started_at = last_start[1]
    pid = (state.get("game") or {}).get("pid")
    line = f"MEM {mode} value={value} task={task or '-'}"
    sample_key = (line, pid, started_at if task else None, mem.get("reason"))
    if state and sample_key != last_sample_key:
        log(line)
        last_mem_line = line
        if mode in ("mixed", "error"):
            log(f"STATE {mode}: {json.dumps(mem, ensure_ascii=False)[:512]}")
        if mode == "unknown":
            log("STATE unknown reason={}".format(mem.get("reason") or "no_current_record"))
    last_sample_key = sample_key if state else None
    key = None
    if mode == "applied":
        if task and not expected_task(task, state.get("config") or {}):
            key = ("unexpected", CONFIG, task, started_at, pid, value)
        elif not task or alive is False:
            key = ("empty", CONFIG, pid, value)
    update_incident(key, mode, task, value, alive, near_edge(alas, sample_time), sample_time)
    if alive != last_alive:
        log(f"SCHEDULER alive={alive}")
        last_alive = alive


def record_event(line):
    global starts, ends, events, applies, restores, errors, last_start
    stamp = line[:23]
    if "Scheduler: Start task" in line:
        starts += 1
        label = line.split("Scheduler: Start task", 1)[1].strip()
        last_start = (label.strip("`"), stamp)
        log("TASK START " + label, stamp)
    elif "Scheduler: End task" in line:
        ends += 1
        last_start = None
        log("TASK END   " + line.split("Scheduler: End task", 1)[1].strip(), stamp)
    elif "Wait until" in line and "for task" in line:
        log("WAIT " + line.split("Wait until", 1)[1].strip(), stamp)
    elif "GGModifier:" in line:
        events += 1
        if "applied" in line and "failed" not in line:
            applies += 1
        if "restored" in line and "failed" not in line:
            restores += 1
        log("GG " + line.split("GGModifier:", 1)[1].strip(), stamp)
    elif any(
        marker in line
        for marker in ("ERROR", "CRITICAL", "Traceback", "Task failed")
    ):
        errors += 1
        log("ERR " + line.strip(), stamp)


def legacy_watermark(out):
    # The old monitor carried no byte offset. Replay the last heartbeat's second.
    try:
        with open(out, "rb") as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - 16384))
            for line in reversed(stream.read().splitlines()):
                stamp = line[:19].decode("ascii", errors="ignore")
                try:
                    datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
                    return stamp
                except ValueError:
                    continue
    except FileNotFoundError:
        pass
    return ""


def load_cursor(out, config):
    try:
        with open(out + ".cursor.json", encoding="utf-8") as stream:
            cursor = json.load(stream)
        if cursor.get("config") == config:
            return cursor
    except FileNotFoundError:
        pass
    return {"config": config, "watermark": legacy_watermark(out)}


def save_cursor(out, cursor):
    path = out + ".cursor.json"
    with open(path + ".tmp", "w", encoding="utf-8") as stream:
        json.dump(cursor, stream, ensure_ascii=False)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(path + ".tmp", path)


def cursor_signature(stream, offset):
    start = max(0, offset - 64)
    stream.seek(start)
    return hashlib.sha256(stream.read(offset - start)).hexdigest()


def read_logs(directory, cursor, consume, checkpoint):
    pattern = os.path.join(directory, "????-??-??_" + glob.escape(cursor["config"]) + ".txt")
    for path in sorted(glob.glob(pattern)):
        name = os.path.basename(path)
        if name < cursor.get("file", "") or name[:10] < cursor.get("watermark", "")[:10]:
            continue
        with open(path, "rb") as stream:
            stat = os.fstat(stream.fileno())
            identity = [stat.st_dev, stat.st_ino]
            offset = cursor.get("offset", 0) if name == cursor.get("file") else 0
            if identity != cursor.get("identity") or offset > stat.st_size:
                offset = 0
            if offset and cursor.get("signature") and cursor_signature(stream, offset) != cursor["signature"]:
                offset = 0
            stream.seek(offset)
            while True:
                raw = stream.readline(65536)
                if len(raw) == 65536 and not raw.endswith(b"\n"):
                    # Ignore an oversized diagnostic payload, but do not read its
                    # continuation as a second event. Retry incomplete rows later.
                    tail = stream.readline(65536)
                    while tail and not tail.endswith(b"\n"):
                        tail = stream.readline(65536)
                    if not tail:
                        break
                    raw = raw[:1024] + b" [truncated]\n"
                if not raw.endswith(b"\n"):
                    break
                line = raw.decode("utf-8", errors="replace").rstrip()
                stamp = line[:19]
                if not cursor.get("watermark") or stamp >= cursor["watermark"]:
                    consume(line)
                offset = stream.tell()
            signature = cursor_signature(stream, offset)
        if (name, identity, offset, signature) != (
                cursor.get("file"), cursor.get("identity"), cursor.get("offset"), cursor.get("signature")):
            updated = dict(cursor, file=name, identity=identity, offset=offset, signature=signature)
            checkpoint(updated)
            cursor.update(updated)


def main():
    cursor = load_cursor(args.out, CONFIG)
    save_cursor(args.out, cursor)
    log("monitor start: config={} cursor={} offset={}".format(CONFIG, cursor.get("file"), cursor.get("offset")))
    next_state = next_heartbeat = 0
    while args.duration <= 0 or time.time() - started < args.duration:
        read_logs(LOG_DIR, cursor, record_event, lambda current: save_cursor(args.out, current))
        now = time.monotonic()
        if now >= next_state:
            check_state()
            next_state = now + args.state_interval
        if now >= next_heartbeat:
            log("HEARTBEAT task={} memory={}".format(last_task or "-", last_mem or "-"))
            next_heartbeat = now + args.heartbeat
        time.sleep(args.poll)
    log("SUMMARY starts={} ends={} gg_events={} applies={} restores={} errors={}".format(
        starts, ends, events, applies, restores, errors))


def supervise():
    command = [sys.executable, "-I", os.path.abspath(__file__)] + [arg for arg in sys.argv[1:] if arg != "--supervise"]
    while True:
        code = subprocess.call(command, creationflags=0x08000000 if os.name == "nt" else 0)
        if code == 0 and args.duration > 0:
            return
        log("worker exited {}. Restarting in five seconds".format(code))
        time.sleep(5)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=int, default=0)
    parser.add_argument("--state-interval", type=int, default=30)
    parser.add_argument("--heartbeat", type=int, default=300)
    parser.add_argument("--poll", type=float, default=5)
    parser.add_argument("--out", default=OUT_DEFAULT)
    parser.add_argument("--config", default=CONFIG)
    parser.add_argument("--supervise", action="store_true")
    args = parser.parse_args()
    CONFIG = args.config
    args.out = os.path.abspath(args.out)
    os.makedirs(os.path.dirname(args.out), exist_ok=True)
    suffix = ".supervisor.lock" if args.supervise else ".worker.lock"
    try:
        with file_lock(args.out + suffix):
            if args.supervise:
                supervise()
            else:
                main()
    except TimeoutError:
        sys.exit(3)
