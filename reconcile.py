"""Compare a complete Juilliard scrape with public EventsV2 rows without writing."""
from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime

from scrape import MAX_EVENTS, MAX_PAGES, NEW_YORK, ScrapeError, ScrapeResult, make_event_id, parse_instant


_LINK = re.compile(r"https://www\.juilliard\.edu/event/([0-9]+)/[^\s?#\\]+")
_CANCELED = re.compile(r"^\s*(?:cancell?ed\s*(?:[:–—-]|$)|\[cancell?ed\])", re.IGNORECASE)
_FIELDS = ("id", "title", "dateTime", "venue", "link", "tags", "dayOfWeek")
Row = dict[str, str]


@dataclass(frozen=True)
class ChangePlan:
    """Counts describe performances. Physical counts describe hash-keyed database rows.

    Renames and reschedules are subsets of updates. Unmatched ambiguous candidates
    remain in the proposed add/remove counts, and block the entire publication.
    """

    previous: int
    incoming: int
    unchanged: int
    renamed: int
    rescheduled: int
    canceled: int
    newly_canceled: int
    physical_removed: int
    ambiguous_numbers: tuple[str, ...]

    @property
    def ambiguous(self) -> int:
        return len(self.ambiguous_numbers)

    @property
    def physical_upserted(self) -> int:
        return self.incoming - self.unchanged

    @property
    def removed(self) -> int:
        return self.physical_removed - self.renamed - self.rescheduled

    @property
    def updated(self) -> int:
        return self.previous - self.removed - self.unchanged

    @property
    def added(self) -> int:
        return self.physical_upserted - self.updated

    @property
    def changed(self) -> int:
        return self.physical_upserted + self.removed

    @property
    def safe_to_publish(self) -> bool:
        return not self.ambiguous and 10 * self.removed <= self.previous

    def ensure_safe(self) -> None:
        if self.ambiguous:
            examples = ", ".join(self.ambiguous_numbers[:5])
            raise ScrapeError(f"Ambiguous reschedule for Juilliard event number(s) {examples}. Review before publishing")
        if not self.safe_to_publish:
            raise ScrapeError(f"Refusing to remove {self.removed} of {self.previous} performances (over 10 percent)")

    def summary(self) -> dict[str, int]:
        return {
            "previous": self.previous, "incoming": self.incoming, "changed": self.changed,
            "added": self.added, "updated": self.updated, "removed": self.removed,
            "unchanged": self.unchanged, "renamed": self.renamed, "rescheduled": self.rescheduled,
            "canceled": self.canceled, "newly_canceled": self.newly_canceled, "ambiguous": self.ambiguous,
            "physical_removed": self.physical_removed, "physical_upserted": self.physical_upserted,
        }


def _index(rows: list[Row], result: ScrapeResult, *, baseline: bool):
    """Group by source number, then exact UTC instant. Ignore database metadata."""
    groups: dict[str, dict[datetime, Row]] = {}
    ids: set[str] = set()
    counts: Counter[str] = Counter()
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(row.get(k), str) for k in _FIELDS):
            raise ScrapeError("Expected all seven public event fields for reconciliation")
        match = _LINK.fullmatch(row["link"])
        if match is None:
            raise ScrapeError("Expected a canonical Juilliard event link for reconciliation")
        number = match[1]
        instant = parse_instant(row["dateTime"], "offset")
        if instant.microsecond or make_event_id(row["link"], instant) != row["id"]:
            raise ScrapeError("Event ID does not match its source link and instant")
        counts[number] += 1
        if not result.start <= instant.astimezone(NEW_YORK).date() <= result.end:
            if baseline:
                continue
            raise ScrapeError("Incoming event outside the requested calendar window")
        group = groups.setdefault(number, {})
        if instant in group:
            raise ScrapeError(f"Duplicate occurrence for Juilliard event number {number}")
        normalized = {key: row[key] for key in _FIELDS}
        normalized["dateTime"] = instant.isoformat()
        group[instant] = normalized
        ids.add(row["id"])
    return groups, ids, counts


def plan_changes(previous_rows: list[Row], result: ScrapeResult) -> ChangePlan:
    """Plan a complete New York date window without changing either input.

    Supply the entire public baseline. Outside-window rows are never removed,
    but can disqualify an apparent one-to-one retime of a recurring performance.
    Publish the full validated result only after calling plan.ensure_safe().
    """
    if (not 1 <= result.pages <= MAX_PAGES or not 1 <= len(result.events) <= MAX_EVENTS
            or not 0 <= (result.end - result.start).days <= 731):
        raise ScrapeError("Expected a complete, bounded, nonempty calendar")
    old, old_ids, counts = _index(previous_rows, result, baseline=True)
    new, new_ids, _ = _index(result.events, result, baseline=False)
    unchanged = renamed = rescheduled = canceled = newly_canceled = 0
    ambiguous = []
    for number, incoming in new.items():
        prior = old.get(number, {})
        missing = prior.keys() - incoming.keys()
        fresh = incoming.keys() - prior.keys()
        moved = None
        if missing and fresh:
            if counts[number] == len(incoming) == 1:
                moved = prior[next(iter(missing))]
                rescheduled += 1
            else:
                ambiguous.append(number)
        for instant, row in incoming.items():
            previous = prior.get(instant)
            if previous == row:
                unchanged += 1
            elif previous and previous["link"] != row["link"]:
                renamed += 1
            if _CANCELED.match(row["title"]):
                canceled += 1
                original = previous or moved
                if not original or not _CANCELED.match(original["title"]):
                    newly_canceled += 1
    return ChangePlan(
        previous=len(old_ids), incoming=len(new_ids), unchanged=unchanged, renamed=renamed,
        rescheduled=rescheduled, canceled=canceled, newly_canceled=newly_canceled,
        physical_removed=len(old_ids - new_ids), ambiguous_numbers=tuple(sorted(ambiguous)),
    )
