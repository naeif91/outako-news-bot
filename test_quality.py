import json
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import anime_tweet_bot as bot
import editorial
import studio

ITEM = dict(source="source", title="SPY x FAMILY", link="a", summary="news", age_minutes=4)


class QualityTests(unittest.TestCase):
    def draft(self, *responses):
        with patch.dict(os.environ, GEMINI_API_KEY="mock"), patch.object(bot.genai, "Client"), \
                patch.object(bot, "call_gemini_with_retry", side_effect=responses) as call:
            result = bot.generate_brief_arabic_tweet(ITEM, {}, chosen_style="clean_breaking")
            self.assertEqual(call.call_count, len(responses))
            return result

    def test_copy(self):
        text = "سباي أإكس فاميلي SPY×FAMILY من استوديو Madhouse، متى؟"
        self.assertEqual(self.draft(text), text.replace("أإكس", "إكس"))
        self.assertEqual(self.draft("أنميAnime", "أنمي Anime"), "أنمي Anime")
        self.assertIsNone(self.draft("SKIP"))
        self.assertTrue(bot.needs_cleanup("،Animeأنمي"))
        for rejected in ["", "SKIP", "أنميAnime", "作品", "خبر https://example.org", "#فقط"]:
            with self.assertRaises(bot.InvalidCopy):
                self.draft("作品", rejected)

    def test_measurement(self):
        at = studio.START + timedelta(hours=25)
        m = dict.fromkeys(studio.ACTIONS, 0)
        m.update(views=10, updated_at=at.isoformat(), likes=1)
        a = dict(tweet_id="1", posted_at=studio.START.isoformat(), metrics=m)
        b = dict(a, tweet_id="2", metrics=dict(m, views=90, unavailable=["bookmarks"]))
        state = studio.campaign({}, [a, b, a], [], at)
        for report in (state["total"], state["groups"]["news"],
                       editorial.score(list(state["ledger"].values()))):
            self.assertEqual(report["rate_count"], 1)
            self.assertEqual(report["rate"], 10)
            self.assertEqual(report["reposts"], 0)
            self.assertIsNone(report["saves"])
        self.assertEqual(state["total"]["views"], 100)
        self.assertEqual(studio.summarize([a])["saves"], 0)
        self.assertIsNone(studio.summarize([{"metrics": {"views": 10}}])["rate"])

    def test_fixed_duration(self):
        clips = [dict(date="2026-12-23", duration=n, metrics={"views": 100}) for n in [30, 60]*4]
        with patch.object(bot, "datetime") as clock, patch.object(bot, "save_bot_config") as save:
            clock.now.return_value = editorial.START - timedelta(minutes=1)
            self.assertFalse(bot.maybe_run_weekly_self_optimization([], clips, {}))
            save.assert_not_called()
            clock.now.return_value = editorial.START
            self.assertTrue(bot.maybe_run_weekly_self_optimization([], clips, {}))
            save.assert_called_once()

    def test_corrupt_state(self):
        with tempfile.TemporaryDirectory() as folder, ExitStack() as stack:
            stack.enter_context(patch("sys.argv", ["bot"]))
            network = stack.enter_context(patch.object(bot, "collect_candidate_queue"))
            for attr, raw in (("CONFIG_FILE", "{}"), ("POSTED_FILE", "[{}]"),
                              ("POSTED_CLIPS_FILE", "{"), ("PORTAL_DATA_FILE", "[]")):
                path = Path(folder) / attr
                path.write_text(raw)
                with patch.object(bot, attr, path):
                    self.assertEqual(bot.main(), 1)
                    self.assertEqual(path.read_text(), raw)
            network.assert_not_called()

    def test_deferred_run(self):
        for stage in ("ranking", "generation", "rejected"):
            with self.subTest(stage=stage), ExitStack() as stack:
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                for attr in ("POSTED_FILE", "POSTED_CLIPS_FILE", "CONFIG_FILE", "PORTAL_DATA_FILE"):
                    stack.enter_context(patch.object(bot, attr, tmp / attr))
                bot.CONFIG_FILE.write_text(json.dumps(dict(max_tweets_per_day=4, enable_anilist_trends=False)))
                stack.enter_context(patch("sys.argv", ["bot"]))
                stack.enter_context(patch.dict(os.environ, GEMINI_API_KEY="mock"))
                stack.enter_context(patch.object(bot.genai, "Client"))
                stack.enter_context(patch.object(bot.requests.sessions.Session, "request",
                                                 side_effect=AssertionError("unexpected network")))
                def mock(obj, key, **kwargs):
                    return stack.enter_context(patch.object(obj, key, **kwargs))
                mock(bot, "collect_candidate_queue", return_value=[dict(ITEM), dict(ITEM, link="b")])
                mock(bot, "refresh_metrics_batch", return_value=(False, None))
                mock(studio, "read_state", return_value={"attempt": "2026-12-22"})
                mock(studio, "followers")
                mock(studio, "slot", return_value=(None, True))
                mock(bot, "is_in_riyadh_quiet_hours", return_value=False)
                mock(bot.sa_trends, "attach")
                upload = mock(bot, "upload_media_v2")
                send = mock(bot, "post_tweet_v2")
                fetch = mock(bot, "fetch_article_details", return_value=("ok", "mock", None))
                mock(bot, "download_and_prepare_image", return_value=(b"mock", "image/jpeg"))
                mock(bot, "compute_image_dhash", return_value="123")
                responses = [RuntimeError("429")] if stage == "ranking" else [
                    '{"ranked_ids":[0,1]}', *([RuntimeError("503")] if stage == "generation" else ["作品", "SKIP"])]
                call = mock(bot, "call_gemini_with_retry", side_effect=responses)
                self.assertEqual(bot.main(), 0)
                self.assertEqual(call.call_count, len(responses))
                self.assertEqual(fetch.call_count, int(stage != "ranking"))
                send.assert_not_called()
                upload.assert_not_called()
                self.assertEqual(json.loads(bot.PORTAL_DATA_FILE.read_text())["campaign"]["attempt"], "2026-12-22")
                self.assertEqual(bot.POSTED_FILE.exists(), stage == "rejected")
