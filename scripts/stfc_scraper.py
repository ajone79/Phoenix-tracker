import requests
import json
import os
import re
from datetime import datetime, timezone

URL = "https://stfc-cfd-api.fly.dev/api/events"
HEADERS = {
    "Origin": "https://stfc.cfd",
    "Referer": "https://stfc.cfd/",
    "Accept": "*/*",
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
}

OUT_FILE = "events-data-game.json"
# Hand-written events (e.g. test events, or events copied from the official Discord while stfc.cfd is behind)
# merged into the output so a scrape never wipes them. Anything stfc.cfd also lists wins over these.
MANUAL_FILE = "scripts/manual-events.json"


def strip_html(text):
    if not text:
        return ""
    return re.sub(r"<[^>]+>", "", text).strip()


_FORMATS = {"sms", "slb", "xslb", "ams", "alb", "xalb", "ims", "xlb", "rlb"}
_NOISE = {"outbreak", "battlelines"}


def _event_key(title):
    """Comparable name for an event: no brackets, season prefix, "Part N" or format suffix."""
    t = re.sub(r"\(.*?\)", " ", title or "").lower()
    t = re.sub(r"\bpart\s*\d+\b", " ", t)
    words = [w for w in re.sub(r"[^a-z0-9]+", " ", t).split() if w not in _NOISE and w not in _FORMATS]
    return " ".join(words)


def _event_format(e):
    """eventFormat, or the "- SMS" style suffix of the title when the feed leaves it empty."""
    if e.get("eventFormat"):
        return e["eventFormat"]
    m = re.search(r"-\s*(sms|slb|xslb|ams|alb|xalb|ims|xlb|rlb)\b", e.get("title") or "", re.I)
    return m.group(1).upper() if m else None


def merge_manual(slim, manual):
    """Add hand-written events, but let stfc.cfd win: a manual event is dropped as soon as the feed
    has an event with the same name and format whose dates overlap it. Returns (merged, dropped)."""
    live = {}
    for e in slim:
        live.setdefault((_event_key(e["title"]), _event_format(e)), []).append(e)
    kept, dropped = [], 0
    for m in manual:
        clash = any(
            (e["startUTC"] or "") < (m["endUTC"] or "") and (m["startUTC"] or "") < (e["endUTC"] or "")
            for e in live.get((_event_key(m["title"]), _event_format(m)), [])
        )
        if clash:
            dropped += 1
        else:
            kept.append(m)
    return slim + kept, dropped


def load_previous():
    """Events from the last run without the hand-written/backup ones (those are rebuilt every run)."""
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            return [e for e in json.load(f).get("events", []) if not e.get("manual")]
    except (OSError, ValueError):
        return []


def load_previous_phd():
    """stfc.phd events from the last run, used when stfc.phd cannot be reached."""
    try:
        with open(OUT_FILE, encoding="utf-8") as f:
            return [e for e in json.load(f).get("events", []) if e.get("source") == "stfc.phd"]
    except (OSError, ValueError):
        return []


def main():
    try:
        response = requests.get(URL, headers=HEADERS, timeout=30)
        response.raise_for_status()
        raw_events = response.json()
        print(f"Fetched {len(raw_events)} events from stfc.cfd")
    except Exception as exc:  # noqa: BLE001 - stfc.cfd being down must not stop the backup sources
        raw_events = None
        print(f"stfc.cfd unavailable ({exc}); keeping its events from the last run")

    if raw_events is None:
        slim = load_previous()
        print(f"{len(slim)} events kept from {OUT_FILE}")
        return finish(slim)

    filtered = [
        e for e in raw_events
        if e.get("eventType") != "stream" and e.get("eventSubType") != "cc"
    ]
    print(f"{len(raw_events) - len(filtered)} content-creator/stream events excluded")
    print(f"{len(filtered)} events remaining")

    slim = []
    for e in filtered:
        slim.append({
            "id": e.get("id"),
            "title": e.get("title", ""),
            "description": strip_html(e.get("description", "")),
            "imageUrl": e.get("imageUrl"),
            "startUTC": e.get("startTime"),
            "endUTC": e.get("endTime"),
            "eventType": e.get("eventType") or "",
            "eventSubType": e.get("eventSubType"),
            "eventFormat": e.get("eventFormat"),
            "priority": e.get("priority", "normal"),
            "minOpsLevel": e.get("minOpsLevel"),
            "maxOpsLevel": e.get("maxOpsLevel"),
            "repeatType": e.get("repeatType", "none"),
        })

    return finish(slim)


def finish(slim):
    if os.path.exists(MANUAL_FILE):
        with open(MANUAL_FILE, encoding="utf-8") as f:
            manual = json.load(f)
        slim, dropped = merge_manual(slim, manual)
        print(f"{len(manual) - dropped} manual events merged from {MANUAL_FILE} ({dropped} superseded by stfc.cfd)")

    # Backup source: the official #event-information post, copied into Supabase via Discord. Never fatal.
    try:
        import discord_events
        backup = discord_events.fetch_events()
        slim, dropped = merge_manual(slim, backup)
        print(f"{len(backup) - dropped} events added from the official Discord post ({dropped} already known)")
    except Exception as exc:  # noqa: BLE001 - a Discord/Supabase hiccup must not stop the scrape
        print(f"Discord backup skipped: {exc}")

    # Second backup source: the hand-maintained live calendar on stfc.phd. Never fatal.
    try:
        import phd_calendar
        extra = phd_calendar.fetch_events()
        slim, dropped = phd_calendar.merge(slim, extra)
        print(f"{len(extra) - dropped} events added from stfc.phd ({dropped} already known)")
    except Exception as exc:  # noqa: BLE001
        print(f"stfc.phd backup skipped: {exc}")
        try:
            import phd_calendar
            slim, dropped = phd_calendar.merge(slim, load_previous_phd())
            print(f"stfc.phd events kept from the last good run ({dropped} now known elsewhere)")
        except Exception as keep_exc:  # noqa: BLE001
            print(f"Could not keep earlier stfc.phd events: {keep_exc}")

    slim.sort(key=lambda e: e["startUTC"] or "")

    payload = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "events": slim,
    }

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)

    print(f"Wrote {OUT_FILE}")


if __name__ == "__main__":
    main()
