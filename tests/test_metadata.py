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
        self.assertEqual(mb.album_key("First Album (Bonus Edition)"), mb.album_key("First Album"))
        self.assertEqual(mb.album_key("Tune - Single"), "tune")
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
        recs = [{"id": "R2", "score": 100, "title": "Fast Song", "releases": [{"title": "Debut"}]}]
        used, _ = self.run_fetch("track", "Fast Song (feat. Guest Two)", "Lead", None,
                                 lambda p, q: {"recordings": recs} if p == "recording" else {"id": "R2"})
        self.assertEqual(used, "R2")

    def test_guest_in_title_picks_that_version(self):
        one = {"id": "B", "score": 100, "title": "Fast Song", "releases": [{"title": "Fast Song"}],
                 "artist-credit": [{"name": "Lead"}, {"name": "Guest One"}]}
        two = {"id": "T", "score": 100, "title": "Fast Song", "releases": [{"title": "Fast Song"}],
                 "artist-credit": [{"name": "Lead"}, {"name": "Guest Two"}]}
        self.assertEqual(mb.pick_recording([one, two], "Fast Song (feat. Guest Two)",
                                           "Fast Song (feat. Guest Two) - Single"), "T")

    def test_namesake_artists_resolved_by_top_track(self):
        a = {"id": "E-other", "name": "Namesake", "sort-name": "Namesake"}
        b = {"id": "E-band", "name": "Namesake", "sort-name": "Namesake"}

        def answers(p, q):
            if p == "artist":
                return {"artists": [a, b]}
            if p == "recording":
                return {"recordings": [{"title": "Known Hit"}]} if "E-band" in q["query"] else {"recordings": []}
            return {"id": "E-band"}
        with mock.patch.object(mb, "_top_tracks", lambda artist, n: ["Known Hit"]):
            used, _ = self.run_fetch("artist", "Namesake", "", None, answers)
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
    ROWS = [(1000, "Artist A", "Greatest Hits", "Short Song"), (990, "Artist A", "Greatest Hits", "Short Song"),
            (980, "Artist A", "Second Album", "Short Song"), (970, "Artist A", "Greatest Hits", "Loud Song"),
            (960, "Artist A", "", "Long Song"), (950, "Artist A", "", "Slow Song")]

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
        self.saved = (db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB)
        db.DATA, db.DB_PATH, db.IDS_DB = self.tmp, self.tmp / "lib.db", self.tmp / "ids.db"
        db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB = (self.tmp / "spotify.db", self.tmp / "mb.db", self.tmp / "mb.db",
                                                          self.tmp / "ext.db")
        mb.init_db()
        ext.init_db()
        admin._comp_cache.clear()
        admin._mb_idx_cache.clear()

    def tearDown(self):
        db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB, db.MB_DB, mb.MB_DB, ext.EXT_DB = self.saved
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
        self.store_mb("track", tr["Loud Song"], {"title": "Loud Song", "releases": [
            {"title": "Greatest Hits", "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}},
            {"title": "Loud Song", "release-group": {"primary-type": "Single", "secondary-types": [], "first-release-date": "2009"}},
            {"title": "Second Album", "release-group": {"title": "Second Album", "primary-type": "Album", "secondary-types": [], "first-release-date": "2009-01-02"}}]})
        c = db.connect()
        q = admin.compilations(c, {})
        got = {i["track"]: (i["n"], i["suggestion"] and (i["suggestion"]["album"], i["suggestion"]["source"])) for i in q["items"]}
        self.assertEqual(got["Short Song"], (2, ("Second Album", "other scrobbles of this track")))
        self.assertEqual(got["Loud Song"], (1, ("Second Album", "MusicBrainz: original release")))  # Album beats the Single
        ops = admin.to_ops(c, [{"type": "set_album", "tracks": [tr["Short Song"]], "album_id": al["Second Album"],
                                "from_album_id": al["Greatest Hits"]}])
        c.close()
        self.build([{"id": 1, "type": ops[0][0], "payload": ops[0][1]}])
        c = sqlite3.connect(db.DB_PATH)
        rows = c.execute("SELECT al.name, COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                         "LEFT JOIN albums al ON al.id = s.album_id WHERE t.name = 'Short Song' GROUP BY al.name").fetchall()
        c.close()
        self.assertEqual(rows, [("Second Album", 3)])

    def test_no_compilations_known(self):
        self.build()
        c = db.connect()
        self.assertEqual(admin.compilations(c, {})["total"], 0)
        c.close()


class MbMissing(Base):
    def test_every_kind_lists(self):
        self.build()
        ids = {"artist": self.ids("artists")["Artist A"], "album": self.ids("albums")["Second Album"],
               "track": self.ids("tracks")["Short Song"]}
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
        self.put_hit(tr["Long Song"], "deezer", "Second Album (Deluxe Edition)")
        self.put_hit(tr["Long Song"], "itunes", "Second Album")
        self.put_hit(tr["Slow Song"], "itunes", "Second Album")
        c = db.connect()
        rows = {r["track"]: r["suggestion"] for r in admin._suggestion_rows(c)}
        self.assertEqual(rows["Long Song"]["source"], "Deezer + iTunes")
        self.assertTrue(rows["Long Song"]["strong"])
        self.assertEqual(rows["Long Song"]["album"], "Second Album")      # filed under the album the library has
        self.assertIsNotNone(rows["Long Song"]["album_id"])
        self.assertFalse(rows["Slow Song"]["strong"])
        op = admin._suggestions_op(c)
        c.close()
        self.assertEqual([it["t"] for it in op[1]["items"]], ["long song"])  # the lone iTunes hit is left out

    def test_placeholder_album_names_are_not_suggested(self):
        self.ROWS = self.ROWS + [(940, "Band", "Other", "Song"), (930, "Band", "", "Song"),
                                 (920, "Band", "Other Songs", "Tune"), (910, "Band", "", "Tune")]
        self.setUp_csv()
        self.build()

        def suggested():
            c = db.connect()
            try:
                return {r["track"]: r["suggestion"] and r["suggestion"]["album"] for r in admin._suggestion_rows(c)}
            finally:
                c.close()
        self.assertEqual((suggested()["Song"], suggested()["Tune"]), (None, "Other Songs"))
        self.store_mb("album", self.ids("albums")["Other"], {"title": "Other"})   # a real album of that name
        self.assertEqual(suggested()["Song"], "Other")

    def test_deezer_and_itunes_parsing(self):
        dz = {"data": [{"title": "Short Song (Remastered)", "artist": {"name": "Artist A"}, "album": {"title": "Second Album", "id": 1}},
                       {"title": "Short Song", "artist": {"name": "Artist A"}, "album": {"title": "Second Album", "id": 2}, "isrc": "X"}]}
        it = {"results": [{"artistName": "Artist A", "trackName": "Short Song", "collectionName": "Now 30", "collectionArtistName": "Various Artists"},
                          {"artistName": "Artist A", "trackName": "Short Song", "collectionName": "Second Album"}]}
        with mock.patch.object(ext, "_get", lambda source, url: dz if source == "deezer" else it):
            self.assertEqual(ext.deezer("Artist A", "Short Song")["album"], "Second Album")
            self.assertEqual(ext.itunes("Artist A", "Short Song")["album"], "Second Album")
            self.assertIsNone(ext.deezer("Other", "Short Song"))


class RefreshQueue(Base):
    def test_mb_refresh_goes_first_and_overwrites(self):
        self.build()
        tr, al = self.ids("tracks"), self.ids("albums")
        self.store_mb("track", tr["Short Song"], {"title": "old", "releases": []})
        seen, refreshed = [], []

        def fake_fetch(kind, name, artist, mbid, album=None):
            seen.append((kind, name, album))
            return "new", {"title": name, "releases": [{"title": album or ""}]}
        mb.AFTER_REFRESH.append(lambda k, i: refreshed.append((k, i)))
        try:
            with mock.patch.object(mb, "fetch", fake_fetch):
                self.assertEqual(mb.request("track", tr["Short Song"]), 1)
                self.assertEqual(mb.request("album", al["Second Album"]), 2)
                self.assertEqual(mb.request("track", tr["Short Song"]), 1)   # no duplicates
                self.assertEqual(mb.queued("album", al["Second Album"]), 2)
                out = sqlite3.connect(mb.MB_DB)
                mb._drain(out, set())
                out.close()
        finally:
            mb.AFTER_REFRESH.pop()
        # the track's album = the one it has most scrobbles with (2x Greatest Hits vs 1x Second Album)
        self.assertEqual(seen, [("track", "Short Song", "Greatest Hits"), ("album", "Second Album", None)])
        self.assertEqual(refreshed, [("track", tr["Short Song"]), ("album", al["Second Album"])])
        self.assertIsNone(mb.queued("track", tr["Short Song"]))
        self.assertEqual(mb.entry("track", tr["Short Song"])["mbid"], "new")
        self.assertEqual(mb.entry("artist", 999)["status"], "missing")

    def test_refresh_finding_nothing_keeps_the_old_answer(self):
        self.build()
        tid = self.ids("tracks")["Short Song"]
        self.store_mb("track", tid, {"title": "Short Song", "releases": []})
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
            mb.request("track", tr["Short Song"], bulk=True)
            mb.request("track", tr["Loud Song"], bulk=True)
            self.assertEqual(mb.request("track", tr["Slow Song"]), 1)
            self.assertEqual(mb.queued("track", tr["Loud Song"]), 3)
            out = sqlite3.connect(mb.MB_DB)
            mb._drain(out, set())
            out.close()
        self.assertEqual(seen, ["Slow Song", "Short Song", "Loud Song"])
        self.assertEqual(mb.album_key("Disc EP"), mb.album_key("Disc"))

    def test_ext_refresh_asks_both_sources_again(self):
        self.build()
        tid = self.ids("tracks")["Slow Song"]
        asked = []
        fakes = {"deezer": lambda a, t: asked.append("deezer") or {"album": "Second Album", "title": t, "artist": a, "data": {}},
                 "itunes": lambda a, t: asked.append("itunes") or None}
        with mock.patch.dict(ext.LOOKUPS, fakes):
            ext.request(tid)
            c = sqlite3.connect(ext.EXT_DB)
            ext._drain(c, set())
            c.close()
        self.assertEqual(asked, ["deezer", "itunes"])
        e = ext.entry(tid)
        self.assertEqual((e["deezer"]["status"], e["deezer"]["album"], e["itunes"]["status"]), ("ok", "Second Album", "none"))
        self.assertIsNone(ext.queued(tid))


if __name__ == "__main__":
    unittest.main()
