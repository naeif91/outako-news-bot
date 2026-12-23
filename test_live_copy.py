"""Offline checks covering the actual send boundary, not just dashboard drafts."""
from contextlib import ExitStack
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import anime_tweet_bot as bot
import editorial as ed
import studio
from test_studio import media


class LiveCards(unittest.TestCase):
    def test_send_and_export(self):
        for hour, kind, version, expected in (
            (11, "calendar", "calendar_named", "اليوم 12:30 · Title 1 | الحلقة 1"),
            (19, "picks", "picks_time", "Title 1 — 4:36"),
        ):
            with self.subTest(kind=kind), ExitStack() as stack:
                now = studio.WEEK_START.replace(hour=hour, minute=30)
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                def mock(obj, name, **kwargs):
                    return stack.enter_context(patch.object(obj, name, **kwargs))
                for name in ("CONFIG_FILE", "POSTED_CLIPS_FILE", "POSTED_FILE", "PORTAL_DATA_FILE"):
                    stack.enter_context(patch.object(bot, name, tmp / name))
                stack.enter_context(patch("sys.argv", ["bot"]))
                bot.CONFIG_FILE.write_text(json.dumps(dict(max_tweets_per_day=4, enable_anilist_trends=False)))
                clock = mock(bot, "datetime", wraps=datetime)
                clock.now.side_effect = lambda tz: now.astimezone(tz)
                mock(bot.requests.sessions.Session, "request", side_effect=AssertionError("network"))
                mock(bot, "refresh_metrics_batch", return_value=(False, None))
                mock(bot, "collect_candidate_queue", return_value=[])
                mock(bot.sa_trends, "attach")
                mock(bot, "refresh_x_oauth2_tokens", return_value="mock")
                mock(bot, "upload_media_v2", return_value="mock")
                send = mock(bot, "post_tweet_v2", return_value="123")
                items = [dict(media(i), duration=23) for i in (1, 2, 3)]
                if kind == "calendar":
                    items = [dict(media=m, episode=i, airingAt=int(now.timestamp()) + 3600*i)
                             for i, m in enumerate(items, 1)]
                fetch = mock(studio, "fetch", return_value=items)
                self.assertEqual(bot.main(), 0)
                send.assert_called_once()
                fetch.assert_called_once()
                text = send.call_args.args[0]
                self.assertIn(expected, text)
                self.assertIn("AniList", text)
                saved = bot.load_posted_history()[0]
                self.assertEqual(saved["tweet"], text)
                self.assertEqual(saved["card_copy"], version)
                report = json.loads(bot.PORTAL_DATA_FILE.read_text())
                self.assertEqual(report["campaign"]["ledger"]["123"]["card_copy"], version)
                self.assertEqual(report["editorial_v5"]["windows"][version]["published"], 1)
                self.assertEqual(report["editorial_v5"]["windows"][version]["day_count"], 0)

    def test_safe_fallbacks_and_matching_rows(self):
        rows = [("1:2", "Alpha", "اليوم • الحلقة 2", "16:00"),
                ("2:3", "Beta", "غدًا • الحلقة 3", "00:15"),
                ("3:7", "@user", "غدًا", "08:00"),
                ("4:12", "C", "غدًا", "25:00")]
        card = dict(category="calendar", tweet="old", rows=rows)
        text = ed.live_card(card, [])["tweet"]
        self.assertIn("غدًا 00:15 · Beta | الحلقة 3", text)
        self.assertNotIn("@user", text)
        self.assertNotIn("25:00", text)
        self.assertEqual(card["tweet"], "old")
        self.assertIs(ed.live_card(card, ["الرياض"]), card)
        with patch.object(ed, "LIVE_CARDS", False):
            self.assertIs(ed.live_card(card, []), card)
        picks = dict(category="picks", tweet="old", rows=[
            ("1", "A", "دراما | 25 دقيقة للحلقة", "12"), ("2", "B", "غموض", "10")])
        self.assertIs(ed.live_card(picks, []), picks)
        for kind in ("amv", "news", "ranking"):
            other = dict(card, category=kind)
            self.assertIs(ed.live_card(other, []), other)

    def test_trial_changes_first_line_only(self):
        base = studio.make_card("picks", ed.START, [], {}, [media(1), media(2)])
        current = ed.live_card(base, [])
        with patch.object(ed, "eligible", return_value=True):
            sa = ed.apply_trial(current, {}, [], ed.START)
            original = ed.apply_trial(current, {}, [dict(sa, tweet_id="10")], ed.START)
        self.assertEqual(sa["v5_arm"], "saudi")
        self.assertEqual(original["tweet"], current["tweet"])
        self.assertEqual(sa["tweet"].splitlines()[1:], original["tweet"].splitlines()[1:])
        self.assertEqual(sa["card_copy"], "picks_time")

    def test_measurements_include_zero_and_exclude_missing(self):
        rows = dict(a=dict(group="picks", first_window={"views": 9}),
                    b=dict(group="picks", card_copy="picks_time", first_window={"views": 0}),
                    c=dict(group="picks", card_copy="picks_time"))
        w = ed.report({}, dict(ledger=rows), [], [], [], {}, studio.WEEK_START)["windows"]
        self.assertEqual(w["picks_standard"]["day_mean"], 9)
        self.assertEqual(w["picks_time"]["day_mean"], 0)
        self.assertEqual(w["picks_time"]["day_count"], 1)
        self.assertEqual(w["picks_time"]["published"], 2)
        self.assertIsNone(w["picks_time"]["saves"])


class LiveDedupe(unittest.TestCase):
    def test_translations_and_history(self):
        a = dict(title="'Kikansha no Mahou wa Tokubetsu desu' Third Season in Production")
        b = dict(title="A Returner's Magic Should Be Special Anime Gets 3rd Season")
        c = dict(title=b["title"].replace("3rd", "4th"))
        queue = [a, b, c]
        self.assertEqual(ed.publishing_pool(queue, []), [a, c])
        self.assertEqual(ed.publishing_pool(queue, [dict(b, tweet_id="33")]), [c])
        self.assertEqual(ed.publishing_pool([a], [b]), [a])
        self.assertEqual(len(queue), 3)
        with patch.object(ed, "LIVE_DEDUP", False):
            self.assertEqual(ed.publishing_pool(queue, []), queue)

    def test_keep_distinct_and_ambiguous_events(self):
        titles = ["New 'Ikkitousen' Anime 'Archetype Advent' Announced for 2027",
                  "Shin Ikki Tousen Manga Gets Ikki Tousen Archetype Advent Anime in 2027",
                  "New 'Ikkitousen' Anime 'Archetype Advent' Announced for 2028",
                  "Black Clover 2nd Season PV", "Black Clover Season 2 Trailer",
                  "Black Clover Season 2 Premiere", "ブラッククローバー 新作"]
        queue = [dict(title=t) for t in titles]
        self.assertEqual(ed.strict_duplicates(queue, []), [1])
        self.assertIn(4, ed.duplicates(queue, []))
        self.assertEqual(len(ed.publishing_pool([dict(title=str(i)) for i in range(20)], [])), 18)
