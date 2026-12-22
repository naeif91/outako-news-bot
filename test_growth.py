import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import anime_tweet_bot as bot


class GrowthTests(unittest.TestCase):
    def test_export(self):
        post = {"date": "2026-12-20", "metrics": {"views": 2, "likes": 1}}
        clip = {"date": "2026-12-21", "metrics": {"views": 98, "quotes": 1}}
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data.json"
            with patch.object(bot, "PORTAL_DATA_FILE", target):
                bot.export_portal_data([post, {"date": "2026-12-21"}], [clip],
                                       bot.load_bot_config(), [], [], "2026-12-21")
                data = json.loads(target.read_text(encoding="utf-8"))
                self.assertEqual(data["analytics"]["avg_engagement_rate"], 2)
                self.assertEqual(data["bots"]["news"]["last_post_at"], "2026-12-21")
                bot.export_portal_data([], [], bot.load_bot_config(), [], [], "2026-12-21")
                self.assertIsNone(json.loads(target.read_text())["analytics"]["avg_engagement_rate"])

    def test_existing_batch(self):
        now = datetime.now(timezone.utc)
        item = {"experiment": bot.EXPERIMENT, "tweet_id": "1", "style": "viral_hook",
                "date": now.date().isoformat(), "posted_at": (now-timedelta(hours=25)).isoformat()}
        response = Mock(ok=True)
        response.json.return_value = {"data": [{"id": "1", "public_metrics": {"impression_count": 0}}]}
        with patch.object(bot.requests, "get", return_value=response) as get:
            self.assertTrue(bot.refresh_metrics_batch([item], [], "mock")[0])
            get.assert_called_once()
        item["metrics"]["views"] = 10
        bot.record_day_one(item, now + timedelta(hours=6))
        report = bot.experiment_report([item, {"style": "viral_hook"}])
        self.assertEqual(report["viral_hook"], {"published": 1, "measured": 1, "mean_views": 0, "rate": None})
        self.assertIsNone(report["clean_breaking"]["mean_views"])

    def test_window(self):
        now = datetime.now(timezone.utc)
        for hours in (23, 33):
            item = {"experiment": bot.EXPERIMENT, "posted_at": (now-timedelta(hours=hours)).isoformat()}
            bot.record_day_one(item, now)
            self.assertNotIn("day_one", item)

    def test_headlines(self):
        entries = [Mock(title=t, link=str(i), summary="anime") for i, t in enumerate(
            ["Anime A trailer!", "anime A TRAILER", "Anime A premiere"])]
        with patch.object(bot, "RSS_FEEDS", [("feed", "url")]), \
             patch.object(bot.feedparser, "parse", return_value=Mock(entries=entries)), \
             patch.object(bot, "parse_entry_timestamp", return_value=datetime.now(timezone.utc)):
            self.assertEqual(len(bot.collect_candidate_queue(set(), bot.load_bot_config(), [])), 2)

    def test_missing_readings_back_off_and_recover(self):
        start = datetime(2026, 12, 22, 6, tzinfo=timezone.utc)
        post = dict(tweet_id="1", date="2026-12-21",
                    posted_at=(start-timedelta(hours=21)).isoformat(),
                    metrics={"views": 0, "updated_at": (start-timedelta(hours=15)).isoformat()})
        first = dict(post["metrics"])
        pending = {}
        with patch.object(bot, "datetime", wraps=datetime) as clock, \
                patch.object(bot.requests, "get") as get, tempfile.TemporaryDirectory() as tmp, \
                patch.object(bot, "PORTAL_DATA_FILE", Path(tmp)/"data.json"):
            clock.now.return_value = start
            response = get.return_value
            response.ok = True
            response.json.return_value = {"errors": [{"resource_id": "1"}]}
            self.assertFalse(bot.refresh_metrics_batch([post], [], "mock", missing_at=pending)[0])
            bot.export_portal_data([post], [], bot.load_bot_config(), [], [], "2026-12-22",
                                   {"missing_metrics_at": pending})
            state = bot.studio.read_state(bot.PORTAL_DATA_FILE)
            pending = state["missing_metrics_at"]
            self.assertIn("1", pending)
            self.assertEqual(state["ledger"]["1"]["metrics"], first)
            clock.now.return_value = start + timedelta(hours=5, minutes=59)
            self.assertFalse(bot.refresh_metrics_batch([post], [], "mock", missing_at=pending)[0])
            get.assert_called_once()
            self.assertEqual(first, post["metrics"])
            clock.now.return_value = start + timedelta(hours=6)
            response.json.return_value = {"data": [{"id": "1", "public_metrics": {"impression_count": 0}}]}
            self.assertTrue(bot.refresh_metrics_batch([post], [], "mock", missing_at=pending)[0])
            self.assertEqual(get.call_count, 2)
            self.assertEqual(pending, {})
            summary = bot.studio.campaign(state, [post], [], clock.now.return_value)["total"]
            self.assertEqual((summary["day_count"], summary["day_mean"]), (1, 0))

    def test_partial_batch_only_suppresses_missing_ids(self):
        now = datetime.now(timezone.utc)
        def post(tid):
            return dict(tweet_id=tid, date=now.date().isoformat(), posted_at=now.isoformat())
        first, second, third = map(post, ["1", "2", "3"])
        pending = {"2": "bad timestamp"}
        with patch.object(bot.requests, "get") as get:
            get.return_value.ok = True
            get.return_value.json.return_value = {"data": [
                {"id": "1", "public_metrics": {"impression_count": 2}},
                {"id": "2", "public_metrics": {"like_count": 1}}]}
            bot.refresh_metrics_batch([first, second], [second], "mock", missing_at=pending)
            self.assertEqual(get.call_args.kwargs["params"]["ids"], "1,2")
            self.assertEqual(first["metrics"]["views"], 2)
            self.assertNotIn("metrics", second)
            self.assertEqual(set(pending), {"2"})
            get.return_value.json.return_value = {"data": None}
            bot.refresh_metrics_batch([first, second], [third], "mock", missing_at=pending)
            self.assertEqual(get.call_args.kwargs["params"]["ids"], "3")
            self.assertEqual(set(pending), {"2", "3"})
