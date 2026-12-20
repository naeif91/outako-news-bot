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
