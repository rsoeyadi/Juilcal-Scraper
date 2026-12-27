import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
import scrape

FIXTURES = Path(__file__).parent / 'fixtures'
PAGE_ONE = (FIXTURES / 'calendar-page-1.html').read_text()
PAGE_TWO = (FIXTURES / 'calendar-page-2.html').read_text()
START, END = date(2026, 1, 1), date(2026, 12, 31)


def fake_jwt(role):
    # Synthetic unsigned test data: never used against a real service.
    segment = lambda value: base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip('=')
    return '.'.join((segment({'alg':'HS256','typ':'JWT'}), segment({'role':role}), 'testsignature'))


def record(html=PAGE_ONE, mode='juilliard'):
    soup = BeautifulSoup(html, 'html.parser')
    return scrape.parse_event(soup.select_one('li.views-row.event'), scrape.BASE_URL, mode)


def run_pages(pages, **options):
    iterator = iter(pages)
    seen = []
    def fetch(url):
        seen.append(url)
        return next(iterator)
    result = scrape.scrape_calendar(START, END, fetch=fetch, sleep=lambda _: None, **options)
    return result, seen


def browser_snapshot():
    soup = BeautifulSoup(PAGE_ONE + PAGE_TWO, 'html.parser')
    for node in scrape.next_page_nodes(soup):
        node.decompose()
    form = '''<form id="views-exposed-form-performance-calendar-block-1">
      <input name="start_date_from" value="01/01/2026">
      <input name="start_date_thru" value="12/31/2026">
      <select name="division"><option value="All" selected>All</option></select>
      <select name="tags"><option value="All" selected>All</option></select>
      <select name="field_venue"><option value="All" selected>All</option></select>
    </form>'''
    return form + str(soup)


class Response:
    def __init__(self, status=200, body=PAGE_ONE, headers=None, result=None):
        self.status_code = status
        self.headers = headers or {'Content-Type': 'text/html; charset=utf-8'}
        self.encoding = 'utf-8'
        self.body = body
        self.result = result
    def __enter__(self): return self
    def __exit__(self, *args): return None
    def iter_content(self, chunk_size): yield self.body.encode()
    def json(self): return self.result


class ParsingTests(unittest.TestCase):
    def test_actual_2026_mislabeled_z_is_converted_to_real_utc(self):
        event = record()
        self.assertEqual(event['dateTime'], '2026-09-16T21:30:00Z')
        self.assertEqual(event['dayOfWeek'], 'Wednesday')
        self.assertEqual(event['venue'], 'Juilliard Station')
        self.assertEqual(event['title'], 'Rush Hour Performance | Tonal Boundaries: Liszt and Carter')

    def test_true_utc_and_offset_bearing_source_are_preserved(self):
        for value in ('2026-09-16T21:30:00Z', '2026-09-16T17:30:00-04:00'):
            event = record(PAGE_ONE.replace('2026-09-16T17:30:00Z', value))
            self.assertEqual(event['dateTime'], '2026-09-16T21:30:00Z')
            self.assertEqual(event['id'], record()['id'])

    def test_title_edits_do_not_change_identity(self):
        edited = record(PAGE_ONE.replace('Rush Hour Performance | Tonal Boundaries: Liszt and Carter', 'Updated title'))
        self.assertEqual(edited['id'], record()['id'])

    def test_hidden_action_is_not_part_of_the_title(self):
        html = PAGE_ONE.replace('</span>\n</a>', '</span><span class="visually-hidden">, View Details</span>\n</a>')
        self.assertIn('class="visually-hidden"', html)
        self.assertEqual(record(html), record())
        self.assertEqual(record(html.replace('Liszt and Carter', 'View Details'))['title'],
                         'Rush Hour Performance | Tonal Boundaries: View Details')

    def test_hidden_action_alone_is_not_a_valid_title(self):
        html = PAGE_ONE.replace('<span>Rush Hour Performance | Tonal Boundaries: Liszt and Carter</span>',
                                '<span class="visually-hidden">, View Details</span>')
        with self.assertRaisesRegex(scrape.ScrapeError, 'title is empty'):
            record(html)

    def test_trailing_slash_alias_preserves_occurrence_identity(self):
        soup = BeautifulSoup(PAGE_ONE, 'html.parser')
        link = soup.select_one('.title-subtitle a')
        link['href'] += '/'
        self.assertEqual(record(str(soup))['id'], record()['id'])

    def test_observed_calendar_context_queries_do_not_change_identity(self):
        soup = BeautifulSoup(PAGE_ONE, 'html.parser')
        link = soup.select_one('.title-subtitle a')
        link['href'] += '?tags=3916&division=All&start_date_from=08/01/2026&start_date_thru=08/01/2027'
        self.assertEqual(record(str(soup))['id'], record()['id'])
        self.assertNotIn('?', record(str(soup))['link'])

    def test_distinct_occurrences_at_one_url_have_distinct_ids(self):
        later = PAGE_ONE.replace('17:30:00Z', '18:30:00Z').replace('5:30PM', '6:30PM')
        self.assertNotEqual(record(later)['id'], record()['id'])

    def test_numbered_calendar_tag_context_does_not_change_identity(self):
        soup = BeautifulSoup(PAGE_ONE, 'html.parser')
        link = soup.select_one('.title-subtitle a')
        link['href'] += '?division=All&tags%5B0%5D=3951&tags%5B1%5D=3956'
        self.assertEqual(record(str(soup)), record())
        for invalid in ('tags[0]=text', 'tags[other]=3956', 'redirect=', 'redirect=https://example.org'):
            link['href'] = '/event/187426/recital?' + invalid
            with self.assertRaises(scrape.ScrapeError):
                record(str(soup))

    def test_missing_venue_is_valid(self):
        soup = BeautifulSoup(PAGE_ONE, 'html.parser')
        soup.select_one('.field--name-field-venue').decompose()
        self.assertEqual(record(str(soup))['venue'], '')

    def test_datetime_visible_label_mismatch_stops(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'disagrees'):
            record(PAGE_ONE.replace('5:30PM', '6:30PM'))

    def test_missing_datetime_stops_entire_scrape(self):
        broken = PAGE_TWO.replace('datetime=', 'unknown=')
        with self.assertRaisesRegex(scrape.ScrapeError, 'nothing published'):
            run_pages([PAGE_ONE, broken])

    def test_wrong_date_group_stops(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'disagrees'):
            record(PAGE_ONE.replace('data-date="2026-09-16"', 'data-date="2026-09-17"'))

    def test_ambiguous_and_nonexistent_dst_wall_times_stop(self):
        for value in ('2026-11-01T01:30:00Z', '2026-03-08T02:30:00Z'):
            with self.assertRaisesRegex(scrape.ScrapeError, 'Ambiguous/nonexistent'):
                scrape.parse_instant(value, 'new-york-wall')

    def test_weekday_uses_new_york_not_utc(self):
        html = PAGE_ONE.replace('17:30:00Z', '23:30:00Z').replace('5:30PM', '11:30PM')
        event = record(html)
        self.assertEqual(event['dateTime'], '2026-09-17T03:30:00Z')
        self.assertEqual(event['dayOfWeek'], 'Wednesday')

    def test_external_and_unsafe_links_are_rejected(self):
        for value in ('https://evil.example/event/1/name', '//evil.example/a', 'javascript:alert(1)',
                      'https://www.juilliard.edu.evil.example/event/1/a', 'https://user@www.juilliard.edu/a'):
            with self.subTest(value=value), self.assertRaises(scrape.ScrapeError):
                scrape.juilliard_url(value)


class PaginationTests(unittest.TestCase):
    def test_neutral_browser_filters_normalize_but_real_filters_remain(self):
        base = scrape.calendar_url(START, END)
        neutral = base + '&division=All&tags=All&field_venue=All&date_hidden=Date&keyword='
        self.assertEqual(scrape.juilliard_url(neutral, calendar=True), base)
        self.assertNotEqual(scrape.juilliard_url(base + '&tags=3916', calendar=True), base)

    def test_browser_two_and_four_digit_dates_identify_same_window(self):
        browser_url = scrape.BASE_URL + scrape.CALENDAR_PATH + '?start_date_from=1/1/2026&start_date_thru=12/31/2026'
        self.assertEqual(scrape.juilliard_url(browser_url, calendar=True), scrape.calendar_url(START, END))
        following = scrape.pagination_url('?page=1&start_date_from=01/01/2026&start_date_thru=12/31/2026',
                                          browser_url, START, END)
        self.assertEqual(parse_qs(urlsplit(following).query)['start_date_from'], ['01/01/26'])

    def test_relative_pagination_preserves_requested_window(self):
        result, urls = run_pages([PAGE_ONE, PAGE_TWO])
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.pages, 2)
        query = parse_qs(urlsplit(urls[1]).query)
        self.assertEqual(query['page'], ['1'])
        self.assertEqual(query['start_date_from'], ['01/01/26'])
        self.assertEqual(query['start_date_thru'], ['12/31/26'])

    def test_pause_between_pages_only(self):
        pages = iter([PAGE_ONE, PAGE_TWO])
        pause = Mock()
        scrape.scrape_calendar(START, END, fetch=lambda _: next(pages), sleep=pause)
        pause.assert_called_once_with(15)

    def test_cumulative_dom_reads_all_event_group_roots(self):
        result, urls = run_pages([browser_snapshot()])
        self.assertEqual(len(result.events), 2)
        self.assertEqual(result.pages, 1)

    def test_repeated_url_stops(self):
        page = PAGE_TWO + '<a rel="next" href="?page=1">Next</a>'
        with self.assertRaisesRegex(scrape.ScrapeError, 'repeated a URL'):
            run_pages([PAGE_ONE, page])

    def test_repeated_content_stops(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'repeated event content'):
            run_pages([PAGE_ONE, PAGE_ONE.replace('?page=1', '?page=2')])

    def test_max_pages_never_returns_partial_success(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'Page limit'):
            run_pages([PAGE_ONE], max_pages=1)

    def test_empty_or_changed_markup_is_not_success(self):
        for html in ('<html>Access challenge</html>', '<ul class="event-groups"></ul>'):
            with self.assertRaises(scrape.ScrapeError): run_pages([html])

    def test_changed_record_classes_are_not_silently_skipped(self):
        changed = browser_snapshot().replace('row-number-2 views-row event', 'changed-event-class')
        with self.assertRaisesRegex(scrape.ScrapeError, 'refusing to skip'):
            run_pages([changed])

    def test_changed_pagination_window_stops(self):
        html = PAGE_ONE.replace('?page=1', '?page=1&amp;start_date_from=01/01/25')
        with self.assertRaisesRegex(scrape.ScrapeError, 'changed the requested date window'):
            run_pages([html])

    def test_out_of_window_records_stop(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'outside the requested window'):
            scrape.scrape_calendar(date(2026,9,17), date(2026,9,18), fetch=lambda _:PAGE_ONE)

    def test_conflicting_duplicate_is_not_silently_overwritten(self):
        page = PAGE_ONE.replace('title="Load more results"', 'title="unused"').replace('rel="next"', '')
        page = page.replace('Juilliard Station</div>', 'Another venue</div>')
        with self.assertRaisesRegex(scrape.ScrapeError, 'Conflicting data'):
            run_pages([PAGE_ONE, page])


class HttpAndPublishingTests(unittest.TestCase):
    def test_complete_browser_snapshot_validates_form_and_all_roots(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'calendar.html').write_text(browser_snapshot())
            manifest = root/'manifest.json'
            manifest.write_text(json.dumps({'captureMode':'browser-complete',
                'startDate':START.isoformat(), 'endDate':END.isoformat(),
                'finalSourceUrl':scrape.calendar_url(START,END),
                'pages':{scrape.calendar_url(START,END)+'&division=All&tags=All':'calendar.html'}}))
            result = scrape.scrape_calendar(START, END, fetch=scrape.saved_page_fetcher(manifest))
            self.assertEqual(len(result.events), 2)

    def test_browser_snapshot_with_remaining_load_more_control_is_incomplete(self):
        for control in ('<a href="?page=2">Load More</a>', '<button>Load More</button>'):
            with self.assertRaisesRegex(scrape.ScrapeError, 'incomplete'):
                scrape.validate_browser_snapshot(browser_snapshot()+control, START, END, scrape.calendar_url(START,END))

    def test_browser_snapshot_requires_exact_window_and_unfiltered_results(self):
        for html in (browser_snapshot().replace('value="01/01/2026"', 'value="now"'),
                     browser_snapshot().replace('value="All" selected', 'value="3916" selected')):
            with self.assertRaises(scrape.ScrapeError):
                scrape.validate_browser_snapshot(html, START, END, scrape.calendar_url(START,END))

    def test_terminal_page_alone_is_not_a_complete_browser_capture(self):
        with self.assertRaisesRegex(scrape.ScrapeError, 'every loaded source page'):
            scrape.validate_browser_snapshot(browser_snapshot(), START, END,
                                             scrape.calendar_url(START,END)+'&page=29')

    def test_browser_capture_rejects_duplicate_occurrences(self):
        # Two unique rows duplicated are still within page zero's row-count
        # bound, so this exercises occurrence-level validation independently.
        duplicate = browser_snapshot()+browser_snapshot().replace('row-number-1', 'row-number-3').replace('row-number-2', 'row-number-4')
        with self.assertRaisesRegex(scrape.ScrapeError, 'repeats event occurrences'):
            scrape.validate_browser_snapshot(duplicate, START, END,
                                             scrape.calendar_url(START,END))

    def test_final_browser_url_must_preserve_window_and_filters(self):
        for source_url in (None, scrape.calendar_url(START,END)+'&tags=3916',
                           scrape.calendar_url(START,END)+'&page=-1',
                           scrape.calendar_url(START,END)+'&page=1&page=2'):
            with self.assertRaises(scrape.ScrapeError):
                scrape.browser_final_page(source_url, START, END)

    def test_later_page_cumulative_capture_keeps_all_occurrences(self):
        soup = BeautifulSoup(browser_snapshot(), 'html.parser')
        root = soup.select_one('ul.event-group-events')
        prototype = str(root.select_one('li.views-row.event'))
        # Twenty-one distinct occurrences fit a terminal page=1 capture.
        for event_number in range(19):
            copied_html = prototype.replace('/event/187426/', f'/event/{200000+event_number}/')
            copied_html = copied_html.replace('row-number-1 ', f'row-number-{event_number+2} ')
            copied = BeautifulSoup(copied_html, 'html.parser')
            root.append(copied.select_one('li.views-row.event'))
        final_row = soup.select('ul.event-groups')[1].select_one('li.views-row.event')
        final_row['class'] = ['row-number-1', 'views-row', 'event']
        scrape.validate_browser_snapshot(str(soup), START, END, scrape.calendar_url(START,END)+'&page=1')
        result, _ = run_pages([str(soup)])
        self.assertEqual(len(result.events), 21)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'calendar.html').write_text(str(soup))
            manifest = root/'manifest.json'
            manifest.write_text(json.dumps({'captureMode':'browser-complete',
                'startDate':START.isoformat(), 'endDate':END.isoformat(),
                'finalSourceUrl':scrape.calendar_url(START,END)+'&page=1',
                'pages':{scrape.calendar_url(START,END):'calendar.html'}}))
            fetch = scrape.saved_page_fetcher(manifest)
            result = scrape.scrape_calendar(START, END, fetch=fetch)
            self.assertEqual(result.pages, 2)
            self.assertEqual(len(result.events), 21)
            with self.assertRaisesRegex(scrape.ScrapeError, 'source-page limit'):
                scrape.scrape_calendar(START, END, fetch=fetch, max_pages=1)

    def test_missing_fragment_in_earlier_source_page_is_rejected(self):
        # Twenty-five rows still meet the total bounds for page=1; skipping
        # record 7 and replacing it with a later number must nevertheless fail.
        soup = BeautifulSoup(browser_snapshot(), 'html.parser')
        roots = soup.select('ul.event-groups')
        roots[1].decompose()
        records = roots[0].select_one('ul.event-group-events')
        prototype = str(records.select_one('li.views-row.event'))
        records.clear()
        for index in list(range(1, 7))+list(range(8, 27)):
            html = prototype.replace('row-number-1 ', f'row-number-{index} ')
            html = html.replace('/event/187426/', f'/event/{200000+index}/')
            records.append(BeautifulSoup(html, 'html.parser').select_one('li.views-row.event'))
        with self.assertRaisesRegex(scrape.ScrapeError, 'missing or repeated record'):
            scrape.validate_browser_snapshot(str(soup), START, END, scrape.calendar_url(START,END)+'&page=1')

    def test_browser_manifest_cannot_relabel_filtered_snapshot_as_complete(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory)/'manifest.json'
            manifest.write_text(json.dumps({'captureMode':'browser-complete',
                'startDate':START.isoformat(), 'endDate':END.isoformat(),
                'pages':{scrape.calendar_url(START,END)+'&tags=3916':'calendar.html'}}))
            with self.assertRaisesRegex(scrape.ScrapeError, 'unfiltered source URL'):
                scrape.saved_page_fetcher(manifest)

    def test_403_stops_without_bypass_or_retry(self):
        session = Mock()
        session.get.return_value = Response(403)
        with self.assertRaisesRegex(scrape.ScrapeError, 'no bypass'):
            scrape.fetch_html(scrape.calendar_url(START, END), session, sleep=lambda _:None)
        self.assertEqual(session.get.call_count, 1)

    def test_external_redirect_is_not_followed(self):
        session = Mock()
        session.get.return_value = Response(302, headers={'Location':'https://evil.example/'})
        with self.assertRaises(scrape.ScrapeError):
            scrape.fetch_html(scrape.calendar_url(START, END), session)
        self.assertEqual(session.get.call_count, 1)

    def test_transient_failure_retries_then_succeeds(self):
        session = Mock()
        session.get.side_effect = [Response(503), Response()]
        self.assertEqual(scrape.fetch_html(scrape.calendar_url(START, END), session, sleep=lambda _:None), PAGE_ONE)

    def test_rate_limit_waits_for_cooldown_and_honors_longer_retry_after(self):
        for headers, seconds in (({}, 60), ({'Retry-After':'90'}, 90)):
            session, pause = Mock(), Mock()
            session.get.side_effect = [Response(429, headers=headers), Response()]
            self.assertEqual(scrape.fetch_html(scrape.calendar_url(START, END), session, sleep=pause), PAGE_ONE)
            pause.assert_called_once_with(seconds)

    def test_long_retry_after_stops_instead_of_retrying_early(self):
        session, pause = Mock(), Mock()
        session.get.return_value = Response(429, headers={'Retry-After':'3600'})
        with self.assertRaisesRegex(scrape.ScrapeError, 'Retry-After'):
            scrape.fetch_html(scrape.calendar_url(START, END), session, sleep=pause)
        self.assertEqual(session.get.call_count, 1)
        pause.assert_not_called()

    def test_rate_limit_honors_http_date(self):
        session, pause = Mock(), Mock()
        session.get.side_effect = [Response(429, headers={'Retry-After':'Mon, 21 Dec 2026 15:02:00 GMT'}), Response()]
        with patch.object(scrape, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 12, 21, 15, 0, tzinfo=timezone.utc)
            scrape.fetch_html(scrape.calendar_url(START, END), session, sleep=pause)
        pause.assert_called_once_with(120)

    def test_default_window_tracks_new_york_and_includes_next_year(self):
        result, _ = run_pages([PAGE_ONE, PAGE_TWO])
        with tempfile.TemporaryDirectory() as directory, patch.object(scrape, 'datetime') as clock, \
                patch.object(scrape, 'scrape_calendar', return_value=result) as collect, redirect_stdout(io.StringIO()):
            clock.now.return_value = datetime(2027, 12, 31, 22, 0, tzinfo=scrape.NEW_YORK)
            self.assertEqual(scrape.main(['--output', str(Path(directory)/'events.json')]), 0)
            clock.now.assert_any_call(scrape.NEW_YORK)
            self.assertEqual(collect.call_args.args, (date(2027,12,31), date(2028,12,31)))
            self.assertEqual(scrape.main(['--start-date', '2026-09-01', '--output', str(Path(directory)/'events.json')]), 0)
            self.assertEqual(collect.call_args.args, (date(2026,9,1), date(2027,12,31)))

    def test_default_cli_writes_output_without_publishing_or_credentials(self):
        result, _ = run_pages([PAGE_ONE, PAGE_TWO])
        with tempfile.TemporaryDirectory() as directory, patch.object(scrape, 'scrape_calendar', return_value=result), \
                patch.object(scrape, 'publish_events') as publish, redirect_stdout(io.StringIO()):
            output = Path(directory)/'events.json'
            self.assertEqual(scrape.main(['--output', str(output)]), 0)
            self.assertEqual(json.loads(output.read_text())['count'], 2)
            publish.assert_not_called()

    def test_saved_live_pages_can_be_revalidated_without_refetching(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()), \
                patch.object(scrape, 'fetch_html', side_effect=[PAGE_ONE, PAGE_TWO]) as fetch, \
                patch.object(scrape.time, 'sleep'), patch.object(scrape, 'publish_events') as publish:
            root = Path(directory)
            output, saved = root/'events.json', root/'saved'
            args = ['--start-date', str(START), '--end-date', str(END), '--output', str(output)]
            self.assertEqual(scrape.main(args + ['--save-pages', str(saved)]), 0)
            first = json.loads(output.read_text())
            self.assertEqual(first['pages'], 2)
            self.assertIsNotNone(first['fetchedAt'])
            self.assertEqual(scrape.main(args + ['--pages-manifest', str(saved/'manifest.json')]), 0)
            replay = json.loads(output.read_text())
            self.assertEqual(replay['events'], first['events'])
            self.assertEqual(replay['fetchedAt'], first['fetchedAt'])
            with redirect_stderr(io.StringIO()):
                self.assertEqual(scrape.main(args + ['--save-pages', str(saved)]), 1)
            self.assertEqual(fetch.call_count, 2)
            publish.assert_not_called()

    def test_incomplete_capture_has_no_manifest_and_cannot_publish(self):
        with tempfile.TemporaryDirectory() as directory, redirect_stderr(io.StringIO()), \
                patch.object(scrape, 'fetch_html', side_effect=[PAGE_ONE, '<html>Incomplete</html>']), \
                patch.object(scrape.time, 'sleep'), patch.object(scrape, 'publish_events') as publish:
            saved = Path(directory)/'saved'
            self.assertEqual(scrape.main(['--start-date', str(START), '--end-date', str(END),
                                          '--save-pages', str(saved), '--publish']), 1)
            self.assertFalse((saved/'manifest.json').exists())
            publish.assert_not_called()

    def test_publish_calls_only_reviewed_rpc(self):
        result, _ = run_pages([PAGE_ONE, PAGE_TWO])
        session = Mock()
        session.post.return_value = Response(result={'table':'EventsV2','upserted':2,'removed':0})
        with patch.object(scrape, 'load_dotenv'), patch.dict(os.environ, {
                'SUPABASE_URL':'https://example.supabase.co', 'SUPABASE_SECRET_KEY':'sb_secret_test_only'}, clear=True):
            self.assertEqual(scrape.publish_events(result, session=session)['upserted'], 2)
        self.assertEqual(session.post.call_args.args[0], 'https://example.supabase.co/rest/v1/rpc/reconcile_events_v2')
        self.assertFalse(session.post.call_args.kwargs['allow_redirects'])
        self.assertTrue(session.post.call_args.kwargs['json']['p_complete'])
        self.assertEqual(session.post.call_args.kwargs['headers']['apikey'], 'sb_secret_test_only')
        self.assertNotIn('Authorization', session.post.call_args.kwargs['headers'])

    def test_secret_key_is_preferred_and_trimmed_without_bearer(self):
        with patch.dict(os.environ, {'SUPABASE_SECRET_KEY':'  sb_secret_test_only  ',
                                     'SUPABASE_SERVICE_ROLE_KEY':fake_jwt('service_role')}, clear=True):
            headers = scrape.publishing_headers()
        self.assertEqual(headers['apikey'], 'sb_secret_test_only')
        self.assertNotIn('Authorization', headers)

    def test_legacy_service_jwt_fallback_uses_both_headers(self):
        token = fake_jwt('service_role')
        with patch.dict(os.environ, {'SUPABASE_SECRET_KEY':' ', 'SUPABASE_SERVICE_ROLE_KEY':' '+token+' '}, clear=True):
            headers = scrape.publishing_headers()
        self.assertEqual(headers['apikey'], token)
        self.assertEqual(headers['Authorization'], 'Bearer '+token)

    def test_invalid_public_and_user_keys_are_rejected_without_logging_values(self):
        invalid_keys = ('sb_publishable_test_only', fake_jwt('anon'), fake_jwt('authenticated'),
                        'sb_secret_', 'sb_secret_bad\nvalue', 'e30.invalid.signature', 'not-a-key')
        result, _ = run_pages([PAGE_ONE, PAGE_TWO])
        for key in invalid_keys:
            session = Mock()
            with self.subTest(key_type=key.split('_')[0]), patch.object(scrape, 'load_dotenv'), \
                    patch.dict(os.environ, {'SUPABASE_URL':'https://example.supabase.co',
                                            'SUPABASE_SECRET_KEY':key,
                                            'SUPABASE_SERVICE_ROLE_KEY':fake_jwt('service_role')}, clear=True):
                with self.assertRaises(scrape.ScrapeError) as error:
                    scrape.publish_events(result, session=session)
                self.assertNotIn(key, str(error.exception))
                session.post.assert_not_called()

    def test_missing_key_is_rejected_without_a_request(self):
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(scrape.ScrapeError, 'SUPABASE_SECRET_KEY'):
            scrape.publishing_headers()

    def test_saved_manifest_requires_every_page_and_confines_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root/'one.html').write_text(PAGE_ONE)
            manifest = root/'manifest.json'
            manifest.write_text(json.dumps({'pages':{scrape.calendar_url(START, END):'one.html'}}))
            with self.assertRaisesRegex(scrape.ScrapeError, 'missing a required pagination URL'):
                scrape.scrape_calendar(START, END, fetch=scrape.saved_page_fetcher(manifest), sleep=lambda _:None)
            manifest.write_text(json.dumps({'pages':{scrape.calendar_url(START, END):'../outside.html'}}))
            with self.assertRaisesRegex(scrape.ScrapeError, 'inside the manifest directory'):
                scrape.saved_page_fetcher(manifest)(scrape.calendar_url(START, END))


if __name__ == '__main__':
    unittest.main()
import base64
