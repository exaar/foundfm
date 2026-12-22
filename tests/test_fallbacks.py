"""Which release an album gets, hand-picked links winning over names, and Deezer as the last fallback.
No network: every HTTP call is replaced.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import deezer  # noqa: E402
import mb  # noqa: E402
from test_ops import Base  # noqa: E402

R1 = "33333333-3333-4333-8333-333333333333"
R2 = "44444444-4444-4444-8444-444444444444"
T1 = "22222222-2222-4222-8222-222222222222"


def release(i, titles, status="Official", rg="G1", date="2020"):
    return {"id": i, "title": "Disc", "status": status, "date": date, "release-group": {"id": rg},
            "media": [{"tracks": [{"title": t, "recording": {"title": t}} for t in titles]}]}


class HandPickedLinks(Base):
    def test_album_link_replaces_the_mbid_of_an_album_of_that_name(self):
        r = self.build([self.op(1, "relink_album", a="second band", k="second album", to={"name": "Second Album", "mbid": R1}, artist=None),
                        self.op(2, "relink_album", a="second band", k="second album", to={"name": "Second Album", "mbid": R2}, artist=None)])
        self.assertEqual(r["op_status"][2], "applied")
        self.assertEqual(self.q("SELECT mbid FROM albums WHERE key = 'second album'")[0][0], R2)

    def test_track_link_replaces_the_mbid_of_a_track_of_that_name(self):
        to = {"artist": {"name": "Second Band", "mbid": None}, "track": {"name": "Short Song", "mbid": T1}, "album": None}
        self.build([self.op(1, "relink_track", a="second band", t="short song", to=to)])
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'short song'")[0][0], T1)

    def test_a_merge_still_only_fills_a_missing_mbid(self):
        self.build([self.op(1, "merge_track", a="second band", **{"from": "short song", "into": "loud song"})])
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'loud song'")[0][0], "abc-mbid")


class ReleaseChoice(unittest.TestCase):
    def run_fuller(self, current, scrobbled, browse, pinned=False):
        calls = []

        def fake_get(path, params):
            calls.append(path)
            if path == "release":
                return {"releases": browse}
            return next(r for r in browse if r["id"] == path.split("/")[1])
        with mock.patch.object(mb, "_get", fake_get), mock.patch.object(mb, "_scrobbled", lambda al, ar: scrobbled), \
                mock.patch.object(mb, "_pinned", lambda m: pinned):
            used, _d = mb.fuller(current["id"], current, "Disc", "Band")
        return used, calls

    def test_short_edition_gives_way_to_the_release_with_the_scrobbled_tracks(self):
        short = release("short", ["One", "Two"])
        full = release("full", ["One", "Two", "Three", "Four"])
        other = release("boot", ["One", "Two", "Three", "Four", "Five"], status="Bootleg")
        used, calls = self.run_fuller(short, {mb.title_key("Three"), mb.title_key("One")}, [short, other, full])
        self.assertEqual(used, "full")
        self.assertEqual(calls, ["release", "release/full"])

    def test_release_with_every_scrobbled_track_is_kept_without_requests(self):
        short = release("short", ["One", "Two"])
        used, calls = self.run_fuller(short, {mb.title_key("One")}, [short])
        self.assertEqual((used, calls), ("short", []))

    def test_hand_picked_release_is_kept(self):
        short = release("short", ["One"])
        used, calls = self.run_fuller(short, {mb.title_key("Two")}, [short, release("full", ["One", "Two"])], pinned=True)
        self.assertEqual((used, calls), ("short", []))

    def test_search_prefers_the_official_album_with_the_most_tracks(self):
        hits = [{"id": "boot", "title": "Disc", "status": "Bootleg", "track-count": 20,
                 "release-group": {"primary-type": "Album"}},
                {"id": "single", "title": "Disc", "status": "Official", "track-count": 2,
                 "release-group": {"primary-type": "Single"}},
                {"id": "small", "title": "Disc", "status": "Official", "track-count": 6,
                 "release-group": {"primary-type": "Album"}},
                {"id": "big", "title": "Disc", "status": "Official", "track-count": 14,
                 "release-group": {"primary-type": "Album"}}]
        with mock.patch.object(mb, "_get", lambda p, q: {"releases": hits}), mock.patch.object(mb, "artist_mbid", lambda a: "A1"):
            self.assertEqual(mb._search("album", "Disc", "Band"), "big")


class DeezerMatching(unittest.TestCase):
    def fake(self, answers):
        return mock.patch.object(deezer, "_get", lambda path, params=None: answers(path, params or {}))

    def test_artist_found_through_a_track_search(self):
        def answers(path, q):
            if path == "/search/artist":
                return {"data": [{"id": 9, "name": "Someone Else"}]}
            return {"data": [{"artist": {"id": 7, "name": "The Band"}}]}
        with self.fake(answers):
            self.assertEqual(deezer.find_artist("the band")["id"], 7)
            self.assertIsNone(deezer.find_artist("Nobody"))

    def test_album_from_the_discography_ignoring_vol_1(self):
        def answers(path, q):
            if path == "/search/artist":
                return {"data": [{"id": 7, "name": "Band"}]}
            if path == "/artist/7/albums":
                return {"data": [{"id": 2, "title": "Long Road, Vol. 2", "record_type": "album"},
                                 {"id": 3, "title": "Long Road", "record_type": "single", "release_date": "2020"},
                                 {"id": 1, "title": "Long Road", "record_type": "album", "release_date": "2021"}]}
            return {"data": []}
        with self.fake(answers):
            self.assertEqual(deezer.find_album("Long Road, Vol. 1", "Band")["id"], 1)
            self.assertIsNone(deezer.find_album("Other", "Band"))

    def test_album_search_needs_the_same_artist(self):
        def answers(path, q):
            if path == "/search/album":
                return {"data": [{"id": 5, "title": "Disc", "artist": {"name": "Other Band"}},
                                 {"id": 6, "title": "Disc (Deluxe Edition)", "artist": {"name": "Band"}}]}
            return {"data": []}
        with self.fake(answers):
            self.assertEqual(deezer.find_album("Disc", "Band")["id"], 6)


class DeezerStore(Base):
    def setUp(self):
        super().setUp()
        self.saved_dbs = db.DZ_DB, db.MB_DB, mb.MB_DB
        db.DZ_DB, db.MB_DB, mb.MB_DB = self.tmp / "deezer.db", self.tmp / "mb.db", self.tmp / "mb.db"
        mb.init_db()
        deezer.init_db()

    def tearDown(self):
        db.DZ_DB, db.MB_DB, mb.MB_DB = self.saved_dbs
        super().tearDown()

    def test_album_answer_feeds_about_and_track_lengths(self):
        self.build()
        alid = self.q("SELECT id FROM albums WHERE key = 'second album'")[0][0]
        short = self.q("SELECT id FROM tracks WHERE key = 'short song'")[0][0]
        full = {"id": 55, "title": "Second Album", "link": "https://www.deezer.com/album/55", "release_date": "2009-01-02",
                "label": "Label", "record_type": "album", "genres": {"data": [{"name": "Rock"}]},
                "tracks": {"data": [{"title": "Short Song", "duration": 187}, {"title": "Loud Song", "duration": 178}]}}
        answers = {"/search/artist": {"data": [{"id": 7, "name": "Second Band"}]},
                   "/artist/7/albums": {"data": [{"id": 55, "title": "Second Album", "record_type": "album"}]}, "/album/55": full}
        out = sqlite3.connect(db.DZ_DB)
        with mock.patch.object(deezer, "_get", lambda path, params=None: answers.get(path)):
            deezer.lookup(out, "album", alid)
        out.close()
        info = deezer.info("album", alid)
        self.assertEqual((info["released"], info["genres"], len(info["tracklist"])), ("2009-01-02", ["Rock"], 2))
        c = db.connect()
        self.assertEqual(c.execute("SELECT length_ms FROM dz.track_len WHERE track_id = ?", (short,)).fetchone()[0], 187000)
        c.close()
        self.assertEqual(deezer.entry("album", alid)["url"], "https://www.deezer.com/album/55")

    def test_nothing_found_keeps_an_earlier_answer(self):
        self.build()
        alid = self.q("SELECT id FROM albums WHERE key = 'second album'")[0][0]
        out = sqlite3.connect(db.DZ_DB)
        deezer.store(out, "album", alid, 55, {"title": "Second Album", "tracklist": []})
        with mock.patch.object(deezer, "_get", lambda path, params=None: {"data": []}):
            deezer.lookup(out, "album", alid)
        out.close()
        self.assertEqual(deezer.entry("album", alid)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
