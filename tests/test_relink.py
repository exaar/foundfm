"""Replace from MusicBrainz: the relink operations, the link parser, the one-off lookup queue and the preview.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import admin  # noqa: E402
import db  # noqa: E402
import deezer  # noqa: E402
import mb  # noqa: E402
import server  # noqa: E402
from test_ops import Base  # noqa: E402

A1 = "11111111-1111-4111-8111-111111111111"
T1 = "22222222-2222-4222-8222-222222222222"
R1 = "33333333-3333-4333-8333-333333333333"
R2 = "44444444-4444-4444-8444-444444444444"


def to_track(album=True):
    return {"artist": {"name": "Band", "mbid": A1}, "track": {"name": "Song", "mbid": T1},
            "album": {"name": "Disc", "mbid": R1} if album else None}


class TestRelinkOps(Base):
    def test_track_moves_to_a_new_artist_with_everything_from_musicbrainz(self):
        self.build([self.op(1, "relink_track", a="skillet", t="monster", to=to_track())])
        row = self.q("SELECT ar.name, ar.mbid, t.name, t.mbid, al.name, al.mbid FROM scrobbles s "
                     "JOIN artists ar ON ar.id = s.artist_id JOIN tracks t ON t.id = s.track_id "
                     "JOIN albums al ON al.id = s.album_id WHERE ar.key = 'band'")
        self.assertEqual(row, [("Band", A1, "Song", T1, "Disc", R1)])
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks WHERE key = 'monster'")[0][0], 0)
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles")[0][0], 7)   # nothing lost
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks WHERE artist_id = (SELECT id FROM artists WHERE key = 'skillet')")[0][0], 1)

    def test_old_album_is_dropped_when_no_album_is_chosen(self):
        self.build([self.op(1, "relink_track", a="linkin park", t="numb", to=to_track(album=False))])
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles WHERE album_id IS NOT NULL AND artist_id = "
                                "(SELECT id FROM artists WHERE key = 'band')")[0][0], 0)
        self.assertEqual(self.q("SELECT COUNT(*) FROM albums WHERE key = 'meteora' AND artist_id = "
                                "(SELECT id FROM artists WHERE key = 'band')")[0][0], 0)

    def test_track_merges_into_existing_artist_and_track(self):
        to = {"artist": {"name": "Linkin Park", "mbid": A1}, "track": {"name": "Faint", "mbid": T1},
              "album": {"name": "Meteora", "mbid": R1}}
        self.build([self.op(1, "relink_track", a="linkin park", t="faint (live)", to=to)])
        who = "(SELECT id FROM artists WHERE key = 'linkin park')"
        self.assertEqual(self.q(f"SELECT COUNT(*) FROM tracks WHERE key LIKE 'faint%' AND artist_id = {who}")[0][0], 1)
        n = self.q(f"SELECT COUNT(*) FROM scrobbles s JOIN tracks t ON t.id = s.track_id WHERE t.key = 'faint' AND s.artist_id = {who}")[0][0]
        self.assertEqual(n, 2)  # the plain one and the live one
        self.assertEqual(self.q("SELECT mbid FROM tracks WHERE key = 'faint' AND artist_id = " + who)[0][0], T1)
        self.assertEqual(self.q("SELECT mbid FROM artists WHERE key = 'linkin park'")[0][0], A1)

    def test_stable_ids_and_undo(self):
        self.build()
        before = dict(self.q("SELECT key, id FROM artists"))
        self.build([self.op(1, "relink_track", a="skillet", t="monster", to=to_track())])
        self.build([])
        self.assertEqual(dict(self.q("SELECT key, id FROM artists")), before)

    def test_stale_relink_is_skipped(self):
        r = self.build([self.op(1, "relink_track", a="nobody", t="nothing", to=to_track())])
        self.assertTrue(r["op_status"][1].startswith("skipped"))

    def test_artist_renamed_by_musicbrainz_page(self):
        self.build([self.op(1, "relink_artist", a="linkinpark", to={"name": "Linkin Park", "mbid": A1})])
        self.assertEqual(self.q("SELECT COUNT(*) FROM artists WHERE key IN ('linkinpark', 'linkin park')")[0][0], 1)
        self.assertEqual(self.q("SELECT name, mbid FROM artists WHERE key = 'linkin park'")[0], ("Linkin Park", A1))

    def test_artist_with_a_new_name_keeps_all_tracks(self):
        self.build([self.op(1, "relink_artist", a="skillet", to={"name": "Skillet Band", "mbid": A1})])
        self.assertEqual(self.q("SELECT name, mbid FROM artists WHERE key = 'skillet band'")[0], ("Skillet Band", A1))
        self.assertEqual(self.q("SELECT COUNT(*) FROM tracks t JOIN artists a ON a.id = t.artist_id WHERE a.key = 'skillet band'")[0][0], 2)
        self.assertEqual(self.q("SELECT COUNT(*) FROM artists WHERE key = 'skillet'")[0][0], 0)

    def test_album_same_artist_gets_name_and_mbid(self):
        self.build([self.op(1, "relink_album", a="skillet", k="awake", to={"name": "Awake!", "mbid": R1}, artist=None)])
        self.assertEqual(self.q("SELECT name, mbid FROM albums WHERE key = 'awake!'")[0], ("Awake!", R1))
        self.assertEqual(self.q("SELECT COUNT(*) FROM albums WHERE key = 'awake'")[0][0], 0)

    def test_album_moves_to_another_artist_with_its_tracks(self):
        self.build([self.op(1, "relink_album", a="skillet", k="awake", to={"name": "Disc", "mbid": R1},
                            artist={"name": "Band", "mbid": A1})])
        self.assertEqual(self.q("SELECT t.name, ar.name, al.name FROM scrobbles s JOIN tracks t ON t.id = s.track_id "
                                "JOIN artists ar ON ar.id = s.artist_id JOIN albums al ON al.id = s.album_id "
                                "WHERE ar.key = 'band'"), [("Hero", "Band", "Disc")])
        self.assertEqual(self.q("SELECT COUNT(*) FROM scrobbles")[0][0], 7)


class TestLinkParsing(unittest.TestCase):
    def test_pages_and_bare_mbid(self):
        self.assertEqual(mb.parse_url(f"https://musicbrainz.org/recording/{T1}"), ("recording", T1))
        self.assertEqual(mb.parse_url(f"  https://beta.musicbrainz.org/release-group/{R1}/details "), ("release-group", R1))
        self.assertEqual(mb.parse_url(f"https://musicbrainz.org/release/{R1.upper()}"), ("release", R1))
        self.assertEqual(mb.parse_url(A1), (None, A1))
        for bad in ("", "https://example.com/recording/" + T1, "https://musicbrainz.org/recording/not-an-id"):
            with self.assertRaises(ValueError):
                mb.parse_url(bad)


class TestLookupQueue(unittest.TestCase):
    def setUp(self):
        self.real = mb._get
        self.calls = []
        mb.ADHOC.clear()
        mb._adhoc.clear()

    def tearDown(self):
        mb._get = self.real
        mb.ADHOC.clear()

    def test_answer_arrives_through_the_one_door(self):
        def fake(path, params):
            self.calls.append((path, params["inc"]))
            return {"id": T1, "title": "Song"}
        mb._get = fake
        key = mb.lookup("recording", T1)
        self.assertEqual(mb.adhoc(key)["status"], "pending")
        self.assertEqual(mb.lookup("recording", T1), key)   # asking twice queues once
        mb._serve_adhoc()
        self.assertEqual(mb.adhoc(key)["status"], "ok")
        self.assertEqual(mb.adhoc(key)["data"]["title"], "Song")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][0], f"recording/{T1}")
        mb.lookup("recording", T1)                          # a fresh answer is reused
        self.assertFalse(mb._adhoc)

    def test_a_release_group_brings_its_release_along(self):
        group = {"id": R2, "title": "Disc", "releases": [{"id": R1, "date": "2008", "status": "Official"}]}
        mb._get = lambda path, params: group if path.startswith("release-group") else {"id": R1, "title": "Disc"}
        key = mb.lookup("release-group", R2)
        mb._serve_adhoc()
        answers = admin.relink_answers([{"type": "relink", "kind": "album", "key": key}, {"type": "hide"}])
        self.assertEqual(answers, {("album", R1): {"id": R1, "title": "Disc"}})

    def test_not_found_and_errors(self):
        mb._get = lambda path, params: None
        key = mb.lookup("artist", A1)
        mb._serve_adhoc()
        self.assertEqual(mb.adhoc(key)["status"], "none")

        def boom(path, params):
            raise OSError("down")
        mb._get = boom
        key = mb.lookup("release", R1)
        mb._serve_adhoc()
        self.assertEqual(mb.adhoc(key)["status"], "error")
        self.assertIn("down", mb.adhoc(key)["error"])


REC = {
    "id": T1, "title": "Song", "length": 1000,
    "artist-credit": [{"name": "B.", "joinphrase": " feat. ", "artist": {"id": A1, "name": "Band"}},
                      {"name": "Guest", "joinphrase": "", "artist": {"id": "x", "name": "Guest"}}],
    "releases": [
        {"id": R2, "title": "Hits", "date": "2010-01-01", "status": "Official",
         "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}},
        {"id": "r3", "title": "Disc (Deluxe)", "date": "2009-05-05", "status": "Official",
         "release-group": {"primary-type": "Album", "secondary-types": []}},
        {"id": R1, "title": "Disc", "date": "2008-04-04", "status": "Official",
         "release-group": {"primary-type": "Album", "secondary-types": []}},
        {"id": "r4", "title": "Disc", "date": "2008-04-04", "status": "Official",
         "release-group": {"primary-type": "Album", "secondary-types": []}},
    ],
}


class TestPreviewAndOp(Base):
    def setUp(self):
        super().setUp()
        self.build()
        self.c = sqlite3.connect(db.DB_PATH)
        self.c.row_factory = sqlite3.Row
        self.c.execute("ATTACH DATABASE ':memory:' AS mb")
        self.c.execute("CREATE TABLE mb.mb_raw (kind TEXT, local_id INTEGER, mbid TEXT, status TEXT)")
        self.enabled = mb.STATE.get("enabled_worker")
        mb.STATE["enabled_worker"] = True
        mb.ADHOC.clear()

    def tearDown(self):
        self.c.close()
        mb.STATE["enabled_worker"] = self.enabled
        mb.ADHOC.clear()
        super().tearDown()

    def answer(self, mtype, data, status="ok"):
        key = f"{mtype}:{data['id']}"
        mb.ADHOC[key] = {"status": status, "data": data, "ts": time.time()}
        return key

    def tid(self, key):
        return self.c.execute("SELECT id FROM tracks WHERE key = ?", (key,)).fetchone()[0]

    def test_release_options_put_the_original_studio_release_first_and_drop_twins_and_edition_tags(self):
        opts = admin._release_options(REC)
        self.assertEqual([o["mbid"] for o in opts], [R1, R2])
        self.assertTrue(opts[0]["studio"] and not opts[1]["studio"])

    def test_an_album_is_offered_before_the_single_that_preceded_it(self):
        rec = {"releases": [
            {"id": "s", "title": "Tune", "date": "2008-01-01", "status": "Official", "release-group": {"primary-type": "Single"}},
            {"id": "a", "title": "Disc", "date": "2009-01-01", "status": "Official", "release-group": {"primary-type": "Album"}}]}
        self.assertEqual([o["mbid"] for o in admin._release_options(rec)], ["a", "s"])

    def test_track_preview_and_op(self):
        key = self.answer("recording", REC)
        tid = self.tid("monster")
        p = admin.relink_preview(self.c, "track", tid, key)
        self.assertEqual(p["to"]["name"], "Song")
        self.assertEqual(p["to"]["artist"], {"name": "Band", "mbid": A1})   # the first credited artist, canonical name
        self.assertEqual(p["to"]["credit"], "B. feat. Guest")
        self.assertEqual(p["from"], {"name": "Monster", "artist": "Skillet"})
        self.assertIsNone(p["artist_in_library"])
        typ, payload, label = admin.to_ops(self.c, [{"type": "relink", "kind": "track", "id": tid, "key": key, "album_mbid": R1}])[0]
        self.assertEqual(typ, "relink_track")
        self.assertEqual(payload["a"], "skillet")
        self.assertEqual(payload["to"]["album"], {"name": "Disc", "mbid": R1})
        self.assertIn("Song", label)
        # applying it moves the scrobble
        self.build([{"id": 1, "type": typ, "payload": payload}])
        c = sqlite3.connect(db.DB_PATH)
        t = admin.relink_targets(c, [(typ, payload, label)])
        c.close()
        self.assertEqual([x["kind"] for x in t], ["track", "artist", "album"])

    def relink(self, track, main, credited):
        """Replace a track with a recording by the artist `main`, credited as `credited` -> (preview, artists after)."""
        rec = {**REC, "artist-credit": [{"name": credited, "joinphrase": "", "artist": {"id": A1, "name": main}}]}
        key, tid = self.answer("recording", rec), self.tid(track)
        p = admin.relink_preview(self.c, "track", tid, key)
        typ, payload, _ = admin.to_ops(self.c, [{"type": "relink", "kind": "track", "id": tid, "key": key, "album_mbid": R1}])[0]
        ops = [self.op(1, "rename", kind="artist", a="skillet", name="Shown Name"), self.op(2, typ, **payload)]
        self.c.commit()
        self.build(ops)
        return p, {r[0]: r[1] for r in self.q("SELECT key, mbid FROM artists")}

    def looked_up(self, key, mbid):
        i = self.c.execute("SELECT id FROM artists WHERE key = ?", (key,)).fetchone()[0]
        self.c.execute("INSERT INTO mb.mb_raw VALUES ('artist', ?, ?, 'ok')", (i, mbid))

    def test_an_artist_the_lookup_identified_keeps_the_track(self):
        self.looked_up("skillet", A1)      # no id in the export, the name on MusicBrainz is in another script
        p, artists = self.relink("monster", "名前", "Some Band")
        self.assertEqual((p["to"]["artist"]["name"], p["artist_in_library"]), ("Skillet", "Skillet"))
        self.assertEqual(set(artists), {"linkin park", "linkinpark", "skillet"})     # no new artist, even after a rename
        self.assertEqual(artists["skillet"], A1)

    def test_the_credited_name_finds_the_artist_too(self):
        p, artists = self.relink("numb", "名前", "Skillet")
        self.assertEqual(p["artist_in_library"], "Skillet")
        self.assertNotIn("名前", artists)

    def test_a_new_artist_gets_the_name_the_page_shows(self):
        p, artists = self.relink("monster", "名前", "Some Band")
        self.assertIsNone(p["artist_in_library"])
        self.assertIn("some band", artists)
        self.assertEqual(admin._primary([{"name": "B.", "artist": {"id": A1, "name": "Bänd"}}])["name"], "Bänd")

    def test_a_guest_entry_is_not_taken_for_the_artist(self):
        self.c.execute("UPDATE artists SET name = 'Skillet feat. Guest' WHERE key = 'skillet'")
        self.looked_up("skillet", A1)
        self.assertIsNone(self.relink("monster", "Main", "Main")[0]["artist_in_library"])

    def test_album_of_an_identified_artist_offers_no_move(self):
        self.looked_up("skillet", A1)
        rel = {"id": R1, "title": "Disc", "artist-credit": [{"name": "Some Band", "joinphrase": "", "artist": {"id": A1, "name": "名前"}}]}
        al = self.c.execute("SELECT id FROM albums WHERE key = 'awake'").fetchone()[0]
        self.assertFalse(admin.relink_preview(self.c, "album", al, self.answer("release", rel))["other_artist"])

    def test_album_not_among_the_releases_is_refused(self):
        key = self.answer("recording", REC)
        with self.assertRaises(admin.Bad):
            admin.to_ops(self.c, [{"type": "relink", "kind": "track", "id": self.tid("monster"), "key": key, "album_mbid": "nope"}])

    def test_pending_and_missing_answers(self):
        mb.ADHOC[f"recording:{T1}"] = {"status": "pending", "ts": time.time()}
        p = admin.relink_preview(self.c, "track", self.tid("monster"), f"recording:{T1}")
        self.assertEqual(p["status"], "pending")
        with self.assertRaises(admin.Bad):
            admin.to_ops(self.c, [{"type": "relink", "kind": "track", "id": self.tid("monster"), "key": f"recording:{T1}"}])
        with self.assertRaises(admin.Bad):
            admin.relink_preview(self.c, "track", self.tid("monster"), "recording:unknown")

    def test_link_type_must_fit_the_entity(self):
        with self.assertRaises(admin.Bad):
            admin.mb_lookup("track", f"https://musicbrainz.org/artist/{A1}")
        with self.assertRaises(admin.Bad):
            admin.mb_lookup("artist", "hello")
        mb.STATE["enabled_worker"] = False
        with self.assertRaises(admin.Bad):
            admin.mb_lookup("artist", A1)

    def test_release_group_link_picks_the_earliest_official_release(self):
        rg = {"id": R2, "title": "Disc", "artist-credit": [{"name": "Band", "joinphrase": "", "artist": {"id": A1, "name": "Band"}}],
              "releases": [{"id": "late", "date": "2012", "status": "Official"}, {"id": "early", "date": "2008", "status": "Official"},
                           {"id": "boot", "date": "2001", "status": "Bootleg"}]}
        key = self.answer("release-group", rg)
        al = self.c.execute("SELECT id FROM albums WHERE key = 'awake'").fetchone()[0]
        p = admin.relink_preview(self.c, "album", al, key)
        self.assertEqual(p["to"]["mbid"], "early")
        self.assertTrue(p["other_artist"])    # Band is not Skillet
        op = admin.to_ops(self.c, [{"type": "relink", "kind": "album", "id": al, "key": key, "move_artist": True}])[0]
        self.assertEqual(op[1]["artist"], {"name": "Band", "mbid": A1})
        op = admin.to_ops(self.c, [{"type": "relink", "kind": "album", "id": al, "key": key}])[0]
        self.assertIsNone(op[1]["artist"])

    def test_various_artists_never_offers_a_move(self):
        rel = {"id": R1, "title": "Mix", "artist-credit": [{"name": "Various Artists", "joinphrase": "",
                                                          "artist": {"id": admin.VARIOUS_ARTISTS, "name": "Various Artists"}}]}
        key = self.answer("release", rel)
        al = self.c.execute("SELECT id FROM albums WHERE key = 'awake'").fetchone()[0]
        self.assertFalse(admin.relink_preview(self.c, "album", al, key)["other_artist"])

    def test_artist_preview_shows_a_merge_into_an_existing_artist(self):
        key = self.answer("artist", {"id": A1, "name": "Linkin Park"})
        aid = self.c.execute("SELECT id FROM artists WHERE key = 'linkinpark'").fetchone()[0]
        self.assertEqual(admin.relink_preview(self.c, "artist", aid, key)["merges_into"], "Linkin Park")
        aid = self.c.execute("SELECT id FROM artists WHERE key = 'skillet'").fetchone()[0]
        key = self.answer("artist", {"id": A1, "name": "Someone Else"})
        self.assertIsNone(admin.relink_preview(self.c, "artist", aid, key)["merges_into"])


class TestOneLookup(Base):
    """The confirmed answer is stored as the entry's data; MusicBrainz is not asked about it again."""

    def setUp(self):
        super().setUp()
        self.saved = db.MB_DB, mb.MB_DB, db.DZ_DB, mb.STATE.get("enabled_worker")
        db.MB_DB = mb.MB_DB = self.tmp / "mb.db"
        db.DZ_DB = self.tmp / "deezer.db"
        mb.init_db()
        mb.STATE["enabled_worker"] = True
        for name in ("refresh_image", "_ask_fallbacks"):
            p = mock.patch.object(server, name)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(mb._prio.clear)
        self.addCleanup(server._deferred.clear)
        self.addCleanup(deezer._prio.clear)
        mb._prio.clear()

    def tearDown(self):
        db.MB_DB, mb.MB_DB, db.DZ_DB, mb.STATE["enabled_worker"] = self.saved
        super().tearDown()

    def test_the_confirmed_answer_replaces_the_stored_one_and_undo_drops_it(self):
        self.build()
        aid = self.q("SELECT id FROM artists WHERE key = 'skillet'")[0][0]
        mb.adopt("artist", aid, {"id": "old", "name": "Skillet"})
        op = ("relink_artist", {"a": "skillet", "to": {"name": "Skillet", "mbid": A1}}, "")
        self.build([self.op(1, op[0], **op[1])])
        c = db.connect()
        targets = admin.relink_targets(c, [op])
        c.close()
        server._fill_relinked(targets, {("artist", A1): {"id": A1, "name": "Skillet", "country": "XX"}})
        self.assertEqual((mb.info("artist", aid)["country"], list(mb._prio)), ("XX", []))
        self.build()
        c = db.connect()
        self.assertEqual(admin.relink_leftovers(c, [op]), [("artist", aid)])
        c.close()
        mb.drop("artist", aid)
        self.assertEqual(mb.entry("artist", aid)["status"], "missing")

    def test_only_the_entries_that_came_along_are_looked_up(self):
        op = ("relink_track", {"a": "skillet", "t": "monster", "to": to_track()}, "")
        self.build([self.op(1, op[0], **op[1])])
        c = db.connect()
        targets = admin.relink_targets(c, [op])
        c.close()
        with mock.patch.object(server.ext, "request"):
            server._fill_relinked(targets, {("track", T1): {"id": T1, "title": "Song", "length": 1000}})
        self.assertEqual([k for k, _i in mb._prio], ["artist", "album"])


if __name__ == "__main__":
    unittest.main()
