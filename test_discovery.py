from datetime import datetime, timedelta
import os
import unittest
from unittest.mock import patch

import anime_tweet_bot as bot
import studio


class DiscoveryTests(unittest.TestCase):
    start = datetime(2026, 12, 25, 10, tzinfo=studio.KSA)

    def post(self, tid, minutes=0, age=30, views=0):
        stamp = self.start + timedelta(minutes=minutes)
        return dict(tweet_id=tid, posted_at=stamp.isoformat(), style="viral_hook",
                    news_prompt="title_v6", metrics=dict(
                        updated_at=(stamp + timedelta(minutes=age)).isoformat(), views=views))

    def run_report(self, state, *posts):
        return studio.campaign(state, list(posts), [], self.start + timedelta(hours=30))["v6"]

    def test_early_zero_boundary_and_preservation(self):
        state = {}
        report = self.run_report(state, self.post("1"), self.post("2", age=121))
        self.assertEqual(report["groups"]["news"]["early_mean"], 0)
        self.assertEqual(report["groups"]["news"]["early_count"], 1)
        self.run_report(state, self.post("1", age=120, views=4), self.post("1"))
        self.run_report(state, self.post("1", age=1440, views=7))
        row = state["ledger"]["1"]
        self.assertEqual(row["early"]["views"], 4)
        self.assertEqual(row["first_window"]["views"], 7)
        self.assertEqual(row["metrics"]["views"], 7)

    def test_gaps_after_late_clip(self):
        state = {}
        self.run_report(state, self.post("3", 120), self.post("1"))
        clip = dict(self.post("2", 80), type="amv", caption_style="anime_en_credit_v4")
        report = self.run_report(state, clip, self.post("3", 120))
        self.assertEqual(report["gap_seconds"], {"2": 4800, "3": 2400})
        self.assertEqual(report["groups"]["news/under_60m"]["published"], 1)
        self.assertEqual(report["groups"]["news/title_v6/viral_hook"]["published"], 2)

    def test_known_and_missing(self):
        state = {"audience": {"2026-12-26": 0}}
        post = self.post("1", age=1500, views=5)
        post["metrics"]["bookmarks"] = 1
        report = self.run_report(state, post)
        self.assertIsNone(report["net_followers_day"])
        self.assertEqual(report["groups"]["news"]["saves_per_100"], 20)
        self.assertIsNone(report["groups"]["news"]["reposts_per_100"])
        state["audience"]["2026-12-25"] = 1
        self.assertEqual(self.run_report(state)["net_followers_day"], -1)

    @patch.dict(os.environ, GEMINI_API_KEY="offline")
    @patch.object(bot.genai, "Client")
    @patch.object(bot, "call_gemini_with_retry", return_value="عودة Bleach في أبريل")
    def test_prompt(self, generate, client):
        for style in ("viral_hook", "clean_breaking"):
            generate.reset_mock()
            bot.generate_brief_arabic_tweet(dict(title="Bleach", summary="", source="test"),
                                           {}, chosen_style=style)
            generate.assert_called_once()
            self.assertIn("في أول سطر اذكر اسم العمل", generate.call_args.args[-1])
