"""Discogs fallback: off without a token, only for MusicBrainz misses, conservative matching, rate limits,
resumable, pasted links win, MusicBrainz data untouched. No network: every HTTP call is replaced."""
import io
import json
import os
import sqlite3
import sys
import time
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import discogs  # noqa: E402
import mb  # noqa: E402
import server  # noqa: E402
from test_metadata import Base  # noqa: E402

TOKEN = "test-token-abc123"


class Resp(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(json.dumps(data).encode())
        self.headers = headers or {"X-Discogs-Ratelimit-Remaining": "59"}


class Clock:
    """Fake time for discogs.py: sleep() moves the clock instead of waiting."""
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, s):
        self.slept.append(s)
        self.now += s

    def time(self):
        return 1_700_000_000


class FakeDiscogs:
    """Answers discogs._open from a {path-prefix: answer} table; an answer may be an int (HTTP error code) or a
    callable. Records every request."""
    def __init__(self, routes, clock=None):
        self.routes, self.reqs, self.clock = routes, [], clock

    def __call__(self, req):
        self.reqs.append(req)
        if self.clock:
            self.clock.now += 0.05
        u = urllib.parse.urlsplit(req.full_url)
        q = dict(urllib.parse.parse_qsl(u.query))
        key = u.path + ("?type=" + q["type"] if "type" in q else "")
        for prefix, ans in self.routes.items():
            if key.startswith(prefix):
                ans = ans(q) if callable(ans) else ans
                if isinstance(ans, list):   # a sequence of answers, one per call
                    ans = ans.pop(0) if len(ans) > 1 else ans[0]
                if isinstance(ans, tuple):
                    code, headers = ans
                    raise urllib.error.HTTPError(req.full_url, code, "err", headers, io.BytesIO(b"{}"))
                if isinstance(ans, int):
                    raise urllib.error.HTTPError(req.full_url, ans, "err", {}, io.BytesIO(b"{}"))
                return Resp(ans)
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, io.BytesIO(b"{}"))


def hit(i, title, **kw):
    return {"id": i, "title": title, **kw}


ARTIST = {"id": 11, "name": "Artist A (2)", "realname": "Anna A", "profile": "Band from Somewhere.",
          "namevariations": ["A. A."], "aliases": [{"name": "Alias Act"}], "members": [{"name": "Bob (3)"}],
          "urls": ["https://artista.example", "javascript:alert(1)"],
          "images": [{"uri": "https://i.discogs.com/x.jpg"}]}
MASTER = {"id": 500, "title": "Awake", "year": 2009, "main_release": 501, "genres": ["Rock"], "styles": ["Alternative"],
          "artists": [{"name": "Artist A (2)", "join": ""}],
          "tracklist": [{"position": "1", "title": "Hero", "duration": "3:20", "type_": "track"},
                        {"position": "", "title": "Side B", "type_": "heading"},
                        {"position": "2", "title": "Monster", "duration": "", "type_": "track"}]}
RELEASE = {"id": 501, "title": "Awake", "year": 2009, "released": "2009-08-25", "country": "US",
           "labels": [{"name": "Label X (4)", "catno": "LX-1"}], "formats": [{"name": "CD", "descriptions": ["Album"]}],
           "identifiers": [{"type": "Barcode", "value": "0123"}], "tracklist": MASTER["tracklist"]}


class DiscogsBase(Base):
    def _setup_paths(self):
        super()._setup_paths()
        self.saved_dg = (db.DG_DB, discogs.TOKEN, dict(discogs.STATE), discogs._last[0], discogs._backoff[0])
        db.DG_DB = self.tmp / "discogs.db"
        discogs.TOKEN = TOKEN
        discogs.STATE.update(refused=False, requests=0, max_per_min=0, last_error=None, refreshing=None)
        discogs._last[0], discogs._backoff[0] = -1e9, 0.0
        discogs._recent.clear()
        discogs._prio.clear()
        discogs.init_db()
        self.env = mock.patch.dict(os.environ, {"FOUNDFM_NO_DISCOGS": ""})
        self.env.start()
        self.clock = Clock()
        self.tp = mock.patch.object(discogs, "time", self.clock)
        self.tp.start()

    def tearDown(self):
        self.tp.stop()
        self.env.stop()
        db.DG_DB, discogs.TOKEN, state, discogs._last[0], discogs._backoff[0] = self.saved_dg
        discogs.STATE.clear()
        discogs.STATE.update(state)
        discogs._prio.clear()
        super().tearDown()

    def fake(self, routes):
        f = FakeDiscogs(routes, self.clock)
        p = mock.patch.object(discogs, "_open", f)
        p.start()
        self.addCleanup(p.stop)
        return f

    def mb_none(self, kind, lid):
        self.store_mb(kind, lid, None)

    def out(self):
        c = sqlite3.connect(db.DG_DB)
        self.addCleanup(c.close)
        return c

    def about(self, kind, lid):
        c = db.connect()
        try:
            return server.about(c, kind, lid)
        finally:
            c.close()


class TokenOff(DiscogsBase):
    def test_without_token_nothing_is_sent(self):
        self.build()
        discogs.TOKEN = None
        f = self.fake({})
        aid = self.ids("artists")["Artist A"]
        self.mb_none("artist", aid)
        self.assertTrue(discogs.off())
        self.assertFalse(discogs.start())
        self.assertIsNone(discogs.request("artist", aid))
        self.assertFalse(discogs.on_view("artist", aid))
        with mock.patch.object(mb, "STATE", {**mb.STATE, "enabled_worker": False}), \
                mock.patch.object(server, "refresh_image", lambda *a: None):
            res = server.refresh("artist", aid)
        self.assertEqual(f.reqs, [])
        self.assertEqual(len(discogs._prio), 0)
        dg = [s for s in res["sources"] if s["key"] == "discogs"][0]
        self.assertEqual(dg["status"], "off")
        with self.assertRaises(ValueError):
            discogs.link("artist", aid, "https://www.discogs.com/artist/1")

    def test_env_switch_turns_it_off_with_a_token(self):
        with mock.patch.dict(os.environ, {"FOUNDFM_NO_DISCOGS": "1"}):
            self.assertTrue(discogs.off())
            self.assertFalse(discogs.start())


class FallbackOnly(DiscogsBase):
    def test_only_musicbrainz_misses_are_queued(self):
        self.build()
        ar, al = self.ids("artists"), self.ids("albums")
        self.mb_none("album", al["Awake"])                     # MusicBrainz: not found
        self.store_mb("album", al["Greatest Hits"], {"title": "Greatest Hits"})   # MusicBrainz: found
        # Artist A: never looked up by MusicBrainz -> not Discogs' business yet
        self.assertEqual(discogs._jobs(), [("album", al["Awake"])])
        self.assertFalse(discogs.on_view("track", self.ids("tracks")["Hero"]))

    def test_an_opened_page_asks_discogs_beside_musicbrainz(self):
        self.build()
        al = self.ids("albums")["Awake"]
        link = {"type": "discogs", "url": {"resource": "https://www.discogs.com/release/501"}}
        self.store_mb("album", al, {"title": "Awake", "relations": [link]})
        self.assertEqual(discogs._jobs(), [])            # not in the background: it may be shown for six hours only
        a = self.about("album", al)
        self.assertEqual((a["discogs"], a["discogs_updating"], list(discogs._prio)), (None, True, [("album", al)]))
        f = self.fake({"/releases/501": {"id": 501, "title": "Awake"}})
        self.clock.time = time.time
        discogs._drain(self.out())
        self.assertEqual([urllib.parse.urlsplit(r.full_url).path for r in f.reqs], ["/releases/501"])   # the linked page, no search
        a = self.about("album", al)
        self.assertEqual((a["discogs"]["id"], a["discogs_updating"], a["mb"]["title"] if "title" in a["mb"] else None), (501, False, None))

    def test_refresh_asks_the_other_sources_after_musicbrainz(self):
        import deezer
        self.build()
        al = self.ids("albums")
        self.store_mb("album", al["Greatest Hits"], {"title": "Greatest Hits"})
        deezer._prio.clear()
        self.addCleanup(deezer._prio.clear)
        asked = []
        with mock.patch.object(mb, "STATE", {**mb.STATE, "enabled_worker": True}), \
                mock.patch.object(mb, "request", lambda k, i, bulk=False: asked.append((k, i))):
            server.refresh("album", al["Greatest Hits"])
            self.assertEqual((asked, list(discogs._prio), list(deezer._prio)), ([("album", al["Greatest Hits"])], [], []))
            src = server.sources("album", al["Greatest Hits"])["sources"]
            self.assertEqual([(s["key"], s.get("shown")) for s in src if s.get("chain")],
                             [("mb", True), ("discogs", False), ("deezer", False)])
            self.mb_none("album", al["Greatest Hits"])           # the refreshed answer is empty
            server._after_mb("album", al["Greatest Hits"])
            self.assertEqual(list(discogs._prio), [("album", al["Greatest Hits"])])
            self.assertEqual(list(deezer._prio), [("album", al["Greatest Hits"])])
            discogs._prio.clear(); deezer._prio.clear()
            server.refresh("album", al["Awake"])                 # never found: every source at once
            self.assertEqual((list(discogs._prio), list(deezer._prio)), ([("album", al["Awake"])], [("album", al["Awake"])]))


class Matching(DiscogsBase):
    def test_artist_exact_name_only(self):
        self.fake({"/database/search?type=artist": {"results": [
            hit(11, "Artist A", type="artist"), hit(12, "Artist AB", type="artist"), hit(13, "Artist", type="artist")]}})
        self.assertEqual(discogs.match_artist("Artist A"), ("artist", 11))
        self.assertEqual(discogs.match_artist("artist  a"), ("artist", 11))
        self.assertIsNone(discogs.match_artist("Artist C"))

    def test_artist_ambiguous_is_not_guessed(self):
        self.fake({"/database/search?type=artist": {"results": [
            hit(11, "Nirvana", type="artist"), hit(12, "Nirvana (2)", type="artist")]}})
        self.assertEqual(discogs.match_artist("Nirvana"), "ambiguous")

    def test_album_master_preferred(self):
        f = self.fake({"/database/search?type=master": {"results": [hit(500, "Artist A - Awake"),
                                                                     hit(502, "Artist A - Awake Live")]},
                       "/database/search?type=release": {"results": [hit(9, "Artist A - Awake")]}})
        self.assertEqual(discogs.match_album("Awake", "Artist A"), ("master", 500))
        self.assertEqual(len(f.reqs), 1)   # no release search once a master matched

    def test_album_artist_must_match_too(self):
        self.fake({"/database/search?type=master": {"results": [hit(500, "Someone Else - Awake")]},
                   "/database/search?type=release": {"results": []}})
        self.assertIsNone(discogs.match_album("Awake", "Artist A"))

    def test_album_two_masters_ambiguous(self):
        self.fake({"/database/search?type=master": {"results": [hit(500, "Artist A - Awake"),
                                                                 hit(600, "Artist A (2) - Awake")]}})
        self.assertEqual(discogs.match_album("Awake", "Artist A"), "ambiguous")

    def test_album_releases_of_one_master_give_the_master(self):
        self.fake({"/database/search?type=master": {"results": []},
                   "/database/search?type=release": {"results": [hit(1, "Artist A - Awake (Deluxe)", master_id=77),
                                                                  hit(2, "Artist A - Awake", master_id=77)]}})
        self.assertEqual(discogs.match_album("Awake", "Artist A"), ("master", 77))

    def test_album_single_release_without_master(self):
        self.fake({"/database/search?type=master": {"results": []},
                   "/database/search?type=release": {"results": [hit(5, "Artist A - Awake", master_id=0)]}})
        self.assertEqual(discogs.match_album("Awake", "Artist A"), ("release", 5))

    def test_album_two_unrelated_releases_ambiguous(self):
        self.fake({"/database/search?type=master": {"results": []},
                   "/database/search?type=release": {"results": [hit(5, "Artist A - Awake"), hit(6, "Artist A - Awake")]}})
        self.assertEqual(discogs.match_album("Awake", "Artist A"), "ambiguous")

    def test_artist_name_with_a_dash(self):
        self.fake({"/database/search?type=master": {"results": [hit(8, "Jay - Z - The Album")]}})
        self.assertEqual(discogs.match_album("The Album", "Jay - Z"), ("master", 8))

    def test_ambiguous_is_stored_and_listed(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.mb_none("album", al)
        self.fake({"/database/search?type=master": {"results": [hit(500, "Artist A - Awake"), hit(600, "Artist A - Awake")]}})
        discogs.lookup(self.out(), "album", al)
        self.assertEqual(discogs.entry("album", al)["status"], "ambiguous")
        self.assertIsNone(discogs.info("album", al))
        c = db.connect()
        items = server.admin.mb_missing(c, {"kind": "album"})["items"]
        c.close()
        self.assertEqual([(i["id"], i["discogs"], i["discogs_url"]) for i in items], [(al, "ambiguous", None)])


class RateLimit(DiscogsBase):
    def test_gap_between_requests(self):
        self.fake({"/artists/": ARTIST})
        for _ in range(3):
            discogs._get("/artists/11")
        starts = [t for t in discogs._recent]
        self.assertTrue(all(b - a >= discogs.GAP for a, b in zip(starts, starts[1:])), starts)
        self.assertLessEqual(discogs.STATE["max_per_min"], 60)

    def test_low_remaining_header_pauses_the_window(self):
        with mock.patch.object(discogs, "_open", lambda req: Resp(ARTIST, {"X-Discogs-Ratelimit-Remaining": "1"})):
            discogs._get("/artists/11")
            t0 = self.clock.now
            discogs._get("/artists/11")
        self.assertGreaterEqual(self.clock.now - t0, discogs.WINDOW)
        self.assertEqual(discogs.STATE["remaining"], 1)

    def test_429_backs_off_and_retries(self):
        f = self.fake({"/artists/": [(429, {"Retry-After": "5"}), ARTIST]})
        t0 = self.clock.now
        self.assertEqual(discogs._get("/artists/11")["id"], 11)
        self.assertEqual(len(f.reqs), 2)
        self.assertGreaterEqual(self.clock.now - t0, discogs.WINDOW)   # at least a minute, even if Retry-After is less

    def test_refused_token_stops_everything(self):
        f = self.fake({"/artists/": 401})
        with self.assertRaises(discogs.Refused):
            discogs._get("/artists/11")
        with self.assertRaises(discogs.Refused):
            discogs._get("/artists/12")
        self.assertEqual(len(f.reqs), 1)
        self.assertIsNone(discogs.request("artist", 1))
        self.assertNotIn(TOKEN, json.dumps(discogs.status()))

    def test_user_agent_and_token_only_in_headers(self):
        f = self.fake({"/database/search?type=artist": {"results": []}})
        discogs.match_artist("Artist A")
        req = f.reqs[0]
        self.assertNotIn(TOKEN, req.full_url)
        self.assertEqual(req.get_header("Authorization"), f"Discogs token={TOKEN}")
        self.assertTrue(req.get_header("User-agent").startswith("FoundFM/"))


class StoreAndShow(DiscogsBase):
    def routes(self):
        return {"/database/search?type=artist": {"results": [hit(11, "Artist A (2)", type="artist")]},
                "/database/search?type=master": {"results": [hit(500, "Artist A - Awake")]},
                "/artists/11": ARTIST, "/masters/500": MASTER, "/releases/501": RELEASE}

    def test_resumable_after_restart(self):
        self.build()
        ar, al = self.ids("artists")["Artist A"], self.ids("albums")["Awake"]
        self.mb_none("artist", ar)
        self.mb_none("album", al)
        f = self.fake(self.routes())
        boom = {"n": 0}
        real = discogs.lookup

        def crash_second(out, kind, lid):   # the server stops in the middle of the second job
            boom["n"] += 1
            if boom["n"] == 2:
                raise KeyboardInterrupt
            return real(out, kind, lid)
        with mock.patch.object(discogs, "lookup", crash_second):
            with self.assertRaises(KeyboardInterrupt):
                discogs.run_once(self.out())
        done = discogs._jobs()
        self.assertEqual(len(done), 1)           # one stored, one left
        n_before = len(f.reqs)
        self.assertEqual(discogs.run_once(self.out()), 1)   # "restart": only the one left is asked
        self.assertEqual(discogs._jobs(), [])
        self.assertEqual(discogs.run_once(self.out()), 0)   # and then nothing again
        self.assertGreater(len(f.reqs), n_before)
        self.assertEqual(discogs.entry("artist", ar)["status"], "ok")
        self.assertEqual(discogs.entry("album", al)["status"], "ok")

    def test_album_data_lengths_and_about(self):
        self.build()
        tr, al = self.ids("tracks"), self.ids("albums")["Awake"]
        self.mb_none("album", al)
        self.fake(self.routes())
        discogs.lookup(self.out(), "album", al)
        i = discogs.info("album", al)
        self.assertEqual((i["type"], i["id"], i["url"]), ("master", 500, "https://www.discogs.com/master/500"))
        self.assertEqual((i["year"], i["country"], i["labels"], i["formats"], i["genres"], i["styles"], i["barcode"]),
                         (2009, "US", [{"name": "Label X", "catno": "LX-1"}], ["CD, Album"], ["Rock"], ["Alternative"], "0123"))
        self.assertEqual([(t["title"], t["length"]) for t in i["tracklist"]], [("Hero", 200000), ("Monster", None)])
        self.assertNotIn("images", json.dumps(i))
        c = sqlite3.connect(db.DG_DB)
        self.assertEqual(c.execute("SELECT track_id, length_ms FROM track_len").fetchall(), [(tr["Hero"], 200000)])
        c.close()
        a = self.about("album", al)
        self.assertIsNone(a["mb"])
        self.assertEqual(a["discogs"]["id"], 500)
        # time listened: the one Awake scrobble (Hero) now has a length
        c = db.connect()
        L = server.listened(c, " WHERE s.album_id = ?", [al])
        c.close()
        self.assertEqual((L["known_seconds"], L["coverage"]), (200.0, 1.0))

    def test_artist_data(self):
        self.build()
        ar = self.ids("artists")["Artist A"]
        self.mb_none("artist", ar)
        self.fake(self.routes())
        discogs.lookup(self.out(), "artist", ar)
        i = discogs.info("artist", ar)
        self.assertEqual((i["name"], i["realname"], i["profile"], i["aliases"], i["members"], i["links"]),
                         ("Artist A", "Anna A", "Band from Somewhere.", ["A. A.", "Alias Act"], ["Bob"],
                          ["https://artista.example"]))
        self.assertNotIn("i.discogs.com", json.dumps(i))   # images are restricted data: not kept

    def test_profile_without_discogs_markup(self):
        raw = "[a=Helmut Sommer (3)] and [l=Label X] on [url=https://x.example]this site[/url], see [r=123]. [b]Bold[/b] [a456]"
        self.assertEqual(discogs.unmark(raw), "Helmut Sommer and Label X on this site, see . Bold")
        both = {**ARTIST, "profile": "Plays with [a=Helmut Sommer (3)].", "profile_plaintext": "Plays with Helmut Sommer."}
        self.assertEqual(discogs._artist_data(both)["profile"], "Plays with Helmut Sommer.")
        only = {**ARTIST, "profile": "Plays with [a=Helmut Sommer (3)] on [l=Label X]."}   # no _plaintext: cleaned
        self.assertEqual(discogs._artist_data(only)["profile"], "Plays with Helmut Sommer on Label X.")
        self.build()
        ar = self.ids("artists")["Artist A"]
        self.mb_none("artist", ar)
        self.fake({**self.routes(), "/artists/11": both})
        discogs.lookup(self.out(), "artist", ar)
        about = json.dumps(self.about("artist", ar))
        self.assertIn("Plays with Helmut Sommer.", about)
        self.assertNotRegex(about, r"\[(a|l|r|m|url)[=\d]")

    def test_musicbrainz_is_never_overwritten(self):
        self.build()
        tr, al = self.ids("tracks"), self.ids("albums")["Awake"]
        self.mb_none("album", al)
        mbc = sqlite3.connect(mb.MB_DB)
        mbc.execute("INSERT INTO track_len VALUES (?,?,?,?,?)", (tr["Hero"], 111000, "ok", "rec", 1))
        mbc.commit()
        before = (mbc.execute("SELECT * FROM mb_raw ORDER BY kind, local_id").fetchall(),
                  mbc.execute("SELECT * FROM track_len").fetchall())
        mbc.close()
        self.fake(self.routes())
        discogs.lookup(self.out(), "album", al)
        mbc = sqlite3.connect(mb.MB_DB)
        after = (mbc.execute("SELECT * FROM mb_raw ORDER BY kind, local_id").fetchall(),
                 mbc.execute("SELECT * FROM track_len").fetchall())
        mbc.close()
        self.assertEqual(before, after)
        c = db.connect()
        L = server.listened(c, " WHERE s.album_id = ?", [al])
        c.close()
        self.assertEqual(L["known_seconds"], 111.0)   # MusicBrainz' length wins over Discogs' 200 s
        self.store_mb("album", al, {"title": "Awake", "id": "x"})   # both are returned, the page puts MusicBrainz first
        a = self.about("album", al)
        self.assertTrue(a["mb"] and a["discogs"])

    def test_nothing_found_later_keeps_the_old_match_refetched(self):
        self.build()
        ar = self.ids("artists")["Artist A"]
        self.mb_none("artist", ar)
        self.fake(self.routes())
        discogs.lookup(self.out(), "artist", ar)
        f = self.fake({"/database/search?type=artist": {"results": []}, "/artists/11": {**ARTIST, "realname": "Anna B"}})
        discogs.lookup(self.out(), "artist", ar)
        self.assertEqual(discogs.entry("artist", ar)["status"], "ok")
        self.assertEqual(discogs.info("artist", ar)["realname"], "Anna B")   # the kept match is current again
        self.assertEqual([urllib.parse.urlsplit(r.full_url).path for r in f.reqs], ["/database/search", "/artists/11"])

    def test_older_than_six_hours_is_hidden_and_asked_again(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.mb_none("album", al)
        self.fake(self.routes())
        out = self.out()
        discogs.lookup(out, "album", al)   # checked_at = fake now
        a = self.about("album", al)
        self.assertEqual((a["discogs"]["title"], a["discogs_updating"]), ("Awake", False))
        self.assertEqual(list(discogs._prio), [])
        self.clock.time = lambda: 1_700_000_000 + discogs.FRESH + 1
        page = server.api_album(al)   # the album page: neither About nor the tracklist may show the old answer
        self.assertIsNone(page["discogs"])
        self.assertTrue(page["discogs_updating"])
        self.assertNotIn("Monster", json.dumps(page))   # a Discogs-only track title
        self.assertEqual(list(discogs._prio), [("album", al)])
        self.about("album", al)   # asked once, not queued twice
        self.assertEqual(list(discogs._prio), [("album", al)])
        discogs._drain(out)   # the new answer is in: shown again
        a = self.about("album", al)
        self.assertEqual((a["discogs"]["title"], a["discogs_updating"]), ("Awake", False))

    def test_discogs_lengths_count_only_while_it_is_on(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.mb_none("album", al)
        self.fake(self.routes())
        discogs.lookup(self.out(), "album", al)
        self.assertGreater(server.api_album(al)["listened"]["known_seconds"], 0)
        discogs.TOKEN = ""   # token removed: Discogs' lengths are no longer used
        self.assertEqual(server.api_album(al)["listened"]["known_seconds"], 0)

    def test_prune_drops_old_answers_beside_musicbrainz(self):
        self.build()
        ar, al = self.ids("artists")["Artist A"], self.ids("albums")["Awake"]
        self.mb_none("artist", ar)
        self.mb_none("album", al)
        self.fake(self.routes())
        out = self.out()
        discogs.lookup(out, "artist", ar)
        discogs.lookup(out, "album", al)
        self.assertEqual(discogs.prune(out), 0)
        self.store_mb("album", al, {"title": "Awake", "id": "x"})   # MusicBrainz found the album meanwhile
        self.assertEqual(discogs.prune(out), 0)
        self.clock.time = lambda: 1_700_000_000 + discogs.FRESH + 1    # too old to be shown
        self.assertEqual(discogs.prune(out), 1)
        self.assertEqual(discogs.entry("album", al)["status"], "missing")
        self.assertEqual(out.execute("SELECT COUNT(*) FROM track_len").fetchone()[0], 0)
        self.assertEqual(discogs.entry("artist", ar)["status"], "ok")

    def test_no_token_in_anything_returned(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.mb_none("album", al)
        self.fake(self.routes())
        discogs.lookup(self.out(), "album", al)
        blob = json.dumps([discogs.status(), discogs.entry("album", al), discogs.info("album", al),
                           server.sources("album", al), self.about("album", al)])
        self.assertNotIn(TOKEN, blob)
        raw = Path(db.DG_DB).read_bytes()
        self.assertNotIn(TOKEN.encode(), raw)


class ChoosingThePage(DiscogsBase):
    def test_namesakes_come_with_what_tells_them_apart(self):
        self.build()
        ar = self.ids("artists")["Artist A"]
        f = self.fake({"/database/search?type=artist": {"results": [
                           hit(13, "Artist AB"), hit(11, "Artist A"), hit(12, "Artist A (2)")]},
                       "/artists/12/releases": {"pagination": {"items": 7}, "releases": [{"title": "Awake"}, {"title": "Else"}]},
                       "/artists/12": ARTIST})
        d = discogs.candidates("artist", ar)
        self.assertEqual([(i["id"], i["same"]) for i in d["items"]], [(11, True), (12, True), (13, False)])
        self.assertEqual((d["current"], d["pinned"], len(f.reqs)), (None, False, 1))
        x = discogs.candidate(ar, 12)
        self.assertEqual((x["mine"], x["note"]), (["Awake"], "7 releases · Anna A · Band from Somewhere."))
        self.assertEqual(discogs.entry("artist", ar)["status"], "missing")   # looking stores nothing

    def test_albums_and_a_pasted_link(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.fake({"/database/search?type=master": {"results": [hit(500, "Artist A - Awake", year="2009", country="US", format=["CD"])]},
                   "/database/search?type=release": {"results": [hit(501, "Artist A - Awake", master_id=500), hit(9, "Artist A - Awake", master_id=0)]},
                   "/masters/500": MASTER})
        d = discogs.candidates("album", al)
        self.assertEqual([(i["type"], i["id"], i["note"]) for i in d["items"]], [("master", 500, "2009 · US · CD"), ("release", 9, "")])
        one = discogs.candidates("album", al, "https://www.discogs.com/master/500-x")["items"]
        self.assertEqual([(i["url"], i["name"]) for i in one], [("https://www.discogs.com/master/500", "Artist A - Awake")])
        with self.assertRaises(ValueError):
            discogs.candidates("album", al, "https://www.discogs.com/artist/11")

    def test_a_busy_discogs_is_said_at_once(self):
        self.build()
        discogs._backoff[0] = self.clock.monotonic() + 60
        f = self.fake({})
        with self.assertRaisesRegex(ValueError, "busy"):
            discogs.candidates("artist", self.ids("artists")["Artist A"])
        self.assertEqual(f.reqs, [])


class PastedLink(DiscogsBase):
    def test_parse_url(self):
        self.assertEqual(discogs.parse_url("artist", "https://www.discogs.com/artist/11-Artist-A"), ("artist", 11))
        self.assertEqual(discogs.parse_url("album", "https://www.discogs.com/master/500-Artist-A-Awake"), ("master", 500))
        self.assertEqual(discogs.parse_url("album", "https://www.discogs.com/de/release/501-x"), ("release", 501))
        self.assertEqual(discogs.parse_url("album", "discogs.com/Artist-A-Awake/master/500"), ("master", 500))
        for kind, text in [("artist", "https://www.discogs.com/master/500"), ("album", "https://www.discogs.com/artist/1"),
                           ("album", "https://musicbrainz.org/release/x"), ("artist", "")]:
            with self.assertRaises(ValueError, msg=text):
                discogs.parse_url(kind, text)

    def test_pasted_link_overrides_the_match(self):
        self.build()
        al = self.ids("albums")["Awake"]
        self.mb_none("album", al)
        f = self.fake({"/database/search?type=master": {"results": [hit(500, "Artist A - Awake"), hit(600, "Artist A - Awake")]},
                       "/releases/777": {**RELEASE, "id": 777, "title": "Awake (pasted)"}})
        discogs.lookup(self.out(), "album", al)
        self.assertEqual(discogs.entry("album", al)["status"], "ambiguous")
        self.assertEqual(discogs.link("album", al, "https://www.discogs.com/release/777-Awake"), 1)
        n = len(f.reqs)
        discogs._drain(self.out())
        paths = [urllib.parse.urlsplit(r.full_url).path for r in f.reqs[n:]]
        self.assertEqual(paths, ["/releases/777"])   # no search: the pasted page decides
        i = discogs.info("album", al)
        self.assertEqual((i["type"], i["id"], i["title"], i["pinned"]), ("release", 777, "Awake (pasted)", True))
        # the background pass never replaces a pasted link with a search result
        discogs.lookup(self.out(), "album", al)
        self.assertEqual(discogs.info("album", al)["id"], 777)
        # an empty link goes back to automatic matching
        discogs.link("album", al, "")
        self.assertEqual(discogs.entry("album", al), {"status": "missing", "pinned": False})

    def test_wrong_link_rejected_through_the_api(self):
        self.build()
        al = self.ids("albums")["Awake"]
        with self.assertRaises(ValueError):
            discogs.link("album", al, "https://www.discogs.com/artist/1")
        self.assertEqual(len(discogs._prio), 0)


if __name__ == "__main__":
    unittest.main()
