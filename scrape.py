import os
import time
import random
import hashlib
from datetime import datetime
from pathlib import Path

import cloudscraper
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from supabase import create_client, Client

# ──────────────────────────────
# Load environment variables
# ──────────────────────────────
load_dotenv()

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")  # Must be service role key!

if not all([SUPABASE_URL, SUPABASE_KEY]):
    raise EnvironmentError("Missing required Supabase environment variables.")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)

# ──────────────────────────────
# Scraper setup
# ──────────────────────────────
scraper = cloudscraper.create_scraper(
    browser={"browser": "chrome", "platform": "windows", "mobile": False}
)

BASE_URL = "https://www.juilliard.edu"
CALENDAR_PATH = "/stage-beyond/performance/calendar?start_date_from=09/01/23&start_date_thru="

# ──────────────────────────────
# Utility functions
# ──────────────────────────────
def iso_day_of_week(iso_str: str) -> str:
    if iso_str.endswith("Z"):
        iso_str = iso_str[:-1] + "+00:00"
    return datetime.fromisoformat(iso_str).strftime("%A")

def make_event_id(title: str, iso_dt: str) -> str:
    return hashlib.md5(f"{title}_{iso_dt}".encode()).hexdigest()

# ──────────────────────────────
# Fetch HTML with retries for 429
# ──────────────────────────────
def fetch_html(url: str) -> BeautifulSoup:
    max_attempts = 6
    for attempt in range(max_attempts):
        resp = scraper.get(url, timeout=30)
        if resp.status_code == 429:
            wait = 2 ** attempt + random.random() * 1.5
            print(f"429 received, sleeping {wait:.1f}s …")
            time.sleep(wait)
            continue
        resp.raise_for_status()
        return BeautifulSoup(resp.text, "html.parser")
    raise RuntimeError("Too many 429 responses, aborting.")

# ──────────────────────────────
# Core scraper logic
# ──────────────────────────────
def scrape_calendar() -> list[dict]:
    events: list[dict] = []
    next_suffix = ""

    while True:
        soup = fetch_html(f"{BASE_URL}{CALENDAR_PATH}{next_suffix}")
        group_root = soup.select_one("ul.event-groups")
        if not group_root:
            Path("last_response.html").write_text(soup.prettify())
            raise RuntimeError("Unable to locate event groups. Saved last_response.html")

        for li in group_root.select("li.event-group ul.event-group-events > li.views-row.event"):
            if "event-cta" in li.get("class", []):
                continue

            title_el = li.select_one(".title-subtitle h3 span")
            time_el = li.select_one("time")
            if not (title_el and time_el):
                continue

            title = title_el.get_text(strip=True)
            iso_dt = time_el["datetime"]

            events.append({
                "id": make_event_id(title, iso_dt),
                "title": title,
                "dateTime": iso_dt,
                "venue": (li.select_one(".field--name-field-venue") or {}).get_text(strip=True),
                "link": f"{BASE_URL}{li.select_one('.title-subtitle a')['href'].split('?')[0]}",
                "tags": ",".join(
                    tag.get_text(strip=True)
                    for tag in li.select(".field--name-field-event-tags .field__item")
                ),
                "dayOfWeek": iso_day_of_week(iso_dt),
            })

        load_more = soup.select_one("a[title='Load more results']")
        if load_more:
            next_suffix = load_more["href"]
            delay = random.uniform(2.0, 5.0)
            print(f"Sleeping for {delay:.1f}s to avoid 429 …")
            time.sleep(delay)
        else:
            break

    return events

# ──────────────────────────────
# Database persistence
# ──────────────────────────────
def create_events_table():
    supabase.rpc(
        "sql",
        {
            "query": """
            CREATE TABLE IF NOT EXISTS Events (
                id        TEXT PRIMARY KEY,
                title     TEXT,
                dateTime  TIMESTAMP WITH TIME ZONE,
                venue     TEXT,
                link      TEXT,
                tags      TEXT,
                dayOfWeek TEXT
            );
            ALTER TABLE "Events" ENABLE ROW LEVEL SECURITY;
            CREATE POLICY IF NOT EXISTS "Allow service inserts"
            ON "Events"
            FOR INSERT
            WITH CHECK (true);
            """
        }
    )

def clear_events():
    supabase.rpc("sql", {"query": "TRUNCATE TABLE Events;"})

def persist_events(events: list[dict]):
    if not events:
        print("No events to persist – exiting early.")
        return
    supabase.table("Events").upsert(events).execute()

# ──────────────────────────────
# Entrypoint
# ──────────────────────────────
if __name__ == "__main__":
    print("Scraping Juilliard calendar …")
    create_events_table()
    clear_events()

    all_events = scrape_calendar()
    print(f"Found {len(all_events)} events – uploading …")
    persist_events(all_events)
    print("✅ Done!")
