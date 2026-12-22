"""Edit-log tests: operations replayed over a tiny CSV, ids stable, undo = replay without the op.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import csv
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import db  # noqa: E402
import activity  # noqa: E402
import edits  # noqa: E402

HEADER = ["uts", "utc_time", "artist", "artist_mbid", "album", "album_mbid", "track", "track_mbid"]
ROWS = [  # newest first, like the real export
    (1000, "Linkin Park", "Meteora", "Numb", ""),
    (990, "Linkin Park", "", "Numb", ""),             # same track, album missing
    (980, "LinkinPark", "Meteora", "Faint", ""),      # artist spelled without the space
    (970, "Linkin Park", "Meteora", "Faint ", ""),
    (960, "Linkin Park", "Meteora", "Faint (Live)", ""),
    (950, "Skillet", "", "Monster", ""),
    (940, "Skillet", "Awake", "Hero", "abc-mbid"),
]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foundfm-test-"))
        self.csv = self.tmp / "in.csv"
        with open(self.csv, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            for ts, ar, al, tr, mbid in ROWS:
                w.writerow([ts, "x", ar, "", al, "", tr, mbid])
        self.saved = (db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB)
        db.DATA, db.DB_PATH, db.IDS_DB = self.tmp, self.tmp / "lib.db", self.tmp / "ids.db"
        db.SPOTIFY_DB = self.tmp / "spotify.db"  # never the real Spotify plays

    def tearDown(self):
        db.DATA, db.DB_PATH, db.IDS_DB, db.SPOTIFY_DB = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def build(self, ops=None):
        return db.build(self.csv, db.DB_PATH, ops or [])

    def q(self, sql, *a):
        c = sqlite3.connect(db.DB_PATH)
        try:
            return c.execute(sql, a).fetchall()
        finally:
            c.close()

    def op(self, i, typ, **payload):
        return {"id": i, "type": typ, "payload": payload}


class TestBuild(Base):
    def test_plain_build_counts(self):
        r = self.build()
        self.assertEqual(r["scrobbles"], 7)
        self.assertEqual(r["artists"], 3)   # Linkin Park, LinkinPark, Skillet
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles WHERE album_id IS NULL")[0][0], 2)

    def test_merge_artist_moves_tracks_and_albums(self):
        r = self.build([self.op(1, "merge_artist", **{"from": "linkinpark", "into": "linkin park"})])
        self.assertEqual(r["op_status"][1], "applied")
        self.assertEqual(r["artists"], 2)
        # "Faint" of both spellings is now one track with two scrobbles
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks WHERE key = 'faint'")[0][0], 1)
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                                "WHERE t.key = 'faint'")[0][0], 2)
        self.assertEqual(self.q("SELECT COUNT(*) FROM albums WHERE key = 'meteora'")[0][0], 1)

    def test_merge_track_and_album(self):
        r = self.build([self.op(1, "merge_track", a="linkin park", **{"from": "faint (live)", "into": "faint"})])
        self.assertEqual(r["op_status"][1], "applied")
        self.assertEqual(r["tracks"], 5)  # 6 tracks, "Faint (Live)" merged into "Faint"
        r2 = self.build([self.op(2, "merge_album", a="skillet", **{"from": "awake", "into": "awake"})])
        self.assertTrue(r2["op_status"][2].startswith("skipped"))

    def test_merged_track_fills_missing_album(self):
        for n, (f, i) in enumerate([("monster", "hero"), ("hero", "monster")], 1):
            self.build([self.op(n, "merge_track", a="skillet", **{"from": f, "into": i})])
            self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles s JOIN albums a ON a.id = s.album_id "
                                    "WHERE a.key = 'awake'")[0][0], 2)

    def test_set_album_scope_missing_only_fills_gaps(self):
        r = self.build([self.op(1, "set_album", scope="missing",
                                items=[{"a": "linkin park", "t": "numb", "al": "meteora"}])])
        self.assertEqual(r["op_status"][1], "applied")
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles WHERE album_id IS NULL")[0][0], 1)  # only Monster left

    def test_set_album_creates_new_album(self):
        self.build([self.op(1, "set_album", scope="missing",
                            items=[{"a": "skillet", "t": "monster", "al": "awake", "al_name": "Awake"}])])
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles s JOIN albums a ON a.id = s.album_id "
                                "WHERE a.key = 'awake'")[0][0], 2)
        r = self.build([self.op(2, "set_album", scope="missing",
                                items=[{"a": "skillet", "t": "monster", "al": "comatose", "al_name": "Comatose"}])])
        self.assertEqual(self.q("SELECT name FROM albums WHERE key = 'comatose'")[0][0], "Comatose")
        self.assertEqual(r["op_status"][2], "applied")

    def test_rename_keeps_key_changes_name(self):
        self.build([self.op(1, "rename", kind="artist", a="linkinpark", name="Linkin Park!")])
        self.assertEqual(self.q("SELECT name FROM artists WHERE key = 'linkinpark'")[0][0], "Linkin Park!")

    def test_hide_single_scrobble_and_whole_track(self):
        self.build([self.op(1, "hide", a="skillet", t="hero", ts=940)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks WHERE key = 'hero'")[0][0], 0)  # pruned, no scrobbles left
        r = self.build([self.op(2, "hide", a="linkin park", t="numb", ts=None)])
        self.assertEqual(r["scrobbles"], 7 - 2)

    def test_stale_op_is_skipped_not_fatal(self):
        r = self.build([self.op(1, "merge_artist", **{"from": "nobody", "into": "skillet"}),
                        self.op(2, "no_such_op")])
        self.assertTrue(r["op_status"][1].startswith("skipped"))
        self.assertTrue(r["op_status"][2].startswith("skipped"))
        self.assertEqual(r["scrobbles"], 7)


class TestStableIds(Base):
    def test_lookup_window_shows_the_current_name_and_the_last_answers(self):
        self.addCleanup(activity._recent.clear)
        self.addCleanup(activity.idle, "w")
        activity._recent.clear()
        activity.begin("w", "track", 1, "Song", "Band", source="itunes")
        self.assertEqual(activity.now("w"), {"source": "itunes", "kind": "track", "id": 1, "name": "Song", "artist": "Band"})
        activity.end("w", None)
        activity.end("w", True)      # nothing is being asked: not an answer
        self.assertIsNone(activity.now("w"))
        self.assertEqual([(r["name"], r["found"]) for r in activity.recent()], [("Song", False)])

    def test_batch_shares_one_time_and_is_undone_together(self):
        saved, edits.EDITS_DB = edits.EDITS_DB, self.tmp / "edits.db"
        try:
            ids = edits.add([("rename", {}, "one"), ("rename", {}, "two"), ("rename", {}, "three")])
            self.assertEqual(len({o["ts"] for o in edits.history()}), 1)
            self.assertEqual(edits.set_undone(ids[:2], True), 2)
            self.assertEqual([o["undone"] for o in edits.history()], [False, True, True])
            edits.dismiss("artist", "1,2")
            self.assertEqual(edits.dismissed("artist"), {"1,2"})
            edits.dismiss("artist", "1,2", back=True)
            self.assertEqual(edits.dismissed("artist"), set())
        finally:
            edits.EDITS_DB = saved

    def test_ids_survive_merge_and_undo(self):
        self.build()
        before = dict(self.q("SELECT key, id FROM artists"))
        self.build([self.op(1, "merge_artist", **{"from": "linkinpark", "into": "linkin park"})])
        merged = dict(self.q("SELECT key, id FROM artists"))
        self.assertEqual(merged["linkin park"], before["linkin park"])
        self.assertEqual(merged["skillet"], before["skillet"])
        self.assertNotIn("linkinpark", merged)
        self.build([])  # undo = replay without the op
        after = dict(self.q("SELECT key, id FROM artists"))
        self.assertEqual(after, before)           # the removed artist came back with its OLD id

    def test_new_ids_never_collide_with_old(self):
        self.build()
        old = {r[0] for r in self.q("SELECT id FROM albums")}
        self.build([self.op(1, "set_album", scope="missing",
                            items=[{"a": "skillet", "t": "monster", "al": "brand new", "al_name": "Brand New"}])])
        new_id = self.q("SELECT id FROM albums WHERE key = 'brand new'")[0][0]
        self.assertNotIn(new_id, old)

    def test_mbid_survives_merge(self):
        self.build([self.op(1, "merge_track", a="skillet", **{"from": "hero", "into": "monster"})])
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'monster'")[0][0], "abc-mbid")


if __name__ == "__main__":
    unittest.main()
