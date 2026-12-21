import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import anime_tweet_bot as bot
import sa_trends as sa

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)


def rss(*titles, at=NOW):
    items = "".join(f"<item><title>{title}</title><pubDate>{format_datetime(at)}</pubDate></item>"
                    for title in titles)
    return f"<rss><channel><link>{sa.URL}</link>{items}</channel></rss>".encode()


def response(raw, status=200):
    r = MagicMock()
    r.__enter__.return_value = r
    r.status_code = status
    r.iter_content.return_value = [raw]
    return r


class SaudiTests(unittest.TestCase):
    def test_region_dates_and_empty(self):
        for raw in (rss("Naruto").replace(b"SA", b"US"), rss("Naruto", at=NOW-timedelta(days=1)),
                    rss("Naruto", at=NOW+timedelta(hours=1)), b"<!DOCTYPE rss>", b"x"*512001):
            with self.assertRaises(ValueError):
                sa.parse(raw, NOW, {})
        self.assertEqual(sa.parse(rss(), NOW, {}), {"queries": 0, "matches": {}})

    def test_language(self):
        titles = ["وَن بيس الحلقة", "ONE PIECE", "Narutox", "مباراة", "ناروتو", "fool night"]
        names = sa.catalog([dict(title="Fool Night")], ["naruto"])
        found = sa.parse(rss(*titles), NOW, names)
        self.assertEqual(set(found["matches"]), {"One Piece", "Fool Night"})
        self.assertEqual(found["queries"], 6)
        self.assertEqual(sa.parse(rss("الدوري السعودي"), NOW, names)["matches"], {})

    @patch.object(sa.requests, "get")
    def test_cache_and_failure(self, get):
        get.side_effect = [response(rss("Naruto")), sa.requests.Timeout(), response(rss("Naruto"), 429)]
        sample = sa.refresh({}, NOW, sa.catalog([], []))
        get.assert_called_once()
        self.assertEqual(get.call_args.args, (sa.URL,))
        self.assertEqual(sample["status"], "ok")
        self.assertEqual(sa.refresh(sample, NOW+timedelta(minutes=59), {}), sample)
        failed = sa.refresh(sample, NOW+sa.INTERVAL, {})
        self.assertEqual((failed["matches"], failed["queries"], failed["status"]), ({}, None, "unavailable"))
        self.assertEqual(failed["success_at"], sample["success_at"])
        self.assertEqual(sa.refresh(failed, NOW+sa.INTERVAL, {}), failed)
        self.assertEqual(sa.refresh(failed, NOW+2*sa.INTERVAL, {})["status"], "unavailable")
        self.assertEqual(get.call_count, 3)

    @patch.object(sa.requests, "get")
    def test_preview_only(self, get):
        get.return_value = response(rss("ون بيس"))
        q = [dict(title=x) for x in ("Other news", "One Piece Trailer", "One Piece Trailer")]
        report = dict(shortlist_preview_indexes=[0, 1])
        sa.attach(report, {}, NOW, [], q, {})
        self.assertEqual(report["shortlist_preview_indexes"], [1, 0])
        self.assertEqual(report["google_sa"]["preview_indexes"], [1])
        self.assertEqual(q[0]["title"], "Other news")
        sa.attach(dict(shortlist_preview_indexes=[0, 1]), report, NOW, [], q, {})
        get.assert_called_once()

    @patch.object(sa.requests, "get")
    def test_history_does_not_promote(self, get):
        get.side_effect = [response(rss("ناروتو")), response(rss("رياضة", at=NOW+sa.INTERVAL))]
        q = [dict(title="Other"), dict(title="Naruto")]
        first, second = (dict(shortlist_preview_indexes=[0, 1]) for _ in range(2))
        sa.attach(first, {}, NOW, [], q, {})
        sa.attach(second, first, NOW+sa.INTERVAL, [], q, {})
        self.assertIn("Naruto", second["google_sa"]["seen_24h"])
        self.assertEqual(second["google_sa"]["matches"], {})
        self.assertEqual(second["shortlist_preview_indexes"], [0, 1])

    @patch.object(sa.requests, "get")
    def test_export(self, get):
        get.return_value = response(rss("ون بيس", at=datetime.now(timezone.utc)))
        with tempfile.TemporaryDirectory() as folder, patch.object(bot, "PORTAL_DATA_FILE", Path(folder)/"data.json"):
            for _ in range(2):
                bot.export_portal_data([], [], {"max_tweets_per_day": 4}, [],
                                       [{"title": "One Piece"}], "2026-12-22", refresh_sa=True)
            data = json.loads(bot.PORTAL_DATA_FILE.read_text())
            self.assertEqual(data["editorial_v5"]["google_sa"]["preview_indexes"], [0])
            self.assertEqual(data["campaign"]["total"]["published"], 0)
            get.assert_called_once()
