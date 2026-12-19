"""Backup source for game events: the live calendar behind https://stfc.phd/calendar.

stfc.phd keeps its calendar as hand-maintained JSON at /api/home-hub (liveCalendar section):
  templates - one per event (name, format, ops range, score text, group, flags such as meta/heroic/region)
  schedules - templateId + runs; a run is either an inclusive day range (from/to) or an exact UTC window (at/until)
Day ranges run from the daily reset (09:00 Los Angeles) on the first day to the reset after the last day,
the same convention scripts/discord_events.py uses.

The scraper uses these events when stfc.cfd stops updating: anything stfc.cfd (or the manual file) already lists
for the same event wins - see merge().
"""
import re
import zlib
from datetime import datetime, timedelta, timezone

import requests

from discord_events import _event_type, reset_utc

URL = "https://stfc.phd/api/home-hub"
HEADERS = {"Accept": "application/json", "User-Agent": "Phoenix-EU168-tracker (alliance calendar backup)"}

_FORMATS = {"sms", "slb", "xslb", "ams", "alb", "xalb", "ims", "xlb", "rlb"}
_NOISE = {"outbreak", "battlelines"}


def event_key(title):
    """Same comparable name stfc_scraper uses: no brackets, "Part N", season prefix or format suffix."""
    t = re.sub(r"\(.*?\)", " ", title or "").lower()
    t = re.sub(r"\bpart\s*\d+\b", " ", t)
    return " ".join(w for w in re.sub(r"[^a-z0-9]+", " ", t).split() if w not in _NOISE and w not in _FORMATS)


REGIONS = {"apac": "\U0001F30F APAC", "eu": "\U0001F1EA\U0001F1FA E.U.", "us": "\U0001F1FA\U0001F1F8 U.S."}


def _iso(value):
    """'2026-12-05T16:00Z' -> '2026-12-05T16:00:00.000Z'"""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _norm(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def _window(run, default_hours=24, tournament=False):
    """(startUTC, endUTC) for one run, or None if it cannot be read."""
    if tournament and run.get("from"):
        # Tournaments start at 16:00 UTC (or the run's own time) and end at the same time on the last day.
        clock = run["at"][11:16] if run.get("at") else "16:00"
        first, last = run["from"], run.get("to") or run["from"]
        return f"{first}T{clock}:00.000Z", f"{last}T{clock}:00.000Z"
    if run.get("at"):
        start = _iso(run["at"])
        end = _iso(run["until"]) if run.get("until") else (_parse(start) + timedelta(hours=default_hours)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return start, end
    if run.get("from"):
        first = datetime.strptime(run["from"], "%Y-%m-%d").date()
        last = datetime.strptime(run.get("to") or run["from"], "%Y-%m-%d").date()
        return reset_utc(first), reset_utc(last + timedelta(days=1))
    return None


def _title(tpl, run, start):
    name, fmt, region = tpl.get("name", ""), tpl.get("format"), tpl.get("region")
    if region:
        day = _parse(start)
        return f"{REGIONS.get(region, region.upper())} {name}: {day.strftime('%B')} {day.day} \u26a0\ufe0f"
    if tpl.get("id") == "maintenance":
        return "\u26a0\ufe0f Scheduled Maintenance Downtime"
    if tpl.get("id") == "alliance-tournament-rally":
        return "Alliance Tournaments: Rally"
    label = run.get("label")
    if label and label.lower() not in name.lower():
        name = f"{name} {label}"
    if fmt and not re.search(rf"-\s*{fmt}\s*$", name):
        name = f"{name} - {fmt}"
    return name


def convert(calendar):
    """liveCalendar JSON -> events in the events-data-game.json shape."""
    templates = calendar.get("templates", {})
    hidden = [_norm(k) for k, v in (calendar.get("weeklyOverrides") or {}).items() if isinstance(v, dict) and v.get("hidden")]
    events = []
    for sched in calendar.get("schedules", []):
        tpl = templates.get(sched.get("templateId"))
        if not tpl or any(_norm(sched.get("id")).startswith(h) for h in hidden):
            continue
        for run in sched.get("runs", []):
            win = _window(run, 12 if tpl.get("region") else 24, tpl.get("id", "").startswith("alliance-tournament"))
            if not win:
                continue
            start, end = win
            title = _title(tpl, run, start)
            fmt = tpl.get("format")
            ops = tpl.get("ops") or [None, None]
            desc = tpl.get("score") or tpl.get("note") or ""
            if tpl.get("region"):
                etype, prio, fmt, ops = "pvp", "incursion", "RLB", [25, None]
            elif tpl.get("id") == "maintenance":
                etype, prio = "maintenance", "arc"
            elif tpl.get("id", "").startswith("alliance-tournament"):
                etype, prio, ops = "alliance", "arc", [20, None]
            elif tpl.get("meta"):
                etype, prio = "meta", "arc"
            else:
                etype, prio = _event_type(title, desc, fmt is not None), "arc"
            events.append({
                "id": 700_000_000 + zlib.crc32(f"{title}|{start}|{fmt}|{ops[0]}".encode()) % 100_000_000,
                "title": title,
                "description": desc,
                "imageUrl": None,
                "startUTC": start,
                "endUTC": end,
                "eventType": etype,
                "eventSubType": "heroic" if tpl.get("heroic") else None,
                "eventFormat": fmt,
                "priority": prio,
                "minOpsLevel": ops[0],
                "maxOpsLevel": ops[1],
                "repeatType": "none",
                "manual": True,
                "source": "stfc.phd",
            })
    return events


def fetch_events():
    resp = requests.get(URL, headers=HEADERS, timeout=30)
    resp.raise_for_status()
    return convert(resp.json().get("liveCalendar") or {})


def _overlap(a, b):
    return (a["startUTC"] or "") < (b["endUTC"] or "") and (b["startUTC"] or "") < (a["endUTC"] or "")


def merge(live, extra):
    """Add stfc.phd events, but let what is already known win. A stfc.phd event is dropped when a known event has
    the same name and format, the same minimum ops level (or one is unset) and overlapping dates. Maintenance is
    matched on overlap alone, as the titles differ between sources. Returns (merged, dropped)."""
    index = {}
    for e in live:
        index.setdefault((event_key(e["title"]), e.get("eventFormat")), []).append(e)
    maint = [e for e in live if e.get("eventType") == "maintenance"]
    kept, dropped = [], 0
    for m in extra:
        if m["eventType"] == "maintenance":
            clash = any(_overlap(e, m) for e in maint)
        elif m["eventType"] == "alliance" and "tournament" in m["title"].lower():
            # The feeds disagree on the format of tournaments, so match on overlap alone.
            clash = any(_overlap(e, m) for e in live if "tournament" in (e["title"] or "").lower())
        else:
            clash = any(
                _overlap(e, m) and (e.get("minOpsLevel") is None or m["minOpsLevel"] is None or e["minOpsLevel"] == m["minOpsLevel"])
                for e in index.get((event_key(m["title"]), m["eventFormat"]), [])
            )
        if clash:
            dropped += 1
        else:
            kept.append(m)
    return live + kept, dropped
