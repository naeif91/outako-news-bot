import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import anime_tweet_bot as bot
import requests


class Billing(unittest.TestCase):
    def test_cooldown(self):
        now = datetime.now(timezone.utc)
        for field in ("publish_402_at", "metrics_402_at"):
            for minutes, expected in ((-1, False), (0, True), (119, True), (120, False)):
                stamp = (now - timedelta(minutes=minutes)).isoformat()
                self.assertEqual(bot.billing_pause({field: stamp}, now), expected)
        self.assertFalse(bot.billing_pause({"metrics_402_at": "bad"}, now))

    @patch.object(bot.requests, "post")
    def test_upload_rejected_without_fallback(self, post):
        post.return_value = requests.Response()
        post.return_value.status_code = 402
        audit = {}
        self.assertIsNone(bot.publish_once(b"bytes", "image/png", "text", "mock", audit))
        post.assert_called_once()
        self.assertIn("publish_402_at", audit)

    @patch.object(bot, "upload_media_v2", return_value="media")
    @patch.object(bot, "post_tweet_v2")
    def test_write_rejected_and_recovery(self, send, upload):
        audit = {"posts": {"123": {"lookup": "returned"}}}
        response = requests.Response()
        response.status_code = 402
        send.side_effect = requests.HTTPError(response=response)
        args = (b"data", "image/jpeg", "news", "mock", audit)
        self.assertIsNone(bot.publish_once(*args))
        send.assert_called_once()
        self.assertIn("publish_402_at", audit)
        self.assertEqual(audit["posts"]["123"]["lookup"], "returned")
        response.status_code = 403
        with self.assertRaises(requests.HTTPError):
            bot.publish_once(*args)
        send.side_effect = None
        send.return_value = "456"
        self.assertEqual(bot.publish_once(*args), "456")
        self.assertNotIn("publish_402_at", audit)

    def test_card_failure_saved_and_next_run_skips_preparation(self):
        from contextlib import ExitStack
        from pathlib import Path
        import tempfile
        import json
        import studio
        with ExitStack() as stack:
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            def mock(obj, name, **kwargs):
                return stack.enter_context(patch.object(obj, name, **kwargs))
            for name in ("CONFIG_FILE", "POSTED_CLIPS_FILE", "POSTED_FILE", "PORTAL_DATA_FILE"):
                stack.enter_context(patch.object(bot, name, tmp / name))
            stack.enter_context(patch("sys.argv", ["bot"]))
            bot.CONFIG_FILE.write_text(json.dumps(dict(max_tweets_per_day=4, enable_anilist_trends=False)))
            now = studio.WEEK_START.replace(hour=11, minute=30)
            mock(bot, "datetime", wraps=datetime).now.side_effect = lambda tz: now.astimezone(tz)
            mock(requests.sessions.Session, "request", side_effect=AssertionError("network"))
            mock(bot, "refresh_metrics_batch", return_value=(False, None))
            mock(bot, "collect_candidate_queue", return_value=[])
            mock(bot.sa_trends, "attach")
            mock(bot, "refresh_x_oauth2_tokens", return_value="mock")
            mock(bot, "upload_media_v2", return_value="mock")
            response = requests.Response()
            response.status_code = 402
            send = mock(bot, "post_tweet_v2", side_effect=requests.HTTPError(response=response))
            fetch = mock(studio, "make_card", return_value={"tweet": "text", "category": "calendar"})
            mock(studio, "render", return_value=b"image")
            for _ in range(2):
                self.assertEqual(bot.main(), 0)
                state = json.loads(bot.PORTAL_DATA_FILE.read_text())["campaign"]
                self.assertIn("publish_402_at", state["visibility"])
                self.assertEqual(state["total"]["published"], 0)
            send.assert_called_once()
            fetch.assert_called_once()
