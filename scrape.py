"""Fetch a complete Juilliard calendar window; publishing is always explicit."""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

BASE_URL = "https://www.juilliard.edu"
CALENDAR_PATH = "/stage-beyond/performance/calendar"
NEW_YORK = ZoneInfo("America/New_York")
PAGE_DELAY_SECONDS = 15
RATE_LIMIT_DELAY_SECONDS = 60
MAX_PAGES = 500
MAX_EVENTS = 20_000
MAX_RESPONSE_BYTES = 10_000_000
SOURCE_PAGE_SIZE = 20  # Verified on the live September 2026 calendar, excluding CTA rows.


class ScrapeError(RuntimeError):
    """An incomplete or invalid scrape must never be published."""


def normalize_filter_date(value: str) -> str:
    for pattern in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(value, pattern).strftime("%m/%d/%y")
        except ValueError:
            continue
    return value


@dataclass(frozen=True)
class ScrapeResult:
    events: list[dict[str, str]]
    pages: int
    start: date
    end: date
    time_mode: str
    fetched_at: datetime | None = None

    def export(self) -> dict:
        return {
            "schemaVersion": 2, "table": "EventsV2", "complete": True,
            "fetchedAt": self.fetched_at.isoformat() if self.fetched_at else None,
            "validatedAt": datetime.now(timezone.utc).isoformat(),
            "startDate": self.start.isoformat(), "endDate": self.end.isoformat(),
            "timeMode": self.time_mode, "pages": self.pages,
            "count": len(self.events), "events": self.events,
        }


def juilliard_url(href: str, base: str = BASE_URL, *, calendar: bool = False) -> str:
    """Resolve relative links and reject unsafe/off-site destinations."""
    if not isinstance(href, str) or not href.strip():
        raise ScrapeError("Missing source URL")
    try:
        parsed = urlsplit(urljoin(base, href.strip()))
        allowed = (parsed.scheme == "https"
                   and parsed.hostname in {"juilliard.edu", "www.juilliard.edu"}
                   and parsed.port in {None, 443}
                   and not parsed.username and not parsed.password)
    except ValueError as exc:
        raise ScrapeError("Malformed source URL") from exc
    if not allowed or "\\" in href or any(ord(char) < 32 for char in href):
        raise ScrapeError("Source URL must use HTTPS on juilliard.edu")
    if calendar and parsed.path.rstrip("/") != CALENDAR_PATH:
        raise ScrapeError("Pagination escaped the calendar path")
    query = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.lower().startswith("utm_") or key.lower() in {"fbclid", "gclid"}:
            continue
        if calendar and ((key in {"division", "tags", "field_venue"} and value == "All")
                         or (key == "keyword" and not value)
                         or (key == "date_hidden" and value == "Date")):
            continue
        if calendar and key in {"start_date_from", "start_date_thru"}:
            # The source advertises MM/DD/YY, but browser/context URLs also use
            # MM/DD/YYYY. Equivalent explicit dates must identify one page.
            value = normalize_filter_date(value)
        query.append((key, value))
    return urlunsplit(("https", "www.juilliard.edu", parsed.path or "/", urlencode(sorted(query)), ""))


def calendar_url(start: date, end: date) -> str:
    return juilliard_url(CALENDAR_PATH + "?" + urlencode({
        "start_date_from": start.strftime("%m/%d/%y"),
        "start_date_thru": end.strftime("%m/%d/%y"),
    }), calendar=True)


def pagination_url(href: str, current: str, start: date, end: date) -> str:
    resolved = urlsplit(juilliard_url(href, current, calendar=True))
    query = dict(parse_qsl(resolved.query, keep_blank_values=True))
    for key, expected in (("start_date_from", start.strftime("%m/%d/%y")),
                          ("start_date_thru", end.strftime("%m/%d/%y"))):
        if key in query and query[key] != expected:
            raise ScrapeError("Pagination changed the requested date window")
        query[key] = expected
    return juilliard_url(urlunsplit((resolved.scheme, resolved.netloc, resolved.path, urlencode(query), "")), calendar=True)


def parse_instant(value: str, time_mode: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ScrapeError("Event has an invalid ISO datetime") from exc
    if time_mode == "new-york-wall":
        # Explicit compatibility mode, never inferred from a Z suffix.
        naive = parsed.replace(tzinfo=None)
        candidates = [naive.replace(tzinfo=NEW_YORK, fold=fold) for fold in (0, 1)]
        valid = [candidate for candidate in candidates
                 if candidate.astimezone(timezone.utc).astimezone(NEW_YORK).replace(tzinfo=None) == naive]
        if not valid or len({candidate.utcoffset() for candidate in valid}) != 1:
            raise ScrapeError("Ambiguous/nonexistent New York wall time; use an offset-bearing source")
        parsed = valid[0]
    elif time_mode == "offset":
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ScrapeError("Datetime needs a UTC offset; verify the source time convention")
    else:
        raise ScrapeError("Unknown source time convention")
    return parsed.astimezone(timezone.utc)


def make_event_id(link: str, instant: datetime) -> str:
    # One URL can represent several performances; titles/venues may change.
    identity = f"{link}\n{instant.isoformat(timespec='seconds')}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def source_instant(time_node, row, time_mode: str) -> datetime:
    """Cross-check the machine datetime against the calendar's visible date/time."""
    label = time_node.get_text(" ", strip=True).upper().replace(".", "")
    match = re.fullmatch(r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)", label)
    group = row.find_parent("li", class_="event-group")
    heading = group.select_one(".event-group-date[data-date]") if group else None
    if not match or heading is None:
        raise ScrapeError("Cannot verify the visible event date/time against the source datetime")
    hour, minute = int(match[1]), int(match[2] or 0)
    if not 1 <= hour <= 12 or not 0 <= minute <= 59:
        raise ScrapeError("Invalid visible event time")
    hour = hour % 12 + (12 if match[3] == "PM" else 0)
    try:
        visible_day = date.fromisoformat(heading.get("data-date", ""))
    except ValueError as exc:
        raise ScrapeError("Invalid visible event date") from exc
    value = time_node.get("datetime")
    modes = [time_mode] if time_mode != "juilliard" else ["offset", "new-york-wall"]
    for mode in modes:
        # The observed 2026 source labels NYC wall clock as Z. Do not apply that
        # repair to a nonzero explicit offset or to an unknown naive convention.
        if time_mode == "juilliard" and mode == "new-york-wall" and not value.endswith(("Z", "+00:00")):
            continue
        instant = parse_instant(value, mode)
        local = instant.astimezone(NEW_YORK)
        if local.date() == visible_day and (local.hour, local.minute) == (hour, minute):
            return instant
    raise ScrapeError("Machine datetime disagrees with the visible New York event date/time")


def parse_event(row, page_url: str, time_mode: str) -> dict[str, str]:
    title_node = row.select_one(".title-subtitle h3")
    time_node = row.select_one("time[datetime]")
    link_node = row.select_one(".title-subtitle a[href]")
    if title_node is None or time_node is None or link_node is None:
        raise ScrapeError("Event is missing a title, datetime, or source link")
    # The calendar adds a screen-reader action (", View Details") to the heading.
    for label in title_node.select(".visually-hidden"):
        label.decompose()
    title = title_node.get_text(" ", strip=True)
    if not title or len(title) > 2_000:
        raise ScrapeError("Event title is empty or too long")
    instant = source_instant(time_node, row, time_mode)
    link = juilliard_url(link_node.get("href"), page_url)
    parsed_link = urlsplit(link)
    context_keys = {"tags", "division", "start_date_from", "start_date_thru"}
    if (not re.fullmatch(r"/event/\d+/[^\s?#]+", parsed_link.path)
            or any(key not in context_keys and not (re.fullmatch(r"tags\[[0-9]+\]", key)
                                                    and re.fullmatch(r"[0-9]+", value))
                   for key, value in parse_qsl(parsed_link.query, keep_blank_values=True))):
        raise ScrapeError("Event link must identify a canonical Juilliard event page")
    # Current event links sometimes carry calendar filter context. The numbered
    # event path identifies the source independently of those search filters.
    link = urlunsplit((parsed_link.scheme, parsed_link.netloc, parsed_link.path.rstrip("/"), "", ""))
    venue_node = row.select_one(".field--name-field-venue")
    venue = venue_node.get_text(" ", strip=True) if venue_node is not None else ""
    tags = list(dict.fromkeys(node.get_text(" ", strip=True)
                             for node in row.select(".field--name-field-event-tags .field__item")))
    return {
        "id": make_event_id(link, instant), "title": title,
        "dateTime": instant.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "venue": venue, "link": link, "tags": ",".join(tag for tag in tags if tag),
        "dayOfWeek": instant.astimezone(NEW_YORK).strftime("%A"),
    }


def fetch_html(url: str, session: requests.Session, *, sleep: Callable = time.sleep) -> str:
    """Ordinary HTTP only; do not evade access controls or challenges."""
    current = juilliard_url(url, calendar=True)
    redirects = 0
    for attempt in range(5):
        try:
            response = session.get(current, timeout=(10, 30), allow_redirects=False, stream=True)
        except (requests.ConnectionError, requests.Timeout) as exc:
            if attempt == 4:
                raise ScrapeError("Calendar request failed after bounded retries") from exc
            sleep(2 ** attempt)
            continue
        with response:
            if response.status_code in {301, 302, 303, 307, 308}:
                redirects += 1
                if redirects > 3:
                    raise ScrapeError("Too many calendar redirects")
                current = juilliard_url(response.headers.get("Location", ""), current, calendar=True)
                continue
            if response.status_code in {401, 403}:
                raise ScrapeError("Juilliard denied access. Obtain an approved source/export; no bypass attempted.")
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                if attempt == 4:
                    raise ScrapeError(f"Calendar returned HTTP {response.status_code} after bounded retries")
                retry_after = response.headers.get("Retry-After", "").strip()
                delay = RATE_LIMIT_DELAY_SECONDS if response.status_code == 429 else 2 ** attempt
                if retry_after:
                    if retry_after.isdigit():
                        requested = int(retry_after)
                    else:
                        try:
                            deadline = parsedate_to_datetime(retry_after)
                            requested = (deadline - datetime.now(timezone.utc)).total_seconds()
                        except (ValueError, TypeError, OverflowError) as exc:
                            raise ScrapeError("Calendar provided an invalid Retry-After header") from exc
                    if requested > 300:
                        raise ScrapeError("Calendar requested a long Retry-After delay; try again later")
                    delay = max(delay, requested)
                sleep(delay)
                continue
            if response.status_code != 200:
                raise ScrapeError(f"Calendar returned HTTP {response.status_code}")
            if "text/html" not in response.headers.get("Content-Type", "").lower():
                raise ScrapeError("Calendar response was not HTML")
            body = bytearray()
            for chunk in response.iter_content(chunk_size=65_536):
                body.extend(chunk)
                if len(body) > MAX_RESPONSE_BYTES:
                    raise ScrapeError("Calendar HTML exceeded the response-size limit")
            return body.decode(response.encoding or "utf-8", errors="replace")
    raise ScrapeError("Calendar request exhausted its attempt limit")


def next_page_nodes(soup: BeautifulSoup) -> list:
    nodes = soup.select("a[title='Load more results'], a[rel~='next'], li.pager__item--next a")
    # A saved dynamic DOM must not lose a remaining control merely because its
    # title/rel attribute changed after a browser interaction.
    for node in soup.select("a, button"):
        if re.fullmatch(r"load\s*more(?:\s*results)?", node.get_text(" ", strip=True), re.IGNORECASE) and node not in nodes:
            nodes.append(node)
    return nodes


def event_rows(roots: list) -> list:
    """Read every direct record; a layout change must not silently discard data."""
    rows = []
    for root in roots:
        for group in root.find_all(recursive=False):
            if group.name != "li" or "event-group" not in group.get("class", []):
                raise ScrapeError("Unexpected child in event groups; source layout must be reviewed")
            lists = group.find_all("ul", class_="event-group-events", recursive=False)
            if len(lists) != 1:
                raise ScrapeError("Missing or ambiguous event record list")
            for row in lists[0].find_all(recursive=False):
                classes = set(row.get("class", []))
                if "event-cta" in classes:
                    continue
                if row.name != "li" or not {"views-row", "event"} <= classes:
                    raise ScrapeError("Unexpected event row; refusing to skip a possible record")
                rows.append(row)
    return rows


def scrape_calendar(start: date, end: date, *, time_mode: str = "juilliard", max_pages: int = MAX_PAGES,
                    fetch: Callable[[str], str], sleep: Callable = time.sleep,
                    strict_pages: bool = False) -> ScrapeResult:
    """Collect one window. Strict mode expects separate, numbered HTTP responses."""
    if start > end or (end - start).days > 731:
        raise ScrapeError("Choose an ordered date window no longer than two years")
    if not 1 <= max_pages <= MAX_PAGES:
        raise ScrapeError(f"max-pages must be between 1 and {MAX_PAGES}")
    source_page_count = getattr(fetch, "source_page_count", None)
    if source_page_count is not None and not 1 <= source_page_count <= max_pages:
        raise ScrapeError("Browser snapshot exceeds the requested source-page limit")
    next_url = calendar_url(start, end)
    visited: set[str] = set()
    pages_seen: set[str] = set()
    events: dict[str, dict[str, str]] = {}
    occurrences: set[tuple[str, str]] = set()
    previous_time = ""
    while next_url:
        if next_url in visited:
            raise ScrapeError("Pagination repeated a URL; scrape is incomplete")
        if len(visited) >= max_pages:
            raise ScrapeError("Page limit reached before the source ended; scrape is incomplete")
        visited.add(next_url)
        html = fetch(next_url)
        soup = BeautifulSoup(html, "html.parser")
        roots = soup.select("ul.event-groups")
        if not roots:
            raise ScrapeError("Expected event groups are missing; source layout/access must be reviewed")
        rows = event_rows(roots)
        if not rows:
            raise ScrapeError("Calendar page had no event records; refusing an unverified empty result")
        more = next_page_nodes(soup)
        if strict_pages:
            try:
                _validate_http_page(html, soup, rows, more, next_url, len(visited), start, end)
            except ScrapeError as exc:
                raise ScrapeError(f"Page {len(visited)}: {exc}") from exc
        fingerprint = hashlib.sha256("".join(str(root) for root in roots).encode("utf-8")).hexdigest()
        if fingerprint in pages_seen:
            raise ScrapeError("Pagination repeated event content; scrape is incomplete")
        pages_seen.add(fingerprint)
        for index, row in enumerate(rows, 1):
            try:
                event = parse_event(row, next_url, time_mode)
            except ScrapeError as exc:
                raise ScrapeError(f"Page {len(visited)}, record {index}: {exc}; nothing published") from exc
            local_day = parse_instant(event["dateTime"], "offset").astimezone(NEW_YORK).date()
            if not start <= local_day <= end:
                raise ScrapeError("Source returned an event outside the requested window; verify its date filters")
            if strict_pages:
                # The same numbered occurrence can reappear under a different URL slug.
                key = (urlsplit(event["link"]).path.split("/")[2], event["dateTime"])
                if key in occurrences:
                    raise ScrapeError(f"Page {len(visited)} repeats an event occurrence; pages may overlap")
                if event["dateTime"] < previous_time:
                    raise ScrapeError(f"Page {len(visited)} has events out of chronological order")
                occurrences.add(key)
                previous_time = event["dateTime"]
            if event["id"] in events and events[event["id"]] != event:
                raise ScrapeError("Conflicting data for one event occurrence; nothing published")
            events[event["id"]] = event
            if len(events) > MAX_EVENTS:
                raise ScrapeError("Event-count limit reached; narrow the scrape window")
        destinations = {pagination_url(node.get("href", ""), next_url, start, end) for node in more}
        if len(destinations) > 1:
            raise ScrapeError("Source has conflicting next-page links")
        next_url = destinations.pop() if destinations else ""
        if next_url:
            sleep(PAGE_DELAY_SECONDS)
    ordered = sorted(events.values(), key=lambda event: (event["dateTime"], event["id"]))
    if not ordered:
        raise ScrapeError("Refusing to publish an empty calendar")
    fetched_at = getattr(fetch, "fetched_at", datetime.now(timezone.utc))
    return ScrapeResult(ordered, source_page_count or len(visited), start, end, time_mode, fetched_at)


def browser_final_page(source_url: str, start: date, end: date) -> int:
    if not isinstance(source_url, str) or not source_url:
        raise ScrapeError("Browser snapshot requires the actual finalSourceUrl, including its final page number")
    parsed = urlsplit(juilliard_url(source_url, calendar=True))
    query = parse_qsl(parsed.query, keep_blank_values=True)
    page_values = [value for key, value in query if key == "page"]
    if len(page_values) > 1 or (page_values and not re.fullmatch(r"\d+", page_values[0])):
        raise ScrapeError("Browser snapshot has an invalid final page number")
    final_page = int(page_values[0]) if page_values else 0
    base_query = [(key, value) for key, value in query if key != "page"]
    window_url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(base_query), ""))
    if final_page >= MAX_PAGES or window_url != calendar_url(start, end):
        raise ScrapeError("Browser snapshot final URL does not match its unfiltered date window")
    return final_page


def _validate_source_filters(soup: BeautifulSoup, start: date, end: date) -> None:
    start_node = soup.select_one('input[name="start_date_from"]')
    form = start_node.find_parent("form") if start_node else None
    if form is None:
        raise ScrapeError("Missing source date-filter form")
    for name, expected in (("start_date_from", start), ("start_date_thru", end)):
        node = form.select_one(f'input[name="{name}"]')
        if node is None or normalize_filter_date(node.get("value", "")) != expected.strftime("%m/%d/%y"):
            raise ScrapeError("Source date inputs do not match the requested complete window")
    for name in ("division", "tags", "field_venue"):
        select = form.select_one(f'select[name="{name}"]')
        if select is None:
            raise ScrapeError("Missing source filter")
        selected = select.select("option[selected]") or select.select("option")[:1]
        if len(selected) != 1 or selected[0].get("value") != "All":
            raise ScrapeError("Source has an active division, tag, or venue filter")
    if any(node.get("value", "").strip() for node in form.select('input[name="keyword"]')):
        raise ScrapeError("Source has an active search filter")


def _row_numbers(rows: list) -> list[int]:
    row_numbers = []
    for row in rows:
        numbers = [int(match[1]) for value in row.get("class", [])
                   if (match := re.fullmatch(r"row-number-(\d+)", value))]
        if len(numbers) != 1:
            raise ScrapeError("Missing or ambiguous source record sequence")
        row_numbers.append(numbers[0])
    return row_numbers


def _validate_http_page(html: str, soup: BeautifulSoup, rows: list, more: list, url: str,
                        page: int, start: date, end: date) -> None:
    """Fail closed on partial, reordered or filtered raw pages before publication."""
    if soup.html is not None and not html.rstrip().lower().endswith("</html>"):
        raise ScrapeError("Truncated calendar HTML")
    _validate_source_filters(soup, start, end)
    fields = [node["name"] for node in soup.find_all(attrs={"name": True})]
    for name in ("start_date_from", "start_date_thru", "division", "tags", "field_venue"):
        if fields.count(name) != 1:
            raise ScrapeError("Ambiguous source filters")
    if len(rows) > SOURCE_PAGE_SIZE or (more and len(rows) != SOURCE_PAGE_SIZE):
        raise ScrapeError("Unexpected event count for this source page")
    first = (page - 1) * SOURCE_PAGE_SIZE + 1
    if _row_numbers(rows) != list(range(first, first + len(rows))):
        raise ScrapeError("Missing or repeated record in the source page sequence")
    if not more:
        if soup.select_one(".js-load-more, [data-drupal-views-infinite-scroll-pager], "
                           ".pager__item--next, [rel~=next]"):
            raise ScrapeError("Unrecognized pagination control; cannot verify the final page")
        return
    if len(more) != 1:
        raise ScrapeError("Ambiguous next-page links")
    href = juilliard_url(more[0].get("href", ""), url, calendar=True)
    keys = [key for key, _ in parse_qsl(urlsplit(href).query, keep_blank_values=True)]
    # The first response has no index. Its successor is ?page=1.
    expected = juilliard_url(f"{calendar_url(start, end)}&page={page}", calendar=True)
    if len(set(keys)) != len(keys) or pagination_url(href, url, start, end) != expected:
        raise ScrapeError("Unexpected next-page index or active pagination filters")


def validate_browser_snapshot(html: str, start: date, end: date, final_source_url: str) -> None:
    """Validate the source's selected filters and exhausted pagination in a DOM export."""
    soup = BeautifulSoup(html, "html.parser")
    _validate_source_filters(soup, start, end)
    if next_page_nodes(soup):
        raise ScrapeError("Browser snapshot still has Load More/next controls; it is incomplete")
    final_page = browser_final_page(final_source_url, start, end)
    rows = event_rows(soup.select("ul.event-groups"))
    if not final_page * SOURCE_PAGE_SIZE < len(rows) <= (final_page + 1) * SOURCE_PAGE_SIZE:
        raise ScrapeError("Browser snapshot event count does not cover every loaded source page; save the cumulative DOM")
    row_numbers = _row_numbers(rows)
    global_sequence = list(range(1, len(rows) + 1))
    per_page_sequence = [index % SOURCE_PAGE_SIZE + 1 for index in range(len(rows))]
    if row_numbers != global_sequence and row_numbers != per_page_sequence:
        raise ScrapeError("Browser snapshot has a missing or repeated record in its source page sequence")
    identities = [parse_event(row, final_source_url, "juilliard")["id"] for row in rows]
    if len(set(identities)) != len(identities):
        raise ScrapeError("Browser snapshot repeats event occurrences; verify that pages were loaded exactly once")


def saved_page_fetcher(manifest_path: Path) -> Callable[[str], str]:
    """Read an operator-supplied, complete saved-page manifest without network access."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("pages"), dict):
        raise ScrapeError("Saved-page manifest requires a pages object mapping source URLs to HTML filenames")
    mode = manifest.get("captureMode", "pages")
    if mode not in {"pages", "browser-complete"}:
        raise ScrapeError("Unknown saved-page capture mode")
    entries = {juilliard_url(url, calendar=True): filename for url, filename in manifest["pages"].items()}
    if len(entries) != len(manifest["pages"]):
        raise ScrapeError("Saved-page manifest repeats an equivalent source URL")
    snapshot_window = None
    if mode == "browser-complete":
        try:
            start = date.fromisoformat(manifest.get("startDate", ""))
            end = date.fromisoformat(manifest.get("endDate", ""))
        except (TypeError, ValueError) as exc:
            raise ScrapeError("Browser snapshot manifest requires explicit startDate/endDate") from exc
        if len(entries) != 1 or next(iter(entries)) != calendar_url(start, end):
            raise ScrapeError("Browser snapshot requires exactly one unfiltered source URL for its date window")
        final_source_url = manifest.get("finalSourceUrl")
        source_page_count = browser_final_page(final_source_url, start, end) + 1
        snapshot_window = (start, end, final_source_url)
    root = manifest_path.parent.resolve()
    def fetch(url: str) -> str:
        filename = entries.get(url)
        if not isinstance(filename, str):
            raise ScrapeError("Saved-page manifest is missing a required pagination URL")
        path = (root / filename).resolve()
        if not path.is_relative_to(root) or not path.is_file() or path.stat().st_size > MAX_RESPONSE_BYTES:
            raise ScrapeError("Saved HTML must be a bounded file inside the manifest directory")
        html = path.read_text(encoding="utf-8")
        if snapshot_window is not None:
            validate_browser_snapshot(html, *snapshot_window)
        return html
    if snapshot_window is not None:
        fetch.source_page_count = source_page_count
    fetch.fetched_at = None
    if manifest.get("fetchedAt") is not None:
        try:
            captured = datetime.fromisoformat(manifest["fetchedAt"])
            if captured.tzinfo is None:
                raise ValueError
            fetch.fetched_at = captured.astimezone(timezone.utc)
        except (ValueError, TypeError) as exc:
            raise ScrapeError("Saved-page fetchedAt must include a date, time and UTC offset") from exc
    return fetch


def publishing_headers() -> dict[str, str]:
    """Validate key type locally; Supabase still verifies its actual authenticity."""
    key = (os.environ.get("SUPABASE_SECRET_KEY", "").strip()
           or os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip())
    if not key:
        raise ScrapeError("Publishing requires a private SUPABASE_SECRET_KEY (legacy SUPABASE_SERVICE_ROLE_KEY is a fallback)")
    headers = {"apikey": key, "Content-Type": "application/json", "Accept": "application/json"}
    if re.fullmatch(r"sb_secret_[A-Za-z0-9_-]+", key):
        # Secret keys are opaque API keys, not JWTs. Sending them as a Bearer
        # token can trigger Invalid JWT errors in Supabase gateways.
        return headers
    if re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", key):
        try:
            payload = key.split(".")[1]
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, UnicodeDecodeError):
            claims = None
        if isinstance(claims, dict) and claims.get("role") == "service_role":
            headers["Authorization"] = f"Bearer {key}"
            return headers
    raise ScrapeError("Publishing requires a private backend secret key or a legacy service_role JWT; public, user, and malformed keys are rejected")


def project_url() -> str:
    """Use the same private project for the baseline, reconciliation and verification."""
    load_dotenv(Path(__file__).with_name(".env"))
    url = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".supabase.co")
            or parsed.username or parsed.password or parsed.port not in {None, 443}
            or parsed.path or parsed.query or parsed.fragment):
        raise ScrapeError("SUPABASE_URL must be the HTTPS project URL on supabase.co")
    return url


def require_recent_capture(fetched_at: datetime | None) -> None:
    if fetched_at is None or not 0 <= (datetime.now(timezone.utc) - fetched_at).total_seconds() < 7200:
        raise ScrapeError("Use a timestamped capture from the last two hours to refresh upcoming listings")


def publish_events(result: ScrapeResult, *, session: requests.Session) -> dict:
    """Call only the reviewed EventsV2 RPC. No generic SQL or table truncation."""
    url = project_url()
    headers = publishing_headers()
    if not result.events or result.pages < 1:
        raise ScrapeError("Publishing requires a complete, nonempty scrape")
    try:
        response = session.post(
            f"{url}/rest/v1/rpc/reconcile_events_v2",
            headers=headers,
            json={"p_events": result.events, "p_start_date": result.start.isoformat(),
                  "p_end_date": result.end.isoformat(), "p_complete": True, "p_page_count": result.pages},
            timeout=(10, 120), allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise ScrapeError("Publishing connection failed; outcome may be unknown. Inspect the database before retrying.") from exc
    with response:
        if response.status_code != 200:
            raise ScrapeError(f"Publishing refused (HTTP {response.status_code}); inspect the RPC/migration and batch")
        try:
            summary = response.json()
        except ValueError as exc:
            raise ScrapeError("Publishing returned an invalid acknowledgement; inspect the database") from exc
        if (not isinstance(summary, dict) or summary.get("table") != "EventsV2"
                or not isinstance(summary.get("upserted"), int) or not isinstance(summary.get("removed"), int)):
            raise ScrapeError("Publishing returned an unexpected acknowledgement; inspect the database")
        keys = ("table", "upserted", "removed", "changed", "replaced", "disappeared", "lastSuccessAt")
        return {key: summary[key] for key in keys if key in summary}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start-date", type=date.fromisoformat, default=datetime.now(NEW_YORK).date(),
                        metavar="YYYY-MM-DD", help="First day to include (default: today in New York)")
    parser.add_argument("--end-date", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="Last day to include (default: December 31 of the year after the start date)")
    parser.add_argument("--output", type=Path, help="JSON destination (default: output/events-START-END.json)")
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES)
    parser.add_argument("--time-mode", choices=("juilliard", "offset", "new-york-wall"), default="juilliard",
                        help="Default: verify source datetime against the visible NYC date/time, repairing the confirmed mislabeled-Z convention")
    pages = parser.add_mutually_exclusive_group()
    pages.add_argument("--pages-manifest", type=Path, help="Validate saved HTML pages locally; requires complete pagination")
    pages.add_argument("--save-pages", type=Path, help="Save source HTML in a new directory for offline review and publication")
    parser.add_argument("--publish", action="store_true", help="Publish the complete scrape through the EventsV2 service-only RPC")
    args = parser.parse_args(argv)
    try:
        if args.end_date is None:
            args.end_date = date(args.start_date.year + 1, 12, 31)
        if args.output is None:
            args.output = Path(f"output/events-{args.start_date}-{args.end_date}.json")
        with requests.Session() as session:
            session.headers.update({"User-Agent": "Juilcal/2.0 (+calendar data maintenance)", "Accept": "text/html"})
            saved_pages = {}
            if args.save_pages:
                args.save_pages.mkdir(parents=True, exist_ok=False)

            def fetch_live(url: str) -> str:
                html = fetch_html(url, session)
                if args.save_pages:
                    filename = f"page-{len(saved_pages):03}.html"
                    (args.save_pages / filename).write_text(html, encoding="utf-8")
                    saved_pages[url] = filename
                return html

            fetch = saved_page_fetcher(args.pages_manifest) if args.pages_manifest else fetch_live
            result = scrape_calendar(args.start_date, args.end_date, time_mode=args.time_mode,
                                     max_pages=args.max_pages, fetch=fetch,
                                     sleep=(lambda _: None) if args.pages_manifest else time.sleep)
            if args.save_pages:
                manifest = args.save_pages / "manifest.json"
                metadata = {"fetchedAt": result.fetched_at.isoformat(), "pages": saved_pages}
                manifest.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
                print(f"Saved {manifest} for --start-date {result.start} --end-date {result.end}.")
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(json.dumps(result.export(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"Validated {len(result.events)} events across {result.pages} pages. Wrote {args.output}.")
            if args.publish:
                if args.pages_manifest and result.end >= datetime.now(NEW_YORK).date():
                    require_recent_capture(result.fetched_at)
                print("EventsV2 reconciliation acknowledged: " + json.dumps(publish_events(result, session=session)))
            else:
                print("Dry run complete. Database was not changed.")
        return 0
    except (ScrapeError, OSError, ValueError, requests.RequestException) as exc:
        print(f"Stopped: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
