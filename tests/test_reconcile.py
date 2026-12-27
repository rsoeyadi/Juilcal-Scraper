"""Offline regression cases for upcoming calendar change planning."""
from copy import deepcopy
from datetime import date
import unittest

from reconcile import plan_changes
from scrape import NEW_YORK, ScrapeError, ScrapeResult, make_event_id, parse_instant


def event(number=10, when="2027-01-01T18:00:00Z", slug="recital", **edits):
    instant = parse_instant(when, "offset")
    link = f"https://www.juilliard.edu/event/{number}/{slug}"
    row = {
        "id": make_event_id(link, instant), "link": link, "dateTime": when,
        "title": "Recital", "venue": "Morse Hall", "tags": "Free",
        "dayOfWeek": instant.astimezone(NEW_YORK).strftime("%A"),
    }
    return {**row, **edits}


def batch(*events, start=date(2027, 1, 1), end=date(2027, 1, 31), pages=1):
    return ScrapeResult(list(events), pages, start, end, "juilliard")


class ReconcileTests(unittest.TestCase):
    def test_empty_database(self):
        plan = plan_changes([], batch(event()))
        self.assertEqual((plan.added, plan.changed, plan.physical_upserted), (1, 1, 1))
        self.assertTrue(plan.safe_to_publish)
        plan.ensure_safe()

    def test_offsets_and_server_metadata_do_not_trigger_writes_or_mutate_inputs(self):
        old = [event(when="2027-01-01T13:00:00-05:00", updatedAt="2026-12-21T14:00:00Z")]
        new = batch(event())
        saved = deepcopy((old, new))
        plan = plan_changes(old, new)
        self.assertEqual((plan.changed, plan.unchanged, plan.physical_upserted), (0, 1, 0))
        self.assertEqual((old, new), saved)

    def test_venue_and_tag_edits_count_once(self):
        plan = plan_changes([event()], batch(event(venue="Paul Hall", tags="Free,Music")))
        self.assertEqual((plan.updated, plan.changed, plan.physical_removed), (1, 1, 0))
        self.assertEqual((plan.renamed, plan.rescheduled), (0, 0))

    def test_rename_and_retime_are_replacements_even_if_every_hash_changed(self):
        old = [event(1), event(2), event(3)]
        new = batch(event(1, slug="new-title", title="New Title"),
                    event(2, "2027-01-01T18:05:00Z"),
                    event(3, "2027-01-02T22:00:00Z", slug="new-date", title="CANCELED: Recital"))
        plan = plan_changes(old, new)
        self.assertEqual(plan.summary(), {
            "previous": 3, "incoming": 3, "changed": 3,
            "added": 0, "updated": 3, "removed": 0, "unchanged": 0, "renamed": 1,
            "rescheduled": 2, "canceled": 1, "newly_canceled": 1,
            "ambiguous": 0, "physical_removed": 3, "physical_upserted": 3,
        })
        plan.ensure_safe()

    def test_explicit_cancellations_remain_visible_and_count_only_once(self):
        old = [event(1, title="CANCELED: Recital"), event(2)]
        new = batch(old[0], event(2, title="Cancelled – Recital"),
                    event(3, title="[Canceled] Recital"), event(4, title="The Canceled Ticket"))
        plan = plan_changes(old, new)
        self.assertEqual((plan.canceled, plan.newly_canceled, plan.removed), (3, 2, 0))
        replay = plan_changes(new.events, new)
        self.assertEqual((replay.canceled, replay.newly_canceled, replay.changed), (3, 0, 0))

    def test_different_source_numbers_never_match_even_with_identical_metadata(self):
        plan = plan_changes([event(1)], batch(event(2)))
        self.assertEqual((plan.added, plan.removed, plan.updated), (1, 1, 0))
        self.assertFalse(plan.safe_to_publish)
        with self.assertRaisesRegex(ScrapeError, "10 percent"):
            plan.ensure_safe()

    def test_exact_series_occurrences_match_and_new_show_is_an_addition(self):
        old = [event(), event(when="2027-01-02T18:00:00Z")]
        plan = plan_changes(old, batch(old[1], event(slug="renamed"), event(when="2027-01-03T18:00:00Z")))
        self.assertEqual((plan.unchanged, plan.renamed, plan.added, plan.ambiguous), (1, 1, 1, 0))
        plan.ensure_safe()

    def test_ambiguous_retimes_block_even_below_removal_limit(self):
        rest = [event(n) for n in range(20, 40)]
        shifted = event(when="2027-01-01T18:05:00Z")
        other = event(when="2027-01-02T18:00:00Z")
        history = event(when="2026-12-01T18:00:00Z")
        for prior, current in (([event(), other], [shifted, other]),
                               ([event(), other], [shifted]), ([event()], [shifted, other]),
                               ([event(), history], [shifted])):
            with self.subTest(prior=prior, current=current):
                plan = plan_changes(rest + prior, batch(*rest, *current))
                self.assertEqual((plan.ambiguous_numbers, plan.rescheduled), (("10",), 0))
                self.assertFalse(plan.safe_to_publish)
                with self.assertRaisesRegex(ScrapeError, "Ambiguous"):
                    plan.ensure_safe()

    def test_removal_of_one_show_in_series_uses_in_window_denominator(self):
        rest = [event(n) for n in range(8)]
        dropped = event(when="2027-01-02T18:00:00Z")
        history = event(when="2026-12-01T18:00:00Z")
        old = [*rest, event(), dropped, history]
        plan = plan_changes(old, batch(*rest, event()))
        self.assertEqual((plan.previous, plan.removed, plan.ambiguous), (10, 1, 0))
        plan.ensure_safe()
        with self.assertRaisesRegex(ScrapeError, "10 percent"):
            plan_changes(old[1:], batch(*rest[1:], event())).ensure_safe()

    def test_window_uses_new_york_midnight_on_both_sides_of_dst(self):
        before = event(1, "2027-03-14T04:59:59Z")
        first = event(2, "2027-03-14T05:00:00Z")
        last = event(3, "2027-03-15T03:59:59Z")
        after = event(4, "2027-03-15T04:00:00Z")
        day = date(2027, 3, 14)
        plan = plan_changes([before, first, last, after], batch(first, last, start=day, end=day))
        self.assertEqual((plan.previous, plan.unchanged, plan.removed), (2, 2, 0))
        with self.assertRaisesRegex(ScrapeError, "outside"):
            plan_changes([], batch(after, start=day, end=day))

    def test_conflicting_slugs_for_same_occurrence_rejected_in_either_input(self):
        duplicate = event(when="2027-01-01T13:00:00-05:00", slug="alias")
        with self.assertRaisesRegex(ScrapeError, "Duplicate"):
            plan_changes([event(), duplicate], batch(event()))
        with self.assertRaisesRegex(ScrapeError, "Duplicate"):
            plan_changes([], batch(event(), duplicate))

    def test_unusable_inputs_fail_closed(self):
        for row in (event(link="https://example.org/event/10/recital"), event(id="a" * 64),
                    event(dateTime="2027-01-01T18:00:00"), event(tags=None), {}):
            with self.subTest(row=row), self.assertRaises(ScrapeError):
                plan_changes([row], batch(event()))
        for result in (batch(), batch(event(), pages=0), batch(event(), end=date(2026, 12, 31))):
            with self.subTest(result=result), self.assertRaises(ScrapeError):
                plan_changes([event()], result)


if __name__ == "__main__":
    unittest.main()
