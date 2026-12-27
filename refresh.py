"""Collect, reconcile and verify Juilcal's public calendar. Dry run unless --publish."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

import scrape
from reconcile import plan_changes
from scrape import NEW_YORK, ScrapeError, ScrapeResult

ROOT = Path(__file__).resolve().parent / "output" / "refresh"
DAILY_DAYS = 60
RUN_HOUR = 8
MAX_AGE = timedelta(hours=36)
FULL_MAX_AGE = timedelta(days=8)
RETRY_DELAY = timedelta(hours=3)


def now():
    return datetime.now(timezone.utc)


def window(today: date, full: bool):
    return today, date(today.year + 1, 12, 31) if full else today + timedelta(days=DAILY_DAYS - 1)


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def schedule(state, at):
    """Weekly on Monday, catch up later if the computer was off. Retry failures sparingly."""
    local = at.astimezone(NEW_YORK)
    today = local.date()
    if local.hour < RUN_HOUR:
        return None
    last = state.get("lastSuccessAt")
    attempt = state.get("lastAttemptAt")
    if state.get("status") != "success" and attempt and timedelta() <= at - datetime.fromisoformat(attempt) < RETRY_DELAY:
        return None
    full = state.get("lastFullSuccessAt")
    monday = today - timedelta(days=today.weekday())
    if not full or datetime.fromisoformat(full) > at or datetime.fromisoformat(full).astimezone(NEW_YORK).date() < monday:
        return "weekly"
    if last and datetime.fromisoformat(last) <= at and datetime.fromisoformat(last).astimezone(NEW_YORK).date() == today:
        return None
    return "daily"


def overdue(state, at):
    return [label for key, label, age in (
        ("lastSuccessAt", "daily", MAX_AGE), ("lastFullSuccessAt", "weekly", FULL_MAX_AGE)
    ) if not state.get(key) or not timedelta() <= at - datetime.fromisoformat(state[key]) <= age]


def notify(message: str):
    # Static AppleScript and a separate text argument. Never interpolate source HTML, keys or errors.
    script = 'on run argv\n display notification (item 1 of argv) with title "Juilcal"\nend run'
    print(message, file=sys.stderr, flush=True)
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/osascript", "-e", script, message], timeout=15, check=True)


def collect(start, end, manifest=None):
    if manifest:
        fetch = scrape.saved_page_fetcher(manifest)
        scrape.require_recent_capture(fetch.fetched_at)
        return scrape.scrape_calendar(start, end, fetch=fetch, sleep=lambda _: None, strict_pages=True)
    with requests.Session() as source:
        source.headers.update({"User-Agent": "Juilcal/2.0 (+calendar data maintenance)", "Accept": "text/html"})
        return scrape.scrape_calendar(start, end, fetch=lambda url: scrape.fetch_html(url, source), strict_pages=True)


def read_baseline(db):
    """Read all rows, including history, to detect recurring source numbers safely."""
    url = scrape.project_url() + "/rest/v1/EventsV2"
    headers = {**scrape.publishing_headers(), "Prefer": "count=exact"}
    rows = []
    total = None
    while total is None or len(rows) < total:
        params = {"select": "id,title,dateTime,venue,link,tags,dayOfWeek,updatedAt",
                  "order": "dateTime.asc,id.asc", "limit": 500, "offset": len(rows)}
        with db.get(url, headers=headers, params=params, timeout=(10, 30), allow_redirects=False) as response:
            if response.status_code not in (200, 206):
                raise ScrapeError(f"Reading calendar failed (HTTP {response.status_code})")
            page = response.json()
            count = response.headers.get("Content-Range", "").split("/")[-1]
            if not count.isdigit() or not isinstance(page, list) or (total is not None and int(count) != total):
                raise ScrapeError("Missing or inconsistent calendar row count")
            total = int(count)
            if total <= 0 or not page or len(rows) + len(page) > total:
                raise ScrapeError("Empty or incomplete production baseline")
            rows.extend(page)
    if len({e['id'] for e in rows}) != len(rows):
        raise ScrapeError("Duplicate records in calendar read")
    return rows


def supports_change_tracking(db):
    url = scrape.project_url() + "/rest/v1/CalendarRefresh"
    with db.get(url, headers=scrape.publishing_headers(), params={"select": "lastSuccessAt", "limit": 1},
                timeout=(10, 30), allow_redirects=False) as response:
        if response.status_code == 404 and response.json().get("code") in ("PGRST205", "42P01"):
            return False
        if response.status_code == 200 and isinstance(response.json(), list):
            return True
        raise ScrapeError(f"Unable to check refresh metadata (HTTP {response.status_code})")


def reconcile(db, result: ScrapeResult, report, *, publish=False, backup=None):
    previous = read_baseline(db)
    plan = plan_changes(previous, result)
    modern = supports_change_tracking(db)
    report.update(startDate=str(result.start), endDate=str(result.end), sourcePages=result.pages,
                  fetchedAt=result.export()["fetchedAt"], counts=plan.summary(), changeTracking=modern)
    plan.ensure_safe()
    if not modern and plan.previous and plan.physical_removed * 10 > plan.previous:
        raise ScrapeError("Original RPC would remove over 10% of IDs. Review time and link changes")
    if not publish:
        return
    if not plan.changed and not modern:
        report["action"] = "verified unchanged"
        return
    if plan.changed and backup:
        write_json(backup, previous)
    # New RPC records a success even on no-op. The original RPC rewrites every
    # row in its window, so skip it entirely for an unchanged calendar.
    ack = scrape.publish_events(result, session=db)
    report["ack"] = ack
    if (ack["upserted"] != len(result.events) or ack["removed"] != plan.physical_removed
            or modern and (ack.get("changed") != plan.physical_upserted
                           or ack.get("disappeared") != plan.removed or not ack.get("lastSuccessAt"))):
        raise ScrapeError("Unexpected database totals after publish. Inspect live rows before retrying")
    after = read_baseline(db)
    if plan_changes(after, result).changed:
        raise ScrapeError("Post-publication calendar differs from validated input")
    for_check = {e["id"]: e for e in after}
    for old in previous:
        day = datetime.fromisoformat(old["dateTime"]).astimezone(NEW_YORK).date()
        if not result.start <= day <= result.end and for_check.get(old["id"]) != old:
            raise ScrapeError("Rows outside the refreshed window changed during the import")
    report["action"] = "verified published" if plan.changed else "verified unchanged"


def run(args, state, at, root):
    mode = schedule(state, at) if args.mode == "scheduled" else args.mode
    if args.mode == "check":
        late = overdue(state, at)
        if late:
            raise ScrapeError("Overdue refresh: " + ", ".join(late))
        print("Daily and weekly calendars are current.")
        return
    if not mode:
        return
    start, end = window(at.astimezone(NEW_YORK).date(), mode == "weekly")
    report = {"mode": mode, "startedAt": at.isoformat(), "publish": args.publish}
    if args.publish:
        state.update(lastAttemptAt=at.isoformat(), status="running")
        write_json(root / "state.json", state)
    try:
        result = collect(start, end, args.pages_manifest)
        if now().astimezone(NEW_YORK).date() != start:
            raise ScrapeError("Calendar day changed during collection. Retry on the new date")
        with requests.Session() as db:
            reconcile(db, result, report, publish=args.publish, backup=root / "before-last-change.json")
        report["status"] = "success"
        if args.publish:
            ended = now().isoformat()
            state.update(lastSuccessAt=ended, status="success")
            if mode == "weekly":
                state["lastFullSuccessAt"] = ended
            write_json(root / "state.json", state)
    except Exception as error:
        report["status"] = "failed"
        report["error"] = str(error) if isinstance(error, ScrapeError) else type(error).__name__
        if args.publish:
            state["status"] = "failed"
            write_json(root / "state.json", state)
        raise
    finally:
        report["finishedAt"] = now().isoformat()
        filename = at.strftime("%Y%m%dT%H%M%S%fZ") + ".json"
        write_json(root / filename, report)
        print(json.dumps(report), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=["daily", "weekly", "scheduled", "check"], default="daily")
    parser.add_argument("--publish", action="store_true")
    parser.add_argument("--notify", action="store_true", help="Send failures to macOS Notification Center")
    parser.add_argument("--pages-manifest", type=Path, help="Fresh saved HTTP pages for an explicit daily/weekly run")
    args = parser.parse_args(argv)
    if args.mode in ("scheduled", "check") and args.pages_manifest:
        parser.error("Scheduled jobs always collect live pages")
    if args.mode == "check" and args.publish:
        parser.error("A health check never publishes")
    os.umask(0o077)
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        if args.mode == "check":
            # The writer may be stuck. State is atomically replaced, safe to read without the lock.
            run(args, read_json(ROOT / "state.json"), now(), ROOT)
            return 0
        with (ROOT / "lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("Another refresh is running.")
                return 0
            run(args, read_json(ROOT / "state.json"), now(), ROOT)
        return 0
    except Exception as error:
        reason = str(error) if isinstance(error, ScrapeError) else type(error).__name__
        print("Stopped: " + reason, file=sys.stderr)
        if args.notify:
            notify("Calendar checks are overdue." if args.mode == "check" else
                   "Calendar refresh failed. Check Juilcal-Scraper/output/refresh for details.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
