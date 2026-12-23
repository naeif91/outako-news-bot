"""Offline regression tests for the Riyadh week, scheduling race and editorial drafts."""
import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import anime_tweet_bot as bot
import editorial
import studio as st

START, END = st.WEEK_START, st.WEEK_END
CONFIG = dict(min_gap_minutes_between_bots=20, max_clips_per_day=4)


def clip(at):
    return {"posted_at": at.astimezone(timezone.utc).isoformat()}


class ScheduleTests(unittest.TestCase):
    def setUp(self):
        self.clips = [clip(START.replace(day=23, hour=h, minute=2)) for h in (10, 12)]

    def test_parallel_windows(self):
        for h in (10, 12, 14, 16, 20):
            at = START.replace(hour=h)
            for m in (-20, 0, 1, 17, 24):
                self.assertTrue(bot.clip_gap(self.clips, CONFIG, at + timedelta(minutes=m)))
            for m in (-21, 25, 30, 47):
                self.assertFalse(bot.clip_gap(self.clips, CONFIG, at + timedelta(minutes=m)))

    def test_actual_unordered_stale_or_capped(self):
        now = START.replace(hour=16)
        self.assertFalse(bot.clip_gap(self.clips, CONFIG, now + timedelta(days=3)))
        self.assertFalse(bot.clip_gap([], CONFIG, now))
        full = [clip(START.replace(hour=h)) for h in (10, 11, 12, 14)]
        self.assertFalse(bot.clip_gap(full, CONFIG, now))
        recent = [clip(now - timedelta(minutes=19)), {"posted_at": "invalid"}] + full
        self.assertTrue(bot.clip_gap(recent, CONFIG, now))
        self.assertFalse(bot.clip_gap(recent, dict(CONFIG, min_gap_minutes_between_bots=0), now))

    def test_scheduled_runs_leave_both_cards_and_two_news_slots(self):
        for offset in (0, 1, 17, 26, 29):
            for fourth in (16, 20):
                live = [START.replace(hour=h, minute=2) for h in (10, 12, 14, fourth)]
                news = []
                for i in range(26):
                    at = START.replace(hour=10) + timedelta(minutes=offset + 30*i)
                    known = self.clips + [clip(t) for t in live if t + timedelta(minutes=3) < at]
                    kind, allowed = st.slot(at, news, 4)
                    if not (kind or allowed) or bot.clip_gap(known, CONFIG, at):
                        continue
                    if news and at - news[-1]["at"] < timedelta(minutes=45):
                        continue
                    self.assertTrue(all(abs(at - t) >= timedelta(minutes=20) for t in live))
                    news.append(dict(at=at, category=kind, date=at.date().isoformat()))
                self.assertCountEqual([p["category"] for p in news], [None, None, "calendar", "picks"])

    def test_defer_before_card_or_after_slow_render(self):
        for start_minute in (39, 45):
            with self.subTest(start_minute=start_minute), ExitStack() as stack:
                tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                def mock(obj, name, **kwargs):
                    return stack.enter_context(patch.object(obj, name, **kwargs))
                for name in ("CONFIG_FILE", "POSTED_CLIPS_FILE", "POSTED_FILE", "PORTAL_DATA_FILE"):
                    stack.enter_context(patch.object(bot, name, tmp / name))
                stack.enter_context(patch("sys.argv", ["bot"]))
                bot.CONFIG_FILE.write_text(json.dumps(dict(CONFIG, max_tweets_per_day=4,
                                                          enable_anilist_trends=False)))
                bot.POSTED_CLIPS_FILE.write_text(json.dumps(self.clips))
                original = bot.POSTED_CLIPS_FILE.read_bytes()
                mock(bot.requests.sessions.Session, "request", side_effect=AssertionError("network"))
                mock(bot, "collect_candidate_queue", return_value=[])
                mock(bot, "refresh_metrics_batch", return_value=(False, None))
                mock(bot.sa_trends, "attach")
                clock = mock(bot, "datetime", wraps=bot.datetime)
                clock.now.return_value = START.replace(hour=11, minute=start_minute).astimezone(timezone.utc)
                def slow(card):
                    clock.now.return_value += timedelta(minutes=2)
                    return b"image"
                mock(st, "make_card", return_value={"category": "calendar"})
                render = mock(st, "render", side_effect=slow)
                upload = mock(bot, "upload_media_v2")
                post = mock(bot, "post_tweet_v2")
                self.assertEqual(bot.main(), 0)
                self.assertEqual(render.call_count, int(start_minute == 39))
                upload.assert_not_called()
                post.assert_not_called()
                self.assertEqual(bot.POSTED_CLIPS_FILE.read_bytes(), original)
                self.assertIn("week", st.read_state(bot.PORTAL_DATA_FILE))


class WeekTests(unittest.TestCase):
    def test_exact_boundaries_dedupe_and_freeze(self):
        now = END - timedelta(minutes=20)
        def post(i, at, views):
            m = dict.fromkeys(st.ACTIONS, 0)
            m.update(views=views, updated_at=(at + timedelta(hours=25)).isoformat())
            return dict(tweet_id=str(i), posted_at=at.isoformat(), metrics=m)
        before = post(1, START - timedelta(seconds=1), 50)
        first = post(2, START, 0)
        other = post(3, START + timedelta(hours=1), 10)
        other["metrics"].update(likes=1, unavailable=["bookmarks"])
        last = dict(tweet_id="4", posted_at=now.isoformat())
        state = dict(audience={"2026-12-24": 2, "2026-12-30": 5})
        st.campaign(state, [before, first, first, last], [other], now)
        wk = state["week"]
        self.assertEqual(wk["net_followers"], 3)
        self.assertEqual(wk["window"]["day_mean"], 5)
        self.assertEqual(wk["window"]["day_count"], 2)
        self.assertEqual(wk["total"]["published"], 3)
        self.assertEqual(wk["total"]["measured"], 2)
        self.assertIsNone(wk["total"]["saves"])
        self.assertEqual(wk["total"]["rate_count"], 1)
        self.assertEqual(wk["total"]["reposts"], 0)
        state = json.loads(json.dumps(state))
        other["metrics"].update(views=90, updated_at=(END + timedelta(minutes=1)).isoformat())
        state["audience"]["2026-12-31"] = 1
        state["audience"]["2027-01-01"] = 20
        st.campaign(state, [post(5, END, 100)], [other], END + timedelta(days=2))
        self.assertEqual(state["week"]["total"], wk["total"])
        self.assertEqual(state["week"]["net_followers"], -1)
        self.assertEqual(state["total"]["views"], 240)
        self.assertTrue(state["week"]["closed"])

    def test_no_guessed_baseline_or_end(self):
        state = {"ledger": {}, "audience": {"2026-12-23": 0, "2026-12-25": 4}}
        self.assertIsNone(st.growth_week(state, START - timedelta(seconds=1)))
        self.assertIsNone(st.growth_week(state, START + timedelta(days=1))["net_followers"])
        state["audience"]["2026-12-24"] = 0
        self.assertEqual(st.growth_week(state, START)["net_followers"], 0)
        self.assertIsNone(st.growth_week(state, END)["net_followers"])
        self.assertNotIn("total", st.growth_week(state, END))

    def test_drafts_only(self):
        card = dict(category="picks", tweet_id="7", tweet="original", rows=[
            ("1", "A", "دراما | 25 دقيقة للحلقة", "12"),
            ("2", "B", "غموض | 23 دقيقة للحلقة", "12"),
            ("3", "C", "غموض", "12")])
        draft = editorial.watchtime_preview([card], [])["draft"]
        self.assertIn("A — 5:00", draft)
        self.assertIn("B — 4:36", draft)
        self.assertNotIn("C", draft)
        self.assertIsNone(editorial.watchtime_preview([card], ["B"]))
        self.assertEqual(card["tweet"], "original")

    def test_aliases_in_preview_only(self):
        queue = [dict(title=t) for t in ("'Tensei shitara Ken deshita' Third Season in Production",
                                         "Reincarnated as a Sword Anime Gets 3rd Season",
                                         "Reincarnated as a Sword Anime Gets 4th Season",
                                         "Other Anime Gets 3rd Season",
                                         "Reincarnated as a Sword Anime Gets 3rd Season Trailer")]
        self.assertEqual(editorial.duplicates(queue, []), [1])
        self.assertEqual(len(queue), 5)
