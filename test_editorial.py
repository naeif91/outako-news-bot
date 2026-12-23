import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import anime_tweet_bot as bot
import editorial as ed
import studio
from test_studio import media, NOW


def reading(i, views, hour=25):
    at = NOW + timedelta(days=i)
    m = dict.fromkeys(ed.ACTIONS, 0)
    m.update(views=views, updated_at=(at + timedelta(hours=hour)).isoformat())
    return dict(tweet_id=str(i), posted_at=at.isoformat(), date=at.date().isoformat(),
                category="picks", metrics=m)


class EditorialTests(unittest.TestCase):
    def test_windows(self):
        a, b = reading(1, 0, 24), reading(2, 100, 32)
        b["metrics"].update(bookmarks=3, retweets=4, likes=1)
        data = [a, b, reading(1, 9, 29), reading(3, 10, 23), reading(4, 9, 33)]
        state = studio.campaign({}, data, [], ed.START)
        result = ed.score(list(state["ledger"].values()))
        self.assertEqual(result, dict(published=4, day_count=2, day_mean=50, saves=3,
                                      reposts=4, rate_count=2, rate=8))
        self.assertEqual(state["ledger"]["1"]["first_window"]["views"], 0)

    def test_missing(self):
        item = reading(1, 7)
        item["metrics"]["unavailable"] = ["bookmarks"]
        item.update(style="clean_breaking", category="news")
        state = studio.campaign({}, [item], [], ed.START)
        score = ed.report({}, state, [], [], [], {}, NOW)["windows"]["clean_breaking"]
        self.assertEqual(score["day_count"], 1)
        self.assertIsNone(score["saves"])
        self.assertIsNone(score["rate"])
        self.assertEqual(score["reposts"], 0)
        self.assertIsNone(ed.score([])["day_mean"])

    def test_arm_and_gate(self):
        samples = [reading(i, 0) for i in range(8)]
        state = studio.campaign({}, samples, [], ed.START)
        card = studio.make_card("picks", NOW, [], {}, [media(i) for i in range(5)])
        for time in (NOW, ed.START - timedelta(seconds=1), ed.STOP):
            self.assertIs(ed.apply_trial(card, state, [], time), card)
        limited = studio.campaign({}, samples[:-1], [], ed.START)
        self.assertFalse(ed.eligible(limited, ed.START))
        poor = studio.campaign({}, samples + [reading(i, 9, 33) for i in (8, 9, 10)], [], ed.START)
        self.assertFalse(ed.eligible(poor, ed.START))
        a = ed.apply_trial(card, state, [], ed.START)
        b = ed.apply_trial(card, state, [dict(a, tweet_id="99")], ed.START)
        self.assertEqual((a["v5_arm"], b["v5_arm"]), ("saudi", "original"))
        self.assertEqual(b["tweet"], card["tweet"])
        self.assertNotEqual(a["tweet"], b["tweet"])
        self.assertEqual(a["tweet"].splitlines()[1:], b["tweet"].splitlines()[1:])
        self.assertEqual(a["rows"], b["rows"])
        self.assertIs(ed.apply_trial(card, state, [], ed.START, ["موسم"]), card)
        for kind in ("ranking", "calendar", "amv"):
            other = dict(card, category=kind)
            self.assertIs(ed.apply_trial(other, state, [], ed.START), other)
        with patch.object(ed, "TRIAL", False):
            self.assertIs(ed.apply_trial(card, state, [], ed.START), card)

    def test_shadow(self):
        a = dict(title="Alpha", url="a", trending=90)
        b = dict(title="Black Clover", url="b", trending=30)
        old = ed.report({}, {}, [a, b], [], [], {}, NOW)
        queue = [dict(title=t) for t in ("Alpha Season 2 Trailer", "Black Clover Anime",
                                         "Alpha second season unveils new PV",
                                         "Alpha Season 3 Trailer", "Alpha Season 2 Premiere")]
        later = NOW + timedelta(hours=6)
        r = ed.report(json.loads(json.dumps(old)), {}, [dict(b, trending=95), a], queue, [], {}, later)
        self.assertEqual(r["radar"]["rising"], [dict(url="b", gain=1, delta=65, rank=1)])
        self.assertEqual(r["duplicate_preview_indexes"], [2])
        self.assertEqual(r["shortlist_preview_indexes"], [1, 0, 3, 4])
        self.assertEqual(len(queue), 5)
        for delay in (1, 9):
            self.assertFalse(ed.radar(old["radar"]["samples"], [b], NOW + timedelta(hours=delay))["rising"])
        self.assertEqual(ed.radar([], [], NOW)["status"], "unavailable")

    def test_different_outlets(self):
        title = "Magic Knight Rayearth Anime's 2nd Part Reveals Promo Video, Cast, Theme Songs by Group"
        other = "New Magic Knight Rayearth TV Anime Unveils Supporting Cast, Main Promo, Theme Songs for Second Cour"
        self.assertTrue(ed.same_event(ed.event(title), ed.event(other)))
        for changed in (other.replace("Second", "Third"), other.replace("Promo", "Visual"),
                        other.replace("Cour", "Season"), other.replace("Rayearth", "Else")):
            self.assertFalse(ed.same_event(ed.event(title), ed.event(changed)))
        self.assertIsNone(ed.event("作品名 2 Trailer Cast Promo"))

    def test_announcement_preview(self):
        first = "Shin Ikki Tousen Manga Gets Ikki Tousen Archetype Advent Anime in 2027"
        second = "New 'Ikkitousen' Anime 'Archetype Advent' Announced for 2027"
        titles = [first, second, second.replace("2027", "2028"),
                  second.replace("Advent", "Advent Season 2"),
                  second.replace("Announced", "Trailer Announced"),
                  second.replace("Advent", "Another")]
        queue = [dict(title=t) for t in titles]
        self.assertEqual(ed.duplicates(queue, []), [1])
        self.assertEqual(ed.duplicates(queue[1:2], [queue[0]]), [0])
        self.assertEqual([r["title"] for r in queue], titles)

    def test_local_only(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(bot, "PORTAL_DATA_FILE", Path(tmp)/"data.json"), \
                patch.object(bot.requests.sessions.Session, "request", side_effect=AssertionError) as http:
            for _ in range(2):
                bot.export_portal_data([], [], {"max_tweets_per_day": 4},
                                       [dict(url="a", trending=2)], [], "2026-12-21")
            v5 = json.loads(bot.PORTAL_DATA_FILE.read_text())["editorial_v5"]
            self.assertEqual(len(v5["radar"]["samples"]), 1)
            self.assertEqual(v5["reddit"]["status"], "approval_required")
            self.assertIsNone(ed.memory(NOW, dict(extra_exclude_keywords=[ed.memory(NOW, {})])))
            self.assertEqual(ed.topics(["أنمي قصير خفيف", "Short anime"]), {"short": 2, "light": 1})
            http.assert_not_called()
