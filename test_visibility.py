from datetime import datetime, timedelta, timezone
import json
import unittest
from unittest.mock import patch

import anime_tweet_bot as bot
import studio
import visibility


class VisibilityTests(unittest.TestCase):
    def test_one_daily_owner_read(self):
        now = studio.START + timedelta(days=2)
        state = {}
        with patch.object(studio.requests, "get") as get:
            get.return_value.json.return_value = {"data": {
                "username": "OutakoNews", "public_metrics": {"followers_count": 0},
                "protected": False, "withheld": {"country_codes": ["SA"]}}}
            for _ in range(2):
                studio.followers(state, "mock", now)
            get.assert_called_once()
            self.assertIn("protected", get.call_args.kwargs["params"]["user.fields"])
            account = state["visibility"]["account"]
            self.assertIs(account["protected"], False)
            self.assertIs(account["withheld_sa"], True)
            self.assertEqual(state["audience_status"], "ok")
            self.assertEqual(state["audience_at"], account["checked_at"])

    def test_no_false_negative(self):
        self.assertIsNone(visibility.indicators({}, "protected")["protected"])
        self.assertIsNone(visibility.indicators({}, "protected")["withheld_sa"])
        self.assertIsNone(visibility.indicators({"protected": "false"}, "protected")["protected"])

    def test_credit_pause_preserves_metrics_and_recovers(self):
        now = datetime(2027, 1, 1, 9, tzinfo=timezone.utc)
        old = dict(views=13, updated_at=(now - timedelta(hours=7)).isoformat())
        items = [dict(tweet_id="1", date="2027-01-01", metrics=old.copy())]
        audit = {}
        with patch.object(bot, "datetime", wraps=datetime) as clock, patch.object(bot.requests, "get") as get:
            clock.now.return_value = now
            get.return_value.ok = False
            get.return_value.status_code = 402
            self.assertEqual(bot.refresh_metrics_batch(items, [], "mock", audit=audit), (False, "mock"))
            audit = json.loads(json.dumps(audit))
            self.assertEqual(audit, {"metrics_402_at": now.isoformat()})
            clock.now.return_value = now + timedelta(minutes=119)
            bot.refresh_metrics_batch(items, [], "mock", audit=audit)
            get.assert_called_once()
            self.assertEqual(items[0]["metrics"], old)
            clock.now.return_value = now + timedelta(hours=2)
            get.return_value.ok = True
            get.return_value.json.return_value = {"data": [
                {"id": "1", "public_metrics": {"impression_count": 18}}]}
            self.assertTrue(bot.refresh_metrics_batch(items, [], "mock", audit=audit)[0])
            self.assertEqual(get.call_count, 2)
            self.assertNotIn("metrics_402_at", audit)
            self.assertEqual(items[0]["metrics"]["views"], 18)

    def test_pause_does_not_block_new_riyadh_day(self):
        now = datetime(2026, 12, 31, 21, 1, tzinfo=timezone.utc)
        audit = {"metrics_402_at": (now - timedelta(minutes=30)).isoformat()}
        with patch.object(bot, "datetime", wraps=datetime) as clock, patch.object(bot.requests, "get") as get:
            clock.now.return_value = now
            get.return_value.ok = False
            get.return_value.status_code = 402
            bot.refresh_metrics_batch([dict(tweet_id="1", date="2026-12-31")], [], "mock", audit=audit)
            get.assert_called_once()

    def test_batch(self):
        now = datetime.now(timezone.utc)
        items = [dict(tweet_id=str(i), date=now.date().isoformat(), posted_at=now.isoformat())
                 for i in range(1, 5)]
        audit = {"posts": {"old": {"checked_at": (now-timedelta(days=8)).isoformat()}}}
        with patch.object(bot.requests, "get") as get:
            get.return_value.json.return_value = {
                "data": [{"id": "1", "possibly_sensitive": True, "public_metrics": {"impression_count": 0}},
                         {"id": "2", "possibly_sensitive": False}],
                "errors": [{"resource_id": "3", "type": "https://api.x.com/2/problems/resource-not-found",
                            "detail": "do not store"}]}
            self.assertTrue(bot.refresh_metrics_batch(items, [], "mock", audit=audit)[0])
            get.assert_called_once()
            params = get.call_args.kwargs["params"]
            self.assertIn("possibly_sensitive", params["tweet.fields"])
            self.assertEqual(params["ids"], "1,2,3,4")
        self.assertEqual(items[0]["metrics"]["views"], 0)
        self.assertNotIn("metrics", items[1])
        records = audit["posts"]
        self.assertNotIn("old", records)
        self.assertTrue(records["1"]["possibly_sensitive"])
        self.assertEqual(records["2"]["lookup"], "returned")
        self.assertEqual(records["3"]["lookup"], "resource-not-found")
        self.assertEqual(records["4"]["lookup"], "omitted")
        self.assertIsNone(records["4"]["possibly_sensitive"])
        self.assertNotIn("do not store", json.dumps(audit))

    def test_calendar_draft(self):
        card = dict(category="calendar", tweet="original", tweet_id="7",
                    rows=[("1:2", "Title", "اليوم • الحلقة 2", "15:30")])
        draft = visibility.calendar_preview([card], [])
        self.assertIn("Title | الحلقة 2", draft["draft"])
        self.assertIn("15:30", draft["draft"])
        self.assertEqual(card["tweet"], "original")
        self.assertIsNone(visibility.calendar_preview([card], ["title"]))
        self.assertIsNone(visibility.calendar_preview([], []))
