import json
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import anime_tweet_bot as bot
import studio as st

NOW = datetime(2026, 12, 21, 11, 20, tzinfo=st.KSA)


def media(n):
    return dict(
        id=n,
        isAdult=False,
        format="TV",
        title=dict(english="Title " + str(n), romaji="Title"),
        genres=[["Comedy", "Drama", "Action", "Fantasy"][n % 4]],
        episodes=12,
        duration=24,
        relations={"edges": []},
        status="FINISHED",
        averageScore=85,
        popularity=100 - n,
    )


def schedule():
    return [
        dict(media=media(i), episode=1, airingAt=int(NOW.timestamp()) + 3600 * i) for i in range(1, 5)
    ]


class StudioTests(unittest.TestCase):
    def test_slots(self):
        day = {"date": "2026-12-21"}
        cal = {**day, "category": "calendar"}
        self.assertEqual(st.slot(NOW, [], 4), ("calendar", False))
        self.assertEqual(st.slot(NOW, [cal, day, day], 4), (None, False))
        self.assertEqual(st.slot(NOW.replace(hour=20), [cal], 4), ("picks", False))
        self.assertEqual(st.slot(NOW.replace(day=23, hour=20), [], 4), ("ranking", False))
        self.assertEqual(st.slot(NOW, [day] * 4, 4), (None, False))

    def test_calendar(self):
        items = schedule()
        items[0]["media"]["isAdult"] = True
        items[1]["airingAt"] = int(NOW.timestamp()) - 1
        items[2]["airingAt"] = int(NOW.timestamp()) + 86400
        c = st.make_card("calendar", NOW, [], {}, items)
        self.assertEqual(c["rows"], [("4:1", "Title 4", "اليوم  •  الحلقة 1", "15:20")])
        self.assertTrue(st.render(c).startswith(b"\xff\xd8"))
        self.assertIsNone(st.make_card("calendar", NOW, [c], {}, items))

    def test_picks(self):
        items = [media(n) for n in range(6)]
        items[0]["relations"]["edges"] = [{"relationType": "PREQUEL"}]
        items[1]["averageScore"] = 30
        items[2]["episodes"] = 20
        c = st.make_card("picks", NOW, [], {"extra_exclude_keywords": ["Title 3"]}, items)
        self.assertEqual(c["items"], ["4", "5"])
        self.assertIsNone(st.make_card("picks", NOW, [c], {}, items))

    def test_repeat_after_five_cards_uses_same_page(self):
        pool = [media(n) for n in range(8)]
        old = st.make_card("picks", NOW, [], {}, pool)
        history = [old] + [dict(category="picks", items=[str(n)]) for n in range(3, 8)]
        pool += [dict(media(8), isAdult=True), dict(media(9), averageScore=20),
                 media(10), media(11)]
        with patch.object(st, "fetch", return_value=pool) as fetch:
            result = st.make_card("picks", NOW, history, {})
            fetch.assert_called_once_with("picks", NOW)
        self.assertEqual(result["items"], ["0", "1", "10"])
        self.assertNotEqual(old["card_key"], result["card_key"])
        self.assertIsNone(st.make_card("picks", NOW, history,
                          {"extra_exclude_keywords": ["Title 10", "Title 11"]}, pool))

    def test_reordered_repeat_cannot_bypass_filter(self):
        pool = [media(n) for n in range(3)]
        old = st.make_card("picks", NOW, [], {}, pool)
        history = [old] + [dict(category="picks", items=[str(n)]) for n in range(3, 8)]
        self.assertIsNone(st.make_card("picks", NOW, history, {}, pool[::-1]))

    def test_ranking(self):
        items = [dict(media(i), status="RELEASING", trending=90 - i) for i in range(8)]
        c = st.make_card("ranking", NOW, [], {}, items)
        self.assertEqual(c["items"], ["0", "1", "2", "3", "4"])
        self.assertIsNone(st.make_card("ranking", NOW, [c], {}, items))

    def test_snapshot(self):
        p = {"tweet_id": "1", "posted_at": NOW.isoformat(), "category": "calendar"}
        when = NOW + timedelta(hours=25)
        zero = dict(p, metrics={"views": 0, "updated_at": when.isoformat()})
        later = dict(
            p,
            metrics={
                "views": 10,
                "likes": 1,
                "retweets": 1,
                "bookmarks": 0,
                "replies": 0,
                "quotes": 0,
                "updated_at": (when + timedelta(hours=6)).isoformat(),
            },
        )
        state = st.campaign({}, [zero, dict(p, tweet_id="2")], [], when)
        self.assertEqual(state["total"]["measured"], 1)
        self.assertEqual(state["total"]["mean"], 0)
        self.assertIsNone(state["total"]["rate"])
        totals = st.campaign(
            state, [later, zero, dict(p, tweet_id="4", posted_at=st.END.isoformat())], [], st.END
        )["total"]
        self.assertEqual(
            (totals["published"], totals["views"], totals["rate"], totals["day_mean"]), (2, 10, 20, 0)
        )
        self.assertEqual(st.campaign(state, [], [], st.END)["total"], totals)

    def test_followers(self):
        s = {}
        with patch.object(st.requests, "get") as get:
            get.return_value.json.return_value = {
                "data": {"username": "OutakoNews", "public_metrics": {"followers_count": 0}}
            }
            st.followers(s, "mock", NOW)
            st.followers(s, "mock", NOW)
            get.assert_called_once()
            self.assertEqual(s["audience"], {"2026-12-21": 0})
            get.side_effect = st.requests.Timeout()
            st.followers(s, "mock", NOW + timedelta(days=1))
            self.assertEqual(s["audience_status"], "unavailable")
            self.assertEqual(s["audience"], {"2026-12-21": 0})

    def test_main_twice(self):
        with ExitStack() as stack:
            tmp = Path(stack.enter_context(tempfile.TemporaryDirectory()))

            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return NOW.astimezone(tz)

            for attr, v in [
                ("datetime", Clock),
                ("POSTED_FILE", tmp / "history.json"),
                ("POSTED_CLIPS_FILE", tmp / "clips.json"),
                ("CONFIG_FILE", tmp / "config.json"),
                ("PORTAL_DATA_FILE", tmp / "data.json"),
            ]:
                stack.enter_context(patch.object(bot, attr, v))
            bot.CONFIG_FILE.write_text(
                json.dumps(dict(max_tweets_per_day=4, enable_anilist_trends=False))
            )
            stack.enter_context(patch("sys.argv", ["bot"]))
            attach = stack.enter_context(patch.object(bot.sa_trends, "attach"))
            stack.enter_context(patch.object(bot, "collect_candidate_queue", return_value=[]))
            stack.enter_context(patch.object(bot, "refresh_metrics_batch", return_value=(False, None)))
            stack.enter_context(patch.object(bot, "refresh_x_oauth2_tokens", return_value="mock"))
            stack.enter_context(patch.object(bot, "upload_media_v2", return_value="media"))
            send = stack.enter_context(patch.object(bot, "post_tweet_v2", return_value="111"))
            fetch = stack.enter_context(patch.object(st, "fetch", return_value=schedule()))
            fetch.side_effect = st.requests.Timeout()
            bot.main()
            send.assert_not_called()
            fetch.side_effect = None
            bot.main()
            bot.main()
            send.assert_called_once()
            self.assertEqual(attach.call_count, 3)
            self.assertEqual(
                json.loads(bot.PORTAL_DATA_FILE.read_text())["campaign"]["groups"]["calendar"][
                    "published"
                ],
                1,
            )
