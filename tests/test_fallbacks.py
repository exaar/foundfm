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
import links  # noqa: E402
import mb  # noqa: E402
import server  # noqa: E402
from test_ops import Base  # noqa: E402

R1 = "33333333-3333-4333-8333-333333333333"
R2 = "44444444-4444-4444-8444-444444444444"
T1 = "22222222-2222-4222-8222-222222222222"


def release(i, titles, status="Official", rg="G1", date="2020"):
    return {"id": i, "title": "Disc", "status": status, "date": date, "release-group": {"id": rg},
            "media": [{"tracks": [{"title": t, "recording": {"title": t}} for t in titles]}]}


class HandPickedLinks(Base):
    def test_album_link_replaces_the_mbid_of_an_album_of_that_name(self):
        r = self.build([self.op(1, "relink_album", a="skillet", k="awake", to={"name": "Awake", "mbid": R1}, artist=None),
                        self.op(2, "relink_album", a="skillet", k="awake", to={"name": "Awake", "mbid": R2}, artist=None)])
        self.assertEqual(r["op_status"][2], "applied")
        self.assertEqual(self.q("SELECT mbid FROM albums WHERE key = 'awake'")[0][0], R2)

    def test_track_link_replaces_the_mbid_of_a_track_of_that_name(self):
        to = {"artist": {"name": "Skillet", "mbid": None}, "track": {"name": "Hero", "mbid": T1}, "album": None}
        self.build([self.op(1, "relink_track", a="skillet", t="hero", to=to)])
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'hero'")[0][0], T1)

    def test_a_merge_still_only_fills_a_missing_mbid(self):
        self.build([self.op(1, "merge_track", a="skillet", **{"from": "hero", "into": "monster"})])
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'monster'")[0][0], "abc-mbid")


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

    def test_hand_picked_recording_is_kept_when_it_is_not_on_the_scrobbled_album(self):
        def fake_get(path, params):
            return {"id": path.split("/")[1], "releases": [{"title": "Other" if path.endswith("chosen") else "Disc"}]}
        for pinned, want in ((True, "chosen"), (False, "found")):
            with mock.patch.object(mb, "_get", fake_get), mock.patch.object(mb, "_search", lambda *a: "found"),                     mock.patch.object(mb, "_pinned", lambda m: pinned):
                self.assertEqual(mb.fetch("track", "Song", "Band", "chosen", "Disc")[0], want)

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
                return {"data": [{"id": 2, "title": "Journey, Vol. 2", "record_type": "album"},
                                 {"id": 3, "title": "Journey", "record_type": "single", "release_date": "2020"},
                                 {"id": 1, "title": "Journey", "record_type": "album", "release_date": "2021"}]}
            return {"data": []}
        with self.fake(answers):
            self.assertEqual(deezer.find_album("Journey, Vol. 1", "Band")["id"], 1)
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
        deezer._prio.clear()
        self.addCleanup(deezer._prio.clear)

    def tearDown(self):
        db.DZ_DB, db.MB_DB, mb.MB_DB = self.saved_dbs
        super().tearDown()

    def test_album_answer_feeds_about_and_track_lengths(self):
        self.build()
        alid = self.q("SELECT id FROM albums WHERE key = 'awake'")[0][0]
        hero = self.q("SELECT id FROM tracks WHERE key = 'hero'")[0][0]
        full = {"id": 55, "title": "Awake", "link": "https://www.deezer.com/album/55", "release_date": "2009-08-25",
                "label": "Label", "record_type": "album", "genres": {"data": [{"name": "Rock"}]},
                "tracks": {"data": [{"title": "Hero", "duration": 187}, {"title": "Monster", "duration": 178}]}}
        answers = {"/search/artist": {"data": [{"id": 7, "name": "Skillet"}]},
                   "/artist/7/albums": {"data": [{"id": 55, "title": "Awake", "record_type": "album"}]}, "/album/55": full}
        out = sqlite3.connect(db.DZ_DB)
        with mock.patch.object(deezer, "_get", lambda path, params=None: answers.get(path)):
            deezer.lookup(out, "album", alid)
        out.close()
        info = deezer.info("album", alid)
        self.assertEqual((info["released"], info["genres"], len(info["tracklist"])), ("2009-08-25", ["Rock"], 2))
        c = db.connect()
        self.assertEqual(c.execute("SELECT length_ms FROM dz.track_len WHERE track_id = ?", (hero,)).fetchone()[0], 187000)
        c.close()
        self.assertEqual(deezer.entry("album", alid)["url"], "https://www.deezer.com/album/55")

    def about(self, kind, lid):
        c = db.connect()
        try:
            return server.about(c, kind, lid)
        finally:
            c.close()

    def store_mb(self, kind, lid, data):
        c = sqlite3.connect(mb.MB_DB)
        mb.store(c, kind, lid, "mbid", data)
        c.close()

    def test_deezer_stays_when_musicbrainz_finds_the_artist(self):
        self.build()
        arid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        out = sqlite3.connect(db.DZ_DB)
        deezer.store(out, "artist", arid, 7, {"name": "Main Band", "nb_album": 11, "releases": []})
        out.close()
        self.store_mb("artist", arid, {"name": "Main Band", "disambiguation": "note"})
        a = self.about("artist", arid)
        self.assertEqual((a["mb"]["disambiguation"], a["deezer"]["nb_album"]), ("note", 11))
        src = {s["key"]: s for s in server.sources("artist", arid)["sources"]}
        self.assertEqual((src["mb"]["shown"], src["deezer"]["shown"], src["discogs"]["shown"]), (True, True, False))
        # MusicBrainz links another Deezer page: the one found by name was a namesake
        link = {"type": "streaming", "url": {"resource": "https://www.deezer.com/en/artist/8"}}
        self.store_mb("artist", arid, {"name": "Main Band", "relations": [link]})
        self.assertIsNone(self.about("artist", arid)["deezer"])
        answers = {"/artist/8": {"id": 8, "name": "Main Band", "nb_album": 3}, "/artist/8/albums": {"data": []}}
        out = sqlite3.connect(db.DZ_DB)
        with mock.patch.object(deezer, "_get", lambda path, params=None: answers[path]):   # no search
            deezer.lookup(out, "artist", arid)
        out.close()
        self.assertEqual(self.about("artist", arid)["deezer"]["nb_album"], 3)

    def test_deezer_is_asked_about_everything_musicbrainz_was_asked_about(self):
        self.build()
        ids = {k: i for i, k in self.q("SELECT id, key FROM artists")}
        self.store_mb("artist", ids["skillet"], {"name": "Main Band"})
        self.assertEqual(deezer._jobs(), [("artist", ids["skillet"])])
        other = ids["linkin park"]
        self.assertTrue(self.about("artist", other)["deezer_updating"])   # an opened page does not wait for its turn
        self.assertEqual(list(deezer._prio), [("artist", other)])
        deezer._prio.clear()
        out = sqlite3.connect(db.DZ_DB)
        for i in (ids["skillet"], other):
            deezer.store(out, "artist", i, None, None)
        out.close()
        self.assertEqual((deezer._jobs(), self.about("artist", other)["deezer_updating"]), ([], False))   # asked once

    def test_genres_come_from_the_nearest_entity_that_has_some(self):
        self.build()
        tid, ar, al = self.q("SELECT s.track_id, s.artist_id, s.album_id FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                             "WHERE t.key = 'hero' AND s.album_id IS NOT NULL")[0]
        self.assertIsNone(self.about("track", tid)["near"])
        self.store_mb("artist", ar, {"name": "Main Band", "genres": [{"name": "rock", "count": 1}]})
        self.assertEqual(self.about("track", tid)["near"], {"of": "the artist", "genres": ["rock"]})
        self.store_mb("album", al, {"title": "Disc", "tags": [{"name": "metal", "count": 1}]})
        self.assertEqual(self.about("track", tid)["near"], {"of": "its album", "genres": ["metal"]})
        self.store_mb("artist", ar, {"name": "Main Band"})
        self.assertEqual(self.about("artist", ar)["near"], {"of": "its albums", "genres": ["metal"]})
        self.store_mb("track", tid, {"title": "Song", "genres": [{"name": "punk", "count": 1}]})
        self.assertIsNone(self.about("track", tid)["near"])

    def test_the_page_with_most_fans_among_the_linked_ones(self):
        pages = {"/artist/1": {"id": 1, "nb_fan": 5}, "/artist/2": {"id": 2, "nb_fan": 900}, "/artist/2/albums": {"data": []}}
        with mock.patch.object(deezer, "_get", lambda path, params=None: pages.get(path)):
            self.assertEqual(deezer.fetch("artist", "Band", "", [3, 1, 2])[0], 2)

    def test_one_link_per_site(self):
        got = links.collect(
            [{"url": "https://musicbrainz.org/artist/x"}, {"url": "https://band.bandcamp.com/"}, {"url": "https://www.deezer.com/artist/1"},
             {"url": "https://band.example/", "type": "official homepage"}, {"url": "https://twitter.com/band"},
             {"url": "https://plus.google.com/1"}, {"url": "javascript:alert(1)"}, {"url": "https://open.qobuz.com/artist/1"}],
            [{"url": None}, {"url": "https://www.deezer.com/artist/2"}, {"url": "https://x.com/band"}, {"url": "https://fan.example/a"}])
        self.assertEqual([(li["site"], li["name"]) for li in got],
                         [("musicbrainz", "MusicBrainz"), ("deezer", "Deezer"), ("bandcamp", "Bandcamp"), ("official", "Official site"),
                          ("x", "X"), (None, "Qobuz"), (None, "fan.example")])
        self.assertEqual(got[1]["url"], "https://www.deezer.com/artist/1")

    def test_every_site_has_a_logo(self):
        js = (server.STATIC / "icons.js").read_text(encoding="utf-8")
        self.assertEqual([k for k, _n, _d in links.SITES if f"\n  {k}: [" not in js], [])

    def test_track_from_deezer_fills_about_and_the_time_listened(self):
        self.build()
        tid = self.q("SELECT id FROM tracks WHERE key = 'hero'")[0][0]
        c = sqlite3.connect(mb.MB_DB)
        c.execute("INSERT INTO mb_raw VALUES ('track', ?, NULL, 'none', NULL, 1)", (tid,))
        c.commit()
        c.close()
        self.assertEqual(deezer._jobs(), [("track", tid)])
        name, artist = deezer._job_for("track", tid)[:2]
        answers = {"/search": {"data": [{"id": 1, "title": f"{name} (Some Remix)", "artist": {"id": 7, "name": artist}},
                                        {"id": 2, "title": f"{name} (Original Mix)", "artist": {"id": 7, "name": artist}}]},
                   "/track/2": {"id": 2, "title": name, "link": "https://www.deezer.com/track/2", "duration": 370, "bpm": 0,
                                "release_date": "2010-08-31", "isrc": "XX1", "album": {"title": "Disc"}}}
        out = sqlite3.connect(db.DZ_DB)
        with mock.patch.object(deezer, "_get", lambda path, params=None: answers.get(path)):
            deezer.lookup(out, "track", tid)
        out.close()
        page = server.api_track(tid)
        z = page["deezer"]
        self.assertEqual((z["length"], z["released"], z["isrc"], z["album"], z["bpm"]), (370000, "2010-08-31", "XX1", "Disc", None))
        self.assertEqual((page["mb"], page["listened"]["coverage"]), (None, 1.0))
        src = [(s["key"], s.get("shown")) for s in server.sources("track", tid)["sources"]]
        self.assertEqual(src, [("mb", False), ("deezer", True), ("itunes", False), ("img", None)])
        self.assertEqual(deezer._jobs(), [])

    def test_which_deezer_track_is_taken(self):
        def hit(i, title, ar=7, album="Best Of", artist="Band"):
            return {"id": i, "title": title, "artist": {"id": ar, "name": artist}, "album": {"title": album}}
        found = {"data": [hit(1, "Song", artist="Tribute"), hit(2, "Song (Live)"), hit(3, "Song"), hit(4, "Song", album="Disc"),
                          hit(5, "Song (feat. Guest)", ar=8)]}
        with mock.patch.object(deezer, "_get", lambda path, params=None: found):
            self.assertEqual(deezer.find_track("Song", "Band")["id"], 3)
            self.assertEqual(deezer.find_track("Song", "Band", "Disc")["id"], 4)
            self.assertEqual(deezer.find_track("Song", "Band", "Disc", [8])["id"], 5)
            self.assertIsNone(deezer.find_track("Song (Other Remix)", "Band"))

    def deezer_lookup(self, kind, lid, answers):
        asked = []

        def get(path, params=None):
            asked.append(path)
            return answers.get(path)
        out = sqlite3.connect(db.DZ_DB)
        with mock.patch.object(deezer, "_get", get):
            deezer.lookup(out, kind, lid)
        out.close()
        return asked

    def test_a_page_chosen_by_hand_wins_until_it_is_taken_back(self):
        self.build()
        arid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        link = {"type": "streaming", "url": {"resource": "https://www.deezer.com/artist/8"}}
        self.store_mb("artist", arid, {"name": "Main Band", "relations": [link]})
        answers = {"/artist/8": {"id": 8, "name": "Linked", "nb_album": 1}, "/artist/8/albums": {"data": []},
                   "/artist/9": {"id": 9, "name": "Chosen", "nb_album": 2}, "/artist/9/albums": {"data": []}}
        deezer.link("artist", arid, "https://www.deezer.com/en/artist/9?utm_source=x")
        self.assertEqual((list(deezer._prio), deezer.entry("artist", arid)["status"]), ([("artist", arid)], "missing"))
        self.assertEqual(self.deezer_lookup("artist", arid, answers), ["/artist/9", "/artist/9/albums"])
        self.assertEqual(deezer.info("artist", arid)["name"], "Chosen")      # not hidden as a namesake
        src = {s["key"]: s for s in server.sources("artist", arid)["sources"]}
        self.assertEqual((src["deezer"]["shown"], src["deezer"]["detail"]), (True, "linked by you"))
        al = self.q("SELECT id FROM albums WHERE key = 'awake'")[0][0]
        self.assertEqual(deezer._job_for("album", al)[2], [9])               # its albums are looked for on that page
        deezer.link("artist", arid, "")
        self.deezer_lookup("artist", arid, answers)
        self.assertEqual((deezer.info("artist", arid)["name"], deezer.entry("artist", arid)["pinned"]), ("Linked", False))

    def test_a_chosen_track_page_replaces_its_length(self):
        self.build()
        tid = self.q("SELECT id FROM tracks WHERE key = 'hero'")[0][0]
        out = sqlite3.connect(db.DZ_DB)
        deezer.store(out, "track", tid, 1, {"title": "Hero", "length": 1000})
        out.close()
        deezer.link("track", tid, "https://www.deezer.com/track/2")
        self.assertEqual(self.deezer_lookup("track", tid, {"/track/2": {"id": 2, "title": "Hero", "duration": 7}}), ["/track/2"])
        c = db.connect()
        self.assertEqual([r[0] for r in c.execute("SELECT length_ms FROM dz.track_len WHERE track_id = ?", (tid,))], [7000])
        c.close()

    def test_links_must_be_deezer_pages_of_that_kind(self):
        self.assertEqual(deezer.parse_url("album", "deezer.com/pt-br/album/5"), 5)
        for bad in ("https://www.deezer.com/track/5", "https://example.com/album/5", "hello"):
            with self.assertRaises(ValueError):
                deezer.parse_url("album", bad)

    def test_pages_to_choose_from(self):
        self.build()
        arid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        answers = {"/search": {"data": [{"id": 1, "title": "Hero", "artist": {"id": 7, "name": "Skillet"}},
                                        {"id": 2, "title": "Hero", "artist": {"id": 5, "name": "Other"}}]},
                   "/search/artist": {"data": [{"id": 4, "name": "Skillet Tribute"}, {"id": 6, "name": "Skillet"}, {"id": 7, "name": "Skillet"}]},
                   "/artist/9": {"id": 9, "name": "Another Name"},
                   "/artist/7": {"id": 7, "nb_album": 2, "nb_fan": 1500},
                   "/artist/7/albums": {"data": [{"title": "Awake (Deluxe Edition)"}, {"title": "Unknown Here"}]},
                   "/artist/7/top": {"data": [{"title": "Hero"}]}}
        with mock.patch.object(deezer, "_get", lambda path, params=None: answers.get(path)):
            d = deezer.candidates("artist", arid)
            self.assertEqual([(i["id"], i["same"]) for i in d["items"]], [(7, True), (6, True), (4, False)])   # who recorded the top track first
            self.assertEqual((d["current"], d["pinned"]), (None, False))
            d = deezer.candidates("artist", arid, "https://www.deezer.com/artist/9")
            self.assertEqual([(i["url"], i["name"]) for i in d["items"]], [("https://www.deezer.com/artist/9", "Another Name")])
            with mock.patch.object(deezer, "_unshare", lambda u: "https://www.deezer.com/en/artist/9?x=1"):
                self.assertEqual(deezer.candidates("artist", arid, "https://link.deezer.com/s/abc")["items"][0]["id"], 9)
            with self.assertRaises(ValueError):
                deezer.candidates("artist", arid, "https://www.deezer.com/artist/404")
            c = deezer.candidate(arid, 7)
        self.assertEqual((c["note"], sorted(c["mine"])), ("2 releases · 1,500 fans · Awake (Deluxe Edition), Unknown Here", ["Awake", "Hero"]))

    def test_a_namesake_with_more_of_the_library_is_suggested_not_taken(self):
        self.build()
        arid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        hit = {"title": "Hero", "artist": {"id": 7, "name": "Skillet"}}
        found = {"data": [hit]}
        answers = {"/search": found, "/search/artist": {"data": [{"id": 6, "name": "Skillet"}]},
                   "/artist/6": {"id": 6, "name": "Skillet"}, "/artist/6/albums": {"data": []}, "/artist/6/top": {"data": []},
                   "/artist/7": {"id": 7, "name": "Skillet"}, "/artist/7/albums": {"data": []}, "/artist/7/top": {"data": [hit]}}

        def pill():
            return {s["key"]: s for s in server.sources("artist", arid)["sources"]}["deezer"]
        with mock.patch.object(mb, "_top_tracks", lambda name, n: ["Hero"]):
            self.deezer_lookup("artist", arid, answers)
            self.assertEqual((deezer.entry("artist", arid)["id"], pill()["better"], deezer._unjudged()), (6, "Hero", []))
            with mock.patch.object(deezer, "_get", lambda path, params=None: answers.get(path)):
                items = deezer.candidates("artist", arid)["items"]
            self.assertEqual([(i["id"], i["tip"]) for i in items], [(7, "Hero"), (6, None)])
            for linked, better in (([6], None), ([6, 7], "Hero")):      # several links: the one with most fans may be wrong
                rel = [{"type": "streaming", "url": {"resource": f"https://www.deezer.com/artist/{i}"}} for i in linked]
                self.store_mb("artist", arid, {"name": "Skillet", "relations": rel})
                self.deezer_lookup("artist", arid, answers)
                self.assertEqual((deezer.entry("artist", arid)["id"], pill()["better"]), (6, better))
            self.store_mb("artist", arid, None)
            deezer.link("artist", arid, "https://www.deezer.com/artist/6")     # keeping the present page settles it
            self.deezer_lookup("artist", arid, answers)
            self.assertIsNone(pill()["better"])
            deezer.link("artist", arid, "")
            found["data"] = [hit, {"title": "Hero", "artist": {"id": 6, "name": "Skillet"}}]   # the present page has the track too
            self.deezer_lookup("artist", arid, answers)
            self.assertIsNone(pill()["better"])

    def test_the_picture_comes_from_the_chosen_page(self):
        self.build()
        arid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        deezer.link("artist", arid, "https://www.deezer.com/artist/9")
        img = self.tmp / "img"
        img.mkdir()
        (img / f"artist-{arid}.jpg").write_bytes(b"namesake")
        asked = []

        def get(path, params=None):
            asked.append(path)
            return {"id": 9, "picture_big": "https://x/images/artist//500.jpg"}      # Deezer has no picture of it
        with mock.patch.object(server, "IMG_DIR", img), mock.patch.object(deezer, "_get", get), \
                mock.patch.object(server, "conn", db.connect):
            server._fetch_image("artist", arid, force=True)
        self.assertEqual(asked, ["/artist/9"])
        self.assertFalse((img / f"artist-{arid}.jpg").exists())
        self.assertEqual((img / ".replaced" / f"artist-{arid}.jpg").read_bytes(), b"namesake")

    def test_nothing_found_keeps_an_earlier_answer(self):
        self.build()
        alid = self.q("SELECT id FROM albums WHERE key = 'awake'")[0][0]
        out = sqlite3.connect(db.DZ_DB)
        deezer.store(out, "album", alid, 55, {"title": "Awake", "tracklist": []})
        with mock.patch.object(deezer, "_get", lambda path, params=None: {"data": []}):
            deezer.lookup(out, "album", alid)
        out.close()
        self.assertEqual(deezer.entry("album", alid)["status"], "ok")


if __name__ == "__main__":
    unittest.main()
