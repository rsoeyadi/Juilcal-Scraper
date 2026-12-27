"""Validate complete raw calendar pages without network access."""
from datetime import date
import unittest

from scrape import ScrapeError, scrape_calendar


START = date(2026, 12, 21)
END = date(2027, 2, 18)
FORM = """
<form>
<input name="start_date_from" value="12/21/26">
<input name="start_date_thru" value="02/18/2027">
<select name="division"><option value="All" selected>Any</option></select>
<select name="tags"><option value="All">Any</option></select>
<select name="field_venue"><option value="All" selected>Any</option></select>
</form>"""


def page(first=1, count=20, next_query=None):
    rows = "".join(f"""
      <li class="views-row row-number-{n} event">
        <div class="title-subtitle"><h3><a href="/event/{n}/show">Recital</a></h3></div>
        <time datetime="2026-12-21T20:00:00Z">8:00PM</time>
      </li>""" for n in range(first, first + count))
    next_link = f'<a href="?{next_query}" rel="next">Load More</a>' if next_query else ""
    return f"""<html><body>{FORM}
    <ul class="event-groups"><li class="event-group">
      <h2 class="event-group-date" data-date="2026-12-21">December 21</h2>
      <ul class="event-group-events">{rows}</ul>
    </li></ul>{next_link}</body></html>"""


FIRST = page(next_query="page=1&start_date_from=12/21/2026&start_date_thru=02/18/27")
LAST = page(first=21, count=1)


def run(*pages, strict=True):
    source = iter(pages)
    return scrape_calendar(START, END, fetch=lambda _: next(source), sleep=lambda _: None, strict_pages=strict)


class StrictPageTests(unittest.TestCase):
    def test_all_pages_with_neutral_filters_and_global_sequence(self):
        middle = page(first=21, next_query="page=2&tags=All&division=All&field_venue=All")
        result = run(FIRST, middle, page(first=41, count=4))
        self.assertEqual((result.pages, len(result.events)), (3, 44))

    def test_full_terminal_page_is_valid(self):
        self.assertEqual(len(run(page()).events), 20)

    def test_legacy_manual_fragments_still_work(self):
        fragment = page(count=1).replace(FORM, "")
        self.assertEqual(len(run(fragment, strict=False).events), 1)
        with self.assertRaisesRegex(ScrapeError, "date-filter form"):
            run(fragment)

    def test_changed_and_missing_filters_on_later_page(self):
        for bad in (LAST.replace('value="12/21/26"', 'value="now"'),
                    LAST.replace('value="02/18/2027"', 'value="02/17/2027"'),
                    LAST.replace('name="tags"', 'name="unrelated"'),
                    LAST.replace('value="All" selected', 'value="Music" selected', 1),
                    LAST.replace('</form>', '<input name="keyword" value="Music"></form>'),
                    LAST.replace('</form>', '<input name="start_date_from" value="now"></form>')):
            with self.subTest(page=bad), self.assertRaisesRegex(ScrapeError, "Page 2"):
                run(FIRST, bad)

    def test_skipped_repeated_or_filtered_indexes_never_fetched(self):
        for query in ("page=2", "page=0", "page=1&page=2", "page=1&tags=Music", "page=1&keyword=opera"):
            with self.subTest(query=query), self.assertRaisesRegex(ScrapeError, "next-page index"):
                run(page(next_query=query))

    def test_missing_or_ambiguous_row_number(self):
        for bad in (LAST.replace("row-number-21", ""), LAST.replace("row-number-21", "row-number-21 row-number-22"),
                    page(first=20, count=1), page(first=22, count=1)):
            with self.subTest(page=bad), self.assertRaisesRegex(ScrapeError, "sequence"):
                run(FIRST, bad)

    def test_missing_nonterminal_rows_or_oversized_final_page(self):
        for bad in (page(count=19, next_query="page=1"), page(count=21)):
            with self.subTest(page=bad), self.assertRaisesRegex(ScrapeError, "event count"):
                run(bad)

    def test_page_overlap_and_slug_alias_duplicate_both_stop(self):
        for link in ("/event/1/show", "/event/1/show-renamed"):
            with self.subTest(link=link), self.assertRaisesRegex(ScrapeError, "repeats an event"):
                run(FIRST, LAST.replace("/event/21/show", link))

    def test_same_number_different_utc_instant_is_a_distinct_occurrence(self):
        later = LAST.replace("/event/21/show", "/event/1/show").replace("20:00:00Z", "21:00:00Z").replace("8:00PM", "9:00PM")
        self.assertEqual(len(run(FIRST, later).events), 21)

    def test_out_of_order_records_across_pages(self):
        earlier = LAST.replace("20:00:00Z", "19:00:00Z").replace("8:00PM", "7:00PM")
        with self.assertRaisesRegex(ScrapeError, "chronological order"):
            run(FIRST, earlier)

    def test_truncated_response_and_changed_pager_markup_fail_closed(self):
        with self.assertRaisesRegex(ScrapeError, "Truncated"):
            run(page().split("</body>")[0])
        for control in ('<a class="js-load-more" href="?page=1">More</a>',
                        '<ul data-drupal-views-infinite-scroll-pager></ul>'):
            with self.subTest(control=control), self.assertRaisesRegex(ScrapeError, "pagination control"):
                run(page().replace("</body>", control + "</body>"))


if __name__ == "__main__":
    unittest.main()
