"""FoundFM: build the SQLite library from a Last.fm CSV export, replaying the edit log on top.

The CSV is never touched. Edits live in data/edits.db as a log of operations that reference entities by
stable *keys* (normalised names), not row ids. `build()` loads the CSV, adds the Spotify plays (data/spotify.db,
if any) that are not already in the CSV, replays the active operations in order, then writes foundfm.db. Entity
ids come from a persistent map (data/ids.db), so everything keyed by id elsewhere (MusicBrainz data, cached
images) survives a rebuild, a merge and an undo.
"""
import bisect
import csv
import os
import re
import sqlite3
import sys
import time
import unicodedata
from pathlib import Path

import config

ROOT, DATA = config.ROOT, config.DATA
DB_PATH = DATA / "foundfm.db"
IDS_DB = DATA / "ids.db"
MB_DB = DATA / "mb.db"
DG_DB = DATA / "discogs.db"
DZ_DB = DATA / "deezer.db"
SPOTIFY_DB = DATA / "spotify.db"
DEFAULT_CSV = config.csv_path()
SEP = "\x1f"
SAME_PLAY_SECONDS = 180  # two sources reporting the same artist + track this close together = one play

SCHEMA = """
CREATE TABLE artists (id INTEGER PRIMARY KEY, name TEXT NOT NULL, key TEXT NOT NULL UNIQUE, mbid TEXT);
CREATE TABLE albums  (id INTEGER PRIMARY KEY, artist_id INTEGER NOT NULL, name TEXT NOT NULL, key TEXT NOT NULL, mbid TEXT,
                      UNIQUE(artist_id, key));
CREATE TABLE tracks  (id INTEGER PRIMARY KEY, artist_id INTEGER NOT NULL, name TEXT NOT NULL, key TEXT NOT NULL, mbid TEXT,
                      UNIQUE(artist_id, key));
CREATE TABLE scrobbles (id INTEGER PRIMARY KEY, ts INTEGER NOT NULL, artist_id INTEGER NOT NULL,
                        album_id INTEGER, track_id INTEGER NOT NULL);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE sources (scrobble_id INTEGER PRIMARY KEY, source TEXT NOT NULL);
CREATE INDEX ix_s_ts ON scrobbles(ts);
CREATE INDEX ix_s_artist ON scrobbles(artist_id, ts);
CREATE INDEX ix_s_album ON scrobbles(album_id, ts);
CREATE INDEX ix_s_track ON scrobbles(track_id, ts);
"""

# data/discogs.db (app/discogs.py): the Discogs fallback. Here because connect() attaches it as `dg`.
DG_SCHEMA = """
CREATE TABLE IF NOT EXISTS dg_raw (kind TEXT NOT NULL, local_id INTEGER NOT NULL, dgtype TEXT, dgid INTEGER,
    status TEXT NOT NULL, data TEXT, checked_at INTEGER NOT NULL, PRIMARY KEY (kind, local_id));
CREATE TABLE IF NOT EXISTS dg_pin (kind TEXT NOT NULL, local_id INTEGER NOT NULL, dgtype TEXT NOT NULL,
    dgid INTEGER NOT NULL, set_at INTEGER NOT NULL, PRIMARY KEY (kind, local_id));
CREATE TABLE IF NOT EXISTS track_len (track_id INTEGER PRIMARY KEY, length_ms INTEGER NOT NULL, album_id INTEGER,
    checked_at INTEGER NOT NULL);
"""

# data/deezer.db (app/deezer.py): the last fallback, attached as `dz`.
DZ_SCHEMA = """
CREATE TABLE IF NOT EXISTS dz_raw (kind TEXT NOT NULL, local_id INTEGER NOT NULL, dzid INTEGER, status TEXT NOT NULL,
    data TEXT, checked_at INTEGER NOT NULL, PRIMARY KEY (kind, local_id));
CREATE TABLE IF NOT EXISTS dz_pin (kind TEXT NOT NULL, local_id INTEGER NOT NULL, dzid INTEGER NOT NULL,
    set_at INTEGER NOT NULL, PRIMARY KEY (kind, local_id));
CREATE TABLE IF NOT EXISTS dz_hint (artist_id INTEGER PRIMARY KEY, dzid INTEGER, better INTEGER, track TEXT,
    checked_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS track_len (track_id INTEGER PRIMARY KEY, length_ms INTEGER NOT NULL, album_id INTEGER,
    checked_at INTEGER NOT NULL);
"""


def norm(s: str) -> str:
    return " ".join((s or "").split()).casefold()


def fold(s) -> str:
    """Search form of a name: Unicode case folding (SQLite's lower() and LIKE only fold ASCII), NFKC, and ё -> е because most people type е."""
    return unicodedata.normalize("NFKC", s or "").casefold().replace("ё", "е")


def connect():
    """Read-only connection to the library, with the MusicBrainz database attached as `mb`, the Discogs one as `dg`
    and the Deezer one as `dz` (empty stand-ins when never used, so queries need no special case)."""
    c = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
    c.row_factory = sqlite3.Row
    c.create_function("fold", 1, fold, deterministic=True)
    c.execute(f"ATTACH DATABASE 'file:{MB_DB.as_posix()}?mode=ro' AS mb")
    if DG_DB.exists():
        c.execute(f"ATTACH DATABASE 'file:{DG_DB.as_posix()}?mode=ro' AS dg")
    else:
        c.execute("ATTACH DATABASE ':memory:' AS dg")
        c.executescript(DG_SCHEMA.replace("EXISTS ", "EXISTS dg."))
    if DZ_DB.exists():
        c.execute(f"ATTACH DATABASE 'file:{DZ_DB.as_posix()}?mode=ro' AS dz")
    else:
        c.execute("ATTACH DATABASE ':memory:' AS dz")
        c.executescript(DZ_SCHEMA.replace("EXISTS ", "EXISTS dz."))
    return c


# ---------------------------------------------------------------- in-memory library
class Lib:
    """rows: [ts, artist_key, album_key|None, track_key, source|None] (mutable lists; source None = the CSV).
    artists: ak -> [name, mbid]; albums: (ak, alk) -> [name, mbid]; tracks: (ak, tk) -> [name, mbid]."""

    def __init__(self):
        self.rows, self.artists, self.albums, self.tracks = [], {}, {}, {}
        self.skipped = 0


def _add(lib, ts, artist, album, track, source=None, artist_mbid=None, album_mbid=None, track_mbid=None):
    """Add one scrobble. Names are already whitespace-collapsed; the first spelling of a key wins."""
    ak, tk = norm(artist), norm(track)
    a = lib.artists.get(ak)
    if a is None:
        lib.artists[ak] = [artist, artist_mbid or None]
    elif not a[1] and artist_mbid:
        a[1] = artist_mbid
    if (ak, tk) not in lib.tracks:
        lib.tracks[(ak, tk)] = [track, track_mbid or None]
    alk = None
    if album:
        alk = norm(album)
        al = lib.albums.get((ak, alk))
        if al is None:
            lib.albums[(ak, alk)] = [album, album_mbid or None]
        elif not al[1] and album_mbid:
            al[1] = album_mbid
    lib.rows.append([ts, ak, alk, tk, source])


def load_csv(csv_path: Path) -> Lib:
    lib = Lib()
    with open(csv_path, encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            try:
                ts = int(r["uts"])
            except (KeyError, ValueError):
                lib.skipped += 1
                continue
            artist = " ".join((r.get("artist") or "").split())
            track = " ".join((r.get("track") or "").split())
            album = " ".join((r.get("album") or "").split())
            if not artist or not track:
                lib.skipped += 1
                continue
            _add(lib, ts, artist, album, track, None, r.get("artist_mbid"), r.get("album_mbid"), r.get("track_mbid"))
    return lib


# ---------------------------------------------------------------- other sources (Spotify)
_FEAT = re.compile(r"\s*[\(\[]?\s*(feat\.?|ft\.?|featuring)\b.*$", re.I)


def play_key(artist, track):
    """Looser key used only to recognise the same play reported by two sources: letters and digits only,
    and the track without "feat. ..." (scrobblers spell featured artists differently)."""
    a = re.sub(r"[^\w]+", "", (artist or "").casefold())
    t = re.sub(r"[^\w]+", "", _FEAT.sub("", track or "").casefold())
    return a, t


def drop_same_plays(kept, incoming, window=SAME_PLAY_SECONDS):
    """kept: [(ts, play_key)]; incoming: [(lo, hi, play_key, item)] where the incoming play's time is somewhere in
    [lo, hi] (a point when lo == hi). -> the incoming items that are not a play already in `kept`.
    A pair matches when the gap between the kept time and [lo, hi] is at most `window` seconds. One to one, smallest
    gap first (then nearest to lo): each kept play absorbs at most one incoming play, so a short track on repeat (two
    real plays two minutes apart) is never collapsed into one."""
    times = {}
    for ts, k in kept:
        times.setdefault(k, []).append(ts)
    for v in times.values():
        v.sort()
    pairs = []
    for n, (lo, hi, k, _) in enumerate(incoming):
        tl = times.get(k)
        if not tl:
            continue
        for j in range(bisect.bisect_left(tl, lo - window), bisect.bisect_right(tl, hi + window)):
            pairs.append((max(0, lo - tl[j], tl[j] - hi), abs(tl[j] - lo), n, j))
    pairs.sort()
    used_in, used_kept = set(), set()
    for _, _, n, j in pairs:
        k = incoming[n][2]
        if n not in used_in and (k, j) not in used_kept:
            used_in.add(n)
            used_kept.add((k, j))
    return [x[3] for n, x in enumerate(incoming) if n not in used_in]


def load_spotify(path: Path):
    """Counted Spotify plays as [(ts, artist, album, track, source, lo, hi)], source 'spotify:live' or
    'spotify:import'; the play started somewhere in [lo, hi].

    An imported record knows when it started (end - ms_played), so lo == hi == ts. A live play only knows when it
    ended (`played_at`) and the track length, not how long it played: it started between end - length (played to the
    end) and end - 30 s (Spotify lists a play after about 30 s); ts is the first of these.
    A play that both the live poll and a history import recorded is kept once (the import's copy). Both carry the
    exact end time, so these two are matched on it."""
    if not path.exists():
        return []
    c = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    try:
        rows = c.execute("SELECT ts, artist, album, track, source, ended_ms, duration_ms FROM plays "
                         "WHERE counted = 1").fetchall()
    except sqlite3.OperationalError:  # created but never written
        rows = []
    finally:
        c.close()
    imported, live = [], []
    for ts, ar, al, tr, src, ended_ms, dur in rows:
        ar, al, tr = " ".join(ar.split()), " ".join((al or "").split()), " ".join(tr.split())
        if not ar or not tr:
            continue
        end = ended_ms // 1000
        if src == "import":
            imported.append(((ts, ar, al, tr, "spotify:import", ts, ts), end))
        else:
            hi = max(ts, end - 30) if dur else ts
            live.append(((ts, ar, al, tr, "spotify:live", ts, hi), end))
    keep = drop_same_plays([(end, play_key(p[1], p[3])) for p, end in imported],
                           [(end, end, play_key(p[1], p[3]), p) for p, end in live])
    return [p for p, _ in imported] + keep


def add_spotify(lib: Lib, plays) -> int:
    """Add the plays the CSV does not already have (same artist + track, the CSV start within SAME_PLAY_SECONDS of
    the play's possible start: the CSV row stays). -> number added."""
    if not plays:
        return 0
    names = {ak: v[0] for ak, v in lib.artists.items()}
    tnames = {k: v[0] for k, v in lib.tracks.items()}
    kept = [(r[0], play_key(names[r[1]], tnames[(r[1], r[3])])) for r in lib.rows]
    new = drop_same_plays(kept, [(p[5], p[6], play_key(p[1], p[3]), p) for p in plays])
    for ts, artist, album, track, source, _, _ in sorted(new, key=lambda p: p[0]):
        _add(lib, ts, artist, album, track, source)
    return len(new)


# ---------------------------------------------------------------- operations
def _fill(dst, src):
    if dst is not None and src is not None and not dst[1] and src[1]:
        dst[1] = src[1]


def _fill_album(rows):
    """Scrobbles of a merged track without an album get the track's most scrobbled album."""
    counts = {}
    for r in rows:
        if r[2] is not None:
            counts[r[2]] = counts.get(r[2], 0) + 1
    if counts:
        top = max(sorted(counts), key=counts.get)
        for r in rows:
            if r[2] is None:
                r[2] = top


def _merge_artist(lib, idx, p):
    f, i = p["from"], p["into"]
    if f == i or f not in lib.artists or i not in lib.artists:
        return "skipped: artist not found"
    for (ak, tk) in [k for k in lib.tracks if k[0] == f]:
        src, dst = lib.tracks.pop((ak, tk)), lib.tracks.get((i, tk))
        if dst is None:
            lib.tracks[(i, tk)] = src
        else:
            _fill(dst, src)
        moved = idx.pop((f, tk), [])
        for r in moved:
            r[1] = i
        idx.setdefault((i, tk), []).extend(moved)
        if dst is not None:
            _fill_album(idx[(i, tk)])
    for (ak, alk) in [k for k in lib.albums if k[0] == f]:
        src, dst = lib.albums.pop((ak, alk)), lib.albums.get((i, alk))
        if dst is None:
            lib.albums[(i, alk)] = src
        else:
            _fill(dst, src)
    _fill(lib.artists[i], lib.artists[f])
    del lib.artists[f]
    return None


def _merge_album(lib, idx, p):
    a, f, i = p["a"], p["from"], p["into"]
    if f == i or (a, f) not in lib.albums or (a, i) not in lib.albums:
        return "skipped: album not found"
    for r in lib.rows:
        if r[1] == a and r[2] == f:
            r[2] = i
    _fill(lib.albums[(a, i)], lib.albums[(a, f)])
    del lib.albums[(a, f)]
    return None


def _merge_track(lib, idx, p):
    a, f, i = p["a"], p["from"], p["into"]
    if f == i or (a, f) not in lib.tracks or (a, i) not in lib.tracks:
        return "skipped: track not found"
    moved = idx.pop((a, f), [])
    for r in moved:
        r[3] = i
    idx.setdefault((a, i), []).extend(moved)
    _fill_album(idx[(a, i)])
    _fill(lib.tracks[(a, i)], lib.tracks[(a, f)])
    del lib.tracks[(a, f)]
    return None


def _rename(lib, idx, p):
    name = " ".join((p.get("name") or "").split())
    key = {"artist": p.get("a"), "album": (p.get("a"), p.get("k")), "track": (p.get("a"), p.get("k"))}.get(p.get("kind"))
    table = {"artist": lib.artists, "album": lib.albums, "track": lib.tracks}.get(p.get("kind"))
    if not name or table is None or key not in table:
        return "skipped: not found"
    table[key][0] = name
    return None


def _set_album(lib, idx, p):
    done = missing = 0
    for it in p["items"]:
        a, t, al = it["a"], it["t"], it.get("al")
        rows = idx.get((a, t))
        if not rows or (a, t) not in lib.tracks:
            missing += 1
            continue
        if al is not None and (a, al) not in lib.albums:
            lib.albums[(a, al)] = [it.get("al_name") or al, None]
        frm = it.get("from_al")  # only the scrobbles filed under this album (moving a track off a compilation)
        for r in rows:
            if frm is not None:
                if r[2] == frm:
                    r[2] = al
            elif p.get("scope") == "all" or r[2] is None:
                r[2] = al
        done += 1
    if not done:
        return "skipped: tracks not found"
    return None if not missing else f"applied ({done} tracks, {missing} not found)"


def _hide(lib, idx, p):
    a, t, ts = p["a"], p["t"], p.get("ts")
    rows = idx.get((a, t))
    if not rows:
        return "skipped: track not found"
    until = p.get("until")   # a whole-track delete removes the plays that existed then, not the ones that come later
    if ts is not None:
        gone = [r for r in rows if r[0] == ts]
    else:
        gone = [r for r in rows if until is None or r[0] <= until]
    if not gone:
        return "skipped: scrobble not found"
    ids = {id(r) for r in gone}
    lib.rows = [r for r in lib.rows if id(r) not in ids]
    idx[(a, t)] = [r for r in rows if id(r) not in ids]
    return None


def _clean(name):
    return " ".join((name or "").split())


def _target_artist(lib, to, force=False):
    """Key of the artist a MusicBrainz link points at: the one the op names by key (the library had it), else the one
    already carrying that MBID, else the one of that name, else a new one. A missing MBID on an existing artist is filled in (force: replaced, the link was chosen by hand)."""
    name, mbid = _clean(to.get("name")), to.get("mbid") or None
    if not name:
        raise ValueError("artist name is empty")
    ak = to.get("key") if to.get("key") in lib.artists else None
    ak = ak or next((k for k, v in lib.artists.items() if mbid and v[1] == mbid), None) or norm(name)
    if ak not in lib.artists:
        lib.artists[ak] = [name, mbid]
    elif mbid and (force or not lib.artists[ak][1]):
        lib.artists[ak][1] = mbid
    return ak


def _target_entry(table, ak, to, force=False):
    """Key part (track / album key) of an entry of that artist for a MusicBrainz name + MBID; created when missing.
    force: the MBID replaces the one an entry of that name already has (a link chosen by hand)."""
    name, mbid = _clean(to.get("name")), to.get("mbid") or None
    if not name:
        raise ValueError("name is empty")
    k = next((k[1] for k, v in table.items() if k[0] == ak and mbid and v[1] == mbid), None) or norm(name)
    if (ak, k) not in table:
        table[(ak, k)] = [name, mbid]
    elif mbid and (force or not table[(ak, k)][1]):
        table[(ak, k)][1] = mbid
    return k


def _move_rows(idx, rows, ak, tk, alk=False):
    """Point scrobble rows at another artist / track (and album unless alk is False), keeping the index in step."""
    for r in list(rows):
        idx[(r[1], r[3])] = [x for x in idx.get((r[1], r[3]), []) if x is not r]
        r[1], r[3] = ak, tk
        if alk is not False:
            r[2] = alk
        idx.setdefault((ak, tk), []).append(r)


def _relink_track(lib, idx, p):
    a, t, to = p["a"], p["t"], p["to"]
    rows = idx.get((a, t))
    if not rows or (a, t) not in lib.tracks:
        return "skipped: track not found"
    ak = _target_artist(lib, to["artist"])
    tk = _target_entry(lib.tracks, ak, to["track"], force=True)
    alk = _target_entry(lib.albums, ak, to["album"], force=True) if to.get("album") else None
    _move_rows(idx, rows, ak, tk, alk)   # the old album belongs to the old artist: every scrobble gets the new one
    return None


def _relink_artist(lib, idx, p):
    a, to = p["a"], p["to"]
    if a not in lib.artists:
        return "skipped: artist not found"
    ak = _target_artist(lib, to, force=True)
    if ak == a:
        lib.artists[a][0] = _clean(to["name"])
        return None
    return _merge_artist(lib, idx, {"from": a, "into": ak})   # the target is new or existing: everything moves over


def _relink_album(lib, idx, p):
    a, k, to = p["a"], p["k"], p["to"]
    rows = [r for r in lib.rows if r[1] == a and r[2] == k]
    if (a, k) not in lib.albums or not rows:
        return "skipped: album not found"
    ak = _target_artist(lib, p["artist"]) if p.get("artist") else a
    alk = _target_entry(lib.albums, ak, to, force=True)
    if ak == a:
        for r in rows:
            r[2] = alk
        lib.albums[(a, alk)][0] = _clean(to["name"])
        return None
    for tk in {r[3] for r in rows}:   # the album moves to another artist together with the tracks scrobbled on it
        mine = [r for r in rows if r[3] == tk]
        name = lib.tracks[(a, tk)]
        ntk = _target_entry(lib.tracks, ak, {"name": name[0], "mbid": name[1]})
        _move_rows(idx, mine, ak, ntk, alk)
    return None


HANDLERS = {"merge_artist": _merge_artist, "merge_album": _merge_album, "merge_track": _merge_track,
            "rename": _rename, "set_album": _set_album, "hide": _hide, "relink_track": _relink_track,
            "relink_artist": _relink_artist, "relink_album": _relink_album}


def apply_ops(lib: Lib, ops: list) -> dict:
    """ops: [{'id', 'type', 'payload'}] in order. -> {op id: status text}."""
    idx = {}
    for r in lib.rows:
        idx.setdefault((r[1], r[3]), []).append(r)
    status = {}
    for op in ops:
        h = HANDLERS.get(op["type"])
        try:
            res = h(lib, idx, op["payload"]) if h else "skipped: unknown operation"
        except Exception as e:  # a broken op must never stop the library from building
            res = f"skipped: {type(e).__name__}: {e}"
        status[op["id"]] = res or "applied"
    # drop entities nobody scrobbled any more
    used_t = {(r[1], r[3]) for r in lib.rows}
    used_a = {(r[1], r[2]) for r in lib.rows if r[2] is not None}
    used_ar = {r[1] for r in lib.rows}
    lib.tracks = {k: v for k, v in lib.tracks.items() if k in used_t}
    lib.albums = {k: v for k, v in lib.albums.items() if k in used_a}
    lib.artists = {k: v for k, v in lib.artists.items() if k in used_ar}
    return status


# ---------------------------------------------------------------- stable ids
def _tkey(kind, key):
    return key if kind == "artist" else SEP.join(key)


class IdMap:
    """Persistent (kind, key) -> id. Ids are never reused, so merges and undo keep every other id valid."""

    def __init__(self):
        DATA.mkdir(parents=True, exist_ok=True)
        fresh = not IDS_DB.exists()
        self.c = sqlite3.connect(IDS_DB)
        self.c.execute("CREATE TABLE IF NOT EXISTS ids (kind TEXT NOT NULL, k TEXT NOT NULL, id INTEGER NOT NULL, "
                       "PRIMARY KEY (kind, k))")
        self.map = {"artist": {}, "album": {}, "track": {}}
        for kind, k, i in self.c.execute("SELECT kind, k, id FROM ids"):
            self.map[kind][k] = i
        if fresh and DB_PATH.exists():
            self._seed_from_db()
        self.next = {kind: max(self.map[kind].values(), default=0) + 1 for kind in self.map}
        self.new = []

    def _seed_from_db(self):
        """First run after the id map was introduced: keep the ids the current library already uses."""
        old = sqlite3.connect(f"file:{DB_PATH.as_posix()}?mode=ro", uri=True)
        akey = {}
        for i, k in old.execute("SELECT id, key FROM artists"):
            self.map["artist"][k] = i
            akey[i] = k
        for i, ar, k in old.execute("SELECT id, artist_id, key FROM albums"):
            self.map["album"][_tkey("album", (akey[ar], k))] = i
        for i, ar, k in old.execute("SELECT id, artist_id, key FROM tracks"):
            self.map["track"][_tkey("track", (akey[ar], k))] = i
        old.close()
        for kind, m in self.map.items():
            self.c.executemany("INSERT OR IGNORE INTO ids VALUES (?,?,?)", [(kind, k, i) for k, i in m.items()])
        self.c.commit()

    def get(self, kind, key):
        k = _tkey(kind, key)
        i = self.map[kind].get(k)
        if i is None:
            i = self.next[kind]
            self.next[kind] += 1
            self.map[kind][k] = i
            self.new.append((kind, k, i))
        return i

    def save(self):
        self.c.executemany("INSERT OR IGNORE INTO ids VALUES (?,?,?)", self.new)
        self.c.commit()
        self.c.close()


# ---------------------------------------------------------------- build
def _swap_in(tmp: Path, db_path: Path):
    """Replace the live library's content in ONE transaction. (Replacing the file fails on Windows while any
    reader has it open; this way readers keep working and see old data until the commit, new data after it.)"""
    if not db_path.exists():
        os.replace(tmp, db_path)
        return
    ensure_schema(db_path)
    c = sqlite3.connect(db_path, timeout=60)
    c.execute("ATTACH DATABASE ? AS new", (str(tmp),))
    with c:
        for t in ("scrobbles", "tracks", "albums", "artists", "meta", "sources"):
            c.execute(f"DELETE FROM main.{t}")
        for t in ("artists", "albums", "tracks", "scrobbles", "meta", "sources"):
            c.execute(f"INSERT INTO main.{t} SELECT * FROM new.{t}")
    c.execute("DETACH DATABASE new")
    c.close()
    tmp.unlink()  # our own scratch build


def ensure_schema(db_path: Path = DB_PATH):
    """Add tables that newer versions expect to a library built by an older one."""
    if not db_path.exists():
        return
    c = sqlite3.connect(db_path, timeout=60)
    c.execute("CREATE TABLE IF NOT EXISTS sources (scrobble_id INTEGER PRIMARY KEY, source TEXT NOT NULL)")
    c.commit()
    c.close()


def build(csv_path: Path = DEFAULT_CSV, db_path: Path = DB_PATH, ops: list = None) -> dict:
    DATA.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    lib = load_csv(csv_path)
    n_spotify = add_spotify(lib, load_spotify(SPOTIFY_DB))
    status = apply_ops(lib, ops or [])
    ids = IdMap()

    tmp = db_path.with_suffix(".building")
    if tmp.exists():
        tmp.unlink()
    con = sqlite3.connect(tmp)
    con.executescript(SCHEMA)
    a_rows, al_rows, t_rows = [], [], []
    for ak, (name, mbid) in lib.artists.items():
        a_rows.append((ids.get("artist", ak), name, ak, mbid))
    for (ak, alk), (name, mbid) in lib.albums.items():
        al_rows.append((ids.get("album", (ak, alk)), ids.get("artist", ak), name, alk, mbid))
    for (ak, tk), (name, mbid) in lib.tracks.items():
        t_rows.append((ids.get("track", (ak, tk)), ids.get("artist", ak), name, tk, mbid))
    ordered = sorted(lib.rows, key=lambda r: r[0])
    s_rows = [(n, r[0], ids.get("artist", r[1]), ids.get("album", (r[1], r[2])) if r[2] is not None else None,
               ids.get("track", (r[1], r[3]))) for n, r in enumerate(ordered, 1)]
    src_rows = [(n, r[4]) for n, r in enumerate(ordered, 1) if r[4]]
    con.executemany("INSERT INTO artists(id,name,key,mbid) VALUES (?,?,?,?)", a_rows)
    con.executemany("INSERT INTO albums(id,artist_id,name,key,mbid) VALUES (?,?,?,?,?)", al_rows)
    con.executemany("INSERT INTO tracks(id,artist_id,name,key,mbid) VALUES (?,?,?,?,?)", t_rows)
    con.executemany("INSERT INTO scrobbles(id,ts,artist_id,album_id,track_id) VALUES (?,?,?,?,?)", s_rows)
    con.executemany("INSERT INTO sources VALUES (?,?)", src_rows)
    meta = [("source", csv_path.name), ("imported_at", str(int(time.time()))), ("skipped", str(lib.skipped)),
            ("ops_applied", str(sum(1 for v in status.values() if v.startswith("applied"))))]
    if src_rows:
        meta.append(("spotify", str(len(src_rows))))
    con.executemany("INSERT INTO meta VALUES (?,?)", meta)
    con.commit()
    con.close()
    ids.save()
    _swap_in(tmp, db_path)
    return {"scrobbles": len(s_rows), "artists": len(a_rows), "albums": len(al_rows), "tracks": len(t_rows),
            "skipped": lib.skipped, "spotify": n_spotify, "seconds": round(time.time() - t0, 1),
            "op_status": status}


if __name__ == "__main__":
    import edits   # the edit log is replayed, as on every other rebuild
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CSV
    res = edits.dbmod.build(src, edits.dbmod.DB_PATH, edits.active())
    res.pop("op_status")
    print(res)
