"""0.3 metadata: picking the right MusicBrainz recording, moving tracks off compilations, Deezer / iTunes votes.
No network: every HTTP call is replaced."""
import csv
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import admin  # noqa: E402
import db  # noqa: E402
import edits  # noqa: E402
import ext  # noqa: E402
import mb  # noqa: E402


def rec(i, title, releases, score=100, length=None):
    return {"id": i, "score": score, "title": title, "length": length,
            "releases": [{"title": t, "release-group": {"primary-type": p, "secondary-types": s}} for t, p, s in releases]}


class PickRecording(unittest.TestCase):
    LIVE = rec("live", "Star Song", [("Live in Town", "Album", ["Live"])], length=1)
    COMP = rec("comp", "Star Song", [("100 Hits", "Album", ["Compilation"])], length=1)
    STUDIO = rec("studio", "Star Song", [("First Album", "Album", [])], score=95)

    def test_scrobbled_album_wins(self):
        self.assertEqual(mb.pick_recording([self.LIVE, self.COMP, self.STUDIO], "Star Song", "First Album"), "studio")

    def test_studio_release_beats_live_and_compilation_without_album(self):
        self.assertEqual(mb.pick_recording([self.LIVE, self.COMP, self.STUDIO], "Star Song", None), "studio")

    def test_title_and_score_still_required(self):
        self.assertIsNone(mb.pick_recording([rec("x", "Other", []), rec("y", "Star Song", [], score=80)], "Star Song"))

    def test_album_key(self):
        self.assertEqual(mb.album_key("Meteora (Bonus Edition)"), mb.album_key("Meteora"))
        self.assertEqual(mb.album_key("Rise - Single"), "rise")
        self.assertEqual(mb.album_key("Чёрный"), mb.album_key("черный"))
        self.assertNotEqual(mb.album_key("Live at Wembley"), mb.album_key("Wembley"))

    def test_lastfm_mbid_off_album_falls_back_to_search(self):
        calls = []

        def fake_get(path, params):
            calls.append(path)
            if path == "recording/lastfm":
                return rec("lastfm", "Star Song", [("Live in Town", "Album", ["Live"])])
            if path == "recording":
                return {"recordings": [self.LIVE, self.STUDIO]}
            return rec(path.split("/")[1], "Star Song", [("First Album", "Album", [])])
        with mock.patch.object(mb, "_get", fake_get), mock.patch.object(mb, "artist_mbid", lambda a: None), \
                mock.patch.object(mb, "album_mbid", lambda al, ar: (None, None)):
            used, d = mb.fetch("track", "Star Song", "Band", "lastfm", "First Album")
        self.assertEqual(used, "studio")
        self.assertEqual(calls, ["recording/lastfm", "recording", "recording/studio"])


class Matching(unittest.TestCase):
    """Searches by the artist's MusicBrainz id, aliases, tracklists; no network (_get is replaced)."""

    def run_fetch(self, kind, name, artist, album, answers, arid="A1", release=None):
        calls = []

        def fake_get(path, params):
            calls.append((path, params.get("query")))
            return answers(path, params)
        with mock.patch.object(mb, "_get", fake_get), mock.patch.object(mb, "artist_mbid", lambda a: arid), \
                mock.patch.object(mb, "album_mbid", lambda al, ar: (None, release)), \
                mock.patch.object(mb, "_scrobbled", lambda al, ar: set()):
            used, _d = mb.fetch(kind, name, artist, None, album)
        return used, calls

    def test_artist_found_by_alias(self):
        hit = {"id": "A1", "name": "Band", "sort-name": "Band", "aliases": [{"name": "Old Band Name"}]}
        used, calls = self.run_fetch("artist", "Old Band Name", "", None,
                                     lambda p, q: {"artists": [hit]} if p == "artist" else {"id": "A1"})
        self.assertEqual(used, "A1")
        self.assertNotIn('artist:"', calls[0][1])   # free text, so aliases count

    def test_artist_found_by_credited_name(self):
        hit = {"id": "A1", "score": 100, "name": "Band", "sort-name": "Band", "aliases": []}

        def answers(p, q):
            if p == "artist":
                return {"artists": [hit]}
            if p == "recording":
                return {"recordings": [{"title": "x", "artist-credit": [{"name": "Credit Name"}]}]}
            return {"id": "A1"}
        used, _ = self.run_fetch("artist", "Credit Name", "", None, answers)
        self.assertEqual(used, "A1")

    def test_feat_artist_resolves_to_main_artist(self):
        hit = {"id": "S1", "name": "Singer", "sort-name": "Singer"}
        used, _ = self.run_fetch("artist", "Singer (feat. Guest)", "", None,
                                 lambda p, q: {"artists": [hit]} if p == "artist" else {"id": "S1"})
        self.assertEqual(used, "S1")

    def test_track_by_artist_id_with_other_credit_and_rework_suffix(self):
        rec = {"id": "R1", "score": 38, "title": "Some Song (Rework)", "releases": [{"title": "20"}]}
        used, calls = self.run_fetch("track", "Some Song - Rework", "Some Band", None,
                                     lambda p, q: {"recordings": [rec]} if p == "recording" else {"id": "R1"})
        self.assertEqual(used, "R1")
        self.assertIn("arid:A1", calls[0][1])
        self.assertNotIn('"', calls[0][1])

    def test_feat_in_title(self):
        recs = [{"id": "R2", "score": 100, "title": "Shake", "releases": [{"title": "Debut"}]}]
        used, _ = self.run_fetch("track", "Shake (feat. Guest Two)", "Lead", None,
                                 lambda p, q: {"recordings": recs} if p == "recording" else {"id": "R2"})
        self.assertEqual(used, "R2")

    def test_guest_in_title_picks_that_version(self):
        one = {"id": "B", "score": 100, "title": "Shake", "releases": [{"title": "Shake"}],
                 "artist-credit": [{"name": "Lead"}, {"name": "Guest One"}]}
        two = {"id": "T", "score": 100, "title": "Shake", "releases": [{"title": "Shake"}],
                 "artist-credit": [{"name": "Lead"}, {"name": "Guest Two"}]}
        self.assertEqual(mb.pick_recording([one, two], "Shake (feat. Guest Two)",
                                           "Shake (feat. Guest Two) - Single"), "T")

    def test_namesake_artists_resolved_by_top_track(self):
        a = {"id": "E-other", "name": "Echo", "sort-name": "Echo"}
        b = {"id": "E-band", "name": "Echo", "sort-name": "Echo"}

        def answers(p, q):
            if p == "artist":
                return {"artists": [a, b]}
            if p == "recording":
                return {"recordings": [{"title": "Known Hit"}]} if "E-band" in q["query"] else {"recordings": []}
            return {"id": "E-band"}
        with mock.patch.object(mb, "_top_tracks", lambda artist, n: ["Known Hit"]):
            used, _ = self.run_fetch("artist", "Echo", "", None, answers)
        self.assertEqual(used, "E-band")

    def test_track_from_album_tracklist_needs_no_search(self):
        release = {"media": [{"tracks": [{"title": "Track", "recording": {"id": "R3", "title": "Track"}}]}]}
        used, calls = self.run_fetch("track", "Track", "Band", "Second Album", lambda p, q: {"id": "R3"},
                                     release=release)
        self.assertEqual(used, "R3")
        self.assertEqual(calls, [("recording/R3", None)])

    def test_album_by_artist_id(self):
        rels = [{"id": "X", "title": "Third Album (Live)"}, {"id": "L1", "title": "Third Album"}]
        used, calls = self.run_fetch("album", "Third Album", "Band", None,
                                     lambda p, q: {"releases": rels} if p == "release" else {"id": "L1"})
        self.assertEqual(used, "L1")
        self.assertIn("arid:A1", calls[0][1])

    def test_other_title_is_never_taken(self):
        recs = [{"id": "R4", "score": 100, "title": "Track 2", "releases": []}]
        used, _ = self.run_fetch("track", "Track", "Band", None,
                                 lambda p, q: {"recordings": recs} if p == "recording" else {"id": "R4"})
        self.assertIsNone(used)


class Base(unittest.TestCase):
    ROWS = [(1000, "Artist A", "Greatest Hits", "Hero"), (990, "Artist A", "Greatest Hits", "Hero"),
            (980, "Artist A", "Awake", "Hero"), (970, "Artist A", "Greatest Hits", "Monster"),
            (960, "Artist A", "", "Awake and Alive"), (950, "Artist A", "", "Lucy")]

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foundfm-test-"))
        self.csv = self.tmp / "in.csv"
        self.setUp_csv()
        self._setup_paths()

    def setUp_csv(self):
        with open(self.csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["uts", "utc_time", "artist", "artist_mbid", "album", "album_mbid", "track", "track_mbid"])
            for ts, ar, al, tr in self.ROWS:
                w.writerow([ts, "x", ar, "", al, "", tr, ""])

    def _setup_paths(self):
        admin._dup_cache.clear()
        self.saved = (db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB, db.DZ_DB)
        db.DATA, db.DB_PATH, db.IDS_DB = self.tmp, self.tmp / "lib.db", self.tmp / "ids.db"
        db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB = (self.tmp / "spotify.db", self.tmp / "mb.db", self.tmp / "mb.db",
                                                          self.tmp / "ext.db")
        db.DZ_DB = self.tmp / "deezer.db"   # never the real Deezer answers
        mb.init_db()
        ext.init_db()
        admin._comp_cache.clear()
        admin._mb_idx_cache.clear()

    def tearDown(self):
        db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB, db.DZ_DB = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, ops=()):
        return db.build(self.csv, db.DB_PATH, list(ops))

    def ids(self, table):
        c = sqlite3.connect(db.DB_PATH)
        try:
            return {n: i for i, n in c.execute(f"SELECT id, name FROM {table}")}
        finally:
            c.close()

    def store_mb(self, kind, lid, data):
        c = sqlite3.connect(mb.MB_DB)
        mb.store(c, kind, lid, "mbid", data)
        c.close()


class Compilations(Base):
    def test_move_only_the_compilation_scrobbles(self):
        self.build()
        al = self.ids("albums")
        self.store_mb("album", al["Greatest Hits"], {"title": "Greatest Hits",
                                                       "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}})
        tr = self.ids("tracks")
        self.store_mb("track", tr["Monster"], {"title": "Monster", "releases": [
            {"title": "Greatest Hits", "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}},
            {"title": "Monster", "release-group": {"primary-type": "Single", "secondary-types": [], "first-release-date": "2009"}},
            {"title": "Awake", "release-group": {"title": "Awake", "primary-type": "Album", "secondary-types": [], "first-release-date": "2009-08-25"}}]})
        c = db.connect()
        q = admin.compilations(c, {})
        got = {i["track"]: (i["n"], i["suggestion"] and (i["suggestion"]["album"], i["suggestion"]["source"])) for i in q["items"]}
        self.assertEqual(got["Hero"], (2, ("Awake", "other scrobbles of this track")))
        self.assertEqual(got["Monster"], (1, ("Awake", "MusicBrainz: original release")))  # Album beats the Single
        ops = admin.to_ops(c, [{"type": "set_album", "tracks": [tr["Hero"]], "album_id": al["Awake"],
                                "from_album_id": al["Greatest Hits"]}])
        c.close()
        self.build([{"id": 1, "type": ops[0][0], "payload": ops[0][1]}])
        c = sqlite3.connect(db.DB_PATH)
        rows = c.execute("SELECT al.name, COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                         "LEFT JOIN albums al ON al.id = s.album_id WHERE t.name = 'Hero' GROUP BY al.name").fetchall()
        c.close()
        self.assertEqual(rows, [("Awake", 3)])

    def test_no_compilations_known(self):
        self.build()
        c = db.connect()
        self.assertEqual(admin.compilations(c, {})["total"], 0)
        c.close()


class Singles(Base):
    ROWS = [(1000, "Artist A", "One", "One"), (990, "Artist A", "Two", "Two"), (980, "Artist A", "Two", "B-side"),
            (970, "Artist A", "Title", "Title"), (960, "Artist B", "Lone", "Lone"), (950, "Artist B", "Known", "Old"),
            (940, "Artist A", "", "One")]
    ME = [{"name": "Artist", "artist": {"id": "me"}}]

    def rel(self, title, typ="Album", date="2020-01-01", secondary=(), by="me", status="Official"):
        return {"title": title, "date": date, "status": status, "artist-credit": [{"artist": {"id": by}}],
                "release-group": {"primary-type": typ, "secondary-types": list(secondary)}}

    def setUp(self):
        super().setUp()
        saved, edits.EDITS_DB = edits.EDITS_DB, self.tmp / "edits.db"
        self.addCleanup(setattr, edits, "EDITS_DB", saved)
        admin._rows_cache.clear()
        self.build()
        self.tr, self.al = self.ids("tracks"), self.ids("albums")

    def track(self, name, *releases):
        self.store_mb("track", self.tr[name], {"title": name, "artist-credit": self.ME, "releases": list(releases)})

    def groups(self, **q):
        admin._rows_cache.clear()
        c = db.connect()
        try:
            return {g["album"]: [m["track"] for m in g["members"]] for g in admin.singles(c, q)["items"]}
        finally:
            c.close()

    def test_two_singles_of_an_album_are_offered_and_only_their_scrobbles_move(self):
        self.track("One", self.rel("One", "Single"), self.rel("Big Album"), self.rel("Big Album (Deluxe Edition)", date="2021"))
        self.track("Two", self.rel("Two", "Single"), self.rel("Big Album"))
        self.assertEqual(self.groups(), {"Big Album": ["One", "Two"]})
        self.assertEqual((self.groups(q="two"), self.groups(q="zzz")), ({"Big Album": ["One", "Two"]}, {}))
        c = db.connect()
        ops = admin.to_ops(c, [{"type": "set_album", "tracks": [m["track_id"]], "album_name": g["album"], "from_album_id": m["album_id"]}
                               for g in admin.singles(c, {})["items"] for m in g["members"]])
        c.close()
        self.build([{"id": i, "type": t, "payload": p} for i, (t, p, _) in enumerate(ops, 1)])
        c = sqlite3.connect(db.DB_PATH)
        rows = c.execute("SELECT t.name, al.name FROM scrobbles s JOIN tracks t ON t.id = s.track_id JOIN artists ar "
                         "ON ar.id = s.artist_id LEFT JOIN albums al ON al.id = s.album_id WHERE ar.name = 'Artist A' "
                         "ORDER BY s.ts DESC").fetchall()
        c.close()
        self.assertEqual(rows, [("One", "Big Album"), ("Two", "Big Album"), ("B-side", "Two"), ("Title", "Title"), ("One", None)])

    def test_one_track_is_offered_only_for_an_album_of_the_library(self):
        self.track("Lone", self.rel("Lone", "Single"), self.rel("Elsewhere"))
        self.assertEqual(self.groups(), {})
        self.track("Lone", self.rel("Lone", "Single"), self.rel("Elsewhere"), self.rel("Known"))
        admin._rel_cache.clear()
        self.assertEqual(self.groups(), {"Known": ["Lone"]})

    def test_a_single_of_the_library_is_not_taken_for_the_album(self):
        self.track("One", self.rel("One", "Single"), self.rel("Two (Deluxe Edition)"))
        self.assertEqual(self.groups(), {"Two": ["One"]})
        self.store_mb("album", self.al["Two"], {"title": "Two", "release-group": {"primary-type": "Single"}})
        self.assertEqual(self.groups(), {})

    def test_samplers_live_albums_and_an_album_named_like_the_single_are_no_reason_to_move(self):
        bad = [self.rel("Sampler", by=admin.VARIOUS_ARTISTS), self.rel("Someone's", by="other"), self.rel("Tour", secondary=["Live"]),
               self.rel("Leak", status="Bootleg"), self.rel("Short", "EP")]
        self.track("One", self.rel("One", "Single"), *bad)
        self.track("Two", self.rel("Two", "Single"), *bad)
        self.track("Title", self.rel("Title", "Single"), self.rel("Title"), self.rel("Box"))
        self.track("B-side", self.rel("Two", "Single"), self.rel("Box"))
        self.assertEqual(self.groups(), {})

    def test_a_rejected_album_gives_way_to_the_next(self):
        for name in ("One", "Two"):
            self.track(name, self.rel(name, "Single"), self.rel("First", date="2019"), self.rel("Later", date="2022"))
        self.assertEqual(self.groups(), {"First": ["One", "Two"]})
        gkey = f"{self.ids('artists')['Artist A']}:{mb.album_key('First')}"
        edits.dismiss("single", gkey)
        self.assertEqual(self.groups(), {"Later": ["One", "Two"]})
        edits.dismiss("single", gkey, back=True)
        self.assertEqual(self.groups(), {"First": ["One", "Two"]})


class MbMissing(Base):
    def test_every_kind_lists(self):
        self.build()
        ids = {"artist": self.ids("artists")["Artist A"], "album": self.ids("albums")["Awake"],
               "track": self.ids("tracks")["Hero"]}
        for kind, lid in ids.items():
            self.store_mb(kind, lid, None)
        c = db.connect()
        try:
            for kind, lid in ids.items():
                d = admin.mb_missing(c, {"kind": kind})
                self.assertEqual([i["id"] for i in d["items"]], [lid], kind)
        finally:
            c.close()


class SameMbid(Base):
    def test_artists_sharing_a_musicbrainz_id_are_grouped(self):
        self.ROWS = self.ROWS + [(940, "Old Band Name", "", "Track"), (930, "Band", "", "Track")]
        self.setUp_csv()
        self.build()
        ar = self.ids("artists")
        self.store_mb("artist", ar["Old Band Name"], {"name": "Band"})
        c = sqlite3.connect(mb.MB_DB)
        c.execute("UPDATE mb_raw SET mbid = 'A1' WHERE local_id = ?", (ar["Old Band Name"],))
        c.commit()
        c.close()
        self.store_mb("artist", ar["Band"], {"name": "Band"})
        c = sqlite3.connect(mb.MB_DB)
        c.execute("UPDATE mb_raw SET mbid = 'A1' WHERE kind = 'artist' AND local_id = ?", (ar["Band"],))
        c.commit()
        c.close()
        c = db.connect()
        groups = admin._compute_duplicates(c, "artist")
        c.close()
        g = [g for g in groups if g["why"] == "same MusicBrainz entry"]
        self.assertEqual(len(g), 1)
        self.assertEqual({m["name"] for m in g[0]["members"]}, {"Old Band Name", "Band"})


class ExternalVotes(Base):
    def put_hit(self, tid, source, album):
        c = sqlite3.connect(ext.EXT_DB)
        c.execute("INSERT INTO hits VALUES (?,?,?,?,?,?,?,?)", (tid, source, "ok", album, "t", "a", "{}", 0))
        c.commit()
        c.close()

    def test_two_sources_agree_is_strong_one_is_not(self):
        self.build()
        tr = self.ids("tracks")
        self.put_hit(tr["Awake and Alive"], "deezer", "Awake (Deluxe Edition)")
        self.put_hit(tr["Awake and Alive"], "itunes", "Awake")
        self.put_hit(tr["Lucy"], "itunes", "Awake")
        c = db.connect()
        rows = {r["track"]: r["suggestion"] for r in admin._suggestion_rows(c)}
        self.assertEqual(rows["Awake and Alive"]["source"], "Deezer + iTunes")
        self.assertTrue(rows["Awake and Alive"]["strong"])
        self.assertEqual(rows["Awake and Alive"]["album"], "Awake")      # filed under the album the library has
        self.assertIsNotNone(rows["Awake and Alive"]["album_id"])
        self.assertFalse(rows["Lucy"]["strong"])
        op = admin._suggestions_op(c)
        c.close()
        self.assertEqual([it["t"] for it in op[1]["items"]], ["awake and alive"])  # the lone iTunes hit is left out

    def test_placeholder_album_names_are_not_suggested(self):
        self.ROWS = self.ROWS + [(940, "Band", "Other", "Song"), (930, "Band", "", "Song"),
                                 (920, "Band", "Other Side", "Tune"), (910, "Band", "", "Tune")]
        self.setUp_csv()
        self.build()

        def suggested():
            c = db.connect()
            try:
                return {r["track"]: r["suggestion"] and r["suggestion"]["album"] for r in admin._suggestion_rows(c)}
            finally:
                c.close()
        self.assertEqual((suggested()["Song"], suggested()["Tune"]), (None, "Other Side"))
        self.store_mb("album", self.ids("albums")["Other"], {"title": "Other"})   # a real album of that name
        self.assertEqual(suggested()["Song"], "Other")

    def test_deezer_and_itunes_parsing(self):
        dz = {"data": [{"title": "Hero (Remastered)", "artist": {"name": "Artist A"}, "album": {"title": "Awake", "id": 1}},
                       {"title": "Hero", "artist": {"name": "Artist A"}, "album": {"title": "Awake", "id": 2}, "isrc": "X"}]}
        it = {"results": [{"artistName": "Artist A", "trackName": "Hero", "collectionName": "Now 30", "collectionArtistName": "Various Artists"},
                          {"artistName": "Artist A", "trackName": "Hero", "collectionName": "Awake"}]}
        with mock.patch.object(ext, "_get", lambda source, url: dz if source == "deezer" else it):
            self.assertEqual(ext.deezer("Artist A", "Hero")["album"], "Awake")
            self.assertEqual(ext.itunes("Artist A", "Hero")["album"], "Awake")
            self.assertIsNone(ext.deezer("Other", "Hero"))


class RefreshQueue(Base):
    def test_mb_refresh_goes_first_and_overwrites(self):
        self.build()
        tr, al = self.ids("tracks"), self.ids("albums")
        self.store_mb("track", tr["Hero"], {"title": "old", "releases": []})
        seen, refreshed = [], []

        def fake_fetch(kind, name, artist, mbid, album=None):
            seen.append((kind, name, album))
            return "new", {"title": name, "releases": [{"title": album or ""}]}
        mb.AFTER_REFRESH.append(lambda k, i: refreshed.append((k, i)))
        try:
            with mock.patch.object(mb, "fetch", fake_fetch):
                self.assertEqual(mb.request("track", tr["Hero"]), 1)
                self.assertEqual(mb.request("album", al["Awake"]), 2)
                self.assertEqual(mb.request("track", tr["Hero"]), 1)   # no duplicates
                self.assertEqual(mb.queued("album", al["Awake"]), 2)
                out = sqlite3.connect(mb.MB_DB)
                mb._drain(out, set())
                out.close()
        finally:
            mb.AFTER_REFRESH.pop()
        # the track's album = the one it has most scrobbles with (2x Greatest Hits vs 1x Awake)
        self.assertEqual(seen, [("track", "Hero", "Greatest Hits"), ("album", "Awake", None)])
        self.assertEqual(refreshed, [("track", tr["Hero"]), ("album", al["Awake"])])
        self.assertIsNone(mb.queued("track", tr["Hero"]))
        self.assertEqual(mb.entry("track", tr["Hero"])["mbid"], "new")
        self.assertEqual(mb.entry("artist", 999)["status"], "missing")

    def test_refresh_finding_nothing_keeps_the_old_answer(self):
        self.build()
        tid = self.ids("tracks")["Hero"]
        self.store_mb("track", tid, {"title": "Hero", "releases": []})
        with mock.patch.object(mb, "fetch", lambda *a, **k: (None, None)):
            mb.request("track", tid)
            out = sqlite3.connect(mb.MB_DB)
            mb._drain(out, set())
            out.close()
        self.assertEqual(mb.entry("track", tid)["status"], "ok")

    def test_manual_refresh_goes_before_bulk(self):
        self.build()
        tr = self.ids("tracks")
        seen = []
        with mock.patch.object(mb, "fetch", lambda kind, name, *a, **k: seen.append(name) or (None, None)):
            mb.request("track", tr["Hero"], bulk=True)
            mb.request("track", tr["Monster"], bulk=True)
            self.assertEqual(mb.request("track", tr["Lucy"]), 1)
            self.assertEqual(mb.queued("track", tr["Monster"]), 3)
            out = sqlite3.connect(mb.MB_DB)
            mb._drain(out, set())
            out.close()
        self.assertEqual(seen, ["Lucy", "Hero", "Monster"])
        self.assertEqual(mb.album_key("Hue EP"), mb.album_key("Hue"))

    def test_ext_refresh_asks_both_sources_again(self):
        self.build()
        tid = self.ids("tracks")["Lucy"]
        asked = []
        fakes = {"deezer": lambda a, t: asked.append("deezer") or {"album": "Awake", "title": t, "artist": a, "data": {}},
                 "itunes": lambda a, t: asked.append("itunes") or None}
        with mock.patch.dict(ext.LOOKUPS, fakes):
            ext.request(tid)
            c = sqlite3.connect(ext.EXT_DB)
            ext._drain(c, set())
            c.close()
        self.assertEqual(asked, ["deezer", "itunes"])
        e = ext.entry(tid)
        self.assertEqual((e["deezer"]["status"], e["deezer"]["album"], e["itunes"]["status"]), ("ok", "Awake", "none"))
        self.assertIsNone(ext.queued(tid))


if __name__ == "__main__":
    unittest.main()
