"""Daily game-event update check for the ALAS maintenance flow.

The ALAS instance config is authoritative for the event *type*:
``coalition_*`` campaigns are coalition events, ``event_*`` campaigns are
regular event maps.  The Bilibili wiki recent-changes feed is used only to
notice that a newer event page exists, because the wiki page itself does not
always use the word "共斗".

On top of that, ``watch_reruns`` looks for re-runs (复刻) of watched events.
The wiki names a re-run hub ``碧蓝海事局复刻<活动名>活动专题``, the update notice
re-opens the event with ``开启…活动「<活动名>」`` (the notice itself does not
always say 复刻), and ALAS adds a new ``event_YYYYMMDD_cn`` entry named
``复刻<活动名>``.  More likely by now, the event simply joins the selectable
pool of 「自选轻量复刻」, which the wiki lists on one page.  Only evidence dated after an event entered the watch list
counts (``watching_since``), so the original run never reads as a re-run.  A hit
is kept in ``event_watch.json`` and repeated in every maintenance report until
the user acknowledges it.
"""
import datetime as dt
import json
import os
import re
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
ALAS_ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DATA_DIR = os.path.join(ALAS_ROOT, "config", "gg_modifier")
REPORT_PATH = os.path.join(DATA_DIR, "update_check.json")
WATCH_PATH = os.path.join(DATA_DIR, "event_watch.json")
I18N_PATH = os.path.join(ALAS_ROOT, "module", "config", "i18n", "zh-CN.json")
WIKI_API = "https://wiki.biligame.com/blhx/api.php"
WIKI_HOME = "https://wiki.biligame.com/blhx/"
CAMPAIGN_RE = re.compile(r"^(coalition|event)_(\d{8})")
EVENT_TYPES = {"coalition": "共斗", "event": "活动图"}
TASKS = ("Coalition", "Event", "EventA", "EventB", "EventC", "EventD", "EventSp")

# Re-run (复刻) watch.  ``events`` in event_watch.json overrides the defaults.
DEFAULT_WATCH_EVENTS = ["幽影迷城", "飓风与雾霭回廊"]
RERUN_MARKERS = ("复刻", "再现", "返场")
HUB_PREFIX = "碧蓝海事局"
NOTICE_WORD = "港区改建"
SELECT_PAGE = "自选轻量复刻"
PERIOD_RE = re.compile(r"\|第([一二三四五六七八九十\d]+)期\]\]")
CAMPAIGN_KEY_RE = re.compile(r"^(event|raid|coalition)_\d{8}")
OPENING_RE = re.compile(r"开启[^「」\n]{0,20}「([^」]+)」")
WIKI_DAYS = 45


def campaign_info(name):
    match = CAMPAIGN_RE.match(str(name or ""))
    if not match:
        return None
    kind, stamp = match.group(1), match.group(2)
    try:
        date = dt.datetime.strptime(stamp, "%Y%m%d").date().isoformat()
    except ValueError:
        return None
    return {
        "campaign": str(name),
        "kind": kind,
        "label": EVENT_TYPES[kind],
        "date": date,
    }


def load_instance(instance):
    path = os.path.join(ALAS_ROOT, "config", f"{instance}.json")
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def current_event(instance):
    """Return the newest coalition/event campaign configured for an instance."""
    data = load_instance(instance)
    if data is None:
        return None
    campaigns = []
    for task in TASKS:
        entry = data.get(task)
        if not isinstance(entry, dict):
            continue
        campaign = (entry.get("Campaign") or {}).get("Event")
        info = campaign_info(campaign)
        if info:
            campaigns.append(info)
    if not campaigns:
        return None
    return max(campaigns, key=lambda item: item["date"])


def coalition_campaign(instance):
    """Return the newest coalition campaign configured for an instance."""
    data = load_instance(instance)
    if data is None:
        return None
    campaigns = []
    for task in ("Coalition", "CoalitionSp"):
        entry = data.get(task)
        if not isinstance(entry, dict):
            continue
        info = campaign_info((entry.get("Campaign") or {}).get("Event"))
        if info and info["kind"] == "coalition":
            campaigns.append(info)
    if not campaigns:
        return None
    return max(campaigns, key=lambda item: item["date"])["campaign"]


def settings_path():
    return os.path.join(ALAS_ROOT, "config", "gg_modifier", "settings.json")


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def _now():
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def reset_coalition_multiplier(log=None):
    """Turn off the Coalition/CoalitionSp multiplier for a new coalition event."""
    path = settings_path()
    data = _read_json(path)
    tasks = data.get("Tasks")
    if not isinstance(tasks, dict):
        return False
    changed = False
    for task in ("Coalition", "CoalitionSp"):
        if task in tasks:
            tasks.pop(task, None)
            changed = True
    if not changed:
        return False
    try:
        _write_json(path, data)
    except OSError as error:
        if log:
            log(f"coalition multiplier reset write failed: {error}")
        return False
    if log:
        log("new coalition event; reset Coalition/CoalitionSp multiplier to off")
    return True


WIKI_HEADERS = {
    # The wiki sits behind TencentEdgeOne, which answers bare API clients with
    # an HTTP 567 JS challenge; send what the wiki's own frontend sends.
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": WIKI_HOME.rstrip("/"),
}


def _get_json(url, timeout=15):
    request = urllib.request.Request(url, headers=WIKI_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _utc_stamp(offset_days):
    moment = dt.datetime.utcnow() + dt.timedelta(days=offset_days)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _wiki_new_pages(days=WIKI_DAYS, limit=500, max_requests=8):
    """Main-namespace pages created during the last ``days`` days, newest first."""
    params = {
        "action": "query",
        "list": "recentchanges",
        "rctype": "new",
        "rcnamespace": "0",
        "rclimit": str(limit),
        "rcprop": "title|timestamp",
        "rcstart": _utc_stamp(1),
        "rcend": _utc_stamp(-days),
        "format": "json",
    }
    changes = []
    for _ in range(max_requests):
        data = _get_json(f"{WIKI_API}?{urllib.parse.urlencode(params)}")
        page = data.get("query", {}) if isinstance(data, dict) else {}
        changes.extend(page.get("recentchanges", []) or [])
        more = data.get("continue") if isinstance(data, dict) else None
        if not more:
            break
        params.update(more)
    pages = [
        {"title": str(change.get("title") or ""), "timestamp": change.get("timestamp") or ""}
        for change in changes
    ]
    pages.sort(key=lambda item: item["timestamp"], reverse=True)
    return pages


def wiki_events(days=WIKI_DAYS):
    """New wiki pages that look like event hubs or update announcements."""
    out = []
    for page in _wiki_new_pages(days=days):
        title = page["title"]
        if not any(word in title for word in ("活动专题", "活动预告", "更新公告")):
            continue
        out.append(dict(
            page,
            url=WIKI_HOME + urllib.parse.quote(title.replace(" ", "_")),
        ))
    return out


def _write_report(report):
    os.makedirs(DATA_DIR, exist_ok=True)
    temp = REPORT_PATH + ".tmp"
    with open(temp, "w", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, REPORT_PATH)


def check(instance, log=None):
    """Check the configured event type and whether the wiki has a newer page."""
    event = current_event(instance)
    coalition = coalition_campaign(instance)
    previous = _read_json(REPORT_PATH)
    last_coalition = previous.get("last_coalition") if isinstance(previous, dict) else None
    actions = []
    if coalition and coalition != last_coalition:
        if last_coalition:
            try:
                if reset_coalition_multiplier(log):
                    actions.append("reset_coalition_multiplier")
            except Exception as error:
                actions.append("reset_coalition_multiplier_failed")
                if log:
                    log(
                        "coalition multiplier reset failed: "
                        f"{type(error).__name__}: {error}"
                    )
        last_coalition = coalition
    elif coalition:
        last_coalition = coalition

    wiki = []
    status = "ok"
    message = ""
    try:
        wiki = wiki_events()
    except Exception as error:
        status = "wiki_error"
        message = f"wiki 请求失败: {type(error).__name__}: {error}"
    latest = wiki[0] if wiki else None
    if event is None:
        status = "no_config"
        message = "实例配置里没有 coalition_/event_ 活动"
    elif latest:
        try:
            wiki_date = dt.datetime.strptime(
                latest["timestamp"], "%Y-%m-%dT%H:%M:%SZ"
            ).date()
            config_date = dt.date.fromisoformat(event["date"])
            if wiki_date > config_date + dt.timedelta(days=1):
                status = "wiki_newer"
                message = "wiki 出现比配置更新的活动页，请核对更新公告"
            elif not message:
                message = "配置与 wiki 一致"
        except ValueError:
            if not message:
                message = "wiki 时间无法解析"
    elif not message:
        status = "no_wiki"
        message = "wiki 未取到活动页"
    report = {
        "time": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "instance": instance,
        "config": event,
        "coalition": coalition,
        "last_coalition": last_coalition,
        "actions": actions,
        "wiki": latest,
        "status": status,
        "message": message,
    }
    # An earlier report may already carry the re-run watch; keep it until the
    # caller refreshes it.
    if isinstance(previous.get("watch"), dict):
        report["watch"] = previous["watch"]
    try:
        _write_report(report)
    except OSError as error:
        if log:
            log(f"update check report write failed: {error}")
    if log:
        event_text = (
            f"{event['campaign']} ({event['label']})"
            if event else "未配置"
        )
        wiki_text = latest["title"] if latest else "无"
        log(
            "update check: event={} coalition={} wiki={} status={} actions={} message={}".format(
                event_text, coalition or "无", wiki_text, status,
                ",".join(actions) or "无", message,
            )
        )
    return report


# ---------------- re-run (复刻) watch ----------------

def is_rerun_title(title, name):
    """``碧蓝海事局复刻<活动名>活动专题`` and its few naming variants."""
    title = str(title or "")
    return name in title and any(marker in title for marker in RERUN_MARKERS)


def _plain(line):
    return re.sub(r"'''|</?[A-Za-z][^>]*>", "", str(line or ""))


def opens_event(line, name):
    """``开启限时大型活动「<活动名>」`` in an update notice (港区改建)."""
    plain = _plain(line)
    return any(opened.strip() == name for opened in OPENING_RE.findall(plain))


def _date_of(stamp):
    """Date of a ``YYYY-MM-DDTHH:MM:SSZ`` wiki timestamp."""
    try:
        return dt.datetime.strptime(str(stamp), "%Y-%m-%dT%H:%M:%SZ").date()
    except (TypeError, ValueError):
        return None


def _notice_date(title):
    """Date in an update-notice title, e.g. ``2026年10月22日10:00港区改建``."""
    match = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", str(title or ""))
    if not match:
        return None
    try:
        return dt.date(*(int(part) for part in match.groups()))
    except ValueError:
        return None


def _campaign_date(key):
    """Start date encoded in a campaign id such as ``event_20261022_cn``."""
    match = CAMPAIGN_KEY_RE.match(str(key or ""))
    if not match:
        return None
    try:
        return dt.datetime.strptime(match.group(0)[-8:], "%Y%m%d").date()
    except ValueError:
        return None


def _watched_since(since, name):
    try:
        return dt.date.fromisoformat(str((since or {}).get(name) or ""))
    except ValueError:
        return dt.date.min


def _wiki_text(titles):
    """Wikitext of several pages, keyed by title."""
    query = urllib.parse.urlencode({
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": "|".join(titles),
        "format": "json",
    })
    data = _get_json(f"{WIKI_API}?{query}")
    pages = data.get("query", {}).get("pages", {}) if isinstance(data, dict) else {}
    out = {}
    for page in pages.values():
        revisions = page.get("revisions") or []
        if not revisions:
            continue
        slot = (revisions[0].get("slots") or {}).get("main") or {}
        out[str(page.get("title") or "")] = slot.get("*") or ""
    return out


def _page_created(titles):
    """Creation time (first revision) of several pages, keyed by title."""
    out = {}
    for start in range(0, len(titles), 50):
        query = urllib.parse.urlencode({
            "action": "query",
            "prop": "revisions",
            "rvprop": "timestamp",
            "rvlimit": "1",
            "rvdir": "newer",
            "titles": "|".join(titles[start:start + 50]),
            "format": "json",
        })
        data = _get_json(f"{WIKI_API}?{query}")
        pages = data.get("query", {}).get("pages", {}) if isinstance(data, dict) else {}
        for page in pages.values():
            revisions = page.get("revisions") or []
            if revisions:
                out[str(page.get("title") or "")] = revisions[0].get("timestamp") or ""
    return out


def wiki_hub_reruns(names, new_pages=(), since=None):
    """Re-run hub pages created after watching started.

    Covers every ``碧蓝海事局…`` page plus anything created recently, so a hub
    is found whether or not it carries the usual prefix.
    """
    query = urllib.parse.urlencode({
        "action": "query",
        "list": "allpages",
        "apprefix": HUB_PREFIX,
        "apnamespace": "0",
        "aplimit": "500",
        "format": "json",
    })
    data = _get_json(f"{WIKI_API}?{query}")
    listing = data.get("query", {}) if isinstance(data, dict) else {}
    titles = [str(page.get("title") or "") for page in (listing.get("allpages", []) or [])]
    titles += [page["title"] for page in new_pages]
    matches = {name: [] for name in names}
    for title in titles:
        for name in names:
            if is_rerun_title(title, name) and title not in matches[name]:
                matches[name].append(title)
    # A hub of an earlier re-run must not count, so compare creation dates.
    stamps = {page["title"]: page["timestamp"] for page in new_pages}
    unknown = sorted({
        title for items in matches.values() for title in items if not stamps.get(title)
    })
    if unknown:
        stamps.update(_page_created(unknown))
    out = {}
    for name, items in matches.items():
        watched = _watched_since(since, name)
        out[name] = [
            title for title in items
            if _date_of(stamps.get(title)) is None or _date_of(stamps.get(title)) >= watched
        ]
    return out


def wiki_notice_reruns(names, new_pages, since=None):
    """Update notices (港区改建) that re-open a watched event.

    The notice for the original run reads exactly the same, so only notices
    dated after watching started count.
    """
    notices = []
    for page in new_pages:
        if NOTICE_WORD not in page["title"]:
            continue
        date = _notice_date(page["title"])
        if date is not None:
            notices.append((page["title"], date))
    out = {name: [] for name in names}
    if not notices:
        return out
    titles = sorted({title for title, _ in notices})
    texts = {}
    for start in range(0, len(titles), 50):
        texts.update(_wiki_text(titles[start:start + 50]))
    for title, date in notices:
        for line in texts.get(title, "").splitlines():
            for name in names:
                if (title not in out[name] and date >= _watched_since(since, name)
                        and opens_event(line, name)):
                    out[name].append(title)
    return out


def wiki_select_reruns(names, since=None, pool=None):
    """Watched events that enter the selectable pool of 「自选轻量复刻」.

    Since 2026-10 the game lets each player pick one earlier event for a light
    re-run instead of re-running events one by one, and the wiki expects this to
    replace ordinary re-runs, so this is how a watched event is most likely to
    come back.  ALAS only dismisses the selection screen at login.  The wiki
    lists every period's pool on one page; ``pool`` (updated in place)
    remembers which watched events were already listed last time.
    """
    pool = {} if pool is None else pool
    present = {name: False for name in names}
    best = {}
    for line in _wiki_text([SELECT_PAGE]).get(SELECT_PAGE, "").splitlines():
        date = _notice_date(line)
        period = PERIOD_RE.search(line)
        for name in names:
            if name not in line:
                continue
            present[name] = True
            # A dated line is judged by that date; an undated one only by the
            # event not having been listed last time.  The first look at an
            # undated line is just the baseline.
            fresh = date is not None and date >= _watched_since(since, name)
            if not (fresh or (name in pool and not pool[name])):
                continue
            if period and date:
                item = f"{SELECT_PAGE}·第{period.group(1)}期可选（{date.isoformat()}）"
                rank = 3
            else:
                plain = re.sub(r"\s+", " ", _plain(line)).strip()
                item = f"{SELECT_PAGE}：{plain[:60]}"
                rank = 1 if date else 0
            if rank > best.get(name, (-1, ""))[0]:
                best[name] = (rank, item)
    for name in names:
        pool[name] = present[name]
    return {name: [best[name][1]] if name in best else [] for name in names}


def _iter_labels(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str):
                yield str(key), value
            else:
                yield from _iter_labels(value)
    elif isinstance(node, list):
        for value in node:
            yield from _iter_labels(value)


def config_reruns(names, since=None, path=None):
    """Campaigns ALAS names ``复刻<活动名>``, e.g. ``event_20250912_cn``."""
    campaign = _read_json(path or I18N_PATH).get("Campaign")
    out = {name: [] for name in names}
    for key, label in _iter_labels(campaign):
        date = _campaign_date(key)
        if date is None:
            continue
        for name in names:
            if (name in label and date >= _watched_since(since, name)
                    and any(marker in label for marker in RERUN_MARKERS)):
                item = f"{key} {label}"
                if item not in out[name]:
                    out[name].append(item)
    return out


def load_watch():
    data = _read_json(WATCH_PATH)
    events = data.get("events")
    if not isinstance(events, list) or not events:
        events = list(DEFAULT_WATCH_EVENTS)
    since = data.get("watching_since")
    if not isinstance(since, dict):
        since = {}
    pool = data.get("select_pool")
    if not isinstance(pool, dict):
        pool = {}
    detections = data.get("detections")
    if not isinstance(detections, dict):
        detections = {}
    return {
        "events": [str(name) for name in events],
        "watching_since": {str(name): str(day) for name, day in since.items()},
        "select_pool": {str(name): bool(listed) for name, listed in pool.items()},
        "detections": {
            name: entry for name, entry in detections.items() if isinstance(entry, dict)
        },
    }


def pending_evidence(entry):
    """Evidence of a re-run that the user has not acknowledged yet."""
    done = set(entry.get("acknowledged") or [])
    seen = set()
    for items in (entry.get("evidence") or {}).values():
        seen.update(items or [])
    return sorted(seen - done)


def watch_reruns(log=None):
    """Look for re-runs of the watched events and remember them until acknowledged."""
    state = load_watch()
    events = state["events"]
    # Only evidence dated after an event entered the watch list counts, so the
    # original run (and any earlier re-run) is never reported as new.
    since = state["watching_since"]
    today = dt.date.today().isoformat()
    for name in events:
        since.setdefault(name, today)
    state["watching_since"] = {name: since[name] for name in events}
    found = {name: {} for name in events}
    errors = {}

    try:
        new_pages = _wiki_new_pages()
    except Exception as error:
        errors["wiki"] = f"{type(error).__name__}: {error}"
        new_pages = None
    if new_pages is not None:
        for source, scan in (("wiki", wiki_hub_reruns), ("announce", wiki_notice_reruns)):
            try:
                result = scan(events, new_pages, since)
            except Exception as error:
                errors[source] = f"{type(error).__name__}: {error}"
                continue
            for name, items in result.items():
                if items:
                    found[name][source] = items
    pool = state.setdefault("select_pool", {})
    for name in list(pool):
        if name not in events:
            del pool[name]
    try:
        result = wiki_select_reruns(events, since, pool)
    except Exception as error:
        errors["select"] = f"{type(error).__name__}: {error}"
    else:
        for name, items in result.items():
            if items:
                found[name]["select"] = items
    try:
        result = config_reruns(events, since)
    except Exception as error:
        errors["config"] = f"{type(error).__name__}: {error}"
    else:
        for name, items in result.items():
            if items:
                found[name]["config"] = items

    now = _now()
    detections = state["detections"]
    for name in list(detections):
        if name not in events:
            del detections[name]
    fresh = []
    for name in events:
        if not found[name]:
            continue
        entry = detections.setdefault(
            name, {"first_seen": now, "evidence": {}, "acknowledged": []}
        )
        entry.setdefault("evidence", {})
        entry.setdefault("acknowledged", [])
        entry["last_seen"] = now
        for source, items in found[name].items():
            known = entry["evidence"].setdefault(source, [])
            for item in items:
                if item not in known:
                    known.append(item)
                    fresh.append((name, source, item))
    state["updated_at"] = now
    try:
        _write_json(WATCH_PATH, state)
    except OSError as error:
        errors["state"] = str(error)

    pending = [name for name in events if pending_evidence(detections.get(name) or {})]
    if log:
        for name, source, item in fresh:
            log(f"event watch: re-run detected: {name} via {source}: {item}")
        log("event watch: pending={} errors={}".format(
            ", ".join(pending) or "无", ", ".join(sorted(errors)) or "无"))
    return {
        "events": events,
        "pending": pending,
        "pending_evidence": {
            name: pending_evidence(detections[name]) for name in pending
        },
        "reminders": reminder_lines(pending, detections),
        "detections": {name: detections[name] for name in events if name in detections},
        "errors": errors,
    }


SOURCE_LABELS = {
    "wiki": "wiki 复刻页",
    "announce": "港区改建公告",
    "select": "自选轻量复刻页",
    "config": "ALAS 配置",
}


def reminder_lines(pending, detections):
    """One finished line per pending event, to be repeated until acknowledged."""
    lines = []
    for name in pending:
        entry = detections.get(name) or {}
        items = pending_evidence(entry)
        sources = entry.get("evidence") or {}
        if not items:
            continue
        # Being in the selectable pool is an offer, not a re-run of its own.
        only_pool = set(items) <= set(sources.get("select") or [])
        order = list(SOURCE_LABELS) + [source for source in sources if source not in SOURCE_LABELS]
        evidence = "；".join(
            f"{SOURCE_LABELS.get(source, source)}：{item}"
            for source in order for item in sources.get(source) or []
            if item in items
        )
        found = "已进入自选轻量复刻可选池" if only_pool else "已检测到复刻"
        lines.append(
            f"【复刻提醒】{name} {found}——首次发现 {entry.get('first_seen')}，依据：{evidence}"
        )
    return lines


def acknowledge(name=None):
    """Stop reminding about ``name``; every watched event when omitted."""
    state = load_watch()
    for target in ([name] if name else list(state["events"])):
        entry = state["detections"].get(target)
        if not isinstance(entry, dict):
            continue
        done = list(entry.get("acknowledged") or [])
        done += [item for item in pending_evidence(entry) if item not in done]
        entry["acknowledged"] = done
    state["updated_at"] = _now()
    _write_json(WATCH_PATH, state)
    return [
        event for event in state["events"]
        if pending_evidence(state["detections"].get(event) or {})
    ]


def check_updates(cfg, log=None):
    """Maintenance entry point: use the first configured instance."""
    instances = cfg.get("Instances") or []
    instance = instances[0] if instances else "alas小开"
    report = check(instance, log=log)
    try:
        report["watch"] = watch_reruns(log=log)
    except Exception as error:  # never break the stop flow
        if log:
            log(f"event watch failed: {type(error).__name__}: {error}")
    try:
        _write_report(report)
    except OSError as error:
        if log:
            log(f"update check report write failed: {error}")
    return report


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("instance", nargs="?", default="alas小开")
    parser.add_argument("--ack", metavar="EVENT",
                        help="stop reminding about EVENT, or about everything with 'all'")
    parser.add_argument("--watch-only", action="store_true",
                        help="run only the re-run watch")
    args = parser.parse_args()
    if args.ack:
        target = None if args.ack == "all" else args.ack
        print(json.dumps({"pending": acknowledge(target)}, ensure_ascii=False))
    elif args.watch_only:
        print(json.dumps(watch_reruns(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(check_updates({"Instances": [args.instance]}),
                         ensure_ascii=False, indent=2))
