"""Private runner, publication and alert behavior without network access."""
from contextlib import redirect_stdout, redirect_stderr
from datetime import date, datetime, timedelta, timezone
import fcntl
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import refresh
import scrape
import schedule_macos
from test_reconcile import event, batch

MONDAY = datetime(2026, 12, 21, 13, 15, tzinfo=timezone.utc)


class ScheduleTests(unittest.TestCase):
    def test_exact_sixty_calendar_days_and_weekly_horizon(self):
        self.assertEqual(refresh.window(date(2026,12,21), False), (date(2026,12,21), date(2027,2,18)))
        self.assertEqual(refresh.window(date(2027,1,1), True), (date(2027,1,1), date(2028,12,31)))
        self.assertEqual(refresh.window(date(2028,2,1), False)[1], date(2028,3,31))

    def test_catch_up_after_login_and_skip_already_done(self):
        self.assertIsNone(refresh.schedule({}, MONDAY - timedelta(minutes=16)))
        self.assertEqual(refresh.schedule({}, MONDAY), "weekly")
        state = {"lastSuccessAt": MONDAY.isoformat(), "lastFullSuccessAt": MONDAY.isoformat()}
        self.assertIsNone(refresh.schedule(state, MONDAY + timedelta(hours=5)))
        self.assertEqual(refresh.schedule(state, MONDAY + timedelta(days=1)), "daily")
        self.assertEqual(refresh.schedule(state, MONDAY + timedelta(days=8)), "weekly")
        state["lastSuccessAt"] = (MONDAY + timedelta(days=7)).isoformat()
        self.assertEqual(refresh.schedule(state, MONDAY + timedelta(days=7)), "weekly")

    def test_schedule_honors_new_york_dst(self):
        summer = datetime(2027,7,5,12,15,tzinfo=timezone.utc)
        self.assertEqual(refresh.schedule({}, summer), "weekly")
        self.assertIsNone(refresh.schedule({}, summer - timedelta(hours=1)))

    def test_cooldown_and_monitor(self):
        state = {"lastAttemptAt": MONDAY.isoformat(), "status":"failed"}
        self.assertIsNone(refresh.schedule(state, MONDAY + timedelta(hours=2)))
        self.assertEqual(refresh.schedule(state, MONDAY + timedelta(hours=3)), "weekly")
        self.assertEqual(refresh.overdue(state, MONDAY), ["daily","weekly"])
        state["lastSuccessAt"] = state["lastFullSuccessAt"] = MONDAY.isoformat()
        self.assertEqual(refresh.overdue(state, MONDAY + timedelta(days=2)), ["daily"])
        self.assertEqual(refresh.overdue(state, MONDAY - timedelta(days=1)), ["daily", "weekly"])

    def test_launch_agents_only_publisher_can_write(self):
        job = schedule_macos.definition("scheduled")
        monitor = schedule_macos.definition("check")
        self.assertIn("--publish", job["ProgramArguments"])
        self.assertNotIn("--publish", monitor["ProgramArguments"])
        for spec in [job, monitor]:
            self.assertIn("--notify",spec["ProgramArguments"])
            self.assertNotIn("EnvironmentVariables",spec)
            self.assertNotIn("SUPABASE",str(spec))

    def test_missing_and_stale_snapshots_cannot_claim_an_upcoming_refresh(self):
        for stamp in (None, refresh.now() - timedelta(hours=5), refresh.now() + timedelta(minutes=5)):
            with self.assertRaises(scrape.ScrapeError):
                scrape.require_recent_capture(stamp)
        scrape.require_recent_capture(refresh.now() - timedelta(minutes=5))


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.db = Mock()
        self.report = {}
        self.previous = [event(1), event(2)]
        self.incoming = batch(event(1,title="CANCELED: Recital"), event(2))
        self.read = self.enterContext(patch.object(refresh,"read_baseline",side_effect=[self.previous,self.incoming.events]))
        self.modern = self.enterContext(patch.object(refresh,"supports_change_tracking",return_value=True))
        self.post = self.enterContext(patch.object(scrape,"publish_events",return_value={
            "upserted":2, "changed":1, "removed":0, "disappeared":0, "lastSuccessAt":MONDAY.isoformat(),
        }))

    def test_preview_is_read_only(self):
        refresh.reconcile(self.db,self.incoming,self.report)
        self.post.assert_not_called()
        self.assertEqual(self.report["counts"]["newly_canceled"],1)

    def test_all_changes_in_one_transaction_then_verify(self):
        refresh.reconcile(self.db,self.incoming,self.report,publish=True)
        self.post.assert_called_once_with(self.incoming, session=self.db)
        self.assertEqual(self.read.call_count,2)

    def test_legacy_noop_does_not_touch_the_database(self):
        self.modern.return_value = False
        refresh.reconcile(self.db,batch(*self.previous),self.report,publish=True)
        self.post.assert_not_called()
        self.assertEqual(self.report["action"],"verified unchanged")

    def test_new_rpc_can_update_heartbeat_without_rewriting_rows(self):
        self.read.side_effect = [self.previous,self.previous]
        self.post.return_value["changed"]=0
        refresh.reconcile(self.db,batch(*self.previous),self.report,publish=True)
        self.post.assert_called_once()

    def test_unchanged_legacy_and_new_removal_guards(self):
        self.modern.return_value = False
        with self.assertRaisesRegex(scrape.ScrapeError,"Original RPC"):
            refresh.reconcile(self.db,batch(event(1,slug="changed"),event(2)),self.report,publish=True)
        self.read.side_effect = [self.previous]
        self.modern.return_value = True
        with self.assertRaisesRegex(scrape.ScrapeError,"over 10 percent"):
            refresh.reconcile(self.db,batch(event(1)),self.report,publish=True)
        self.post.assert_not_called()

    def test_wrong_ack_stops_without_retry(self):
        self.post.return_value["changed"] = 0
        with self.assertRaisesRegex(scrape.ScrapeError,"Unexpected database"):
            refresh.reconcile(self.db,self.incoming,self.report,publish=True)
        self.post.assert_called_once()

    def test_wrong_post_state_does_not_mark_success(self):
        self.read.side_effect = [self.previous,self.previous]
        with self.assertRaisesRegex(scrape.ScrapeError,"differs"):
            refresh.reconcile(self.db,self.incoming,self.report,publish=True)
        self.post.assert_called_once()

    def test_preserves_backup_and_verifies_historical_rows(self):
        prior = self.previous + [event(3, when="2026-09-09T13:00:00Z")]
        self.read.side_effect = [prior, self.incoming.events]
        with tempfile.TemporaryDirectory() as directory:
            backup = Path(directory)/"before.json"
            with self.assertRaisesRegex(scrape.ScrapeError,"outside the refreshed window"):
                refresh.reconcile(self.db,self.incoming,self.report,publish=True,backup=backup)
            self.assertEqual(json.loads(backup.read_text()),prior)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(refresh,"ROOT",self.root))
        self.enterContext(patch.object(refresh,"now",return_value=MONDAY))
        self.enterContext(patch.object(refresh.os,"umask"))
        self.alert = self.enterContext(patch.object(refresh,"notify"))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

    def test_failed_run_is_logged_and_does_not_advance_success_or_leak_credentials(self):
        refresh.write_json(self.root/"state.json", {"lastSuccessAt":"2026-12-19T15:00:00Z"})
        with patch.object(refresh,"collect",side_effect=ValueError("secret-value")):
            self.assertEqual(refresh.main(["--mode","scheduled","--notify","--publish"]),1)
        state = refresh.read_json(self.root/"state.json")
        self.assertEqual(state["status"],"failed")
        self.assertEqual(state["lastSuccessAt"],"2026-12-19T15:00:00Z")
        self.alert.assert_called_once()
        self.assertNotIn("secret-value",self.output.getvalue() + str(self.alert.mock_calls))
        self.assertEqual(json.loads(self.output.getvalue())["error"],"ValueError")

    def test_scheduler_skips_overlap_but_monitor_still_runs(self):
        with (self.root/"lock").open("a") as lock, patch.object(refresh,"collect") as collect:
            fcntl.flock(lock,fcntl.LOCK_EX)
            self.assertEqual(refresh.main(["--mode","scheduled","--publish"]),0)
            self.assertEqual(refresh.main(["--mode","check","--notify"]),1)
            self.alert.assert_called_once()
            collect.assert_not_called()

    def test_dry_run_does_not_advance_last_success(self):
        with patch.object(refresh,"collect"), patch.object(refresh,"reconcile") as reconcile:
            self.assertEqual(refresh.main([]),0)
            self.assertFalse((self.root/"state.json").exists())
            self.assertFalse(reconcile.call_args.kwargs["publish"])

    def test_weekly_success_counts_for_both_checks_and_is_not_repeated(self):
        with patch.object(refresh,"collect") as collect, patch.object(refresh,"reconcile"):
            for _ in range(2):
                self.assertEqual(refresh.main(["--mode","scheduled","--publish"]),0)
            collect.assert_called_once_with(MONDAY.date(),date(2027,12,31),None)
        self.assertEqual(refresh.main(["--mode","check"]),0)
        self.alert.assert_not_called()

    def test_numeric_http_error_codes_do_not_mask_database_failure(self):
        with patch.object(scrape,"project_url",return_value="https://example.supabase.co"), \
                patch.object(scrape,"publishing_headers",return_value={}):
            db = Mock()
            response = db.get.return_value = Mock()
            response.__enter__ = Mock(return_value=response)
            response.__exit__ = Mock(return_value=False)
            response.status_code=404
            for code in ("42P01","PGRST205"):
                response.json.return_value={"code":code}
                self.assertFalse(refresh.supports_change_tracking(db))
            response.status_code=403
            with self.assertRaises(scrape.ScrapeError):
                refresh.supports_change_tracking(db)


if __name__ == "__main__":
    unittest.main()
