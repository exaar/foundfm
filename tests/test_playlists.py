"""Playlist builder: history rules, the three templates, discovery limits, Spotify matching, Save (create once, then
replace; never a foreign playlist), scopes / reconnect, and polite networking. Every HTTP call is faked.
Run: python3 -I -m unittest discover -s tests   (from FoundFM/)"""
import csv
import json
import os
import random
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "app"))
import db  # noqa: E402
import edits  # noqa: E402
import playlists as pl  # noqa: E402
import deezer  # noqa: E402
import spotify  # noqa: E402

HEADER = ["uts", "utc_time", "artist", "artist_mbid", "album", "album_mbid", "track", "track_mbid"]
T = 1_700_000_000
DAY, YEAR = 86400, 365 * 86400


def plays(artist, track, n, last, step=DAY, mbid=""):
    """n scrobbles of one track, the newest at `last`, one `step` apart."""
    return [(last - i * step, artist, mbid, "", track) for i in range(n)]


# ---------------------------------------------------------------- fakes
class FakeWeb:
    """Deezer + ListenBrainz: artists name -> (deezer id, fans); related id -> names; top id -> [(title, credits)];
    similar mbid -> [(name, mbid, score)]; tags mbid -> [tag]."""

    def __init__(self):
        self.artists, self.related, self.top, self.similar, self.tags = {}, {}, {}, {}, {}
        self.calls, self.forced, self.always = [], [], None   # always = (host, answer): that host never recovers

    def artist(self, name, fans=5000, mbid=None, tags=(), top=None, related=()):
        i = len(self.artists) + 100
        self.artists[name] = (i, fans)
        self.top[i] = top if top is not None else [(f"{name} Song", [name]), (f"{name} Other", [name])]
        self.related[i] = list(related)
        if mbid:
            self.tags[mbid] = list(tags)
        return i

    def __call__(self, url, timeout=None):
        self.calls.append(url)
        if self.forced:
            x = self.forced.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
        if self.always and urllib.parse.urlparse(url).netloc == self.always[0]:
            return self.always[1]
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        ok = lambda d: (200, {}, json.dumps(d).encode())  # noqa: E731
        if u.netloc == "api.deezer.com":
            parts = u.path.strip("/").split("/")
            if parts == ["search", "artist"]:
                hit = self.artists.get(q["q"])
                return ok({"data": [{"id": hit[0], "name": q["q"], "nb_fan": hit[1]}] if hit else []})
            if parts[0] == "artist":
                i = int(parts[1])
                if parts[2] == "related":
                    return ok({"data": [{"id": self.artists[n][0], "name": n, "nb_fan": self.artists[n][1]}
                                        for n in self.related.get(i, []) if n in self.artists]})
                if parts[2] == "top":
                    return ok({"data": [{"title": t, "album": {"id": 9}, "contributors": [{"name": c} for c in cr]}
                                        for t, cr in self.top.get(i, [])]})
            if parts[0] == "album":
                return ok({"genres": {"data": []}})
        if u.netloc == "labs.api.listenbrainz.org":
            m = q["artist_mbids"]
            return ok([{"artist_mbid": mb, "name": n, "score": s} for n, mb, s in self.similar.get(m, [])])
        if u.netloc == "api.listenbrainz.org":
            m = q["artist_mbids"]
            return ok([{"tag": {"artist": [{"tag": t, "count": 10 - i} for i, t in enumerate(self.tags.get(m, []))]}}])
        return 404, {}, b"{}"


class FakeSpotify:
    """api.spotify.com: a catalog for search, a library, playlists (some not ours), create + replace items."""

    def __init__(self):
        self.calls, self.forced, self.down = [], [], None   # down = an OSError raised for every call
        self.catalog, self.saved = [], []
        self.playlists = {"theirs": {"owner": "someone", "items": ["spotify:track:x1"]},
                          "mine-own": {"owner": "me", "items": ["spotify:track:lib1"]}}
        self.n = 0
        self.recent = []

    def track(self, artist, title, album_type="album", album="Album", uri=None):
        t = {"uri": uri or f"spotify:track:{len(self.catalog)}", "name": title, "is_playable": True,
             "artists": [{"id": "id-" + artist, "name": artist}], "album": {"name": album, "album_type": album_type}}
        self.catalog.append(t)
        return t

    def writes(self):
        return [(m, u) for m, u, *_ in self.calls if m != "GET"]

    def __call__(self, method, url, data=None, headers=None):
        self.calls.append((method, url, data, dict(headers or {})))
        if self.forced:
            x = self.forced.pop(0)
            if isinstance(x, Exception):
                raise x
            return x
        if self.down:
            raise self.down
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        ok = lambda d, s=200: (s, {}, json.dumps(d).encode())  # noqa: E731
        p = u.path
        if p == "/api/token":
            f = dict(urllib.parse.parse_qsl(data.decode()))
            if f["grant_type"] == "refresh_token":   # Spotify may leave `scope` out of a refresh answer
                return ok({"access_token": "AT-2", "token_type": "Bearer", "expires_in": 3600})
        if p == "/v1/me":
            return ok({"id": "me"})
        if p == "/v1/search":
            ql = q["q"].lower()
            return ok({"tracks": {"items": [t for t in self.catalog
                                            if any(a["name"].lower() in ql for a in t["artists"])][:10]}})
        if p == "/v1/me/tracks":
            return ok({"items": [{"track": t} for t in self.saved], "next": None})
        if p == "/v1/me/playlists" and method == "GET":
            return ok({"items": [{"id": k, "owner": {"id": v["owner"]}} for k, v in self.playlists.items()],
                       "next": None})
        if p == "/v1/me/playlists" and method == "POST":
            self.n += 1
            pid = f"ffm{self.n}"
            self.playlists[pid] = {"owner": "me", "items": [], "body": json.loads(data)}
            return ok({"id": pid, "external_urls": {"spotify": f"https://open.spotify.com/playlist/{pid}"}}, 201)
        if p.startswith("/v1/playlists/") and p.endswith("/items"):
            pid = p.split("/")[3]
            if pid not in self.playlists:
                return ok({"error": {"status": 404, "message": "Not found"}}, 404)
            if method == "PUT":
                self.playlists[pid]["items"] = json.loads(data)["uris"]
                return ok({"snapshot_id": "s"})
            uris = self.playlists[pid]["items"]
            tracks = {t["uri"]: t for t in self.catalog}
            return ok({"items": [{"item": tracks.get(x, {"uri": x, "artists": [{"name": "Lib Artist", "id": "id-lib"}]})}
                                 for x in uris], "next": None})
        if p == "/v1/me/player/recently-played":
            return ok({"items": self.recent, "cursors": None, "limit": 50})
        return ok({"error": {"status": 404, "message": "no route"}}, 404)


class Base(unittest.TestCase):
    ROWS = []

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="foundfm-pl-test-"))
        self.saved_db = (db.DATA, db.DB_PATH, db.IDS_DB, db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV)
        db.DATA, db.DB_PATH, db.IDS_DB = self.tmp, self.tmp / "lib.db", self.tmp / "ids.db"
        db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV = self.tmp / "mb.db", self.tmp / "spotify.db", self.tmp / "in.csv"
        self.saved_ed = (edits.EDITS_DB, edits.TOKEN_FILE)
        edits.EDITS_DB, edits.TOKEN_FILE = self.tmp / "edits.db", self.tmp / "admin.token"
        self.saved_pl = (pl.PL_DB, pl._http, pl._sleep, dict(pl._last))
        self.web, self.sleeps, self.skew = FakeWeb(), [], 0.0
        self.nap_lock = threading.Lock()
        pl.PL_DB, pl._http, pl._sleep = self.tmp / "playlists.db", self.web, self.nap
        pl._last.clear()
        self.saved_dz, deezer._last[0] = deezer._last[0], 0.0
        real = time.monotonic
        clock = mock.patch.object(time, "monotonic", lambda: real() + self.skew)   # a fake sleep moves the clock
        clock.start()
        self.addCleanup(clock.stop)
        self.saved_sp = (spotify._http, spotify.CLIENT_ID, spotify._sleep, spotify._rebuild)
        self.sp = FakeSpotify()
        spotify._http, spotify.CLIENT_ID, spotify._sleep = self.sp, "test-client", self.sleeps.append
        spotify._rebuild = lambda: None
        spotify._blocked_until[0], spotify._call_last[0] = 0.0, 0.0
        self.saved_env = {k: os.environ.pop(k, None) for k in ("FOUNDFM_NO_SPOTIFY", "FOUNDFM_NO_DISCOVERY")}
        c = sqlite3.connect(db.MB_DB)
        c.executescript("CREATE TABLE mb_raw (kind TEXT, local_id INTEGER, mbid TEXT, status TEXT, data BLOB, "
                        "checked_at INTEGER); CREATE TABLE mb_genre (kind TEXT, local_id INTEGER, name TEXT, votes INTEGER)")
        c.close()
        self.load(self.ROWS)

    def tearDown(self):
        spotify.stop(5)
        db.DATA, db.DB_PATH, db.IDS_DB, db.MB_DB, db.SPOTIFY_DB, db.DEFAULT_CSV = self.saved_db
        edits.EDITS_DB, edits.TOKEN_FILE = self.saved_ed
        pl.PL_DB, pl._http, pl._sleep, last = self.saved_pl
        pl._last.clear()
        pl._last.update(last)
        deezer._last[0] = self.saved_dz
        spotify._http, spotify.CLIENT_ID, spotify._sleep, spotify._rebuild = self.saved_sp
        for k, v in self.saved_env.items():
            if v is not None:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def nap(self, s):
        with self.nap_lock:
            self.sleeps.append(s)
            self.skew += s

    def load(self, rows):
        with open(db.DEFAULT_CSV, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADER)
            for ts, ar, mbid, al, tr in sorted(rows, reverse=True):
                w.writerow([ts, "x", ar, mbid, al, "", tr, ""])
        db.build(db.DEFAULT_CSV, db.DB_PATH, [])

    def genre(self, artist, name, votes=5):
        aid = sqlite3.connect(db.DB_PATH).execute("SELECT id FROM artists WHERE name = ?", (artist,)).fetchone()[0]
        c = sqlite3.connect(db.MB_DB)
        c.execute("INSERT INTO mb_genre VALUES ('artist', ?, ?, ?)", (aid, name, votes))
        c.commit()
        c.close()

    def connect(self, scope=spotify.SCOPE):
        spotify._save_token({"access_token": "AT-1", "token_type": "Bearer", "refresh_token": "RT-1", "scope": scope,
                             "expires_at": int(time.time()) + 3600})

    def run_rules(self, rules, name="t", seed=1):
        pl.put_builder(name, "Test", rules)
        return pl.build(name, rng=random.Random(seed))

    def names(self, prev, key="track"):
        return [t[key] for t in prev["tracks"]]


# ---------------------------------------------------------------- history rules + Nostalgia
HIST = (plays("Old Band", "Golden Song", 12, T - 4 * YEAR)
        + plays("Old Band", "Golden Song (2011 Remaster)", 3, T - 4 * YEAR - 30 * DAY)
        + plays("Old Band", "Second Song", 10, T - 4 * YEAR)
        + plays("Old Band", "Third Song", 11, T - 5 * YEAR)
        + plays("Few Band", "Rare", 9, T - 4 * YEAR)
        + plays("Split Band", "Tune feat. Guest", 6, T - 6 * YEAR)
        + plays("Split Band", "Tune", 5, T - 6 * YEAR - 60 * DAY)
        + plays("Two Years", "Song", 15, T - 2 * YEAR)
        + plays("Recent Band", "Hit", 20, T)
        + plays("Recent Band", "B-side", 2, T - 100 * DAY))


class TestHistoryRules(Base):
    ROWS = HIST

    def test_nostalgia_template_thresholds_and_grouping(self):
        p = pl.build("nostalgia", rng=random.Random(3))
        got = {(t["artist"], t["track"]): t["plays"] for t in p["tracks"]}
        self.assertEqual(sum(1 for a, _ in got if a == "Old Band"), 2)     # per_artist 2 of its 3 qualifying songs
        for bad in ("Few Band", "Two Years", "Recent Band"):              # 9 plays / 2 years ago / played now
            self.assertNotIn(bad, {a for a, _ in got})
        self.assertEqual(len(got), 3)
        self.assertTrue(all(t["last_ts"] <= T - 1096 * DAY for t in p["tracks"]))
        p = self.run_rules(dict(pl.TEMPLATES["nostalgia"][1], per_artist=5, sort="plays"))
        got = {(t["artist"], t["track"]): t["plays"] for t in p["tracks"]}
        self.assertEqual(got, {("Old Band", "Golden Song"): 15,             # remaster folded in: 12 + 3
                               ("Split Band", "Tune feat. Guest"): 11,      # feat. folded in: 6 + 5
                               ("Old Band", "Third Song"): 11, ("Old Band", "Second Song"): 10})

    def test_period_last_n_days(self):
        p = self.run_rules({"days": 30})
        self.assertEqual(self.names(p), ["Hit"])

    def test_period_from_to(self):
        p = self.run_rules({"from": T - 110 * DAY, "to": T - 90 * DAY})
        self.assertEqual(self.names(p), ["B-side"])

    def test_min_and_max_plays(self):
        p = self.run_rules({"min_plays": 10, "max_plays": 12, "per_artist": 5})
        self.assertEqual(sorted(self.names(p)), ["Second Song", "Third Song", "Tune feat. Guest"])

    def test_not_played_for_n_days(self):
        p = self.run_rules({"not_played_days": 1000, "per_artist": 5})
        self.assertNotIn("Hit", self.names(p))
        self.assertNotIn("Song", self.names(p))     # Two Years: last play 730 days ago
        self.assertIn("Rare", self.names(p))

    def test_genre_include_and_exclude(self):
        self.genre("Old Band", "rock")
        self.genre("Split Band", "jazz")
        self.assertEqual(self.names(self.run_rules({"genres": ["jazz"]})), ["Tune feat. Guest"])
        p = self.run_rules({"exclude_genres": ["rock"], "per_artist": 5})
        self.assertNotIn("Old Band", self.names(p, "artist"))
        self.assertIn("Split Band", self.names(p, "artist"))

    def test_artist_include_and_exclude(self):
        p = self.run_rules({"artists": ["old band"], "per_artist": 5})
        self.assertEqual(set(self.names(p, "artist")), {"Old Band"})
        p = self.run_rules({"exclude_artists": ["Old Band", "Recent Band"], "per_artist": 5})
        self.assertFalse({"Old Band", "Recent Band"} & set(self.names(p, "artist")))

    def test_size_and_sorts(self):
        self.assertEqual(len(self.run_rules({"size": 2, "per_artist": 5})["tracks"]), 2)
        self.assertEqual(self.names(self.run_rules({"sort": "plays", "per_artist": 5}))[0], "Hit")
        self.assertEqual(self.names(self.run_rules({"sort": "recent", "per_artist": 5}))[:2], ["Hit", "B-side"])
        self.assertEqual(self.names(self.run_rules({"sort": "oldest", "per_artist": 5}))[0], "Tune feat. Guest")
        a = self.names(self.run_rules({"sort": "shuffle", "per_artist": 5}, seed=7))
        b = self.names(self.run_rules({"sort": "shuffle", "per_artist": 5}, seed=7))
        self.assertEqual(a, b)
        self.assertEqual(sorted(a), sorted(self.names(self.run_rules({"sort": "plays", "per_artist": 5}))))

    def test_rule_artists_come_with_their_library_ids(self):
        name = self.names(self.run_rules({"mode": "history"}), "artist")[0]
        pl.put_builder("mine", "Mine", {"exclude_artists": [name, "Nobody, The Unknown"]})
        o = pl.overview()
        mine = next(b for b in o["builders"] if b["name"] == "mine")
        self.assertEqual(mine["rules"]["exclude_artists"], [name, "Nobody, The Unknown"])   # a comma does not split a name
        self.assertEqual(list(o["artists"]), [name])

    def test_bad_rules_are_refused(self):
        for bad in ({"mode": "x"}, {"sort": "x"}, {"size": "lots"}, {"min_plays": -1}):
            with self.assertRaises(pl.Bad):
                pl.validate(bad)
        with self.assertRaises(pl.Bad):
            pl.put_builder("Bad Name!", "x", {})

    def test_templates_ship_and_reset(self):
        names = [b["name"] for b in pl.builders()]
        self.assertEqual(names[:3], ["new-artists", "discovery", "nostalgia"])
        pl.put_builder("nostalgia", "Mine", {"min_plays": 3})
        pl.delete_builder("nostalgia")
        b = {x["name"]: x for x in pl.builders()}["nostalgia"]
        self.assertEqual((b["title"], b["rules"]["min_plays"], b["rules"]["not_played_days"]), ("Nostalgia", 10, 1096))


# ---------------------------------------------------------------- discovery
DISC = (plays("Seed One", "S1", 30, T, mbid="m-seed1") + plays("Seed Two", "S2", 20, T, mbid="m-seed2")
        + plays("Alpha feat. Beta", "Duet", 1, T - 10 * DAY) + plays("Known Band", "K", 1, T - 20 * DAY))


class DiscoverBase(Base):
    ROWS = DISC

    def setUp(self):
        super().setUp()
        w = self.web
        names1 = [f"New A{i}" for i in range(1, 7)]
        names2 = [f"New B{i}" for i in range(1, 7)]
        for n in names1:
            w.artist(n, mbid="m-" + n, tags=["rock"])
        for n in names2:
            w.artist(n, mbid="m-" + n, tags=["pop"])
        w.artist("Beta", mbid="m-beta")
        w.artist("Known Band", mbid="m-known")
        w.artist("Featuring Known", top=[("Duet", ["Featuring Known", "Known Band"])])
        w.artist("Seed One", fans=10 ** 6, related=["Featuring Known"] + names1)
        w.artist("Seed Two", fans=10 ** 6, related=names2)
        w.similar["m-seed1"] = [("Beta", "m-beta", 1.0), ("Known Band", "m-known", .9)] + [
            (n, "m-" + n, .8 - i / 20) for i, n in enumerate(names1)]
        w.similar["m-seed2"] = [(n, "m-" + n, .8 - i / 20) for i, n in enumerate(names2)]

    def disc(self, **rules):
        base = {"mode": "discover", "per_artist": 1, "min_fans": 0, "size": 40}
        return self.run_rules(dict(base, **rules))


class TestDiscover(DiscoverBase):
    def test_zero_scrobble_filter_includes_feat_coartists(self):
        p = self.disc(artists=["Seed One", "Seed Two"], per_seed=20)
        got = set(self.names(p, "artist"))
        self.assertTrue(got)
        self.assertNotIn("Beta", got)              # credited in "Alpha feat. Beta"
        self.assertNotIn("Known Band", got)
        self.assertNotIn("Featuring Known", got)   # its top track credits a known artist
        self.assertFalse(got & {"Seed One", "Seed Two"})

    def test_one_track_per_artist_and_three_per_seed(self):
        p = self.disc(artists=["Seed One"], per_seed=3)
        self.assertEqual(len(p["tracks"]), 3)
        self.assertEqual(len(set(self.names(p, "artist"))), 3)
        self.assertTrue(all(t["seed"] == "Seed One" for t in p["tracks"]))

    def test_covers_only_for_albums_of_a_preview(self):
        p = self.disc(artists=["Seed One"], per_seed=3)
        self.assertEqual({t["dz_album"] for t in p["tracks"]}, {9})
        self.assertTrue(pl.has_cover(9))
        self.assertFalse(pl.has_cover(10))

    def test_six_per_genre(self):
        for i in range(7, 12):
            self.web.artist(f"New A{i}", mbid=f"m-New A{i}", tags=["rock"])
            self.web.similar["m-seed1"].append((f"New A{i}", f"m-New A{i}", .2))
        p = self.disc(artists=["Seed One", "Seed Two"], per_seed=20, per_genre=6)
        genres = [t["genres"][0] for t in p["tracks"]]
        self.assertEqual(genres.count("rock"), 6)
        self.assertEqual(genres.count("pop"), 6)

    def test_new_artists_template_defaults(self):
        r = pl._row(pl._db(), "new-artists")["rules"]
        self.assertEqual((r["mode"], r["per_artist"], r["per_seed"], r["per_genre"], r["no_repeat_weeks"], r["seeds"]),
                         ("discover", 1, 3, 6, 8, 45))
        self.assertTrue(30 <= r["size"] <= 40)
        self.assertIn("podcast", r["exclude_genres"])

    def test_taste_weights_and_seed_draw(self):
        lib = db.connect()
        try:
            t = pl.taste(lib, pl.validate({}), T)
            self.assertEqual(t[0][1], "Seed One")
            self.assertAlmostEqual(sum(x[2] for x in t), 1.0, places=6)   # 40 % + 35 % + 25 %
            r = pl.validate({"seeds": 3})
            self.assertEqual(len(pl.pick_seeds(lib, r, random.Random(1), T, {})), 4)   # top 10 always kept
        finally:
            lib.close()

    def test_noise_seeds_and_candidates_are_skipped(self):
        self.load(DISC + plays("The Daily Podcast", "Ep 1", 50, T))
        self.web.artist("Sleep Sounds Podcast", mbid="m-noise")
        self.web.similar["m-seed1"].insert(0, ("Sleep Sounds Podcast", "m-noise", 1.0))
        lib = db.connect()
        try:
            seeds = [s[1] for s in pl.pick_seeds(lib, pl.validate({}), random.Random(1), T, {})]
        finally:
            lib.close()
        self.assertNotIn("The Daily Podcast", seeds)
        p = self.disc(artists=["Seed One"], per_seed=10)
        self.assertNotIn("Sleep Sounds Podcast", self.names(p, "artist"))

    def test_eight_week_no_repeat(self):
        self.connect()
        for n in [f"New A{i}" for i in range(1, 7)] + [f"New B{i}" for i in range(1, 7)]:
            self.sp.track(n, f"{n} Song")
        pl.put_builder("na", "NA", {"mode": "discover", "per_artist": 1, "min_fans": 0, "no_repeat_weeks": 8,
                                    "artists": ["Seed One"], "per_seed": 3})
        first = set(self.names(pl.build("na", rng=random.Random(1)), "artist"))
        pl.save("na")
        second = set(self.names(pl.build("na", rng=random.Random(1)), "artist"))
        self.assertEqual(len(first), 3)
        self.assertTrue(second and not first & second)
        c = sqlite3.connect(pl.PL_DB)
        c.execute("UPDATE shown SET ts = ts - 9 * 7 * 86400")
        c.commit()
        c.close()
        third = set(self.names(pl.build("na", rng=random.Random(1)), "artist"))
        self.assertEqual(third, first)

    def test_spotify_library_artists_count_as_known(self):
        self.connect()
        for n in [f"New A{i}" for i in range(1, 7)]:
            self.sp.track(n, f"{n} Song")
        self.sp.saved = [self.sp.track("New A1", "Saved One")]
        self.sp.catalog.append({"uri": "spotify:track:lib1", "name": "In My Playlist", "album": {},
                                "artists": [{"id": "id-New A2", "name": "New A2"}]})
        p = self.disc(artists=["Seed One"], per_seed=10)
        got = set(self.names(p, "artist"))
        self.assertTrue(got)
        self.assertFalse(got & {"New A1", "New A2"})
        listed = [u for m, u, *_ in self.sp.calls if "/playlists/" in u and u.endswith("/items?limit=100")]
        self.assertTrue(any("/mine-own/" in u for u in listed))
        self.assertFalse(any("/theirs/" in u for u in listed))   # someone else's playlist is not "my library"

    def test_without_sources_history_still_works(self):
        os.environ["FOUNDFM_NO_DISCOVERY"] = "1"
        try:
            p = self.disc(artists=["Seed One"])
        finally:
            del os.environ["FOUNDFM_NO_DISCOVERY"]
        self.assertEqual(p["tracks"], [])
        self.assertTrue(any("switched off" in n for n in p["notes"]))
        self.assertEqual(self.web.calls, [])
        self.assertTrue(pl.build("nostalgia")["rules"])


class TestDiscoveryTemplate(DiscoverBase):
    def test_fan_range_two_hops_and_no_overlap_with_new_artists(self):
        w = self.web
        w.artists["New A1"] = (w.artists["New A1"][0], 2_000_000)     # too big
        w.artists["New A2"] = (w.artists["New A2"][0], 50)            # empty profile
        w.artist("Deep One", fans=4000, mbid="m-deep", tags=["shoegaze"])
        w.similar["m-New A3"] = [("Deep One", "m-deep", 1.0)]          # only reachable in two steps
        w.similar["m-seed1"] = [(n, "m-" + n, s) for n, s in (("New A3", .9), ("New A4", .8), ("New A1", .7),
                                                               ("New A2", .6), ("New A5", .5))]
        w.related[w.artists["Seed One"][0]] = []
        pl.put_builder("new-artists", "New artists", dict(pl.TEMPLATES["new-artists"][1], artists=["Seed One"],
                                                          min_fans=0, per_seed=1))
        na = pl.build("new-artists", rng=random.Random(2))
        na_artists = set(self.names(na, "artist"))
        self.assertEqual(len(na_artists), 1)
        rules = dict(pl.TEMPLATES["discovery"][1], artists=["Seed One"], per_seed=10)
        pl.put_builder("discovery", "Discovery", rules)
        d = pl.build("discovery", rng=random.Random(2))
        got = set(self.names(d, "artist"))
        self.assertIn("Deep One", got)
        self.assertFalse(got & {"New A1", "New A2"})                    # 2,000,000 and 50 fans
        self.assertFalse(got & na_artists)
        self.assertTrue(all(200 <= t["fans"] <= 50000 for t in d["tracks"]))
        r = pl.validate(pl.TEMPLATES["discovery"][1])
        self.assertEqual((r["max_fans"], r["min_fans"], r["hops"], r["per_artist"], r["no_repeat_weeks"],
                          r["avoid_builders"]), (50000, 200, 2, 1, 8, ["new-artists"]))

    def test_discovery_without_new_artists_preview_says_so(self):
        pl.put_builder("discovery", "Discovery", dict(pl.TEMPLATES["discovery"][1], artists=["Seed One"]))
        p = pl.build("discovery", rng=random.Random(1))
        self.assertTrue(any("new-artists" in n for n in p["notes"]))


# ---------------------------------------------------------------- names and Spotify matching
class TestNames(unittest.TestCase):
    def test_artist_keys(self):
        self.assertEqual(pl.artist_keys("Alpha feat. Beta"), {"alphafeatbeta", "alpha", "beta"})
        self.assertIn("beyonce", pl.artist_keys("Beyoncé & Jay-Z"))
        self.assertEqual(pl.artist_key("The Beatles"), pl.artist_key("beatles"))
        self.assertEqual(pl.artist_key("Кино"), "kino")

    def test_track_core(self):
        for t in ("Song (2011 Remaster)", "Song - Remastered 2009", "Song (Live)", "Song feat. X", "Song [Radio Edit]",
                  "07 - Song", "Song - Live at Wembley"):
            self.assertEqual(pl.track_core(t), "Song", t)
        self.assertEqual(pl.track_core("Live and Let Die"), "Live and Let Die")


class TestMatching(Base):
    def item(self, artist, title, album_type="album", album="Album"):
        return {"uri": "u", "name": title, "artists": [{"name": artist}], "album": {"name": album, "album_type": album_type}}

    def test_rejects_karaoke_cover_tribute(self):
        for title, album in (("Numb (Karaoke Version)", "Album"), ("Numb", "A Tribute to Linkin Park"),
                             ("Numb - Cover", "Album"), ("Numb (In the Style of Linkin Park)", "Hits")):
            self.assertIsNone(pl.score("Linkin Park", "Numb", self.item("Linkin Park", title, album=album)), title)
        self.assertIsNone(pl.score("Linkin Park", "Numb", self.item("Karaoke Stars", "Numb")))
        self.assertIsNotNone(pl.score("Linkin Park", "Numb", self.item("Linkin Park", "Numb")))

    def test_prefers_original_over_live_remix_compilation(self):
        orig = pl.score("A", "Song", self.item("A", "Song"))[0]
        for alt in (self.item("A", "Song - Live"), self.item("A", "Song (Remix)"), self.item("A", "Song", "compilation")):
            self.assertLess(pl.score("A", "Song", alt)[0], orig)
        self.assertGreaterEqual(pl.score("A", "Song (Live)", self.item("A", "Song (Live)"))[0], orig)

    def test_search_picks_original_and_caches(self):
        self.connect()
        self.sp.track("Linkin Park", "Numb (Karaoke)")
        self.sp.track("Linkin Park", "Numb - Live", album_type="album")
        good = self.sp.track("Linkin Park", "Numb")
        c = pl._db()
        try:
            self.assertEqual(pl.find_track(c, "Linkin Park", "Numb")["uri"], good["uri"])
            n = len(self.sp.calls)
            self.assertEqual(pl.find_track(c, "Linkin Park", "Numb (2003 Remaster)")["uri"], good["uri"])
            self.assertEqual(len(self.sp.calls), n)        # same artist + core title: from the cache
            self.assertIsNone(pl.find_track(c, "Nobody", "Nothing"))
            n = len(self.sp.calls)
            self.assertIsNone(pl.find_track(c, "Nobody", "Nothing"))
            self.assertEqual(len(self.sp.calls), n)        # "not on Spotify" is cached too
        finally:
            c.close()


# ---------------------------------------------------------------- saving
class TestSave(Base):
    ROWS = HIST

    def setUp(self):
        super().setUp()
        self.connect()
        for a, t in (("Old Band", "Golden Song"), ("Old Band", "Second Song"), ("Old Band", "Third Song"),
                     ("Split Band", "Tune"), ("Recent Band", "Hit")):
            self.sp.track(a, t)

    def test_create_then_replace_same_playlist(self):
        pl.build("nostalgia", rng=random.Random(1))
        r1 = pl.save("nostalgia")
        self.assertTrue(r1["created"])
        self.assertEqual(sum(1 for m, u in self.sp.writes() if m == "POST"), 1)
        body = self.sp.playlists[r1["playlist_id"]]["body"]
        self.assertEqual((body["name"], body["public"]), ("Nostalgia", False))
        self.sp.track("Few Band", "Rare")
        pl.put_builder("nostalgia", "Nostalgia", dict(pl.TEMPLATES["nostalgia"][1], min_plays=9))
        pl.build("nostalgia", rng=random.Random(1))
        r2 = pl.save("nostalgia")
        self.assertFalse(r2["created"])
        self.assertEqual(r2["playlist_id"], r1["playlist_id"])
        self.assertEqual(sum(1 for m, u in self.sp.writes() if m == "POST"), 1)       # no second playlist
        self.assertEqual(len(self.sp.playlists[r1["playlist_id"]]["items"]), r2["tracks"])
        self.assertEqual(pl._row(pl._db(), "nostalgia")["playlist_url"],
                         f"https://open.spotify.com/playlist/{r1['playlist_id']}")

    def test_never_touches_a_playlist_it_did_not_create(self):
        before = json.dumps({k: v["items"] for k, v in self.sp.playlists.items()}, sort_keys=True)
        c = pl._db()
        c.execute("UPDATE builders SET playlist_id = 'mine-own' WHERE name = 'nostalgia'")   # e.g. a hand-edited db
        c.commit()
        with self.assertRaises(spotify.SpotifyError):
            pl._replace_items(c, "theirs", ["spotify:track:1"])
        c.close()
        pl.build("nostalgia", rng=random.Random(1))
        r = pl.save("nostalgia")
        self.assertTrue(r["created"])
        self.assertNotIn(r["playlist_id"], ("theirs", "mine-own"))
        written = {u.split("/")[5] for m, u in self.sp.writes() if "/playlists/" in u}
        self.assertEqual(written, {r["playlist_id"]})
        after = {k: v["items"] for k, v in self.sp.playlists.items() if k in ("theirs", "mine-own")}
        self.assertEqual(json.dumps(after, sort_keys=True), before)
        self.assertFalse(any("/me/tracks" in u for m, u in self.sp.writes()))           # Liked Songs untouched

    def test_playlist_deleted_by_the_user_is_created_again(self):
        pl.build("nostalgia", rng=random.Random(1))
        first = pl.save("nostalgia")["playlist_id"]
        del self.sp.playlists[first]
        r = pl.save("nostalgia")
        self.assertTrue(r["created"])
        self.assertNotEqual(r["playlist_id"], first)

    def test_save_needs_a_preview_with_matches(self):
        with self.assertRaises(pl.Bad):
            pl.save("nostalgia")
        self.sp.catalog.clear()
        p = pl.build("nostalgia", rng=random.Random(1))
        self.assertEqual(p["tracks"], [])
        self.assertTrue(p["unmatched"])       # shown in the preview as "not on Spotify"
        with self.assertRaises(pl.Bad):
            pl.save("nostalgia")

    def test_no_post_retry_on_server_error(self):
        pl.build("nostalgia", rng=random.Random(1))
        self.sp.forced = [(200, {}, b'{"id":"me"}'), (502, {}, b'{"error":{"status":502,"message":"Bad gateway"}}')]
        with self.assertRaises(spotify.SpotifyError):
            pl.save("nostalgia")
        self.assertEqual(sum(1 for m, u in self.sp.writes() if m == "POST"), 1)

    def test_no_connection_on_post_is_one_post_and_an_error(self):
        pl.build("nostalgia", rng=random.Random(1))
        self.sp.forced = [(200, {}, b'{"id":"me"}'), urllib.error.URLError("network down")]
        with self.assertRaises(spotify.NetworkError) as e:
            pl.save("nostalgia")
        self.assertIn("no connection", str(e.exception))
        self.assertEqual(sum(1 for m, u in self.sp.writes() if m == "POST"), 1)       # never repeated
        self.assertIsNone(pl._row(pl._db(), "nostalgia")["playlist_id"])


# ---------------------------------------------------------------- scopes / reconnect
class TestScopes(Base):
    ROWS = HIST

    def test_old_token_asks_to_reconnect_and_still_scrobbles(self):
        self.connect(scope="user-read-recently-played")
        self.assertEqual(set(spotify.missing_scopes()), set(spotify.PLAYLIST_SCOPES))
        self.assertEqual(set(spotify.status()["scopes_missing"]), set(spotify.PLAYLIST_SCOPES))
        o = pl.overview()["spotify"]
        self.assertTrue(o["search"])
        self.assertFalse(o["save"])
        self.assertIn("reconnect", o["why"])
        pl.build("nostalgia")
        with self.assertRaises(spotify.SpotifyError) as e:
            pl.save("nostalgia")
        self.assertIn("reconnect", str(e.exception))
        self.assertEqual(self.sp.writes(), [])
        # the scrobble poller keeps working with that token
        self.sp.recent = [{"played_at": "2023-11-14T22:13:20.000Z", "track": {
            "type": "track", "name": "Hit", "duration_ms": 200000, "uri": "spotify:track:h",
            "artists": [{"name": "Recent Band", "uri": "spotify:artist:r"}], "album": {"name": "A", "uri": "spotify:album:a"}}}]
        self.assertEqual(spotify.poll_once(), 1)

    def test_refresh_without_scope_keeps_the_old_grant(self):
        spotify._save_token({"access_token": "AT-1", "token_type": "Bearer", "refresh_token": "RT-1",
                             "scope": "user-read-recently-played", "expires_at": 0})
        spotify._access_token()   # expired: refreshes; the answer has no `scope`
        self.assertEqual(spotify._load_token()["scope"], "user-read-recently-played")
        self.assertTrue(spotify.missing_scopes())

    def test_new_login_asks_for_playlist_scopes(self):
        url = urllib.parse.urlparse(spotify.connect_url())
        scope = dict(urllib.parse.parse_qsl(url.query))["scope"].split()
        self.assertTrue(set(spotify.PLAYLIST_SCOPES) <= set(scope))
        self.assertIn("user-read-recently-played", scope)
        self.connect()
        self.assertEqual(spotify.missing_scopes(), [])


# ---------------------------------------------------------------- politeness
class TestPoliteness(Base):
    def test_gap_cache_and_backoff_for_free_sources(self):
        pl._db().close()
        with pl.Net() as net:
            now = time.monotonic()
            with mock.patch.object(time, "monotonic", lambda: now):
                net.get(f"{pl.DEEZER}/artist/1/top?limit=10")
                net.get(f"{pl.DEEZER}/artist/2/top?limit=10")
            self.assertEqual(self.sleeps, [0.25])                     # Deezer: >= 0.25 s apart
            n = len(self.web.calls)
            net.get(f"{pl.DEEZER}/artist/1/top?limit=10")
            self.assertEqual(len(self.web.calls), n)                  # cached
            self.sleeps.clear()
            self.web.forced = [(429, {"Retry-After": "7"}, b""), (503, {}, b""),
                               (200, {}, b'{"error":{"code":4,"message":"Quota limit exceeded"}}'),
                               (200, {}, b'{"data":[]}')]
            self.assertEqual(net.get(f"{pl.DEEZER}/artist/3/top?limit=10"), {"data": []})
            backoffs = [s for s in self.sleeps if s >= 1.5]
            self.assertAlmostEqual(backoffs[0], 7.0, delta=0.5)       # Retry-After honoured
            self.assertEqual(len(backoffs), 3)                        # 429, 503, quota: each waited
            self.assertEqual(backoffs[1:], sorted(backoffs[1:]))      # growing
            self.web.forced = [(503, {}, b"")] * 5
            with self.assertRaises(pl.SourceError):
                net.get(f"{pl.LB_API}/metadata/artist/?inc=tag&artist_mbids=x")
            net.requests = pl.MAX_REQUESTS
            with self.assertRaises(pl.SourceError):
                net.get(f"{pl.DEEZER}/artist/99/top?limit=10")

    def test_spotify_calls_paced_retried_and_blocked(self):
        self.connect()
        spotify._call_last[0] = time.monotonic()
        spotify.api_call("GET", "/me")
        self.assertTrue(self.sleeps and 0 < self.sleeps[0] <= spotify.CALL_GAP)   # paced
        self.sleeps.clear()
        self.sp.forced = [(429, {"Retry-After": "3"}, b""), (500, {}, b""), (200, {}, b'{"id":"me"}')]
        self.assertEqual(spotify.api_call("GET", "/me")["id"], "me")
        self.assertIn(3, self.sleeps)                                # short Retry-After waited
        self.assertIn(2, self.sleeps)                                # 5xx back-off
        self.sp.forced = [(429, {"Retry-After": "120"}, b"")]
        with self.assertRaises(spotify.RateLimited):
            spotify.api_call("GET", "/me")
        n = len(self.sp.calls)
        with self.assertRaises(spotify.RateLimited):
            spotify.api_call("GET", "/me")
        self.assertEqual(len(self.sp.calls), n)                      # nothing sent until Spotify's deadline

    def test_rate_limit_during_build_stops_searching(self):
        self.load(HIST)
        self.connect()
        self.sp.forced = [(429, {"Retry-After": "600"}, b"")]
        p = pl.build("nostalgia", rng=random.Random(1))
        self.assertEqual(len([u for m, u, *_ in self.sp.calls if "/search" in u]), 1)
        self.assertTrue(any("paused" in n for n in p["notes"]))

    def test_no_connection_to_spotify_still_previews(self):
        self.load(HIST)
        self.connect()
        self.sp.down = TimeoutError("timed out")
        p = pl.build("nostalgia", rng=random.Random(1))
        self.assertEqual(p["tracks"], [])
        self.assertEqual({t["artist"] for t in p["unmatched"]}, {"Old Band", "Split Band"})   # shown as "not found"
        self.assertTrue(any("cannot be reached" in n for n in p["notes"]))
        searches = [u for m, u, *_ in self.sp.calls if "/search" in u]
        self.assertEqual(len(searches), pl.NET_FAILS * 4)          # 4 tries per search, then searching stops
        self.assertTrue({2, 4, 8} <= set(self.sleeps) and max(self.sleeps) <= 8)   # back-off between the tries
        self.sp.down = urllib.error.URLError("network down")
        with self.assertRaises(spotify.NetworkError):
            spotify.api_call("GET", "/me")

    def test_failing_source_is_left_out_of_the_build(self):
        for i in range(30):
            self.web.artist(f"New {i}", mbid=f"m-new{i}")
        self.web.similar["m-seed"] = [(f"New {i}", f"m-new{i}", 1 - i / 40) for i in range(30)]
        self.load(plays("Seed", "S", 30, T, mbid="m-seed"))
        self.web.always = ("api.deezer.com", (503, {}, b""))
        p = self.run_rules({"mode": "discover", "artists": ["Seed"], "hops": 2, "per_seed": 40, "min_fans": 0})
        deezer = [u for u in self.web.calls if "api.deezer.com" in u]
        self.assertLessEqual(len(deezer), pl.NET_FAILS * 5)        # 3 URLs x 5 tries, then Deezer is left out
        self.assertLessEqual(sum(self.sleeps), 180)
        self.assertEqual(p["tracks"], [])
        self.assertTrue(any("left out of this build" in n for n in p["notes"]))
        self.assertGreater(len([u for u in self.web.calls if "listenbrainz" in u]), 1)   # the other source still asked

    def test_spotify_off_means_no_calls(self):
        self.load(HIST)
        self.connect()
        os.environ["FOUNDFM_NO_SPOTIFY"] = "1"
        try:
            p = pl.build("nostalgia")
            with self.assertRaises(spotify.SpotifyError):
                pl.save("nostalgia")
        finally:
            del os.environ["FOUNDFM_NO_SPOTIFY"]
        self.assertTrue(p["tracks"])
        self.assertEqual(self.sp.calls, [])


# ---------------------------------------------------------------- HTTP API
class TestApi(Base):
    ROWS = HIST

    def setUp(self):
        super().setUp()
        import server
        self.server = server
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.saved_port = server.PORT
        server.PORT = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.server.PORT = self.saved_port
        super().tearDown()

    def req(self, method, path, body=None, token=None, host=None):
        h = {"Content-Type": "application/json"}
        if token:
            h["X-Admin-Token"] = token
        if host:
            h["Host"] = host
        r = urllib.request.Request(f"http://127.0.0.1:{self.server.PORT}{path}", method=method, headers=h,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=30) as x:
                return x.status, json.loads(x.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_writes_need_the_admin_token(self):
        self.connect()
        for p in ("put", "delete", "build", "save"):
            s, d = self.req("POST", f"/api/admin/playlists/{p}", {"name": "nostalgia", "title": "x", "rules": {}})
            self.assertEqual(s, 403, p)
        self.assertEqual(self.sp.calls, [])
        s, _ = self.req("GET", "/api/admin/playlists", host="evil.example")
        self.assertEqual(s, 403)
        tok = edits.token()
        s, d = self.req("GET", "/api/admin/playlists")
        self.assertEqual(s, 200)
        self.assertEqual([b["name"] for b in d["builders"]][:3], ["new-artists", "discovery", "nostalgia"])
        s, d = self.req("POST", "/api/admin/playlists/build", {"name": "nostalgia"}, token=tok)
        self.assertEqual(s, 200)
        for _ in range(100):
            s, d = self.req("GET", "/api/admin/playlists/preview?name=nostalgia")
            if not d["job"]["running"]:
                break
            time.sleep(0.05)
        self.assertIsNone(d["job"]["error"])
        self.assertEqual(d["preview"]["name"], "nostalgia")
        self.assertEqual(d["preview"]["tracks"], [])          # connected, but nothing of it is on this fake Spotify
        self.assertEqual({t["artist"] for t in d["preview"]["unmatched"]}, {"Old Band", "Split Band"})
        s, d = self.req("POST", "/api/admin/playlists/put", {"name": "x y", "title": "t", "rules": {}}, token=tok)
        self.assertEqual((s, "name" in d["error"]), (400, True))


if __name__ == "__main__":
    unittest.main()
